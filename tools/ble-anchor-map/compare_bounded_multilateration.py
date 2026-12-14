"""Compare Model A and Model B on the recorded STEP 05 validation timeline."""

import argparse
from collections import Counter
from dataclasses import asdict
import json
import math
from pathlib import Path

import numpy as np

from ble_positioning import PRELIMINARY_ANCHORS, load_preliminary_profile
from bounded_multilateration import (
    BOUNDARY_TOLERANCE_M, DEFAULT_WORKSPACE, BoundedMultilaterationResult, load_workspace_bounds,
    solve_bounded_multilateration,
)
from live_positions import EVALUATION_INTERVAL_MS, WINDOW_MS, LivePositions
from wearable_mqtt import WearableObservations


DEFAULT_CAPTURES = Path(__file__).resolve().parents[2] / "captures"
POINT_IDS = ("V01", "V02", "V03", "V04")
DISPLACEMENTS = (("V01", "V02", 1), ("V01", "V03", 0), ("V03", "V04", 1), ("V02", "V04", 0))


def read_records(path, kind, expected_record_type):
    with path.open(encoding="utf-8") as handle:
        header, *rows, footer = [json.loads(line) for line in handle]
    count_name = "packet_count" if kind == "sensor" else "attempt_count"
    if (header["type"] != f"validation_{kind}_capture" or footer["type"] != "capture_end"
            or footer[count_name] != len(rows) or not rows or any(row["type"] != expected_record_type for row in rows)):
        raise ValueError(f"{path}: incomplete validation capture")
    return header, rows


def read_point(directory, point_id):
    raw_file = directory / f"validation-{point_id}-mqtt.jsonl"
    position_file = directory / f"validation-{point_id}-positions.jsonl"
    raw_header, packets = read_records(raw_file, "sensor", "mqtt_packet")
    position_header, responses = read_records(position_file, "position", "position_attempt")
    metadata = ("point_id", "worker_id", "ground_truth_m_for_scoring_only", "window_start_unix_ms",
                "window_end_unix_ms_exclusive")
    if raw_header["point_id"] != point_id or any(raw_header[name] != position_header[name] for name in metadata):
        raise ValueError(f"{point_id}: sensor and position capture metadata differ")

    start, end = (raw_header[name] for name in metadata[-2:])
    arrivals = [row["received_at_unix_ms"] for row in packets]
    attempts = [row["response"]["latest_attempt"] for row in responses]
    ticks = [row["evaluation_timestamp"] for row in attempts]
    if (arrivals != sorted(arrivals) or ticks != sorted(set(ticks))
            or not all(start <= timestamp < end for timestamp in arrivals + ticks)):
        raise ValueError(f"{point_id}: invalid sensor arrival or evaluation timeline")
    stream_fields = ("worker_id", "boot_id", "session_id")
    workers = [row["payload"]["wearable"] for row in packets]
    stream_ids = {tuple(row[name] for name in stream_fields) for row in workers + attempts}
    if len(stream_ids) != 1 or any(row["observation_window_ms"] != WINDOW_MS for row in attempts):
        raise ValueError(f"{point_id}: unexpected worker stream or evaluation settings")
    return packets, attempts, raw_header["ground_truth_m_for_scoring_only"][:2]


def replay_point(packets, original_attempts, profile, bounds):
    """Replay MQTT arrival order on the saved evaluation ticks; age by acquisition time."""
    now = packets[0]["received_at_unix_ms"]
    live = LivePositions(profile, wall_ms=lambda: now, elapsed_ms=lambda: now)
    receiver = WearableObservations(on_ble_batch=live.accept_ble_batch)
    coordinates = {anchor.anchor_id: (anchor.x_m, anchor.y_m) for anchor in profile.anchors}
    attempts = []
    next_packet = 0
    for recorded in original_attempts:
        evaluation_time = recorded["evaluation_timestamp"]
        while next_packet < len(packets) and packets[next_packet]["received_at_unix_ms"] <= evaluation_time:
            packet = packets[next_packet]
            now = packet["received_at_unix_ms"]
            receiver.accept(packet["payload"], now)
            next_packet += 1
        now = evaluation_time
        live.evaluate()
        model_a = live.snapshot()["latest_attempt"]
        ranges = model_a["estimated_distances_m"]
        ids = tuple(ranges)
        if len(ids) == len(PRELIMINARY_ANCHORS):
            model_b = solve_bounded_multilateration(ids, [coordinates[i] for i in ids], list(ranges.values()), bounds)
        else:
            model_b = BoundedMultilaterationResult(failure_reason=model_a["failure_reason"], workspace_bounds=bounds)

        position_a = (model_a["x_m"], model_a["y_m"])
        b_diagnostics = asdict(model_b)
        b_diagnostics["x_m"] = b_diagnostics.pop("x")
        b_diagnostics["y_m"] = b_diagnostics.pop("y")
        b_diagnostics["outside_workspace"] = not bounds.contains(model_b.x, model_b.y) if model_b.valid else None
        model_a["outside_workspace"] = not bounds.contains(*position_a) if model_a["valid"] else None
        model_a["on_workspace_boundary"] = bounds.on_boundary(*position_a) if model_a["valid"] else None
        clamped_objective = None
        if model_a["outside_workspace"]:
            clipped = (min(max(position_a[0], bounds.x_min), bounds.x_max),
                       min(max(position_a[1], bounds.y_min), bounds.y_max))
            clamped_objective = math.fsum((math.dist(clipped, coordinates[a]) - ranges[a]) ** 2 for a in ids)
        attempts.append({
            "evaluation_timestamp": evaluation_time,
            "recorded_live_a_valid": recorded["valid"],
            "model_a": model_a,
            "model_b": b_diagnostics,
            "coordinate_clamping_objective_m2": clamped_objective,
        })
    return attempts


def summarize_model(captures, model):
    distances, point_errors, range_errors, jitter = [], [], [], []
    by_point = {}
    total = valid_count = outside = boundary = 0
    failures = Counter()
    for point_id, (estimates, truth) in captures.items():
        total += len(estimates)
        failures.update(r[model]["failure_reason"] for r in estimates if not r[model]["valid"])
        all_valid = [r[model] for r in estimates if r[model]["valid"]]
        paired = [r[model] for r in estimates if r["model_a"]["valid"] and r["model_b"]["valid"]]
        valid_count += len(all_valid)
        outside += sum(r["outside_workspace"] for r in all_valid)
        boundary += sum(r["on_workspace_boundary"] for r in all_valid)
        row = {"attempts": len(estimates), "valid": len(all_valid), "matched_valid": len(paired),
               "outside_workspace": sum(r["outside_workspace"] for r in all_valid),
               "on_workspace_boundary": sum(r["on_workspace_boundary"] for r in all_valid),
               "representative_xy_m": None, "jitter_median_p90_rms_m": None}
        if paired:
            positions = np.array([(r["x_m"], r["y_m"]) for r in paired])
            center = np.median(positions, axis=0)
            errors = positions - truth
            offsets = np.linalg.norm(positions - center, axis=1)
            point_distances = np.linalg.norm(errors, axis=1)
            point_errors.extend(np.abs(errors).tolist())
            distances.extend(point_distances)
            range_errors.extend(r["range_rmse_m"] for r in paired)
            jitter.extend(offsets)
            row.update(representative_xy_m=center.tolist(),
                       median_position_error_m=float(np.median(point_distances)),
                       jitter_median_p90_rms_m=jitter_summary(offsets))
        by_point[point_id] = row

    return {
        "attempts": total, "valid": valid_count, "valid_percent": 100 * valid_count / total,
        "failure_reasons": dict(failures), "matched_valid": len(distances), "outside_workspace": outside,
        "on_workspace_boundary": boundary, "boundary_percent_of_valid": 100 * boundary / valid_count if valid_count else None,
        "median_position_error_m": float(np.median(distances)) if distances else None,
        "p90_position_error_m": float(np.percentile(distances, 90)) if distances else None,
        "axis_mae_xy_m": np.mean(point_errors, axis=0).tolist() if point_errors else None,
        "median_range_rmse_m": float(np.median(range_errors)) if range_errors else None,
        "jitter_median_p90_rms_m": jitter_summary(np.asarray(jitter)) if jitter else None,
        "by_point": by_point,
    }


def jitter_summary(values):
    return [float(np.median(values)), float(np.percentile(values, 90)), float(np.sqrt(np.mean(values ** 2)))]


def summarize_displacements(captures, models):
    comparisons = []
    for origin, destination, axis in DISPLACEMENTS:
        actual = np.array(captures[destination][1]) - captures[origin][1]
        result = {"origin": origin, "destination": destination, "actual_delta_xy_m": actual.tolist(),
                  "tested_axis": "XY"[axis]}
        for model, stats in models.items():
            start = stats["by_point"][origin]["representative_xy_m"]
            end = stats["by_point"][destination]["representative_xy_m"]
            if start is None or end is None:
                result[model] = None
                continue
            estimate = np.array(end) - start
            error = estimate - actual
            direction = "no_resolved_displacement"
            if abs(estimate[axis]) > BOUNDARY_TOLERANCE_M:
                direction = "correct" if estimate[axis] * actual[axis] > 0 else "reversed"
            result[model] = {"estimated_delta_xy_m": estimate.tolist(), "vector_error_xy_m": error.tolist(),
                             "vector_error_norm_m": float(np.linalg.norm(error)), "direction": direction}
        comparisons.append(result)
    return comparisons


def evaluate(capture_dir, bounds):
    profile = load_preliminary_profile()
    captures = {}
    for point in POINT_IDS:
        packets, schedule, truth = read_point(capture_dir, point)
        captures[point] = (replay_point(packets, schedule, profile, bounds), truth)
    models = {name: summarize_model(captures, name) for name in ("model_a", "model_b")}
    attempts = [row for trials, _ in captures.values() for row in trials]
    clamp_objective_differences = [
        math.fsum(r * r for r in a["model_b"]["range_residuals_m"].values()) - a["coordinate_clamping_objective_m2"]
        for a in attempts if a["coordinate_clamping_objective_m2"] is not None and a["model_b"]["valid"]
    ]
    return {
        "validation_scope": "retrospective STEP 05 physical validation replay",
        "workspace_bounds": asdict(bounds), "calibration_status": profile.calibration_status,
        "anchors": [asdict(a) for a in profile.anchors], "observation_window_ms": WINDOW_MS,
        "nominal_evaluation_interval_ms": EVALUATION_INTERVAL_MS, "models": models,
        "recorded_live_a_valid": sum(row["recorded_live_a_valid"] for row in attempts),
        "a_validity_disagreements_with_recorded_live": sum(row["recorded_live_a_valid"] != row["model_a"]["valid"] for row in attempts),
        "coordinate_clamping_check": {
            "compared": len(clamp_objective_differences),
            "bounded_no_worse_within_1e_minus_8_m2": sum(delta <= 1e-8 for delta in clamp_objective_differences),
            "maximum_bounded_minus_clamped_objective_m2": max(clamp_objective_differences, default=None),
        },
        "displacements": summarize_displacements(captures, models),
        "point_records": {
            name: {"ground_truth_xy_m_for_scoring_only": truth, "attempts": trials}
            for name, (trials, truth) in captures.items()
        },
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--captures-dir", type=Path, default=DEFAULT_CAPTURES)
    parser.add_argument("--workspace", type=Path, default=DEFAULT_WORKSPACE)
    args = parser.parse_args()
    print(json.dumps(evaluate(args.captures_dir, load_workspace_bounds(args.workspace)), indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
