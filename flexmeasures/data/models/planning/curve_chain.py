"""Convex piecewise-linear costs, for response curves that take the devices later in the chain into account.

A device's response curve weighs the connection's cost against its own value of energy (see :meth:`StorageScheduler._response_curve`).
With the other devices held at their plans, the first device in the chain absorbs a deviation even where a later device could absorb it for less.
Folding the later devices into the connection's cost, as the least cost they can make of each connection power,
makes each device's curve its share of the chain's joint optimum, so the client's plain series evaluation gives that optimum.
That least cost is the infimal convolution of the connection's cost with each later device's own cost,
which for convex piecewise-linear costs is a merge of their segments by slope.
"""

from __future__ import annotations

import itertools
import math
from dataclasses import dataclass
from typing import Callable


@dataclass(frozen=True)
class ConvexPWL:
    """A convex piecewise-linear function, by its breakpoints, and its slopes beyond the first and last.

    ``left_slope`` and ``right_slope`` are ``None`` where the domain ends at the first or last breakpoint.
    """

    xs: tuple[float, ...]
    ys: tuple[float, ...]
    left_slope: float | None = None
    right_slope: float | None = None

    def __call__(self, x: float) -> float:
        xs, ys = self.xs, self.ys
        if x < xs[0]:
            if self.left_slope is None:
                return math.inf
            return ys[0] + self.left_slope * (x - xs[0])
        if x > xs[-1]:
            if self.right_slope is None:
                return math.inf
            return ys[-1] + self.right_slope * (x - xs[-1])
        for (x0, y0), (x1, y1) in zip(zip(xs, ys), zip(xs[1:], ys[1:])):
            if x0 <= x <= x1:
                if x1 - x0 <= 0:
                    return min(y0, y1)
                return y0 + (y1 - y0) * (x - x0) / (x1 - x0)
        return ys[-1]

    @property
    def lower(self) -> float:
        return -math.inf if self.left_slope is not None else self.xs[0]

    @property
    def upper(self) -> float:
        return math.inf if self.right_slope is not None else self.xs[-1]


def sample(
    f: Callable[[float], float],
    points: list[float],
    lower: float = -math.inf,
    upper: float = math.inf,
) -> ConvexPWL:
    """The convex piecewise-linear function ``f`` on ``[lower, upper]``, from its values at its breakpoints ``points`` (and the domain's finite ends).

    Beyond the outermost breakpoint on an unbounded side, ``f`` is taken to be linear, with the slope it has one unit further out.
    """
    xs = sorted(
        {x for x in points if lower <= x <= upper}
        | {x for x in (lower, upper) if math.isfinite(x)}
    )
    if not xs:
        xs = [
            0.0 if lower <= 0.0 <= upper else (lower if math.isfinite(lower) else upper)
        ]
    ys = [f(x) for x in xs]
    left = None if math.isfinite(lower) else f(xs[0]) - f(xs[0] - 1.0)
    right = None if math.isfinite(upper) else f(xs[-1] + 1.0) - f(xs[-1])
    return ConvexPWL(tuple(xs), tuple(ys), left, right)


def _segments(f: ConvexPWL, i: int) -> tuple[list, list]:
    """The segments of ``f`` right of its ``i``-th breakpoint (ascending), and left of it (outwards), as ``(length, slope)``."""
    right = [
        (f.xs[k + 1] - f.xs[k], (f.ys[k + 1] - f.ys[k]) / (f.xs[k + 1] - f.xs[k]))
        for k in range(i, len(f.xs) - 1)
        if f.xs[k + 1] > f.xs[k]
    ]
    if f.right_slope is not None:
        right.append((math.inf, f.right_slope))
    left = [
        (f.xs[k] - f.xs[k - 1], (f.ys[k] - f.ys[k - 1]) / (f.xs[k] - f.xs[k - 1]))
        for k in range(i, 0, -1)
        if f.xs[k] > f.xs[k - 1]
    ]
    if f.left_slope is not None:
        left.append((math.inf, f.left_slope))
    return right, left


def infimal_convolution(f: ConvexPWL, g: ConvexPWL) -> ConvexPWL:
    """``h(z) = min over u of f(z - u) + g(u)``, for convex ``f`` and ``g`` that each attain their minimum.

    The minimum of ``h`` lies at the sum of their minimisers, and away from it ``h`` runs through the segments of both, ordered by slope.
    """
    i = min(range(len(f.xs)), key=lambda k: f.ys[k])
    j = min(range(len(g.xs)), key=lambda k: g.ys[k])
    x0, y0 = f.xs[i] + g.xs[j], f.ys[i] + g.ys[j]
    f_right, f_left = _segments(f, i)
    g_right, g_left = _segments(g, j)
    right = sorted(f_right + g_right, key=lambda s: s[1])
    left = sorted(f_left + g_left, key=lambda s: -s[1])
    xs, ys = [x0], [y0]
    right_slope = None
    for length, slope in right:
        if math.isinf(length):
            right_slope = slope
            break
        xs.append(xs[-1] + length)
        ys.append(ys[-1] + slope * length)
    lxs, lys = [x0], [y0]
    left_slope = None
    for length, slope in left:
        if math.isinf(length):
            left_slope = slope
            break
        lxs.append(lxs[-1] - length)
        lys.append(lys[-1] - slope * length)
    return ConvexPWL(
        tuple(lxs[:0:-1] + xs), tuple(lys[:0:-1] + ys), left_slope, right_slope
    )


def reflect(f: ConvexPWL) -> ConvexPWL:
    """``x -> f(-x)``."""
    return ConvexPWL(
        tuple(-x for x in reversed(f.xs)),
        tuple(reversed(f.ys)),
        None if f.right_slope is None else -f.right_slope,
        None if f.left_slope is None else -f.left_slope,
    )


def chain_costs(
    connection_cost: ConvexPWL,
    downstream: list[list[ConvexPWL]],
) -> list[ConvexPWL]:
    """The least cost the later devices can make of each connection power ``z`` (before they move), per combination of their ranges.

    ``downstream`` holds, per later device, its own cost per range as a function of how far it moves from its plan, ``u``
    (its tilt by its value of energy, and any commitment on a group it belongs to).
    For one combination, ``E(z) = min over u of C(z + sum u) + sum g(u)``: the infimal convolution of ``C`` with each ``g`` reflected.
    The least cost over all combinations is the minimum of these (not convex where a device has several modes), so they are returned one by one.
    """
    costs = []
    for combination in itertools.product(*downstream):
        cost = connection_cost
        for g in combination:
            cost = infimal_convolution(cost, reflect(g))
        costs.append(cost)
    return costs or [connection_cost]
