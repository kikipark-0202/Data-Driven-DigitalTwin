import bluetooth


def device_name_for(anchor_id):
    if anchor_id not in ("01", "02", "03", "04"):
        raise ValueError('ANCHOR_ID must be "01", "02", "03", or "04"')
    return "DT_ANCHOR_" + anchor_id


def start(anchor_id, interval_us):
    name = device_name_for(anchor_id)
    if type(interval_us) is not int or not 20000 <= interval_us <= 10240000:
        raise ValueError("ADVERTISING_INTERVAL_US must be an integer from 20000 to 10240000")
    if interval_us % 625:
        raise ValueError("ADVERTISING_INTERVAL_US must be a multiple of 625")

    name_bytes = name.encode()
    # Each AD field starts with its length (excluding the length byte) and type.
    # Flags 0x06 indicate LE General Discoverable and BR/EDR Not Supported.
    # The Complete Local Name (0x09) carries the anchor ID in its final two bytes.
    if len(name_bytes) + 5 > 31:
        raise ValueError("Advertising payload exceeds the 31-byte legacy BLE limit")
    payload = b"\x02\x01\x06" + bytes((len(name_bytes) + 1, 0x09)) + name_bytes

    print("[CONFIG] Anchor ID:", anchor_id)
    print("[BLE] Device:", name)
    print("[BLE] Advertising interval:", interval_us / 1000, "ms")
    print("[BLE] Non-connectable advertising")

    ble = bluetooth.BLE()
    ble.active(True)
    if not ble.active():
        raise RuntimeError("BLE radio did not activate")
    ble.config(gap_name=name)
    ble.gap_advertise(interval_us, adv_data=payload, resp_data=b"", connectable=False)
    print("[STATUS] Advertising started")
    return ble
