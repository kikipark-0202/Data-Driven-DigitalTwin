"""Estimate a position by minimizing unweighted range residuals inside a rectangle."""

from collections.abc import Sequence
from dataclasses import dataclass, field
from itertools import product
import json
import math
from pathlib import Path

import numpy as np
from scipy.optimize import least_squares

from multilateration import solve_multilateration
from rssi_ranging import finite_number


DEFAULT_WORKSPACE = Path(__file__).with_name("workspace_bounds.json")
BOUNDARY_TOLERANCE_M = 1e-4


@dataclass(frozen=True)
class WorkspaceBounds:
    x_min: float
    x_max: float
    y_min: float
    y_max: float

    def __post_init__(self):
        for axis, lower, upper in (("X", self.x_min, self.x_max), ("Y", self.y_min, self.y_max)):
            length = finite_number(upper, f"{axis} maximum") - finite_number(lower, f"{axis} minimum")
            if not math.isfinite(length) or length <= 0:
                raise ValueError(f"Workspace {axis} length must be positive and finite")

    def contains(self, x: float, y: float) -> bool:
        return self.x_min <= x <= self.x_max and self.y_min <= y <= self.y_max

    def on_boundary(self, x: float, y: float) -> bool:
        x_tolerance = min(BOUNDARY_TOLERANCE_M, (self.x_max - self.x_min) / 1000)
        y_tolerance = min(BOUNDARY_TOLERANCE_M, (self.y_max - self.y_min) / 1000)
        return self.contains(x, y) and (
            min(x - self.x_min, self.x_max - x) <= x_tolerance
            or min(y - self.y_min, self.y_max - y) <= y_tolerance
        )


def load_workspace_bounds(path: str | Path = DEFAULT_WORKSPACE) -> WorkspaceBounds:
    """Read meter dimensions independently of anchor coordinates."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("unit") != "m":
        raise ValueError("Workspace configuration must specify meters")
    origin = data.get("origin_m")
    if not isinstance(origin, list) or len(origin) != 2:
        raise ValueError("Workspace origin must be an XY pair")
    x_min, y_min = (finite_number(value, "workspace origin") for value in origin)
    x_length = finite_number(data.get("x_length_m"), "workspace X length")
    y_length = finite_number(data.get("y_length_m"), "workspace Y length")
    return WorkspaceBounds(x_min, x_min + x_length, y_min, y_min + y_length)


@dataclass(frozen=True)
class BoundedMultilaterationResult:
    valid: bool = False
    failure_reason: str | None = None
    x: float | None = None
    y: float | None = None
    anchor_ids_used: tuple[str, ...] = ()
    range_residuals_m: dict[str, float] = field(default_factory=dict)
    range_rmse_m: float | None = None
    optimization_converged: bool = False
    workspace_bounds: WorkspaceBounds | None = None
    on_workspace_boundary: bool | None = None
    estimation_method: str = field(default="bounded_multilateration", init=False)


def solve_bounded_multilateration(
    anchor_ids: Sequence[str],
    anchor_xy: Sequence[Sequence[float]],
    distances_m: Sequence[float],
    workspace_bounds: WorkspaceBounds,
) -> BoundedMultilaterationResult:
    """Fit at least three already-fresh ranges, in matching order and in meters.

    The caller selects fresh observations before estimating ranges. Residuals
    are fitted geometric ranges minus the supplied ranges.
    """
    if not isinstance(workspace_bounds, WorkspaceBounds):
        return BoundedMultilaterationResult(failure_reason="Supply validated workspace bounds")

    def failed(reason: str) -> BoundedMultilaterationResult:
        return BoundedMultilaterationResult(failure_reason=reason, workspace_bounds=workspace_bounds)

    if isinstance(anchor_ids, str):
        return failed("Supply the anchor IDs as a sequence")
    try:
        ids = tuple(anchor_ids)
        coordinates = tuple(tuple(finite_number(axis, "anchor coordinate") for axis in point) for point in anchor_xy)
        ranges = np.asarray([finite_number(distance, "range") for distance in distances_m])
    except (TypeError, ValueError) as error:
        return failed(f"Invalid anchor or range input: {error}")

    count = len(ids)
    if not count == len(coordinates) == len(ranges):
        return failed("Anchor IDs, coordinates, and distances must have matching lengths")
    if count < 3:
        return failed("Supply at least three fresh anchors")
    if any(not isinstance(anchor_id, str) or not anchor_id.strip() for anchor_id in ids):
        return failed("Anchor IDs must be nonempty strings")
    if len(set(ids)) != count:
        return failed("Duplicate anchor IDs")
    if any(len(point) != 2 for point in coordinates):
        return failed("Anchor coordinates must be XY pairs")
    if len(set(coordinates)) != count:
        return failed("Anchor coordinates must be distinct")
    if np.any(ranges < 0):
        return failed("Ranges must be nonnegative")

    lower = np.array([workspace_bounds.x_min, workspace_bounds.y_min], dtype=float)
    upper = np.array([workspace_bounds.x_max, workspace_bounds.y_max], dtype=float)
    extent = upper - lower
    xy = np.asarray(coordinates)
    with np.errstate(over="ignore"):
        relative = xy - xy[0]
        anchor_offsets = xy - lower
    if not np.isfinite(relative).all() or not np.isfinite(anchor_offsets).all():
        return failed("Anchor offsets exceed the numeric range")
    try:
        rank = np.linalg.matrix_rank(relative / np.max(np.abs(relative)))
    except np.linalg.LinAlgError:
        return failed("Could not resolve the anchor geometry numerically")
    if rank < 2:
        return failed("Supply at least three non-collinear anchors")

    # Optimize unit-box coordinates. Scale all residuals by the same length,
    # so the objective differs from the meter objective only by a constant.
    scale = max(float(np.max(extent)), float(np.max(np.abs(anchor_offsets))), float(np.max(ranges)))
    scaled_extent, scaled_anchors, scaled_ranges = extent / scale, anchor_offsets / scale, ranges / scale

    def residuals(fraction):
        delta = fraction * scaled_extent - scaled_anchors
        return np.hypot(delta[:, 0], delta[:, 1]) - scaled_ranges

    seeds = list(product((0.0, 0.5, 1.0), repeat=2))
    if count <= 4:
        initial = solve_multilateration(ids, coordinates, ranges)
        if initial.valid:
            # This projection supplies a feasible seed. Every seed is optimized.
            seed = (np.clip((initial.x, initial.y), lower, upper) - lower) / extent
            seeds.insert(0, tuple(seed))

    best = None
    for seed in dict.fromkeys(seeds):
        try:
            fit = least_squares(residuals, seed, bounds=(0.0, 1.0), method="trf",
                                ftol=1e-12, xtol=1e-12, gtol=1e-12)
        except (ValueError, FloatingPointError, np.linalg.LinAlgError):
            continue
        if (fit.success and math.isfinite(fit.cost) and np.isfinite(fit.x).all()
                and (best is None or fit.cost < best.cost)):
            best = fit
    if best is None:
        return failed("Bounded nonlinear least squares did not converge")

    # Interpolate from the nearer face to retain precision near either boundary.
    position = np.where(best.x <= 0.5, lower + best.x * extent, upper - (1.0 - best.x) * extent)
    x, y = map(float, position)
    with np.errstate(over="ignore", invalid="ignore"):
        delta = (x, y) - xy
        errors = np.hypot(delta[:, 0], delta[:, 1]) - ranges
    if not workspace_bounds.contains(x, y) or not np.isfinite(errors).all():
        return failed("Bounded position or residuals could not be represented in meters")

    return BoundedMultilaterationResult(
        valid=True,
        x=x,
        y=y,
        anchor_ids_used=ids,
        range_residuals_m=dict(zip(ids, map(float, errors))),
        range_rmse_m=math.hypot(*map(float, errors / math.sqrt(count))),
        optimization_converged=True,
        workspace_bounds=workspace_bounds,
        on_workspace_boundary=workspace_bounds.on_boundary(x, y),
    )
