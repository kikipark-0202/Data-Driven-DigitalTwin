"""Classify stationary IMU windows in one worker, boot and session."""

from collections import deque
from dataclasses import dataclass
from enum import StrEnum
import json
from math import hypot, isfinite, sqrt
from pathlib import Path
from statistics import fmean, pvariance
from typing import Literal

from imu_calibration import GyroBias, ImuMeasurement, ImuSample, ImuStream, convert_sample, imu_scale_from_configuration


class MotionState(StrEnum):
    STATIONARY = "STATIONARY"
    WALKING = "WALKING"
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True)
class MotionConfig:
    max_accel_magnitude_sd_g: float
    max_gyro_rms_dps: float
    window_ms: int = 1000
    nominal_sample_period_ms: int = 10
    min_sample_coverage: float = 0.65
    max_sample_gap_ms: int = 200
    max_sample_age_ms: int = 150
    stationary_confirmation_ms: int = 250

    def __post_init__(self):
        durations = (self.window_ms, self.nominal_sample_period_ms, self.max_sample_gap_ms,
                     self.max_sample_age_ms, self.stationary_confirmation_ms)
        if (any(type(value) is not int or value <= 0 for value in durations)
                or max(durations[1:]) > self.window_ms or self.nominal_sample_period_ms >= self.window_ms):
            raise ValueError("Motion timing must use positive integer milliseconds within the observation window")
        limits = (self.max_accel_magnitude_sd_g, self.max_gyro_rms_dps, self.min_sample_coverage)
        if (any(isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0 or not isfinite(value)
                for value in limits) or self.min_sample_coverage > 1):
            raise ValueError("Motion feature limits must be positive and coverage must be at most one")

    @property
    def max_accel_magnitude_variance_g2(self) -> float:
        return self.max_accel_magnitude_sd_g ** 2


@dataclass(frozen=True)
class WalkingConfig:
    min_accel_magnitude_sd_g: float
    min_gyro_rms_dps: float
    confirmation_ms: int = 250

    def __post_init__(self):
        limits = (self.min_accel_magnitude_sd_g, self.min_gyro_rms_dps)
        if (any(isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0 or not isfinite(value)
                for value in limits) or type(self.confirmation_ms) is not int or self.confirmation_ms <= 0):
            raise ValueError("Walking requires positive feature limits and confirmation time")


@dataclass(frozen=True)
class MotionFeatures:
    sample_count: int
    sample_coverage: float
    max_sample_gap_ms: int | None
    max_coverage_gap_ms: int
    latest_sample_age_ms: int | None
    accel_magnitude_sd_g: float | None
    accel_magnitude_variance_g2: float | None
    gyro_rms_dps: float | None


@dataclass(frozen=True)
class MotionEstimate:
    stream: ImuStream
    evaluation_monotonic_ms: int
    state: MotionState
    reason: str
    features: MotionFeatures


@dataclass(frozen=True)
class BinaryMotionEstimate:
    stream: ImuStream
    evaluation_monotonic_ms: int
    state: Literal[0, 1] | None
    valid: bool
    reason: str
    features: MotionFeatures


def load_candidate_bias(path: str | Path, *, worker_id: str) -> GyroBias:
    candidate = json.loads(Path(path).read_text(encoding="utf-8"))
    configuration = candidate["sensor_configuration"]
    if (candidate["schema_version"] != 1 or configuration["profile"] != "MPU6050"
            or configuration["axes"] != ["X", "Y", "Z"]):
        raise ValueError("Unsupported IMU calibration profile")
    try:
        scale = imu_scale_from_configuration(configuration)
    except ValueError as error:
        raise ValueError("Unsupported IMU calibration profile") from error
    provenance = candidate["provenance"]
    stream = ImuStream(**provenance["source_stream"])
    if worker_id != candidate["worker_id"] or worker_id != stream.worker_id:
        raise ValueError("IMU calibration belongs to a different worker")
    return GyroBias(stream, provenance["sample_count"], candidate["gyro_bias_xyz_counts"], scale)


class _ImuObservationWindow:
    """Evaluate raw samples against an advancing clock in their acquisition time domain.

    Feed samples in acquisition order and evaluate at or after the newest
    supplied sample. Use a separate detector for each confirmed boot/session.
    """

    def __init__(self, stream: ImuStream, bias: GyroBias, config: MotionConfig):
        if bias.source_stream.worker_id != stream.worker_id:
            raise ValueError("IMU calibration belongs to a different worker")
        self.stream = stream
        self.config = config
        self._bias = bias
        self._samples: deque[ImuMeasurement] = deque()
        self._latest: ImuSample | None = None
        self._first_ms: int | None = None

    def observe(self, sample: ImuSample) -> bool:
        if not isinstance(sample, ImuSample):
            raise ValueError("Motion detection requires original raw IMU samples")
        if sample.stream != self.stream:
            raise ValueError("IMU sample belongs to a different worker, boot or session")
        if self._latest is not None and (sample.seq <= self._latest.seq
                                         or sample.monotonic_ms <= self._latest.monotonic_ms):
            return False
        measurement = convert_sample(sample, self._bias)
        if self._first_ms is None:
            self._first_ms = sample.monotonic_ms
        self._latest = sample
        self._samples.append(measurement)
        self._discard_before_window(sample.monotonic_ms)
        return True

    def _discard_before_window(self, at_ms: int):
        cutoff = at_ms - self.config.window_ms
        while self._samples and self._samples[0].raw.monotonic_ms <= cutoff:
            self._samples.popleft()

    def _features(self, at_ms: int) -> MotionFeatures:
        stamps = [measurement.raw.monotonic_ms for measurement in self._samples]
        sample_count = len(stamps)
        age = at_ms - self._latest.monotonic_ms if self._latest is not None else None
        gaps = [right - left for left, right in zip(stamps, stamps[1:])]
        largest_gap = max(gaps, default=None)
        coverage_gap = (max(largest_gap or 0, stamps[0] - (at_ms - self.config.window_ms), at_ms - stamps[-1])
                        if stamps else self.config.window_ms)
        variance = pvariance(hypot(*measurement.accel_g) for measurement in self._samples) if stamps else None
        gyro_rms = sqrt(fmean(sum(axis * axis for axis in measurement.gyro_dps)
                              for measurement in self._samples)) if stamps else None
        return MotionFeatures(
            sample_count, sample_count * self.config.nominal_sample_period_ms / self.config.window_ms,
            largest_gap, coverage_gap, age, sqrt(variance) if variance is not None else None, variance, gyro_rms,
        )

    def _data_failure_reason(self, features: MotionFeatures, at_ms: int) -> str | None:
        config = self.config
        age = features.latest_sample_age_ms
        if age is None or self._first_ms is None:
            return "no_observations"
        if age > config.max_sample_age_ms:
            return "stale_observations"
        if at_ms - self._first_ms < config.window_ms:
            return "warming_up"
        if features.sample_count < 2 or features.sample_coverage < config.min_sample_coverage:
            return "insufficient_coverage"
        if features.max_coverage_gap_ms > config.max_sample_gap_ms:
            return "excessive_sample_gap"
        if any(axis in (-32_768, 32_767) for value in self._samples
               for axis in (*value.raw.accel_counts, *value.raw.gyro_counts)):
            return "saturated_observation"
        return None

    def _passes_stationary_thresholds(self, features: MotionFeatures) -> bool:
        variance = features.accel_magnitude_variance_g2
        gyro_rms = features.gyro_rms_dps
        return (variance is not None and gyro_rms is not None
                and variance <= self.config.max_accel_magnitude_variance_g2
                and gyro_rms <= self.config.max_gyro_rms_dps)

    def _validate_evaluation_time(self, at_ms: int, previous: MotionEstimate | BinaryMotionEstimate | None):
        if (type(at_ms) is not int or at_ms < 0
                or (self._latest is not None and at_ms < self._latest.monotonic_ms)
                or (previous is not None and at_ms < previous.evaluation_monotonic_ms)):
            raise ValueError("Evaluation must advance in acquisition time and cannot precede an admitted sample")


class ImuMotionDetector(_ImuObservationWindow):
    """Historical stationary and walking classifier retained for baseline replay."""

    def __init__(self, stream: ImuStream, bias: GyroBias, config: MotionConfig, *, walking: WalkingConfig | None = None):
        super().__init__(stream, bias, config)
        if walking is not None and (walking.min_accel_magnitude_sd_g <= config.max_accel_magnitude_sd_g
                                    or walking.min_gyro_rms_dps <= config.max_gyro_rms_dps
                                    or walking.confirmation_ms > config.window_ms):
            raise ValueError("Walking limits must leave an uncertainty band above stationary limits")
        self.walking = walking
        self._last_estimate: MotionEstimate | None = None
        self._qualifying_state: MotionState | None = None
        self._qualifying_since_ms: int | None = None

    def evaluate(self, at_ms: int) -> MotionEstimate:
        previous = self._last_estimate
        self._validate_evaluation_time(at_ms, previous)
        if previous is not None and at_ms == previous.evaluation_monotonic_ms:
            return previous
        self._discard_before_window(at_ms)
        features = self._features(at_ms)
        reason = self._data_failure_reason(features, at_ms)
        if reason is None and not self._passes_stationary_thresholds(features):
            reason = "outside_stationary_limits"
        candidate = MotionState.STATIONARY if reason is None else None
        confirmation_ms = self.config.stationary_confirmation_ms
        if (reason == "outside_stationary_limits" and self.walking is not None
                and features.accel_magnitude_sd_g is not None and features.gyro_rms_dps is not None
                and features.accel_magnitude_sd_g >= self.walking.min_accel_magnitude_sd_g
                and features.gyro_rms_dps >= self.walking.min_gyro_rms_dps):
            candidate = MotionState.WALKING
            confirmation_ms = self.walking.confirmation_ms
        state = MotionState.UNKNOWN
        if candidate is None:
            self._qualifying_state = None
            self._qualifying_since_ms = None
        else:
            if (candidate != self._qualifying_state or self._qualifying_since_ms is None or previous is None
                    or at_ms - previous.evaluation_monotonic_ms > self.config.window_ms):
                self._qualifying_state = candidate
                self._qualifying_since_ms = at_ms
            if at_ms - self._qualifying_since_ms >= confirmation_ms:
                state = candidate
                reason = f"{candidate.value.lower()}_confirmed"
            else:
                reason = f"awaiting_{candidate.value.lower()}_confirmation"

        self._last_estimate = MotionEstimate(self.stream, at_ms, state, reason, features)
        return self._last_estimate


class BinaryStationaryDetector(_ImuObservationWindow):
    """Return confirmed stationary (1), usable non-stationary (0), or no decision."""

    def __init__(self, stream: ImuStream, bias: GyroBias, config: MotionConfig):
        super().__init__(stream, bias, config)
        self._last_estimate: BinaryMotionEstimate | None = None
        self._stationary_since_ms: int | None = None
        self._incompatible_input = False

    def observe(self, sample: ImuSample) -> bool:
        if (not isinstance(sample, ImuSample) or sample.stream != self.stream
                or sample.scale != self._bias.scale):
            self._incompatible_input = True
            self._stationary_since_ms = None
            return False
        admitted = super().observe(sample)
        if admitted:
            self._incompatible_input = False
        return admitted

    def evaluate(self, at_ms: int) -> BinaryMotionEstimate:
        previous = self._last_estimate
        self._validate_evaluation_time(at_ms, previous)
        if previous is not None and at_ms == previous.evaluation_monotonic_ms and not self._incompatible_input:
            return previous
        self._discard_before_window(at_ms)
        features = self._features(at_ms)
        reason = "incompatible_observation" if self._incompatible_input else self._data_failure_reason(features, at_ms)
        state = None
        if reason is not None:
            self._stationary_since_ms = None
        elif not self._passes_stationary_thresholds(features):
            self._stationary_since_ms = None
            state, reason = 0, "outside_stationary_limits"
        else:
            contiguous = previous is not None and at_ms - previous.evaluation_monotonic_ms <= self.config.window_ms
            if self._stationary_since_ms is None or not contiguous:
                self._stationary_since_ms = at_ms
            if at_ms - self._stationary_since_ms >= self.config.stationary_confirmation_ms:
                state, reason = 1, "stationary_confirmed"
            else:
                if contiguous and previous.state == 0:
                    state = 0
                reason = "awaiting_stationary_confirmation"

        self._last_estimate = BinaryMotionEstimate(self.stream, at_ms, state, state is not None, reason, features)
        return self._last_estimate
