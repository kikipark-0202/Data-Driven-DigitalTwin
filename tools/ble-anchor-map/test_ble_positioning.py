"""Positioning and offline replay checks for the preliminary BLE profile."""

from dataclasses import replace
import json
import math
from pathlib import Path
import tempfile
import unittest

from ble_positioning import BleObservation, BlePositioner, load_preliminary_profile
from replay_ble_positioning import DEFAULT_CAPTURES, read_capture, replay_capture


STREAM = ("WORKER_A", "boot-a", "session-a")
TIME = 10_000
TRUTH = (2.5, 0.75)


class BlePositioningTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.profile = load_preliminary_profile()

    def setUp(self):
        self.positioner = BlePositioner(self.profile, observation_window_ms=1000)

    def observations(self, position=TRUTH, timestamp=TIME, stream=STREAM):
        for anchor in self.profile.anchors:
            distance = math.dist(position, (anchor.x_m, anchor.y_m))
            rssi = anchor.reference_rssi_dbm - 10 * anchor.path_loss_exponent * math.log10(
                distance / anchor.reference_distance_m
            )
            yield BleObservation(*stream, anchor.anchor_id, timestamp, rssi)

    def feed(self, position=TRUTH, timestamp=TIME):
        for row in self.observations(position, timestamp):
            self.assertTrue(self.positioner.observe(row))

    def test_three_exact_ranges_recover_xy(self):
        self.feed()
        result = self.positioner.estimate(*STREAM, observation_timestamp=TIME)
        self.assertTrue(result.valid, result.failure_reason)
        self.assertEqual(result.anchors_used, ("DT_ANCHOR_01", "DT_ANCHOR_02", "DT_ANCHOR_04"))
        self.assertLess(math.dist((result.x_m, result.y_m), TRUTH), 1e-8)
        self.assertAlmostEqual(result.range_rmse_m, 0, places=8)
        self.assertEqual(result.calibration_status, "PRELIMINARY")
        for anchor in self.profile.anchors:
            self.assertAlmostEqual(result.estimated_distances_m[anchor.anchor_id],
                                   math.dist(TRUTH, (anchor.x_m, anchor.y_m)), places=9)

    def test_two_fresh_anchors_and_anchor_03_cannot_produce_xy(self):
        for observation in list(self.observations())[:2]:
            self.assertTrue(self.positioner.observe(observation))
        self.assertFalse(self.positioner.observe(BleObservation(*STREAM, "03", TIME, -55)))
        result = self.positioner.estimate(*STREAM, observation_timestamp=TIME)
        self.assertFalse(result.valid)
        self.assertEqual(result.failure_reason, "insufficient_fresh_anchors")
        self.assertEqual((result.x_m, result.y_m), (None, None))
        self.assertEqual(result.anchor_failures, {"DT_ANCHOR_04": "missing"})

    def test_acquisition_window_excludes_stale_and_future_observations(self):
        self.feed()
        self.feed(position=(6, 1), timestamp=TIME + 1001)
        boundary = self.positioner.estimate(*STREAM, observation_timestamp=TIME + 1000)
        self.assertTrue(boundary.valid)
        self.assertLess(math.dist((boundary.x_m, boundary.y_m), TRUTH), 1e-8)
        self.assertEqual(set(boundary.observation_ages_ms.values()), {1000})
        stale = self.positioner.estimate(*STREAM, observation_timestamp=TIME + 2002)
        self.assertFalse(stale.valid)
        self.assertEqual(set(stale.sample_counts.values()), {0})
        self.assertEqual(set(stale.anchor_failures.values()), {"stale"})
        self.assertEqual((stale.x_m, stale.y_m), (None, None))

    def test_worker_boot_and_session_are_isolated(self):
        samples = tuple(self.observations())
        self.positioner.observe(samples[0])
        others = (
            replace(samples[1], worker_id="WORKER_B"),
            replace(samples[1], boot_id="boot-b"),
            replace(samples[2], session_id="session-b"),
        )
        for sample in others:
            self.positioner.observe(sample)
        for sample in (samples[0], *others):
            result = self.positioner.estimate(*sample.stream_key, observation_timestamp=TIME)
            self.assertFalse(result.valid)
            self.assertEqual(sum(result.sample_counts.values()), 1)

    def test_missing_or_malformed_rssi_is_not_fabricated(self):
        first, second, last = self.observations()
        for row in (first, second):
            self.positioner.observe(row)
        for invalid in (None, True, "-83", math.nan, math.inf, 127, -129):
            self.assertFalse(self.positioner.observe(replace(last, rssi_dbm=invalid)))
        result = self.positioner.estimate(*STREAM, observation_timestamp=TIME)
        self.assertFalse(result.valid)
        self.assertNotIn(last.anchor_id, result.filtered_rssi_dbm)
        self.assertNotIn(last.anchor_id, result.estimated_distances_m)
        self.assertEqual(result.sample_counts[last.anchor_id], 0)

    def test_outside_estimate_is_flagged_without_clamping(self):
        truth = (9.2, 0.5)
        self.feed(position=truth)
        result = self.positioner.estimate(*STREAM, observation_timestamp=TIME)
        self.assertTrue(result.valid)
        self.assertTrue(result.outside_workspace)
        self.assertLess(math.dist((result.x_m, result.y_m), truth), 1e-8)

    def test_collinear_calibrated_anchors_cannot_produce_xy(self):
        collinear = tuple(replace(anchor, x_m=index, y_m=0) for index, anchor in enumerate(self.profile.anchors))
        positioner = BlePositioner(replace(self.profile, anchors=collinear), observation_window_ms=1000)
        for sample in self.observations():
            positioner.observe(sample)
        result = positioner.estimate(*STREAM, observation_timestamp=TIME)
        self.assertFalse(result.valid)
        self.assertIn("non-collinear", result.failure_reason)
        self.assertEqual((result.x_m, result.y_m), (None, None))

    def test_bounded_buffer_retains_latest_acquisitions_in_input_order_or_late(self):
        self.positioner = BlePositioner(self.profile, observation_window_ms=1000, max_samples_per_anchor=2)
        for timestamp in (TIME + 900, TIME + 100, TIME + 700):
            self.feed(timestamp=timestamp)
        result = self.positioner.estimate(*STREAM, observation_timestamp=TIME + 1000)
        self.assertTrue(result.valid)
        self.assertEqual(set(result.sample_counts.values()), {2})
        self.assertEqual(set(result.oldest_sample_ages_ms.values()), {300})

    @unittest.skipUnless(DEFAULT_CAPTURES[0].is_file(), "Requires local R-P05 calibration recording")
    def test_recorded_replay_is_deterministic_and_truth_is_only_for_scoring(self):
        capture = read_capture(DEFAULT_CAPTURES[0])
        replay = replay_capture(capture, self.profile, observation_window_ms=5000)
        self.assertTrue(any(position.valid for position in replay))
        self.assertEqual(replay, replay_capture(capture, self.profile, observation_window_ms=5000))
        different_truth = replace(capture, ground_truth_xy_m=(100, 100))
        self.assertEqual(replay, replay_capture(different_truth, self.profile, observation_window_ms=5000))

    @unittest.skipUnless(DEFAULT_CAPTURES[0].is_file(), "Requires local R-P05 calibration recording")
    def test_recorded_packets_use_acquisition_order_independent_of_arrival(self):
        source = DEFAULT_CAPTURES[0]
        original = read_capture(source)
        header, *packets, footer = [json.loads(line) for line in source.read_text().splitlines()]
        for packet in packets:
            packet["received_at_unix_ms"] = 1
        rows = [header, *reversed(packets), footer]
        with tempfile.TemporaryDirectory() as directory:
            changed = Path(directory) / "arrivals.jsonl"
            changed.write_text("".join(json.dumps(row) + "\n" for row in rows))
            read_back = read_capture(changed)
        self.assertEqual(read_back.observations, original.observations)


if __name__ == "__main__":
    unittest.main()
