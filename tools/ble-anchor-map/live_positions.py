"""Coordinate live MQTT acquisition timestamps with the existing BLE positioner."""

from dataclasses import asdict
from threading import Event, Lock
import time
from typing import TYPE_CHECKING
from uuid import uuid4

from bounded_multilateration import DEFAULT_WORKSPACE, WorkspaceBounds, load_workspace_bounds, solve_bounded_multilateration
from live_sensor_fusion import LiveFusionSettings, LiveSensorFusion
from motion_gated_positioning import ModelBObservation
from wearable_mqtt import ANCHOR_IDS, unix_ms

if TYPE_CHECKING:
    from ble_positioning import CalibrationProfile


WORKER_ID = "WORKER_A"
WINDOW_MS = 3000
EVALUATION_INTERVAL_MS = 1000
CLOCK_TOLERANCE_MS = 250
MODEL_A = "model_a"
MODEL_B = "model_b"
MODEL_F = "model_f"
POSITIONING_MODELS = (MODEL_A, MODEL_B, MODEL_F)
METHODS = {MODEL_A: "unbounded_multilateration", MODEL_B: "bounded_multilateration", MODEL_F: "motion_gated_positioning"}
MODEL_FIELDS = ("valid", "failure_reason", "x_m", "y_m", "outside_workspace", "range_rmse_m", "range_residuals_m")


def monotonic_ms():
    return time.monotonic_ns() // 1_000_000


class LivePositions:
    def __init__(
        self, profile: "CalibrationProfile | None", *, selected_model=MODEL_A,
        workspace_bounds: WorkspaceBounds | None = None, wall_ms=unix_ms, elapsed_ms=monotonic_ms,
        fusion_settings: LiveFusionSettings | None = None,
    ):
        if selected_model not in POSITIONING_MODELS:
            raise ValueError(f"Unknown positioning model: {selected_model}")
        self._lock = Lock()
        self._profile = profile
        self._selected_model = selected_model
        self._workspace_bounds = load_workspace_bounds() if selected_model in (MODEL_B, MODEL_F) and workspace_bounds is None else workspace_bounds
        if selected_model == MODEL_F and (fusion_settings is None or fusion_settings.fusion.ble_window_ms != WINDOW_MS):
            raise ValueError("Model F requires the frozen sensor fusion settings and the existing BLE window")
        self._fusion_settings = fusion_settings if selected_model == MODEL_F else None
        self._run_id = str(uuid4())
        self._generation = 0
        self._anchor_coordinates = (
            {anchor.anchor_id: (anchor.x_m, anchor.y_m) for anchor in profile.anchors} if profile else {}
        )
        self._localization_ids = tuple(anchor.anchor_id[-2:] for anchor in profile.anchors) if profile else ()
        self._wall_ms = wall_ms
        self._elapsed_ms = elapsed_ms
        self._host_epoch_offset = wall_ms() - elapsed_ms()
        self._stream = None
        self._last_valid = None
        self._reset_acquisition()
        initial = self._unavailable(elapsed_ms() + self._host_epoch_offset, "awaiting_live_worker")
        self._latest_attempt = (self._with_fusion(initial["evaluation_timestamp"], None, initial["failure_reason"])
                                if self._fusion else self._with_models(initial))
        self._packet_count = 0
        self._raw_counts = dict.fromkeys(ANCHOR_IDS, 0)
        self._forwarded_counts = dict.fromkeys(self._localization_ids, 0)

    @classmethod
    def from_preliminary_profile(cls, *, selected_model=MODEL_A):
        workspace_bounds = load_workspace_bounds()
        fusion_settings = None
        try:
            from ble_positioning import DEFAULT_CANDIDATE, load_preliminary_profile

            profile = load_preliminary_profile()
        except (ImportError, OSError, ValueError):
            if selected_model == MODEL_F:
                raise ValueError("Model F preliminary RSSI profile is unavailable") from None
            profile = None
        if selected_model == MODEL_F:
            fusion_settings = LiveFusionSettings.load(DEFAULT_WORKSPACE, DEFAULT_CANDIDATE, WORKER_ID)
        return cls(profile, selected_model=selected_model, workspace_bounds=workspace_bounds, fusion_settings=fusion_settings)

    def _reset_acquisition(self):
        self._wearable_epoch_offset = None
        self._positioner = None
        self._generation += 1
        self._fusion = LiveSensorFusion(self._fusion_settings, self._workspace_bounds) if self._fusion_settings else None
        if self._fusion:
            self._last_valid = self._raw_attempt = self._last_imu_tick = self._last_ble_tick = None
        if self._profile is not None:
            from ble_positioning import BlePositioner

            self._positioner = BlePositioner(self._profile, observation_window_ms=WINDOW_MS)

    def _evaluation_time(self):
        elapsed = self._elapsed_ms()
        wall = self._wall_ms()
        projected = elapsed + self._host_epoch_offset
        if abs(wall - projected) > CLOCK_TOLERANCE_MS:
            # Await a new synchronized sample after a host clock step.
            self._host_epoch_offset = wall - elapsed
            self._reset_acquisition()
            return wall, False
        return projected, True

    def accept_ble_batch(self, worker, boot, session, status, samples, received_at):
        """Receive the MQTT receiver's validated batch before any latest-value reduction."""
        self.accept_sensor_batch(worker, boot, session, status, samples, (), None, received_at)

    def accept_sensor_batch(self, worker, boot, session, status, samples, imu_samples, imu_configuration, received_at):
        """Admit validated samples from the same packet together, before latest-value reduction."""
        if worker != WORKER_ID:
            return
        with self._lock:
            self._packet_count += 1
            for sample in samples:
                self._raw_counts[sample["anchor_id"]] += 1

            stream = (worker, boot, session)
            if stream != self._stream:
                self._stream = stream
                self._reset_acquisition()
            if self._profile is None:
                return
            _, stable = self._evaluation_time()
            if not stable or status.get("clock_synced") is not True:
                if self._wearable_epoch_offset is not None:
                    self._reset_acquisition()
                return

            eligible = [sample for sample in samples if sample["anchor_id"] in self._localization_ids]
            clock_samples = eligible or (imu_samples if self._fusion else ())
            if not clock_samples:
                return

            # Firmware supplies UTC = acquisition monotonic time + its NTP offset.
            # Receipt time checks plausibility; it never supplies an acquisition timestamp.
            offsets = {
                sample["unix_ms"] - sample["monotonic_ms"] if sample.get("unix_ms") is not None
                and sample["unix_ms"] <= received_at + CLOCK_TOLERANCE_MS else None
                for sample in clock_samples
            }
            if None in offsets or len(offsets) != 1:
                self._reset_acquisition()
                return
            offset = offsets.pop()
            if self._wearable_epoch_offset is not None and offset != self._wearable_epoch_offset:
                self._reset_acquisition()
                return
            if self._wearable_epoch_offset is None:
                if all(received_at - sample["unix_ms"] > WINDOW_MS for sample in clock_samples):
                    return
                self._wearable_epoch_offset = offset

            from ble_positioning import BleObservation

            for sample in eligible:
                observation = BleObservation(
                    worker, boot, session, sample["anchor_id"], sample["unix_ms"],
                    sample["rssi_dbm"], sample["seq"],
                )
                if self._positioner.observe(observation):
                    self._forwarded_counts[sample["anchor_id"]] += 1
            if self._fusion:
                self._fusion.accept_imu(stream, imu_samples, imu_configuration, offset, received_at, CLOCK_TOLERANCE_MS)

    def _unavailable(self, evaluation_timestamp, reason):
        worker, boot, session = self._stream or (WORKER_ID, None, None)
        return {
            "worker_id": worker, "boot_id": boot, "session_id": session,
            "evaluation_timestamp": evaluation_timestamp, "observation_timestamp": None,
            "valid": False, "failure_reason": reason, "x_m": None, "y_m": None,
            "anchors_used": (), "filtered_rssi_dbm": {}, "estimated_distances_m": {},
            "observation_ages_ms": {}, "range_rmse_m": None, "range_residuals_m": {}, "outside_workspace": None,
            "observation_window_ms": WINDOW_MS, "calibration_status": "PRELIMINARY",
        }

    def _with_models(self, attempt, *, model_b_fit=None, model_a_ms=None, model_b_ms=None, total_ms=None):
        model_a = {key: attempt[key] for key in MODEL_FIELDS}
        model_a["estimation_method"] = METHODS[MODEL_A]
        model_a["on_workspace_boundary"] = None
        if model_a["valid"] and self._workspace_bounds is not None:
            model_a["outside_workspace"] = not self._workspace_bounds.contains(model_a["x_m"], model_a["y_m"])

        if model_b_fit is None:
            model_b = {
                "valid": False, "failure_reason": attempt["failure_reason"] or "bounded_model_not_configured",
                "x_m": None, "y_m": None, "outside_workspace": None,
                "range_rmse_m": None, "range_residuals_m": {},
                "estimation_method": METHODS[MODEL_B], "on_workspace_boundary": None,
                "optimization_converged": False,
            }
        else:
            model_b = {
                "valid": model_b_fit.valid, "failure_reason": model_b_fit.failure_reason,
                "x_m": model_b_fit.x, "y_m": model_b_fit.y,
                "outside_workspace": False if model_b_fit.valid else None,
                "range_rmse_m": model_b_fit.range_rmse_m, "range_residuals_m": model_b_fit.range_residuals_m,
                "estimation_method": model_b_fit.estimation_method, "on_workspace_boundary": model_b_fit.on_workspace_boundary,
                "optimization_converged": model_b_fit.optimization_converged,
            }

        models = {MODEL_A: model_a, MODEL_B: model_b}
        raw_model = MODEL_B if self._fusion else self._selected_model
        return {
            **attempt, **models[raw_model], "selected_model": self._selected_model, "models": models,
            "runtime_ms": {"shared_input_and_model_a": model_a_ms, "model_b_solver": model_b_ms, "evaluation_total": total_ms},
        }

    def _with_fusion(self, now, result, reason=None, imu=None):
        raw = self._raw_attempt or self._with_models(self._unavailable(now, reason or "awaiting_ble_evaluation"))
        fields = ("observation_timestamp", "evaluation_timestamp", "reference_timestamp", "anchors_used",
                  "observation_ages_ms", "observation_window_ms", "calibration_status", "worker_id", "boot_id", "session_id")
        models = {name: {**position, **{key: raw.get(key) for key in fields}}
                  for name, position in raw["models"].items()}
        position = result.fused_position if result else None
        x, y = position.xy_m if position else (None, None)
        age = result.position_age_ms if position else None
        fresh = bool(result and result.position_fresh)
        imu_valid = imu.valid if imu is not None else False
        held_status = "stale" if not imu_valid or (age is not None and age > WINDOW_MS + self._fusion_settings.processing_delay_ms) else "held"
        model_f = {
            "worker_id": raw["worker_id"], "boot_id": raw["boot_id"], "session_id": raw["session_id"],
            "valid": position is not None, "failure_reason": None if position else (result.reason if result else reason),
            "x_m": x, "y_m": y, "outside_workspace": False if position else None,
            "on_workspace_boundary": self._workspace_bounds.on_boundary(x, y) if position else None,
            "range_rmse_m": None, "range_residuals_m": {},
            "estimation_method": METHODS[MODEL_F],
            "observation_timestamp": position.acquired_at_ms if position else None,
            "position_updated_timestamp": position.updated_at_ms if position else None,
            "evaluation_timestamp": now, "reference_timestamp": result.reference_ms if result else None,
            "position_fresh": fresh, "position_status": ("fresh" if fresh else held_status) if position else "unavailable",
            "position_age_ms": age, "preliminary": True,
            "imu_state": imu.state if imu_valid else None, "imu_valid": imu_valid,
            "imu_reason": imu.reason if imu is not None else reason,
            "imu_sample_count": imu.features.sample_count if imu is not None else 0,
            "ble_valid": result.ble_valid if result and result.raw_model_b else models[MODEL_B]["valid"],
            "decision": result.decision if result else "uninitialized",
            "decision_reason": result.reason if result else reason,
        }
        models[MODEL_F] = model_f
        return {**raw, **model_f, "models": models, "acquisition_generation": self._generation}

    def evaluate(self):
        started = time.perf_counter_ns()
        model_a_ms = None
        imu = None
        with self._lock:
            timestamp, stable = self._evaluation_time()
            reference = timestamp
            solve_ble = True
            fusion = self._fusion
            if fusion and stable:
                # Quantize to the host monotonic grid so consecutive IMU decisions
                # keep the frozen cadence despite ordinary thread scheduling jitter.
                elapsed = timestamp - self._host_epoch_offset
                tick = elapsed // self._fusion_settings.fusion.imu_interval_ms
                if tick == self._last_imu_tick:
                    return
                self._last_imu_tick = tick
                reference = (tick * self._fusion_settings.fusion.imu_interval_ms + self._host_epoch_offset
                             - self._fusion_settings.processing_delay_ms)
                ble_tick = elapsed // self._fusion_settings.ble_interval_ms
                solve_ble = ble_tick != self._last_ble_tick
                if solve_ble:
                    self._last_ble_tick = ble_tick
                if self._wearable_epoch_offset is not None:
                    imu = fusion.imu_at(self._stream, reference, self._wearable_epoch_offset)
            if self._profile is None:
                attempt = self._unavailable(timestamp, "preliminary_calibration_unavailable")
            elif not stable:
                attempt = self._unavailable(timestamp, "host_clock_discontinuity")
            elif self._stream is None:
                attempt = self._unavailable(timestamp, "awaiting_live_worker")
            elif self._wearable_epoch_offset is None:
                attempt = self._unavailable(timestamp, "acquisition_clock_unavailable")
            elif solve_ble:
                before_a = time.perf_counter_ns()
                estimate = self._positioner.estimate(*self._stream, observation_timestamp=reference)
                model_a_ms = (time.perf_counter_ns() - before_a) / 1_000_000
                attempt = asdict(estimate)
                attempt["evaluation_timestamp"] = timestamp
                if fusion:
                    attempt["reference_timestamp"] = reference
                attempt["observation_timestamp"] = max(
                    (reference - estimate.observation_ages_ms[name] for name in estimate.anchors_used),
                    default=None,
                )
            else:
                attempt = None
            source_positioner = self._positioner

        # One acquisition window and range conversion feeds both solvers. The
        # bounded fit runs outside the receiver lock so MQTT admission can continue.
        model_b_fit = None
        model_b_ms = None
        distances = attempt["estimated_distances_m"] if attempt else {}
        if self._workspace_bounds is not None and len(distances) >= 3:
            anchor_ids = tuple(distances)
            anchor_xy = tuple(self._anchor_coordinates[name] for name in anchor_ids)
            before_b = time.perf_counter_ns()
            model_b_fit = solve_bounded_multilateration(anchor_ids, anchor_xy, tuple(distances.values()), self._workspace_bounds)
            model_b_ms = (time.perf_counter_ns() - before_b) / 1_000_000

        with self._lock:
            # A boot, session, or clock change may invalidate the inputs while solving.
            if self._positioner is not source_positioner:
                attempt = self._unavailable(timestamp, "acquisition_changed_during_evaluation")
                model_b_fit = None
                imu = None
            raw = (self._with_models(attempt, model_b_fit=model_b_fit, model_a_ms=model_a_ms, model_b_ms=model_b_ms,
                                    total_ms=(time.perf_counter_ns() - started) / 1_000_000)
                   if attempt else None)
            if self._fusion:
                now = self._elapsed_ms() + self._host_epoch_offset
                if raw:
                    self._raw_attempt = raw
                model_b = (raw["models"][MODEL_B] if raw else None)
                observation = None
                if imu is not None and model_b is not None:
                    valid = model_b["valid"]
                    observation = ModelBObservation(
                        imu.stream, reference, now, raw["observation_timestamp"], valid,
                        (model_b["x_m"], model_b["y_m"]) if valid else None,
                        model_b["failure_reason"], model_b["on_workspace_boundary"],
                    )
                result = self._fusion.gate.evaluate(imu, reference_ms=reference, decision_at_ms=now, ble=observation) if imu else None
                latest = self._with_fusion(now, result, attempt["failure_reason"] if attempt else None, imu)
            else:
                latest = raw
            self._latest_attempt = latest
            if latest["valid"] and (not self._fusion or latest["position_fresh"]):
                self._last_valid = latest

    def run(self, stopped: Event):
        interval = (self._fusion_settings.fusion.imu_interval_ms if self._fusion_settings else EVALUATION_INTERVAL_MS) / 1000
        deadline = time.monotonic()
        while not stopped.wait(max(0, deadline - time.monotonic())):
            self.evaluate()
            deadline += interval
            now = time.monotonic()
            if deadline < now:
                deadline += (int((now - deadline) / interval) + 1) * interval

    def snapshot(self):
        with self._lock:
            now = self._wall_ms()
            latest = self._latest_attempt
            if self._fusion and latest.get("acquisition_generation") != self._generation:
                latest = self._with_fusion(now, None, "acquisition_changed")
            if self._fusion:
                age = max(0, now - latest["observation_timestamp"]) if latest["valid"] else None
                live_clock = -CLOCK_TOLERANCE_MS <= now - latest["evaluation_timestamp"] <= self._fusion_settings.ble_interval_ms
                updates = {"position_age_ms": age}
                if not live_clock:
                    updates.update({
                        "position_fresh": False, "position_status": "stale" if latest["valid"] else "unavailable",
                        "imu_state": None, "imu_valid": False, "imu_reason": "evaluation_unavailable",
                        "decision": "hold" if latest["valid"] else "uninitialized", "decision_reason": "evaluation_unavailable",
                    })
                models = {**latest["models"], MODEL_F: {**latest["models"][MODEL_F], **updates}}
                latest = {**latest, **updates, "models": models}
            return {
                "now": now,
                "positioning_run_id": self._run_id,
                "selected_model": self._selected_model,
                "workspace_bounds_m": asdict(self._workspace_bounds) if self._workspace_bounds else None,
                "anchor_coordinates_m": self._anchor_coordinates,
                "latest_attempt": latest,
                "last_valid": self._last_valid,
                "diagnostics": {
                    "mqtt_packets_received": self._packet_count,
                    "accepted_raw_ble_observations": dict(self._raw_counts),
                    "forwarded_ble_observations": dict(self._forwarded_counts),
                    "accepted_imu_observations": self._fusion.accepted_imu_count if self._fusion else None,
                },
            }
