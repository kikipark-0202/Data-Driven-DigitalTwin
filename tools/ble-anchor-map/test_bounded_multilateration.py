"""Tests for the bounded solver and independent workspace settings."""

import json
import math
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from bounded_multilateration import WorkspaceBounds, load_workspace_bounds, solve_bounded_multilateration
from multilateration import solve_multilateration


IDS = ("A01", "A02", "A04")
ANCHORS = ((0.0, 0.0), (0.0, 2.0), (8.0, 2.0))
BOUNDS = WorkspaceBounds(0.0, 8.0, 0.0, 2.0)


def ranges_at(position):
    return tuple(math.dist(position, anchor) for anchor in ANCHORS)


def objective(position, ranges):
    return math.fsum((math.dist(position, anchor) - distance) ** 2
                     for anchor, distance in zip(ANCHORS, ranges))


class BoundedMultilaterationTests(unittest.TestCase):
    def check_fit(self, result, ranges, bounds=BOUNDS):
        self.assertTrue(result.valid, result.failure_reason)
        self.assertTrue(result.optimization_converged)
        self.assertEqual(result.estimation_method, "bounded_multilateration")
        self.assertEqual(result.workspace_bounds, bounds)
        self.assertEqual(result.anchor_ids_used, IDS)
        position = (result.x, result.y)
        self.assertTrue(bounds.contains(*position))
        for anchor_id, anchor, distance in zip(IDS, ANCHORS, ranges):
            self.assertAlmostEqual(result.range_residuals_m[anchor_id], math.dist(position, anchor) - distance)
        self.assertAlmostEqual(result.range_rmse_m, math.sqrt(objective(position, ranges) / len(IDS)))
        return position

    def test_exact_interior_ranges(self):
        truth = (3.4, 0.7)
        ranges = ranges_at(truth)
        result = solve_bounded_multilateration(IDS, ANCHORS, ranges, BOUNDS)
        self.assertLessEqual(math.dist(self.check_fit(result, ranges), truth), 0.01)
        self.assertFalse(result.on_workspace_boundary)

    def test_exact_boundary_ranges(self):
        for truth in ((3.4, 0.0), (8.0, 0.45), (0.0, 2.0)):
            with self.subTest(truth=truth):
                ranges = ranges_at(truth)
                result = solve_bounded_multilateration(IDS, ANCHORS, ranges, BOUNDS)
                self.assertLessEqual(math.dist(self.check_fit(result, ranges), truth), 0.01)
                self.assertTrue(result.on_workspace_boundary)

    def test_noisy_and_inconsistent_ranges(self):
        noisy = tuple(distance + noise for distance, noise in zip(ranges_at((4.0, 1.0)), (0.4, -0.15, 0.2)))
        impossible = (1.25, 1.4, 1.0)
        for ranges in (noisy, impossible):
            with self.subTest(ranges=ranges):
                result = solve_bounded_multilateration(IDS, ANCHORS, ranges, BOUNDS)
                fit = self.check_fit(result, ranges)
                self.assertGreater(result.range_rmse_m, 0)
                self.assertLessEqual(objective(fit, ranges), objective((4.0, 1.0), ranges))

    def test_bounded_fit_beats_clamping_outside_model_a(self):
        for outside in ((4.3, 3.7), (4.6, -2.1), (9.0, 1.2)):
            with self.subTest(outside=outside):
                ranges = ranges_at(outside)
                baseline = solve_multilateration(IDS, ANCHORS, ranges)
                self.assertTrue(baseline.valid)
                self.assertFalse(BOUNDS.contains(baseline.x, baseline.y))
                clamped = (min(max(baseline.x, BOUNDS.x_min), BOUNDS.x_max),
                           min(max(baseline.y, BOUNDS.y_min), BOUNDS.y_max))
                result = solve_bounded_multilateration(IDS, ANCHORS, ranges, BOUNDS)
                bounded_cost = objective(self.check_fit(result, ranges), ranges)
                self.assertTrue(result.on_workspace_boundary)
                naive_cost = objective(clamped, ranges)
                self.assertLessEqual(bounded_cost, naive_cost + 1e-8)
                self.assertLess(bounded_cost, naive_cost - 1e-5)

    def test_insufficient_anchors(self):
        result = solve_bounded_multilateration(IDS[:2], ANCHORS[:2], (2.0, 2.0), BOUNDS)
        self.assertFalse(result.valid)
        self.assertFalse(result.optimization_converged)
        self.assertIn("at least three", result.failure_reason)
        self.assertEqual((result.x, result.y, result.range_rmse_m), (None, None, None))

    def test_invalid_ranges_and_anchor_geometry(self):
        for ids, coords, ranges in (
            (IDS, ANCHORS, (1.0, None, 2.0)),
            (IDS, ANCHORS, (1.0, math.nan, 2.0)),
            (IDS, ANCHORS, (1.0, -0.1, 2.0)),
            (("A01", "A01", "A04"), ANCHORS, (1.0, 2.0, 2.0)),
            (IDS, ((0, 0), (0, 0), (2, 0)), (1.0, 2.0, 2.0)),
            (IDS, ((0, 0), (1, 0), (2, 0)), (1.0, 2.0, 2.0)),
        ):
            with self.subTest(ids=ids, coords=coords, ranges=ranges):
                result = solve_bounded_multilateration(ids, coords, ranges, BOUNDS)
                self.assertFalse(result.valid)
                self.assertIsNotNone(result.failure_reason)
                self.assertIsNone(result.x)

    def test_invalid_workspace_dimensions(self):
        for dimension in (0.0, -1.0, math.nan, math.inf, True, 10**500):
            with self.subTest(dimension=dimension), TemporaryDirectory() as directory:
                path = Path(directory) / "workspace.json"
                path.write_text(json.dumps({"unit": "m", "origin_m": [0, 0],
                                            "x_length_m": 8, "y_length_m": dimension}))
                with self.assertRaises(ValueError):
                    load_workspace_bounds(path)
        with self.assertRaises(ValueError):
            WorkspaceBounds(1.0, 0.0, 0.0, 2.0)

    def test_failed_optimization_does_not_return_a_seed(self):
        with patch("bounded_multilateration.least_squares", side_effect=ValueError("numerical failure")):
            result = solve_bounded_multilateration(IDS, ANCHORS, ranges_at((4.3, 3.7)), BOUNDS)
        self.assertFalse(result.valid)
        self.assertFalse(result.optimization_converged)
        self.assertEqual((result.x, result.y), (None, None))
        self.assertIn("did not converge", result.failure_reason)

    def test_independently_configured_workspace(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "workspace.json"
            path.write_text('{"unit":"m","origin_m":[-2.0,1.0],"x_length_m":14.0,"y_length_m":5.0}')
            custom_bounds = load_workspace_bounds(path)
        self.assertEqual(custom_bounds, WorkspaceBounds(-2.0, 12.0, 1.0, 6.0))
        truth = (10.0, 3.0)
        ranges = ranges_at(truth)
        result = solve_bounded_multilateration(IDS, ANCHORS, ranges, custom_bounds)
        self.assertLessEqual(math.dist(self.check_fit(result, ranges, custom_bounds), truth), 0.01)
        self.assertFalse(result.on_workspace_boundary)
        default = solve_bounded_multilateration(IDS, ANCHORS, ranges, load_workspace_bounds())
        self.assertTrue(default.on_workspace_boundary)
        self.assertGreater(math.dist(self.check_fit(default, ranges), truth), 1.0)


if __name__ == "__main__":
    unittest.main()
