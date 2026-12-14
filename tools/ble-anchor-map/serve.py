"""Serve the Digital Twin site with live macOS BLE and wearable MQTT observations."""

import argparse
from collections import deque
from hashlib import sha256
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import plistlib
import select
import subprocess
import sys
import tempfile
from threading import Event, Lock, Thread
import time
from urllib.parse import urlsplit

from live_positions import MODEL_F, POSITIONING_MODELS, LivePositions
from wearable_mqtt import WearableObservations, start_receiver


HERE = Path(__file__).resolve().parent
DIST = HERE.parents[1] / "dist"
ANCHORS = tuple(f"DT_ANCHOR_{index:02}" for index in range(1, 5))
HISTORY_MS = 60_000
APP_INFO = {
    "CFBundleIdentifier": "org.digitwin.anchor-datamap",
    "CFBundleName": "Digital Twin BLE Map",
    "CFBundleExecutable": "scanner",
    "CFBundlePackageType": "APPL",
    "CFBundleVersion": "1",
    "LSUIElement": True,
    "NSBluetoothAlwaysUsageDescription": "Receives BLE advertisements from the four Digital Twin anchors for the local data map.",
}


def local_scanner_app():
    source = HERE / "scanner.swift"
    plist = plistlib.dumps(APP_INFO)
    version = sha256(source.read_bytes() + plist).hexdigest()[:12]
    cache = Path(tempfile.gettempdir()) / f"digitwin-ble-map-{os.getuid()}"
    cache.mkdir(mode=0o700, exist_ok=True)
    app = cache / f"{version}.app"
    if not app.exists():
        with tempfile.TemporaryDirectory(dir=cache) as build:
            temporary = Path(build) / app.name
            contents = temporary / "Contents"
            executable = contents / "MacOS" / "scanner"
            executable.parent.mkdir(parents=True)
            (contents / "Info.plist").write_bytes(plist)
            subprocess.run(
                ["xcrun", "swiftc", "-module-cache-path", str(cache / "modules"), "-framework", "CoreBluetooth", "-o", str(executable), str(source)],
                check=True,
            )
            subprocess.run(["codesign", "--force", "--sign", "-", str(temporary)], check=True)
            try:
                temporary.rename(app)
            except OSError:
                if not app.exists():
                    raise
    return app


class Observations:
    def __init__(self):
        self.lock = Lock()
        self.state = "starting"
        self.count = 0
        self.latest = {name: {"name": name, "count": 0, "last": None} for name in ANCHORS}
        self.recent = deque(maxlen=800)

    def accept(self, event):
        with self.lock:
            if event["type"] == "state":
                self.state = event["state"]
            elif event["type"] == "advertisement" and event["name"] in self.latest:
                self.count += 1
                reading = {
                    "number": self.count,
                    "name": event["name"],
                    "receivedAt": event["receivedAt"],
                    "rssi": event.get("rssi"),
                    "connectable": event.get("connectable"),
                }
                anchor = self.latest[reading["name"]]
                anchor["count"] += 1
                anchor["last"] = reading
                self.recent.append(reading)

    def snapshot(self):
        with self.lock:
            now = time.time_ns() // 1_000_000
            return {
                "now": now,
                "state": self.state,
                "count": self.count,
                "anchors": [value.copy() for value in self.latest.values()],
                "recent": [event for event in self.recent if event["receivedAt"] >= now - HISTORY_MS],
            }


def read_scanner(pipe, launch, observations):
    pending = b""
    try:
        while True:
            ready, _, _ = select.select([pipe], [], [], 0.25)
            if ready:
                pending += os.read(pipe, 65_536)
                lines = pending.split(b"\n")
                pending = lines.pop()
                for line in lines:
                    observations.accept(json.loads(line))
            if launch.poll() is not None:
                break
    except (OSError, ValueError, KeyError):
        observations.accept({"type": "state", "state": "error"})
    else:
        observations.accept({"type": "state", "state": "stopped" if launch.returncode == 0 else "error"})


class MapRequest(SimpleHTTPRequestHandler):
    def __init__(self, *args):
        super().__init__(*args, directory=str(DIST))

    def do_GET(self):
        path = urlsplit(self.path).path
        if path == "/api/state":
            snapshot = self.server.observations.snapshot()
        elif path == "/api/wearables":
            snapshot = self.server.wearables.snapshot()
        elif path == "/api/positions":
            snapshot = self.server.positions.snapshot()
        else:
            super().do_GET()
            return
        body = json.dumps(snapshot, separators=(",", ":")).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=0, help="Local port (default: pick an available port)")
    parser.add_argument("--mqtt-config-dir", type=Path, help="Directory containing the existing MQTT configuration and CA")
    parser.add_argument("--positioning-model", choices=POSITIONING_MODELS, default=MODEL_F,
                        help="Model to display (default: experimental model_f)")
    args = parser.parse_args()
    if sys.platform != "darwin":
        parser.error("The live BLE scanner requires macOS.")
    if not (DIST / "index.html").is_file():
        parser.error("Build the project first with npm run build, or run npm run start:ble.")
    try:
        positions = LivePositions.from_preliminary_profile(selected_model=args.positioning_model)
    except (OSError, ValueError) as error:
        parser.error(f"Invalid positioning configuration: {error}")
    observations = Observations()
    try:
        server = ThreadingHTTPServer(("127.0.0.1", args.port), MapRequest)
    except OSError as error:
        parser.error(str(error))

    with server, tempfile.TemporaryDirectory(prefix="digitwin-ble-stream-") as directory:
        server.observations = observations
        server.positions = positions
        server.wearables = WearableObservations(on_sensor_batch=server.positions.accept_sensor_batch)
        app = local_scanner_app()
        stream = Path(directory) / "events"
        os.mkfifo(stream, 0o600)
        pipe = os.open(stream, os.O_RDWR | os.O_NONBLOCK)
        receiver = None
        stop_positions = Event()
        position_evaluator = Thread(target=server.positions.run, args=(stop_positions,), daemon=True)
        position_evaluator.start()
        print(f"Digital Twin: http://127.0.0.1:{server.server_port}/", flush=True)
        try:
            if args.mqtt_config_dir is not None:
                try:
                    receiver = start_receiver(args.mqtt_config_dir, server.wearables)
                except ImportError:
                    server.wearables.set_state("error")
                    print("MQTT receiver requires paho-mqtt 2.x.", file=sys.stderr)
                except (KeyError, OSError, SyntaxError, TypeError, ValueError):
                    server.wearables.set_state("error")
                    print("Check the MQTT config directory, credential fields and TLS CA file.", file=sys.stderr)
            with subprocess.Popen(["open", "-n", "-W", "-a", str(app), "--args", str(stream), str(os.getpid())]) as launch:
                reader = Thread(target=read_scanner, args=(pipe, launch, observations), daemon=True)
                reader.start()
                try:
                    server.serve_forever()
                except KeyboardInterrupt:
                    pass
                finally:
                    stream.with_suffix(".stop").touch()
                    reader.join(timeout=2)
                    if launch.poll() is None:
                        launch.terminate()
        finally:
            stop_positions.set()
            position_evaluator.join()
            if receiver is not None:
                receiver.disconnect()
                receiver.loop_stop()
            os.close(pipe)


if __name__ == "__main__":
    main()
