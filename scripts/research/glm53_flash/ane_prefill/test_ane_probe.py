"""Offline tests for the Flash projection's file and numerical boundaries."""

import hashlib
import json
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import numpy as np

import ane_flash_fixture as flash
from ane_probe import numerical_check


class FlashFixtureTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.shard = self.root / "weights.safetensors"
        self.module = "language_model.model.layers.3.mlp.shared_experts.gate_proj"
        self.config = {
            "text_config": {"model_type": "glm5_next_text", "hidden_size": 4096,
                            "moe_intermediate_size": 2048, "n_shared_experts": 1,
                            "n_routed_experts": 288},
            "quantization": {"bits": 4, "group_size": 64, self.module: {"bits": 8, "group_size": 64}},
        }
        self.index = {"weight_map": {f"{self.module}.{p}": self.shard.name
                                     for p in ("weight", "scales", "biases")}}
        self.write_metadata()

    def write_metadata(self):
        for filename, data in (("config.json", self.config), ("model.safetensors.index.json", self.index)):
            (self.root / filename).write_text(json.dumps(data))

    def test_only_reads_header_and_selected_ranges(self):
        # Interleave an unrelated tensor between two selected tensors. The on-disk
        # order differs from the loader's requested order to catch sequential reads.
        header, payload, expected_ranges, expected_digests = {}, bytearray(), {}, {}
        for part, dtype, shape, byte, size in (
            ("biases", "BF16", [2048, 64], 1, 262144),
            ("other", "U8", [512], 2, 512),
            ("weight", "U32", [2048, 1024], 3, 8388608),
            ("scales", "BF16", [2048, 64], 4, 262144),
        ):
            tensor = bytes([byte]) * size
            start = len(payload)
            payload.extend(tensor)
            key = f"{self.module}.{part}" if part != "other" else "unrelated"
            header[key] = {"dtype": dtype, "shape": shape, "data_offsets": [start, len(payload)]}
            if part != "other":
                expected_ranges[part] = (start, size)
                expected_digests[part] = hashlib.sha256(tensor).hexdigest()
        raw_header = json.dumps(header).encode()
        base = 8 + len(raw_header)
        self.shard.write_bytes(len(raw_header).to_bytes(8, "little") + raw_header + payload)

        original_open = Path.open
        reads = []

        @contextmanager
        def trace_open(path, *args, **kwargs):
            with original_open(path, *args, **kwargs) as handle:
                if path != self.shard:
                    yield handle
                    return
                original_read = handle.read

                def tracked_read(size=-1):
                    reads.append((handle.tell(), size))
                    return original_read(size)

                with patch.object(handle, "read", tracked_read):
                    yield handle

        with patch.object(Path, "open", trace_open):
            arrays, info = flash._read_triplet(self.root)
        self.assertCountEqual(reads, [(0, 8), (8, len(raw_header))] +
                              [(base + start, size) for start, size in expected_ranges.values()])
        self.assertEqual((info["module"], info["bits"], info["group_size"]), (self.module, 8, 64))
        for part, digest in expected_digests.items():
            self.assertEqual(info["tensors"][part]["sha256"], digest)
            self.assertEqual(hashlib.sha256(arrays[part]).hexdigest(), digest)
        np.testing.assert_array_equal(flash._bf16_to_f32(np.array([0x3f80, 0xbf00], dtype="<u2")),
                                      [1.0, -0.5])

    def test_wrong_affine_override_is_refused(self):
        for key, value in (("bits", 4), ("group_size", 32), ("mode", "mxfp8")):
            with self.subTest(key=key):
                self.config["quantization"][self.module] = {"bits": 8, "group_size": 64, key: value}
                self.write_metadata()
                with self.assertRaisesRegex(ValueError, "affine override"):
                    flash._read_triplet(self.root)

    def test_external_shard_reference_is_refused(self):
        for bad in ("../weights.safetensors", "/outside/weights.safetensors"):
            with self.subTest(shard=bad):
                self.index["weight_map"][f"{self.module}.weight"] = bad
                self.write_metadata()
                with self.assertRaisesRegex(ValueError, "invalid shard entry"):
                    flash._read_triplet(self.root)


class NumericalTests(unittest.TestCase):
    def test_exact_combined_tolerance_is_inclusive(self):
        reference = np.array([-2, 0, 2], dtype=np.float32)
        observed = np.array([-2.375, 0.125, 2.375], dtype=np.float32)
        self.assertTrue(numerical_check(observed, reference, 0.125, 0.125)["passed"])
        observed[-1] = np.nextafter(observed[-1], np.float32(np.inf))
        result = numerical_check(observed, reference, 0.125, 0.125)
        self.assertFalse(result["passed"])
        self.assertEqual(result["elements_outside_tolerance"], 1)
        self.assertGreater(result["max_abs_error"], 0.375)

    def test_rejects_shape_mismatch_and_nonfinite_values(self):
        for value, ref, reason in (([1], [[1]], "shape mismatch"),
                                   ([np.nan], [0], "nonfinite value"),
                                   ([0], [np.inf], "nonfinite value")):
            with self.subTest(reason=reason, value=value):
                result = numerical_check(value, np.array(ref), 0, 0)
                self.assertFalse(result["passed"])
                self.assertEqual(result["reason"], reason)


class SharedBlockTests(unittest.TestCase):
    def test_clamps_and_row_comparison(self):
        from ane_shared_block import compare, dense_reference

        x = np.array([12, -12], dtype=np.float16).reshape(1, 1, 1, 2)
        weights = {role: np.ones((1, 1), dtype=np.float16) for role in ("gate", "up", "down")}
        output, counts = dense_reference(x, weights, 10)
        expected = np.array([100 / (1 + np.exp(-10.0)), 120 / (1 + np.exp(12.0))])
        np.testing.assert_allclose(output.ravel(), expected, rtol=1e-6)
        self.assertEqual(counts, {"gate_above_limit": 1, "gate_below_negative_limit_unclamped": 1,
                                  "up_outside_limits": 2})
        changed = output.copy()
        changed[0, 0, 0, 1] += 1.0
        result = compare(changed, output, 0.01, 0.01)
        self.assertFalse(result["passed"])
        self.assertEqual(result["token_positions_outside_tolerance"], 1)
        self.assertEqual(result["max_abs_location_b_c_h_s"], [0, 0, 0, 1])


if __name__ == "__main__":
    unittest.main()
