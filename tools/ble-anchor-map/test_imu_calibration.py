import unittest
from dataclasses import replace

from imu_calibration import (
    MIN_STATIONARY_SAMPLES, GyroBias, ImuSample, ImuStream, convert_sample, fit_gyro_bias, imu_scale_from_configuration,
)
from wearable_mqtt import WearableObservations


DEVELOPMENT = ImuStream("WORKER_A", "boot-a", "session-a")
EVALUATION = ImuStream("WORKER_A", "boot-b", "session-b")


def sample(seq=1, stream=DEVELOPMENT, accel=(16_384, -8192, 0), gyro=(-1310, 262, -131)):
    return ImuSample(stream, seq, seq * 10, 1_700_000_000_000 + seq * 10, accel, gyro, 340)


class ImuCalibrationTests(unittest.TestCase):
    def test_configured_mpu6050_raw_conversion(self):
        converted = convert_sample(sample())
        self.assertEqual(converted.accel_g, (1.0, -0.5, 0.0))
        self.assertEqual(converted.gyro_dps, (-10.0, 2.0, -1.0))
        self.assertAlmostEqual(converted.temperature_c, 37.53)
        self.assertIsNone(convert_sample(replace(sample(), temperature_counts=None)).temperature_c)

    def test_wide_range_scale_preserves_raw_counts_and_prevents_legacy_bias_use(self):
        scale = imu_scale_from_configuration({
            "accel_config": 0x10, "gyro_config": 0x10, "accel_counts_per_g": 4096, "gyro_counts_per_dps": 32.8,
        })
        raw = replace(sample(accel=(4096, 0, -4096), gyro=(328, 0, -328)), scale=scale)
        self.assertEqual(convert_sample(raw).accel_g, (1, 0, -1))
        for actual, expected in zip(convert_sample(raw).gyro_dps, (10, 0, -10)):
            self.assertAlmostEqual(actual, expected)
        wide_bias = GyroBias(DEVELOPMENT, MIN_STATIONARY_SAMPLES, (328, 0, -328), scale)
        self.assertEqual(convert_sample(raw, wide_bias).gyro_dps, (0, 0, 0))
        with self.assertRaisesRegex(ValueError, "measurement range"):
            convert_sample(raw, GyroBias(DEVELOPMENT, MIN_STATIONARY_SAMPLES, (328, 0, -328)))
        with self.assertRaisesRegex(ValueError, "disagrees"):
            imu_scale_from_configuration({"accel_config": 0x10, "gyro_config": 0x10, "gyro_counts_per_dps": 131})

    def test_telemetry_uses_profile_of_the_raw_sample_it_displays(self):
        intake = WearableObservations()
        raw = {"seq": 1, "monotonic_ms": 10, "unix_ms": 1000,
               "accel_counts": [4096, 0, -4096], "gyro_counts": [328, 0, -328]}
        packet = {"seq": 1, "imu_configuration": {"accel_config": 16, "gyro_config": 16},
                  "wearable": {"schema_version": 1, "worker_id": "WORKER_A", "boot_id": "boot",
                               "session_id": "session", "imu": [raw], "ble": []}}
        intake.accept(packet, 2000)
        imu = intake.snapshot()["workers"][0]["imu"]
        self.assertEqual(imu["accel_counts"], raw["accel_counts"])
        self.assertEqual(imu["accel_g"], [1, 0, -1])
        self.assertAlmostEqual(imu["gyro_dps"][0], 10)
        packet["seq"] = 2
        packet["imu_configuration"]["gyro_counts_per_dps"] = 131
        raw["seq"] = 2
        intake.accept(packet, 2010)
        self.assertNotIn("gyro_dps", intake.snapshot()["workers"][0]["imu"])

    def test_three_axis_mean_and_subtraction_preserve_raw_input(self):
        development = [sample(i, gyro=(-1310 + i % 2 * 2, 262 - i % 2 * 4, -131 + i % 2 * 6))
                       for i in range(MIN_STATIONARY_SAMPLES)]
        bias = fit_gyro_bias(development)
        self.assertEqual(bias.counts, (-1309.0, 260.0, -128.0))
        self.assertEqual(bias.source_stream, DEVELOPMENT)
        raw = sample(gyro=(-1178, -2, -62))
        before = convert_sample(raw)
        after = convert_sample(raw, bias)
        self.assertEqual(after.gyro_dps, (1.0, -2.0, 66 / 131))
        self.assertIs(after.raw, raw)
        self.assertEqual(after.accel_g, before.accel_g)
        self.assertEqual(after.temperature_c, before.temperature_c)
        self.assertEqual(after.raw.gyro_counts, (-1178, -2, -62))
        with self.assertRaisesRegex(ValueError, "raw"):
            convert_sample(after, bias)

    def test_rejects_insufficient_duplicate_or_saturated_fit_inputs(self):
        valid = [sample(i) for i in range(MIN_STATIONARY_SAMPLES)]
        with self.assertRaisesRegex(ValueError, "At least"):
            fit_gyro_bias(valid[:-1])
        with self.assertRaisesRegex(ValueError, "strictly increasing"):
            fit_gyro_bias([*valid, valid[-1]])
        with self.assertRaisesRegex(ValueError, "strictly increasing"):
            fit_gyro_bias([*valid[:-1], replace(valid[-1], monotonic_ms=valid[-2].monotonic_ms)])
        with self.assertRaisesRegex(ValueError, "saturated"):
            fit_gyro_bias([*valid[:-1], replace(valid[-1], gyro_counts=(-32_768, 0, 0))])

    def test_rejects_invalid_raw_samples_and_biases(self):
        for vector in ((0, 0), (0, 0, 32_768), (True, 0, 0), (float("nan"), 0, 0)):
            with self.subTest(vector=vector), self.assertRaises(ValueError):
                sample(gyro=vector)
        with self.assertRaises(ValueError):
            replace(sample(), monotonic_ms=-1)
        with self.assertRaises(ValueError):
            GyroBias(DEVELOPMENT, MIN_STATIONARY_SAMPLES, (float("inf"), 0, 0))

    def test_worker_isolation_and_explicit_cross_boot_evaluation_provenance(self):
        development = [sample(i) for i in range(MIN_STATIONARY_SAMPLES)]
        for other_stream in (EVALUATION, ImuStream("WORKER_B", "boot-a", "session-a"),
                             ImuStream("WORKER_A", "boot-a", "session-new")):
            with self.subTest(stream=other_stream), self.assertRaisesRegex(ValueError, "one worker, boot and session"):
                fit_gyro_bias([*development[:-1], sample(MIN_STATIONARY_SAMPLES - 1, stream=other_stream)])
        bias = fit_gyro_bias(development)
        with self.assertRaisesRegex(ValueError, "different worker"):
            convert_sample(sample(stream=ImuStream("WORKER_B", "boot-a", "session-a")), bias)
        raw = sample(7, stream=EVALUATION)
        corrected = convert_sample(raw, bias)
        self.assertEqual(corrected.raw.stream, EVALUATION)
        self.assertEqual((corrected.raw.seq, corrected.raw.monotonic_ms, corrected.raw.unix_ms),
                         (raw.seq, raw.monotonic_ms, raw.unix_ms))
        self.assertEqual(corrected.gyro_bias.source_stream, DEVELOPMENT)
        self.assertEqual(corrected.gyro_dps, (0.0, 0.0, 0.0))


if __name__ == "__main__":
    unittest.main()
