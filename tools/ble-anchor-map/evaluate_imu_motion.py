"""Freeze STEP 06-A2 thresholds on C01–C06 and replay the stationary holdouts."""

import argparse
from collections import Counter
from dataclasses import asdict, fields
from hashlib import sha256
import json
from math import ceil, floor
from pathlib import Path

import numpy as np

from analyze_stationary_imu import ROOT, WORKER_ID, load_recording
from imu_motion import ImuMotionDetector, MotionConfig, MotionFeatures, MotionState, load_candidate_bias


OUTPUT = ROOT / "reports" / "step-06-a2"
BIAS_PATH = ROOT / "reports" / "step-06-a1" / "candidate-gyro-bias.json"
EVALUATION_INTERVAL_MS = 250
TARGET = 0.95


def replay(recording, bias, config, evaluation_interval_ms, *, walking=None):
    samples = recording.samples
    detector = ImuMotionDetector(samples[0].stream, bias, config, walking=walking)
    cursor = iter(samples)
    next_sample = next(cursor, None)
    for at_ms in range(samples[0].monotonic_ms + config.window_ms,
                       samples[-1].monotonic_ms + 1, evaluation_interval_ms):
        while next_sample is not None and next_sample.monotonic_ms <= at_ms:
            if not detector.observe(next_sample):
                raise ValueError("A stationary recording is not in acquisition order")
            next_sample = next(cursor, None)
        yield detector.evaluate(at_ms)


def feature_distributions(estimates):
    distributions = {}
    for field in fields(MotionFeatures):
        if not estimates:
            break
        values = [getattr(estimate.features, field.name) for estimate in estimates]
        available = [value for value in values if value is not None]
        if available:
            quantiles = np.percentile(available, (0, 1, 50, 90, 95, 99, 100))
            distributions[field.name] = {
                "windows_with_value": len(available),
                **dict(zip(("min", "p01", "p50", "p90", "p95", "p99", "max"), quantiles.tolist())),
            }
    return distributions


def write_json(path, artifact):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(artifact, indent=2, allow_nan=False) + "\n", encoding="utf-8")


def load_development():
    return [load_recording(f"C{i:02}", "development", f"step-05-r4-C{i:02}-mqtt.jsonl") for i in range(1, 7)]


def freeze_thresholds(output, bias, bias_hash):
    development = load_development()
    # These broad feature limits expose the development features before selecting
    # the stationary thresholds. Only the sampling-quality limits select windows.
    provisional = MotionConfig(max_accel_magnitude_sd_g=1, max_gyro_rms_dps=1)
    estimates = [estimate for rec in development for estimate in replay(rec, bias, provisional, EVALUATION_INTERVAL_MS)]
    all_features = feature_distributions(estimates)
    coverage_floor = floor(all_features["sample_coverage"]["p01"] * 20) / 20
    quality_windows = [
        e for e in estimates if e.features.sample_coverage >= coverage_floor
        and e.features.max_coverage_gap_ms <= provisional.max_sample_gap_ms
        and e.features.latest_sample_age_ms is not None and e.features.latest_sample_age_ms <= provisional.max_sample_age_ms
        and e.reason != "saturated_observation"
    ]
    quality_features = feature_distributions(quality_windows)
    accel_limit = ceil(1.5 * quality_features["accel_magnitude_sd_g"]["p99"] / 0.0001) / 10_000
    gyro_limit = ceil(1.5 * quality_features["gyro_rms_dps"]["p99"] / 0.01) / 100
    config = MotionConfig(max_accel_magnitude_sd_g=accel_limit, max_gyro_rms_dps=gyro_limit,
                          min_sample_coverage=coverage_floor)
    artifact = {
        "schema_version": 1, "worker_id": WORKER_ID, "status": "frozen_development_thresholds",
        "bias_source": str(BIAS_PATH.relative_to(ROOT)), "bias_sha256": bias_hash,
        "evaluation_interval_ms": EVALUATION_INTERVAL_MS, "stationary_target": TARGET,
        "config": asdict(config), "implied_max_accel_magnitude_variance_g2": config.max_accel_magnitude_variance_g2,
        "selection": {
            "development_recordings": [rec.source for rec in development],
            "coverage": "C01–C06 sample coverage P01 rounded down to 0.05",
            "quality_limits": "maximum coverage gap 200 ms and newest-sample age 150 ms",
            "motion_limits": "1.5 times quality-qualified C01–C06 P99, rounded up by 0.0001 g and 0.01 deg/s",
            "development_windows": len(estimates), "quality_qualified_development_windows": len(quality_windows),
            "all_development_features": all_features, "quality_qualified_development_features": quality_features,
        },
    }
    write_json(output / "stationary-thresholds.json", artifact)
    print(f"Frozen on {len(development)} development captures and {len(estimates)} windows: {asdict(config)}")


def score(estimates):
    total = len(estimates)
    states = dict.fromkeys((state.value for state in MotionState), 0)
    states.update(Counter(estimate.state.value for estimate in estimates))
    reasons = dict(Counter(estimate.reason for estimate in estimates))
    stationary_rate = states["STATIONARY"] / total
    return {
        "attempts": total, "classifications": states, "reason_counts": reasons,
        "stationary_rate": stationary_rate, "unknown_rate": states["UNKNOWN"] / total,
        "false_non_stationary_or_unconfirmed_rate": (total - states["STATIONARY"]) / total,
        "false_walking_rate": states["WALKING"] / total,
        "feature_threshold_rejection_rate": reasons.get("outside_stationary_limits", 0) / total,
        "features": feature_distributions(estimates),
    }


def evaluate_frozen(output, bias, bias_hash):
    frozen_bytes = (output / "stationary-thresholds.json").read_bytes()
    frozen = json.loads(frozen_bytes)
    if (frozen["status"] != "frozen_development_thresholds" or frozen["worker_id"] != WORKER_ID
            or frozen["bias_sha256"] != bias_hash):
        raise ValueError("Frozen thresholds and the named bias candidate do not match")
    config = MotionConfig(**frozen["config"])
    interval = frozen["evaluation_interval_ms"]
    development = load_development()
    if [rec.source for rec in development] != frozen["selection"]["development_recordings"]:
        raise ValueError("Frozen threshold sources no longer match the development captures")
    groups = {
        "development_C01_C06": development,
        "holdout_V01_V04": [
            load_recording(f"V{i:02}", "cross_boot_retrospective", f"validation-V{i:02}-mqtt.jsonl") for i in range(1, 5)
        ],
        "holdout_O01_O04": [
            load_recording(f"O{i:02}", "orientation_retrospective", f"step-05-r3-O{i:02}-mqtt.jsonl") for i in range(1, 5)
        ],
        "holdout_stationary_diagnostic": [
            load_recording("30-second diagnostic", "held_out_same_boot",
                           "worker-a-stationary-diagnostic-20261214T164509+0900.jsonl")
        ],
    }
    all_holdouts = []
    scores = {}
    for label, captures in groups.items():
        group_estimates = []
        per_recording = []
        for capture in captures:
            estimates = list(replay(capture, bias, config, interval))
            per_recording.append({
                **capture.source,
                "first_evaluation_monotonic_ms": estimates[0].evaluation_monotonic_ms,
                "last_evaluation_monotonic_ms": estimates[-1].evaluation_monotonic_ms,
                **score(estimates),
            })
            group_estimates.extend(estimates)
        scores[label] = {**score(group_estimates), "recordings": per_recording}
        if label != "development_C01_C06":
            all_holdouts.extend(group_estimates)
    scores["all_holdouts"] = score(all_holdouts)
    write_json(output / "stationary-evaluation.json", {
        "schema_version": 1, "worker_id": WORKER_ID, "ground_truth": "STATIONARY for all evaluated windows",
        "thresholds_sha256": sha256(frozen_bytes).hexdigest(),
        "bias_sha256": bias_hash, "evaluation_interval_ms": interval, "stationary_target": frozen["stationary_target"],
        "percentiles": "linear interpolation", "groups": scores,
    })
    for label, summary in scores.items():
        print(f"{label}: {summary['classifications']} of {summary['attempts']}, "
              f"stationary {summary['stationary_rate']:.2%}, reasons {summary['reason_counts']}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("develop", "evaluate"))
    parser.add_argument("--output-dir", type=Path, default=OUTPUT)
    args = parser.parse_args()
    bias = load_candidate_bias(BIAS_PATH, worker_id=WORKER_ID)
    bias_hash = sha256(BIAS_PATH.read_bytes()).hexdigest()
    if args.phase == "develop":
        freeze_thresholds(args.output_dir, bias, bias_hash)
    else:
        evaluate_frozen(args.output_dir, bias, bias_hash)


if __name__ == "__main__":
    main()
