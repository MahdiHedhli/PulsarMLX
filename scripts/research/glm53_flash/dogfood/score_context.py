"""Score the frozen long-context teacher replay from local capture directories.

Usage: python score_context.py PACKED_ROWS RUST_ROWS OUTPUT_JSON
A completed comparison records Gate A in the report, even if the gate fails.
"""
import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import stat

import numpy as np

from capture_packed import CONTEXT_HASH, ENDS, HEADS
from diff_diagnostic import ranks
from score_g2 import EOS, T, admissible

PROMPT_LENGTH = 2792
CONTINUATIONS = 8
LAYERS = 45
VOCAB = 154880
EXPERTS = 288
TOPK = 2048
POOL = 4


def require(condition, message):
    if not condition:
        raise ValueError(message)


def read(path, limit):
    # Open only a bounded regular file, without following a symlink.
    with os.fdopen(
        os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb"
    ) as fp:
        info = os.fstat(fp.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_size <= limit, f"invalid file {path.name}")
        data = fp.read(limit + 1)
    require(len(data) <= limit, f"oversized file {path.name}")
    return data


def manifest(folder, name="index.json"):
    require(folder.is_dir() and not folder.is_symlink(), f"invalid capture folder {folder.name}")
    return json.loads(read(folder / name, 128 << 10))


def row_dirs(root, ends):
    actual = {p.name for p in root.glob("p[0-9]*")}
    expected = {f"p{end - 1:04}" for end in ends}
    require(actual == expected, "missing or unexpected position directories")


def ids(value, size, upper):
    return (
        isinstance(value, list)
        and len(value) == size
        and all(type(i) is int and 0 <= i < upper for i in value)
    )


def tensor(folder, files, name, lanes, dtype="<f4"):
    record = files[name]
    size = 4 * lanes
    data = read(folder / name, size)
    label = f"{folder.name}/{name}"
    require(record["bytes"] == len(data) == size, f"wrong size {label}")
    require(record["sha256"] == hashlib.sha256(data).hexdigest(), f"wrong digest {label}")
    if "shape" in record:
        shape = record["shape"]
        require(
            isinstance(shape, list) and shape and all(type(d) is int and d > 0 for d in shape)
            and math.prod(shape) == lanes,
            f"wrong shape {label}",
        )
    values = np.frombuffer(data, dtype)
    require(np.isfinite(values).all(), f"nonfinite values {label}")
    return values


def validate_rust(row, pos, token, width):
    require(
        row["mode"] == "native" and row["complete"] is True and row["shutdown_ok"] is True
        and row["prompt_id"] == CONTEXT_HASH and type(row["position"]) is int and row["position"] == pos
        and type(row["input_id"]) is int and row["input_id"] == token,
        f"invalid Rust identity or completion at position {pos}",
    )
    if width > 1:
        require(row.get("prefill_rows") == width, f"wrong Rust chunk width at position {pos}")
    else:
        elapsed = row.get("elapsed_ns")
        require(type(elapsed) is int and elapsed >= 0, f"missing Rust decode timing at position {pos}")
    validate_routes(row["routes"], pos)
    ties = row["exact_ties"]
    require(row["exact_tie_count"] == len(ties), f"wrong exact-tie count at position {pos}")
    layers = []
    for tie in ties:
        tied, chosen, layer = tie["tied_ids"], tie["selected_tied"], tie["layer"]
        require(
            tie["input"] == CONTEXT_HASH and tie["position"] == pos
            and type(layer) is int and 3 <= layer < LAYERS and layer not in layers
            and ids(tied, len(tied), EXPERTS) and sorted(set(tied)) == tied,
            f"invalid exact-tie metadata at position {pos}",
        )
        route = row["routes"][layer - 3]
        require(
            tie["provider_ids"] == route and chosen == [i for i in route if i in tied]
            and 0 < len(chosen) < len(tied),
            f"invalid exact-tie membership at position {pos}, layer {layer}",
        )
        layers.append(layer)
    return layers


def validate_routes(routes, pos):
    require(
        len(routes) == LAYERS - 3
        and all(ids(route, 8, EXPERTS) and len(set(route)) == 8 for route in routes),
        f"invalid routes at position {pos}",
    )


def selection(values, end):
    tail = end % POOL
    require(
        len(values) == TOPK + tail and ((values >= 0) & (values < end)).all()
        and (values == np.floor(values)).all() and np.unique(values).size == len(values)
        and np.array_equal(values[TOPK:], np.arange(end - tail, end)),
        f"invalid causal index selection at end {end}",
    )
    groups = values[:TOPK].reshape(-1, POOL)
    require(
        (groups[:, 0] % POOL == 0).all()
        and np.array_equal(groups, groups[:, :1] + np.arange(POOL)),
        f"invalid complete index pools at end {end}",
    )
    return values.astype(np.int32)


def difference(packed, rust):
    return dict(
        n=len(packed),
        unequal=int(np.count_nonzero(packed != rust)),
        max_abs=float(np.abs(packed.astype(np.float64) - rust).max()),
    )


def state_sizes(layer, end):
    if layer % 4 == 3:
        return {"mla.latent": end * 512, "mla.indexer": end * 257}
    return {"kda.conv_state": 3 * 3 * 64 * 128, "kda.recurrent_state": 64 * 128 * 128}


def score_row(packed, rust, p, r, end, start, tokens):
    pos = end - 1
    require(
        type(p["position"]) is int and p["position"] == pos
        and type(p["input_id"]) is int and p["input_id"] == tokens[pos]
        and (p["start"], p["end"]) == (start, end),
        f"invalid packed identity or chunk at position {pos}",
    )
    validate_routes(p["routes"], pos)

    def pair(name, count):
        return tensor(packed, p["files"], name, count), tensor(rust, r["files"], name, count)

    pa, ra = pair("logits.f32", VOCAB)
    require(all(not (x.view("<u4") & 65535).any() for x in (pa, ra)), f"non-BF16 logits at end {end}")
    p_ids, r_ids = (np.argsort(-x, kind="stable")[:2].tolist() for x in (pa, ra))
    r_id = int(tensor(rust, r["files"], "winner.u32", 1, "<u4")[0])
    require(
        type(p["winner"]) is int and p["winner"] == p_ids[0] and r_id == r_ids[0],
        f"wrong winner at end {end}",
    )
    if PROMPT_LENGTH <= end < len(tokens):
        require(p_ids[0] == tokens[end], f"wrong packed teacher input after end {end}")

    a, b = p_ids
    pr, rr = (ranks(x[[a, b]]) for x in (pa, ra))
    pl = int(pr[0] - pr[1])
    rl = int(rr[0] - rr[1])
    routes = {}
    for layer, (first, second) in enumerate(zip(p["routes"], r["routes"]), 3):
        only_packed = sorted(set(first) - set(second))
        if only_packed:
            routes[layer] = dict(packed_only=only_packed, rust_only=sorted(set(second) - set(first)))
    states, selections = {}, {}
    for layer in range(LAYERS):
        offset = pair(f"{layer:02}.state.offset.f32", 1)
        require(all(x[0] == end for x in offset), f"wrong offset at end {end}, layer {layer}")
        states[layer] = {
            tag: difference(*pair(f"{layer:02}.{tag}.f32", count))
            for tag, count in state_sizes(layer, end).items()
        }
        name = f"{layer:02}.mla.selected.f32"
        if layer % 4 == 3 and end > TOPK:
            ps, rs = (selection(x, end) for x in pair(name, TOPK + end % POOL))
            selections[layer] = dict(
                ordered_unequal=int(np.count_nonzero(ps != rs)),
                packed_only=int(np.setdiff1d(ps, rs).size),
                rust_only=int(np.setdiff1d(rs, ps).size),
            )
        else:
            require(name not in p["files"] and name not in r["files"], f"unexpected selection {name} at end {end}")
    return dict(
        end=end,
        packed_ids=p_ids,
        rust_ids=r_ids,
        packed_lead=pl,
        rust_lead=rl,
        lead_error=abs(pl - rl),
        accepted=admissible(pl, p_ids, r_id),
        logits=dict(
            **difference(pa, ra),
            max_steps=int(np.abs(ranks(pa) - ranks(ra)).max()),
        ),
        route_differences=routes,
        states=states,
        selections=selections,
    )


def compare(packed, rust):
    context = manifest(packed, "context.json")
    prompt, forced = context["prompt"], context["forced"]
    require(ids(prompt, PROMPT_LENGTH, VOCAB) and ids(forced, CONTINUATIONS, VOCAB), "invalid tokens")
    require(not EOS.intersection(forced), "terminal teacher input")
    digest = hashlib.sha256(np.asarray(prompt, dtype="<u4").tobytes()).hexdigest()
    require(digest == context["input_sha256"] == CONTEXT_HASH, "wrong frozen prompt digest")
    require(context["ends"] == list(ENDS) and context["heads"] == list(HEADS), "wrong frozen schedule")

    tokens = prompt + forced
    tail = tuple(range(PROMPT_LENGTH + 1, len(tokens) + 1))
    scored_ends = (*HEADS, *tail)
    captured_ends = {*scored_ends, PROMPT_LENGTH}
    row_dirs(packed, captured_ends)
    row_dirs(rust, range(1, len(tokens) + 1))

    start, scored, origin, ties = 0, [], None, {}
    for end in (*ENDS, *tail):
        for pos in range(start, end):
            name = f"p{pos:04}"
            folder = rust / name
            row = manifest(folder)
            for layer in validate_rust(row, pos, tokens[pos], end - start):
                ties[layer] = ties.get(layer, 0) + 1
            if pos + 1 not in captured_ends:
                require(not row["files"], f"unexpected Rust capture at position {pos}")
                continue
            packed_folder = packed / name
            result = score_row(packed_folder, folder, manifest(packed_folder), row, end, start, tokens)
            if end == PROMPT_LENGTH:
                origin = dict(end=end, packed_winner=result["packed_ids"][0])
            else:
                scored.append(result)
        start = end

    require([r["end"] for r in scored] == list(scored_ends) and origin is not None, "incomplete score rows")
    bad = [row["end"] for row in scored if not row["accepted"]]
    near = sum(row["packed_lead"] < T for row in scored)
    summary = dict(
        A=not bad,
        T=T,
        clear=len(scored) - near,
        near=near,
        bad_ends=bad,
        max_lead_error=max(row["lead_error"] for row in scored),
        different_route_positions=sum(bool(row["route_differences"]) for row in scored),
        different_selection_positions=sum(
            any(x["ordered_unequal"] for x in row["selections"].values()) for row in scored
        ),
        exact_tie_count=sum(ties.values()),
        exact_ties_by_layer=ties,
        input_sha256=digest,
        validated_rust_positions=len(tokens),
    )
    return dict(summary=summary, teacher_origin=origin, rows=scored)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("packed", type=Path)
    parser.add_argument("rust", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    try:
        result = compare(args.packed, args.rust)
        with open(args.output, "x", opener=lambda path, flags: os.open(path, flags, 0o600)) as fp:
            json.dump(result, fp, allow_nan=False)
            fp.write("\n")
    except (OSError, ValueError, TypeError, KeyError) as error:
        parser.exit(1, f"capture validation failed: {error}\n")
    print(json.dumps(result["summary"], allow_nan=False))


if __name__ == "__main__":
    main()
