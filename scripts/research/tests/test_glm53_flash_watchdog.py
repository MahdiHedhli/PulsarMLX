"""Synthetic watchdog decisions and process-local diagnostic cleanup."""
import contextlib
import importlib.util
import io
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

DOG = Path(__file__).resolve().parents[1] / "glm53_flash/dogfood"


def module(name):
    spec = importlib.util.spec_from_file_location(name, DOG / (name + ".py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


wd = module("watchdog")
GIB = wd.GIB


def sample(t=0, pressure=1, swap=0, compressor=0, anon=0):
    return dict(t=t, pressure_level=pressure, swap_bytes=73 * GIB + swap,
                compressor_bytes=5 * GIB + compressor, anonymous_bytes=17 * GIB + anon,
                wired_bytes=10 * GIB, memsize_bytes=32 * GIB, free_gib=0, free_pct=0)


class Watchdog(unittest.TestCase):
    def run_wd(self, *samples):
        with tempfile.TemporaryDirectory() as d:
            feed, status, log = (Path(d) / n for n in ("feed", "status", "log"))
            feed.write_text(json.dumps(samples))
            with patch.object(wd.os, "kill", side_effect=AssertionError("real signal")):
                rc = wd.main(["--synthetic", str(feed), "--status", str(status), "--log", str(log)])
            result = json.loads(status.read_text())
            self.assertEqual(sum(json.loads(s)["event"] == "trigger"
                                 for s in log.read_text().splitlines()), int(rc == 1))
            self.assertFalse((Path(d) / "status.tmp").exists())
            return rc, result

    def test_prompt_wall_and_stall(self):
        self.assertEqual(wd.prompt_seconds(88, 9.976785027666667), 1800)
        self.assertEqual(wd.prompt_seconds(222, 10), 4440)
        quiet = b"serving prefill start 24\n"
        mark = (len(quiet), 0)
        wd.check_progress(720, 0, mark, quiet, 0, True)
        with self.assertRaises(RuntimeError):
            wd.check_progress(600, 0, mark, quiet, 0, False)
        done = quiet+b"prefill populated 24\n"
        last, mark = wd.check_progress(721, 0, mark, done, 0, True)
        self.assertEqual(last,721)
        last, mark = wd.check_progress(732, last, mark, done, 1, True)
        wd.check_progress(1331, last, mark, done, 1, True)
        with self.assertRaises(RuntimeError):
            wd.check_progress(1332, last, mark, done, 1, True)

    def test_pressure_only_admission(self):
        for level in [2, 4]:
            self.assertEqual(self.run_wd(sample(pressure=level))[0], 3)
        rc, result = self.run_wd(sample(), sample(1, anon=GIB))
        self.assertEqual(rc, 0)
        self.assertEqual(result["baseline"]["available_bytes"], 0)
        self.assertEqual(result["sample"]["available_bytes"], -GIB)

    def test_swap_and_compressor_strict_fixed_baseline(self):
        for name, limit in [("swap", GIB), ("compressor", 4 * GIB)]:
            feed = [sample(), sample(1, **{name: -GIB}), sample(90, **{name: limit})]
            self.assertEqual(self.run_wd(*feed)[0], 0)
            rc, result = self.run_wd(*feed, sample(180, **{name: limit + 1}))
            self.assertEqual(rc, 1)
            self.assertIn(name, result["trigger"])
            self.assertEqual(result["sample"][name + "_growth_bytes"], limit + 1)

    def test_sustained_warning_resets_and_critical_is_immediate(self):
        feed = [sample(), sample(1, 2), sample(5.999, 2), sample(6), sample(7, 2),
                sample(11.999, 2)]
        self.assertEqual(self.run_wd(*feed)[0], 0)
        rc, result = self.run_wd(*feed, sample(12, 2))
        self.assertEqual(rc, 1)
        self.assertIn("5 seconds", result["trigger"])
        rc, result = self.run_wd(sample(), sample(0.1, 4))
        self.assertEqual(rc, 1)
        self.assertIn("level 4", result["trigger"])

    def test_leak_is_a_finding_only(self):
        for delta in [0, GIB, GIB + 1]:
            with patch.object(wd.time, "sleep") as sleep, patch.object(
                    wd, "read_vm_stat", return_value=sample(10, 4, swap=8*GIB, anon=delta)):
                result = wd.after_cleanup(sample())
            sleep.assert_called_once_with(10)
            self.assertEqual(result["delta_bytes"], delta)
            self.assertEqual(result["leak_finding"], delta > GIB)
            self.assertIsNone(wd.admission(sample(anon=delta, swap=8*GIB)))

    def test_packed_cleanup_success_and_failure(self):
        packed = module("capture_packed")
        for failure in [False, True]:
            mx = types.ModuleType("mlx.core")
            mx.synchronize, mx.clear_cache = Mock(), Mock()
            mlx = types.ModuleType("mlx")
            mlx.core = mx
            with tempfile.TemporaryDirectory() as d, patch.dict(sys.modules, {"mlx": mlx, "mlx.core": mx}), \
                    patch.object(sys, "path", list(sys.path)), \
                    patch.object(sys, "argv", ["capture_packed", "--g1", "9703", d, d, d, d, d]), \
                    patch.object(sys, "flags", types.SimpleNamespace(isolated=1, no_site=1, optimize=0)), \
                    patch.object(packed.os, "umask"), patch.object(packed, "capture") as run:
                if failure:
                    run.side_effect = ValueError("primary")
                    mx.synchronize.side_effect = RuntimeError("secondary")
                    with self.assertRaisesRegex(ValueError, "primary"), contextlib.redirect_stderr(io.StringIO()):
                        packed.main()
                else:
                    packed.main()
                mx.synchronize.assert_called_once_with()
                mx.clear_cache.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
