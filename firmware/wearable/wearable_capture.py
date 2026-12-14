"""Collect timestamped, uncalibrated sensor data for the existing MQTT stream."""

from array import array
import bluetooth
import time


ANCHOR_IDS = ("01", "02", "03", "04")
_NAME_PREFIX = b"DT_ANCHOR_0"
_SCAN_RESULT = 5
_SCAN_DONE = 6
_BLE_CAPACITY = 128
_IMU_CAPACITY = 80
_UNIX_OFFSET_MS = {1970: 0, 2000: 946684800000}


def anchor_index(data):
    """Return the index of a known anchor in a complete local-name AD field."""
    offset = 0
    while offset + 1 < len(data):
        length = data[offset]
        end = offset + length + 1
        if not length or end > len(data):
            break
        if data[offset + 1] == 0x09 and length == len(_NAME_PREFIX) + 2:
            name_offset = offset + 2
            if data[name_offset:end - 1] == _NAME_PREFIX:
                index = data[end - 1] - ord("1")
                if 0 <= index < len(ANCHOR_IDS):
                    return index
        offset = end
    return -1


class AcquisitionClock:
    def __init__(self):
        self._tick = time.ticks_ms()
        self._elapsed = 0
        self.utc_offset_ms = None

    def advance(self, tick):
        self._elapsed += time.ticks_diff(tick, self._tick)
        self._tick = tick
        return self._elapsed

    def elapsed_at(self, tick):
        return self._elapsed + time.ticks_diff(tick, self._tick)

    def mark_synchronized(self):
        epoch = _UNIX_OFFSET_MS[time.gmtime(0)[0]]
        unix_ms = epoch + time.time_ns() // 1_000_000
        elapsed = self.advance(time.ticks_ms())
        self.utc_offset_ms = unix_ms - elapsed

    def unix_at(self, elapsed_ms):
        if self.utc_offset_ms is None:
            return None
        return self.utc_offset_ms + elapsed_ms


class WearableCapture:
    def __init__(self, worker_id, session_id, boot_id, sample_ms):
        self.worker_id = worker_id
        self.session_id = session_id or boot_id
        self.boot_id = boot_id
        self.sample_ms = sample_ms
        self.clock = AcquisitionClock()
        self.next_sample = time.ticks_ms()
        self.imu = []
        self.imu_sequence = 0
        self.imu_errors = 0
        self.imu_missed = 0
        self.imu_dropped = 0
        self.mqtt_retries = 0
        self._ble = bluetooth.BLE()
        self._ble.irq(self._scan_event)
        self.ble_scanning = False
        self.ble_scan_errors = 0
        self.ble_dropped = 0
        self._next_scan = self.next_sample
        self._ble_ticks = array("i", [0] * _BLE_CAPACITY)
        self._ble_indices = bytearray(_BLE_CAPACITY)
        self._ble_rssi = array("b", [0] * _BLE_CAPACITY)
        self._ble_sequences = array("I", [0] * _BLE_CAPACITY)
        self._ble_read = 0
        self._ble_write = 0
        self._ble_sequence = 0

    def _start_scan(self, tick):
        if self.ble_scanning or time.ticks_diff(tick, self._next_scan) < 0:
            return
        self._next_scan = time.ticks_add(tick, 5000)
        try:
            self._ble.active(True)
            self._ble.gap_scan(0, 100000, 50000, False)
            self.ble_scanning = True
        except OSError:
            self.ble_scan_errors += 1

    def _scan_event(self, event, data):
        if event == _SCAN_DONE:
            self.ble_scanning = False
        if event != _SCAN_RESULT:
            return
        tick = time.ticks_ms()
        _, _, _, rssi, advertisement = data
        index = anchor_index(advertisement)
        if index < 0:
            return
        self._ble_sequence += 1
        write = self._ble_write
        following = (write + 1) % _BLE_CAPACITY
        if following == self._ble_read:
            self.ble_dropped += 1
            return
        self._ble_ticks[write] = tick
        self._ble_indices[write] = index
        self._ble_rssi[write] = rssi
        self._ble_sequences[write] = self._ble_sequence
        self._ble_write = following

    def sample(self, sensor):
        now = time.ticks_ms()
        self._start_scan(now)
        if time.ticks_diff(now, self.next_sample) < 0:
            return None
        measurement = None
        try:
            measurement = sensor.read(include_counts=True)
        except OSError:
            self.imu_errors += 1
        tick = time.ticks_ms()
        missed = max(0, time.ticks_diff(tick, self.next_sample) // self.sample_ms)
        self.next_sample = time.ticks_add(self.next_sample, (missed + 1) * self.sample_ms)
        self.imu_missed += missed
        elapsed = self.clock.advance(tick)
        if measurement is None:
            return None
        acceleration, gyroscope, temperature = measurement.pop("raw_counts")
        self.imu_sequence += 1
        if len(self.imu) == _IMU_CAPACITY:
            self.imu.pop(0)
            self.imu_dropped += 1
        self.imu.append((self.imu_sequence, elapsed, acceleration, gyroscope, temperature))
        return measurement, tick

    def batch(self, wifi_connected, mqtt_connected):
        end = self._ble_write
        index = self._ble_read
        ble = []
        while index != end:
            elapsed = self.clock.elapsed_at(self._ble_ticks[index])
            ble.append({
                "seq": self._ble_sequences[index],
                "anchor_id": ANCHOR_IDS[self._ble_indices[index]],
                "rssi_dbm": self._ble_rssi[index],
                "monotonic_ms": elapsed,
                "unix_ms": self.clock.unix_at(elapsed),
            })
            index = (index + 1) % _BLE_CAPACITY
        imu = [{
            "seq": seq,
            "monotonic_ms": elapsed,
            "unix_ms": self.clock.unix_at(elapsed),
            "accel_counts": accel,
            "gyro_counts": gyro,
            "temperature_counts": temperature,
        } for seq, elapsed, accel, gyro, temperature in self.imu]
        payload = {
            "schema_version": 1,
            "worker_id": self.worker_id,
            "session_id": self.session_id,
            "boot_id": self.boot_id,
            "imu": imu,
            "ble": ble,
            "status": {
                "wifi_connected": wifi_connected,
                "mqtt_connected": mqtt_connected,
                "ble_scanning": self.ble_scanning,
                "clock_synced": self.clock.utc_offset_ms is not None,
            },
            "quality": {
                "imu_period_ms": self.sample_ms,
                "imu_missed": self.imu_missed,
                "imu_errors": self.imu_errors,
                "imu_dropped": self.imu_dropped,
                "ble_scan_errors": self.ble_scan_errors,
                "ble_dropped": self.ble_dropped,
                "mqtt_retries": self.mqtt_retries,
            },
        }
        return payload, end

    def commit(self, ble_end):
        self._ble_read = ble_end
        self.imu.clear()

    def close(self):
        self._ble.active(False)
