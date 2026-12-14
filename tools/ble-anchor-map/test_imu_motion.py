import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from imu_calibration import GyroBias, ImuSample, ImuScale, ImuStream, convert_sample
from imu_motion import BinaryStationaryDetector, ImuMotionDetector, MotionConfig, MotionState, WalkingConfig, load_candidate_bias


STREAM = ImuStream("WORKER_A", "boot-a", "session-a")
BIAS = GyroBias(STREAM, 1000, (-1310.0, 262.0, 0.0))
CONFIG = MotionConfig(max_accel_magnitude_sd_g=0.0025, max_gyro_rms_dps=0.10)


def sample(at, accel=13_926, gyro=(-1310, 262, 0), stream=STREAM):
    return ImuSample(stream, at, at, None, (accel, 0, 0), gyro)


def feed(detector, first, last, *, step=10, accel=13_926, gyro=(-1310, 262, 0)):
    for at in range(first, last + 1, step):
        detector.observe(sample(at, accel=accel, gyro=gyro))


class ImuMotionTests(unittest.TestCase):
    def setUp(self):
        self.detector = ImuMotionDetector(STREAM, BIAS, CONFIG)

    def test_quiet_acceleration_below_one_g_requires_confirmation(self):
        feed(self.detector, 0, 1000)
        first = self.detector.evaluate(1000)
        self.assertEqual(first.state, MotionState.UNKNOWN)
        self.assertEqual(first.reason, "awaiting_stationary_confirmation")
        self.assertIs(self.detector.evaluate(1000), first)
        self.assertEqual(first.features.gyro_rms_dps, 0)
        self.assertEqual(first.features.accel_magnitude_variance_g2, 0)
        self.assertEqual(first.features.accel_magnitude_sd_g, 0)
        self.assertEqual(first.features.sample_count, 100)
        feed(self.detector, 1010, 1250)
        self.assertEqual(self.detector.evaluate(1250).state, MotionState.STATIONARY)

    def test_acceleration_changes_return_unknown_and_reset_confirmation(self):
        feed(self.detector, 0, 1000)
        self.detector.evaluate(1000)
        feed(self.detector, 1010, 1250)
        self.assertEqual(self.detector.evaluate(1250).state, MotionState.STATIONARY)
        for at in range(1260, 1501, 10):
            self.detector.observe(sample(at, accel=13_000 if at % 20 else 15_000))
        moving = self.detector.evaluate(1500)
        self.assertEqual(moving.state, MotionState.UNKNOWN)
        self.assertEqual(moving.reason, "outside_stationary_limits")
        self.assertGreater(moving.features.accel_magnitude_sd_g, CONFIG.max_accel_magnitude_sd_g)
        feed(self.detector, 1510, 2500)
        self.assertEqual(self.detector.evaluate(2500).reason, "awaiting_stationary_confirmation")
        feed(self.detector, 2510, 2750)
        self.assertEqual(self.detector.evaluate(2750).state, MotionState.STATIONARY)

    def test_gyro_rms_can_independently_reject_a_quiet_acceleration_window(self):
        feed(self.detector, 0, 1000, gyro=(-1310, 262, 131))
        outcome = self.detector.evaluate(1000)
        self.assertEqual(outcome.state, MotionState.UNKNOWN)
        self.assertEqual(outcome.reason, "outside_stationary_limits")
        self.assertEqual(outcome.features.gyro_rms_dps, 1.0)
        self.assertEqual(outcome.features.accel_magnitude_sd_g, 0.0)

    def test_coverage_gap_and_expiration_make_otherwise_quiet_data_unknown(self):
        feed(self.detector, 0, 1000, step=20)
        coverage = self.detector.evaluate(1000)
        self.assertEqual(coverage.reason, "insufficient_coverage")
        self.assertEqual(coverage.features.sample_coverage, 0.50)
        detector = ImuMotionDetector(STREAM, BIAS, CONFIG)
        feed(detector, 0, 390)
        feed(detector, 650, 1000)
        gap = detector.evaluate(1000)
        self.assertEqual(gap.reason, "excessive_sample_gap")
        self.assertEqual(gap.features.max_sample_gap_ms, 260)
        self.assertEqual(detector.evaluate(1250).reason, "stale_observations")
        self.assertEqual(detector.evaluate(3000).state, MotionState.UNKNOWN)

    def test_no_samples_warmup_and_evaluation_clock_order(self):
        self.assertEqual(self.detector.evaluate(0).reason, "no_observations")
        feed(self.detector, 10, 500)
        with self.assertRaisesRegex(ValueError, "acquisition time"):
            self.detector.evaluate(499)
        self.assertEqual(self.detector.evaluate(500).reason, "warming_up")

    def test_duplicate_raw_reads_and_stream_changes_do_not_mix_samples(self):
        raw = sample(0)
        self.assertTrue(self.detector.observe(raw))
        self.assertFalse(self.detector.observe(raw))
        self.assertEqual(raw.gyro_counts, (-1310, 262, 0))
        with self.assertRaisesRegex(ValueError, "original raw"):
            self.detector.observe(convert_sample(raw, BIAS))
        for stream in (ImuStream("WORKER_B", "boot-a", "session-a"),
                       ImuStream("WORKER_A", "boot-b", "session-a"),
                       ImuStream("WORKER_A", "boot-a", "session-b")):
            with self.assertRaisesRegex(ValueError, "different worker, boot or session"):
                self.detector.observe(sample(10, stream=stream))
        self.assertEqual(self.detector.evaluate(10).features.sample_count, 1)
        with self.assertRaisesRegex(ValueError, "different worker"):
            ImuMotionDetector(ImuStream("WORKER_B", "boot-b", "session-b"), BIAS, CONFIG)

    def test_candidate_loads_only_for_its_worker_and_verified_scales(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "candidate-gyro-bias.json"
            candidate = {
                "worker_id": "WORKER_A", "schema_version": 1, "gyro_bias_xyz_counts": [-1310, 262, 0],
                "sensor_configuration": {"profile": "MPU6050", "axes": ["X", "Y", "Z"],
                                         "accel_counts_per_g": 16_384, "gyro_counts_per_dps": 131},
                "provenance": {"source_stream": vars(STREAM), "sample_count": 1000},
            }
            path.write_text(json.dumps(candidate), encoding="utf-8")
            self.assertEqual(load_candidate_bias(path, worker_id="WORKER_A"), BIAS)
            with self.assertRaisesRegex(ValueError, "different worker"):
                load_candidate_bias(path, worker_id="WORKER_B")
            candidate["sensor_configuration"]["gyro_counts_per_dps"] = 65.5
            path.write_text(json.dumps(candidate), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "Unsupported"):
                load_candidate_bias(path, worker_id="WORKER_A")


class WalkingMotionTests(unittest.TestCase):
    def setUp(self):
        self.detector = ImuMotionDetector(STREAM, BIAS, CONFIG, walking=WalkingConfig(0.025, 10.0))

    def feed_walk_features(self, first, last, *, gyro=(-1310, 262, 1572), step=10):
        for at in range(first, last + 1, step):
            self.detector.observe(sample(at, accel=13_000 if at % 20 else 15_000, gyro=gyro))

    def test_requires_two_features_and_persistence_then_recovers_to_stationary(self):
        self.feed_walk_features(0, 1000)
        first = self.detector.evaluate(1000)
        self.assertEqual(first.state, MotionState.UNKNOWN)
        self.assertEqual(first.reason, "awaiting_walking_confirmation")
        self.feed_walk_features(1010, 1250)
        self.assertEqual(self.detector.evaluate(1250).state, MotionState.WALKING)
        feed(self.detector, 1260, 2250)
        self.assertEqual(self.detector.evaluate(2250).reason, "awaiting_stationary_confirmation")
        feed(self.detector, 2260, 2500)
        self.assertEqual(self.detector.evaluate(2500).state, MotionState.STATIONARY)

    def test_either_feature_alone_is_uncertain(self):
        self.feed_walk_features(0, 1000, gyro=(-1310, 262, 0))
        accel_only = self.detector.evaluate(1000)
        self.assertEqual(accel_only.state, MotionState.UNKNOWN)
        self.assertEqual(accel_only.reason, "outside_stationary_limits")

        detector = ImuMotionDetector(STREAM, BIAS, CONFIG, walking=WalkingConfig(0.025, 10.0))
        feed(detector, 0, 1000, gyro=(-1310, 262, 1572))
        gyro_only = detector.evaluate(1000)
        self.assertEqual(gyro_only.state, MotionState.UNKNOWN)
        self.assertEqual(gyro_only.reason, "outside_stationary_limits")

    def test_sample_quality_blocks_walking_and_clears_confirmation(self):
        self.feed_walk_features(0, 1000)
        self.assertEqual(self.detector.evaluate(1000).reason, "awaiting_walking_confirmation")
        self.detector.observe(sample(1010, accel=32_767, gyro=(-1310, 262, 1572)))
        self.feed_walk_features(1020, 1250)
        self.assertEqual(self.detector.evaluate(1250).reason, "saturated_observation")
        self.feed_walk_features(1260, 2250, step=20)
        insufficient = self.detector.evaluate(2250)
        self.assertEqual(insufficient.state, MotionState.UNKNOWN)
        self.assertEqual(insufficient.reason, "insufficient_coverage")
        self.feed_walk_features(2260, 3250)
        self.assertEqual(self.detector.evaluate(3250).reason, "awaiting_walking_confirmation")
        self.assertEqual(self.detector.evaluate(3500).reason, "stale_observations")

    def test_walking_configuration_preserves_an_uncertainty_band(self):
        with self.assertRaisesRegex(ValueError, "uncertainty band"):
            ImuMotionDetector(STREAM, BIAS, CONFIG, walking=WalkingConfig(0.0025, 10.0))


class BinaryStationaryTests(unittest.TestCase):
    def setUp(self):
        self.scale = ImuScale(0x10, 0x10)
        self.bias = GyroBias(STREAM, 1000, (-328.0, 65.0, 0.0), self.scale)
        self.config = MotionConfig(0.008, 6.0)
        self.detector = BinaryStationaryDetector(STREAM, self.bias, self.config)

    def raw(self, at, *, accel=3500, gyro=(-328, 65, 0), stream=STREAM):
        return ImuSample(stream, at, at, None, (accel, 0, 0), gyro, scale=self.scale)

    def feed(self, first, last, *, step=10, **kwargs):
        for at in range(first, last + 1, step):
            self.assertTrue(self.detector.observe(self.raw(at, **kwargs)))

    def assert_state(self, at, state, reason):
        result = self.detector.evaluate(at)
        self.assertEqual((result.state, result.valid, result.reason), (state, state is not None, reason))
        return result

    def test_stationary_confirmation_and_valid_non_stationary_transitions(self):
        self.feed(0, 1000)
        first = self.assert_state(1000, None, "awaiting_stationary_confirmation")
        self.assertIs(self.detector.evaluate(1000), first)
        self.feed(1010, 1250)
        stationary = self.assert_state(1250, 1, "stationary_confirmed")
        self.assertEqual(stationary.features.gyro_rms_dps, 0)
        self.feed(1260, 1500, gyro=(-328, 65, 500))
        non_stationary = self.assert_state(1500, 0, "outside_stationary_limits")
        self.assertEqual(non_stationary.features.accel_magnitude_sd_g, 0)
        self.feed(1510, 2500)
        self.assert_state(2500, 0, "awaiting_stationary_confirmation")
        self.feed(2510, 2750)
        self.assert_state(2750, 1, "stationary_confirmed")

    def test_acceleration_variability_alone_can_disqualify_stationary(self):
        for at in range(0, 1001, 10):
            self.detector.observe(self.raw(at, accel=3300 if at % 20 else 3700))
        result = self.assert_state(1000, 0, "outside_stationary_limits")
        self.assertEqual(result.features.gyro_rms_dps, 0)

    def test_missing_stale_and_sparse_windows_never_return_zero(self):
        self.assert_state(0, None, "no_observations")
        self.feed(0, 1000, gyro=(-328, 65, 500))
        self.assert_state(1000, 0, "outside_stationary_limits")
        self.assert_state(1250, None, "stale_observations")
        self.feed(1260, 2250, step=20)
        self.assert_state(2250, None, "insufficient_coverage")
        self.feed(2260, 3250)
        self.assert_state(3250, None, "awaiting_stationary_confirmation")
        self.feed(3260, 3500)
        self.assert_state(3500, 1, "stationary_confirmed")

    def test_gap_and_saturation_block_binary_decisions(self):
        self.feed(0, 390)
        self.feed(650, 1000, gyro=(-328, 65, 500))
        self.assert_state(1000, None, "excessive_sample_gap")
        self.feed(1010, 1240)
        self.feed(1250, 1250, accel=-32_768)
        self.feed(1260, 1500)
        self.assert_state(1500, None, "saturated_observation")

    def test_range_incompatibility_and_stream_isolation(self):
        self.feed(0, 1000)
        self.assert_state(1000, None, "awaiting_stationary_confirmation")
        self.feed(1010, 1250)
        self.assert_state(1250, 1, "stationary_confirmed")
        self.assertFalse(self.detector.observe(sample(1260)))
        self.assert_state(1260, None, "incompatible_observation")
        for stream in (ImuStream("WORKER_B", "boot-a", "session-a"),
                       ImuStream("WORKER_A", "boot-b", "session-a"),
                       ImuStream("WORKER_A", "boot-a", "session-b")):
            self.assertFalse(self.detector.observe(self.raw(1270, stream=stream)))
            self.assertEqual(self.assert_state(1270, None, "incompatible_observation").stream, STREAM)
        self.feed(1260, 1500)
        self.assert_state(1500, None, "awaiting_stationary_confirmation")
        self.feed(1510, 1750)
        self.assert_state(1750, 1, "stationary_confirmed")
        old_bias = BinaryStationaryDetector(STREAM, BIAS, self.config)
        self.assertFalse(old_bias.observe(self.raw(0)))
        self.assertEqual((old_bias.evaluate(0).state, old_bias.evaluate(0).valid), (None, False))
        with self.assertRaisesRegex(ValueError, "different worker"):
            BinaryStationaryDetector(ImuStream("WORKER_B", "b", "s"), self.bias, self.config)


if __name__ == "__main__":
    unittest.main()
