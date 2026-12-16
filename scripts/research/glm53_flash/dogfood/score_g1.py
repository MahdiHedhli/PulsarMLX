"""Summarize complete G1 pairs in the fixed substitution order."""
import hashlib
import json
from pathlib import Path
import sys

sys.path.append(sys.argv[1])
import numpy as np


def ranked(row, other):
    first, second = np.argsort(-row, kind="stable")[:2]
    i = [int(first), int(second)]
    r = row[i].astype(np.float64)
    return dict(ids=i, values=r.tolist(), delta=(r - other[i]).tolist())


def packed_name(root, t):
    # Preserve the stopped 18 GiB attempt for 785. Score its fresh run only.
    return "packed-785-12g" if root.name == "g1" and t == 785 else f"packed-{t}"


def score(root, t):
    summaries = []
    for name in [f"rust-{t}-local", packed_name(root, t)]:
        parent = root / name
        timing = json.loads((parent / "timing.json").read_bytes())
        assert timing["returncode"] == 0 and timing["reaped"] and not timing["remaining_group"]
        assert not timing["guard_error"] and not timing["watchdog_stop"]
        obs = timing["observations"]
        # Both Hello runs and the Rust 785 run preceded the operator amendment.
        floor = 18 if root.name == "g1" and (t == 9703 or name == "rust-785-local") else 12
        if floor == 12:
            assert timing["free_floor_GiB"] == floor
            assert timing["authority_sha256"] == "ee1394af12c06c2bebefc98f68c4a3c58d59a27b7ce67f98aad576c9b9416ecf"
        assert obs and all(s[1] == 1 and s[2] >= floor for s in obs)
        assert all(b[3] <= a[3] and b[4] <= a[4] for a, b in zip(obs, obs[1:]))
        rows = parent / "rows"
        meta = json.loads((rows / "index.json").read_bytes())
        assert meta["input_id"] == t
        def read(key, h):
            raw = (rows / key).read_bytes()
            assert hashlib.sha256(raw).hexdigest() == h
            return raw
        if name.startswith("rust"):
            assert meta["complete"] and meta["shutdown_ok"] and len(meta["routes"]) == 42
            def rust(key):
                return read(key, meta["files"][key]["sha256"])
            a = np.frombuffer(rust("logits.f32"), "<f4")
            rid = int.from_bytes(rust("winner.u32"), "little")
            assert rid == int(a.argmax())
        else:
            assert meta["mode"] == "g1"
            dims, h = meta["files"]["logits"]
            assert dims == [[[1, 1, 154880], "bf16", 309760]]
            u = np.frombuffer(read("logits.bin",h), "<u2").astype("<u4")
            b = (u << 16).view("<f4")
            assert int(b.argmax()) == meta["winner"]
        summaries.append(meta["elapsed_ns"])
    assert a.size == b.size == 154880 and np.isfinite(a).all() and np.isfinite(b).all()
    p = ranked(b,a)
    p["delta"] = [-v for v in p["delta"]]
    rank = np.where(u >= 32768, 32768 - u.astype(np.int32), u.astype(np.int32))
    step = int(rank[p["ids"][0]] - rank[p["ids"][1]])
    return dict(input=t, rust=ranked(a,b), packed=p, margin=step,
                match=rid == meta["winner"], near_tie=step<2, ns=summaries)


def main():
    root = Path(sys.argv[2])
    assert not sys.flags.optimize
    plan_file = {"g1": "g1_inputs.json", "g1-h2": "g1_h2.json"}[root.name]
    plan = json.loads(Path(__file__).with_name(plan_file).read_bytes())
    reserve = iter(plan["reserve"])
    accepted = []
    for literal,t in plan["primary"]:
        while True:
            if not (root / packed_name(root, t) / "timing.json").exists():
                print("next",literal,t)
                return
            row = score(root,t)
            print(json.dumps(row))
            if not row["near_tie"]:
                accepted.append(row["match"])
                break
            choice = next(reserve,None)
            if choice is None:
                print("insufficient eligible inputs")
                return
            literal,t = choice
    print("greedy parity",sum(accepted),"/",len(accepted))


if __name__ == "__main__":
    main()
