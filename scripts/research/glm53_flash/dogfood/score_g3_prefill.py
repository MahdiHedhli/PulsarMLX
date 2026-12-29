"""Replay M63's last gated-delta step using recorded inputs. No MLX or checkpoint.

Usage: python score_g3_prefill.py REGRESSION_DIR CANDIDATE_RUN ACCEPTED_TEACHER_RUN
The two original parents stay read-only. Output goes under CANDIDATE_RUN.
"""
import hashlib
import json
from pathlib import Path
import sys

import numpy as np

from diff_diagnostic import main as forward, ranks, read
from score_g2 import closed, load, read_row

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from studio017_ref_criteria import route_margin


def stats(x, y):
    assert x.shape == y.shape and np.isfinite(x).all() and np.isfinite(y).all()
    return dict(n=x.size, unequal=int(np.count_nonzero(x != y)),
                max_abs=float(np.abs(x.astype(np.float64) - y).max()),
                projected_steps=int(np.abs(ranks(x) - ranks(y)).max()))


def field(run, key, packed=False, pos=210):
    folder = run / "rows" / f"p{pos:04}"
    files = load(folder / "index.json")["files"]
    if not packed:
        typ = "u32" if key.endswith(".ids") else "f32"
        name = f"{key}.{typ}"
        raw = read(folder / name, files[name]["sha256"])
        assert len(raw) == files[name]["bytes"]
        return np.frombuffer(raw, "<u4" if typ == "u32" else "<f4")
    chunks, pin = files[key]
    raw = read(folder / (key + ".bin"), pin)
    result, start = [], 0
    for shape, dtype, size in chunks:
        assert dtype in ("bf16", "<f4", "<u4")
        x = np.frombuffer(raw[start:start + size], "<u2" if dtype == "bf16" else dtype)
        assert x.size == np.prod(shape)
        start += size
        result.append((x.astype("<u4") << 16).view("<f4") if dtype == "bf16" else x)
    assert start == len(raw)
    return np.concatenate(result)


def multiply_add(a, b, c, fused):
    # Wider intermediate emulates FMA on these samples only if the self-check
    # reproduces the saved update. No assertion about compiler instruction choice.
    return (a.astype(np.float64) * b + c).astype(np.float32) if fused else a * b + c


def replay(prev, qkv, g, *, fused=True, adjacent=True):
    q, k, v, beta = np.split(qkv, [8192, 16384, 24576])
    assert beta.size == 64
    s = prev.reshape(64, 128, 128) * g.reshape(64, 1, 128)
    k = k.reshape(64, 1, 128)
    def dot(x, y):
        p = np.zeros((64, 128, 32), dtype=np.float32)
        for i in range(4):
            p = multiply_add(x[:, :, i::4], y[:, :, i::4], p, fused)
        while p.shape[-1] > 1:
            n = p.shape[-1] // 2
            p = p[:, :, ::2] + p[:, :, 1::2] if adjacent else p[:, :, :n] + p[:, :, n:]
        return p[:, :, 0]
    delta = (v.reshape(64, 128) - dot(s, k)) * beta[:, None]
    nxt = multiply_add(k, delta[:, :, None], s, fused)
    y = ranks(dot(nxt, q.reshape(64, 1, 128)))
    return nxt.ravel(), y.ravel()


def contrast(packed, candidate):
    def tensors(run, p):
        def at(t, k):
            return field(run, "00.kda." + k, p, t)
        return (at(209, "recurrent_state"), at(210, "qkv_beta"), at(210, "decay"),
                at(210, "recurrent_state"))
    p, r = tensors(packed, True), tensors(candidate, False)
    def change(x, **kw):
        a, _ = replay(*x[:3], **kw)
        return stats(a, x[3])
    results = {}
    for engine, row in [("packed", p), ("rust", r)]:
        results[engine] = {}
        for name, kw in (("self", {}), ("separate", dict(fused=False)), ("half_tree", dict(adjacent=False))):
            results[engine][name] = change(row, **kw)
    _, y_packed = replay(*p[:3])
    for name, m in [("prior_only", (r[0], p[1], p[2])), ("current_only", (p[0], r[1], r[2])),
                    ("decay_only", (p[0], p[1], r[2])), ("qkv_only", (p[0], r[1], p[2]))]:
        state, y = replay(*m)
        results[name] = dict(vs_packed=stats(p[3], state), vs_rust=stats(r[3], state),
                             projected_y_changes_vs_packed=int((y != y_packed).sum()))
    results["exact_own_reconstruction"] = all(results[k]["self"]["unequal"] == 0 for k in ("packed","rust"))
    return results


def evaluate(reg, candidate, baseline):
    packed = reg / "packed-m63"
    original = reg / "packed-case5-op1"
    for d in (packed, original, candidate, baseline):
        closed(d)
    history = json.loads(read(original / "rows/sequence.json",
                              "6af4496b49bebb4c39d0e2aab852597dc25c4d1fa0f13956e461c3147837986e"))
    assert history["case"] == 5 and history["prefill"] == 148
    tokens = history["prompt"] + history["tokens"][:62]
    assert len(tokens) == len(list((candidate / "rows").glob("p*"))) == 211
    events = []
    for j, token in enumerate(tokens):
        for p, a, b in [(False, candidate, baseline), (True, packed, original)]:
            if p and j < 148:
                continue
            d, e = [v / "rows" / f"p{j:04}" for v in (a, b)]
            x, ref = [load(v / "index.json") for v in (d, e)]
            for i in (x, ref):
                assert i["input_id"] == token and i["position"] == j
                if not p:
                    assert i["shutdown_ok"] and i["complete"]
            if not p:
                assert x["mode"] == "native" and len(x["exact_ties"]) == x["exact_tie_count"]
                events.extend(x["exact_ties"])
            name = "logits" if p else "logits.f32"
            assert x["files"][name] == ref["files"][name]
            raw = "logits.bin" if p else name
            read(d / raw, x["files"][name][1] if p else x["files"][name]["sha256"])
            read_row(e, ref, p)
            routes = x["routes"] if j < 210 else [
                field(a, f"{i:02}.route.ids", p).tolist() for i in range(3, 45)]
            assert len(routes) == len(ref["routes"]) == 42
            for got, expected in zip(routes, ref["routes"]):
                assert len(set(got)) == len(got) == 8 and set(got) == set(expected)
                if not p:
                    assert got == expected
    out = dict(exact_tie_count=len(events), events=events, layer0={},
               build=load(candidate / "limits.json")["binary_or_script"],
               script=hashlib.sha256(Path(__file__).read_bytes()).hexdigest())
    for t in (148, 209, 210):
        row = {}
        for k in ("conv_state", "qkv_beta", "decay", "recurrent_state"):
            a, b = [field(d, "00.kda." + k, p, t) for d, p in [(packed, True), (candidate, False)]]
            row[k] = stats(a, b)
            if k == "qkv_beta":
                row["pieces"] = [int(np.count_nonzero(z)) for z in np.split(a != b, [8192, 16384, 24576])]
        out["layer0"][t] = row
    # The original intervention changes only f_b_proj geometry. Test the
    # new build against both packed anchors without regenerating a reference.
    control = reg / "packed-m63-forget"
    old = reg / "rust-teacher-case5-m63"
    closed(old)
    closed(control)
    pins = load(control / "rows/index.json")
    assert (pins["position"], pins["layer"]) == (148, 0)
    states = {}
    for name, digest in pins["files"].items():
        assert name in ("batch", "single")
        states[name] = np.frombuffer(read(control / "rows" / (name + ".f32"), digest), "<f4")
    assert np.array_equal(states["batch"], field(packed, "00.kda.recurrent_state", True, 148))
    out["intervention"] = {}
    for version, run in [("before", old), ("after", candidate)]:
        state = field(run, "00.kda.recurrent_state", False, 148)
        out["intervention"][version] = {key: stats(state, v) for key, v in states.items()}
    out["reconstruction"] = contrast(packed, candidate)
    for run, label, p in [(packed, "packed", True), (candidate, "rust", False)]:
        scores = field(run, "10.moe.corrected", p)
        ids = field(run, "10.route.ids", p).tolist()
        assert scores.size == 288 and len(set(ids)) == 8
        order = np.lexsort((np.arange(288), -scores))
        cut = order[7:9]
        logits = field(run, "logits", p)
        out[label] = dict(route=ids, cutoff=cut.tolist(), values=scores[cut].tolist(),
                          gap=float(np.float64(scores[cut[0]]) - scores[cut[1]]),
                          at_packed=scores[[178, 183]].tolist(), winner=int(logits.argmax()),
                          scores=logits[[3681, 1156]].tolist(),
                          lead=int(ranks(logits)[3681] - ranks(logits)[1156]))
        if p:
            assert np.argsort(-logits, kind="stable")[:2].tolist() == [3681, 1156]
            assert cut.tolist() == [178, 183]
            out[label]["interval"] = route_margin(scores, ids)
    out["lead_error"] = abs(out["packed"]["lead"] - out["rust"]["lead"])
    forward(candidate / "rows/p0210", packed / "rows/p0210", candidate / "forward.json")
    with (candidate / "attribution.json").open("x") as fp:
        json.dump(out, fp, allow_nan=False)


if __name__ == "__main__":
    if not __debug__ or len(sys.argv) != 4:
        raise SystemExit("expected REGRESSION_DIR CANDIDATE_RUN ACCEPTED_TEACHER_RUN")
    evaluate(*map(Path, sys.argv[1:]))
