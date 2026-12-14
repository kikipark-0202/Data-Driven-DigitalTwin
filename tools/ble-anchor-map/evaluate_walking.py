"""Develop ankle-mounted walking thresholds and evaluate independent STEP 06-B trials."""

import argparse
from collections import Counter
from dataclasses import asdict, dataclass, replace
from hashlib import sha256
import json
from math import ceil, sqrt
from pathlib import Path
from statistics import median

from analyze_stationary_imu import ROOT, WORKER_ID, load_recording
from evaluate_imu_motion import BIAS_PATH, feature_distributions, replay
from imu_calibration import LEGACY_IMU_SCALE, ImuSample, ImuStream, imu_scale_from_configuration
from imu_motion import ImuMotionDetector, MotionConfig, MotionEstimate, MotionState, WalkingConfig, load_candidate_bias


OUTPUT = ROOT / "reports" / "step-06-b"
BASELINE = ROOT / "reports" / "step-06-a2" / "stationary-thresholds.json"
DEVELOPMENT = ("W01", "W02", "W03", "W04")
DEVELOPMENT_ATTEMPT = 2
EVALUATION = ("W05", "W06")
STATES = tuple(MotionState)
TRUTHS = (MotionState.STATIONARY, MotionState.WALKING)
TARGETS = {"stationary_recall": 0.95, "walking_recall": 0.90,
           "false_walking_rate_at_rest_max": 0.05, "unknown_rate_max": 0.10}


@dataclass(frozen=True)
class Trial:
    source: dict
    samples: tuple[ImuSample, ...]
    arrivals_unix_ms: tuple[int, ...]
    utc_offset_ms: int
    # Magnitudes and timestamps enter the detector. These labels only enter scoring.
    intervals: tuple[tuple[MotionState, int, int], ...]


@dataclass(frozen=True)
class ScoredWindow:
    estimate: MotionEstimate
    truth: MotionState
    transition: bool
    source_time_ms: int
    available_time_ms: int | None = None
    interval_index: int | None = None
    interval_start_ms: int | None = None
    interval_end_ms: int | None = None


def read_trial(trial_id, *, attempt=1):
    attempt_tag = "" if attempt == 1 else f"R{attempt:02}-"
    paths = sorted((ROOT / "captures").glob(f"step-06-b-{trial_id}-{attempt_tag}[0-9]*.jsonl"))
    if len(paths) != 1:
        raise ValueError(f"{trial_id} attempt {attempt}: expected exactly one original capture, found {len(paths)}")
    path = paths[0]
    source_bytes = path.read_bytes()
    head, *records, end = map(json.loads, source_bytes.splitlines())
    expected_role = "development" if trial_id in DEVELOPMENT else "evaluation"
    if (head["type"] != "walking_trial" or head["trial"] != trial_id or head.get("attempt", 1) != attempt
            or head["worker_id"] != WORKER_ID
            or head["purpose"] != expected_role or end["type"] != "capture_end" or end["reason"] != "complete"):
        raise ValueError(f"{trial_id}: expected a complete independently annotated {expected_role} recording")
    intervals = tuple((MotionState(row["state"]), row["start_unix_ms"], row["end_unix_ms_exclusive"])
                      for row in end["ground_truth_intervals"])
    if (tuple(row[0] for row in intervals) != (MotionState.STATIONARY, MotionState.WALKING, MotionState.STATIONARY)
            or intervals[0][2] - intervals[0][1] != 10_000 or intervals[2][2] - intervals[2][1] != 10_000
            or not intervals[0][1] < intervals[0][2] == intervals[1][1] < intervals[1][2] == intervals[2][1] < intervals[2][2]):
        raise ValueError(f"{trial_id}: invalid activity intervals")
    marks = {row["marker"]: row["host_unix_ms"] for row in records if row["type"] == "activity_marker"}
    if (marks.get("onset") != intervals[1][1] or marks.get("stop") != intervals[1][2]
            or max(marks["start"], marks.get("rest_reset", 0)) > intervals[0][1]
            or end["ended_unix_ms"] < intervals[2][2]):
        raise ValueError(f"{trial_id}: intervals do not match the independent annotations")

    samples = []
    arrivals = []
    n_packets = 0
    for record in records:
        if record["type"] != "mqtt_packet":
            continue
        n_packets += 1
        wearable = record["payload"]["wearable"]
        stream = ImuStream(wearable["worker_id"], wearable["boot_id"], wearable["session_id"])
        if (stream.worker_id != WORKER_ID or wearable["status"]["clock_synced"] is not True
                or wearable["quality"]["imu_period_ms"] != 10):
            raise ValueError(f"{trial_id}: unexpected IMU worker, clock or sampling period")
        scale = imu_scale_from_configuration(record["payload"].get("imu_configuration"))
        for row in wearable["imu"]:
            samples.append(ImuSample(stream, **row, scale=scale))
            arrivals.append(record["received_at_unix_ms"])
    if (n_packets != end["mqtt_packets"] or len(samples) != end["imu_samples"] or len(samples) < 2
            or len({(sample.stream, sample.scale) for sample in samples}) != 1
            or any(sample.unix_ms is None for sample in samples)):
        raise ValueError(f"{trial_id}: capture count, stream, or clock mismatch")
    offsets = {sample.unix_ms - sample.monotonic_ms for sample in samples}
    if (len(offsets) != 1 or any(b.seq <= a.seq or b.monotonic_ms <= a.monotonic_ms for a, b in zip(samples, samples[1:]))
            or any(b < a for a, b in zip(arrivals, arrivals[1:]))):
        raise ValueError(f"{trial_id}: acquisition stream or receiving clock is discontinuous")
    source = {
        "trial": trial_id, "attempt": attempt, "path": str(path.relative_to(ROOT)), "sha256": sha256(source_bytes).hexdigest(),
        **asdict(samples[0].stream), "sample_count": len(samples), "mounting": head["mounting"],
        "start_xy_m": head["start_xy_m"], "end_xy_m": head["end_xy_m"], "annotation_method": head["annotation_method"],
        "ground_truth_intervals": end["ground_truth_intervals"],
        "median_arrival_minus_acquisition_ms": median(a - s.unix_ms for a, s in zip(arrivals, samples)),
    }
    if samples[0].scale != LEGACY_IMU_SCALE:
        source["imu_configuration"] = samples[0].scale.metadata()
    return Trial(source, tuple(samples), tuple(arrivals), offsets.pop(), intervals)


def replay_trial(trial, bias, config, interval_ms, walking=None):
    samples = trial.samples
    detector = ImuMotionDetector(samples[0].stream, bias, config, walking=walking)
    cursor = iter(zip(samples, trial.arrivals_unix_ms))
    pending = next(cursor, None)
    latest_arrival = None
    transitions = (trial.intervals[1][1], trial.intervals[1][2])
    for tick in range(samples[0].monotonic_ms + config.window_ms, samples[-1].monotonic_ms + 1, interval_ms):
        while pending is not None and pending[0].monotonic_ms <= tick:
            sample, latest_arrival = pending
            detector.observe(sample)
            pending = next(cursor, None)
        estimate = detector.evaluate(tick)
        acquisition_utc = tick + trial.utc_offset_ms
        for index, (truth, start, end) in enumerate(trial.intervals):
            if start <= acquisition_utc < end:
                transition = any(acquisition_utc - config.window_ms < mark <= acquisition_utc for mark in transitions)
                yield ScoredWindow(estimate, truth, transition, acquisition_utc,
                                   max(acquisition_utc, latest_arrival), index, start, end)
                break


def qualified(window):
    return window.estimate.reason in ("stationary_confirmed", "awaiting_stationary_confirmation", "outside_stationary_limits")


def fit_development(trials, bias, baseline, interval_ms):
    # Learn the worn resting envelope from the interior of each independently
    # marked final rest. Starts, transitions and all pre-rest samples still get scored.
    windows = [window for trial in trials for window in replay_trial(trial, bias, baseline, interval_ms)]
    post_rest = [window for window in windows if window.interval_index == 2 and qualified(window)
                 and window.interval_start_ms + 2 * baseline.window_ms <= window.source_time_ms
                 < window.interval_end_ms - baseline.window_ms]
    walk_core = [window for window in windows if window.truth == MotionState.WALKING and qualified(window)
                 and window.interval_start_ms + baseline.window_ms <= window.source_time_ms < window.interval_end_ms]
    if not post_rest or not walk_core:
        raise ValueError("Insufficient quality-qualified ankle resting or walking windows for threshold development")
    rest_features = feature_distributions([well.estimate for well in post_rest])
    walk_features = feature_distributions([well.estimate for well in walk_core])

    def limit(value, unit):
        return ceil(value / unit) * unit

    rest_sd = max(baseline.max_accel_magnitude_sd_g, limit(1.5 * rest_features["accel_magnitude_sd_g"]["p99"], 0.0005))
    rest_gyro = max(baseline.max_gyro_rms_dps, limit(1.5 * rest_features["gyro_rms_dps"]["p99"], 0.5))
    config = replace(baseline, max_accel_magnitude_sd_g=rest_sd, max_gyro_rms_dps=rest_gyro)
    walk_sd = limit(max(2 * rest_sd, sqrt(rest_sd * walk_features["accel_magnitude_sd_g"]["p50"])), 0.001)
    walk_gyro = limit(max(2 * rest_gyro, sqrt(rest_gyro * walk_features["gyro_rms_dps"]["p50"])), 0.5)
    walking = WalkingConfig(walk_sd, walk_gyro, confirmation_ms=baseline.stationary_confirmation_ms)
    diagnostics = {
        "quality_qualified_post_rest_windows": len(post_rest), "quality_qualified_walking_core_windows": len(walk_core),
        "post_rest_features": rest_features, "walking_core_features": walk_features,
    }
    return config, walking, diagnostics


def fraction(numerator, denominator):
    return numerator / denominator if denominator else None


def performance(windows):
    matrix = {truth.value: dict.fromkeys((state.value for state in STATES), 0) for truth in TRUTHS}
    reasons = Counter()
    for row in windows:
        matrix[row.truth.value][row.estimate.state.value] += 1
        reasons[row.estimate.reason] += 1
    stationary, walking = (matrix[state.value] for state in TRUTHS)
    stationary_total = sum(stationary.values())
    walking_total = sum(walking.values())
    return {
        "windows": len(windows), "confusion_matrix": matrix, "reason_counts": dict(reasons),
        "stationary_recall": fraction(stationary["STATIONARY"], stationary_total),
        "walking_recall": fraction(walking["WALKING"], walking_total),
        "walking_precision": fraction(walking["WALKING"], stationary["WALKING"] + walking["WALKING"]),
        "false_walking_while_stationary": stationary["WALKING"],
        "false_walking_rate_at_rest": fraction(stationary["WALKING"], stationary_total),
        "unknown_rate": fraction(stationary["UNKNOWN"] + walking["UNKNOWN"], len(windows)),
    }


def per_trial_delays(trial, windows):
    onset, stop = trial.intervals[1][1:]
    walking_predictions = [row for row in windows if row.truth == MotionState.WALKING
                           and row.estimate.state == MotionState.WALKING]
    first_walking = next(iter(walking_predictions), None)
    if first_walking is not None:
        last_walking = walking_predictions[-1]
        walking_exit = next((row for row in windows if row.source_time_ms > last_walking.source_time_ms
                             and row.estimate.state != MotionState.WALKING), None)
        first_stationary = next((row for row in windows if row.source_time_ms >= stop
                                 and row.estimate.state == MotionState.STATIONARY), None)
    else:
        walking_exit = first_stationary = None

    def delay(row, marker_ms):
        if row is None:
            return None
        return {"evaluation_unix_ms": row.source_time_ms, "data_available_unix_ms": row.available_time_ms,
                "acquisition_timeline_delay_ms": row.source_time_ms - marker_ms,
                "evidence_available_delay_ms": row.available_time_ms - marker_ms}

    return {"annotated_onset_unix_ms": onset, "annotated_stop_unix_ms": stop,
            "walking_onset": delay(first_walking, onset), "walking_exit": delay(walking_exit, stop),
            "confirmed_stationary_after_stop": delay(first_stationary, stop)}


def comparison(trials, bias, baseline, config, interval_ms, walking):
    base_all = []
    extension_all = []
    recordings = []
    for trial in trials:
        base = list(replay_trial(trial, bias, baseline, interval_ms))
        extension = list(replay_trial(trial, bias, config, interval_ms, walking))
        base_all.extend(base)
        extension_all.extend(extension)
        recordings.append({
            **trial.source, "baseline": performance(base), "extended": performance(extension),
            "transition_windows": performance([row for row in extension if row.transition]),
            "delays": per_trial_delays(trial, extension),
        })
    return {
        "baseline": performance(base_all), "extended": performance(extension_all), "recordings": recordings,
        "transition_windows": performance([row for row in extension_all if row.transition]),
        "non_transition_windows": performance([row for row in extension_all if not row.transition]),
        "features_by_ground_truth": {
            truth.value: feature_distributions([row.estimate for row in extension_all if row.truth == truth])
            for truth in TRUTHS
        },
    }, base_all, extension_all


def stationary_controls(bias, baseline, config, interval_ms, walking):
    inputs = [
        *(load_recording(f"V{i:02}", "cross_boot_retrospective", f"validation-V{i:02}-mqtt.jsonl") for i in range(1, 5)),
        *(load_recording(f"O{i:02}", "orientation_retrospective", f"step-05-r3-O{i:02}-mqtt.jsonl") for i in range(1, 5)),
        load_recording("30-second diagnostic", "held_out_same_boot",
                       "worker-a-stationary-diagnostic-20261214T164509+0900.jsonl"),
    ]
    baseline_all = []
    extended_all = []
    recordings = []
    for recording in inputs:
        old, new = (
            [ScoredWindow(estimate, MotionState.STATIONARY, False, estimate.evaluation_monotonic_ms)
             for estimate in replay(recording, bias, current, interval_ms, walking=rule)]
            for current, rule in ((baseline, None), (config, walking))
        )
        baseline_all.extend(old)
        extended_all.extend(new)
        recordings.append({**recording.source, "baseline": performance(old), "extended": performance(new)})
    return {"recordings": recordings, "baseline": performance(baseline_all), "extended": performance(extended_all)}, baseline_all, extended_all


def store(path, data, *, exclusive=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x" if exclusive else "w", encoding="utf-8") as handle:
        handle.write(json.dumps(data, indent=2, allow_nan=False) + "\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("develop", "evaluate"))
    parser.add_argument("--output-dir", type=Path, default=OUTPUT)
    args = parser.parse_args()
    baseline_bytes = BASELINE.read_bytes()
    baseline_artifact = json.loads(baseline_bytes)
    baseline = MotionConfig(**baseline_artifact["config"])
    interval_ms = baseline_artifact["evaluation_interval_ms"]
    bias = load_candidate_bias(BIAS_PATH, worker_id=WORKER_ID)
    hashes = {"baseline_sha256": sha256(baseline_bytes).hexdigest(),
              "bias_sha256": sha256(BIAS_PATH.read_bytes()).hexdigest()}
    frozen_path = args.output_dir / "walking-thresholds.json"
    if args.phase == "develop":
        trials = [read_trial(trial_id, attempt=DEVELOPMENT_ATTEMPT) for trial_id in DEVELOPMENT]
        config, walking, fit = fit_development(trials, bias, baseline, interval_ms)
        report, _, _ = comparison(trials, bias, baseline, config, interval_ms, walking)
        store(frozen_path, {
            "schema_version": 1, "worker_id": WORKER_ID, "status": "frozen_before_W05_W06", **hashes,
            "evaluation_interval_ms": interval_ms, "ankle_stationary_config": asdict(config),
            "walking_config": asdict(walking), "development_sources": [trial.source for trial in trials],
            "method": {
                "stationary": "1.5 × P99 from quality-qualified final-rest interior, using existing stationary caps as floors",
                "walking": "max(2 × ankle stationary limit, geometric mean of that limit and quality-qualified walking P50)",
                "training": "W01–W04 repeat recordings only; include all labeled windows in reported scores",
            },
            "fit_diagnostics": fit,
        }, exclusive=True)
        store(args.output_dir / "walking-development.json", report)
        print("Frozen WALKING", asdict(walking), "ankle STATIONARY", asdict(config))
        print("Development", report["extended"])
    else:
        frozen_bytes = frozen_path.read_bytes()
        frozen = json.loads(frozen_bytes)
        if (frozen["status"] != "frozen_before_W05_W06" or frozen["worker_id"] != WORKER_ID
                or [source["trial"] for source in frozen["development_sources"]] != list(DEVELOPMENT)
                or any(source["attempt"] != DEVELOPMENT_ATTEMPT for source in frozen["development_sources"])
                or any(frozen[key] != value for key, value in hashes.items())):
            raise ValueError("Frozen walking thresholds do not match the approved calibration and stationary baseline")
        config = MotionConfig(**frozen["ankle_stationary_config"])
        walking = WalkingConfig(**frozen["walking_config"])
        trial_report, trial_base, trial_new = comparison(
            [read_trial(trial_id) for trial_id in EVALUATION], bias, baseline, config, interval_ms, walking,
        )
        controls, control_base, control_new = stationary_controls(bias, baseline, config, interval_ms, walking)
        combined_new = performance(trial_new + control_new)
        store(args.output_dir / "walking-evaluation.json", {
            "thresholds_sha256": sha256(frozen_bytes).hexdigest(), **hashes,
            "targets": TARGETS, "walking_trials": trial_report, "stationary_controls": controls,
            "combined_baseline": performance(trial_base + control_base), "combined_extended": combined_new,
        })
        print("Walking trials", trial_report["extended"])
        print("Stationary controls", controls["extended"])
        print("Combined", combined_new)


if __name__ == "__main__":
    main()
