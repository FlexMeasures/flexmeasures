"""What energy is worth to a device whose operation modes convert at efficiencies of their own, for its response curves.

A device that converts at one efficiency per time step values a MW more (or less) by its best exchange with other slots,
so its value of energy is a price that worsens step by step as it moves away from its plan (see :meth:`StorageScheduler._device_energy_values`).
That does not hold for a device whose modes convert differently.
A jump to another mode changes the stock by the difference between what the two modes yield in total, not by the extra power times one efficiency,
and the other slots may have to jump to another mode, too, to make up for it.

So here the device's own cost of a setpoint in one slot is worked out directly:
the least that re-planning its later slots costs, over every mode it can run in there, each at what it really converts at, with the stock within its limits throughout.
It comes from a dynamic program over the stock, backwards over the slots (see :func:`costs_of_later_slots`).
Costs as a function of the stock are piecewise linear, but neither convex nor continuous, as modes leave holes (see :class:`StockCost`).
"""

from __future__ import annotations

import functools
from dataclasses import dataclass
from typing import Callable, NamedTuple

import numpy as np

from flexmeasures.data.models.planning.curve_chain import ConvexPWL

#: Stocks (and powers) this close are the same: float noise.
STOCK_NOISE = 1e-9

#: Stock limits are met within this, which is the solver's own feasibility tolerance.
STOCK_TOLERANCE = 1e-7

#: Costs this close are the same: float noise.
COST_NOISE = 1e-12


#: Costs may be off by this share of the largest cost of a slot, to leave out breakpoints that make no difference (such as those from the tiny slope the scheduler adds to its prices).
COST_SLACK = 1e-8


class ModeOption(NamedTuple):
    """A way to run a device in one slot: a stock change anywhere between ``low`` and ``high``, at a cost that is linear in between."""

    low: float
    high: float
    cost_low: float
    cost_high: float


@dataclass(frozen=True)
class StockCost:
    """A cost as a function of the stock: linear between the breakpoints ``x``, with jumps and holes, and infinite beyond them.

    At a breakpoint, the cost is ``at``, and just left and right of it, ``left`` and ``right``;
    these are infinite where the stock cannot be there.
    """

    x: np.ndarray
    at: np.ndarray
    left: np.ndarray
    right: np.ndarray

    @classmethod
    def point(cls, x: float, cost: float = 0.0) -> StockCost:
        nowhere = np.array([np.inf])
        return cls(np.array([float(x)]), np.array([float(cost)]), nowhere, nowhere)

    @classmethod
    def flat(cls, low: float, high: float) -> StockCost:
        """No cost from ``low`` to ``high``."""
        if high - low <= STOCK_NOISE:
            return cls.point(low)
        return cls(
            np.array([low, high], dtype=float),
            np.zeros(2),
            np.array([np.inf, 0.0]),
            np.array([0.0, np.inf]),
        )

    @functools.cached_property
    def slopes(self) -> np.ndarray:
        """The slope right of each breakpoint (0 where the cost is infinite)."""
        slopes = np.zeros(len(self.x))
        finite = np.isfinite(self.right[:-1])
        rise = self.left[1:][finite] - self.right[:-1][finite]
        slopes[:-1][finite] = rise / np.diff(self.x)[finite]
        return slopes

    def between(self, x: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        """The cost and its slope at stocks that are not on a breakpoint."""
        cell = np.searchsorted(self.x, x, side="right") - 1
        inside = (cell >= 0) & (cell < len(self.x) - 1)
        cell = np.where(inside, cell, 0)
        slope = self.slopes[cell]
        cost = np.where(inside, self.right[cell] + slope * (x - self.x[cell]), np.inf)
        return cost, slope

    def __call__(self, x: np.ndarray) -> np.ndarray:
        """The cost at any stock, on a breakpoint or not."""
        x = np.asarray(x, dtype=float)
        cost = self.between(x)[0]
        above = np.minimum(np.searchsorted(self.x, x), len(self.x) - 1)
        for near in (above, np.maximum(above - 1, 0)):
            cost = np.where(
                np.abs(self.x[near] - x) <= STOCK_NOISE,
                np.minimum(cost, self.at[near]),
                cost,
            )
        return cost

    def rescaled(self, scale: float, shift: float) -> StockCost:
        """``z -> self(scale * z + shift)``, for a positive scale."""
        return StockCost((self.x - shift) / scale, self.at, self.left, self.right)

    def shifted(self, change: float) -> StockCost:
        return StockCost(self.x + change, self.at, self.left, self.right)

    def thinned(self, slack: float) -> StockCost:
        """The same cost without the breakpoints whose removal changes it by no more than ``slack``."""
        cost = self
        while len(cost.x) > 2:
            x, at = cost.x, cost.at
            with np.errstate(invalid="ignore"):
                smooth = (np.abs(cost.left - at) <= COST_NOISE) & (
                    np.abs(cost.right - at) <= COST_NOISE
                )
            # The line between the neighbours of each breakpoint.
            share = (x[1:-1] - x[:-2]) / (x[2:] - x[:-2])
            start, end = cost.right[:-2], cost.left[2:]
            drop = np.zeros(len(x), dtype=bool)
            with np.errstate(invalid="ignore"):
                line = start + share * (end - start)
                drop[1:-1] = smooth[1:-1] & (np.abs(line - at[1:-1]) <= slack)
            # Two neighbours cannot go at once: of each row of breakpoints to drop, drop every other one.
            index = np.arange(len(x))
            row_start = np.maximum.accumulate(np.where(drop, -1, index))
            drop &= (index - row_start) % 2 == 1
            if not drop.any():
                break
            keep = ~drop
            cost = StockCost(x[keep], at[keep], cost.left[keep], cost.right[keep])
        return cost

    def on_cells(self, grid: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        """The cost at the start and the end of each cell of a grid that holds this cost's breakpoints."""
        middle = 0.5 * (grid[:-1] + grid[1:])
        cost, slope = self.between(middle)
        half = 0.5 * np.diff(grid)
        return cost - slope * half, cost + slope * half

    def restricted(self, low: float, high: float) -> StockCost | None:
        """The same cost, infinite beyond ``low`` and ``high``, or None if nothing is left."""
        if self.x[0] >= low and self.x[-1] <= high:
            return self
        grid = _merge([self.x, np.array([low, high])])
        grid = grid[(grid >= low - STOCK_NOISE) & (grid <= high + STOCK_NOISE)]
        if len(grid) == 0:
            return None
        return _assemble(grid, self(grid), [self.on_cells(grid)])

    def plus_constant(self, cost: float) -> StockCost:
        return StockCost(self.x, self.at + cost, self.left + cost, self.right + cost)

    def plus(self, cost: Callable, bends: np.ndarray) -> StockCost:
        """The sum with a continuous piecewise-linear cost, which bends at ``bends``."""
        bends = bends[(bends > self.x[0]) & (bends < self.x[-1])]
        grid = _merge([self.x, bends])
        start, end = self.on_cells(grid)
        extra = cost(grid)
        return StockCost(
            grid,
            self(grid) + extra,
            np.concatenate([[np.inf], end + extra[1:]]),
            np.concatenate([start + extra[:-1], [np.inf]]),
        )

    def raised_to(self, floor: Callable, bends: np.ndarray) -> StockCost:
        """The same cost, but nowhere below a continuous piecewise-linear one, which bends at ``bends``."""
        grid = _merge([self.x, bends[(bends > self.x[0]) & (bends < self.x[-1])]])
        start, end = self.on_cells(grid)
        lowest = floor(grid)
        gap_start, gap_end = start - lowest[:-1], end - lowest[1:]
        crosses = (
            np.isfinite(gap_start)
            & (np.minimum(gap_start, gap_end) < -COST_NOISE)
            & (np.maximum(gap_start, gap_end) > COST_NOISE)
        )
        part = gap_start[crosses] / (gap_start[crosses] - gap_end[crosses])
        grid = _merge([grid, grid[:-1][crosses] + part * np.diff(grid)[crosses]])
        start, end = self.on_cells(grid)
        lowest = floor(grid)
        return _simplified(
            StockCost(
                grid,
                np.maximum(self(grid), lowest),
                np.concatenate([[np.inf], np.maximum(end, lowest[1:])]),
                np.concatenate([np.maximum(start, lowest[:-1]), [np.inf]]),
            )
        )


def _merge(breakpoints: list[np.ndarray]) -> np.ndarray:
    """All breakpoints, sorted, without those within float noise of the one before them."""
    grid = np.unique(np.concatenate(breakpoints))
    return grid[np.concatenate([[True], np.diff(grid) > STOCK_NOISE])]


def _assemble(
    grid: np.ndarray, at: np.ndarray, lines: list[tuple[np.ndarray, np.ndarray]]
) -> StockCost | None:
    """The least of several costs, each linear on every cell of the grid, given at the start and end of each cell, or None if it is infinite everywhere."""
    lines = list(lines)
    start, end = lines.pop(0)
    while lines:
        other_start, other_end = lines.pop(0)
        with np.errstate(invalid="ignore"):
            gap_start, gap_end = other_start - start, other_end - end
            crosses = (
                np.isfinite(gap_start)
                & np.isfinite(gap_end)
                & (np.minimum(gap_start, gap_end) < -COST_NOISE)
                & (np.maximum(gap_start, gap_end) > COST_NOISE)
            )
        cells = np.flatnonzero(crosses)
        part = gap_start[cells] / (gap_start[cells] - gap_end[cells])
        cut = grid[cells] + part * (grid[cells + 1] - grid[cells])
        # A crossing right at the edge of a cell leaves nothing to cut.
        within = (cut - grid[cells] > STOCK_NOISE) & (
            grid[cells + 1] - cut > STOCK_NOISE
        )
        cells, part, cut = cells[within], part[within], cut[within]
        if len(cells):
            # Where two lines cross within a cell, the cell is cut in two.
            value = start[cells] + part * (end[cells] - start[cells])
            grid = np.insert(grid, cells + 1, cut)
            at = np.insert(at, cells + 1, value)

            def cut_line(line_start, line_end):
                middle = line_start[cells] + part * (
                    line_end[cells] - line_start[cells]
                )
                return (
                    np.insert(line_start, cells + 1, middle),
                    np.insert(line_end, cells, middle),
                )

            with np.errstate(invalid="ignore"):
                start, end = cut_line(start, end)
                other_start, other_end = cut_line(other_start, other_end)
                lines = [
                    tuple(np.where(np.isnan(v), np.inf, v) for v in cut_line(*line))
                    for line in lines
                ]
        lower = _add(other_start, other_end) < _add(start, end)
        start = np.where(lower, other_start, start)
        end = np.where(lower, other_end, end)
    left = np.concatenate([[np.inf], end])
    right = np.concatenate([start, [np.inf]])
    at = np.minimum(at, np.minimum(left, right))
    return _simplified(StockCost(grid, at, left, right))


def _add(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    return np.where(np.isfinite(a) & np.isfinite(b), a + b, np.inf)


def _simplified(cost: StockCost) -> StockCost | None:
    """Without the breakpoints the cost runs straight through, and those where the stock cannot be."""
    finite_left, finite_right = np.isfinite(cost.left), np.isfinite(cost.right)
    keep = np.isfinite(cost.at) | finite_left | finite_right
    inner = finite_left & finite_right
    with np.errstate(invalid="ignore"):
        inner &= np.abs(cost.left - cost.at) <= COST_NOISE
        inner &= np.abs(cost.right - cost.at) <= COST_NOISE
    slopes = cost.slopes
    before = np.concatenate([[0.0], slopes[:-1]])
    inner &= np.abs(slopes - before) <= 1e-9 * np.maximum(1.0, np.abs(slopes))
    keep &= ~inner
    if not keep.any():
        return None
    x, at = cost.x[keep], cost.at[keep]
    return StockCost(x, at, cost.left[keep], cost.right[keep])


def least_cost(costs: list[StockCost | None]) -> StockCost | None:
    """The least of several costs."""
    costs = [cost for cost in costs if cost is not None]
    if not costs:
        return None
    if len(costs) == 1:
        return costs[0]
    grid = _merge([cost.x for cost in costs])
    at = functools.reduce(np.minimum, [cost(grid) for cost in costs])
    return _assemble(grid, at, [cost.on_cells(grid) for cost in costs])


def _range_minimum(values: np.ndarray, first: np.ndarray, last: np.ndarray):
    """The minimum of ``values[first:last]`` for each pair of indices (inf where that is empty)."""
    table = [values]
    width = 1
    while 2 * width <= len(values):
        table.append(np.minimum(table[-1][:-width], table[-1][width:]))
        width *= 2
    length = last - first
    result = np.full(len(first), np.inf)
    level = np.zeros(len(first), dtype=int)
    filled = length > 0
    level[filled] = np.floor(np.log2(length[filled])).astype(int)
    for k, minima in enumerate(table):
        here = filled & (level == k)
        result[here] = np.minimum(minima[first[here]], minima[last[here] - 2**k])
    return result


def _after_option(cost: StockCost, option: ModeOption) -> StockCost | None:
    """The least cost of reaching each stock ``S``, by a stock change ``s`` of the option from a stock ``S - s``."""
    low, high, cost_low, cost_high = option
    if high - low <= STOCK_NOISE:
        return cost.shifted(low).plus_constant(min(cost_low, cost_high))
    slope = (cost_high - cost_low) / (high - low)
    grid = _merge([cost.x + low, cost.x + high])

    # The option starts from a stock between S - high and S - low: at either end of that window, or at a breakpoint within it.
    def at_window_end(change: float, change_cost: float):
        shifted = cost.shifted(change)
        start, end = shifted.on_cells(grid)
        return (start + change_cost, end + change_cost), shifted(grid) + change_cost

    low_line, low_at = at_window_end(low, cost_low)
    high_line, high_at = at_window_end(high, cost_high)
    tilted = cost.at - slope * cost.x

    def from_breakpoint(stock: np.ndarray) -> np.ndarray:
        first = np.searchsorted(cost.x, stock - high - STOCK_NOISE)
        last = np.searchsorted(cost.x, stock - low + STOCK_NOISE, side="right")
        return _range_minimum(tilted, first, last)

    middle = from_breakpoint(0.5 * (grid[:-1] + grid[1:]))
    offset = cost_low - slope * low
    breakpoint_line = (
        middle + slope * grid[:-1] + offset,
        middle + slope * grid[1:] + offset,
    )
    at = np.minimum(
        np.minimum(low_at, high_at), from_breakpoint(grid) + slope * grid + offset
    )
    return _assemble(grid, at, [low_line, high_line, breakpoint_line])


def cost_scale(options: list[list[ModeOption]]) -> float:
    """The largest cost (or saving) of running the device in one slot."""
    return max(
        max(abs(option.cost_low), abs(option.cost_high))
        for slot in options
        for option in slot
    )


def costs_of_later_slots(
    options: list[list[ModeOption]],
    initial: float,
    low: np.ndarray,
    high: np.ndarray,
    kept: np.ndarray,
    changes: np.ndarray,
    counted: np.ndarray,
    soft_costs: list[tuple[Callable, np.ndarray] | None],
    reach: list[tuple[float, float]] | None = None,
) -> list[StockCost | None]:
    """Per slot, the least that all later slots cost, by the stock at the end of the slot (including what that stock itself costs), or None where they cannot keep to the stock limits.

    In slot ``k``, a stock ``u`` becomes ``kept[k] * u + counted[k] * (s + changes[k])``, for a stock change ``s`` of one of the options.

    :param options:     Per slot, the ways to run the device.
    :param initial:     The stock at the start.
    :param low:         Per slot, the least stock at its end.
    :param high:        Per slot, the greatest stock at its end.
    :param kept:        Per slot, the share of the stock that storage losses leave.
    :param changes:     Per slot, the stock change from anything else.
    :param counted:     Per slot, the share of a stock change that storage losses leave.
    :param soft_costs:  Per slot, a continuous piecewise-linear cost of the stock at its end, and where it bends, or None.
    :param reach:       Per slot, the least and greatest stock change that a reaction in that slot can make.
                        That can be more than its options hold, as those keep to the site's capacity where nothing deviates. By default, that of the options.
    """
    n = len(options)
    slack = COST_SLACK * cost_scale(options)
    # Where the stock has no limit, take the least and greatest it can reach.
    low, high = np.array(low, dtype=float), np.array(high, dtype=float)
    least = greatest = initial
    for k in range(n):
        smallest = min(option.low for option in options[k])
        largest = max(option.high for option in options[k])
        if reach is not None:
            smallest, largest = min(smallest, reach[k][0]), max(largest, reach[k][1])
        smallest, largest = smallest + changes[k], largest + changes[k]
        least = kept[k] * least + counted[k] * smallest
        greatest = kept[k] * greatest + counted[k] * largest
        margin = 1e-3 * (greatest - least) + STOCK_NOISE
        low[k] = max(low[k], least - margin)
        high[k] = min(high[k], greatest + margin)

    costs: list[StockCost | None] = [None] * n
    # The stock left at the end of the last slot is worth nothing.
    cost: StockCost | None = StockCost.flat(low[-1], high[-1])
    for k in range(n - 1, -1, -1):
        cost = cost.restricted(low[k], high[k])
        if cost is None:
            break
        if soft_costs[k] is not None:
            cost = cost.plus(*soft_costs[k])
        cost = cost.thinned(slack)
        costs[k] = cost
        # Back over slot ``k``: from the stock at its end to the stock at its start, by the least costly option.
        # In between, stocks are counted before losses, so that the option's stock change counts in full.
        cost = cost.rescaled(counted[k], counted[k] * changes[k])
        cost = least_cost(
            [
                _after_option(
                    cost, ModeOption(-o.high, -o.low, o.cost_high, o.cost_low)
                )
                for o in options[k]
            ]
        )
        if cost is None:
            break
        cost = cost.rescaled(kept[k] / counted[k], 0.0)
    return costs


def _lower_hull(xs: np.ndarray, ys: np.ndarray) -> list[int]:
    """The indices of the points on the lower convex hull of points sorted by ``xs``."""
    hull: list[int] = []
    for i in range(len(xs)):
        while len(hull) > 1:
            a, b = hull[-2], hull[-1]
            if (ys[b] - ys[a]) * (xs[i] - xs[a]) < (ys[i] - ys[a]) * (xs[b] - xs[a]):
                break
            hull.pop()
        hull.append(i)
    return hull


def _convex_stretches(
    xs: np.ndarray, ys: np.ndarray, slack: float
) -> list[tuple[np.ndarray, np.ndarray]]:
    """Cut a continuous piecewise-linear cost into convex ones, as few as can be found from left to right, each at most ``slack`` above it and nowhere below it."""

    def fit(first: int, last: int):
        x, y = xs[first : last + 1], ys[first : last + 1]
        hull = _lower_hull(x, y)
        error = float(np.max(y - np.interp(x, x[hull], y[hull])))
        # Rounded up, so that no setpoint seems to save more than it does.
        return x[hull], y[hull] + (error if error > COST_NOISE else 0.0), error

    stretches = []
    first = 0
    while first < len(xs) - 1:
        # Two points always fit; look for the last point that still does by ever larger steps, and then by halving.
        good, step = first + 1, 1
        bad = len(xs)
        while good < len(xs) - 1:
            last = min(good + step, len(xs) - 1, bad - 1)
            if last <= good:
                break
            if fit(first, last)[2] <= slack:
                good, step = last, 2 * step
            else:
                bad, step = last, max(1, (last - good) // 2)
        x, y, _ = fit(first, good)
        stretches.append((x, y))
        first = good
    return stretches


def _with_shared_ends(pieces: list[ConvexPWL], tolerance: float) -> list[ConvexPWL]:
    """The pieces with ends within the tolerance of each other moved to one place, along the slope of the piece.

    The curve builder takes such ends for one breakpoint, so it would miss what happens in between.
    A piece that is a point stays where it is, as that is a power the device can run at.
    """
    points = {piece.xs[0] for piece in pieces if len(piece.xs) == 1}
    ends = sorted({x for piece in pieces for x in (piece.xs[0], piece.xs[-1])})
    moved: dict[float, float] = {}
    row: list[float] = []
    for x in ends + [np.inf]:
        if row and x - row[0] > tolerance:
            shared = next((end for end in row if end in points), row[-1])
            moved.update({end: end if end in points else shared for end in row})
            row = []
        row.append(x)

    def move(piece: ConvexPWL) -> ConvexPWL:
        low, high = moved[piece.xs[0]], moved[piece.xs[-1]]
        if (low, high) == (piece.xs[0], piece.xs[-1]):
            return piece
        if high - low <= 0:
            best = int(np.argmin(piece.ys))
            return ConvexPWL((low,), (piece.ys[best],))
        xs, ys = np.array(piece.xs), np.array(piece.ys)
        slopes = np.diff(ys) / np.diff(xs)
        inner = (xs > low) & (xs < high)
        inner[[0, -1]] = False
        first, last = np.searchsorted(xs[1:-1], [low, high])
        return ConvexPWL(
            (low, *xs[inner].tolist(), high),
            (
                float(ys[first] + slopes[first] * (low - xs[first])),
                *ys[inner].tolist(),
                float(ys[last] + slopes[last] * (high - xs[last])),
            ),
        )

    return [move(piece) for piece in pieces]


def _with_jumps_for_slivers(
    cost: StockCost, tolerance: float, slack: float
) -> StockCost:
    """The same cost, but with a jump (a hole) wherever it soars or plunges between two breakpoints within the tolerance of each other.

    The curve builder takes such breakpoints for one, so it would miss what happens in between:
    a soft stock limit right next to a hard one, say, which costs a breach price over less than a Wh.
    That is, the cost changes by more there (and by more than ``slack``) than the slopes of the nearest wider stretches on either side account for.
    """
    widths = np.diff(cost.x)
    with np.errstate(invalid="ignore"):
        changes = np.abs(cost.left[1:] - cost.right[:-1])
        slivers = np.flatnonzero((widths <= tolerance) & (changes > slack))
    if not len(slivers):
        return cost
    # The steepest slope among the nearest wider stretches, with none beyond the ends.
    wide = np.flatnonzero(widths > tolerance)
    slopes = np.concatenate([[0.0], np.abs(cost.slopes[wide]), [0.0]])
    after = np.searchsorted(wide, slivers) + 1
    around = np.maximum(slopes[after - 1], slopes[after])
    jumps = slivers[changes[slivers] > around * widths[slivers] + slack]
    left, right = cost.left.copy(), cost.right.copy()
    right[jumps] = np.inf
    left[jumps + 1] = np.inf
    return StockCost(cost.x, cost.at, left, right)


def _without_close_bends(
    xs: np.ndarray, ys: np.ndarray, tolerance: float
) -> tuple[np.ndarray, np.ndarray]:
    """A convex piece without the inner breakpoints within the tolerance of the one before them, or of the end of the piece, as the curve builder takes those for one."""
    kept = [0]
    for i in range(1, len(xs) - 1):
        if xs[i] - xs[kept[-1]] > tolerance and xs[-1] - xs[i] > tolerance:
            kept.append(i)
    kept.append(len(xs) - 1)
    return xs[kept], ys[kept]


def convex_pieces(
    cost: StockCost, tolerance: float, slack: float = 0.0
) -> list[ConvexPWL]:
    """The cost as convex pieces, sorted, which may touch each other: a new piece starts at a jump, after a hole, and where the slope drops.

    :param tolerance:  Pieces no wider than this count as a point.
    :param slack:      Costs this close count as the same, so jumps and drops in slope that make no more difference are smoothed out, by rounding the cost up.
    """
    slack = max(slack, 10 * COST_NOISE)
    cost = _with_jumps_for_slivers(cost, tolerance, slack)
    pieces: list[tuple[np.ndarray, np.ndarray]] = []
    # The stretches without a jump or hole.
    with np.errstate(invalid="ignore"):
        joined = np.abs(cost.left - cost.right) <= slack
    edges = np.flatnonzero(~joined)
    for a, b in zip(edges, edges[1:]):
        if not np.isfinite(cost.right[a]):
            continue
        xs = cost.x[a : b + 1]
        ys = np.maximum(cost.left[a : b + 1], cost.right[a : b + 1])
        ys[0], ys[-1] = cost.right[a], cost.left[b]
        pieces += _convex_stretches(xs, ys, slack)
    # The points that cost less than what is right next to them.
    for i in np.flatnonzero(cost.at < np.minimum(cost.left, cost.right) - COST_NOISE):
        if np.isfinite(cost.at[i]):
            pieces.append((cost.x[i : i + 1], cost.at[i : i + 1]))

    result = []
    for xs, ys in pieces:
        if len(xs) > 1 and xs[-1] - xs[0] <= tolerance:
            best = int(np.argmin(ys))
            xs, ys = xs[best : best + 1], ys[best : best + 1]
        elif len(xs) > 2:
            xs, ys = _without_close_bends(xs, ys, tolerance)
        result.append(ConvexPWL(tuple(xs.tolist()), tuple(ys.tolist())))
    wide = [piece for piece in result if len(piece.xs) > 1]
    points = sorted(
        (piece for piece in result if len(piece.xs) == 1), key=lambda piece: piece.ys
    )
    # A point next to (or on) another piece that costs no more there adds nothing.
    kept = list(wide)
    for point in points:
        x, y = point.xs[0], point.ys[0]
        if not any(
            piece.xs[0] - tolerance <= x <= piece.xs[-1] + tolerance
            and piece(min(max(x, piece.xs[0]), piece.xs[-1])) <= y + COST_NOISE
            for piece in kept
        ):
            kept.append(point)
    return sorted(
        _with_shared_ends(kept, tolerance),
        key=lambda piece: (piece.xs[0], piece.xs[-1]),
    )
