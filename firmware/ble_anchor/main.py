import sys


print("[BOOT] Zero-Blueprint Digital Twin")
try:
    from anchor_config import ADVERTISING_INTERVAL_US, ANCHOR_ID
    from anchor_beacon import start

    ble = start(ANCHOR_ID, ADVERTISING_INTERVAL_US)
except Exception as exc:
    print("[ERROR] BLE anchor startup failed")
    sys.print_exception(exc)
