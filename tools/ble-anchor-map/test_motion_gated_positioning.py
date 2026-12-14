"""Regression checks for the independent motion-gated position state."""

from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from bounded_multilateration import load_workspace_bounds
from evaluate_binary_motion import OUTPUT as BINARY_REPORT
from evaluate_walking import read_trial
from imu_calibration import ImuStream
from imu_motion import BinaryMotionEstimate, MotionFeatures
from motion_gated_positioning import FusionConfig, ModelBObservation, MotionGatedPositioner
from replay_motion_gated_positioning import ROOT, replay


STREAM = ImuStream("WORKER_A", "boot", "session")
FEATURES = MotionFeatures(80, 0.8, 20, 20, 10, 0.001, 0.000001, 0.7)
EPOCH = 1_000_000
DELAY = 1250


class MotionGateTests(unittest.TestCase):
    def setUp(self):
        self.gate = MotionGatedPositioner(FusionConfig(2.0, 1000, 1.0, 250, 3000), load_workspace_bounds())

    def tick(self, at, state, xy=None, *, acquired=None, arrives=None, stream=STREAM, raw=None):
        reference = EPOCH + at
        decision = reference + DELAY
        imu = BinaryMotionEstimate(stream, at, state, state is not None, "test", FEATURES)
        if xy is not None:
            raw = ModelBObservation(stream, reference, decision if arrives is None else EPOCH + arrives,
                                    reference if acquired is None else EPOCH + acquired, True, xy)
        return self.gate.evaluate(imu, reference_ms=reference, decision_at_ms=decision, ble=raw)

    def test_initializes_only_from_a_usable_model_b_fix(self):
        self.assertIsNone(self.tick(0, 1).fused_position)
        self.assertIsNone(self.tick(250, None, (3, 1)).fused_position)
        result = self.tick(500, 1, (3.7, 1.2))
        self.assertEqual(result.decision, "initialize")
        self.assertEqual(result.fused_position.xy_m, (3.7, 1.2))
        self.assertTrue(result.fused_position.preliminary)
        self.assertTrue(result.position_fresh)
        self.assertEqual(result.position_age_ms, DELAY)

    def test_stationary_ble_fluctuations_are_observed_without_refreshing_position(self):
        before = self.tick(0, 1, (3, 1))
        after = self.tick(250, 1, (7, 2))
        self.assertEqual(after.raw_model_b.xy_m, (7, 2))
        self.assertEqual(after.previous_fused_position, before.fused_position)
        self.assertEqual(after.fused_position, before.fused_position)
        self.assertFalse(after.position_fresh)
        self.assertEqual(after.position_age_ms, DELAY + 250)
        self.assertEqual(after.reason, "confirmed_stationary")

    def test_movement_requires_elapsed_non_stationary_time_before_the_ble_fix(self):
        self.tick(0, 1, (3, 1))
        self.assertEqual(self.tick(250, 0, (3.3, 1)).decision, "reject")
        self.assertEqual(self.tick(500, 0, (3.3, 1), acquired=300).decision, "reject")
        result = self.tick(750, 0, (3.8, 1))
        self.assertEqual(result.decision, "update")
        self.assertEqual(result.fused_position.xy_m, (3.8, 1))
        self.assertTrue(result.position_fresh)
        another = self.tick(1000, 0, (6, 1))
        self.assertEqual(another.allowed_displacement_m, 0.5)
        self.assertEqual(another.reason, "implausible_ble_jump")
        self.assertEqual(another.fused_position.xy_m, (3.8, 1))

    def test_missing_stale_duplicate_and_future_ble_do_not_refresh(self):
        first = self.tick(5000, 1, (1, 1))
        future = self.tick(5250, 0, (2, 1), arrives=6600)
        self.assertEqual(future.reason, "ble_timing_mismatch")
        self.assertEqual(self.tick(5500, 0, (2, 1), acquired=6000).reason, "future_ble")
        self.assertEqual(self.tick(5750, 0, (2, 1), acquired=2000).reason, "stale_ble")
        self.assertEqual(self.tick(6000, 0, (2, 1), acquired=5000).reason, "already_seen_ble")
        result = self.tick(6250, 0)
        self.assertEqual(result.reason, "no_ble_evaluation")
        self.assertEqual(first.fused_position, result.fused_position)
        self.assertFalse(result.position_fresh)

    def test_invalid_imu_clears_prior_allowance_and_leaves_fix_historical(self):
        first = self.tick(0, 1, (3, 1))
        self.tick(250, 0)
        self.tick(500, 0)
        invalid = self.tick(750, None, (3.25, 1))
        self.assertEqual(invalid.fused_position, first.fused_position)
        self.assertEqual(invalid.reason, "imu_unavailable")
        self.assertFalse(invalid.position_fresh)
        self.assertEqual(invalid.allowed_displacement_m, 0)
        self.assertEqual(self.tick(1000, 0, (3.4, 1)).decision, "reject")

    def test_one_endpoint_correction_from_recent_unspent_movement(self):
        self.tick(0, 1, (3, 1))
        self.tick(250, 0)
        self.tick(500, 0)
        self.tick(750, 0)
        self.tick(1000, 1)
        endpoint = self.tick(1250, 1, (3.75, 1), acquired=1100)
        self.assertEqual(endpoint.decision, "endpoint_correction")
        self.assertEqual(endpoint.fused_position.xy_m, (3.75, 1))
        self.assertEqual(self.tick(1500, 1, (3.9, 1)).reason, "confirmed_stationary")

    def test_endpoint_refuses_old_fix_large_jump_and_expired_allowance(self):
        self.tick(0, 1, (3, 1))
        self.tick(250, 0)
        self.tick(500, 0)
        self.tick(750, 0)
        old = self.tick(1000, 1, (3.25, 1), acquired=600)
        self.assertEqual(old.reason, "confirmed_stationary")
        self.assertEqual(self.tick(1250, 1, (4.5, 1)).decision, "reject")
        for t in (1500, 1750, 2000):
            self.tick(t, 1)
        self.assertEqual(self.tick(2250, 1, (3.25, 1)).reason, "confirmed_stationary")

    def test_workspace_bounds_reject_rather_than_clamp(self):
        result = self.tick(0, 1, (8.1, 1))
        self.assertEqual(result.reason, "ble_outside_workspace")
        self.assertEqual(result.raw_model_b.xy_m, (8.1, 1))
        self.assertIsNone(result.fused_position)
        self.assertEqual(self.tick(250, 1, (8, 2)).fused_position.xy_m, (8, 2))

    def test_worker_isolation_and_boot_and_session_reset(self):
        a = self.tick(0, 1, (3, 1))
        b_stream = ImuStream("WORKER_B", "boot", "session")
        b = self.tick(0, 1, (7, 1), stream=b_stream)
        self.assertEqual(self.tick(250, 1).fused_position, a.fused_position)
        self.assertEqual(self.tick(250, 1, stream=b_stream).fused_position, b.fused_position)
        session = replace(STREAM, session_id="session-2")
        self.assertIsNone(self.tick(500, 1, stream=session).fused_position)
        self.tick(750, 1, (5, 1), stream=session)
        self.assertIsNone(self.tick(1000, 1, stream=replace(session, boot_id="boot-2")).fused_position)

    def test_bad_time_and_stream_cannot_update_state(self):
        self.tick(0, 1, (3, 1))
        with self.assertRaisesRegex(ValueError, "advance"):
            self.tick(0, 0, (6, 1))
        wrong = ModelBObservation(replace(STREAM, session_id="other"), EPOCH + 250, EPOCH + 250, EPOCH, True, (3, 1))
        with self.assertRaisesRegex(ValueError, "common stream"):
            self.tick(250, 1, raw=wrong)
        with self.assertRaisesRegex(ValueError, "consistent acquisition clock"):
            imu = BinaryMotionEstimate(STREAM, 100, 0, True, "test", FEATURES)
            self.gate.evaluate(imu, reference_ms=EPOCH + 250, decision_at_ms=EPOCH + 250 + DELAY)
        self.assertEqual(self.tick(250, 1).fused_position.xy_m, (3, 1))


class CausalReplayTests(unittest.TestCase):
    @unittest.skipUnless(any((ROOT / "captures").glob("step-06-b-W01-R03-[0-9]*.jsonl")),
                         "Requires local W01-R03 walking recording")
    def test_unreceived_packets_cannot_change_prior_outputs(self):
        trial = read_trial("W01", attempt=3)
        raw = (ROOT / trial.source["path"]).read_bytes()
        records = [json.loads(line) for line in raw.splitlines()]
        start = next(row for row in records if row.get("marker") == "start")
        cutoff_host = start["host_unix_ms"] + 15_000
        cutoff_mono = start["host_monotonic_ms"] + 15_000
        truncated = [row for row in records[:-1] if row["type"] != "mqtt_packet"
                     or row["received_at_host_monotonic_ms"] < cutoff_mono]
        truncated.append({**records[-1], "ended_unix_ms": cutoff_host})
        binary = json.loads((BINARY_REPORT / "binary-thresholds.json").read_bytes())
        settings = {
            "imu_config": binary["config"], "ble_interval_ms": 1000, "processing_delay_ms": 1250,
            "fusion_config": vars(FusionConfig(2.0, 1000, 1.0, 250, 3000)),
        }
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / trial.source["path"]
            source.parent.mkdir()
            source.write_text("\n".join(map(json.dumps, truncated)) + "\n", encoding="utf-8")
            with patch("replay_motion_gated_positioning.ROOT", root):
                prefix = list(replay(trial, settings))
        full = [row for row in replay(trial, settings) if row.host_ms < cutoff_host]
        self.assertTrue(any(row.fused.position_fresh for row in prefix))
        self.assertEqual([(r.host_ms, r.fused, r.imu_reason) for r in prefix],
                         [(r.host_ms, r.fused, r.imu_reason) for r in full])


if __name__ == "__main__":
    unittest.main()
