"""Compare single-position dumps in graph witness order. Operates on local files only."""
import hashlib
import json
from pathlib import Path
import sys

if __name__ == "__main__":
    sys.path.append(sys.argv[1])
import numpy as np


def read(path, digest):
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("damaged capture")
    return data


def ranks(a):
    # BF16 round-to-nearest-even, monotone across sign and both zeros coincide.
    u = np.asarray(a, dtype="<f4").view("<u4")
    h = ((u + 32767 + ((u >> 16) & 1)) >> 16).astype(np.int32)
    return np.where(h >= 32768, 32768 - h, h)


def main(rust, packed, dest):
    r, p = [json.loads((x / "index.json").read_bytes()) for x in (rust, packed)]
    assert r["input_id"] == p["input_id"] and r["complete"] and r["shutdown_ok"]
    def raw(k):
        spec, pin = p["files"][k]
        data = read(packed / (k + ".bin"), pin)
        pos = 0
        pieces = []
        for shape, dt, n in spec:
            a = np.frombuffer(data[pos:pos+n], dtype="<u2" if dt == "bf16" else dt)
            assert len(a) == int(np.prod(shape))
            if dt == "bf16":
                a = (a.astype("<u4") << 16).view("<f4")
            pos += n
            pieces.append(a)
        assert pos == len(data)
        return np.concatenate(pieces)
    def native(k, kind="f32"):
        name = k + "." + kind
        return np.frombuffer(read(rust / name, r["files"][name]["sha256"]),
                             dtype="<u4" if kind == "u32" else "<f4")
    diffs = []
    route_diff = []
    def compare(k):
        ids = k.endswith(".ids")
        a = native(k, "u32" if ids else "f32")
        b = raw(k)
        if ".mhc." in k:
            # The packed HC kernel returns post and comb, keeping pre internal.
            assert (a.size, b.size) == (24,20)
            a = a[4:]
            k += ".post_comb"
        if a.shape != b.shape or not np.isfinite(a).all() or not np.isfinite(b).all():
            raise ValueError("shape/finite " + k)
        ix = np.flatnonzero(a != b)
        dist = np.abs(ranks(a) - ranks(b)) if not ids else None
        err = np.abs(a.astype(np.float64) - b.astype(np.float64))
        stat = dict(key=k, n=int(a.size), unequal=int(ix.size), max_abs=float(err.max()),
                    first=int(ix[0]) if ix.size else None,
                    max_steps=int(dist.max()) if not ids else None)
        if ids:
            assert len(set(a)) == len(set(b)) == 8
            stat["same_set"] = set(a) == set(b)
            if not stat["same_set"]:
                route_diff.append(int(k[:2]))
                stat["rust_only"] = sorted(map(int, set(a) - set(b)))
                stat["packed_only"] = sorted(map(int, set(b) - set(a)))
        diffs.append(stat)
        return a, b
    compare("00.input.embedding")
    for i in range(45):
        layer = f"{i:02}."
        compare(layer+"mhc.attn")
        tags = (["kda.conv_state","kda.recurrent_state","kda.qkv_beta","kda.decay"]
                if layer+"kda.conv_state" in p["files"] else ["mla.latent","mla.indexer"])
        for tag in tags + ["state.offset","attention.output","mhc.ffn"]:
            compare(layer+tag)
        if i >= 3:
            if layer+"moe.input" in p["files"]:
                compare(layer+"moe.input")
            for tag in ("moe.corrected","route.ids","route.weights","route.gap","moe.routed","moe.shared"):
                compare(layer+tag)
        for tag in ("ffn.output","layer.streams"):
            compare(layer+tag)
    compare("45.final.norm")
    a,b=compare("logits")
    assert a.size==154880 and len(diffs)==len(p["files"])==len(r["files"])-1
    rust_id=int.from_bytes(read(rust/"winner.u32",r["files"]["winner.u32"]["sha256"]),"little")
    assert rust_id==int(a.argmax()) and p["winner"]==int(b.argmax())
    def top(x):
        q=np.argsort(-x,kind="stable")[:2]
        return dict(ids=q.tolist(),values=x[q].tolist(),margin_steps=int(np.diff(ranks(x[q]))[0]*-1),
                    rust_minus_packed=(a[q].astype(float)-b[q].astype(float)).tolist())
    result=dict(input_id=r["input_id"],rust=top(a),packed=top(b),route_layers=route_diff,
                first_difference=next((v for v in diffs if v["unequal"]),None),
                first_above_one=next((v for v in diffs if (v["max_steps"] or 0)>1),None),
                first_route=next((v for v in diffs if v.get("same_set") is False),None))
    with dest.open("x") as f:
        json.dump(dict(result,boundaries=diffs),f,allow_nan=False)
    print(json.dumps(result))


if __name__=="__main__":
    main(*map(Path,sys.argv[2:]))
