"""M63 diagnostic only. Supply the NumPy site, regression folder, and action."""
import hashlib
import json
from pathlib import Path
import sys

if len(sys.argv) != 4 or not __debug__:
    raise SystemExit("score_m63.py SITE REGRESSION packed|rust|prepare|compare")
here = Path(__file__).resolve().parent
sys.path[:0] = [str(here), str(here.parents[1]), sys.argv[1]]
import numpy as np
from diff_diagnostic import main as forward, read
from score_g2 import closed, load
from studio017_ref_criteria import route_margin, route_result, route_eps

root = Path(sys.argv[2])
out = root.parent / "m63"
history = json.loads(read(root / "packed-case5-op1/rows/sequence.json",
                          "6af4496b49bebb4c39d0e2aab852597dc25c4d1fa0f13956e461c3147837986e"))
tokens = history["prompt"] + history["tokens"][:62]
assert history["case"] == 5 and len(tokens) == 211 and history["prefill"] == 148
runs = {"packed": "packed-m63", "rust": "rust-teacher-case5-m63"}
original = {"packed": "packed-case5-op1", "rust": "rust-teacher-case5-rows"}


def capture(engine, key, kind="f32", pos=210):
    p = root / runs[engine] / "rows" / f"p{pos:04}"
    files = load(p / "index.json")["files"]
    if engine == "packed":
        spec, pin = files[key]
        raw = read(p / (key + ".bin"), pin)
        parts = []
        off = 0
        for shape, dt, n in spec:
            a = np.frombuffer(raw[off:off+n], "<u2" if dt == "bf16" else dt)
            assert a.size == np.prod(shape)
            parts.append((a.astype("<u4") << 16).view("<f4") if dt == "bf16" else a)
            off += n
        assert off == len(raw)
        result = np.concatenate(parts)
    else:
        name = key + "." + kind
        result = np.frombuffer(read(p / name, files[name]["sha256"]),
                               "<u4" if kind == "u32" else "<f4")
    assert np.isfinite(result).all()
    return result


def replay(engine):
    a, b = (root / r[engine] for r in (runs, original))
    t = closed(a)
    closed(b)
    packed = engine == "packed"
    if packed:
        seq = load(a / "rows/sequence.json")
        assert seq["prompt"] == history["prompt"] and seq["reason"] == "m63-diagnostic"
        assert seq["tokens"] == history["tokens"][:63] and seq["top"] == history["top"][:63]
    for j in range(148, 211):
        paths = [r / "rows" / f"p{j:04}" for r in (a, b)]
        new, old = [load(p / "index.json") for p in paths]
        for idx in (new, old):
            assert idx["position"] == j and idx["input_id"] == tokens[j]
            if not packed:
                assert idx["complete"] and idx["shutdown_ok"]
        name = "logits.bin" if packed else "logits.f32"
        x, y = [read(p / name, i["files"]["logits"][1] if packed else
                     i["files"][name]["sha256"]) for p, i in zip(paths, (new, old))]
        assert x == y and len(x) == (309760 if packed else 619520), ("logits", j)
        routes = (new["routes"] if j < 210 else
                  [capture(engine, f"{i:02}.route.ids", "u32") for i in range(3, 45)])
        assert len(routes) == len(old["routes"]) == 42
        assert all(len(set(r)) == 8 and set(r) == set(s)
                   for r, s in zip(routes, old["routes"])), ("routes", j)
    print(engine, "63 identical logit rows, 2646 identical sets", t["elapsed"])


def inputs():
    chunks = []
    for engine in runs:
        x = capture(engine, "10.moe.input")
        assert x.dtype == np.dtype("<f4") and x.size == 4096
        u = x.view("<u4")
        assert not (u & 65535).any()
        chunks.append((u >> 16).astype("<u2").tobytes())
    return b"".join(chunks)


def gate(engine, operand=None):
    def field(k, kind):
        if operand is None:
            return capture(engine, "10." + ("moe." if k == "corrected" else "route.") + k, kind)
        p = root / (engine + "-m63-isolated")
        closed(p)
        d = p / "rows"
        idx = load(d / "index.json")
        assert idx["layer"] == 10 and idx["inputs"] == pair_pin
        key = f"{operand}.{k}.{kind}"
        return np.frombuffer(read(d / key, idx["files"][key]["sha256"]),
                             "<u4" if kind == "u32" else "<f4")
    row = dict(corrected=field("corrected", "f32"), selected=field("ids", "u32").tolist(),
               weights=field("weights", "f32"))
    assert row["corrected"].size == 288 and len(row["selected"]) == 8
    return row


def compare(p, r):
    a, b = p["corrected"], r["corrected"]
    ids = np.lexsort((np.arange(288), -a))[7:9].tolist()
    d = b.astype(float) - a
    result = route_result(p, r)
    return dict(**result, cutoff_ids=ids, packed=a[ids].tolist(), rust=b[ids].tolist(),
                gap=float(a[ids[0]]) - float(a[ids[1]]), max_signed=float(d.max()),
                min_signed=float(d.min()), outside_eps=int((np.abs(d) > route_eps(a)).sum()),
                packed_only=sorted(set(p["selected"]) - set(r["selected"])),
                rust_only=sorted(set(r["selected"]) - set(p["selected"])),
                cutoff="NO_FLIP" if result["membership_match"] else
                ("DEFECT" if route_margin(a, p["selected"])["eligible"] else "TIE"))


action = sys.argv[3]
if action in runs:
    replay(action)
elif action in ("prepare", "compare"):
    for name in runs:
        replay(name)
    pair = inputs()
    pair_pin = hashlib.sha256(pair).hexdigest()
    if action == "prepare":
        forward(root / runs["rust"] / "rows/p0210", root / runs["packed"] / "rows/p0210",
                out / "forward.json")
        with (out / "operands.bf16").open("xb") as f:
            f.write(pair)
        print(pair_pin)
    else:
        assert read(out / "operands.bf16", pair_pin) == pair
        own = {e: gate(e) for e in runs}
        results = {"full": compare(own["packed"], own["rust"]), "inputs": pair_pin}
        for name in runs:
            cross = {e: gate(e, name) for e in runs}
            for field in ("corrected", "weights", "selected"):
                assert np.array_equal(cross[name][field], own[name][field]), (name, field)
            results[name] = compare(cross["packed"], cross["rust"])
        with (out / "cross-classified.json").open("x") as f:
            json.dump(results, f, allow_nan=False)
        print(json.dumps(results))
else:
    raise SystemExit("unknown action")
