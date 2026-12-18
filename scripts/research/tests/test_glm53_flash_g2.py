"""Boundary cases for the fixed D-C grade (no model or input files)."""
import importlib.util
from pathlib import Path
import unittest

SOURCE = Path(__file__).resolve().parents[1] / "glm53_flash/dogfood/score_g2.py"
spec = importlib.util.spec_from_file_location("score_g2", SOURCE)
grade = importlib.util.module_from_spec(spec)
spec.loader.exec_module(grade)


class Hybrid(unittest.TestCase):
    def test_exact_threshold_is_clear(self):
        self.assertEqual(grade.T, 10)
        self.assertTrue(grade.admissible(10, [20, 31], 20))
        self.assertFalse(grade.admissible(10, [20, 31], 31))
        self.assertTrue(grade.admissible(9, [20, 31], 31))
        self.assertFalse(grade.admissible(0, [20, 31], 44))

    def test_only_first_free_difference_controls_b(self):
        ref = [dict(ids=[20, 31], lead=9), dict(ids=[5, 6], lead=10)]
        self.assertEqual(grade.first_change(ref, [20, 5]), (None, True))
        self.assertEqual(grade.first_change(ref, [31, 999]), (0, True))
        self.assertEqual(grade.first_change(ref, [999, 5]), (0, False))
        self.assertEqual(grade.first_change(ref, [20, 6]), (1, False))
        self.assertEqual(grade.first_change(ref, [20]), (None, False))

    def test_stop_rule(self):
        for token in (154820, 154827, 154829):
            self.assertEqual(grade.finish([123, token], 64), "terminal")
            with self.assertRaises(AssertionError):
                grade.finish([token, 123], 64)
        for count in (32, 64):
            self.assertEqual(grade.finish([123] * count, count), "length")
            with self.assertRaises(AssertionError):
                grade.finish([123] * (count-1), count)


if __name__ == "__main__":
    unittest.main()
