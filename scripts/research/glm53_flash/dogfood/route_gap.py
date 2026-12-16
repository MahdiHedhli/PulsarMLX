"""D-C first route flip, offline, paired cold dumps only."""
import hashlib
import json
from pathlib import Path
import sys

sys.path.append(sys.argv[1])
sys.path.insert(0, sys.argv[2])
import numpy as np
from studio017_ref_criteria import route_margin


def load(root, rust):
    index = json.loads((root / "index.json").read_bytes())
    def read(key):
        ids = key.endswith(".ids")
        suffix = (".u32" if ids else ".f32") if rust else ".bin"
        name = key + suffix
        raw = (root / name).read_bytes()
        if rust:
            digest = index["files"][name]["sha256"]
            dtype = "<u4" if ids else "<f4"
        else:
            shapes, digest = index["files"][key]
            (shape, dtype, n), = shapes
            assert len(raw) == n
        assert hashlib.sha256(raw).hexdigest() == digest
        if dtype == "bf16":
            return (np.frombuffer(raw, "<u2").astype("<u4") << 16).view("<f4")
        return np.frombuffer(raw, dtype)
    return index, read


def delta(a, b, width):
    assert a.size == b.size == width and np.isfinite(a).all() and np.isfinite(b).all()
    diff = a.astype("f8") - b.astype("f8")
    i = int(np.argmax(np.abs(diff)))
    return dict(unequal=int(np.count_nonzero(diff)), max_abs=abs(float(diff[i])),
                signed_at_max=float(diff[i]), max_signed=float(diff.max()), index=i)


def check(left, right):
    r, rust = load(left, True)
    p, packed = load(right, False)
    assert r["input_id"] == p["input_id"] and r["complete"] and r["shutdown_ok"]
    result = dict(token=r["input_id"], classification="NO_FLIP", later=[])
    for layer in range(3, 45):
        key = f"{layer:02}."
        ri, pi = [fn(key+"route.ids").tolist() for fn in (rust, packed)]
        assert len(ri) == len(pi) == len(set(ri)) == len(set(pi)) == 8
        if set(ri) == set(pi):
            continue
        if "first" in result:
            result["later"].append(layer)
            continue
        a, b = [fn(key+"moe.corrected") for fn in (rust, packed)]
        margin = route_margin(b, pi)
        route_margin(a, ri)
        eighth, ninth = np.lexsort((np.arange(288), -b))[7:9].tolist()
        logits = [float(b[eighth]), float(b[ninth])]
        operand = key + "moe.input"
        result.update(first=layer, experts=[eighth, ninth], packed=logits,
                      rust=[float(a[eighth]), float(a[ninth])], gap=logits[0]-logits[1],
                      robust_gap=margin["robust_lower_gap"], scores=delta(a,b,288),
                      router=delta(rust(operand),packed(operand),4096)
                      if operand in p["files"] and operand+".f32" in r["files"] else None,
                      classification="DEFECT" if margin["eligible"] else "TIE")
    return result


if __name__ == "__main__":
    assert not sys.flags.optimize
    for i in range(3, len(sys.argv), 2):
        print(json.dumps(check(Path(sys.argv[i]), Path(sys.argv[i+1])),allow_nan=False))
