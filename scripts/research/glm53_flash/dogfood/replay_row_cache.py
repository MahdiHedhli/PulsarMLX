#!/usr/bin/env python3
"""Offline replay of the native decode block cache (`RowCache` in full_flash/provider.rs). No model, no MLX.

RowCache is deterministic given the ordered `linear` and `prefill_key` calls that graph.rs makes, and the only
data-dependent part of that order is the expert list the provider returned per position and layer. The greedy run
kept those lists in p0000/index.json onwards, so the block touches, misses, miss bytes and resident bytes of a
profiled run can be recomputed exactly.

  anchor  replay `lru` and compare every counter of the profiled timing.json as an exact integer (gate G0)
  price   repeat the anchor on the same bytes, then replay `min`, `lru2` and `lfu-decay`. Without a passing anchor
          no policy is replayed.

Nothing is fitted: a mismatch is listed and the gate fails. The record holds counts and file digests only. Prompt text,
token ids and prompt_id never appear in it or in an error, and winner.u32 digests are left out because a four-byte
token id can be recovered from its digest.

Exit status: 0 anchor passed, 1 anchor failed, 2 input refused.
"""
from __future__ import annotations

import argparse
import hashlib
import heapq
import json
import platform
import re
import sys
from collections import OrderedDict, namedtuple
from functools import lru_cache
from pathlib import Path

TOOL = "replay_row_cache/1"
LIMIT = 32 << 30                    # sequence.rs cache_payload_bytes(false)
BLOCK_ROWS = 4096                   # RowCache::project SIZE
TILE_ROWS = 64                      # flash_tiles.rs MAX_ROWS
MAX_READ = 4 << 20                  # flash_tiles.rs MAX_READ
DENSE_VISIBLE = 2048                # sparse.rs TOPK: past this the indexer adds weights_proj, which is not modelled
S_POSITIONS, S_PREFILL = 88, 24     # the S row: 25 prompt tokens, 64 decode steps
PUBLISHED_G0 = {                    # g3-corrections-20261219.md, S profile
    ("decode", "blocks"): 203264,
    ("decode", "misses"): 34914,
    ("decode_1_8", "misses"): 5205,
    ("decode_9_on", "misses"): 29709,
}
COUNTERS = ("blocks", "misses", "miss_bytes", "cache_bytes")      # RowCache::take_profile
SUMMED = ("blocks", "misses", "miss_bytes", "tile_reads", "block_reads")
CLASSES = ("dense", "head", "expert")
POLICIES = {
    "lru": "current policy, the only one with an anchor",
    "min": "bound that uses the future, not a candidate; evicts the furthest next touch, which is not byte-optimal "
           "because block sizes differ",
    "lru2": "oldest second most recent touch, blocks touched once first; touch history is kept across evictions",
    "lfu-decay": "lowest decayed count, dense and head blocks never evicted; counts are kept across evictions",
}
LFU_DECAY_EVERY = 4096 * 3          # pulsar_slot_store.py: 4,096 expert accesses, three blocks each

Shape = namedtuple("Shape", "d vocab layers dense_layers dense_ff expert_ff experts select kda_h kda_d "
                            "sparse_h sparse_d qrank latent index_h index_d")
FLASH = Shape(d=4096, vocab=154880, layers=45, dense_layers=3, dense_ff=12288, expert_ff=2048, experts=288, select=8,
              kda_h=64, kda_d=128, sparse_h=64, sparse_d=256, qrank=1536, latent=512, index_h=32, index_d=128)
Call = namedtuple("Call", "path group rows cols")
Block = namedtuple("Block", "key cls bytes tile_reads block_reads")


class Refused(Exception):
    """The input is not what the replay needs."""


# --- the ordered cached projections of graph.rs -----------------------------------------------------------------------

def kda_calls(s, base):
    """kda_before_output without fused rows, then o_proj in advance_rows. Single-row steps only."""
    qn = s.kda_h * s.kda_d
    for key in ("q_proj", "k_proj", "v_proj"):
        yield Call(f"{base}.{key}", None, qn, s.d)
    yield Call(f"{base}.forget_gate.f_a_proj", None, s.kda_d, s.d)
    yield Call(f"{base}.forget_gate.f_b_proj", None, qn, s.kda_d)
    yield Call(f"{base}.g_a_proj", None, s.kda_d, s.d)
    yield Call(f"{base}.g_b_proj", None, qn, s.kda_d)
    yield Call(f"{base}.b_proj", None, s.kda_h, s.d)
    yield Call(f"{base}.o_proj", None, s.d, qn)


def mla_calls(s, base):
    """mla. Prefill reaches embed_q through prefill_key, decode through linear: same path, group and matrix."""
    yield Call(f"{base}.q_a_proj", None, s.qrank, s.d)
    yield Call(f"{base}.q_b_proj", None, s.sparse_h * s.sparse_d, s.qrank)
    yield Call(f"{base}.kv_a_proj_with_mqa", None, s.latent, s.d)
    yield Call(f"{base}.indexer.wq_b", None, s.index_h * s.index_d, s.qrank)
    yield Call(f"{base}.indexer.wk", None, s.index_d, s.d)
    for h in range(s.sparse_h):
        yield Call(f"{base}.embed_q", h, s.latent, s.sparse_d)
        yield Call(f"{base}.unembed_out", h, s.sparse_d, s.latent)
    yield Call(f"{base}.o_proj", None, s.d, s.sparse_h * s.sparse_d)


def mlp_calls(s, base, group, ff):
    yield Call(f"{base}.gate_proj", group, ff, s.d)
    yield Call(f"{base}.up_proj", group, ff, s.d)
    yield Call(f"{base}.down_proj", group, s.d, ff)


def moe_calls(s, base, ids):
    """moe. The router gate is a raw parameter and is never cached."""
    for expert in ids:
        yield from mlp_calls(s, f"{base}.switch_mlp", expert, s.expert_ff)
    yield from mlp_calls(s, f"{base}.shared_experts", None, s.expert_ff)


def head_calls(s):
    yield Call("language_model.lm_head", None, s.vocab, s.d)


def entry_calls(s, rows):
    """advance_rows for one timed entry. `rows` holds one route table per position: layers - dense_layers ordered lists.
    With more than one row the KDA and dense FFN projections are batched and bypass the cache."""
    batched = len(rows) > 1
    for i in range(s.layers):
        root = f"language_model.model.layers.{i}"
        for routes in rows:
            if i % 4 == 3:
                yield from mla_calls(s, f"{root}.self_attn")
            elif not batched:
                yield from kda_calls(s, f"{root}.self_attn")
            if i >= s.dense_layers:
                yield from moe_calls(s, f"{root}.mlp", routes[i - s.dense_layers])
            elif not batched:
                yield from mlp_calls(s, f"{root}.mlp", None, s.dense_ff)
    for _ in rows:
        yield from head_calls(s)


@lru_cache(maxsize=None)
def blocks_of(call):
    """The blocks one projection touches, in order, with the class RowCache::project times it under."""
    bits = 4 if ".switch_mlp." in call.path else 8
    cls = "expert" if bits == 4 else "head" if call.group is not None else "dense"
    if call.rows <= 0 or call.cols <= 0 or call.cols % 64:
        raise Refused(f"matrix geometry {call.rows} x {call.cols}")
    out = []
    for row in range(0, call.rows, BLOCK_ROWS):
        n = min(call.rows - row, BLOCK_ROWS)
        planes = (n * call.cols * bits // 8, n * (call.cols // 64) * 2, n * (call.cols // 64) * 2)
        out.append(Block((call.path, call.group, row), cls, sum(planes), 3 * -(-n // TILE_ROWS),
                         sum(-(-p // MAX_READ) for p in planes)))
    return tuple(out)


def entry_blocks(s, rows):
    return [block for call in entry_calls(s, rows) for block in blocks_of(call)]


# --- eviction policies: touch(block, clock) after residency is settled, victim() removes and returns a key -------------

class Lru:
    """Minimum stamp. Stamps are unique and increasing, so insertion order after move_to_end is stamp order."""

    def __init__(self, _):
        self.order = OrderedDict()

    def touch(self, block, clock):
        self.order[block.key] = clock
        self.order.move_to_end(block.key)

    def victim(self):
        return self.order.popitem(last=False)[0]


class Ranked:
    """Evicts the smallest rank. Superseded heap entries are skipped when they surface."""

    def __init__(self, _):
        self.heap, self.current = [], {}

    def place(self, key, rank):
        self.current[key] = rank            # a rank ends in the clock, so no two are equal and keys never compare
        heapq.heappush(self.heap, (rank, key))

    def victim(self):
        while self.heap:
            rank, key = heapq.heappop(self.heap)
            if self.current.get(key) == rank:
                del self.current[key]
                return key
        raise Refused("no evictable block under this policy")


class Min(Ranked):
    def __init__(self, touches):
        super().__init__(touches)
        never, seen = len(touches) + 1, {}
        self.following = [never] * (len(touches) + 1)      # indexed by clock, which starts at 1
        for clock in range(len(touches), 0, -1):
            key = touches[clock - 1].key
            self.following[clock] = seen.get(key, never)
            seen[key] = clock

    def touch(self, block, clock):
        self.place(block.key, (-self.following[clock], clock))


class Lru2(Ranked):
    def __init__(self, touches):
        super().__init__(touches)
        self.last = {}

    def touch(self, block, clock):
        self.place(block.key, (self.last.get(block.key, 0), clock))
        self.last[block.key] = clock


class LfuDecay(Ranked):
    """Halving every count is the same order as doubling what a later touch adds, which keeps the counts integers."""

    def __init__(self, touches):
        super().__init__(touches)
        self.count, self.accesses = {}, 0

    def touch(self, block, clock):
        if block.cls != "expert":
            return
        self.count[block.key] = self.count.get(block.key, 0) + (1 << self.accesses // LFU_DECAY_EVERY)
        self.accesses += 1
        self.place(block.key, (self.count[block.key], clock))


ENGINES = {"lru": Lru, "min": Min, "lru2": Lru2, "lfu-decay": LfuDecay}


def replay(entries, limit, policy="lru"):
    """Run ordered block touches through one cache that lives across all entries, as execute() keeps its RowCache.
    Returns, per entry, counters by class; cache_bytes is what is resident when the entry ends."""
    engine = ENGINES[policy]([block for blocks in entries for block in blocks])
    resident, total, clock = {}, 0, 0
    held = dict.fromkeys(CLASSES, 0)
    out = []
    for blocks in entries:
        count = {cls: dict.fromkeys(SUMMED, 0) for cls in CLASSES}
        for block in blocks:
            clock += 1
            row = count[block.cls]
            row["blocks"] += 1
            if block.key not in resident:
                room = limit - block.bytes
                if room < 0:
                    raise Refused("cache block too large")
                while total > room:
                    evicted = resident.pop(engine.victim())
                    total -= evicted.bytes
                    held[evicted.cls] -= evicted.bytes
                resident[block.key] = block
                total += block.bytes
                held[block.cls] += block.bytes
                row["misses"] += 1
                row["miss_bytes"] += block.bytes
                row["tile_reads"] += block.tile_reads
                row["block_reads"] += block.block_reads
            engine.touch(block, clock)
        for cls in CLASSES:
            count[cls]["cache_bytes"] = held[cls]
        out.append(count)
    return out


def add(counts, names=SUMMED):
    counts = list(counts)
    return {k: sum(row[k] for row in counts) for k in names}


def entry_total(entry):
    """All classes of one entry. cache_bytes adds across classes, never across entries."""
    return add(entry.values(), SUMMED + ("cache_bytes",))


def windows(entries):
    """Entry 0 is the batched prefill; decode entries count from 1."""
    parts = {"prefill": entries[:1], "decode": entries[1:], "decode_1_8": entries[1:9], "decode_9_on": entries[9:]}
    out = {}
    for name, part in parts.items():
        by_class = {cls: add(e[cls] for e in part) for cls in CLASSES}
        out[name] = dict(total=add(by_class.values()), **by_class)
    return out


# --- inputs -----------------------------------------------------------------------------------------------------------

def need(ok, message):
    if not ok:
        raise Refused(message)


def field(obj, name, kind, where):
    need(isinstance(obj, dict) and name in obj, f"{where}: no field {name!r}")
    need(type(obj[name]) is kind, f"{where}: {name!r} is not {kind.__name__}")
    return obj[name]


def ints(obj, name, where):
    values = field(obj, name, list, where)
    need(all(type(v) is int for v in values), f"{where}: {name!r} is not a list of integers")
    return values


def read(path):
    try:
        return path.read_bytes()
    except OSError as e:
        raise Refused(f"cannot read {path}: {e.strerror}") from None


def parse(data, where):
    try:
        return json.loads(data)
    except ValueError:
        raise Refused(f"{where}: not JSON") from None


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def check_routes(routes, s, where):
    """Exactly what the replay consumes: one ordered list of distinct expert ids per routed layer."""
    need(type(routes) is list and len(routes) == s.layers - s.dense_layers,
         f"{where}: expected {s.layers - s.dense_layers} route lists")
    for layer, ids in enumerate(routes, s.dense_layers):
        need(type(ids) is list and len(ids) == s.select and all(type(i) is int and 0 <= i < s.experts for i in ids)
             and len(set(ids)) == s.select,
             f"{where}: layer {layer} is not {s.select} distinct expert ids below {s.experts}")
    return routes


def check_ties(obj, routes_at, prompt_id, s, where):
    ties = field(obj, "exact_ties", list, where)
    need(field(obj, "exact_tie_count", int, where) == len(ties), f"{where}: exact_tie_count disagrees with exact_ties")
    for event in ties:
        position, layer = field(event, "position", int, where), field(event, "layer", int, where)
        need(field(event, "input", str, where) == prompt_id, f"{where}: tie event from another prompt")
        need(position in routes_at and s.dense_layers <= layer < s.layers, f"{where}: tie event outside this entry")
        need(ints(event, "provider_ids", where) == routes_at[position][layer - s.dense_layers],
             f"{where}: tie event at position {position}, layer {layer} disagrees with the retained routes")


POSITION = re.compile(r"p[0-9]{4}\Z")
LAYOUT = ("expected the directory the greedy run wrote: p0000, p0001, ... (each with index.json and winner.u32) "
          "either directly inside it or inside its rows/ subdirectory")


def position_root(folder):
    """The binary's output directory, or a harness run directory that keeps it as rows/."""
    need(folder.is_dir(), f"{folder} is not a directory; {LAYOUT}")
    found = [name for name, root in (("direct", folder), ("rows/", folder / "rows"))
             if root.is_dir() and any(POSITION.match(p.name) for p in root.iterdir())]
    need(found, f"no position directories in {folder}; {LAYOUT}")
    need(len(found) == 1, f"position directories both in {folder} and in its rows/; {LAYOUT}")
    return found[0], folder if found[0] == "direct" else folder / "rows"


Rows = namedtuple("Rows", "routes prefill inputs winners prompt_id hashes")


def load_rows(folder, s):
    layout, root = position_root(Path(folder))
    names = sorted(p.name for p in root.iterdir() if POSITION.match(p.name))
    for i, name in enumerate(names):
        need(name == f"p{i:04}", f"missing position p{i:04}: positions must be contiguous from p0000")
    need(len(names) <= DENSE_VISIBLE, f"more than {DENSE_VISIBLE} positions: the sparse indexer path is not modelled")
    routes, inputs, winners, prefills, prompts, hashes = [], [], [], [], set(), {}
    for i, name in enumerate(names):
        where = f"{name}/index.json"
        data = read(root / name / "index.json")
        hashes[where] = sha256(data)
        index = parse(data, where)
        need(field(index, "position", int, where) == i, f"{where}: wrong position")
        need(field(index, "mode", str, where) == "native", f"{where}: mode is not native")
        need(field(index, "complete", bool, where) and field(index, "shutdown_ok", bool, where),
             f"{where}: incomplete run")
        routes.append(check_routes(field(index, "routes", list, where), s, where))
        prompts.add(field(index, "prompt_id", str, where))
        check_ties(index, {i: routes[i]}, index["prompt_id"], s, where)
        inputs.append(field(index, "input_id", int, where))
        prefills.append(field(index, "prefill_rows", int, where) if "prefill_rows" in index else None)
        winner = read(root / name / "winner.u32")
        receipt = field(field(index, "files", dict, where), "winner.u32", dict, where)
        need(len(winner) == 4 and field(receipt, "sha256", str, where) == sha256(winner),
             f"{name}/winner.u32 does not match its receipt")
        winners.append(int.from_bytes(winner, "little"))
    need(len(prompts) == 1, "positions come from more than one prompt")
    prefill = prefills[0] or 0
    need(2 <= prefill <= 255 and prefill < len(names) and
         prefills == [prefill] * prefill + [None] * (len(names) - prefill),
         "prefill_rows must be the prefill length on every prefill position and absent afterwards")
    # sequence.rs hashes the compact JSON of the whole prompt, whose last token is the first decode input.
    need(prompts == {sha256(json.dumps(inputs[:prefill + 1], separators=(",", ":")).encode())},
         "prompt_id does not match the retained inputs and prefill length")
    for i in range(prefill + 1, len(names)):
        need(inputs[i] == winners[i - 1], f"input of position {i} is not the previous winner")
    return Rows(routes, prefill, inputs, winners, prompts.pop(), dict(layout=layout, files=hashes))


def load_timing(path, rows, s):
    """The profiled counters, after checking that this is the same request as `rows`."""
    data = read(Path(path))
    timing = parse(data, "timing.json")
    count = 1 + len(rows.routes) - rows.prefill
    expected = (f"expected the list the binary wrote with --profile: {count} entries, the {rows.prefill}-row prefill "
                f"then one per decode step")
    need(type(timing) is list, f"timing.json is not a list (the harness writes its own timing.json); {expected}")
    need(len(timing) == count, f"timing.json has {len(timing)} entries; {expected}")
    counters, with_routes, start = [], 0, 0
    for e, entry in enumerate(timing):
        where = f"timing.json entry {e}"
        end = start + (rows.prefill if e == 0 else 1)
        need((field(entry, "start", int, where), field(entry, "count", int, where)) == (start, end - start),
             f"{where}: expected positions {start} to {end - 1}")
        need(field(entry, "prompt_id", str, where) == rows.prompt_id, f"{where}: another prompt")
        need(ints(entry, "input", where) == rows.inputs[start:end], f"{where}: inputs differ from the retained rows")
        need(ints(entry, "winners", where) == rows.winners[start:end],
             f"{where}: winners differ from the retained rows")
        check_ties(entry, {i: rows.routes[i] for i in range(start, end)}, rows.prompt_id, s, where)
        if "routes" in entry:           # recorded only by later builds
            need(entry["routes"] == rows.routes[start:end], f"{where}: its routes differ from the retained rows")
            with_routes += 1
        need(entry.get("stages") is not None, f"{where}: no stages; {expected}")
        stages = field(entry, "stages", dict, where)
        counters.append({k: field(stages, k, int, f"{where} stages") for k in COUNTERS})
        start = end
    need(with_routes in (0, count), "timing.json has routes on only some entries")
    return counters, dict(sha256=sha256(data), routes="equal" if with_routes else "not recorded")


# --- commands ---------------------------------------------------------------------------------------------------------

def row_entries(rows, s):
    return [entry_blocks(s, rows.routes[:rows.prefill])] + \
        [entry_blocks(s, [routes]) for routes in rows.routes[rows.prefill:]]


def anchor(profiled, replayed):
    """Gate G0. Every comparison is between two integers; a difference is reported and nothing is adjusted."""
    totals = [entry_total(entry) for entry in replayed]
    checks = [(e, k, p[k], t[k]) for e, (p, t) in enumerate(zip(profiled, totals)) for k in COUNTERS]
    span = {"decode": slice(1, None), "decode_1_8": slice(1, 9), "decode_9_on": slice(9, None)}
    for name, part in span.items():
        for k in ("blocks", "misses", "miss_bytes"):
            checks.append((name, k, sum(p[k] for p in profiled[part]), sum(t[k] for t in totals[part])))
    for (name, k), value in PUBLISHED_G0.items():
        checks.append((name, f"{k} (published)", value, sum(t[k] for t in totals[span[name]])))
    wrong = [dict(entry=e, field=k, expected=x, replayed=y) for e, k, x, y in checks if x != y]
    return dict(gate="G0", policy="lru", passed=not wrong, compared=len(checks), mismatches=wrong)


def result(entries):
    return dict(windows=windows(entries),
                entries=[dict(entry=i, total=entry_total(e), **e) for i, e in enumerate(entries)])


def removed(policies):
    """Decode-9-on expert misses a policy avoids against lru: the quantity the policy rule is written in."""
    base = policies["lru"]["windows"]["decode_9_on"]["expert"]["misses"]
    return {name: dict(lru=base, removed=base - p["windows"]["decode_9_on"]["expert"]["misses"])
            for name, p in policies.items() if name != "lru"}


def run(args):
    s = FLASH
    rows = load_rows(args.rows, s)
    need((len(rows.routes), rows.prefill) == (S_POSITIONS, S_PREFILL),
         f"the anchor is defined on the S row: {S_POSITIONS} positions with a {S_PREFILL}-row prefill")
    profiled, timing = load_timing(args.timing, rows, s)
    entries = row_entries(rows, s)
    lru = replay(entries, LIMIT)
    record = dict(tool=TOOL, tool_sha256=sha256(Path(__file__).read_bytes()), python=platform.python_version(),
                  command=args.command, limit_bytes=LIMIT, inputs=dict(timing=timing, rows=rows.hashes),
                  anchor=anchor(profiled, lru), lru=result(lru))
    if args.command == "anchor":
        return record
    if not record["anchor"]["passed"]:
        record["pricing"] = "refused: the anchor did not pass on these inputs"
        return record
    record["policies"] = POLICIES
    priced = {"anchored": (None, entries, lru)}
    for name, folder in args.unanchored_rows:
        need(name not in priced, f"row name {name!r} is used twice")
        extra = load_rows(folder, s)
        priced[name] = (extra.hashes, row_entries(extra, s), None)
    record["pricing"] = {}
    for name, (hashes, blocks, base) in priced.items():
        results = {p: result(base if p == "lru" and base else replay(blocks, LIMIT, p)) for p in ENGINES}
        record["pricing"][name] = dict(
            anchored=hashes is None, inputs=hashes, policies=results, decode_9_on_expert_misses=removed(results))
    each = [row["decode_9_on_expert_misses"] for row in record["pricing"].values()]
    record["pooled_decode_9_on_expert_misses"] = {
        p: add((row[p] for row in each), ("lru", "removed")) for p in each[0]}
    return record


def summary(record):
    gate = record["anchor"]
    lines = [f"G0 {'PASS' if gate['passed'] else 'FAIL'}: {gate['compared']} integers compared, "
             f"{len(gate['mismatches'])} mismatches"]
    lines += [f"  entry {m['entry']} {m['field']}: expected {m['expected']}, replayed {m['replayed']}"
              for m in gate["mismatches"]]
    if isinstance(record.get("pricing"), str):
        lines.append(f"pricing {record['pricing']}")
    for name, row in (record.get("pricing") or {}).items() if "policies" in record else ():
        lines.append(f"{name} ({'anchored' if row['anchored'] else 'model anchored on S only'})")
        for policy, res in row["policies"].items():
            w = res["windows"]
            lines.append(f"  {policy:9} decode misses {w['decode']['total']['misses']}, "
                         f"bytes {w['decode']['total']['miss_bytes']}; first eight "
                         f"{w['decode_1_8']['total']['misses']}, later {w['decode_9_on']['total']['misses']}")
    if "policies" in record:
        lines.append(f"min: {POLICIES['min']}")
    return "\n".join(lines)


def named_row(text):
    name, eq, folder = text.partition("=")
    if not (eq and folder and re.fullmatch(r"[A-Za-z0-9_-]{1,32}", name)):
        raise argparse.ArgumentTypeError("expected NAME=DIR")
    return name, folder


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    for name, text in (("anchor", "check the replay against the profiled counters (gate G0)"),
                       ("price", "anchor on the same inputs, then replay the other policies")):
        sub = commands.add_parser(name, help=text)
        sub.add_argument("--rows", required=True, type=Path,
                         help="S greedy output: p0000... directly inside or under rows/")
        sub.add_argument("--timing", required=True, type=Path,
                         help="timing.json written by the binary's --profile run of S (a list)")
        sub.add_argument("--out", required=True, type=Path, help="new file for the JSON record; never overwritten")
        if name == "price":
            sub.add_argument("--unanchored-rows", action="append", default=[], type=named_row, metavar="NAME=DIR",
                             help="also price another retained greedy row, which has no profile of its own; it is "
                                  "marked anchored=false; repeatable")
    args = parser.parse_args(argv)
    try:
        need(not args.out.exists(), f"{args.out} exists")
        record = run(args)
        with args.out.open("x") as out:
            json.dump(record, out, indent=1, allow_nan=False)
            out.write("\n")
    except (Refused, OSError) as e:
        print(f"REFUSED: {e}", file=sys.stderr)
        return 2
    print(summary(record))
    return 0 if record["anchor"]["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
