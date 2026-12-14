"""Load the frozen profile and provide causally available IMU windows to Model F."""

from collections import deque
from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path

from imu_calibration import GyroBias, ImuSample, ImuStream, imu_scale_from_configuration
from imu_motion import BinaryStationaryDetector, MotionConfig, load_candidate_bias
from motion_gated_positioning import FusionConfig, MotionGatedPositioner


ROOT = Path(__file__).resolve().parents[2]
FROZEN = ROOT / "reports/step-06-c/fusion-config.json"
BIAS = ROOT / "reports/step-06-b1/candidate-gyro-bias.json"
BINARY = ROOT / "reports/step-06-b2/binary-thresholds.json"


@dataclass(frozen=True)
class LiveFusionSettings:
    motion: MotionConfig
    fusion: FusionConfig
    bias: GyroBias
    processing_delay_ms: int
    ble_interval_ms: int

    @classmethod
    def load(cls, workspace_path, rssi_path, worker_id):
        try:
            frozen = json.loads(FROZEN.read_bytes())
            sources = (BIAS, BINARY, rssi_path, workspace_path)
            hashes = {str(path.relative_to(ROOT)): sha256(path.read_bytes()).hexdigest() for path in sources}
            binary = json.loads(BINARY.read_bytes())
            if (frozen["schema_version"] != 1 or frozen["status"] != "frozen_before_step_06_c_validation"
                    or frozen["input_hashes"] != hashes or binary["config"] != frozen["imu_config"]
                    or binary["evaluation_interval_ms"] != frozen["fusion_config"]["imu_interval_ms"]):
                raise ValueError("Model F inputs differ from the frozen STEP 06-C profile")
            motion = MotionConfig(**frozen["imu_config"])
            fusion = FusionConfig(**frozen["fusion_config"])
            delay, ble_interval = frozen["processing_delay_ms"], frozen["ble_interval_ms"]
            if (type(delay) is not int or delay < 0 or type(ble_interval) is not int or ble_interval <= 0
                    or ble_interval % fusion.imu_interval_ms):
                raise ValueError("Invalid frozen Model F cadence or processing delay")
        except (KeyError, TypeError) as error:
            raise ValueError("Incomplete frozen Model F configuration") from error
        return cls(motion, fusion, load_candidate_bias(BIAS, worker_id=worker_id), delay, ble_interval)


class LiveSensorFusion:
    def __init__(self, settings, bounds):
        self.settings = settings
        self.gate = MotionGatedPositioner(settings.fusion, bounds)
        self.detector = None
        self.pending = deque()
        self.last_seq = None
        self.last_imu_ms = None
        self.accepted_imu_count = 0

    def _reset_imu(self, stream):
        self.detector = BinaryStationaryDetector(ImuStream(*stream), self.settings.bias, self.settings.motion)
        self.pending.clear()
        self.last_seq = self.last_imu_ms = None

    def accept_imu(self, stream, samples, configuration, offset, received_at, clock_tolerance_ms):
        if not samples:
            return
        if self.detector is None:
            self._reset_imu(stream)
        try:
            scale = imu_scale_from_configuration(configuration)
            if scale != self.settings.bias.scale:
                raise ValueError("IMU range differs from the frozen bias")
            batch = [ImuSample(self.detector.stream, sample["seq"], sample["monotonic_ms"], sample["unix_ms"],
                               sample["accel_counts"], sample["gyro_counts"], scale=scale) for sample in samples]
            if any(sample.unix_ms is None or sample.unix_ms - sample.monotonic_ms != offset
                   or sample.unix_ms > received_at + clock_tolerance_ms for sample in batch):
                raise ValueError("IMU acquisition clock does not match the stream")
        except (TypeError, ValueError):
            self._reset_imu(stream)
            return
        # Only retain history that can still reach a delayed IMU window.
        cutoff = (received_at - self.settings.processing_delay_ms - self.settings.motion.window_ms
                  - self.settings.fusion.imu_interval_ms)
        for sample in batch:
            if ((self.last_seq is not None and sample.seq <= self.last_seq)
                    or (self.last_imu_ms is not None and sample.monotonic_ms <= self.last_imu_ms)
                    or sample.unix_ms <= cutoff):
                continue
            self.last_seq, self.last_imu_ms = sample.seq, sample.monotonic_ms
            self.pending.append(sample)
            self.accepted_imu_count += 1
        while self.pending and self.pending[0].unix_ms <= cutoff:
            self.pending.popleft()

    def imu_at(self, stream, reference_ms, offset):
        if self.detector is None:
            self._reset_imu(stream)
        if reference_ms < offset:
            return None
        while self.pending and self.pending[0].unix_ms <= reference_ms:
            self.detector.observe(self.pending.popleft())
        return self.detector.evaluate(reference_ms - offset)
