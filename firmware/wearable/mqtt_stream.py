"""Publish the existing tilt stream with timestamped wearable observations."""
import json
import network
import ntptime
import os
import ssl
import time
import ubinascii
import errno
from umqtt.simple import MQTTClient, MQTTException
from mpu6050 import MPU6050, MPU6050_ID
from tilt_filter import TiltFilter
from flashlight_led import FlashlightLED
from wearable_capture import WearableCapture
import mqtt_config as cfg
import wearable_config as wearable

SESSION_ID = wearable.SESSION_ID
WORKER_ID = wearable.WORKER_ID


def connect_wifi(wifi, acquire):
    wifi.active(True)
    if wifi.isconnected():
        return
    wifi.connect(cfg.WIFI_SSID, cfg.WIFI_PASSWORD)
    start = time.ticks_ms()
    while not wifi.isconnected():
        if time.ticks_diff(time.ticks_ms(), start) > 20000:
            wifi.disconnect()
            raise OSError("Wi-Fi connection timed out")
        acquire()
        time.sleep_ms(1)


def poll_commands(client):
    try:
        client.check_msg()
    except OSError as error:
        # A nonblocking SSL read may return EAGAIN when no data is available.
        if not error.args or error.args[0] != errno.EAGAIN:
            raise
    finally:
        # MicroPython SSLSocket exposes setblocking(), but many versions do not
        # expose settimeout(). Restore blocking writes even after EAGAIN.
        client.sock.setblocking(True)


def run():
    if not cfg.WIFI_SSID or not cfg.USERNAME or not cfg.PASSWORD:
        raise ValueError("Create mqtt_config_local.py with Wi-Fi and MQTT credentials first")
    if cfg.SAMPLE_MS < 5 or cfg.SAMPLE_MS > 50 or cfg.PUBLISH_MS < 100:
        raise ValueError("Use SAMPLE_MS 5..50 and PUBLISH_MS >= 100")
    if WORKER_ID not in ("WORKER_A", "WORKER_B", "WORKER_C"):
        raise ValueError("Configure a registered worker ID")
    with open(cfg.CA_FILE, "rb") as file:
        ca_data = file.read()
    wifi = network.WLAN(network.STA_IF)
    sensor = MPU6050(expected_id=getattr(wearable, "IMU_ID", MPU6050_ID))
    sensor.configure()
    standard_imu = sensor.device_id == MPU6050_ID
    imu_profile = "mpu6050" if standard_imu else "bench_0x72"
    command_topic = getattr(cfg, "CMD_TOPIC", b"physical-computing/esp32/flashlight/cmd")
    led = FlashlightLED(command_topic, getattr(cfg, "LED_PIN", 48),
                        getattr(cfg, "LED_BRIGHTNESS", 40))
    if led.error:
        print("RGB LED unavailable:", led.error)
    boot_id = ubinascii.hexlify(os.urandom(6)).decode()
    capture = WearableCapture(WORKER_ID, SESSION_ID, boot_id, cfg.SAMPLE_MS)

    def acquire():
        return capture.sample(sensor)

    client = None
    seq = 0
    print("Wearable acquisition:", WORKER_ID, "session", capture.session_id, "IMU", imu_profile)
    try:
        while True:
            try:
                acquire()
                connect_wifi(wifi, acquire)
                if capture.clock.utc_offset_ms is None:
                    ntptime.settime()
                    capture.clock.mark_synchronized()
                client = MQTTClient(
                    b"esp32-" + boot_id.encode(), cfg.SERVER, port=cfg.PORT,
                    user=cfg.USERNAME, password=cfg.PASSWORD, keepalive=60,
                    ssl=True, ssl_params={"cert_reqs": ssl.CERT_REQUIRED,
                                          "cadata": ca_data,
                                          "server_hostname": cfg.SERVER})
                client.connect(timeout=10)
                client.set_callback(led.on_command)
                client.subscribe(command_topic, qos=1)
                print("MQTT connected; hold sensor still for calibration" if standard_imu
                      else "MQTT connected; bench IMU scale unverified")
                tilt = TiltFilter()
                last_sample = time.ticks_ms()
                next_publish = time.ticks_add(last_sample, cfg.PUBLISH_MS)
                next_command = last_sample
                while wifi.isconnected():
                    now = time.ticks_ms()
                    if time.ticks_diff(now, next_command) >= 0:
                        poll_commands(client)
                        next_command = time.ticks_add(time.ticks_ms(), 20)
                    sample = acquire()
                    if sample is None:
                        time.sleep_ms(1)
                        continue
                    measurement, sample_tick = sample
                    orientation = tilt.update(measurement["accel_g"], measurement["gyro_dps"],
                                              time.ticks_diff(sample_tick, last_sample)/1000)
                    last_sample = sample_tick
                    if time.ticks_diff(sample_tick, next_publish) >= 0:
                        seq += 1
                        payload = dict(measurement)
                        payload.update({"seq": seq, "boot_id": boot_id,
                                        "timestamp_ms": sample_tick,
                                        "orientation_deg": orientation,
                                        "calibrated": standard_imu and tilt.calibrated})
                        payload.update(led.status())
                        payload["wearable"], ble_end = capture.batch(wifi.isconnected(), True)
                        payload["wearable"]["quality"]["imu_profile"] = imu_profile
                        payload["wearable"]["quality"]["imu_who_am_i"] = sensor.device_id
                        # QoS 0 avoids waiting for a PUBACK inside the sampling loop.
                        # A stalled socket can still interrupt sampling; the filter
                        # reinitializes tilt after any gap longer than 50 ms.
                        client.publish(cfg.TOPIC, json.dumps(payload).encode(), qos=0)
                        capture.commit(ble_end)
                        next_publish = time.ticks_add(sample_tick, cfg.PUBLISH_MS)
                raise OSError("Wi-Fi disconnected")
            except (OSError, ValueError, MQTTException) as error:
                capture.mqtt_retries += 1
                print("Reconnecting:", error)
            finally:
                if client is not None:
                    try:
                        if client.sock is not None:
                            client.sock.close()
                    except OSError:
                        pass
                    client = None
            retry_at = time.ticks_add(time.ticks_ms(), 5000)
            while time.ticks_diff(retry_at, time.ticks_ms()) > 0:
                acquire()
                time.sleep_ms(1)
    except KeyboardInterrupt:
        print("Sensor stream stopped")
    finally:
        capture.close()
