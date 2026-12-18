"""D-C scoring of local G2 records. Inputs stay on the Studio."""
import hashlib
import json
from pathlib import Path
import sys

T = 10
EOS = {154820, 154827, 154829}
LENGTHS = [25, 47, 159, 61, 25, 149]


def load(p):
    return json.loads(p.read_bytes())


def finish(tokens, cap):
    assert 0 < len(tokens) <= cap and not EOS.intersection(tokens[:-1])
    if tokens[-1] in EOS:
        return "terminal"
    assert len(tokens) == cap
    return "length"


def admissible(lead, ids, choice):
    return choice == ids[0] or (lead < T and choice == ids[1])


def first_change(reference, free):
    for i, (r, x) in enumerate(zip(reference, free)):
        if x != r["ids"][0]:
            return i, admissible(r["lead"], r["ids"], x)
    return None, len(reference) == len(free)


def read_row(folder, idx, packed):
    import numpy as np
    key = "logits" if packed else "logits.f32"
    data = (folder / ("logits.bin" if packed else key)).read_bytes()
    record = idx["files"][key]
    if packed:
        dims, digest = record
        assert dims == [[[1, 1, 154880], "bf16", 309760]] and len(data) == 309760
        u = np.frombuffer(data, "<u2").astype("<u4")
    else:
        digest = record["sha256"]
        assert record["bytes"] == len(data) == 619520
        raw = np.frombuffer(data, "<u4")
        assert not (raw & 65535).any()
        u = raw >> 16
    assert hashlib.sha256(data).hexdigest() == digest
    scores = (u << 16).view("<f4")
    assert np.isfinite(scores).all()
    # Same monotone coordinates as score_g1, including signed zeros.
    rank = np.where(u >= 32768, 32768 - u.astype(np.int32), u.astype(np.int32))
    ids = np.argsort(-scores, kind="stable")[:2].tolist()
    if packed:
        assert idx["top"] == dict(ids=ids, values=scores[ids].tolist())
    else:
        winner = (folder / "winner.u32").read_bytes()
        assert len(winner) == 4 and hashlib.sha256(winner).hexdigest() == idx["files"]["winner.u32"]["sha256"]
        assert ids[0] == int.from_bytes(winner, "little")
    return ids, rank


def closed(run):
    timing = load(run / "timing.json")
    assert timing["returncode"] == 0 and not timing["guard_error"] and not timing["watchdog_stop"]
    assert timing["reaped"] and timing["remaining_group"] == [] and timing["scratch_removed"]
    assert "settled" in timing and timing["observations"]
    assert timing["policy"] == "PULSAR-MEMORY-GUARD-AMENDMENT-20261215-01"
    return timing


def read_run(run, spec, mode, reference=None):
    timing = closed(run)
    prompt, cap, case = spec["prompt"], spec["count"], spec["case"]
    assert cap in (32,64) and len(prompt)==LENGTHS[case] and 0<=case<6
    assert all(0<=x<154880 for x in prompt)
    packed = mode == "packed"
    if packed:
        assert set(spec["terminal"]) == EOS and spec["prefill"] == len(prompt)-1
    root = run/"rows"
    positions = sorted(root.glob("p*"))
    tokens, records = [], []
    for i, folder in enumerate(positions, len(prompt)-1 if packed else 0):
        assert folder.name == f"p{i:04}"
        idx = load(folder/"index.json")
        assert idx["position"] == i
        if packed:
            assert len(idx["offsets"])==45 and set(idx["offsets"].values())=={i+1}
        else:
            assert idx["complete"] and idx["shutdown_ok"]
        if i<len(prompt):
            expected = prompt[i]
        else:
            expected = (tokens if mode=="free" else spec["tokens"])[i-len(prompt)]
        assert idx["input_id"] == expected
        if i<len(prompt)-1:
            continue
        ids, rank = read_row(folder,idx,packed)
        j = len(tokens)
        routes=idx["routes"]
        assert len(routes)==42 and all(len(r)==len(set(r))==8 and all(0<=x<288 for x in r) for r in routes)
        tokens.append(ids[0])
        rec = dict(ids=ids, index=j)
        if packed:
            assert idx["top"]==spec["top"][j]
            rec.update(routes=routes, lead=int(rank[ids[0]]-rank[ids[1]]))
        elif j < len(reference):
            ref = reference[j]
            a,b = ref["ids"]
            lead = int(rank[a]-rank[b])
            changes = [k for k,(r,s) in enumerate(zip(routes,ref["routes"]),3) if set(r)!=set(s)]
            rec.update(lead=lead, error=abs(lead-ref["lead"]), different_layers=changes,
                       accepted=admissible(ref["lead"], ref["ids"],ids[0]))
        records.append(rec)
    if packed:
        assert tokens==spec["tokens"] and len(tokens)==len(spec["top"])
        assert finish(tokens,cap)==spec["reason"]
    elif mode=="teacher":
        assert len(tokens)==len(spec["tokens"])
    else:
        stop = load(positions[-1]/"stop.json")
        assert stop==dict(positions=len(tokens),reason=finish(tokens,cap))
    # Include prefill, loading and all capture overhead; exclude the 10 s settling period.
    return records, dict(count=len(tokens), seconds=timing["elapsed"],
                         positions_per_s=len(tokens)/timing["elapsed"],
                         settled_delta=timing["settled"]["delta_bytes"],
                         leak_finding=timing["settled"]["leak_finding"])


def compare(packed, teacher, free):
    spec=load(packed/"rows/sequence.json")
    ref,rp=read_run(packed,spec,"packed")
    forced,rt=read_run(teacher,spec,"teacher",ref)
    greedy,rg=read_run(free,spec,"free",ref)
    tokens=[x["ids"][0] for x in greedy]
    i,b=first_change(ref,tokens)
    near=sum(x["lead"]<T for x in ref)
    bad=[x["index"] for x in forced if not x["accepted"]]
    summary=dict(case=spec["case"], T=T, clear=len(ref)-near, near=near,
                 A=not bad,B=b,C=True,bad=bad,first_change=i,
                 max_lead_error=max(x["error"] for x in forced),
                 different_route_positions=sum(bool(x["different_layers"]) for x in forced),
                 packed=rp,teacher=rt,free=rg,free_stop=finish(tokens,spec["count"]),
                 packed_stop=spec["reason"],tail_after_first=0 if i is None else len(tokens)-i-1)
    return dict(summary=summary, reference=[{k:r[k] for k in ("ids","index","lead")} for r in ref],
                teacher=forced,free=greedy)


if __name__ == "__main__":
    assert not sys.flags.optimize
    sys.path.append(sys.argv[1])
    result=compare(*map(Path,sys.argv[2:5]))
    with Path(sys.argv[5]).open("x") as out:
        json.dump(result,out,allow_nan=False)
    print(json.dumps(result["summary"],allow_nan=False))
