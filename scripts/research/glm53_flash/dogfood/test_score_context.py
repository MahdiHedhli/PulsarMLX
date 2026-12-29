"""Synthetic offline checks of the context comparator."""
from contextlib import ExitStack
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

import score_context as score


def put_json(path, data):
    path.write_text(json.dumps(data))


def put_tensor(folder, files, name, values, packed=False):
    values = np.asarray(values, "<u4" if name.endswith(".u32") else "<f4")
    raw = values.tobytes()
    (folder / name).write_bytes(raw)
    files[name] = dict(bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest())
    if packed:
        files[name]["shape"] = list(values.shape)


class ContextTest(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.packed, self.rust = root / "packed", root / "rust"
        self.packed.mkdir()
        self.rust.mkdir()
        prompt, forced = [3, 4, 5, 6, 7, 8], [2, 3]
        digest = hashlib.sha256(np.asarray(prompt, "<u4").tobytes()).hexdigest()
        stack.enter_context(patch.multiple(
            score, CONTEXT_HASH=digest, ENDS=(3, 5, 6), HEADS=(3, 5),
            PROMPT_LENGTH=6, CONTINUATIONS=2, LAYERS=4, VOCAB=16, TOPK=4,
            state_sizes=lambda layer, end: {"state": 2},
        ))
        put_json(self.packed / "context.json", dict(
            prompt=prompt, forced=forced, ends=[3, 5, 6], heads=[3, 5], input_sha256=digest,
        ))
        start = 0
        route = list(range(8))
        for end in (3, 5, 6, 7, 8):
            for pos in range(start, end):
                name = f"p{pos:04}"
                rdir = self.rust / name
                rdir.mkdir()
                common = dict(position=pos, input_id=(prompt + forced)[pos], routes=[route])
                r = dict(
                    **common, mode="native", complete=True, shutdown_ok=True, prompt_id=digest,
                    exact_ties=[], exact_tie_count=0, files={},
                )
                if end - start == 1:
                    r["elapsed_ns"] = 1
                else:
                    r["prefill_rows"] = end - start
                if pos == 0:
                    r["exact_ties"] = [dict(
                        input=digest, position=pos, layer=3, tied_ids=[7, 8],
                        selected_tied=[7], provider_ids=route,
                    )]
                    r["exact_tie_count"] = 1
                if pos == end - 1:
                    pdir = self.packed / name
                    pdir.mkdir()
                    winner = 3 if end == 7 else 2
                    p = dict(**common, start=start, end=end, winner=winner, files={})
                    pa = np.zeros(16, "<f4")
                    pa[winner] = 1
                    pa[1] = 0.9921875 if end == 3 else 0.5
                    ra = pa.copy()
                    if end == 3:
                        ra[1] = 1.015625
                        r["routes"] = [[*route[:-1], 8]]
                    self.write_row(pdir, p, end, pa, packed=True)
                    self.write_row(rdir, r, end, ra)
                else:
                    put_json(rdir / "index.json", r)
            start = end

    def write_row(self, folder, manifest, end, logits, packed=False):
        files = manifest["files"]
        put_tensor(folder, files, "logits.f32", logits, packed)
        if not packed:
            put_tensor(folder, files, "winner.u32", [logits.argmax()])
        for layer in range(score.LAYERS):
            put_tensor(folder, files, f"{layer:02}.state.offset.f32", [end], packed)
            put_tensor(folder, files, f"{layer:02}.state.f32", [1, 2 if packed else 3], packed)
        if end > score.TOPK:
            tail = end % score.POOL
            selected = [*range(score.TOPK), *range(end - tail, end)]
            put_tensor(folder, files, "03.mla.selected.f32", selected, packed)
        put_json(folder / "index.json", manifest)

    def test_complete_capture_scoring(self):
        report = score.compare(self.packed, self.rust)
        self.assertTrue(report["summary"]["A"])
        self.assertEqual(report["summary"]["near"], 1)
        self.assertEqual(report["summary"]["exact_tie_count"], 1)
        self.assertEqual(report["summary"]["different_route_positions"], 1)
        self.assertEqual(report["teacher_origin"], dict(end=6, packed_winner=2))
        self.assertEqual([r["end"] for r in report["rows"]], [3, 5, 7, 8])
        first = report["rows"][0]
        self.assertEqual(first["lead_error"], 4)
        self.assertEqual(first["route_differences"][3], dict(packed_only=[7], rust_only=[8]))
        self.assertEqual(first["states"][0]["state"]["unequal"], 1)

    def test_wrong_input_even_at_an_unscored_rust_position(self):
        path = self.rust / "p0000" / "index.json"
        row = json.loads(path.read_bytes())
        row["input_id"] += 1
        put_json(path, row)
        with self.assertRaisesRegex(ValueError, "Rust identity"):
            score.compare(self.packed, self.rust)

    def test_rejects_bad_tensor_digest(self):
        path = self.rust / "p0004" / "03.mla.selected.f32"
        path.write_bytes(b"\0" * path.stat().st_size)
        with self.assertRaisesRegex(ValueError, "wrong digest"):
            score.compare(self.packed, self.rust)

    def test_rejects_padding_future_positions_and_split_groups(self):
        for wrong in ([0, 1, 2, 3, -1], [0, 1, 2, 3, 5], [0, 1, 2, 4, 3]):
            with self.assertRaisesRegex(ValueError, "invalid causal index selection"):
                score.selection(np.asarray(wrong), 5)
        with self.assertRaisesRegex(ValueError, "invalid complete index pools"):
            score.selection(np.asarray([1, 2, 3, 4]), 8)

    def test_forced_input_must_be_the_previous_packed_winner(self):
        folder = self.packed / "p0005"
        row = json.loads((folder / "index.json").read_bytes())
        row["winner"] = 4
        logits = np.zeros(16, "<f4")
        logits[4] = 1
        self.write_row(folder, row, 6, logits, packed=True)
        with self.assertRaisesRegex(ValueError, "wrong packed teacher input"):
            score.compare(self.packed, self.rust)

    def test_clear_gate_failure_is_scored(self):
        folder = self.rust / "p0004"
        path = folder / "index.json"
        row = json.loads(path.read_bytes())
        logits = np.zeros(16, "<f4")
        logits[1], logits[2] = 2, 1
        self.write_row(folder, row, 5, logits)
        report = score.compare(self.packed, self.rust)
        self.assertFalse(report["summary"]["A"])
        self.assertEqual(report["summary"]["bad_ends"], [5])

    def test_second_place_passes_only_below_the_frozen_threshold(self):
        # Leads in BF16 steps at one. A third token never passes, even on a tie.
        for lead, chosen, accepted in ((9, 1, True), (10, 1, False), (10, 2, True), (0, 7, False)):
            with self.subTest(lead=lead, chosen=chosen):
                row = json.loads((self.packed / "p0004" / "index.json").read_bytes())
                logits = np.zeros(16, "<f4")
                logits[2], logits[1] = 1 + lead / 128, 1
                row["winner"] = int(logits.argmax())
                self.write_row(self.packed / "p0004", row, 5, logits, packed=True)
                row = json.loads((self.rust / "p0004" / "index.json").read_bytes())
                logits = np.zeros(16, "<f4")
                logits[chosen] = 1
                self.write_row(self.rust / "p0004", row, 5, logits)
                report = score.compare(self.packed, self.rust)
                result = report["rows"][1]
                self.assertEqual(report["summary"]["near"], 1 + (lead < 10))
                self.assertEqual(result["packed_lead"], lead)
                self.assertEqual(result["accepted"], accepted)

    def test_refuses_incomplete_or_foreign_rust_rows(self):
        path = self.rust / "p0001" / "index.json"
        original = json.loads(path.read_bytes())
        for wrong in (
            dict(mode="diagnostic"), dict(complete=False), dict(shutdown_ok=False),
            dict(prompt_id="0" * 64), dict(position=2),
        ):
            with self.subTest(wrong=wrong):
                put_json(path, {**original, **wrong})
                with self.assertRaisesRegex(ValueError, "Rust identity"):
                    score.compare(self.packed, self.rust)
        put_json(path, original)
        (self.rust / "p0008").mkdir()
        with self.assertRaisesRegex(ValueError, "missing or unexpected"):
            score.compare(self.packed, self.rust)


if __name__ == "__main__":
    unittest.main()
