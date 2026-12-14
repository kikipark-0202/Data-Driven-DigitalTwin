"""Record one walking trial with raw MQTT and independent observer or video markers."""

import argparse
from collections import Counter
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
from queue import Empty
from secrets import token_urlsafe
import time
from urllib.error import URLError
from urllib.request import urlopen

from calibrate_rssi import CalibrationReceiver, WORKER_ID, _write_line
from wearable_mqtt import start_receiver, unix_ms


SECOND_MS = 1000
REST_MS = 10 * SECOND_MS
TAIL_MS = 2 * SECOND_MS
VIDEO_TRIAL_MS = 50 * SECOND_MS
OBSERVER_TIMEOUT_MS = 120 * SECOND_MS
ROOT = Path(__file__).resolve().parents[2]


PAGE = """<!doctype html><html lang="ko"><meta charset="utf-8">
<title>WORKER_A 보행 기록</title>
<style>
body{font:1.15rem system-ui;max-width:43rem;margin:4rem auto;padding:0 1.25rem}
button{font:inherit;padding:.6rem .9rem;margin:.25rem}
output{display:block;margin:1.5rem 0;font-size:1.35rem}
</style>
<h1>WORKER_A 보행 기록</h1><p id="trial"></p>
<button data-mark="start">기록 시작</button>
<button data-mark="rest_reset">정지 10초 다시 세기</button>
<button data-mark="onset">첫발 시작</button>
<button data-mark="stop">마지막 발 정지</button>
<output id="message" aria-live="polite"></output>
<script>
let cueUntil = 0;
const buttons = [...document.querySelectorAll('button')];
const message = document.querySelector('#message');
async function refresh() {
  try {
    const s = await (await fetch('state', {cache: 'no-store'})).json();
    document.querySelector('#trial').textContent = s.trial + ' · ' + s.route;
    if (Date.now() >= cueUntil) message.textContent = s.message;
    for (const button of buttons) button.disabled = !s.available.includes(button.dataset.mark);
    if (s.finished) clearInterval(timer);
  } catch {}
}
for (const button of buttons) button.onclick = async () => {
  const mark = button.dataset.mark;
  const clickedAt = Date.now();
  button.disabled = true;
  const reply = await fetch(mark, {method: 'POST', body: JSON.stringify({browser_unix_ms: clickedAt})});
  const s = await reply.json();
  if (reply.ok && mark === 'start' && s.video) {
    requestAnimationFrame(() => {
      const flashAt = Date.now();
      cueUntil = flashAt + 600;
      document.body.style.background = '#ffe245';
      message.textContent = '영상 동기화 신호';
      fetch('cue', {method: 'POST', body: JSON.stringify({browser_unix_ms: flashAt})});
      setTimeout(() => { document.body.style.background = ''; refresh(); }, 600);
    });
  } else {
    message.textContent = s.message;
  }
  await refresh();
};
const timer = setInterval(refresh, 200);
refresh();
</script></html>"""


class Capture:
    def __init__(self, args, path):
        self.args = args
        self.path = path
        self.video = args.annotation_method == "video"
        self.route = ((1, 1), (7, 1)) if int(args.trial[-2:]) % 2 else ((7, 1), (1, 1))
        self.file = None
        self.marks = {}
        self.counts = Counter()
        self.streams = set()
        self.last_evaluation = None
        self.next_position_poll_ms = 0
        self.finished_ms = None
        self.finish_reason = None

    def elapsed_ms(self, mark, now=None):
        return (time.monotonic_ns() // 1_000_000 if now is None else now) - self.marks[mark]["host_monotonic_ms"]

    def status(self):
        enabled = []
        if self.finished_ms is not None:
            message = "기록 완료" if self.finish_reason == "complete" else "센서 기록 완료 · 영상에서 실제 시작/정지 시각 확인 필요" if self.finish_reason == "awaiting_video_labels" else "기록 종료 · 시작 또는 정지 표식 확인 필요"
        elif "start" not in self.marks:
            message = "착용과 위치 조정을 마치고 출발 위치에서 완전히 멈춘 뒤 기록을 시작하세요."
            enabled.append("start")
        elif "stop" in self.marks:
            message = "도착 위치에서 정지를 유지하세요."
        elif "onset" in self.marks:
            message = "걷는 중입니다. 도착해서 마지막 발이 멈추면 정지 버튼을 누르세요."
            enabled.append("stop")
        else:
            if not self.video:
                enabled.append("rest_reset")
            rest_mark = "rest_reset" if "rest_reset" in self.marks else "start"
            remaining = REST_MS - self.elapsed_ms(rest_mark)
            if remaining > 0:
                message = f"출발 전 정지 · {(remaining + 999) // 1000}초 남음"
            else:
                message = "자연스럽게 걸으세요. 도착 후 10초 이상 정지하세요."
                if not self.video:
                    enabled.append("onset")
        trial_label = self.args.trial if self.args.attempt == 1 else f"{self.args.trial} · 재측정 {self.args.attempt}"
        return {"trial": trial_label, "route": f"{self.route[0]} → {self.route[1]} m",
                "message": message, "available": enabled, "video": self.video, "finished": self.finished_ms is not None}

    def add_mark(self, mark, browser_unix_ms):
        permitted = mark in self.status()["available"] or (
            mark == "cue" and self.video and "start" in self.marks and "cue" not in self.marks and self.finished_ms is None
        )
        if not permitted:
            raise ValueError("현재 단계에서는 이 표식을 기록할 수 없습니다.")
        event = {"type": "activity_marker", "marker": mark, "host_unix_ms": unix_ms(),
                 "host_monotonic_ms": time.monotonic_ns() // 1_000_000, "browser_unix_ms": browser_unix_ms}
        if mark == "start":
            self.file = self.path.open("x", encoding="utf-8", buffering=1)
            _write_line(self.file, {
                "type": "walking_trial", "schema_version": 1, "trial": self.args.trial, "attempt": self.args.attempt,
                "worker_id": WORKER_ID, "mounting": self.args.mounting, "start_xy_m": self.route[0],
                "end_xy_m": self.route[1], "purpose": "development" if int(self.args.trial[-2:]) < 5 else "evaluation",
                "annotation_method": self.args.annotation_method, "required_rest_ms": REST_MS,
                "ground_truth_for_scoring_only": True,
            })
            print(f"Recording {self.args.trial} to {self.path}", flush=True)
        self.marks[mark] = event
        _write_line(self.file, event)

    def collect(self, receiver):
        if self.file is None or self.finished_ms is not None:
            while not receiver.packets.empty():
                receiver.packets.get_nowait()
            return
        while True:
            try:
                arrived, row = receiver.packets.get_nowait()
            except Empty:
                break
            if int(arrived * 1000) < self.marks["start"]["host_monotonic_ms"]:
                continue
            wearable = row["payload"]["wearable"]
            self.streams.add((wearable["boot_id"], wearable["session_id"]))
            self.counts["mqtt_packets"] += 1
            self.counts["ble_samples"] += len(wearable["ble"])
            self.counts["imu_samples"] += len(wearable["imu"])
            self.counts["unsynced_packets"] += wearable["status"].get("clock_synced") is not True
            _write_line(self.file, {**row, "received_at_host_monotonic_ms": int(arrived * 1000)})

        now = time.monotonic_ns() // 1_000_000
        if now >= self.next_position_poll_ms:
            self.next_position_poll_ms = now + 200
            try:
                with urlopen(self.args.positions_url, timeout=0.35) as response:
                    snapshot = json.load(response)
                attempt = snapshot["latest_attempt"]
                stamp = attempt["evaluation_timestamp"]
                if attempt["worker_id"] == WORKER_ID and stamp != self.last_evaluation:
                    self.last_evaluation = stamp
                    self.counts["position_attempts"] += 1
                    _write_line(self.file, {"type": "position_attempt", "received_at_unix_ms": unix_ms(),
                                            "response": snapshot})
            except (OSError, URLError, ValueError, KeyError):
                self.counts["position_poll_failures"] += 1

        if "stop" in self.marks and self.elapsed_ms("stop") >= REST_MS + TAIL_MS:
            self.finish("complete")
        elif self.video and self.elapsed_ms("start") >= VIDEO_TRIAL_MS:
            self.finish("awaiting_video_labels")
        elif self.elapsed_ms("start") >= OBSERVER_TIMEOUT_MS:
            self.finish("incomplete_annotations")

    def finish(self, reason):
        self.finish_reason = reason
        self.finished_ms = time.monotonic_ns() // 1_000_000
        intervals = None
        if reason == "complete":
            onset = self.marks["onset"]["host_unix_ms"]
            stop = self.marks["stop"]["host_unix_ms"]
            intervals = [{"state": state, "start_unix_ms": start, "end_unix_ms_exclusive": end}
                         for state, start, end in (("STATIONARY", onset - REST_MS, onset), ("WALKING", onset, stop),
                                                   ("STATIONARY", stop, stop + REST_MS))]
        _write_line(self.file, {"type": "capture_end", "reason": reason, "ended_unix_ms": unix_ms(),
                                "ground_truth_intervals": intervals, "streams": sorted(self.streams), **self.counts})
        self.file.close()
        print(f"{self.args.trial}: {reason}; {dict(self.counts)}", flush=True)


def serve_annotation_page(capture, receiver):
    prefix = f"/{token_urlsafe(12)}/"

    class Handler(BaseHTTPRequestHandler):
        def send_body(self, status, body, content_type):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def send_json(self, status, payload):
            self.send_body(status, json.dumps(payload).encode(), "application/json")

        def do_GET(self):
            if self.path == prefix:
                self.send_body(200, PAGE.encode(), "text/html; charset=utf-8")
            elif self.path == prefix + "state":
                self.send_json(200, capture.status())
            else:
                self.send_error(404)

        def do_POST(self):
            if not self.path.startswith(prefix):
                self.send_error(404)
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length < 128:
                    raise ValueError("시각 표식 형식이 올바르지 않습니다.")
                event = json.loads(self.rfile.read(length))
                stamp = event["browser_unix_ms"]
                if type(stamp) is not int:
                    raise ValueError("시각 표식 형식이 올바르지 않습니다.")
                capture.add_mark(self.path[len(prefix):], stamp)
            except (ValueError, KeyError, TypeError, FileExistsError) as error:
                self.send_json(409, {"message": str(error)})
            else:
                self.send_json(200, capture.status())

        def log_message(self, format, *args):
            pass

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        server.timeout = 0.05
        print(f"Annotation page: http://127.0.0.1:{server.server_port}{prefix}", flush=True)
        while capture.finished_ms is None or time.monotonic_ns() // 1_000_000 - capture.finished_ms < 3000:
            server.handle_request()
            capture.collect(receiver)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trial", choices=[f"W{i:02}" for i in range(1, 7)], required=True)
    parser.add_argument("--attempt", type=int, default=1, help="Record later attempts in separate files")
    parser.add_argument("--mounting", required=True, help="Confirmed placement, attachment and USB orientation")
    parser.add_argument("--annotation-method", choices=("observer", "video"), required=True)
    parser.add_argument("--mqtt-config-dir", type=Path, required=True)
    parser.add_argument("--positions-url", default="http://127.0.0.1:50781/api/positions")
    args = parser.parse_args()
    if args.attempt < 1:
        parser.error("--attempt must be positive")
    dated = datetime.now().astimezone().strftime("%Y%m%dT%H%M%S%z")
    attempt_tag = "" if args.attempt == 1 else f"R{args.attempt:02}-"
    capture = Capture(args, ROOT / "captures" / f"step-06-b-{args.trial}-{attempt_tag}{dated}.jsonl")
    receiver = CalibrationReceiver()
    client = start_receiver(args.mqtt_config_dir, receiver)
    try:
        receiver.packets.get(timeout=15)
        serve_annotation_page(capture, receiver)
    except Empty:
        raise SystemExit(f"No live {WORKER_ID} MQTT data within 15 seconds") from None
    finally:
        if capture.file is not None and not capture.file.closed:
            capture.finish("interrupted")
        client.disconnect()
        client.loop_stop()


if __name__ == "__main__":
    main()
