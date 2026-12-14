"""Read uncalibrated acceleration, angular velocity, and die temperature."""

import struct
import time
from machine import I2C, Pin


MPU6050_ID = 0x68
BENCH_IMU_ID = 0x72

ACCEL_RANGES = {2: (0x00, 16384), 4: (0x08, 8192), 8: (0x10, 4096), 16: (0x18, 2048)}
GYRO_RANGES = {250: (0x00, 131), 500: (0x08, 65.5), 1000: (0x10, 32.8), 2000: (0x18, 16.4)}


class MPU6050:
    def __init__(self, bus=None, address=0x68, expected_id=MPU6050_ID):
        if expected_id not in (MPU6050_ID, BENCH_IMU_ID):
            raise ValueError("Unsupported IMU profile: 0x%02x" % expected_id)
        self.bus = bus if bus is not None else I2C(0, sda=Pin(9), scl=Pin(8), freq=100000)
        self.address = address
        self.configured = False
        self.device_id = self.bus.readfrom_mem(address, 0x75, 1)[0]
        if self.device_id != expected_id:
            raise ValueError("IMU identity 0x%02x does not match configured 0x%02x." % (self.device_id, expected_id))

    def configure(self):
        self.configured = False
        try:
            import wearable_config
        except ImportError:
            wearable_config = None
        accel_range = getattr(wearable_config, "IMU_ACCEL_RANGE_G", 2)
        gyro_range = getattr(wearable_config, "IMU_GYRO_RANGE_DPS", 250)
        if accel_range not in ACCEL_RANGES or gyro_range not in GYRO_RANGES:
            raise ValueError("Unsupported IMU measurement range")
        accel_config, self.accel_sensitivity = ACCEL_RANGES[accel_range]
        gyro_config, self.gyro_sensitivity = GYRO_RANGES[gyro_range]
        settings = (
            (0x6B, 0x01),  # Clear sleep. Use the X-axis gyroscope clock.
            (0x6C, 0x00),  # Enable all sensor axes.
            (0x1A, 0x03),  # Select digital low-pass filter setting 3.
            (0x19, 0x09),  # Set a 100 Hz sample rate with the filter enabled.
            (0x1B, gyro_config),
            (0x1C, accel_config),
        )
        for register, value in settings:
            self.bus.writeto_mem(self.address, register, bytes((value,)))
        time.sleep_ms(100)
        for register, value in settings:
            if self.bus.readfrom_mem(self.address, register, 1)[0] != value:
                raise RuntimeError("The sensor configuration did not pass readback.")
        self.range_metadata = {"accel_config": accel_config, "gyro_config": gyro_config,
                               "accel_full_scale_g": accel_range, "gyro_full_scale_dps": gyro_range,
                               "accel_counts_per_g": self.accel_sensitivity, "gyro_counts_per_dps": self.gyro_sensitivity}
        self.configured = True
        return {"address": hex(self.address), "sda_gpio": 9, "scl_gpio": 8,
                "sample_rate_hz": 100, "accel_range_g": accel_range, "gyro_range_dps": gyro_range,
                "sleep_enabled": False, "calibrated": False}

    def read(self, include_counts=False):
        if not self.configured:
            raise RuntimeError("Configure the sensor before reading samples.")
        payload = self.bus.readfrom_mem(self.address, 0x3B, 14)
        ax, ay, az, temperature, gx, gy, gz = struct.unpack(">hhhhhhh", payload)
        sample = {
            "accel_g": [round(value / self.accel_sensitivity, 4) for value in (ax, ay, az)],
            "gyro_dps": [round(value / self.gyro_sensitivity, 4) for value in (gx, gy, gz)],
            "temperature_c": round(temperature / 340.0 + 36.53, 2),
            "imu_configuration": self.range_metadata,
        }
        if include_counts:
            sample["raw_counts"] = ([ax, ay, az], [gx, gy, gz], temperature)
        return sample
