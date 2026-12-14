"""Verify live MQTT admission, clock handling, and HTTP position output."""

import io
import json
import math
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from ble_positioning import DEFAULT_CANDIDATE, load_preliminary_profile
from bounded_multilateration import DEFAULT_WORKSPACE, load_workspace_bounds, solve_bounded_multilateration
from live_positions import MODEL_A, MODEL_B, MODEL_F, WORKER_ID, LivePositions
from live_sensor_fusion import LiveFusionSettings
from multilateration import solve_multilateration
from serve import MapRequest
from wearable_mqtt import WearableObservations, start_receiver


EPOCH = 1_797_220_000_000


class TestClock:
    def __init__(self):
        self.wall = EPOCH
        self.elapsed = 100_000

    def advance(self, duration_ms):
        self.wall += duration_ms
        self.elapsed += duration_ms


class RequestSocket:
    def __init__(self, path):
        self.request = f"GET {path} HTTP/1.0\r\n\r\n".encode()
        self.response = bytearray()

    def makefile(self, mode, buffering):
        return io.BytesIO(self.request)

    def sendall(self, data):
        self.response.extend(data)


class LivePositionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.profile = load_preliminary_profile()

    def setUp(self):
        self.clock = TestClock()
        self.positions = LivePositions(self.profile, wall_ms=lambda: self.clock.wall, elapsed_ms=lambda: self.clock.elapsed)
        self.wearables = WearableObservations(on_ble_batch=self.positions.accept_ble_batch)

    def payload(self, xy=(2.1, 1.0), *, seq=1, include=("01", "02", "04"),
                boot="boot-1", session="session-1", worker="WORKER_A", clock_synced=True, double=False):
        ble = []
        for index, anchor in enumerate(self.profile.anchors):
            anchor_id = anchor.anchor_id[-2:]
            if anchor_id not in include:
                continue
            distance = math.dist(xy, (anchor.x_m, anchor.y_m))
            rssi = round(anchor.reference_rssi_dbm - 10 * anchor.path_loss_exponent
                         * math.log10(distance / anchor.reference_distance_m))
            for sample_number, jitter in enumerate((-2, 2) if double else (0,)):
                elapsed = self.clock.elapsed - 700 + 100 * sample_number
                ble.append({
                    "anchor_id": anchor_id, "rssi_dbm": rssi + jitter,
                    "seq": seq * 10 + index * 2 + sample_number,
                    "monotonic_ms": elapsed, "unix_ms": self.clock.wall - self.clock.elapsed + elapsed,
                })
        ble.append({"anchor_id": "03", "rssi_dbm": -60, "seq": seq * 10 + 8,
                    "monotonic_ms": self.clock.elapsed - 800, "unix_ms": self.clock.wall - 800})
        return {
            "seq": seq,
            "wearable": {"schema_version": 1, "worker_id": worker, "boot_id": boot, "session_id": session,
                         "ble": ble, "imu": [], "status": {"clock_synced": clock_synced}},
        }

    def feed(self, **kwargs):
        payload = self.payload(**kwargs)
        self.wearables.accept(payload, self.clock.wall)
        self.positions.evaluate()
        return self.positions.snapshot()["latest_attempt"]

    def configure_models(self, selected_model):
        self.positions = LivePositions(
            self.profile, selected_model=selected_model, workspace_bounds=load_workspace_bounds(),
            wall_ms=lambda: self.clock.wall, elapsed_ms=lambda: self.clock.elapsed,
        )
        self.wearables = WearableObservations(on_ble_batch=self.positions.accept_ble_batch)

    def get(self, path):
        socket = RequestSocket(path)
        server = SimpleNamespace(positions=self.positions, wearables=self.wearables)
        MapRequest(socket, ("127.0.0.1", 0), server)
        header, body = bytes(socket.response).split(b"\r\n\r\n", 1)
        self.assertIn(b"200 OK", header)
        self.assertIn(b"Cache-Control: no-store", header)
        return json.loads(body)

    def test_mqtt_message_forwards_every_accepted_ble_sample_before_latest_reduction(self):
        client = Mock()
        client.loop_start.return_value = 0
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            (path / "mqtt_config.py").write_text(
                "SERVER='example.test'\nPORT=8883\nTOPIC='telemetry'\nCA_FILE='ca.pem'\n"
                "USERNAME='test'\nPASSWORD='test'\n", encoding="utf-8",
            )
            with patch("paho.mqtt.client.Client", return_value=client):
                start_receiver(path, self.wearables)
        message = SimpleNamespace(retain=False, topic="telemetry", payload=json.dumps(self.payload(double=True)).encode())
        with patch("wearable_mqtt.unix_ms", return_value=self.clock.wall):
            client.on_message(client, None, message)
            client.on_message(client, None, message)
        self.positions.evaluate()
        snapshot = self.get("/api/positions")
        latest = snapshot["latest_attempt"]
        telemetry = self.get("/api/wearables")["workers"][0]["anchors"]
        self.assertEqual(set(telemetry), {"01", "02", "03", "04"})
        self.assertTrue(latest["valid"])
        self.assertEqual(latest["sample_counts"], dict.fromkeys(["DT_ANCHOR_01", "DT_ANCHOR_02", "DT_ANCHOR_04"], 2))
        self.assertEqual(telemetry["01"]["rssi_dbm"] - latest["filtered_rssi_dbm"]["DT_ANCHOR_01"], 2)
        self.assertEqual(snapshot["diagnostics"]["mqtt_packets_received"], 1)
        self.assertEqual(snapshot["diagnostics"]["accepted_raw_ble_observations"]["03"], 1)
        self.assertNotIn("03", snapshot["diagnostics"]["forwarded_ble_observations"])
        self.assertEqual(latest["evaluation_timestamp"], self.clock.wall)
        self.assertEqual(latest["observation_timestamp"], self.clock.wall - 600)

    def test_http_returns_unclamped_estimator_output_and_separate_history(self):
        location = (10.4, 1.0)
        valid = self.feed(xy=location)
        self.assertTrue(valid["valid"])
        self.assertTrue(valid["outside_workspace"])
        self.assertGreater(valid["x_m"], 8)
        self.assertEqual(self.get("/api/positions")["latest_attempt"]["x_m"], valid["x_m"])
        self.assertEqual(self.get("/api/positions")["last_valid"]["x_m"], valid["x_m"])

        self.clock.advance(3001)
        self.positions.evaluate()
        expired = self.get("/api/positions")
        self.assertFalse(expired["latest_attempt"]["valid"])
        self.assertEqual(expired["latest_attempt"]["failure_reason"], "insufficient_fresh_anchors")
        self.assertIsNone(expired["latest_attempt"]["observation_timestamp"])
        self.assertIsNone(expired["latest_attempt"]["x_m"])
        self.assertIsNone(expired["latest_attempt"]["y_m"])
        self.assertEqual(expired["last_valid"]["evaluation_timestamp"], valid["evaluation_timestamp"])
        self.assertEqual(expired["last_valid"]["x_m"], valid["x_m"])

        new = self.feed(seq=2)
        self.assertTrue(new["valid"])
        self.assertGreater(new["observation_timestamp"], valid["observation_timestamp"])

    def test_missing_anchors_return_invalid_attempt(self):
        state = self.feed(include=("01", "02"))
        self.assertEqual(state["failure_reason"], "insufficient_fresh_anchors")
        self.assertIsNone(state["x_m"])
        self.assertIsNone(state["y_m"])
        self.assertEqual(state["anchor_failures"], {"DT_ANCHOR_04": "missing"})

    def test_both_solvers_receive_the_same_ranges_and_api_displays_selected_boundary_fit(self):
        self.configure_models(MODEL_B)
        with (
            patch("ble_positioning.solve_multilateration", wraps=solve_multilateration) as model_a,
            patch("live_positions.solve_bounded_multilateration", wraps=solve_bounded_multilateration) as model_b,
        ):
            self.feed(xy=(10.4, 1.0))
        a_ids, a_xy, a_distances = model_a.call_args.args
        b_ids, b_xy, b_distances, bounds = model_b.call_args.args
        self.assertEqual(a_ids, b_ids)
        self.assertEqual(tuple(a_xy), b_xy)
        self.assertEqual(a_distances, b_distances)
        snapshot = self.get("/api/positions")
        latest = snapshot["latest_attempt"]
        a, b = latest["models"][MODEL_A], latest["models"][MODEL_B]
        self.assertEqual(snapshot["selected_model"], MODEL_B)
        self.assertEqual(b_ids, tuple(latest["anchors_used"]))
        self.assertEqual(b_distances, tuple(latest["estimated_distances_m"].values()))
        self.assertEqual(latest["observation_timestamp"], self.clock.wall - 700)
        self.assertTrue(a["valid"])
        self.assertTrue(a["outside_workspace"])
        self.assertTrue(b["valid"])
        self.assertTrue(bounds.contains(b["x_m"], b["y_m"]))
        self.assertTrue(b["on_workspace_boundary"])
        self.assertEqual(latest["x_m"], b["x_m"])
        self.assertEqual(latest["y_m"], b["y_m"])
        self.assertEqual(latest["range_rmse_m"], b["range_rmse_m"])
        self.assertGreater(latest["runtime_ms"]["model_b_solver"], 0)

    def test_missing_and_expired_anchors_leave_both_models_invalid(self):
        self.configure_models(MODEL_B)
        with patch("live_positions.solve_bounded_multilateration") as model_b:
            missing = self.feed(include=("01", "02"))
        model_b.assert_not_called()
        self.assertFalse(missing["valid"])
        self.assertIsNone(missing["x_m"])
        for model in missing["models"].values():
            self.assertFalse(model["valid"])
            self.assertIsNone(model["x_m"])
            self.assertIsNone(model["y_m"])
            self.assertEqual(model["failure_reason"], "insufficient_fresh_anchors")

        valid = self.feed(seq=2)
        self.assertTrue(valid["valid"])
        self.clock.advance(3001)
        self.positions.evaluate()
        expired = self.get("/api/positions")
        self.assertEqual(expired["latest_attempt"]["failure_reason"], "insufficient_fresh_anchors")
        self.assertTrue(all(not model["valid"] for model in expired["latest_attempt"]["models"].values()))
        self.assertEqual(expired["last_valid"]["evaluation_timestamp"], valid["evaluation_timestamp"])

    def test_selecting_model_a_restores_unbounded_display_with_both_diagnostics(self):
        self.configure_models(MODEL_A)
        latest = self.feed(xy=(10.4, 1.0))
        self.assertEqual(latest["selected_model"], MODEL_A)
        self.assertTrue(latest["outside_workspace"])
        self.assertEqual(latest["x_m"], latest["models"][MODEL_A]["x_m"])
        self.assertTrue(latest["models"][MODEL_B]["on_workspace_boundary"])

    def test_stream_change_while_bounded_solver_runs_discards_both_old_outputs(self):
        self.configure_models(MODEL_B)

        def change_boot(*args):
            self.wearables.accept(self.payload(boot="boot-2", include=("04",)), self.clock.wall)
            return solve_bounded_multilateration(*args)

        with patch("live_positions.solve_bounded_multilateration", side_effect=change_boot):
            latest = self.feed()
        self.assertEqual(latest["boot_id"], "boot-2")
        self.assertEqual(latest["failure_reason"], "acquisition_changed_during_evaluation")
        self.assertTrue(all(not model["valid"] and model["x_m"] is None for model in latest["models"].values()))

    def test_unsynced_or_inconsistent_acquisition_time_is_not_replaced_by_arrival(self):
        unsynced = self.feed(clock_synced=False)
        self.assertEqual(unsynced["failure_reason"], "acquisition_clock_unavailable")
        payload = self.payload(seq=2)
        payload["wearable"]["ble"][0]["unix_ms"] = None
        self.wearables.accept(payload, self.clock.wall)
        self.positions.evaluate()
        unavailable = self.get("/api/positions")["latest_attempt"]
        self.assertEqual(unavailable["failure_reason"], "acquisition_clock_unavailable")
        self.assertIsNone(unavailable["observation_timestamp"])
        self.assertTrue(self.feed(seq=3)["valid"])

    def test_loss_of_synchronized_clock_and_host_clock_step_invalidate_buffered_xy(self):
        self.assertTrue(self.feed()["valid"])
        self.assertEqual(self.feed(seq=2, clock_synced=False)["failure_reason"], "acquisition_clock_unavailable")
        self.assertTrue(self.feed(seq=3)["valid"])
        self.clock.wall += 5000
        self.positions.evaluate()
        self.assertEqual(self.get("/api/positions")["latest_attempt"]["failure_reason"], "host_clock_discontinuity")
        self.assertTrue(self.feed(seq=4)["valid"])

    def test_worker_boot_and_session_isolation_in_live_receiver(self):
        self.assertEqual(self.feed(worker="WORKER_B")["failure_reason"], "awaiting_live_worker")
        self.assertTrue(self.feed()["valid"])
        second_session = self.feed(seq=2, session="session-2", include=("01", "02"))
        self.assertFalse(second_session["valid"])
        self.assertEqual(second_session["session_id"], "session-2")
        second_boot = self.feed(boot="boot-2", include=("04",))
        self.assertFalse(second_boot["valid"])
        self.assertEqual(second_boot["boot_id"], "boot-2")
        self.assertEqual(self.feed(seq=3)["boot_id"], "boot-2")

    def configure_fusion(self):
        settings = LiveFusionSettings.load(DEFAULT_WORKSPACE, DEFAULT_CANDIDATE, WORKER_ID)
        self.positions = LivePositions(
            self.profile, selected_model=MODEL_F, fusion_settings=settings, workspace_bounds=load_workspace_bounds(),
            wall_ms=lambda: self.clock.wall, elapsed_ms=lambda: self.clock.elapsed,
        )
        self.wearables = WearableObservations(on_sensor_batch=self.positions.accept_sensor_batch)
        return settings

    def fusion_packet(self, settings, sequence, *, gyro=False, **kwargs):
        payload = self.payload(seq=sequence, **kwargs)
        offset = self.clock.wall - self.clock.elapsed
        entries = payload["wearable"]["imu"]
        for index in range(25):
            acquired = self.clock.elapsed - 1100 + index * 10
            entries.append({"seq": sequence * 25 + index, "monotonic_ms": acquired, "unix_ms": acquired + offset,
                            "accel_counts": [4096, 0, 0], "gyro_counts": [-332, 53, 2000 if gyro else -2]})
        payload["imu_configuration"] = settings.bias.scale.metadata()
        return payload

    def test_model_f_http_delay_initialization_holds_and_expires_without_refreshing(self):
        settings = self.configure_fusion()
        self.wearables.accept(self.fusion_packet(settings, 1), self.clock.wall)
        self.positions.evaluate()
        first = self.get("/api/positions")["latest_attempt"]
        self.assertEqual(first["imu_sample_count"], 0)
        self.assertFalse(first["models"][MODEL_B]["valid"])
        self.assertIsNone(first["x_m"])
        for i in range(2, 17):
            self.clock.advance(250)
            self.wearables.accept(self.fusion_packet(settings, i), self.clock.wall)
            self.positions.evaluate()
        active = self.get("/api/positions")
        latest = active["latest_attempt"]
        self.assertEqual(latest["imu_state"], 1)
        self.assertEqual(latest["position_status"], "held")
        self.assertTrue(latest["models"][MODEL_A]["valid"])
        self.assertTrue(latest["models"][MODEL_B]["valid"])
        self.assertTrue(latest["models"][MODEL_F]["valid"])
        self.assertTrue(active["last_valid"]["position_fresh"])
        self.assertEqual(active["diagnostics"]["accepted_imu_observations"], 400)
        self.assertEqual(self.get("/api/wearables")["workers"][0]["imu"]["seq"], 424)
        self.clock.advance(4500)
        stalled = self.get("/api/positions")["latest_attempt"]
        self.assertEqual(stalled["decision_reason"], "evaluation_unavailable")
        self.assertEqual(stalled["position_status"], "stale")
        self.assertIsNone(stalled["imu_state"])
        self.positions.evaluate()
        stale = self.get("/api/positions")["latest_attempt"]
        self.assertIsNone(stale["imu_state"])
        self.assertFalse(stale["models"][MODEL_B]["valid"])
        self.assertEqual(stale["position_status"], "stale")
        self.assertFalse(stale["position_fresh"])
        self.assertEqual(stale["position_updated_timestamp"], latest["position_updated_timestamp"])
        self.assertEqual(stale["observation_timestamp"], latest["observation_timestamp"])
        self.assertGreater(stale["position_age_ms"], latest["position_age_ms"])

    def test_model_f_receives_non_stationary_imu_at_the_delayed_reference(self):
        settings = self.configure_fusion()
        for i in range(1, 38):
            self.wearables.accept(self.fusion_packet(settings, i, gyro=i >= 15, xy=(2.1 if i < 15 else 3.0, 1.0)),
                                  self.clock.wall)
            self.positions.evaluate()
            self.clock.advance(250)
        latest = self.get("/api/positions")["latest_attempt"]
        self.assertEqual(latest["imu_state"], 0)
        original = self.get("/api/positions")["last_valid"]
        self.assertEqual(original["decision"], "update")
        self.assertEqual(original["observation_timestamp"], original["models"][MODEL_B]["observation_timestamp"])

    def test_model_f_new_session_discards_old_position_and_rejects_retired_packets(self):
        settings = self.configure_fusion()
        for i in range(1, 15):
            self.wearables.accept(self.fusion_packet(settings, i), self.clock.wall)
            self.positions.evaluate()
            self.clock.advance(250)
        self.assertTrue(self.get("/api/positions")["latest_attempt"]["valid"])
        self.wearables.accept(self.fusion_packet(settings, 1, session="session-2"), self.clock.wall)
        reset = self.get("/api/positions")
        self.assertFalse(reset["latest_attempt"]["valid"])
        self.assertIsNone(reset["last_valid"])
        self.wearables.accept(self.fusion_packet(settings, 16, session="session-1"), self.clock.wall)
        self.positions.evaluate()
        self.assertEqual(self.get("/api/positions")["latest_attempt"]["session_id"], "session-2")


if __name__ == "__main__":
    unittest.main()
