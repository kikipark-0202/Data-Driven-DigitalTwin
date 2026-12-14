"""Reproduce the STEP 04-A in-sample acquisition-time evaluation."""

import argparse
from collections import Counter
from dataclasses import asdict, dataclass
import json
from pathlib import Path

import numpy as np

from ble_positioning import (
    DEFAULT_CANDIDATE, MAX_SAMPLES_PER_ANCHOR, PRELIMINARY_ANCHORS, BleObservation,
    BlePositioner, CalibrationProfile, PositionEstimate, load_preliminary_profile,
)


ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CAPTURES = tuple(ROOT / "captures" / f"calibration-{point}.jsonl"
                         for point in ("R-P05", "R-P04", "P06", "P07"))
WINDOWS_MS = (1000, 2000, 3000, 5000)
EVALUATION_INTERVAL_MS = 1000
_CAPTURE_ANCHORS = {short: name for name in PRELIMINARY_ANCHORS for short in (name, name[-2:])}


@dataclass(frozen=True)
class RecordedCapture:
    point_id: str
    ground_truth_xy_m: tuple[float, float]
    observations: tuple[BleObservation, ...]


def read_capture(path: Path) -> RecordedCapture:
    """Decode recorded BLE samples without using MQTT receipt times."""
    with path.open(encoding="utf-8") as source:
        header, *packets, footer = (json.loads(line) for line in source if line.strip())
    if header.get("type") != "calibration_point" or footer != {"type": "capture_end", "packet_count": len(packets)}:
        raise ValueError(f"{path}: incomplete calibration capture")
    observations = []
    streams = set()
    for packet in packets:
        wearable = packet["payload"]["wearable"]
        if packet.get("type") != "mqtt_packet" or wearable["schema_version"] != 1:
            raise ValueError(f"{path}: invalid wearable packet")
        stream = (wearable["worker_id"], wearable["boot_id"], wearable["session_id"])
        streams.add(stream)
        for sample in wearable["ble"]:
            if not isinstance(sample, dict) or not isinstance(sample.get("anchor_id"), str):
                continue
            anchor_id = _CAPTURE_ANCHORS.get(sample["anchor_id"])
            acquired = sample.get("unix_ms")
            rssi = sample.get("rssi_dbm")
            sequence = sample.get("seq")
            if (anchor_id is not None and type(acquired) is int and 0 < acquired < 8_640_000_000_000_000
                    and type(rssi) is int and -128 <= rssi < 127 and type(sequence) is int and sequence >= 0):
                observations.append(BleObservation(*stream, anchor_id, acquired, rssi, sequence))
    if len(streams) != 1 or not observations:
        raise ValueError(f"{path}: expected one wearable stream with acquired BLE observations")
    observations.sort(key=lambda row: (row.acquired_at_ms, row.sequence))
    return RecordedCapture(header["point_id"], (header["x_m"], header["y_m"]), tuple(observations))


def replay_capture(
    capture: RecordedCapture, profile: CalibrationProfile, *, observation_window_ms: int
) -> list[PositionEstimate]:
    """Use a fresh buffer and evaluate once per second within a single recorded segment."""
    observations = capture.observations
    stream = observations[0].stream_key
    positioner = BlePositioner(profile, observation_window_ms=observation_window_ms)
    start = observations[0].acquired_at_ms + EVALUATION_INTERVAL_MS
    end = observations[-1].acquired_at_ms
    index = 0
    estimates = []
    for timestamp in range(start, end + 1, EVALUATION_INTERVAL_MS):
        while index < len(observations) and observations[index].acquired_at_ms <= timestamp:
            positioner.observe(observations[index])
            index += 1
        estimates.append(positioner.estimate(*stream, observation_timestamp=timestamp))
    return estimates


def summarize(scored):
    failures = Counter(position.failure_reason for position, _ in scored if not position.valid)
    valid = [(position, truth) for position, truth in scored if position.valid]
    total = len(scored)
    summary = {
        "attempts": total,
        "valid_estimates": len(valid),
        "valid_percentage": 100 * len(valid) / total if total else None,
        "invalid_missing_or_stale": failures.get("insufficient_fresh_anchors", 0),
        "failure_reasons": dict(failures),
        "outside_workspace": sum(position.outside_workspace for position, _ in valid),
        "median_estimated_xy_m": None,
        "median_signed_error_xy_m": None,
        "median_absolute_error_xy_m": None,
        "median_euclidean_error_m": None,
        "p90_euclidean_error_m": None,
        "median_range_rmse_m": None,
        "median_absolute_range_residual_m": None,
        "max_observation_age_ms": None,
        "max_latest_anchor_age_ms": None,
    }
    if valid:
        xy = np.array([(position.x_m, position.y_m) for position, _ in valid])
        errors = xy - np.array([truth for _, truth in valid])
        euclidean = np.hypot(errors[:, 0], errors[:, 1])
        summary.update(
            median_estimated_xy_m=np.median(xy, axis=0).tolist(),
            median_signed_error_xy_m=np.median(errors, axis=0).tolist(),
            median_absolute_error_xy_m=np.median(np.abs(errors), axis=0).tolist(),
            median_euclidean_error_m=float(np.median(euclidean)),
            p90_euclidean_error_m=float(np.percentile(euclidean, 90)),
            median_range_rmse_m=float(np.median([position.range_rmse_m for position, _ in valid])),
            median_absolute_range_residual_m=float(np.median([
                abs(residual) for position, _ in valid for residual in position.range_residuals_m.values()
            ])),
            max_observation_age_ms=max(age for position, _ in valid for age in position.oldest_sample_ages_ms.values()),
            max_latest_anchor_age_ms=max(age for position, _ in valid for age in position.observation_ages_ms.values()),
        )
    return summary


def _trace(capture: RecordedCapture, position: PositionEstimate) -> dict:
    end = position.observation_timestamp
    start = end - position.observation_window_ms
    samples = {}
    for name in position.anchors_used:
        readings = [asdict(observation) for observation in capture.observations
                    if observation.anchor_id == name and start <= observation.acquired_at_ms <= end]
        samples[name] = readings[-MAX_SAMPLES_PER_ANCHOR:]
    return {
        "capture_point": capture.point_id,
        "ground_truth_xy_m_for_scoring_only": capture.ground_truth_xy_m,
        "acquisition_window_unix_ms": [start, end],
        "raw_samples_used": samples,
        "position": asdict(position),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("captures", type=Path, nargs="*", default=DEFAULT_CAPTURES)
    parser.add_argument("--calibration", type=Path, default=DEFAULT_CANDIDATE)
    args = parser.parse_args()
    profile = load_preliminary_profile(args.calibration)
    captures = [read_capture(path) for path in args.captures]
    report = {
        "validation_scope": "in-sample calibration replay",
        "evaluation_interval_ms": EVALUATION_INTERVAL_MS,
        "calibration_status": profile.calibration_status,
        "anchors": [asdict(anchor) for anchor in profile.anchors],
        "wearable_height_m": profile.wearable_height_m,
        "captures": [path.name for path in args.captures],
        "windows": {},
    }
    for window in WINDOWS_MS:
        all_scored = []
        by_capture = {}
        trace = None
        for capture in captures:
            estimates = replay_capture(capture, profile, observation_window_ms=window)
            scored = [(position, capture.ground_truth_xy_m) for position in estimates]
            all_scored.extend(scored)
            by_capture[capture.point_id] = summarize(scored)
            if trace is None:
                first_valid = next((position for position in estimates if position.valid), None)
                if first_valid is not None:
                    trace = _trace(capture, first_valid)
        report["windows"][str(window)] = {
            "summary": summarize(all_scored),
            "by_capture": by_capture,
            "first_valid_trace": trace,
        }
    print(json.dumps(report, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
