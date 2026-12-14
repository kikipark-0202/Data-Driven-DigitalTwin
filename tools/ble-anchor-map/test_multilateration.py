"""Verify range-based position estimates with synthetic measurements."""

import math
import unittest

from multilateration import solve_multilateration


ANCHOR_IDS = ("A01", "A02", "A03", "A04")
ANCHOR_XY = ((0, 0), (6, 0), (0, 4), (6, 4))
CENTER_XY = (3, 2)
CENTER_RANGES = (math.sqrt(13),) * 4
OFF_CENTER_XY = (1, 1)
OFF_CENTER_RANGES = tuple(math.sqrt(squared) for squared in (2, 26, 10, 34))
NOISY_RANGES = tuple(
    distance + error for distance, error in zip(OFF_CENTER_RANGES, (0.3, -0.2, 0.4, -0.1))
)
MAX_EXACT_POSITION_ERROR_M = 0.01


class MultilaterationTests(unittest.TestCase):
    def assert_valid_fit(self, result, ids, coordinates, distances):
        self.assertTrue(result.valid, result.failure_reason)
        self.assertIsNone(result.failure_reason)
        self.assertTrue(math.isfinite(result.x))
        self.assertTrue(math.isfinite(result.y))
        self.assertEqual(result.anchor_count, len(ids))
        self.assertEqual(result.anchor_ids_used, ids)
        self.assertEqual(tuple(result.range_residuals_m), ids)

        position = (result.x, result.y)
        expected_residuals = []
        for anchor_id, anchor, distance in zip(ids, coordinates, distances):
            expected = math.dist(position, anchor) - distance
            self.assertAlmostEqual(result.range_residuals_m[anchor_id], expected, places=10)
            expected_residuals.append(expected)
        expected_rmse = math.sqrt(math.fsum(residual**2 for residual in expected_residuals) / len(ids))
        self.assertAlmostEqual(result.range_rmse_m, expected_rmse, places=10)
        return position

    def assert_exact_fit(self, ids, coordinates, distances, ground_truth):
        result = solve_multilateration(ids, coordinates, distances)
        position = self.assert_valid_fit(result, ids, coordinates, distances)
        self.assertLessEqual(math.dist(position, ground_truth), MAX_EXACT_POSITION_ERROR_M)
        self.assertLess(result.range_rmse_m, 1e-8)

    def assert_invalid_fit(self, result, reason_fragment):
        self.assertFalse(result.valid)
        self.assertIn(reason_fragment, result.failure_reason)
        self.assertIsNone(result.x)
        self.assertIsNone(result.y)
        self.assertIsNone(result.range_rmse_m)
        self.assertEqual(result.anchor_count, 0)
        self.assertEqual(result.anchor_ids_used, ())
        self.assertEqual(result.range_residuals_m, {})

    def test_01_center(self):
        self.assert_exact_fit(ANCHOR_IDS, ANCHOR_XY, CENTER_RANGES, CENTER_XY)

    def test_02_off_center(self):
        self.assert_exact_fit(ANCHOR_IDS, ANCHOR_XY, OFF_CENTER_RANGES, OFF_CENTER_XY)

    def test_03_noisy_ranges(self):
        result = solve_multilateration(ANCHOR_IDS, ANCHOR_XY, NOISY_RANGES)
        position = self.assert_valid_fit(result, ANCHOR_IDS, ANCHOR_XY, NOISY_RANGES)
        position_error = math.dist(position, OFF_CENTER_XY)
        self.assertTrue(math.isfinite(position_error))
        ground_truth_rmse = math.sqrt(
            math.fsum((math.dist(OFF_CENTER_XY, anchor) - measured)**2
                      for anchor, measured in zip(ANCHOR_XY, NOISY_RANGES)) / len(ANCHOR_IDS)
        )
        self.assertGreater(result.range_rmse_m, 0)
        self.assertLess(result.range_rmse_m, ground_truth_rmse)

        # Independently check that the gradient of the squared range error is near zero.
        for axis in range(2):
            gradient_axis = 2 * math.fsum(
                result.range_residuals_m[anchor_id] * (position[axis] - anchor[axis]) / math.dist(position, anchor)
                for anchor_id, anchor in zip(ANCHOR_IDS, ANCHOR_XY)
            )
            self.assertAlmostEqual(gradient_axis, 0, places=6)

    def test_04_three_anchors(self):
        self.assert_exact_fit(ANCHOR_IDS[:3], ANCHOR_XY[:3], OFF_CENTER_RANGES[:3], OFF_CENTER_XY)

    def test_05_insufficient_anchors(self):
        for count in (1, 2):
            with self.subTest(count=count):
                result = solve_multilateration(ANCHOR_IDS[:count], ANCHOR_XY[:count], OFF_CENTER_RANGES[:count])
                self.assert_invalid_fit(result, "three or four")

    def test_06_invalid_geometry_or_input(self):
        cases = (
            ("collinear", ANCHOR_IDS[:3], ((0, 0), (2, 2), (4, 4)), OFF_CENTER_RANGES[:3], "non-collinear"),
            ("too few distinct locations", ANCHOR_IDS, ((0, 0), (0, 0), (6, 4), (6, 4)),
             OFF_CENTER_RANGES, "non-collinear"),
            ("duplicate IDs", ("A01", "A02", "A03", "A01"), ANCHOR_XY, OFF_CENTER_RANGES, "Duplicate"),
            ("negative range", ANCHOR_IDS, ANCHOR_XY, (-1, *OFF_CENTER_RANGES[1:]), "nonnegative"),
            ("NaN range", ANCHOR_IDS, ANCHOR_XY, (math.nan, *OFF_CENTER_RANGES[1:]), "finite"),
            ("infinite range", ANCHOR_IDS, ANCHOR_XY, (math.inf, *OFF_CENTER_RANGES[1:]), "finite"),
            ("NaN coordinate", ANCHOR_IDS, ((math.nan, 0), *ANCHOR_XY[1:]), OFF_CENTER_RANGES, "finite"),
            ("infinite coordinate", ANCHOR_IDS, ((0, -math.inf), *ANCHOR_XY[1:]), OFF_CENTER_RANGES, "finite"),
            ("mismatched lengths", ANCHOR_IDS, ANCHOR_XY, OFF_CENTER_RANGES[:3], "matching lengths"),
        )
        for name, ids, coordinates, distances, reason in cases:
            with self.subTest(name=name):
                self.assert_invalid_fit(solve_multilateration(ids, coordinates, distances), reason)

    def test_07_zero_range_at_anchor(self):
        ground_truth = ANCHOR_XY[0]
        distances = tuple(math.dist(ground_truth, anchor) for anchor in ANCHOR_XY)
        self.assert_exact_fit(ANCHOR_IDS, ANCHOR_XY, distances, ground_truth)


if __name__ == "__main__":
    unittest.main()
