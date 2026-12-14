# BLE anchors

`main.py` runs at startup and reports the result to the serial console. `anchor_beacon.py` validates the configuration, builds the advertising data, and starts the native MicroPython BLE radio. Advertising continues in the BLE stack after `main.py` returns to the REPL.

Set `ANCHOR_ID` in `anchor_config.py` to `"01"`, `"02"`, `"03"`, or `"04"` in deployment order. The firmware derives the advertised device name by appending the ID to `DT_ANCHOR_`. Keep `ADVERTISING_INTERVAL_US` identical across all four boards. The default is `250000` (250 ms). Use a multiple of 625 µs in the legacy interval range from 20,000 to 10,240,000 µs.

The 17-byte legacy advertisement contains Flags (`0x01`) followed by the Complete Local Name (`0x09`), whose last two characters are the anchor ID. For `DT_ANCHOR_01` the packet data is `02 01 06 0d 09 44 54 5f 41 4e 43 48 4f 52 5f 30 31`. A passive scanner can read the identity from the primary advertisement. The beacon uses non-connectable advertising with an empty scan response, so reception requires no pairing or GATT connection. [MicroPython BLE API](https://docs.micropython.org/en/v1.29.0/library/bluetooth.html) · [Bluetooth advertising data types](https://www.bluetooth.com/wp-content/uploads/Files/Specification/HTML/Assigned_Numbers/out/en/index-en.html)

All four anchors were deployed on the official `ESP32_GENERIC_S3` build of MicroPython v1.29.0. That build exposes no `bluetooth.BLE` transmit-power setting. Use the same board and MicroPython build across the anchors so they use the same firmware defaults. If an installed build exposes a documented advertising power control, record the setting in dBm and use it on all four anchors. RSSI in dBm comes from the receiver. Calibrated RSSI at one metre requires a separate receiver measurement. [ESP32-S3 firmware releases](https://micropython.org/download/ESP32_GENERIC_S3/)

## Deploy one board over USB

1. Connect only the intended ESP32 with a USB data cable. Identify it in the list by its USB description and serial number. Anchor 01 appeared as `303a:1001` in the ROM bootloader and `303a:4001` in MicroPython. Set `port` to its current `/dev/cu.*` path and repeat detection each time a board is connected or exchanged. If the serial device cannot be positively identified, stop before uploading. If `mpremote` is installed but its launcher is off `PATH`, use `python3 -m mpremote` throughout. [mpremote reference](https://docs.micropython.org/en/latest/reference/mpremote.html)

   ```sh
   cd firmware/ble_anchor
   mpremote connect list
   port='/dev/cu.usbmodemXXXX'  # Replace with the detected path.
   mpremote connect "$port" resume exec 'import os, sys, bluetooth; print(sys.implementation); print(os.uname()); assert hasattr(bluetooth.BLE, "gap_advertise")'
   mpremote connect "$port" resume fs ls /
   ```

2. Read any existing boot files with `mpremote connect "$port" resume fs cat /boot.py` or `/main.py`. If boot files, compiled `.mpy` equivalents, or similarly named modules conflict with the anchor startup, resolve the conflict before uploading. Preserve any existing wearable application. If the MicroPython probe fails, diagnose the serial or firmware problem before writing files. This USB procedure assumes a working MicroPython installation. [MicroPython boot sequence](https://docs.micropython.org/en/v1.29.0/reference/reset_boot.html)

3. Choose the anchor ID and make a new local backup directory. Run the copy command for **each existing** destination file found in step 1. The example backs up `/main.py`. Repeat it for `/anchor_beacon.py` and `/anchor_config.py` if present, and verify each backup before continuing. Save the backup path with the board's USB serial number.

   ```sh
   anchor_id=01
   backup_dir=$(mktemp -d "${TMPDIR:-/tmp}/dt-anchor-${anchor_id}.XXXXXX")
   printf 'Backup directory: %s\n' "$backup_dir"
   mpremote connect "$port" resume fs cp :/main.py "$backup_dir/main.py"
   ```

4. Generate the board's configuration in a separate directory. Inspect the staged ID and interval, then upload the modules before `/main.py`.

   ```sh
   stage_dir=$(mktemp -d "${TMPDIR:-/tmp}/dt-anchor-stage.XXXXXX")
   sed "s/^ANCHOR_ID = .*/ANCHOR_ID = \"${anchor_id}\"/" anchor_config.py > "$stage_dir/anchor_config.py"
   cat "$stage_dir/anchor_config.py"
   ```

   ```sh
   mpremote connect "$port" resume fs cp anchor_beacon.py :/anchor_beacon.py &&
     mpremote connect "$port" resume fs cp "$stage_dir/anchor_config.py" :/anchor_config.py &&
     mpremote connect "$port" resume fs cp main.py :/main.py
   ```

5. Read back all three files and compare them before restarting. If an upload or comparison fails, recover the affected files on the same identified board using the local copies and backups. Continue after every comparison succeeds.

   ```sh
   readback_dir=$(mktemp -d "${TMPDIR:-/tmp}/dt-anchor-readback.XXXXXX")
   mpremote connect "$port" resume fs cp :/anchor_beacon.py :/anchor_config.py :/main.py "$readback_dir/" &&
     cmp anchor_beacon.py "$readback_dir/anchor_beacon.py" &&
     cmp "$stage_dir/anchor_config.py" "$readback_dir/anchor_config.py" &&
     cmp main.py "$readback_dir/main.py" &&
     cat "$readback_dir/anchor_config.py"
   ```

6. Open the friendly REPL with `mpremote connect "$port" repl`. Press Ctrl-D at the `>>>` prompt to reboot the interpreter and watch the boot logs. A reset from the raw REPL can skip `main.py`. Press Ctrl-] to exit `mpremote`. [MicroPython boot sequence](https://docs.micropython.org/en/v1.29.0/reference/reset_boot.html)

   ```text
   [BOOT] Zero-Blueprint Digital Twin
   [CONFIG] Anchor ID: 01
   [BLE] Device: DT_ANCHOR_01
   [BLE] Advertising interval: 250.0 ms
   [BLE] Non-connectable advertising
   [STATUS] Advertising started
   ```

## Verify reception and standalone power

1. Record the USB serial number, MicroPython version, configured ID, readback result, and startup log. `[STATUS] Advertising started` confirms the BLE API accepted the startup call.
2. Use an external BLE scanner in passive mode to observe a live advertisement for the expected `DT_ANCHOR_XX`. Check the Complete Local Name and ID suffix, and the non-connectable status if the scanner exposes it. Record any RSSI from the scanner.
3. Disconnect the board from all power. Confirm that new advertisements from its name cease, then plug the board into an external USB power source. Confirm fresh advertisements of the same identity arrive with no Mac connection. Use packet timestamps or restart the scan to exclude cached results.
4. Finish the current anchor before exchanging boards. After provisioning later anchors, power the completed anchors together. Confirm that a single scan observes each expected name separately, and repeat once all four are powered. Report any unperformed reception or power checks as pending.

### Live data map on macOS

From the repository root, run `npm run start:ble`, open the printed local URL, and select **BLE Data Map**. This serves the built project and its BLE endpoint on the same local address. The receiver uses Python 3 and the Swift compiler provided by Xcode or its command-line tools. If macOS prompts for Bluetooth access, allow **Digital Twin BLE Map**. Press Ctrl-C in the terminal to stop the site and receiver.

Each anchor broadcasts its ID over BLE. The Mac's Core Bluetooth receiver reports the received name, RSSI and whether the advertisement is connectable. A local HTTP endpoint sends those observations to the HTML map, which refreshes once a second. Select an anchor to filter the RSSI history and event list. An anchor counts as active when the Mac has received it within the last 10 seconds. Event counts are Core Bluetooth callbacks, and the displayed RSSI comes from the Mac's receiver.

### Bench verification on 2026-12-11

All four boards passed file readback, startup after hardware reset, and advertising after a power cycle with external USB power. A single macOS Core Bluetooth scan received fresh, non-connectable advertisements for `DT_ANCHOR_01` through `DT_ANCHOR_04` while all four anchors were operating independently of the Mac's USB connection.
