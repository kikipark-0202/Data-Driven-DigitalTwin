"""Estimate a 2D position from measured ranges and known anchor coordinates."""

from collections.abc import Sequence
from dataclasses import dataclass, field
import math
from numbers import Real

import numpy as np
from scipy.optimize import least_squares


@dataclass(frozen=True)
class MultilaterationResult:
    valid: bool
    failure_reason: str | None = None
    x: float | None = None
    y: float | None = None
    anchor_count: int = 0
    anchor_ids_used: tuple[str, ...] = ()
    range_residuals_m: dict[str, float] = field(default_factory=dict)
    range_rmse_m: float | None = None


def solve_multilateration(
    anchor_ids: Sequence[str],
    anchor_xy: Sequence[Sequence[float]],
    distances_m: Sequence[float],
) -> MultilaterationResult:
    """Fit three or four anchors supplied in matching order, with units in meters.

    Residuals are estimated geometric range minus supplied range. A failed fit
    leaves the position and RMSE unset and gives a failure reason.
    """
    if isinstance(anchor_ids, str):
        return MultilaterationResult(False, "Supply the anchor IDs as a sequence")
    try:
        ids = tuple(anchor_ids)
        coordinates = tuple(tuple(point) for point in anchor_xy)
        distances = tuple(distances_m)
    except TypeError:
        return MultilaterationResult(False, "Supply sequences of IDs, XY pairs, and distances")

    count = len(ids)
    if not count == len(coordinates) == len(distances):
        return MultilaterationResult(False, "Anchor IDs, coordinates, and distances must have matching lengths")
    if not 3 <= count <= 4:
        return MultilaterationResult(False, "Supply three or four anchors")
    if any(not isinstance(anchor_id, str) or not anchor_id.strip() for anchor_id in ids):
        return MultilaterationResult(False, "Anchor IDs must be nonempty strings")
    if len(set(ids)) != count:
        return MultilaterationResult(False, "Duplicate anchor IDs")
    if any(len(point) != 2 for point in coordinates):
        return MultilaterationResult(False, "Anchor coordinates must be XY pairs")

    values = [axis for point in coordinates for axis in point] + list(distances)
    if any(not isinstance(value, Real) or isinstance(value, bool) for value in values):
        return MultilaterationResult(False, "Coordinates and distances must be real numbers")
    try:
        xy = np.asarray(coordinates, dtype=float)
        ranges = np.asarray(distances, dtype=float)
    except (TypeError, ValueError, OverflowError):
        return MultilaterationResult(False, "Coordinates and distances must be representable as finite floats")
    if not np.isfinite(xy).all():
        return MultilaterationResult(False, "Anchor coordinates must be finite")
    if not np.isfinite(ranges).all() or np.any(ranges < 0):
        return MultilaterationResult(False, "Distances must be finite and nonnegative")

    # Translate to the first anchor and scale lengths without changing the minimizer.
    with np.errstate(over="ignore"):
        offsets = xy - xy[0]
    scale = max(float(np.max(np.abs(offsets))), float(np.max(ranges)))
    if not math.isfinite(scale):
        return MultilaterationResult(False, "Anchor offsets exceed the numeric range")
    if scale == 0:
        return MultilaterationResult(False, "Anchor geometry must contain three non-collinear locations")
    anchors = offsets / scale
    scaled_ranges = ranges / scale

    # Subtract the first squared range equation from the others for the initial fit.
    relative = anchors[1:]
    range_square_differences = (scaled_ranges[0] - scaled_ranges[1:]) * (scaled_ranges[0] + scaled_ranges[1:])
    rhs = np.sum(relative * relative, axis=1) + range_square_differences
    try:
        initial, _, rank, _ = np.linalg.lstsq(2 * relative, rhs, rcond=None)
    except np.linalg.LinAlgError:
        return MultilaterationResult(False, "Could not resolve the anchor geometry numerically")
    if rank < 2:
        return MultilaterationResult(False, "Anchor geometry must contain three non-collinear locations")

    def residuals(position):
        delta = position - anchors
        return np.hypot(delta[:, 0], delta[:, 1]) - scaled_ranges

    # Also try the anchor mean as a starting point for inconsistent ranges.
    fits = []
    for seed in (initial, anchors.mean(axis=0)):
        try:
            fit = least_squares(residuals, seed, ftol=1e-10, xtol=1e-10, gtol=1e-10)
        except (ValueError, FloatingPointError, np.linalg.LinAlgError):
            continue
        if fit.success and math.isfinite(fit.cost) and np.isfinite(fit.x).all():
            fits.append(fit)
    if not fits:
        return MultilaterationResult(False, "Nonlinear least squares did not converge to a finite fit")

    best = min(fits, key=lambda fit: fit.cost)
    with np.errstate(over="ignore", invalid="ignore"):
        position = xy[0] + best.x * scale
        delta = position - xy
        errors = np.hypot(delta[:, 0], delta[:, 1]) - ranges
    if not np.isfinite(position).all() or not np.isfinite(errors).all():
        return MultilaterationResult(False, "Estimated position or residuals exceed the numeric range")

    errors_m = tuple(map(float, errors))
    rms_scale = math.sqrt(count)
    return MultilaterationResult(
        valid=True,
        x=float(position[0]),
        y=float(position[1]),
        anchor_count=count,
        anchor_ids_used=ids,
        range_residuals_m=dict(zip(ids, errors_m)),
        range_rmse_m=math.hypot(*(error / rms_scale for error in errors_m)),
    )
