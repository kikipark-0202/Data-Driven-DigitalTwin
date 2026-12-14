"""Causal position updates from bounded BLE fixes and binary IMU observations."""

from dataclasses import dataclass
from math import dist, isfinite

from bounded_multilateration import WorkspaceBounds
from imu_calibration import ImuStream
from imu_motion import BinaryMotionEstimate


@dataclass(frozen=True)
class FusionConfig:
    max_speed_mps: float
    endpoint_window_ms: int
    endpoint_max_correction_m: float
    imu_interval_ms: int
    ble_window_ms: int

    def __post_init__(self):
        durations = (self.endpoint_window_ms, self.imu_interval_ms, self.ble_window_ms)
        limits = (self.max_speed_mps, self.endpoint_max_correction_m)
        if (any(type(t) is not int or t <= 0 for t in durations)
                or any(type(x) not in (int, float) or not isfinite(x) or x <= 0 for x in limits)
                or self.endpoint_window_ms > self.ble_window_ms):
            raise ValueError("Fusion limits must be positive and finite, with endpoint time within the BLE window")


@dataclass(frozen=True)
class ModelBObservation:
    stream: ImuStream
    reference_ms: int
    available_at_ms: int
    acquired_at_ms: int | None
    valid: bool
    xy_m: tuple[float, float] | None
    reason: str | None = None
    on_boundary: bool | None = None


@dataclass(frozen=True)
class FusedPosition:
    xy_m: tuple[float, float]
    acquired_at_ms: int
    updated_at_ms: int
    preliminary: bool = True


@dataclass(frozen=True)
class FusionEstimate:
    stream: ImuStream
    reference_ms: int
    decision_at_ms: int
    raw_model_b: ModelBObservation | None
    ble_valid: bool | None
    imu_state: int | None
    imu_valid: bool
    fused_position: FusedPosition | None
    previous_fused_position: FusedPosition | None
    position_age_ms: int | None
    position_fresh: bool
    decision: str
    reason: str
    allowed_displacement_m: float
    candidate_displacement_m: float | None


@dataclass
class _StreamState:
    stream: ImuStream
    reference_ms: int | None = None
    decision_at_ms: int | None = None
    imu_state: int | None = None
    imu_offset_ms: int | None = None
    moving_ms: int = 0
    moving_since_ms: int | None = None
    stop_ms: int | None = None
    latest_ble_ms: int | None = None
    position: FusedPosition | None = None


class MotionGatedPositioner:
    """Retain one active boot/session per worker; switching streams clears that worker's state."""

    def __init__(self, config: FusionConfig, bounds: WorkspaceBounds):
        self.config = config
        self.bounds = bounds
        self._workers: dict[str, _StreamState] = {}

    def _ble_status(self, state, ble, reference_ms, decision_at_ms):
        if ble is None:
            return None, "no_ble_evaluation"
        if ble.reference_ms != reference_ms or not reference_ms <= ble.available_at_ms <= decision_at_ms:
            return False, "ble_timing_mismatch"
        if not ble.valid or ble.xy_m is None or ble.acquired_at_ms is None:
            return False, ble.reason or "invalid_ble"
        age = reference_ms - ble.acquired_at_ms
        if age < 0 or ble.acquired_at_ms > ble.available_at_ms:
            return False, "future_ble"
        if age > self.config.ble_window_ms:
            return False, "stale_ble"
        if not self.bounds.contains(*ble.xy_m):
            return False, "ble_outside_workspace"
        if state.latest_ble_ms is not None and ble.acquired_at_ms <= state.latest_ble_ms:
            return True, "already_seen_ble"
        state.latest_ble_ms = ble.acquired_at_ms
        return True, None

    def evaluate(self, imu: BinaryMotionEstimate, *, reference_ms: int, decision_at_ms: int,
                 ble: ModelBObservation | None = None) -> FusionEstimate:
        """Process an already available IMU evaluation and optional Model B fix at the same acquisition reference."""
        stream = imu.stream
        if (type(reference_ms) is not int or type(decision_at_ms) is not int or decision_at_ms < reference_ms
                or (ble is not None and ble.stream != stream)):
            raise ValueError("Fusion inputs require a common stream and ordered acquisition and decision times")
        state = self._workers.get(stream.worker_id)
        offset = reference_ms - imu.evaluation_monotonic_ms
        if state is not None and decision_at_ms <= state.decision_at_ms:
            raise ValueError("Fusion decisions must advance in host time")
        if state is None or state.stream != stream:
            state = _StreamState(stream, imu_offset_ms=offset)
            self._workers[stream.worker_id] = state
        if offset != state.imu_offset_ms or (state.reference_ms is not None and reference_ms <= state.reference_ms):
            raise ValueError("Fusion evaluations require an advancing, consistent acquisition clock")
        previous = state.position
        imu_state = imu.state if imu.valid else None
        if imu_state not in (None, 0, 1) or imu.valid != (imu_state is not None):
            raise ValueError("Invalid binary IMU output")
        age_step = reference_ms - state.reference_ms if state.reference_ms is not None else 0
        contiguous = 0 < age_step <= self.config.imu_interval_ms
        if not contiguous or imu_state is None:
            state.moving_ms, state.moving_since_ms, state.stop_ms = 0, None, None
        if imu_state == 0:
            state.stop_ms = None
            if contiguous and state.imu_state == 0:
                state.moving_ms += age_step
            else:
                state.moving_ms, state.moving_since_ms = 0, reference_ms
        elif imu_state == 1:
            if contiguous and state.imu_state == 0:
                state.stop_ms = reference_ms
            if state.stop_ms is None or reference_ms - state.stop_ms > self.config.endpoint_window_ms:
                state.moving_ms, state.moving_since_ms, state.stop_ms = 0, None, None

        ble_valid, blocked = self._ble_status(state, ble, reference_ms, decision_at_ms)
        candidate_distance = dist(previous.xy_m, ble.xy_m) if previous and ble_valid else None
        credited_ms = state.moving_ms
        if ble_valid and state.moving_since_ms is not None:
            credited_ms = min(credited_ms, max(0, ble.acquired_at_ms - state.moving_since_ms))
        limit = self.config.max_speed_mps * credited_ms / 1000
        if imu_state == 1:
            limit = min(limit, self.config.endpoint_max_correction_m)
        decision, reason = ("uninitialized" if previous is None else "hold"), blocked
        if imu_state is None:
            reason = "imu_unavailable"
        elif blocked is None:
            if previous is None:
                decision, reason = "initialize", "first_usable_model_b"
            elif imu_state == 1 and (state.stop_ms is None or ble.acquired_at_ms < state.stop_ms - self.config.imu_interval_ms):
                reason = "confirmed_stationary"
            elif candidate_distance == 0:
                reason = "unchanged_coordinates"
            elif candidate_distance > limit:
                decision, reason = "reject", "implausible_ble_jump"
            elif imu_state == 1:
                decision, reason = "endpoint_correction", "recent_movement_endpoint"
            else:
                decision, reason = "update", "plausible_ble_during_non_stationary"
        fresh = decision in ("initialize", "update", "endpoint_correction")
        if fresh:
            state.position = FusedPosition(ble.xy_m, ble.acquired_at_ms, decision_at_ms)
            state.moving_ms, state.moving_since_ms, state.stop_ms = 0, reference_ms if imu_state == 0 else None, None
        state.reference_ms, state.decision_at_ms, state.imu_state = reference_ms, decision_at_ms, imu_state
        return FusionEstimate(
            stream, reference_ms, decision_at_ms, ble, ble_valid, imu_state, imu_state is not None,
            state.position, previous, decision_at_ms - state.position.acquired_at_ms if state.position else None,
            fresh, decision, reason, limit, candidate_distance,
        )
