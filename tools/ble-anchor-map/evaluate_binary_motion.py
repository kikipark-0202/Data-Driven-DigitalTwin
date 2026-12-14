"""Freeze a binary stationary detector and score independently marked trials."""

import argparse
from collections import Counter
from dataclasses import asdict, dataclass, replace
from hashlib import sha256
import json
from math import ceil
from pathlib import Path

from evaluate_imu_motion import feature_distributions
from evaluate_walking import ROOT, WORKER_ID, Trial, fraction, read_trial, store
from imu_motion import BinaryMotionEstimate, BinaryStationaryDetector, MotionConfig, MotionState, load_candidate_bias
from verify_imu_range import PILOT_SCALE, load_pilot_packets, quality


OUTPUT = ROOT / "reports/step-06-b2"
BIAS_PATH = ROOT / "reports/step-06-b1/candidate-gyro-bias.json"
ANKLE_BASELINE_PATH = ROOT / "reports/step-06-b/walking-thresholds.json"
INTERVAL_MS = 250
VALIDATION = ("W05", "W06")
USABLE_FEATURE_REASONS = {"stationary_confirmed", "outside_stationary_limits", "awaiting_stationary_confirmation"}


@dataclass(frozen=True)
class ScoredWindow:
    estimate: BinaryMotionEstimate
    truth: str
    transition: bool
    acquisition_unix_ms: int
    evidence_received_unix_ms: int | None


def replay(trial, bias, config, interval_ms):
    first = trial.samples[0]
    if first.scale != bias.scale or first.scale != PILOT_SCALE:
        raise ValueError("Binary validation requires the confirmed wide-range IMU and matching bias")
    detector = BinaryStationaryDetector(first.stream, bias, config)
    cursor = iter(zip(trial.samples, trial.arrivals_unix_ms, strict=True))
    pending = next(cursor, None)
    last_arrival = None
    offset = trial.utc_offset_ms
    start = trial.intervals[0][1] - offset
    end = trial.intervals[-1][2] - offset
    # Run continuously on the sample clock grid, including ticks with no data.
    first_tick = first.monotonic_ms + min(0, ceil((start - first.monotonic_ms) / interval_ms)) * interval_ms
    changes = [interval[1] for interval in trial.intervals[1:]]
    for tick in range(first_tick, end, interval_ms):
        while pending is not None and pending[0].monotonic_ms <= tick:
            sample, last_arrival = pending
            if not detector.observe(sample):
                raise ValueError("Replay sample was rejected by its worker, session or acquisition order")
            pending = next(cursor, None)
        estimate = detector.evaluate(tick)
        at = tick + offset
        truth = next((label for label, left, right in trial.intervals if left <= at < right), None)
        if truth is None:
            continue
        transition = any(at - config.window_ms < marker <= at for marker in changes)
        yield ScoredWindow(estimate, "stationary" if truth == MotionState.STATIONARY else "non_stationary",
                           transition, at, max(at, last_arrival) if last_arrival is not None else None)


def stationary_trial(bias):
    provenance = json.loads(BIAS_PATH.read_bytes())["provenance"]
    path = ROOT / provenance["capture"]
    samples, packets, _, digest = load_pilot_packets(path)
    offsets = {sample.unix_ms - sample.monotonic_ms for sample in samples}
    if (digest != provenance["sha256"] or len(offsets) != 1 or samples[0].stream != bias.source_stream
            or len(samples) != bias.sample_count):
        raise ValueError("Stationary recording does not match the range-compatible bias provenance")
    offset = offsets.pop()
    arrivals = tuple(row["received_at_unix_ms"] for row in packets for _ in row["payload"]["wearable"]["imu"])
    source = {"path": provenance["capture"], "sha256": digest, **asdict(samples[0].stream),
              "imu_configuration": samples[0].scale.metadata(), **quality(samples, packets)}
    return Trial(source, tuple(samples), arrivals, offset,
                 ((MotionState.STATIONARY, samples[0].unix_ms, samples[-1].unix_ms + 1),))


def performance(windows):
    counts = Counter((item.truth, item.estimate.state) for item in windows)
    confusion = {truth: {str(state) if state is not None else "null": counts[truth, state]
                         for state in (1, 0, None)} for truth in ("stationary", "non_stationary")}
    rest = confusion["stationary"]
    moving = confusion["non_stationary"]
    return {
        "windows": len(windows), "confusion": confusion,
        "stationary_recall": fraction(rest["1"], sum(rest.values())),
        "non_stationary_detection_rate_during_walking": fraction(moving["0"], sum(moving.values())),
        "false_non_stationary_rate_during_stationary": fraction(rest["0"], sum(rest.values())),
        "false_stationary_rate_during_walking": fraction(moving["1"], sum(moving.values())),
        "invalid_rate": fraction(rest["null"] + moving["null"], len(windows)),
        "invalid_reasons": dict(Counter(item.estimate.reason for item in windows if not item.estimate.valid)),
    }


def transition_delays(trial, windows):
    if len(trial.intervals) == 1:
        return {}
    _, onset, stop = trial.intervals[1]
    _, _, end = trial.intervals[2]
    result = {}
    for label, expected, marker, until in (("non_stationary_after_onset", 0, onset, stop),
                                           ("stationary_after_stop", 1, stop, end)):
        match = next((i for i, item in enumerate(windows) if marker <= item.acquisition_unix_ms < until
                      and item.estimate.valid and item.estimate.state == expected), None)
        if match is None:
            result[label] = None
            continue
        first = windows[match]
        edge = match
        while edge > 0 and windows[edge - 1].estimate.state == expected:
            edge -= 1
        run_start = windows[edge]
        result[label] = {
            "observer_mark_unix_ms": marker,
            "first_state_acquisition_unix_ms": first.acquisition_unix_ms,
            "acquisition_delay_ms": first.acquisition_unix_ms - marker,
            "evidence_available_delay_ms": first.evidence_received_unix_ms - marker,
            "state_run_start_unix_ms": run_start.acquisition_unix_ms,
            "state_run_start_delay_ms": run_start.acquisition_unix_ms - marker,
            "state_run_start_evidence_available_delay_ms": run_start.evidence_received_unix_ms - marker,
        }
    return result


def recording_result(trial, windows):
    return {
        "source": trial.source, "all_windows": performance(windows),
        "transition_windows": performance([item for item in windows if item.transition]),
        "interior_windows": performance([item for item in windows if not item.transition]),
        "state_transition_delays": transition_delays(trial, windows),
        "features": {truth: feature_distributions([item.estimate for item in windows
                                                  if item.truth == truth and item.estimate.reason in USABLE_FEATURE_REASONS])
                     for truth in ("stationary", "non_stationary")},
    }


def candidate_adjustment(baseline, stationary, pilot):
    quiet = [item.estimate for item in stationary + pilot if item.truth == "stationary" and not item.transition
             and item.estimate.reason in USABLE_FEATURE_REASONS]
    features = feature_distributions(quiet)
    if not features:
        raise ValueError("No usable, wholly stationary window for threshold development")
    accel_limit = ceil(features["accel_magnitude_sd_g"]["p95"] * 1000) / 1000
    gyro_limit = ceil(features["gyro_rms_dps"]["p95"] * 2) / 2
    return (replace(baseline, max_accel_magnitude_sd_g=max(baseline.max_accel_magnitude_sd_g, accel_limit),
                    max_gyro_rms_dps=max(baseline.max_gyro_rms_dps, gyro_limit)), features)


def develop(output, bias, bias_hash):
    if any((ROOT / "captures").glob("step-06-b-W0[56]-*.jsonl")):
        raise ValueError("The binary profile must be frozen before recording W05 or W06")
    baseline_bytes = ANKLE_BASELINE_PATH.read_bytes()
    baseline = MotionConfig(**json.loads(baseline_bytes)["ankle_stationary_config"])
    if (baseline.max_accel_magnitude_sd_g, baseline.max_gyro_rms_dps) != (0.006, 2.0):
        raise ValueError("Unexpected ankle stationary baseline")
    stationary = stationary_trial(bias)
    pilot = read_trial("W01", attempt=3)
    baseline_rest = list(replay(stationary, bias, baseline, INTERVAL_MS))
    baseline_pilot = list(replay(pilot, bias, baseline, INTERVAL_MS))
    original_rest = recording_result(stationary, baseline_rest)
    original_pilot = recording_result(pilot, baseline_pilot)

    selection = {"adjustment_evaluated": False, "adjustment_selected": False}
    config = baseline
    final_rest, final_pilot = baseline_rest, baseline_pilot
    if performance(baseline_rest + baseline_pilot)["stationary_recall"] < 0.95:
        candidate, features = candidate_adjustment(baseline, baseline_rest, baseline_pilot)
        revised_rest = list(replay(stationary, bias, candidate, INTERVAL_MS))
        revised_pilot = list(replay(pilot, bias, candidate, INTERVAL_MS))
        revised = performance(revised_rest + revised_pilot)
        original = performance(baseline_rest + baseline_pilot)
        selected = (revised["stationary_recall"] > original["stationary_recall"]
                    and revised["false_stationary_rate_during_walking"] <= original["false_stationary_rate_during_walking"])
        selection = {
            "adjustment_evaluated": True, "adjustment_selected": selected,
            "rule": "Pool usable fully stationary windows from the 20 s development recording and W01-R03. "
                    "Raise each limit at most once to its P95 rounded upward by 0.001 g and 0.5 deg/s. "
                    "Keep the original limits as floors. Select only if pooled stationary recall increases "
                    "without increasing the fraction of walking windows declared stationary.",
            "qualified_stationary_features": features, "candidate_config": asdict(candidate),
            "candidate_development_score": revised, "original_development_score": original,
        }
        if selected:
            config, final_rest, final_pilot = candidate, revised_rest, revised_pilot

    frozen = {
        "schema_version": 1, "status": "frozen_before_W05_W06", "worker_id": WORKER_ID,
        "bias_path": str(BIAS_PATH.relative_to(ROOT)), "bias_sha256": bias_hash,
        "ankle_baseline_sha256": sha256(baseline_bytes).hexdigest(), "imu_configuration": PILOT_SCALE.metadata(),
        "evaluation_interval_ms": INTERVAL_MS, "config": asdict(config), "selection": selection,
        "development_sources": [stationary.source, pilot.source],
    }
    frozen_path = output / "binary-thresholds.json"
    store(frozen_path, frozen, exclusive=True)
    report = {
        "phase": "development", "frozen_sha256": sha256(frozen_path.read_bytes()).hexdigest(),
        "original": {"stationary_20s": original_rest, "W01-R03": original_pilot},
        "selected": {"stationary_20s": recording_result(stationary, final_rest), "W01-R03": recording_result(pilot, final_pilot)},
    }
    store(output / "binary-development.json", report)
    print("Frozen binary settings", asdict(config))
    print("W01-R03 development", report["selected"]["W01-R03"]["all_windows"])


def evaluate(output, bias, bias_hash):
    frozen_bytes = (output / "binary-thresholds.json").read_bytes()
    frozen = json.loads(frozen_bytes)
    if (frozen["schema_version"] != 1 or frozen["status"] != "frozen_before_W05_W06"
            or frozen["worker_id"] != WORKER_ID or frozen["bias_sha256"] != bias_hash
            or frozen["imu_configuration"] != PILOT_SCALE.metadata() or frozen["evaluation_interval_ms"] != INTERVAL_MS
            or frozen["ankle_baseline_sha256"] != sha256(ANKLE_BASELINE_PATH.read_bytes()).hexdigest()):
        raise ValueError("Frozen configuration does not match the current approved bias, hardware or baseline")
    config = MotionConfig(**frozen["config"])
    scores, pooled = {}, []
    for trial_id in VALIDATION:
        trial = read_trial(trial_id)
        if trial.source["annotation_method"] != "observer":
            raise ValueError(f"{trial_id} must use independent live observer marks")
        windows = list(replay(trial, bias, config, INTERVAL_MS))
        scores[trial_id] = recording_result(trial, windows)
        pooled.extend(windows)
    combined = performance(pooled)
    store(output / "binary-validation.json", {
        "phase": "validation", "frozen_sha256": sha256(frozen_bytes).hexdigest(),
        "bias_sha256": bias_hash, "trials": scores, "combined": combined,
        "combined_transition_windows": performance([item for item in pooled if item.transition]),
        "combined_interior_windows": performance([item for item in pooled if not item.transition]),
    })
    print("W05/W06 held-out validation", combined)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("develop", "evaluate"))
    parser.add_argument("--output-dir", type=Path, default=OUTPUT)
    args = parser.parse_args()
    bias = load_candidate_bias(BIAS_PATH, worker_id=WORKER_ID)
    bias_hash = sha256(BIAS_PATH.read_bytes()).hexdigest()
    (develop if args.phase == "develop" else evaluate)(args.output_dir, bias, bias_hash)


if __name__ == "__main__":
    main()
