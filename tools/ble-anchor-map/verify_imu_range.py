"""Capture and analyze the WORKER_A wide-range stationary check and W01-R03 pilot."""

import argparse
from collections import Counter
from dataclasses import asdict
from datetime import datetime
from hashlib import sha256
import json
from math import hypot, sqrt
from pathlib import Path
from queue import Empty
from statistics import fmean, pvariance
import time

from calibrate_rssi import CalibrationReceiver, WORKER_ID, _write_line
from evaluate_imu_motion import feature_distributions
from evaluate_walking import ROOT, performance, read_trial, replay_trial, store
from imu_calibration import ImuSample, ImuScale, ImuStream, convert_sample, fit_gyro_bias, imu_scale_from_configuration
from imu_motion import MotionConfig, WalkingConfig, MotionState, load_candidate_bias
from wearable_mqtt import start_receiver


OUTPUT = ROOT / "reports" / "step-06-b1"
THRESHOLDS = ROOT / "reports" / "step-06-b" / "walking-thresholds.json"
PILOT_SCALE = ImuScale(accel_config=0x10, gyro_config=0x10)
STATIONARY_SECONDS = 20
RAILS = (-32768, 32767)


def capture_stationary(mqtt_dir):
    receiver = CalibrationReceiver()
    client = start_receiver(mqtt_dir, receiver)
    stamp = datetime.now().astimezone().strftime("%Y%m%dT%H%M%S%z")
    path = ROOT / "captures" / f"step-06-b1-stationary-{stamp}.jsonl"
    try:
        arrival, record = receiver.packets.get(timeout=15)
        if imu_scale_from_configuration(record["payload"].get("imu_configuration")) != PILOT_SCALE:
            raise ValueError("WORKER_A is not transmitting the verified pilot range")
        deadline = arrival + STATIONARY_SECONDS
        count = 0
        with path.open("x", encoding="utf-8", buffering=1) as handle:
            _write_line(handle, {"type": "imu_range_stationary", "worker_id": WORKER_ID,
                                 "duration_seconds": STATIONARY_SECONDS, "orientation": "same ankle mounting",
                                 "imu_configuration": PILOT_SCALE.metadata()})
            print(f"Recording {STATIONARY_SECONDS} seconds: {path}", flush=True)
            while arrival < deadline:
                _write_line(handle, record)
                count += 1
                try:
                    arrival, record = receiver.packets.get(timeout=max(0, deadline - time.monotonic()))
                except Empty:
                    break
            _write_line(handle, {"type": "capture_end", "mqtt_packets": count})
    finally:
        client.disconnect()
        client.loop_stop()


def load_pilot_packets(path):
    raw = path.read_bytes()
    rows = [json.loads(line) for line in raw.splitlines()]
    packets = [row for row in rows if row["type"] == "mqtt_packet"]
    if rows[-1]["type"] != "capture_end" or rows[-1]["mqtt_packets"] != len(packets):
        raise ValueError("Capture is incomplete")
    samples, mismatches = [], 0
    scaled = 0
    for row in packets:
        packet = row["payload"]
        wearable = packet["wearable"]
        stream = ImuStream(wearable["worker_id"], wearable["boot_id"], wearable["session_id"])
        scale = imu_scale_from_configuration(packet.get("imu_configuration"))
        if (stream.worker_id != WORKER_ID or scale != PILOT_SCALE
                or not wearable["status"]["clock_synced"]):
            raise ValueError("Pilot capture contains unverified worker, range or clock")
        samples.extend(ImuSample(stream, **sample, scale=scale) for sample in wearable["imu"])
        if wearable["imu"]:
            measurement = convert_sample(samples[-1])
            for expected, published in ((measurement.accel_g, packet["accel_g"]),
                                        (measurement.gyro_dps, packet["gyro_dps"])):
                mismatches += sum(abs(value - other) > 0.00012 for value, other in zip(expected, published, strict=True))
            scaled += 1
    if not samples or len({sample.stream for sample in samples}) != 1 or mismatches:
        raise ValueError(f"Pilot IMU stream or conversion validation failed ({mismatches} unit discrepancies)")
    return samples, packets, scaled, sha256(raw).hexdigest()


def quality(samples, packets):
    first, last = (row["payload"]["wearable"]["quality"] for row in (packets[0], packets[-1]))
    deltas = {key: last[key] - first[key] for key in ("imu_errors", "imu_missed", "imu_dropped", "ble_dropped", "mqtt_retries")}
    sequences = [sample.seq for sample in samples]
    mqtt_seq = [row["payload"]["seq"] for row in packets]
    timestamps = [sample.monotonic_ms for sample in samples]
    gaps = [later - earlier for earlier, later in zip(timestamps, timestamps[1:])]
    return {"valid_imu_samples": len(samples), "mqtt_packets": len(packets), "imu_hz": (len(samples) - 1) * 1000 / (timestamps[-1] - timestamps[0]),
            "max_imu_gap_ms": max(gaps), "missing_imu_samples_by_sequence": sequences[-1] - sequences[0] + 1 - len(sequences),
            "missing_mqtt_packets_by_sequence": mqtt_seq[-1] - mqtt_seq[0] + 1 - len(mqtt_seq), "counter_increments": deltas}


def summarize_samples(samples, bias):
    values = [convert_sample(sample, bias) for sample in samples]
    magnitude = [hypot(*m.accel_g) for m in values]
    rails = [tuple(axis in RAILS for axis in sample.accel_counts + sample.gyro_counts) for sample in samples]
    accel = tuple(zip(*(m.accel_g for m in values)))
    raw_gyro = tuple(zip(*(convert_sample(sample).gyro_dps for sample in samples)))
    return {
        "samples": len(samples),
        "accel_min_g_xyz": [min(axis) for axis in accel], "accel_max_g_xyz": [max(axis) for axis in accel],
        "accel_peak_abs_g_xyz": [max(map(abs, axis)) for axis in accel],
        "raw_gyro_min_dps_xyz": [min(axis) for axis in raw_gyro], "raw_gyro_max_dps_xyz": [max(axis) for axis in raw_gyro],
        "raw_gyro_peak_abs_dps_xyz": [max(map(abs, axis)) for axis in raw_gyro],
        "saturated_by_axis_accel_xyz_then_gyro_xyz": [sum(axis) for axis in zip(*rails)],
        "saturated_samples_any_axis": sum(any(row) for row in rails),
        "saturated_sample_rate": fmean(any(row) for row in rails),
        "accel_magnitude_mean_g": fmean(magnitude),
        "accel_magnitude_sd_g": sqrt(pvariance(magnitude)),
        "accel_magnitude_variance_g2": pvariance(magnitude),
        "corrected_gyro_rms_dps": sqrt(fmean(sum(axis * axis for axis in m.gyro_dps) for m in values)),
    }


def stationary_result(path, output):
    samples, packets, checked, digest = load_pilot_packets(path)
    bias = fit_gyro_bias(samples)
    store(output / "candidate-gyro-bias.json", {
        "schema_version": 1, "worker_id": WORKER_ID, "status": "wide_range_stationary_pilot",
        "sensor_configuration": {"profile": "MPU6050", "axes": ["X", "Y", "Z"], **PILOT_SCALE.metadata()},
        "gyro_bias_xyz_counts": bias.counts, "gyro_bias_xyz_dps": bias.dps,
        "provenance": {"source_stream": asdict(bias.source_stream), "sample_count": bias.sample_count,
                       "capture": str(path.relative_to(ROOT)), "sha256": digest, "requested_stationary_seconds": STATIONARY_SECONDS},
    }, exclusive=True)
    summary = {"source": str(path.relative_to(ROOT)), "stream": asdict(bias.source_stream), "scaled_packets_verified": checked,
               "configuration": PILOT_SCALE.metadata(), **quality(samples, packets), **summarize_samples(samples, bias)}
    store(output / "stationary-verification.json", summary, exclusive=True)
    print(json.dumps(summary, indent=2))


def pilot_result(output):
    trial = read_trial("W01", attempt=3)
    path = ROOT / trial.source["path"]
    samples, packets, checked, digest = load_pilot_packets(path)
    bias = load_candidate_bias(output / "candidate-gyro-bias.json", worker_id=WORKER_ID)
    threshold_bytes = THRESHOLDS.read_bytes()
    frozen = json.loads(threshold_bytes)
    config = MotionConfig(**frozen["ankle_stationary_config"])
    walking = WalkingConfig(**frozen["walking_config"])
    windows = list(replay_trial(trial, bias, config, frozen["evaluation_interval_ms"], walking))
    intervals = [sample for sample in trial.intervals if sample[0] == MotionState.WALKING]
    walking_start, walking_stop = intervals[0][1:]
    walking_windows = [w for w in windows if w.truth == MotionState.WALKING]
    saturated_windows = sum(
        any(any(axis in RAILS for axis in s.accel_counts + s.gyro_counts) for s in samples
            if w.source_time_ms - config.window_ms < s.unix_ms <= w.source_time_ms)
        for w in walking_windows
    )
    if not walking_windows:
        raise ValueError("No labeled walking window in pilot")
    summary = {"source": trial.source, "capture_sha256": digest, "scaled_packets_verified": checked,
               "thresholds_sha256": sha256(threshold_bytes).hexdigest(),
               "bias_and_pilot_share_stream": samples[0].stream == bias.source_stream,
               "all_samples": {**quality(samples, packets), **summarize_samples(samples, bias)},
               "walking_samples": summarize_samples([s for s in samples if walking_start <= s.unix_ms < walking_stop], bias),
               "walking_windows": len(walking_windows), "saturated_walking_windows": saturated_windows,
               "saturated_walking_window_rate": saturated_windows / len(walking_windows),
               "saturation_target": 0.05, "window_quality_reasons": dict(Counter(w.estimate.reason for w in windows)),
               "frozen_classifier_pilot_score": performance(windows),
               "features_by_label": {state.value: feature_distributions([w.estimate for w in windows if w.truth == state])
                                     for state in (MotionState.STATIONARY, MotionState.WALKING)}}
    store(output / "walking-pilot.json", summary, exclusive=True)
    print(json.dumps({key: value for key, value in summary.items() if key != "features_by_label"}, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("capture-stationary", "analyze-stationary", "analyze-pilot"))
    parser.add_argument("--mqtt-config-dir", type=Path)
    parser.add_argument("--capture", type=Path)
    parser.add_argument("--output-dir", type=Path, default=OUTPUT)
    args = parser.parse_args()
    if args.action == "capture-stationary":
        if args.mqtt_config_dir is None:
            parser.error("--mqtt-config-dir is required for capture")
        capture_stationary(args.mqtt_config_dir)
    elif args.action == "analyze-stationary":
        if args.capture is None:
            parser.error("--capture is required for stationary analysis")
        stationary_result(args.capture.resolve(), args.output_dir)
    else:
        pilot_result(args.output_dir)


if __name__ == "__main__":
    main()
