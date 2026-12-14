WORKER_ID = "WORKER_A"

# Set 0x72 only for a board intentionally using the unverified bench IMU.
IMU_ID = 0x68

# WORKER_A ankle-walking range pilot. Other boards keep their existing configuration.
IMU_ACCEL_RANGE_G = 8
IMU_GYRO_RANGE_DPS = 1000

# Set a shared experiment identifier for the three wearables before a trial.
# None gives this bench run a unique session ID based on its boot ID.
SESSION_ID = None
