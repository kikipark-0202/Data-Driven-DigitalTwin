"""Capture stationary WORKER_A telemetry and fit one RSSI model per anchor."""

import argparse
from dataclasses import asdict, dataclass
import json
import math
from pathlib import Path
from queue import Empty, Queue
import statistics
import time

from rssi_ranging import finite_number, fit_path_loss_model
from wearable_mqtt import ANCHOR_IDS, start_receiver, valid_sample


WORKER_ID = "WORKER_A"
ANCHOR_NAMES = {short_id: f"DT_ANCHOR_{short_id}" for short_id in ANCHOR_IDS}
MAX_SAMPLE_TIME_OFFSET_MS = 10_000
DEFAULT_ANCHOR_CONFIG = Path(__file__).with_name("anchor_config.json")


def _xyz(fields):
    xyz = tuple(finite_number(fields.get(key), key) for key in ("x_m", "y_m", "height_m"))
    if xyz[2] < 0:
        raise ValueError("height_m must be nonnegative")
    return xyz


def _worker_packet(payload):
    wearable = payload.get("wearable") if isinstance(payload, dict) else None
    if (not isinstance(wearable, dict) or wearable.get("schema_version") != 1
            or wearable.get("worker_id") != WORKER_ID or not isinstance(wearable.get("ble"), list)):
        return None
    if not all(isinstance(wearable.get(key), str) and wearable[key] for key in ("boot_id", "session_id")):
        return None
    if type(payload.get("seq")) is not int or payload["seq"] < 0:
        return None
    return wearable


class CalibrationReceiver:
    """Receive undecimated payloads through the existing MQTT callback."""

    def __init__(self):
        self.packets = Queue()
        self.state = "unconfigured"

    def set_state(self, state):
        self.state = state

    def accept(self, payload, received_at):
        if _worker_packet(payload) is not None:
            self.packets.put((time.monotonic(), {
                "type": "mqtt_packet",
                "received_at_unix_ms": received_at,
                "payload": payload,
            }))


def _write_line(handle, record):
    handle.write(json.dumps(record, allow_nan=False, separators=(",", ":")) + "\n")


def capture_point(args):
    point = {"x_m": args.x_m, "y_m": args.y_m, "height_m": args.height_m}
    _xyz(point)
    duration = finite_number(args.duration_seconds, "duration_seconds")
    if not args.point_id.strip() or duration <= 0:
        raise ValueError("Provide a nonempty point ID and a positive duration")
    if args.output.exists():
        raise FileExistsError(f"Capture already exists: {args.output}")

    receiver = CalibrationReceiver()
    try:
        client = start_receiver(args.mqtt_config_dir, receiver)
    except (ImportError, KeyError, OSError, SyntaxError, TypeError, ValueError):
        raise ValueError("Could not start MQTT. Check the existing configuration, TLS CA and paho-mqtt.") from None

    print(f"Waiting for {WORKER_ID}. Keep the wearable stationary at {args.point_id}.", flush=True)
    packet_count = 0
    try:
        try:
            first_received, pending = receiver.packets.get(timeout=30)
        except Empty:
            raise ValueError(f"No live {WORKER_ID} packets within 30 seconds (MQTT: {receiver.state})") from None
        end_at = first_received + duration

        with args.output.open("x", encoding="utf-8", buffering=1) as output:
            _write_line(output, {
                "type": "calibration_point",
                "schema_version": 1,
                "worker_id": WORKER_ID,
                "point_id": args.point_id,
                "duration_seconds": duration,
                **point,
            })
            print(f"Recording for {duration:g} seconds.", flush=True)
            while pending is not None:
                _write_line(output, pending)
                packet_count += 1
                try:
                    arrival, pending = receiver.packets.get(timeout=max(0, end_at - time.monotonic()))
                except Empty:
                    break
                if arrival >= end_at:
                    break
            _write_line(output, {"type": "capture_end", "packet_count": packet_count})
    finally:
        client.disconnect()
        client.loop_stop()
    print(f"Saved {packet_count} MQTT packets to {args.output}. Stationary capture complete.", flush=True)


@dataclass
class CalibrationPoint:
    point_id: str
    xyz_m: tuple[float, float, float]
    rssi_by_anchor: dict[str, list[int]]
    excluded_by_anchor: dict[str, int]


def read_calibration_point(path):
    """Read only explicitly labeled and completed stationary capture files."""
    with path.open(encoding="utf-8") as source:
        records = (json.loads(line) for line in source if line.strip())
        header = next(records, None)
        if (not isinstance(header, dict) or header.get("type") != "calibration_point"
                or header.get("schema_version") != 1 or header.get("worker_id") != WORKER_ID):
            raise ValueError(f"{path}: missing WORKER_A calibration-point header")
        point_id = header.get("point_id")
        if not isinstance(point_id, str) or not point_id.strip():
            raise ValueError(f"{path}: missing calibration point ID")
        point = CalibrationPoint(point_id, _xyz(header), {name: [] for name in ANCHOR_NAMES.values()},
                                 dict.fromkeys(ANCHOR_NAMES.values(), 0))
        packet_count, footer = _read_point_packets(records, point, path)
        if not footer or footer.get("packet_count") != packet_count or not packet_count:
            raise ValueError(f"{path}: incomplete stationary capture")
    return point


def _read_point_packets(records, point, path):
    seen = set()
    session = None
    packet_count = 0
    for record in records:
        if isinstance(record, dict) and record.get("type") == "capture_end":
            if next(records, None) is not None:
                raise ValueError(f"{path}: extra data after capture end")
            return packet_count, record
        if not isinstance(record, dict) or record.get("type") != "mqtt_packet":
            raise ValueError(f"{path}: unexpected capture record")
        wearable = _worker_packet(record.get("payload"))
        received = record.get("received_at_unix_ms")
        if wearable is None or type(received) is not int or received <= 0:
            raise ValueError(f"{path}: invalid WORKER_A MQTT packet")
        packet_identity = (wearable["boot_id"], wearable["session_id"])
        if session is not None and packet_identity != session:
            raise ValueError(f"{path}: WORKER_A changed boot or session during capture")
        session = packet_identity
        packet_count += 1

        for sample in wearable["ble"]:
            short_id = sample.get("anchor_id") if isinstance(sample, dict) else None
            anchor = ANCHOR_NAMES.get(short_id) if isinstance(short_id, str) else None
            if anchor is None:
                continue
            rssi = sample.get("rssi_dbm")
            if (not valid_sample(sample) or type(rssi) is not int or not -128 <= rssi < 127
                    or sample["seq"] in seen or sample.get("unix_ms") is None
                    or abs(received - sample["unix_ms"]) > MAX_SAMPLE_TIME_OFFSET_MS):
                point.excluded_by_anchor[anchor] += 1
                continue
            seen.add(sample["seq"])
            point.rssi_by_anchor[anchor].append(rssi)
    return packet_count, None


def _point_summary(point, anchor, anchor_xyz, min_samples):
    samples = point.rssi_by_anchor[anchor]
    distance = math.dist(point.xyz_m, anchor_xyz) if anchor_xyz is not None else None
    reason = None
    if distance is None:
        reason = "Anchor coordinates or antenna height are unconfigured"
    elif not math.isfinite(distance) or distance <= 0:
        reason = "True slant distance must be finite and positive"
        distance = None if not math.isfinite(distance) else distance
    elif len(samples) < min_samples:
        reason = f"Insufficient samples: {len(samples)} of {min_samples} required"
    return {
        "point_id": point.point_id,
        "wearable_xyz_m": point.xyz_m,
        "true_distance_m": distance,
        "sample_count": len(samples),
        "excluded_sample_count": point.excluded_by_anchor[anchor],
        "median_rssi_dbm": statistics.median(samples) if samples else None,
        "rssi_stddev_db": statistics.stdev(samples) if len(samples) >= 2 else None,
        "eligible_for_fit": reason is None,
        "exclusion_reason": reason,
    }


def _anchor_fit(summaries, reference_distance, max_rmse, min_r_squared):
    eligible = [point for point in summaries if point["eligible_for_fit"]]
    report = {"points": summaries, "calibration_status": "unconfigured", "failure_reason": None, "fit": None}
    try:
        fit = fit_path_loss_model(
            [point["true_distance_m"] for point in eligible],
            [point["median_rssi_dbm"] for point in eligible],
            reference_distance_m=reference_distance,
        )
    except ValueError as error:
        report["failure_reason"] = str(error)
        return report

    report["fit"] = asdict(fit)
    if fit.rmse_db > max_rmse or fit.r_squared < min_r_squared:
        report["failure_reason"] = "Poor fit: RMSE exceeds its limit or R² is below its limit"
    else:
        report["calibration_status"] = "measured"
    return report


def fit_calibration(args):
    reference_distance = finite_number(args.reference_distance_m, "reference_distance_m")
    max_rmse = finite_number(args.max_rmse_db, "max_rmse_db")
    min_r_squared = finite_number(args.min_r_squared, "min_r_squared")
    if reference_distance <= 0 or max_rmse <= 0 or not 0 <= min_r_squared <= 1 or args.min_samples < 1:
        raise ValueError("Use positive reference distance, RMSE limit and sample count, and R² in [0, 1]")
    points = [read_calibration_point(path) for path in args.captures]
    if len({point.point_id for point in points}) != len(points):
        raise ValueError("Each stationary capture must have a unique calibration point ID")

    config = json.loads(args.anchor_config.read_text(encoding="utf-8"))
    if not isinstance(config, dict) or set(config) != set(ANCHOR_NAMES.values()):
        raise ValueError("Anchor configuration must contain the four registered anchor IDs")
    report = {
        "criteria": {
            "reference_distance_m": reference_distance,
            "min_samples_per_point": args.min_samples,
            "min_distinct_distances_per_anchor": 3,
            "max_rmse_db": max_rmse,
            "min_r_squared": min_r_squared,
        },
        "anchors": {},
    }
    for anchor, fields in config.items():
        if not isinstance(fields, dict):
            raise ValueError(f"{anchor} configuration must be an object")
        anchor_xyz = None if any(fields.get(key) is None for key in ("x_m", "y_m", "height_m")) else _xyz(fields)
        summaries = [_point_summary(point, anchor, anchor_xyz, args.min_samples) for point in points]
        anchor_report = _anchor_fit(summaries, reference_distance, max_rmse, min_r_squared)
        if anchor_xyz is None:
            anchor_report["failure_reason"] = "Anchor coordinates or antenna height are unconfigured"
        report["anchors"][anchor] = anchor_report

    print(json.dumps(report, indent=2, allow_nan=False))
    return 0 if all(item["calibration_status"] == "measured" for item in report["anchors"].values()) else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    capture = commands.add_parser("capture", help="Record one measured stationary point")
    capture.add_argument("--point-id", required=True)
    capture.add_argument("--x-m", type=float, required=True)
    capture.add_argument("--y-m", type=float, required=True)
    capture.add_argument("--height-m", type=float, required=True, help="Height of the wearable antenna above the floor")
    capture.add_argument("--duration-seconds", type=float, default=60)
    capture.add_argument("--mqtt-config-dir", type=Path, required=True)
    capture.add_argument("--output", type=Path, required=True, help="Path for a new labeled JSONL file")
    capture.set_defaults(action=capture_point)

    fit = commands.add_parser("fit", help="Summarize capture files and fit each anchor")
    fit.add_argument("captures", type=Path, nargs="+")
    fit.add_argument("--anchor-config", type=Path, default=DEFAULT_ANCHOR_CONFIG)
    fit.add_argument("--reference-distance-m", type=float, required=True)
    fit.add_argument("--min-samples", type=int, default=5)
    fit.add_argument("--max-rmse-db", type=float, default=4.0)
    fit.add_argument("--min-r-squared", type=float, default=0.80)
    fit.set_defaults(action=fit_calibration)
    args = parser.parse_args()
    try:
        return args.action(args)
    except (OSError, ValueError) as error:
        parser.exit(1, f"error: {error}\n")


if __name__ == "__main__":
    raise SystemExit(main())
