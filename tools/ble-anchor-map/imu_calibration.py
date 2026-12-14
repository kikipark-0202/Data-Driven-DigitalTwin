"""Convert the verified WORKER_A MPU6050 profile and fit an offline zero-rate bias."""

from dataclasses import dataclass
from math import isfinite
from numbers import Real
from statistics import mean
from typing import Iterable


ACCEL_COUNTS_PER_G = 16_384
GYRO_COUNTS_PER_DPS = 131
TEMPERATURE_COUNTS_PER_C = 340
TEMPERATURE_OFFSET_C = 36.53
MIN_STATIONARY_SAMPLES = 100
ACCEL_SCALES = {0x00: (2, ACCEL_COUNTS_PER_G), 0x08: (4, 8192), 0x10: (8, 4096), 0x18: (16, 2048)}
GYRO_SCALES = {0x00: (250, GYRO_COUNTS_PER_DPS), 0x08: (500, 65.5), 0x10: (1000, 32.8), 0x18: (2000, 16.4)}

Counts = tuple[int, int, int]
Vector = tuple[float, float, float]


def _is_int16(value):
    return type(value) is int and -32_768 <= value <= 32_767


@dataclass(frozen=True)
class ImuScale:
    accel_config: int = 0
    gyro_config: int = 0

    def __post_init__(self):
        if (type(self.accel_config) is not int or self.accel_config not in ACCEL_SCALES
                or type(self.gyro_config) is not int or self.gyro_config not in GYRO_SCALES):
            raise ValueError("Unsupported MPU6050 range register configuration")

    @property
    def accel_counts_per_g(self):
        return ACCEL_SCALES[self.accel_config][1]

    @property
    def gyro_counts_per_dps(self):
        return GYRO_SCALES[self.gyro_config][1]

    def metadata(self):
        return {"accel_config": self.accel_config, "gyro_config": self.gyro_config,
                "accel_full_scale_g": ACCEL_SCALES[self.accel_config][0],
                "gyro_full_scale_dps": GYRO_SCALES[self.gyro_config][0],
                "accel_counts_per_g": self.accel_counts_per_g, "gyro_counts_per_dps": self.gyro_counts_per_dps}


LEGACY_IMU_SCALE = ImuScale()


def imu_scale_from_configuration(configuration):
    """Use legacy ±2 g / ±250 dps only when a recording has no range metadata."""
    if configuration is None:
        return LEGACY_IMU_SCALE
    if not isinstance(configuration, dict):
        raise ValueError("Invalid IMU range metadata")
    accel = configuration.get("accel_config", 0)
    gyro = configuration.get("gyro_config", 0)
    scale = ImuScale(int(accel, 16) if isinstance(accel, str) else accel,
                     int(gyro, 16) if isinstance(gyro, str) else gyro)
    if any(key in configuration and configuration[key] != value for key, value in scale.metadata().items()
           if not key.endswith("_config")):
        raise ValueError("IMU range metadata disagrees with the MPU6050 register settings")
    return scale


@dataclass(frozen=True)
class ImuStream:
    worker_id: str
    boot_id: str
    session_id: str

    def __post_init__(self):
        if not all(isinstance(value, str) and value.strip()
                   for value in (self.worker_id, self.boot_id, self.session_id)):
            raise ValueError("Worker, boot and session IDs are required")


@dataclass(frozen=True)
class ImuSample:
    stream: ImuStream
    seq: int
    monotonic_ms: int
    unix_ms: int | None
    accel_counts: Counts
    gyro_counts: Counts
    temperature_counts: int | None = None
    scale: ImuScale = LEGACY_IMU_SCALE

    def __post_init__(self):
        if not isinstance(self.stream, ImuStream) or not isinstance(self.scale, ImuScale):
            raise ValueError("An IMU stream is required")
        if any(type(value) is not int or value < 0 for value in (self.seq, self.monotonic_ms)):
            raise ValueError("Sequence and monotonic timestamp must be nonnegative integers")
        if self.unix_ms is not None and (type(self.unix_ms) is not int or self.unix_ms <= 0):
            raise ValueError("Unix timestamp must be positive integer milliseconds or None")
        for name in ("accel_counts", "gyro_counts"):
            values = getattr(self, name)
            if not isinstance(values, (list, tuple)) or len(values) != 3 or not all(map(_is_int16, values)):
                raise ValueError(f"{name} must contain three signed 16-bit counts in XYZ order")
            object.__setattr__(self, name, tuple(values))
        if self.temperature_counts is not None and not _is_int16(self.temperature_counts):
            raise ValueError("Temperature must be a signed 16-bit count or None")


@dataclass(frozen=True)
class GyroBias:
    source_stream: ImuStream
    sample_count: int
    counts: Vector
    scale: ImuScale = LEGACY_IMU_SCALE

    def __post_init__(self):
        if not isinstance(self.source_stream, ImuStream) or not isinstance(self.scale, ImuScale):
            raise ValueError("A calibration source stream is required")
        if type(self.sample_count) is not int or self.sample_count < MIN_STATIONARY_SAMPLES:
            raise ValueError(f"At least {MIN_STATIONARY_SAMPLES} stationary samples are required")
        if (not isinstance(self.counts, (list, tuple)) or len(self.counts) != 3
                or any(isinstance(value, bool) or not isinstance(value, Real) or not -32_768 < value < 32_767
                       or not isfinite(value) for value in self.counts)):
            raise ValueError("Gyroscope bias must contain three finite unsaturated count values")
        object.__setattr__(self, "counts", tuple(float(value) for value in self.counts))

    @property
    def dps(self) -> Vector:
        return tuple(value / self.scale.gyro_counts_per_dps for value in self.counts)


@dataclass(frozen=True)
class ImuMeasurement:
    raw: ImuSample
    accel_g: Vector
    gyro_dps: Vector
    temperature_c: float | None
    gyro_bias: GyroBias | None


def fit_gyro_bias(stationary_samples: Iterable[ImuSample]) -> GyroBias:
    """Average operator-confirmed stationary samples from one worker, boot and session.

    Pass raw samples in acquisition order. This function does not classify motion.
    """
    samples = tuple(stationary_samples)
    if len(samples) < MIN_STATIONARY_SAMPLES:
        raise ValueError(f"At least {MIN_STATIONARY_SAMPLES} stationary samples are required")
    if not all(isinstance(sample, ImuSample) for sample in samples):
        raise ValueError("Calibration requires raw IMU samples")

    stream = samples[0].stream
    if any(sample.stream != stream for sample in samples):
        raise ValueError("Calibration samples must share one worker, boot and session")
    scale = samples[0].scale
    if any(sample.scale != scale for sample in samples):
        raise ValueError("Calibration samples must share one IMU measurement range")
    if any(right.seq <= left.seq or right.monotonic_ms <= left.monotonic_ms
           for left, right in zip(samples, samples[1:])):
        raise ValueError("Calibration samples must have strictly increasing sequences and acquisition times")
    if any(value in (-32_768, 32_767) for sample in samples for value in sample.gyro_counts):
        raise ValueError("Calibration contains saturated gyroscope samples")

    return GyroBias(stream, len(samples), tuple(mean(axis) for axis in zip(*(s.gyro_counts for s in samples))), scale)


def convert_sample(raw: ImuSample, bias: GyroBias | None = None) -> ImuMeasurement:
    """Convert raw MPU6050 counts and optionally remove one worker-specific gyro bias.

    The raw sample and its acquisition metadata are preserved. A bias may be
    evaluated on another stream from the same worker without changing its provenance.
    """
    if not isinstance(raw, ImuSample):
        raise ValueError("Conversion requires an original raw IMU sample")
    if bias is not None and bias.source_stream.worker_id != raw.stream.worker_id:
        raise ValueError("Gyroscope bias belongs to a different worker")
    if bias is not None and bias.scale.gyro_config != raw.scale.gyro_config:
        raise ValueError("Gyroscope bias belongs to a different measurement range")
    offsets = bias.counts if bias is not None else (0, 0, 0)
    temperature = raw.temperature_counts
    return ImuMeasurement(
        raw=raw,
        accel_g=tuple(value / raw.scale.accel_counts_per_g for value in raw.accel_counts),
        gyro_dps=tuple((value - offset) / raw.scale.gyro_counts_per_dps for value, offset in zip(raw.gyro_counts, offsets)),
        temperature_c=temperature / TEMPERATURE_COUNTS_PER_C + TEMPERATURE_OFFSET_C if temperature is not None else None,
        gyro_bias=bias,
    )
