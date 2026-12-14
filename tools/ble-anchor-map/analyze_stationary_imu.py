"""Reproduce STEP 06-A1 using the existing, operator-confirmed stationary captures."""

import argparse
from collections import Counter
from dataclasses import asdict, dataclass
from hashlib import sha256
import json
from pathlib import Path

import numpy as np

from imu_calibration import (
    ACCEL_COUNTS_PER_G, GYRO_COUNTS_PER_DPS, MIN_STATIONARY_SAMPLES,
    TEMPERATURE_COUNTS_PER_C, TEMPERATURE_OFFSET_C,
    ImuSample, ImuStream, convert_sample, fit_gyro_bias, imu_scale_from_configuration,
)


ROOT = Path(__file__).resolve().parents[2]
OUTPUT = ROOT / "reports" / "step-06-a1"
WORKER_ID = "WORKER_A"
PERIOD_MS = 10


@dataclass(frozen=True)
class Recording:
    role: str
    source: dict
    samples: tuple[ImuSample, ...]
    counter_deltas: dict
    scale_checks: int
    tilt_calibrated_packets: int
    packets_with_sensor_identity: int


def load_recording(recording_id, role, filename):
    path = ROOT / "captures" / filename
    contents = path.read_bytes()
    header, *body, footer = map(json.loads, contents.splitlines())
    packets = [row["payload"] for row in body if row["type"] == "mqtt_packet"]
    packet_count = footer.get("packet_count", footer.get("mqtt_packet_count"))
    if (header["worker_id"] != WORKER_ID or footer["type"] != "capture_end"
            or footer.get("completed", True) is not True or not packets or packet_count != len(packets)):
        raise ValueError(f"{path.name}: incomplete stationary capture for {WORKER_ID}")

    start = header.get("window_start_unix_ms", header.get("start_unix_ms"))
    stop = start + 1000 * header["duration_seconds"]
    stabilization = header.get("stabilization_seconds")
    samples = []
    quality = []
    scales = tilt = sensor_ids = 0
    for packet in packets:
        wearable = packet["wearable"]
        stream = ImuStream(wearable["worker_id"], wearable["boot_id"], wearable["session_id"])
        counters = wearable["quality"]
        if (stream.worker_id != WORKER_ID or wearable["schema_version"] != 1
                or counters["imu_period_ms"] != PERIOD_MS or wearable["status"]["clock_synced"] is not True):
            raise ValueError(f"{path.name}: unexpected worker, schema, period or clock status")
        quality.append(counters)
        tilt += packet.get("calibrated") is True
        if counters.get("imu_who_am_i") is not None:
            if counters["imu_who_am_i"] != 0x68:
                raise ValueError(f"{path.name}: unexpected IMU identity")
            sensor_ids += 1
        scale = imu_scale_from_configuration(packet.get("imu_configuration"))
        batch = tuple(ImuSample(
            stream=stream, seq=row["seq"], monotonic_ms=row["monotonic_ms"], unix_ms=row["unix_ms"],
            accel_counts=row["accel_counts"], gyro_counts=row["gyro_counts"],
            temperature_counts=row.get("temperature_counts"), scale=scale,
        ) for row in wearable["imu"])
        samples.extend(batch)
        if batch:
            last = convert_sample(batch[-1])
            if (any(abs(value - reported) > 0.000051 for value, reported in zip(last.accel_g, packet["accel_g"], strict=True))
                    or any(abs(value - reported) > 0.000055 for value, reported in zip(last.gyro_dps, packet["gyro_dps"], strict=True))
                    or (last.temperature_c is not None and round(last.temperature_c, 2) != packet["temperature_c"])):
                raise ValueError(f"{path.name}: packet conversion disagrees with the verified driver")
            scales += 1

    if len(samples) < 2 or len({(sample.stream, sample.scale) for sample in samples}) != 1:
        raise ValueError(f"{path.name}: expected one stream with at least two valid samples")
    if (any(sample.unix_ms is None or sample.unix_ms >= stop or
            (stabilization is not None and sample.unix_ms < start - 1000 * stabilization) for sample in samples)
            or any(right.monotonic_ms <= left.monotonic_ms or right.seq <= left.seq
                   for left, right in zip(samples, samples[1:]))):
        raise ValueError(f"{path.name}: sample outside the stationary interval or acquisition order")

    deltas = {name: quality[-1][name] - quality[0][name]
              for name in ("imu_missed", "imu_dropped", "imu_errors", "mqtt_retries")}
    if any(value < 0 for value in deltas.values()):
        raise ValueError(f"{path.name}: counters reset within the recording")
    orientation = header.get("wearable_orientation", header.get("orientation"))
    if header["type"] == "orientation_sensitivity_capture":
        orientation = header["setup"]["wearable"]["orientation"]
    source = {
        "recording": recording_id, "role": role, "path": str(path.relative_to(ROOT)),
        "sha256": sha256(contents).hexdigest(), **asdict(samples[0].stream), "sample_count": len(samples),
        "packets": len(packets), "orientation": orientation, "host_capture_start_unix_ms": start,
        "host_capture_end_unix_ms_exclusive": stop, "stabilization_s": stabilization,
        "first_acquisition_unix_ms": samples[0].unix_ms, "last_acquisition_unix_ms": samples[-1].unix_ms,
    }
    return Recording(role, source, tuple(samples), deltas, scales, tilt, sensor_ids)


def summarize(values):
    p50, p90, p95 = np.percentile(values, (50, 90, 95), axis=0)
    return {name: np.asarray(value).tolist() for name, value in (
        ("min", values.min(axis=0)), ("max", values.max(axis=0)), ("mean", values.mean(axis=0)),
        ("sd", values.std(axis=0)), ("variance", values.var(axis=0)), ("p50", p50), ("p90", p90), ("p95", p95),
    )}


def summarize_gyro(values):
    magnitude = np.linalg.norm(values, axis=1)
    return {
        "xyz": summarize(values), "magnitude": summarize(magnitude),
        "vector_rms": float(np.sqrt(np.mean(magnitude ** 2))),
        "xyz_rms": np.sqrt(np.mean(values ** 2, axis=0)).tolist(),
        "mean_vector_magnitude": float(np.linalg.norm(values.mean(axis=0))),
    }


def describe_recording(recording, bias):
    samples = recording.samples
    elapsed = np.array([sample.monotonic_ms for sample in samples]) - samples[0].monotonic_ms
    intervals = np.diff(elapsed)
    sequences = np.diff([sample.seq for sample in samples])
    corrected = [convert_sample(sample, bias) for sample in samples]
    accel = np.array([sample.accel_counts for sample in samples])
    gyro = np.array([sample.gyro_counts for sample in samples])
    accel_g = np.array([sample.accel_g for sample in corrected])
    gyro_dps = gyro / samples[0].scale.gyro_counts_per_dps
    corrected_dps = np.array([sample.gyro_dps for sample in corrected])
    temperature_counts = np.array([sample.temperature_counts for sample in samples if sample.temperature_counts is not None])
    temperature_c = np.array([sample.temperature_c for sample in corrected if sample.temperature_c is not None])
    adjacent = intervals <= 2 * PERIOD_MS

    def integrated(values):
        trapezoids = (values[1:] + values[:-1]) * (intervals / 2000)[:, None]
        return {
            "full_span_linear_deg_xyz": trapezoids.sum(axis=0).tolist(),
            "intervals_at_most_two_periods_deg_xyz": trapezoids[adjacent].sum(axis=0).tolist(),
        }

    return {
        **recording.source, "scale_cross_checks": recording.scale_checks,
        "tilt_calibrated_flag_true_packets": recording.tilt_calibrated_packets,
        "packets_with_sensor_identity": recording.packets_with_sensor_identity,
        "sampling": {
            "acquisition_span_s": float(elapsed[-1] / 1000),
            "actual_sample_hz": float((len(samples) - 1) * 1000 / elapsed[-1]),
            "interval_ms": summarize(intervals),
            "interval_histogram_ms": dict(sorted(Counter(intervals.tolist()).items())),
            "sequence_missing": int(sum(sequences - 1)), "firmware_increments": recording.counter_deltas,
        },
        "accel_xyz_counts": summarize(accel), "accel_xyz_g": summarize(accel_g),
        "accel_magnitude_counts": summarize(np.linalg.norm(accel, axis=1)),
        "accel_magnitude_g": summarize(np.linalg.norm(accel_g, axis=1)),
        "gyro_raw_counts": summarize_gyro(gyro), "gyro_raw_dps": summarize_gyro(gyro_dps),
        "gyro_corrected_counts": summarize_gyro(gyro - bias.counts),
        "gyro_corrected_dps": summarize_gyro(corrected_dps),
        "temperature_sample_count": len(temperature_counts),
        "temperature_counts": summarize(temperature_counts) if temperature_counts.size else None,
        "temperature_c": summarize(temperature_c) if temperature_c.size else None,
        "integration_diagnostic": {
            "full_span_s": float(elapsed[-1] / 1000),
            "intervals_at_most_two_periods_s": float(intervals[adjacent].sum() / 1000),
            "intervals_exceeding_two_periods": int((~adjacent).sum()),
            "raw": integrated(gyro_dps), "corrected": integrated(corrected_dps),
        },
    }


def plot_holdout(recording, bias, output):
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure
    from matplotlib.ticker import FormatStrFormatter

    samples = recording.samples
    time_s = (np.array([sample.monotonic_ms for sample in samples]) - samples[0].monotonic_ms) / 1000
    raw_dps = np.array([convert_sample(sample).gyro_dps for sample in samples])
    corrected_dps = np.array([convert_sample(sample, bias).gyro_dps for sample in samples])
    fig = Figure(figsize=(10, 7.2), layout="constrained")
    FigureCanvasAgg(fig)
    plots = fig.subplots(3, 2, sharex=True)
    fig.suptitle("WORKER_A stationary holdout · MPU6050 gyroscope", fontsize=15)
    plots[0, 0].set_title("Raw angular velocity")
    plots[0, 1].set_title("After subtracting the C01–C06 bias")
    for index, axis in enumerate("XYZ"):
        for panel, series, color in zip(plots[index], (raw_dps, corrected_dps), ("#21496c", "#0b725b")):
            panel.scatter(time_s, series[:, index], s=3, alpha=0.50, color=color, linewidths=0)
            if series[:, index].min() <= 0 <= series[:, index].max():
                panel.axhline(0, color="#6b7280", linewidth=0.9, linestyle="--")
            panel.yaxis.set_major_formatter(FormatStrFormatter("%.2f"))
            panel.set_ylabel(f"{axis} (°/s)")
            panel.grid(alpha=0.22)
    for panel in plots[-1]:
        panel.set_xlabel("Elapsed acquisition time (s)")
    fig.savefig(output, dpi=180)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=OUTPUT)
    args = parser.parse_args()
    recordings = [
        *(load_recording(f"V{i:02}", "cross_boot_retrospective", f"validation-V{i:02}-mqtt.jsonl") for i in range(1, 5)),
        *(load_recording(f"O{i:02}", "orientation_retrospective", f"step-05-r3-O{i:02}-mqtt.jsonl") for i in range(1, 5)),
        *(load_recording(f"C{i:02}", "development", f"step-05-r4-C{i:02}-mqtt.jsonl") for i in range(1, 7)),
        load_recording("Stationary diagnostic", "held_out_same_boot",
                       "worker-a-stationary-diagnostic-20261214T164509+0900.jsonl"),
    ]
    development = [recording for recording in recordings if recording.role == "development"]
    bias = fit_gyro_bias(sample for recording in development for sample in recording.samples)
    candidate = {
        "schema_version": 1, "status": "preliminary_offline_candidate", "worker_id": WORKER_ID,
        "sensor_configuration": {
            "profile": "MPU6050", "expected_who_am_i": "0x68", "axes": ["X", "Y", "Z"], "axis_frame": "sensor package",
            "accel_config": "0x00", "accel_full_scale_g": 2, "accel_counts_per_g": ACCEL_COUNTS_PER_G,
            "gyro_config": "0x00", "gyro_full_scale_dps": 250, "gyro_counts_per_dps": GYRO_COUNTS_PER_DPS,
            "dlpf_cfg": 3, "smplrt_div": 9, "configured_sensor_rate_hz": 100, "firmware_sample_period_ms": PERIOD_MS,
            "temperature_counts_per_c": TEMPERATURE_COUNTS_PER_C, "temperature_offset_c": TEMPERATURE_OFFSET_C,
            "captured_identity_field_present": any(rec.packets_with_sensor_identity for rec in recordings),
        },
        "gyro_bias_xyz_counts": bias.counts, "gyro_bias_xyz_deg_per_s": bias.dps,
        "provenance": {
            "method": "pooled arithmetic mean per axis of raw stationary gyro counts",
            "correction": "corrected_dps = (raw_counts - bias_counts) / gyro_counts_per_dps",
            "selection": "operator-confirmed stationary STEP 05-R4 C01–C06 only",
            "minimum_required_stationary_samples": MIN_STATIONARY_SAMPLES,
            "source_stream": asdict(bias.source_stream), "sample_count": bias.sample_count,
            "source_recordings": [rec.source for rec in development],
            "evaluation_recordings_excluded_from_fit": [rec.source for rec in recordings if rec.role != "development"],
        },
    }
    stats = {
        "schema_version": 1, "worker_id": WORKER_ID, "axis_order": ["X", "Y", "Z"],
        "spread": "population SD and variance", "percentiles": "linear interpolation",
        "units": {"accel": "counts and g", "gyro": "counts and deg/s", "temperature": "counts and deg C"},
        "recordings": [describe_recording(recording, bias) for recording in recordings],
    }
    args.output_dir.mkdir(parents=True, exist_ok=True)
    for name, data in (("candidate-gyro-bias.json", candidate), ("stationary-statistics.json", stats)):
        (args.output_dir / name).write_text(json.dumps(data, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    plot_holdout(recordings[-1], bias, args.output_dir / "gyro-bias-comparison.png")
    print(f"{len(recordings)} recordings, {sum(len(rec.samples) for rec in recordings)} valid IMU samples")
    print(f"Fitted {bias.sample_count} development samples from {bias.source_stream.boot_id}/{bias.source_stream.session_id}")
    print(f"Gyro bias in counts (XYZ): {bias.counts}")
    for result in stats["recordings"]:
        print(f"{result['recording']}: {result['sampling']['actual_sample_hz']:.2f} Hz, "
              f"gyro RMS {result['gyro_raw_dps']['vector_rms']:.4f} → {result['gyro_corrected_dps']['vector_rms']:.4f} deg/s")


if __name__ == "__main__":
    main()
