"""Convert calibrated RSSI to ranges and fit the log-distance model."""

from collections.abc import Sequence
from dataclasses import dataclass
import math
from numbers import Real

import numpy as np


@dataclass(frozen=True)
class RssiDistance:
    slant_distance_m: float
    horizontal_distance_m: float | None
    calibration_status: str


@dataclass(frozen=True)
class PathLossFit:
    reference_rssi_dbm: float
    path_loss_exponent: float
    reference_distance_m: float
    rmse_db: float
    r_squared: float
    point_count: int
    distinct_distance_count: int


def finite_number(value, name: str) -> float:
    """Validate a real number before using or serializing it."""
    if isinstance(value, bool) or not isinstance(value, Real):
        raise ValueError(f"{name} must be a finite real number")
    try:
        number = float(value)
    except OverflowError:
        raise ValueError(f"{name} must be a finite real number") from None
    if not math.isfinite(number):
        raise ValueError(f"{name} must be a finite real number")
    return number


def _positive(value, name: str) -> float:
    number = finite_number(value, name)
    if number <= 0:
        raise ValueError(f"{name} must be greater than zero")
    return number


def _rssi(value, name: str) -> float:
    number = finite_number(value, name)
    if not -128 <= number < 127:
        raise ValueError(f"{name} is outside the wearable receiver's RSSI range")
    return number


def rssi_to_distance(
    rssi_dbm: float | None,
    *,
    reference_rssi_dbm: float | None = None,
    path_loss_exponent: float | None = None,
    reference_distance_m: float | None = None,
    calibration_status: str = "unconfigured",
    anchor_height_m: float | None = None,
    wearable_height_m: float | None = None,
) -> RssiDistance:
    """Return the estimated slant range and, with both heights, the horizontal range.

    Use one anchor's calibration per call. Unconfigured or invalid inputs raise
    ValueError. Provisional calibration must be selected explicitly.
    """
    if rssi_dbm is None:
        raise ValueError("Missing RSSI measurement")
    measured_rssi = _rssi(rssi_dbm, "rssi_dbm")
    parameters = {
        "reference_rssi_dbm": reference_rssi_dbm,
        "path_loss_exponent": path_loss_exponent,
        "reference_distance_m": reference_distance_m,
    }
    missing = [name for name, value in parameters.items() if value is None]
    if missing:
        raise ValueError("Missing calibration parameters: " + ", ".join(missing))
    if calibration_status not in ("measured", "provisional"):
        raise ValueError("Calibration status must be measured or provisional")

    reference_rssi = _rssi(reference_rssi_dbm, "reference_rssi_dbm")
    exponent = _positive(path_loss_exponent, "path_loss_exponent")
    reference_distance = _positive(reference_distance_m, "reference_distance_m")
    log_distance = math.log10(reference_distance) + (reference_rssi - measured_rssi) / 10 / exponent
    try:
        slant_distance = 10 ** log_distance
    except OverflowError:
        raise ValueError("Estimated distance is outside the numeric range") from None
    if not math.isfinite(slant_distance) or slant_distance <= 0:
        raise ValueError("Estimated distance is outside the numeric range")

    horizontal = None
    if anchor_height_m is not None or wearable_height_m is not None:
        if anchor_height_m is None or wearable_height_m is None:
            raise ValueError("Both antenna heights are required for horizontal distance")
        anchor_height = finite_number(anchor_height_m, "anchor_height_m")
        wearable_height = finite_number(wearable_height_m, "wearable_height_m")
        if min(anchor_height, wearable_height) < 0:
            raise ValueError("Antenna heights must be nonnegative")
        height_difference = abs(anchor_height - wearable_height)
        if height_difference > slant_distance:
            raise ValueError("Slant distance is smaller than the antenna height difference")
        horizontal = slant_distance * math.sqrt(
            ((slant_distance - height_difference) / slant_distance) * (1 + height_difference / slant_distance)
        )
    return RssiDistance(slant_distance, horizontal, calibration_status)


def fit_path_loss_model(
    distances_m: Sequence[float],
    median_rssi_dbm: Sequence[float],
    *,
    reference_distance_m: float,
) -> PathLossFit:
    """Fit one anchor using equally weighted stationary-point median RSSIs."""
    reference_distance = _positive(reference_distance_m, "reference_distance_m")
    distances = [_positive(value, "known distance") for value in distances_m]
    levels = np.array([_rssi(value, "median RSSI") for value in median_rssi_dbm])
    if len(distances) != len(levels):
        raise ValueError("Known distances and median RSSI values must have matching lengths")

    distinct_count = len(set(distances))
    if distinct_count < 3:
        raise ValueError(f"At least three distinct known distances are required, got {distinct_count}")
    log_distances = np.log10(distances) - math.log10(reference_distance)
    design = np.column_stack((np.ones(len(levels)), -10 * log_distances))
    try:
        (reference_rssi, exponent), _, rank, _ = np.linalg.lstsq(design, levels, rcond=None)
    except np.linalg.LinAlgError:
        raise ValueError("Could not fit the path-loss model numerically") from None
    if rank < 2:
        raise ValueError("Known distances are too close to resolve the calibration parameters")

    centered = levels - levels.mean()
    total_squared = float(centered @ centered)
    if not math.isfinite(exponent) or exponent <= 0 or total_squared == 0:
        raise ValueError("Non-physical fit: the path-loss exponent must be positive and identifiable")
    if not math.isfinite(reference_rssi) or not -128 <= reference_rssi < 127:
        raise ValueError("Non-physical fit: fitted reference RSSI is outside the receiver's range")

    errors = design @ [reference_rssi, exponent] - levels
    squared_error = float(errors @ errors)
    return PathLossFit(
        reference_rssi_dbm=float(reference_rssi),
        path_loss_exponent=float(exponent),
        reference_distance_m=reference_distance,
        rmse_db=math.sqrt(squared_error / len(levels)),
        r_squared=1 - squared_error / total_squared,
        point_count=len(levels),
        distinct_distance_count=distinct_count,
    )
