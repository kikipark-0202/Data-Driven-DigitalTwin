"""Verify ranging math, calibration input handling and solver compatibility."""

from argparse import Namespace
from contextlib import redirect_stdout
import io
import json
import math
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from calibrate_rssi import _anchor_fit, _point_summary, capture_point, read_calibration_point
from multilateration import solve_multilateration
from rssi_ranging import fit_path_loss_model, rssi_to_distance


CALIBRATION = {
    "reference_rssi_dbm": -60,
    "path_loss_exponent": 2,
    "reference_distance_m": 1,
    "calibration_status": "provisional",
}
ANCHOR_IDS = ("DT_ANCHOR_01", "DT_ANCHOR_02", "DT_ANCHOR_03", "DT_ANCHOR_04")
ANCHOR_XYZ = ((0, 0, 1.1), (5, 0, 1.6), (0, 4, 1.8), (5, 4, 1.2))
GROUND_TRUTH_XYZ = (1.2, 2.3, 0.9)


def synthetic_rssi(distance_m, calibration=CALIBRATION):
    return calibration["reference_rssi_dbm"] - 10 * calibration["path_loss_exponent"] * math.log10(
        distance_m / calibration["reference_distance_m"]
    )


class RssiRangingTests(unittest.TestCase):
    def test_reference_ranges(self):
        for rssi, meters in ((-60, 1), (-80, 10), (-66.0206, 2)):
            with self.subTest(rssi=rssi):
                result = rssi_to_distance(rssi, **CALIBRATION)
                self.assertAlmostEqual(result.slant_distance_m, meters, places=6)
                self.assertIsNone(result.horizontal_distance_m)
                self.assertEqual(result.calibration_status, "provisional")

    def test_invalid_inputs(self):
        cases = (
            (None, {}, "Missing RSSI"),
            (math.nan, {}, "rssi_dbm"),
            (math.inf, {}, "rssi_dbm"),
            (127, {}, "receiver's RSSI range"),
            (-129, {}, "receiver's RSSI range"),
            (True, {}, "rssi_dbm"),
            ("-60", {}, "rssi_dbm"),
            (-60, {"reference_rssi_dbm": math.nan}, "reference_rssi_dbm"),
            (-60, {"path_loss_exponent": 0}, "path_loss_exponent"),
            (-60, {"path_loss_exponent": -2}, "path_loss_exponent"),
            (-60, {"path_loss_exponent": math.inf}, "path_loss_exponent"),
            (-60, {"reference_distance_m": -1}, "reference_distance_m"),
            (-60, {"reference_distance_m": 0}, "reference_distance_m"),
            (-60, {"reference_distance_m": math.inf}, "reference_distance_m"),
            (-80, {"path_loss_exponent": 1e-320}, "outside the numeric range"),
            (-60, {"anchor_height_m": 2}, "Both antenna heights"),
            (-60, {"anchor_height_m": math.nan, "wearable_height_m": 2}, "anchor_height_m"),
        )
        for rssi, overrides, error in cases:
            with self.subTest(rssi=rssi, overrides=overrides):
                with self.assertRaisesRegex(ValueError, error):
                    rssi_to_distance(rssi, **(CALIBRATION | overrides))

    def test_missing_calibration_is_explicit(self):
        with self.assertRaisesRegex(ValueError, "Missing calibration parameters.*reference_rssi_dbm"):
            rssi_to_distance(-60)
        for name in ("reference_rssi_dbm", "reference_distance_m", "path_loss_exponent"):
            with self.subTest(name=name):
                with self.assertRaisesRegex(ValueError, f"Missing calibration parameters: {name}"):
                    rssi_to_distance(-60, **(CALIBRATION | {name: None}))
        with self.assertRaisesRegex(ValueError, "Calibration status"):
            rssi_to_distance(-60, **(CALIBRATION | {"calibration_status": "unconfigured"}))

    def test_fit_recovers_synthetic_parameters(self):
        distances = (1, 2, 4, 8)
        result = fit_path_loss_model(distances, [synthetic_rssi(d) for d in distances], reference_distance_m=1)
        self.assertAlmostEqual(result.reference_rssi_dbm, -60, places=10)
        self.assertAlmostEqual(result.path_loss_exponent, 2, places=10)
        self.assertAlmostEqual(result.rmse_db, 0, places=10)
        self.assertAlmostEqual(result.r_squared, 1, places=10)
        self.assertEqual(result.reference_distance_m, 1)
        self.assertEqual(result.distinct_distance_count, 4)

    def test_fit_rejects_insufficient_distances_and_nonphysical_parameters(self):
        with self.assertRaisesRegex(ValueError, "three distinct known distances.*got 2"):
            fit_path_loss_model([1, 1, 2], [-60, -60, -66], reference_distance_m=1)
        for levels in ([-80, -70, -60], [-60, -60, -60]):
            with self.subTest(levels=levels):
                with self.assertRaisesRegex(ValueError, "Non-physical fit"):
                    fit_path_loss_model([1, 2, 3], levels, reference_distance_m=1)

    def test_height_correction(self):
        result = rssi_to_distance(
            synthetic_rssi(5), **CALIBRATION, anchor_height_m=4, wearable_height_m=1
        )
        self.assertAlmostEqual(result.slant_distance_m, 5)
        self.assertAlmostEqual(result.horizontal_distance_m, 4)
        result = rssi_to_distance(-60, **CALIBRATION, anchor_height_m=2, wearable_height_m=1)
        self.assertEqual(result.horizontal_distance_m, 0)

    def test_height_difference_larger_than_range_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "smaller than the antenna height difference"):
            rssi_to_distance(-60, **CALIBRATION, anchor_height_m=2, wearable_height_m=0.9)

    def test_synthetic_rssi_to_xy(self):
        horizontal_ranges = []
        for index, anchor in enumerate(ANCHOR_XYZ):
            calibration = CALIBRATION | {"reference_rssi_dbm": -60 - index, "path_loss_exponent": 2 + index / 5}
            rssi = synthetic_rssi(math.dist(anchor, GROUND_TRUTH_XYZ), calibration)
            range_result = rssi_to_distance(
                rssi, **calibration, anchor_height_m=anchor[2], wearable_height_m=GROUND_TRUTH_XYZ[2]
            )
            horizontal_ranges.append(range_result.horizontal_distance_m)
        position = solve_multilateration(ANCHOR_IDS, [anchor[:2] for anchor in ANCHOR_XYZ], horizontal_ranges)
        self.assertTrue(position.valid, position.failure_reason)
        self.assertLessEqual(math.dist((position.x, position.y), GROUND_TRUTH_XYZ[:2]), 0.01)


class CalibrationUtilityTests(unittest.TestCase):
    def test_capture_preserves_raw_workera_samples_and_reports_missing_samples(self):
        timestamp = 1_800_000_000_000
        fresh = {"anchor_id": "01", "seq": 7, "rssi_dbm": -65, "monotonic_ms": 200, "unix_ms": timestamp}
        stale = {**fresh, "seq": 8, "unix_ms": timestamp - 15_000}
        payload = {
            "seq": 10,
            "wearable": {
                "worker_id": "WORKER_A", "session_id": "session", "boot_id": "boot", "schema_version": 1,
                "ble": [fresh, fresh.copy(), stale],
            },
        }
        client = Mock()

        def start_receiver(config_dir, observations):
            observations.set_state("connected")
            other_worker = payload["wearable"] | {"worker_id": "WORKER_B"}
            observations.accept({"seq": 10, "wearable": other_worker}, timestamp)
            observations.accept(payload, timestamp + 100)
            return client

        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "point.jsonl"
            args = Namespace(point_id="TEST_POINT", x_m=2, y_m=2, height_m=1, duration_seconds=0.01,
                             output=output, mqtt_config_dir=Path(directory))
            with patch("calibrate_rssi.start_receiver", start_receiver), redirect_stdout(io.StringIO()):
                capture_point(args)
            client.disconnect.assert_called_once()
            client.loop_stop.assert_called_once()
            records = [json.loads(line) for line in output.read_text().splitlines()]
            self.assertEqual(records[1]["payload"], payload)
            self.assertEqual(records[1]["received_at_unix_ms"], timestamp + 100)
            point = read_calibration_point(output)
            summary = _point_summary(point, ANCHOR_IDS[0], (0, 0, 0), min_samples=5)
            self.assertEqual(summary["true_distance_m"], 3)
            self.assertEqual(summary["median_rssi_dbm"], -65)
            self.assertEqual(summary["sample_count"], 1)
            self.assertEqual(summary["excluded_sample_count"], 2)
            self.assertIsNone(summary["rssi_stddev_db"])
            self.assertIn("Insufficient samples", summary["exclusion_reason"])

            unlabeled = Path(directory) / "unlabeled.jsonl"
            unlabeled.write_text(json.dumps({"received_at_unix_ms": timestamp, "payload": payload}) + "\n")
            with self.assertRaisesRegex(ValueError, "missing WORKER_A calibration-point header"):
                read_calibration_point(unlabeled)

    def test_poor_fit_is_explicit(self):
        summaries = [
            {"eligible_for_fit": True, "true_distance_m": distance, "median_rssi_dbm": rssi}
            for distance, rssi in zip((1, 2, 4, 8), (-60, -74, -63, -85))
        ]
        result = _anchor_fit(summaries, reference_distance=1, max_rmse=4, min_r_squared=0.8)
        self.assertEqual(result["calibration_status"], "unconfigured")
        self.assertIn("Poor fit", result["failure_reason"])
        self.assertGreater(result["fit"]["rmse_db"], 4)


if __name__ == "__main__":
    unittest.main()
