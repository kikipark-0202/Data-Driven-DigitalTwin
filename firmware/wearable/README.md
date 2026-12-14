# Wearable telemetry

The wearable uses an ESP32-S3 Super Mini, the existing MPU6050 connection (SDA GPIO9, SCL GPIO8, address `0x68`), passive BLE scanning, Wi-Fi/MQTT, and external USB power. The inspected Week 07 startup files already run without a physical completion button. The board's RGB LED is an existing MQTT-controlled output.

Set `WORKER_ID` in `wearable_config.py` for each wearable. Set the same `SESSION_ID` on the three wearables for a shared experimental session. With `SESSION_ID = None`, a bench run uses its boot ID as its session ID and a reboot starts a new one.

`IMU_ID` selects the expected hardware ID. The default is `0x68` for the MPU6050. For a bench run with the current WORKER_B module, set `WORKER_ID = "WORKER_B"` and `IMU_ID = 0x72` on that board. Confirm the chip ID again when exchanging modules.

## Deploy on the Week 07 wearable

The existing `main.py` calls `mqtt_stream.run()` at boot. The existing `mqtt_config.py`, private `mqtt_config_local.py`, CA certificate, `umqtt.simple`, `tilt_filter.py`, and `flashlight_led.py` supply the established Wi-Fi, TLS, MQTT, tilt, and LED behavior. Keep those installed. Configure the Wi-Fi SSID and password in the private local configuration file on the wearable.

Identify the worker and USB serial number before writing. Run `python3 -m mpremote connect list`, then use the identified serial as `id:<usb-serial>` with `python3 -m mpremote connect`. Inspect the device root and back up each existing destination before uploading. Upload `wearable_config.py` and `wearable_capture.py` first, then `mpu6050.py` and `mqtt_stream.py`. Read back the four files and compare them to the local sources. Use the friendly REPL reboot or a hardware reset to run `main.py`.

## MQTT data contract

Messages continue on the configured MQTT data topic with TLS and QoS 0. The existing top-level sequence, timestamp, scaled IMU, tilt, calibration, and LED fields remain available. The `wearable` object adds schema version `1` and the fields below.

- `worker_id`, `session_id`, and `boot_id` identify the sender, experiment session, and individual device boot. Sequence numbers are local to a boot and a sensor stream.
- Each `imu` record carries its `seq`, `monotonic_ms`, `unix_ms`, `accel_counts` and `gyro_counts` in X/Y/Z order, and `temperature_counts`. These are the signed values from a single IMU register burst. The standard MPU6050 profile uses ranges of ±2 g and ±250 °/s. Treat the corresponding scaled values and tilt for the `bench_0x72` profile as provisional.
- Each `ble` record carries its `seq`, `anchor_id`, `rssi_dbm`, `monotonic_ms`, and `unix_ms`. The scanner reads the ID from the advertised complete local name and keeps individual RSSI observations. IDs `01`–`04` identify fixed spatial references shared by all workers.
- `monotonic_ms` is elapsed acquisition time since capture initialized, with tick wrap handled by the wearable. It is assigned at the end of the IMU read or when the BLE scan callback runs. `unix_ms` maps that same acquisition time to Unix UTC milliseconds after the first successful NTP sync. Use `boot_id` with monotonic times and use synced Unix times to align different devices.
- `status` reports Wi-Fi, MQTT, BLE scanning, and clock synchronization. `quality` includes the configured IMU period and cumulative counts of missed sampling slots, read errors, buffer drops, BLE scan errors, and MQTT retries. Sampling is scheduled every 10 ms on the current device. Blocking TLS operations can introduce measured gaps. Queues are bounded and live in RAM. QoS 0 leaves broker delivery unacknowledged on the wearable.
- Updated wearables also report `quality.imu_who_am_i` as an integer and `quality.imu_profile` as `mpu6050` or `bench_0x72`. Bench-profile messages carry top-level `calibrated: false`.

Verify actual rates from the sequence numbers and acquisition timestamps of received samples. On the broker subscriber, confirm the expected worker and boot IDs, all four BLE anchor IDs, both sets of IMU axes, and recent Unix timestamps. Repeat with the USB cable supplying power from an external source and no serial connection to the Mac.

### WORKER_A validation on 2026-12-11

- On-device BLE/IMU bench acquisition measured 100.05 Hz from 1,400 IMU samples and received all four anchors.
- With USB connected to the Mac, the existing TLS broker delivered 117 messages at about 9.6 Hz. The captured IMU rate was 83.26 Hz. All four anchors appeared in the same stream.
- After a power cycle on an external USB supply, a new boot ID appeared without a Mac serial connection. The broker delivered 148 messages at about 9.8 Hz. The captured IMU rate was 86.81 Hz, with all four anchors and synced acquisition timestamps.
- No IMU read errors or BLE buffer drops were recorded in either MQTT run. The external-power boot dropped 282 buffered IMU samples before its first observed publish. The drop count stayed constant during the received window. Missed sampling slots were recorded during both MQTT runs.

### WORKER_B bench validation on 2026-12-11

- With the `bench_0x72` profile, WORKER_B passed IMU register readback and six-axis raw acquisition. The TLS broker received all four anchor IDs and IMU data. The USB session delivered 172 messages at about 9.5 Hz, with an observed IMU rate of 86.79 Hz.
- After a power cycle on a power bank, WORKER_B reported a new boot ID without a Mac serial connection. The broker delivered 192 messages at about 9.5 Hz and the observed IMU rate was 84.28 Hz. All four anchor IDs and synced acquisition timestamps were present.
- The external-power boot dropped 268 buffered IMU samples before its first observed publish. That count stayed constant during the received window. The capture reported zero IMU read errors and zero BLE buffer drops. Every captured message marked the IMU as uncalibrated.

## Future server inference interface

The server can retain these observations and track each worker independently by worker and session. Future state transitions are `MOVING` → `DWELLING` → `TASK_IN_PROGRESS` → `COMPLETION_CANDIDATE` → `TASK_COMPLETION_INFERRED`. Evaluate dwell duration, IMU walking classification, sustained departure and BLE-derived displacement, and confirmation of a subsequent dwell or a defined end-of-cycle transition. Track Task 1 through Task 4 sequentially per worker and derive a workstation estimate from the relevant dwell interval. Treat anchor RSSI as positioning evidence across anchors.
