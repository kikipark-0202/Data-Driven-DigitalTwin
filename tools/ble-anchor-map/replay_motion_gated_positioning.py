"""Compare bounded BLE and motion-gated positions on recorded arrival timelines."""

import argparse
from collections import Counter, deque
from dataclasses import asdict, dataclass
from hashlib import sha256
import json
from math import ceil, dist
from pathlib import Path
from time import perf_counter_ns

import numpy as np

from ble_positioning import DEFAULT_CANDIDATE, BleObservation, BlePositioner, load_preliminary_profile
from bounded_multilateration import DEFAULT_WORKSPACE, load_workspace_bounds, solve_bounded_multilateration
from evaluate_binary_motion import BIAS_PATH, OUTPUT as BINARY_REPORT, ROOT
from evaluate_walking import read_trial, store
from imu_motion import BinaryStationaryDetector, MotionConfig, load_candidate_bias
from live_positions import CLOCK_TOLERANCE_MS, EVALUATION_INTERVAL_MS, WINDOW_MS
from motion_gated_positioning import FusionConfig, FusionEstimate, ModelBObservation, MotionGatedPositioner
from wearable_mqtt import WearableObservations


OUTPUT = ROOT / "reports/step-06-c"
INPUTS = (BIAS_PATH, BINARY_REPORT / "binary-thresholds.json", DEFAULT_CANDIDATE, DEFAULT_WORKSPACE)
MODELS = ("model_b", "model_f", "constant_hold")
EPSILON_M = 1e-9


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def input_hashes():
    return {str(path.relative_to(ROOT)): digest(path) for path in INPUTS}


@dataclass(frozen=True)
class Evaluation:
    host_ms: int
    reference_ms: int
    at_ble_tick: bool
    fused: FusionEstimate
    imu_reason: str
    imu_available: int
    latest_arrival_host_ms: int | None
    ble_runtime_ms: float | None
    fusion_runtime_ms: float
    imu_runtime_ms: float


def replay(trial, frozen):
    """Read packets by recorded receipt order, with no activity labels in the estimator."""
    rows = [json.loads(line) for line in (ROOT / trial.source["path"]).read_bytes().splitlines()]
    start = next(row for row in rows if row.get("marker") == "start")
    start_mono = start["host_monotonic_ms"]
    host_offset = start["host_unix_ms"] - start_mono
    end_mono = rows[-1]["ended_unix_ms"] - host_offset
    packets = [row for row in rows if row["type"] == "mqtt_packet"]
    receipts = [row["received_at_host_monotonic_ms"] for row in packets]
    if (receipts != sorted(receipts) or any(abs(row["received_at_unix_ms"] - mono - host_offset) > CLOCK_TOLERANCE_MS
                                          for row, mono in zip(packets, receipts, strict=True))):
        raise ValueError("Recorded host clock or arrival order is inconsistent")
    stream = trial.samples[0].stream
    bias = load_candidate_bias(BIAS_PATH, worker_id=stream.worker_id)
    if trial.samples[0].scale != bias.scale:
        raise ValueError("The recorded IMU range must match the STEP 06-B1 bias")
    motion = MotionConfig(**frozen["imu_config"])
    config = FusionConfig(**frozen["fusion_config"])
    profile = load_preliminary_profile()
    bounds = load_workspace_bounds()
    positioner = BlePositioner(profile, observation_window_ms=config.ble_window_ms)
    anchors = {anchor.anchor_id: (anchor.x_m, anchor.y_m) for anchor in profile.anchors}
    imu = BinaryStationaryDetector(stream, bias, motion)
    fusion = MotionGatedPositioner(config, bounds)
    offset = trial.utc_offset_ms

    def accept_ble(worker, boot, session, status, samples, received_at):
        if (worker, boot, session) != (stream.worker_id, stream.boot_id, stream.session_id):
            raise ValueError("BLE replay stream changed")
        if status.get("clock_synced") is not True:
            raise ValueError("BLE replay requires a synchronized acquisition clock")
        for sample in samples:
            timestamp = sample["unix_ms"]
            if (timestamp is None or timestamp - sample["monotonic_ms"] != offset
                    or timestamp > received_at + CLOCK_TOLERANCE_MS):
                raise ValueError("BLE and IMU acquisition clocks disagree")
            positioner.observe(BleObservation(worker, boot, session, sample["anchor_id"], timestamp,
                                               sample["rssi_dbm"], sample["seq"]))

    receiver = WearableObservations(on_ble_batch=accept_ble)
    raw_imu = iter(trial.samples)
    pending_imu = deque()
    cursor = iter(packets)
    packet = next(cursor, None)
    latest_arrival = None
    delay = frozen["processing_delay_ms"]
    ble_interval = frozen["ble_interval_ms"]
    for tick in range(start_mono, end_mono, config.imu_interval_ms):
        host_now = tick + host_offset
        reference = host_now - delay
        while packet is not None and packet["received_at_host_monotonic_ms"] <= tick:
            received_at = packet["received_at_unix_ms"]
            receiver.accept(packet["payload"], received_at)
            latest_arrival = received_at
            for _ in packet["payload"]["wearable"]["imu"]:
                pending_imu.append(next(raw_imu))
            packet = next(cursor, None)
        imu_start = perf_counter_ns()
        while pending_imu and pending_imu[0].unix_ms <= reference:
            latest_imu = pending_imu.popleft()
            if not imu.observe(latest_imu):
                raise ValueError("Replay IMU observation order or stream changed")
        motion_estimate = imu.evaluate(reference - offset)
        imu_ms = (perf_counter_ns() - imu_start) / 1e6
        ble_tick = (tick - start_mono) % ble_interval == 0
        raw, ble_ms = None, None
        if ble_tick:
            ble_start = perf_counter_ns()
            estimate = positioner.estimate(stream.worker_id, stream.boot_id, stream.session_id, reference)
            distances = estimate.estimated_distances_m
            fit = (solve_bounded_multilateration(tuple(distances), tuple(anchors[name] for name in distances),
                                               tuple(distances.values()), bounds) if len(distances) >= 3 else None)
            valid = bool(fit and fit.valid)
            observed = max((reference - estimate.observation_ages_ms[name] for name in distances), default=None)
            reason = (fit.failure_reason if fit is not None else "insufficient_fresh_anchor_ranges")
            raw = ModelBObservation(stream, reference, host_now, observed, valid,
                                    (fit.x, fit.y) if valid else None, reason,
                                    fit.on_workspace_boundary if valid else None)
            ble_ms = (perf_counter_ns() - ble_start) / 1e6
        gate_start = perf_counter_ns()
        fused = fusion.evaluate(motion_estimate, reference_ms=reference, decision_at_ms=host_now, ble=raw)
        gate_ms = (perf_counter_ns() - gate_start) / 1e6
        yield Evaluation(host_now, reference, ble_tick, fused, motion_estimate.reason,
                         motion_estimate.features.sample_count,
                         latest_arrival, ble_ms, gate_ms, imu_ms)


def stats(values):
    if not values:
        return {"n": 0, "p50": None, "p90": None, "max": None}
    p50, p90 = np.percentile(values, (50, 90)).tolist()
    return {"n": len(values), "p50": p50, "p90": p90, "max": max(values)}


def coordinates(row, model, seed):
    if model == "model_b":
        raw = row.fused.raw_model_b
        return (raw.xy_m, raw.acquired_at_ms) if raw and raw.valid else (None, None)
    fix = row.fused.fused_position if model == "model_f" else seed
    return (fix.xy_m, fix.acquired_at_ms) if fix and fix.updated_at_ms <= row.host_ms else (None, None)


def interval_statistics(grid, model, seed, clock, left, right, truth_xy):
    points = [(c, coordinates(row, model, seed)[0]) for row in grid if left <= (c := getattr(row, clock)) < right]
    available = [(i, xy) for i, (_, xy) in enumerate(points) if xy is not None]
    tail = [xy for at, xy in points if xy is not None and at >= right - 3000]
    middle = tuple(np.median([xy for _, xy in available], axis=0).tolist()) if available else None
    representative = tuple(np.median(tail, axis=0).tolist()) if tail else None
    steps = [dist(a, b) for (_, a), (_, b) in zip(available, available[1:])]
    return {
        "ticks": len(points), "available": len(available), "terminal_fixes": len(tail), "representative_xy_m": representative,
        "representative_error_m": dist(representative, truth_xy) if representative is not None else None,
        "jitter_about_median_m": stats([dist(xy, middle) for _, xy in available]) if available else stats([]),
        "apparent_displacement_m": sum(steps) if steps else (0.0 if available else None),
        "changed_coordinates": sum(step > EPSILON_M for step in steps),
        "steps_bridging_missing_ticks": sum(b - a > 1 for (a, _), (b, _) in zip(available, available[1:])),
    }


def scores(trial, rows, *, clock, imu_interval_ms):
    pre, walking, post = trial.intervals
    during = [row for row in rows if pre[1] <= getattr(row, clock) < post[2]]
    grid = [row for row in during if row.at_ble_tick]
    seed = next((row.fused.fused_position for row in rows if row.fused.fused_position), None)
    truth_start, truth_end = trial.source["start_xy_m"], trial.source["end_xy_m"]
    actual = tuple(b - a for a, b in zip(truth_start, truth_end, strict=True))
    results = {}
    for model in MODELS:
        start = interval_statistics(grid, model, seed, clock, pre[1], pre[2], truth_start)
        end = interval_statistics(grid, model, seed, clock, post[1], post[2], truth_end)
        a, b = start["representative_xy_m"], end["representative_xy_m"]
        displacement = tuple(y - x for x, y in zip(a, b, strict=True)) if a is not None and b is not None else None
        fix_ages = [row.host_ms - timestamp for row in grid if (timestamp := coordinates(row, model, seed)[1]) is not None]
        walking_grid = [row for row in grid if walking[1] <= getattr(row, clock) < walking[2]]
        available = sum(coordinates(row, model, seed)[0] is not None for row in grid)
        fresh = ([row for row in grid if row.fused.raw_model_b.valid] if model == "model_b" else
                 [row for row in grid if row.fused.position_fresh] if model == "model_f" else
                 [row for row in grid if seed and seed.updated_at_ms == row.host_ms])
        results[model] = {
            "start": start, "end": end,
            "estimated_displacement_xy_m": displacement, "actual_displacement_xy_m": actual,
            "estimated_displacement_m": dist(a, b) if displacement is not None else None,
            "displacement_vector_error_m": dist(displacement, actual) if displacement is not None else None,
            "correct_x_direction": displacement[0] * actual[0] > EPSILON_M if displacement is not None else None,
            "evaluation_ticks": len(grid), "position_available_ticks": available, "fresh_updates": len(fresh),
            "walking_ticks": len(walking_grid),
            "walking_fresh_updates": sum(walking[1] <= getattr(row, clock) < walking[2] for row in fresh),
            "position_age_ms": stats(fix_ages),
            "false_position_updates_stationary": start["changed_coordinates"] + end["changed_coordinates"],
        }
    held_duration = sum(min(imu_interval_ms, post[2] - getattr(row, clock)) for row in during
                        if row.fused.fused_position and not row.fused.position_fresh)
    results["model_f"].update({
        "held_duration_ms": held_duration, "decisions": dict(Counter(row.fused.decision for row in during)),
        "imu_states": dict(Counter(str(row.fused.imu_state) for row in during)),
        "rejected_ble_jumps": [
            {"decision_ms": row.host_ms, "candidate_distance_m": row.fused.candidate_displacement_m,
             "allowance_m": row.fused.allowed_displacement_m} for row in during if row.fused.decision == "reject"],
        "endpoint_corrections": [
            {"decision_ms": row.host_ms, "reference_ms": row.reference_ms,
             "correction_m": row.fused.candidate_displacement_m,
             "ms_since_observed_stop": row.host_ms - post[1]} for row in during if row.fused.decision == "endpoint_correction"],
    })
    return results


def run_trial(trial, settings, output, label):
    rows = list(replay(trial, settings))
    interval = settings["fusion_config"]["imu_interval_ms"]
    result = {
        "source": trial.source, "host_decision_time": scores(trial, rows, clock="host_ms", imu_interval_ms=interval),
        "acquisition_reference_time": scores(trial, rows, clock="reference_ms", imu_interval_ms=interval),
        "runtime_ms": {
            "model_b_per_ble_evaluation": stats([row.ble_runtime_ms for row in rows if row.at_ble_tick]),
            "binary_imu_per_tick": stats([row.imu_runtime_ms for row in rows]),
            "fusion_gate_per_tick": stats([row.fusion_runtime_ms for row in rows]),
            "f_at_ble_evaluation": stats([row.ble_runtime_ms + row.imu_runtime_ms + row.fusion_runtime_ms
                                          for row in rows if row.at_ble_tick]),
        },
    }
    with (output / f"{label}-trace.jsonl").open("w", encoding="utf-8") as trace:
        for row in rows:
            trace.write(json.dumps(asdict(row), allow_nan=False) + "\n")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("develop", "evaluate"))
    parser.add_argument("--output-dir", type=Path, default=OUTPUT)
    args = parser.parse_args()
    output = args.output_dir
    output.mkdir(parents=True, exist_ok=True)
    frozen_path = output / "fusion-config.json"
    if args.phase == "develop":
        if frozen_path.exists():
            raise FileExistsError(f"Fusion configuration is already frozen: {frozen_path}")
        trial = read_trial("W01", attempt=3)
        binary = json.loads(INPUTS[1].read_bytes())
        if binary["bias_sha256"] != digest(BIAS_PATH):
            raise ValueError("Binary threshold profile and range-compatible bias do not match")
        interval = binary["evaluation_interval_ms"]
        receipt_p99 = float(np.percentile([a - s.unix_ms for a, s in zip(trial.arrivals_unix_ms, trial.samples)], 99))
        delay = ceil(receipt_p99 / interval) * interval
        settings = {
            "schema_version": 1, "status": "frozen_before_step_06_c_validation",
            "development_source": trial.source["path"], "development_sha256": trial.source["sha256"],
            "input_hashes": input_hashes(), "imu_config": binary["config"],
            "ble_interval_ms": EVALUATION_INTERVAL_MS, "processing_delay_ms": delay,
            "development_receipt_minus_acquisition_p99_ms": receipt_p99,
            "fusion_config": asdict(FusionConfig(2.0, EVALUATION_INTERVAL_MS, 1.0, interval, WINDOW_MS)),
        }
        scores_by_trial = {"W01-R03": run_trial(trial, settings, output, "W01-R03")}
        store(frozen_path, settings, exclusive=True)
        file_name = "development.json"
    else:
        settings = json.loads(frozen_path.read_bytes())
        development = json.loads((output / "development.json").read_bytes())
        if (settings["status"] != "frozen_before_step_06_c_validation" or settings["input_hashes"] != input_hashes()
                or development["config_sha256"] != digest(frozen_path)
                or settings["development_sha256"] != digest(ROOT / settings["development_source"])):
            raise ValueError("Frozen parameters do not match preserved profiles or development recording")
        scores_by_trial = {trial_id: run_trial(read_trial(trial_id), settings, output, trial_id)
                           for trial_id in ("W05", "W06")}
        file_name = "validation.json"
    store(output / file_name, {"config_sha256": digest(frozen_path), "trials": scores_by_trial})
    print(f"{args.phase}: {', '.join(scores_by_trial)}; {output / file_name}; frozen {digest(frozen_path)}")


if __name__ == "__main__":
    main()
