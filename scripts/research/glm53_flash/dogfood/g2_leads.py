"""Freeze D-C lead error calibration on the reviewed H2 G1 pairs."""
import hashlib
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from score_g1 import score, np


def rank(u):
    # Exactly the signed ordering in score_g1, including the shared zero.
    return np.where(u >= 32768, 32768 - u.astype(np.int32), u.astype(np.int32))


def main():
    assert not sys.flags.optimize
    root = Path(sys.argv[2])
    assert root.name == "g1-h2"
    plan = json.loads(Path(__file__).with_name("g1_h2.json").read_bytes())
    rows = []
    for literal, token in plan["primary"]:
        old = score(root, token)
        assert old["match"] and not old["near_tie"]
        ids = old["packed"]["ids"]
        path = root / f"rust-{token}-local" / "rows"
        data = (path / "logits.f32").read_bytes()
        digest = json.loads((path / "index.json").read_bytes())["files"]["logits.f32"]["sha256"]
        assert hashlib.sha256(data).hexdigest() == digest
        values = np.frombuffer(data, "<u4")[ids]
        assert (values & 65535 == 0).all()
        a, b = rank(values >> 16)
        lead = int(a - b)
        rows.append(dict(literal=literal, input=token, ids=ids, rust=lead,
                         packed=old["margin"], error=abs(lead-old["margin"])))
    assert len(rows) == 8
    threshold = max(2, max(r["error"] for r in rows)+2)
    print(json.dumps(dict(candidate=plan["candidate_sha256"], calibration=rows,
                          T=threshold, stop=threshold > 12)))


if __name__ == "__main__":
    main()
