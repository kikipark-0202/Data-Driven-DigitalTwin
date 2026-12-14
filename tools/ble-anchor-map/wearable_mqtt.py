"""Subscribe to wearable packets and expose the latest observations per worker."""

import ast
from collections import deque
import json
from threading import Lock
import time

from imu_calibration import imu_scale_from_configuration


WORKERS = ("WORKER_A", "WORKER_B", "WORKER_C")
ANCHOR_IDS = ("01", "02", "03", "04")


def unix_ms():
    return time.time_ns() // 1_000_000


def valid_sample(sample):
    if not isinstance(sample, dict):
        return False
    sequence = sample.get("seq")
    elapsed = sample.get("monotonic_ms")
    acquired = sample.get("unix_ms")
    return (type(sequence) is int and sequence >= 0 and type(elapsed) is int and elapsed >= 0
            and (acquired is None or type(acquired) is int and 0 < acquired < 8_640_000_000_000_000))


def valid_vector(vector):
    return (isinstance(vector, list) and len(vector) == 3
            and all(type(axis) is int and -32768 <= axis <= 32767 for axis in vector))


class WearableObservations:
    def __init__(self, on_ble_batch=None, *, on_sensor_batch=None):
        self.lock = Lock()
        self.state = "unconfigured"
        self.latest = {}
        self.previous_boots = {worker: deque(maxlen=16) for worker in WORKERS}
        self.previous_sessions = {worker: deque(maxlen=16) for worker in WORKERS}
        self.on_ble_batch = on_ble_batch
        self.on_sensor_batch = on_sensor_batch

    def set_state(self, state):
        with self.lock:
            self.state = state

    def accept(self, payload, received_at):
        wearable = payload.get("wearable") if isinstance(payload, dict) else None
        if not isinstance(wearable, dict) or wearable.get("schema_version") != 1:
            return
        worker = wearable.get("worker_id")
        session = wearable.get("session_id")
        boot = wearable.get("boot_id")
        sequence = payload.get("seq")
        imu_batch = wearable.get("imu")
        ble_batch = wearable.get("ble")
        if (worker not in WORKERS or not isinstance(session, str) or not session
                or not isinstance(boot, str) or not boot or type(sequence) is not int or sequence < 0
                or not isinstance(imu_batch, list) or not isinstance(ble_batch, list)):
            return

        with self.lock:
            previous = self.latest.get(worker)
            if boot in self.previous_boots[worker] or (boot, session) in self.previous_sessions[worker]:
                return
            if previous and boot != previous["bootId"]:
                self.previous_boots[worker].append(previous["bootId"])
                previous = None
            if previous and session != previous["sessionId"]:
                self.previous_sessions[worker].append((boot, previous["sessionId"]))
                previous = None
            if previous and sequence <= previous["sequence"]:
                return

            accepted_ble = [
                sample for sample in ble_batch
                if valid_sample(sample) and sample.get("anchor_id") in ANCHOR_IDS
                and type(sample.get("rssi_dbm")) is int and -128 <= sample["rssi_dbm"] < 127
            ]
            status = wearable.get("status")
            status = status if isinstance(status, dict) else {}
            accepted_imu = [
                sample for sample in imu_batch
                if valid_sample(sample) and valid_vector(sample.get("accel_counts"))
                and valid_vector(sample.get("gyro_counts"))
            ]
            configuration = payload.get("imu_configuration")
            if self.on_ble_batch is not None:
                self.on_ble_batch(worker, boot, session, status, accepted_ble, received_at)
            if self.on_sensor_batch is not None:
                self.on_sensor_batch(worker, boot, session, status, accepted_ble, accepted_imu, configuration, received_at)

            imu = previous["imu"] if previous else None
            previous_imu = imu
            for sample in accepted_imu:
                if imu is None or sample["seq"] > imu["seq"]:
                    imu = {**sample, "receivedAt": received_at}
            if imu is not None and imu is not previous_imu and configuration is not None:
                try:
                    scale = imu_scale_from_configuration(configuration)
                except ValueError:
                    pass  # Keep the raw sample when the physical scale is unverified.
                else:
                    imu["imu_configuration"] = scale.metadata()
                    imu["accel_g"] = [value / scale.accel_counts_per_g for value in imu["accel_counts"]]
                    imu["gyro_dps"] = [value / scale.gyro_counts_per_dps for value in imu["gyro_counts"]]
            anchors = previous["anchors"].copy() if previous else {}
            for sample in accepted_ble:
                anchor = sample["anchor_id"]
                if anchor not in anchors or sample["seq"] > anchors[anchor]["seq"]:
                    anchors[anchor] = {**sample, "receivedAt": received_at}

            quality = wearable.get("quality")
            self.latest[worker] = {
                "workerId": worker, "sessionId": session, "bootId": boot,
                "sequence": sequence, "receivedAt": received_at, "imu": imu, "anchors": anchors,
                "status": status,
                "quality": quality if isinstance(quality, dict) else {},
            }

    def snapshot(self):
        with self.lock:
            return {"now": unix_ms(), "state": self.state, "workers": list(self.latest.values())}


def read_config(path, names):
    """Read the literal MQTT fields without running the MicroPython config."""
    settings = {}
    for statement in ast.parse(path.read_text(encoding="utf-8")).body:
        if isinstance(statement, ast.Assign):
            for target in statement.targets:
                if isinstance(target, ast.Name) and target.id in names:
                    settings[target.id] = ast.literal_eval(statement.value)
    return settings


def start_receiver(directory, observations):
    import paho.mqtt.client as mqtt
    from paho.mqtt.client import CallbackAPIVersion

    settings = read_config(directory / "mqtt_config.py", {"SERVER", "PORT", "TOPIC", "CA_FILE", "USERNAME", "PASSWORD"})
    local = directory / "mqtt_config_local.py"
    if local.is_file():
        settings.update(read_config(local, {"USERNAME", "PASSWORD"}))
    topic = settings["TOPIC"]
    if isinstance(topic, bytes):
        topic = topic.decode("utf-8")
    if not topic or any(wildcard in topic for wildcard in ("+", "#")):
        raise ValueError("A single telemetry topic is required")

    username = settings["USERNAME"]
    if isinstance(username, bytes):
        username = username.decode("utf-8")
    client = mqtt.Client(CallbackAPIVersion.VERSION2)
    client.username_pw_set(username, settings["PASSWORD"])
    client.tls_set(ca_certs=str(directory / settings["CA_FILE"]))

    def on_connect(client, userdata, flags, reason, properties):
        if reason.is_failure or client.subscribe(topic)[0] != mqtt.MQTT_ERR_SUCCESS:
            observations.set_state("error")

    def on_subscribe(client, userdata, mid, reasons, properties):
        observations.set_state("error" if not reasons or any(reason.is_failure for reason in reasons) else "connected")

    def on_message(client, userdata, message):
        if message.retain or message.topic != topic:
            return
        received_at = unix_ms()
        try:
            payload = json.loads(message.payload)
        except (ValueError, RecursionError):
            return
        observations.accept(payload, received_at)

    client.on_connect = on_connect
    client.on_subscribe = on_subscribe
    client.on_message = on_message
    client.on_disconnect = lambda *_: observations.set_state("connecting")
    client.on_connect_fail = lambda *_: observations.set_state("error")
    observations.set_state("connecting")
    client.connect_async(settings["SERVER"], settings["PORT"], keepalive=15)
    if client.loop_start() != mqtt.MQTT_ERR_SUCCESS:
        raise OSError("Could not start MQTT receiver")
    return client
