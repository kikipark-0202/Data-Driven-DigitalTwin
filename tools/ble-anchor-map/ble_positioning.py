"""Independent BLE-only positioning from acquisition-timestamped RSSI."""

from bisect import bisect_left, bisect_right, insort
from collections import OrderedDict
from dataclasses import dataclass
import json
from operator import itemgetter
from pathlib import Path
from statistics import median
from typing import ClassVar

from multilateration import solve_multilateration
from rssi_ranging import finite_number, rssi_to_distance


DEFAULT_CANDIDATE = Path(__file__).resolve().parents[2] / "reports/step-03-e/candidate-calibration.json"
PRELIMINARY_ANCHORS = ("DT_ANCHOR_01", "DT_ANCHOR_02", "DT_ANCHOR_04")
_SHORT_ANCHORS = {anchor[-2:]: anchor for anchor in PRELIMINARY_ANCHORS}
_TIME = itemgetter(0)
MAX_SAMPLES_PER_ANCHOR = 256


@dataclass(frozen=True)
class AnchorCalibration:
    anchor_id: str
    x_m: float
    y_m: float
    height_m: float
    reference_rssi_dbm: float
    path_loss_exponent: float
    reference_distance_m: float


@dataclass(frozen=True)
class CalibrationProfile:
    calibration_status: ClassVar[str] = "PRELIMINARY"
    anchors: tuple[AnchorCalibration, ...]
    wearable_height_m: float = 0.0


@dataclass(frozen=True)
class BleObservation:
    worker_id: str
    boot_id: str
    session_id: str
    anchor_id: str
    acquired_at_ms: int
    rssi_dbm: float | None
    sequence: int | None = None

    @property
    def stream_key(self) -> tuple[str, str, str]:
        return (self.worker_id, self.boot_id, self.session_id)


@dataclass(frozen=True)
class PositionEstimate:
    worker_id: str
    boot_id: str
    session_id: str
    observation_timestamp: int
    x_m: float | None
    y_m: float | None
    valid: bool
    failure_reason: str | None
    anchors_used: tuple[str, ...]
    filtered_rssi_dbm: dict[str, float]
    estimated_distances_m: dict[str, float]
    sample_counts: dict[str, int]
    observation_ages_ms: dict[str, int | None]
    oldest_sample_ages_ms: dict[str, int]
    anchor_failures: dict[str, str]
    range_residuals_m: dict[str, float]
    range_rmse_m: float | None
    observation_window_ms: int
    calibration_status: str
    outside_workspace: bool | None


def load_preliminary_profile(
    path: str | Path = DEFAULT_CANDIDATE, *, wearable_height_m: float = 0.0
) -> CalibrationProfile:
    """Read only the approved STEP 03-E fits. Heights use its common reference plane."""
    candidate = json.loads(Path(path).read_text(encoding="utf-8"))
    anchors = []
    try:
        for name in PRELIMINARY_ANCHORS:
            row = candidate["anchors"][name]
            if name not in candidate["accepted_anchor_ids"] or row["preliminary_calibration_passed"] is not True:
                raise ValueError(f"{name} has no accepted preliminary calibration")
            x, y, height = candidate["anchor_coordinates_m"][name]
            fit = row["accepted_fit"]
            anchors.append(AnchorCalibration(
                name,
                finite_number(x, "x_m"),
                finite_number(y, "y_m"),
                finite_number(height, "height_m"),
                finite_number(fit["reference_rssi_dbm"], "reference_rssi_dbm"),
                finite_number(fit["path_loss_exponent"], "path_loss_exponent"),
                finite_number(fit["reference_distance_m"], "reference_distance_m"),
            ))
    except (KeyError, TypeError) as error:
        raise ValueError("Incomplete STEP 03-E preliminary calibration") from error
    return CalibrationProfile(tuple(anchors), finite_number(wearable_height_m, "wearable_height_m"))


def _valid_stream(stream: tuple[str, str, str]) -> bool:
    return all(isinstance(identifier, str) and identifier.strip() for identifier in stream)


def _valid_timestamp(timestamp: int) -> bool:
    return type(timestamp) is int and 0 < timestamp < 8_640_000_000_000_000


class BlePositioner:
    """Keep the latest acquisitions in bounded buffers for each worker, boot and session."""

    def __init__(
        self,
        profile: CalibrationProfile,
        *,
        observation_window_ms: int,
        max_samples_per_anchor: int = MAX_SAMPLES_PER_ANCHOR,
        max_streams: int = 64,
    ) -> None:
        if any(type(value) is not int or value <= 0
               for value in (observation_window_ms, max_samples_per_anchor, max_streams)):
            raise ValueError("Window duration and buffer limits must be positive integers")
        by_id = {anchor.anchor_id: anchor for anchor in profile.anchors}
        if len(profile.anchors) != 3 or set(by_id) != set(PRELIMINARY_ANCHORS):
            raise ValueError("The preliminary profile requires exactly anchors 01, 02 and 04")
        self.profile = profile
        self.observation_window_ms = observation_window_ms
        self.max_samples_per_anchor = max_samples_per_anchor
        self.max_streams = max_streams
        self._anchors = {name: by_id[name] for name in PRELIMINARY_ANCHORS}
        self._streams: OrderedDict[tuple[str, str, str], dict[str, list[tuple[int, float]]]] = OrderedDict()

        xs = [anchor.x_m for anchor in by_id.values()]
        ys = [anchor.y_m for anchor in by_id.values()]
        self.workspace_bounds_m = (min(xs), min(ys), max(xs), max(ys))

    def observe(self, observation: BleObservation) -> bool:
        """Retain a valid observation, ordered by acquisition time even on late delivery."""
        if not isinstance(observation.anchor_id, str):
            return False
        name = _SHORT_ANCHORS.get(observation.anchor_id, observation.anchor_id)
        stream = observation.stream_key
        if name not in self._anchors or not _valid_stream(stream) or not _valid_timestamp(observation.acquired_at_ms):
            return False
        try:
            rssi = finite_number(observation.rssi_dbm, "rssi_dbm")
        except ValueError:
            return False
        if not -128 <= rssi < 127:
            return False

        buffers = self._streams.setdefault(stream, {})
        self._streams.move_to_end(stream)
        if len(self._streams) > self.max_streams:
            self._streams.popitem(last=False)
        buffer = buffers.setdefault(name, [])
        insort(buffer, (observation.acquired_at_ms, rssi))
        if len(buffer) > self.max_samples_per_anchor:
            del buffer[0]
        return True

    def estimate(
        self, worker_id: str, boot_id: str, session_id: str, observation_timestamp: int
    ) -> PositionEstimate:
        """Estimate at a Unix millisecond timestamp using the inclusive trailing acquisition window."""
        stream = (worker_id, boot_id, session_id)
        if not _valid_stream(stream) or not _valid_timestamp(observation_timestamp):
            raise ValueError("A complete stream ID and a valid Unix millisecond timestamp are required")
        buffers = self._streams.get(stream, {})
        cutoff = observation_timestamp - self.observation_window_ms
        filtered = {}
        distances = {}
        counts = {}
        ages = {}
        oldest_ages = {}
        failures = {}
        for name, anchor in self._anchors.items():
            buffer = buffers.get(name, ())
            end = bisect_right(buffer, observation_timestamp, key=_TIME)
            start = bisect_left(buffer, cutoff, hi=end, key=_TIME)
            counts[name] = end - start
            ages[name] = observation_timestamp - buffer[end - 1][0] if end else None
            if start == end:
                failures[name] = "stale" if end else "missing"
                continue
            oldest_ages[name] = observation_timestamp - buffer[start][0]
            filtered[name] = median(sample[1] for sample in buffer[start:end])
            try:
                distance = rssi_to_distance(
                    filtered[name],
                    reference_rssi_dbm=anchor.reference_rssi_dbm,
                    path_loss_exponent=anchor.path_loss_exponent,
                    reference_distance_m=anchor.reference_distance_m,
                    calibration_status="provisional",
                    anchor_height_m=anchor.height_m,
                    wearable_height_m=self.profile.wearable_height_m,
                )
                distances[name] = distance.horizontal_distance_m
            except ValueError as error:
                failures[name] = str(error)

        fit = None
        if len(filtered) < 3:
            reason = "insufficient_fresh_anchors"
        elif len(distances) < 3:
            reason = "invalid_anchor_ranges"
        else:
            xy = [(self._anchors[name].x_m, self._anchors[name].y_m) for name in distances]
            fit = solve_multilateration(tuple(distances), xy, tuple(distances.values()))
            reason = None if fit.valid else f"multilateration_failed: {fit.failure_reason}"

        valid = fit is not None and fit.valid
        outside = None
        if valid:
            min_x, min_y, max_x, max_y = self.workspace_bounds_m
            outside = not (min_x <= fit.x <= max_x and min_y <= fit.y <= max_y)
        return PositionEstimate(
            worker_id=worker_id, boot_id=boot_id, session_id=session_id,
            observation_timestamp=observation_timestamp,
            x_m=fit.x if valid else None, y_m=fit.y if valid else None, valid=valid, failure_reason=reason,
            anchors_used=tuple(distances), filtered_rssi_dbm=filtered, estimated_distances_m=distances,
            sample_counts=counts, observation_ages_ms=ages, oldest_sample_ages_ms=oldest_ages,
            anchor_failures=failures, range_residuals_m=fit.range_residuals_m if valid else {},
            range_rmse_m=fit.range_rmse_m if valid else None, observation_window_ms=self.observation_window_ms,
            calibration_status=self.profile.calibration_status, outside_workspace=outside,
        )
