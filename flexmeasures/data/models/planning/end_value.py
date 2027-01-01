"""What the stock left at the end of a schedule is worth.

A schedule that gives no value to the energy left at the end of its horizon sells or uses it all before then.
Here, we estimate that value from a typical period after the horizon:
the last day of the schedule, at known prices or else those of the last day of known prices, :data:`NUMBER_OF_DAYS` times over.
We plan that period for the whole site at once, as a linear problem, from a number of fill levels.
Devices can split their time between their operation modes there, each at its own efficiency, but the minimum power of a mode does not count.
At each fill level, the shadow price of a stock is what one more unit of it at the end of the schedule would save after the horizon.
All stocks are filled alike, so devices that could serve the same demand share its value, rather than each of them counting it in full.

The value of a unit falls as the stock fills up:
the first units replace the most expensive consumption after the horizon, and the last ones may find no use at all.
A single value for every unit would instead switch the preference from an empty to a full stock at some price.
"""

from __future__ import annotations

from dataclasses import dataclass, field, fields

import numpy as np
import pandas as pd

from flexmeasures.data.models.planning import (
    Commitment,
    FlowCommitment,
    StockCommitment,
    extract_devices,
)
from flexmeasures.data.models.planning.scheduling_problem import (
    DeviceBounds,
    PowerBand,
    device_bounds,
    loss_coefficient_arrays,
)

#: The name under which the scheduler reports the value that stocks lost during the schedule.
STOCK_VALUE_NAME = "loss of stock value"
#: The number of days that we look beyond the horizon.
NUMBER_OF_DAYS = 2
#: The number of straight pieces that make up the value of a stock.
NUMBER_OF_PIECES = 5
#: The number of fill levels over which the value of each piece is averaged.
LEVELS_PER_PIECE = 4
#: The price of failing a constraint after the horizon, relative to the highest energy price after the horizon.
#: Constraints are soft there, because a typical period need not be feasible from every fill level.
RELATIVE_BREACH_PRICE = 10
#: How much less energy is worth after the horizon, as a share of its value:
#: at equal prices, using energy during the schedule is preferred over keeping it for a period that we can only guess at.
DISCOUNT = 0.01


@dataclass
class TypicalStock:
    """A stock to value, with its limits after the horizon (one per time step, in MWh)."""

    devices: list[int]
    level_min: float
    level_max: float
    minima: np.ndarray
    maxima: np.ndarray


@dataclass
class TypicalMode:
    """An operation mode of a device whose modes convert at efficiencies of their own (one value per time step each).

    The powers are the most that the mode can consume and produce, both zero or positive.
    """

    consumption: np.ndarray
    production: np.ndarray
    up_efficiency: np.ndarray
    down_efficiency: np.ndarray


@dataclass
class TypicalDeviation:
    """The deviation of the summed power of a set of devices from a quantity, with a price per time step for each direction (per MW)."""

    devices: list[int]
    quantity: np.ndarray
    up_price: np.ndarray
    down_price: np.ndarray
    #: Per device, the share of its power that counts (a device left out counts in full).
    shares: dict[int, float] | None = None


@dataclass
class TypicalPeriod:
    """The site in the period after the horizon."""

    #: The length of a step in hours.
    step: float
    #: The price of missing a constraint (per MWh).
    breach_price: float
    bounds: DeviceBounds
    stocks: dict[int, TypicalStock]
    deviations: list[TypicalDeviation]
    #: Per set of devices, the lowest and highest summed power (per time step), and the share of each device's power that counts (see :class:`TypicalDeviation`).
    power_limits: list[
        tuple[list[int], np.ndarray, np.ndarray, dict[int, float] | None]
    ] = field(default_factory=list)
    coupling_groups: dict[str, list[tuple[int, float]]] = field(default_factory=dict)
    balance_groups: dict[str, list[int]] = field(default_factory=dict)
    #: The operation modes of each device whose modes convert at efficiencies of their own, which then count instead of the device's.
    modes: dict[int, list[TypicalMode]] = field(default_factory=dict)


@dataclass(frozen=True)
class TypicalClock:
    """How the period after the horizon is divided into time steps.

    Its steps last an hour, or as long as those of the schedule if an hour is not a multiple of these.
    """

    end: pd.Timestamp
    resolution: pd.Timedelta

    @property
    def slots_per_step(self) -> int:
        """The number of time slots of the schedule in each step."""
        hour = pd.Timedelta("PT1H")
        return hour // self.resolution if hour % self.resolution == 0 * hour else 1

    @property
    def step(self) -> pd.Timedelta:
        return self.slots_per_step * self.resolution

    @property
    def hours(self) -> float:
        """The number of hours in each step."""
        return self.step / pd.Timedelta("PT1H")

    @property
    def steps_per_day(self) -> int:
        return max(round(pd.Timedelta("P1D") / self.step), 1)

    @property
    def number_of_steps(self) -> int:
        return self.steps_per_day * NUMBER_OF_DAYS

    def repeat_last_day(
        self, values: pd.Series | np.ndarray, how: str = "mean"
    ) -> np.ndarray:
        """Turn the values of the schedule's time slots into values per step after it, by repeating their last day.

        Steps for which the last day has no value get the average of the other steps.

        >>> clock = TypicalClock(pd.Timestamp("2026-01-03T00+01"), pd.Timedelta("PT15M"))
        >>> print(clock.repeat_last_day(np.arange(192.0) // 4)[[0, 23, 24, 47]])
        [24. 47. 24. 47.]
        >>> print(clock.repeat_last_day(np.array([1.0, 1, 1, 1, 3, 3, 3, 3]), how="sum")[-3:])
        [ 8.  4. 12.]
        """
        values = np.asarray(values, dtype=float)
        n_slots, n_day = self.slots_per_step, self.steps_per_day
        n_steps = min(len(values) // n_slots, n_day)
        day = np.full(n_day, np.nan)
        if n_steps == 0:
            # The schedule is shorter than a step.
            day[-1] = values.mean() * (n_slots if how == "sum" else 1)
        else:
            steps = values[len(values) - n_steps * n_slots :].reshape(n_steps, n_slots)
            day[n_day - n_steps :] = getattr(steps, how)(axis=1)
        return np.resize(_fill_with_mean(day), self.number_of_steps)

    def continue_known(self, values: pd.Series) -> np.ndarray:
        """Turn values into values per step after the schedule, using known values where there are any.

        Steps without a known value get the value at the same time of day on the last day with known values.

        :param values: values per time slot, from a day before the end of the schedule (or earlier) until the end of the period after it.
        """
        n_slots, n_day = self.slots_per_step, self.steps_per_day
        slots = pd.date_range(
            self.end - n_day * self.step,
            periods=n_day * (NUMBER_OF_DAYS + 1) * n_slots,
            freq=self.resolution,
        )
        steps = values.reindex(slots).to_numpy(dtype=float).reshape(-1, n_slots)
        steps = steps.mean(axis=1)
        known = np.flatnonzero(~np.isnan(steps))
        if len(known) == 0:
            return np.full(self.number_of_steps, np.nan)
        last = known[-1]
        last_day = np.full(n_day, np.nan)
        for i in range(max(last - n_day + 1, 0), last + 1):
            last_day[i % n_day] = steps[i]
        typical = np.resize(_fill_with_mean(last_day), len(steps))
        return np.where(np.isnan(steps), typical, steps)[n_day:]


def _fill_with_mean(values: np.ndarray) -> np.ndarray:
    known = values[~np.isnan(values)]
    if len(known) == 0:
        return values
    return np.where(np.isnan(values), known.mean(), values)


def typical_deviations(
    commitments: list[Commitment],
    clock: TypicalClock,
    commodity_devices: dict[str, list[int]],
    max_price: float,
    energy_prices: dict[str, tuple[np.ndarray, np.ndarray]],
) -> list[TypicalDeviation]:
    """Turn the flow commitments of a schedule into those after its horizon.

    Commitments that price only their largest deviation (such as a peak) are left out,
    because what they charge after the horizon depends on the largest deviation before it.

    :param commodity_devices: the devices of each commodity.
    :param max_price:     the highest price to use (per MWh), so that no contract makes a stock worth more than the energy it holds could reasonably save.
    :param energy_prices: per commodity, the prices for consuming and producing after the horizon (per MWh), which replace those of the schedule.
    """
    deviations = []
    all_devices = [d for devices in commodity_devices.values() for d in devices]
    for c in commitments:
        if not isinstance(c, FlowCommitment) or c._type != "each":
            continue
        if (
            c.provenance == "scheduler"
            and isinstance(c.commodity, str)
            and c.name == f"{c.commodity} net energy"
        ):
            up, down = (price * clock.hours for price in energy_prices[c.commodity])
        else:
            up, down = (
                clock.repeat_last_day(prices, how="sum")
                for prices in (c.upwards_deviation_price, c.downwards_deviation_price)
            )
        limit = max_price * clock.hours
        up, down = np.clip(up, -limit, limit), np.clip(down, -limit, limit)
        quantity = clock.repeat_last_day(c.quantity)
        devices = extract_devices(c.device.iloc[:1])
        if devices:
            labels = c.device_group.loc[devices]
            device_sets = [list(g.index) for _, g in labels.groupby(labels, sort=False)]
        else:
            # A commitment without devices pertains to all devices, or to those of its commodity.
            device_sets = [commodity_devices.get(c.commodity) or all_devices]
        # Where producing pays better than consuming costs, the problem would be unbounded or need binaries: meet halfway.
        middle = (up + down) / 2
        up, down = np.where(up < down, middle, up), np.where(up < down, middle, down)
        deviations += [
            TypicalDeviation(device_set, quantity, up, down, c.device_share)
            for device_set in device_sets
        ]
    return deviations


class _Rows:
    """Collects the rows of a linear problem."""

    def __init__(self):
        self.starts, self.columns, self.coefficients = [0], [], []
        self.lower, self.upper = [], []

    def add(self, terms: list[tuple[int, float]], lower: float, upper: float) -> int:
        self.columns += [column for column, _ in terms]
        self.coefficients += [coefficient for _, coefficient in terms]
        self.starts.append(len(self.columns))
        self.lower.append(lower)
        self.upper.append(upper)
        return len(self.lower) - 1


class _Columns:
    """Collects the variables of a linear problem."""

    def __init__(self):
        self.lower, self.upper, self.cost = [], [], []

    def add(self, lower: float, upper: float, cost: float = 0) -> int:
        self.lower.append(lower)
        self.upper.append(upper)
        self.cost.append(cost)
        return len(self.lower) - 1


def value_stocks(  # noqa: C901
    period: TypicalPeriod,
) -> dict[int, tuple[np.ndarray, np.ndarray]] | None:
    """Per stock, what its energy is worth at the start of the given period, as a value (per MWh) for each piece between its breakpoints (in MWh).

    The values never rise with the fill level, and never fall below zero.

    :returns: per stock key, the breakpoints (one more than there are pieces) and the values of the pieces,
              or None if the problem has no solution.
    """
    import highspy

    inf = highspy.kHighsInf
    b = period.bounds
    n_devices, n_steps = b.derivative_max.shape
    breach_price = period.breach_price
    keep, gain = loss_coefficient_arrays(b.efficiency)

    columns, rows = _Columns(), _Rows()

    def slacks(cost: float) -> list[tuple[int, float]]:
        """Two variables that let a row miss its bounds in either direction."""
        return [(columns.add(0, inf, cost), 1.0), (columns.add(0, inf, cost), -1.0)]

    # The power of each device, split into charging (or consuming) and discharging (or producing).
    up = np.empty((n_devices, n_steps), dtype=int)
    down = np.empty((n_devices, n_steps), dtype=int)
    for d, t in np.ndindex(n_devices, n_steps):
        low, high = b.derivative_min[d, t], b.derivative_max[d, t]
        up[d, t] = columns.add(max(low, 0), min(max(high, 0), inf))
        down[d, t] = columns.add(max(-high, 0), min(max(-low, 0), inf))

    def power(
        devices: list[int], t: int, shares: dict[int, float] | None = None
    ) -> list[tuple[int, float]]:
        """The summed power of the devices, each counting for its share (by default in full)."""
        terms = []
        for d in devices:
            share = float((shares or {}).get(d, 1.0))
            terms += [(up[d, t], share), (down[d, t], -share)]
        return terms

    # The same per operation mode, for devices whose modes convert at efficiencies of their own.
    mode_flows = {}
    for d, modes in period.modes.items():
        for t in range(n_steps):
            flows = []
            for total, limits, efficiencies in (
                (
                    up[d, t],
                    [m.consumption[t] for m in modes],
                    [m.up_efficiency[t] for m in modes],
                ),
                (
                    down[d, t],
                    [m.production[t] for m in modes],
                    [
                        -1 / m.down_efficiency[t] if m.production[t] > 0 else 0
                        for m in modes
                    ],
                ),
            ):
                parts = [
                    (columns.add(0, limit), limit, efficiency)
                    for limit, efficiency in zip(limits, efficiencies)
                    if limit > 0
                ]
                rows.add([(total, -1.0)] + [(part, 1.0) for part, *_ in parts], 0, 0)
                if parts:
                    # Together, the modes fill at most the whole step.
                    rows.add([(part, 1 / limit) for part, limit, _ in parts], -inf, 1)
                flows += [(part, efficiency) for part, _, efficiency in parts]
            mode_flows[d, t] = flows

    def stock_changes(d: int, t: int) -> list[tuple[int, float]]:
        """How much of the device's flows ends up in its stock."""
        if d in period.modes:
            return mode_flows[d, t]
        return [
            (up[d, t], b.derivative_up_efficiency[d, t]),
            (down[d, t], -1 / b.derivative_down_efficiency[d, t]),
        ]

    first_rows = {}
    for key, stock in period.stocks.items():
        previous = None
        for t in range(n_steps):
            level = columns.add(-inf, inf)
            terms = [(level, 1.0)] + slacks(breach_price)
            if previous is not None:
                terms.append((previous, -keep[stock.devices[0], t]))
            change = 0.0
            for d in stock.devices:
                factor = gain[stock.devices[0], t] * period.step
                terms += [
                    (column, -factor * rate) for column, rate in stock_changes(d, t)
                ]
                change += factor * b.stock_delta[d, t]
            row = rows.add(terms, change, change)
            if previous is None:
                first_rows[key] = (row, keep[stock.devices[0], t], change)
            rows.add(
                [(level, 1.0), (columns.add(0, inf, breach_price), 1.0)],
                stock.minima[t],
                inf,
            )
            rows.add(
                [(level, 1.0), (columns.add(0, inf, breach_price), -1.0)],
                -inf,
                stock.maxima[t],
            )
            previous = level
    for ports in period.coupling_groups.values():
        for t in range(n_steps):
            flow = columns.add(-inf, inf)
            for d, coefficient in ports:
                rows.add(power([d], t) + [(flow, -coefficient)], 0, 0)
    for devices in period.balance_groups.values():
        for t in range(n_steps):
            rows.add(
                power(devices, t) + slacks(breach_price * period.step),
                0,
                0,
            )
    for devices, low, high, shares in period.power_limits:
        for t in range(n_steps):
            if np.isfinite(low[t]) or np.isfinite(high[t]):
                rows.add(
                    power(devices, t, shares) + slacks(breach_price * period.step),
                    max(low[t], -inf),
                    min(high[t], inf),
                )
    for deviation in period.deviations:
        for t in range(n_steps):
            q = deviation.quantity[t]
            if not np.isfinite(q):
                continue
            up_price, down_price = deviation.up_price[t], deviation.down_price[t]
            if up_price == down_price == 0:
                continue
            rows.add(
                power(deviation.devices, t, deviation.shares)
                + [
                    (columns.add(0, inf, up_price), -1.0),
                    (columns.add(0, inf, -down_price), 1.0),
                ],
                q,
                q,
            )

    lp = highspy.HighsLp()
    lp.num_col_, lp.num_row_ = len(columns.lower), len(rows.lower)
    lp.col_cost_ = np.array(columns.cost, dtype=float)
    lp.col_lower_ = np.array(columns.lower, dtype=float)
    lp.col_upper_ = np.array(columns.upper, dtype=float)
    lp.row_lower_ = np.array(rows.lower, dtype=float)
    lp.row_upper_ = np.array(rows.upper, dtype=float)
    lp.a_matrix_.format_ = highspy.MatrixFormat.kRowwise
    lp.a_matrix_.start_ = np.array(rows.starts, dtype=np.int32)
    lp.a_matrix_.index_ = np.array(rows.columns, dtype=np.int32)
    lp.a_matrix_.value_ = np.array(rows.coefficients, dtype=float)
    h = highspy.Highs()
    h.setOptionValue("output_flag", False)
    h.passModel(lp)

    n_levels = NUMBER_OF_PIECES * LEVELS_PER_PIECE
    values = {key: np.empty(n_levels) for key in period.stocks}
    for i in range(n_levels):
        for key, (row, kept, change) in first_rows.items():
            stock = period.stocks[key]
            fill_level = (i + 0.5) / n_levels
            level = stock.level_min + fill_level * (stock.level_max - stock.level_min)
            h.changeRowBounds(row, kept * level + change, kept * level + change)
        h.run()
        if h.getModelStatus() != highspy.HighsModelStatus.kOptimal:
            return None
        duals = h.getSolution().row_dual
        for key, (row, kept, _) in first_rows.items():
            values[key][i] = -kept * duals[row]

    result = {}
    for key, stock in period.stocks.items():
        pieces = values[key].reshape(NUMBER_OF_PIECES, LEVELS_PER_PIECE).mean(axis=1)
        pieces = np.maximum(np.minimum.accumulate(pieces), 0) * (1 - DISCOUNT)
        result[key] = (
            np.linspace(stock.level_min, stock.level_max, NUMBER_OF_PIECES + 1),
            pieces,
        )
    return result


def reachable_levels(
    soc_at_start: float,
    devices: list[int],
    bounds: DeviceBounds,
    hours_per_slot: float,
) -> tuple[float, float]:
    """The lowest and highest stock (in MWh) that the devices could bring about by the end of the schedule, ignoring losses over time."""
    low = high = soc_at_start
    for d in devices:
        up = bounds.derivative_up_efficiency[d]
        down = bounds.derivative_down_efficiency[d]
        lowest, highest = bounds.derivative_min[d], bounds.derivative_max[d]
        low += hours_per_slot * np.sum(
            np.where(lowest < 0, lowest / down, lowest * up) + bounds.stock_delta[d]
        )
        high += hours_per_slot * np.sum(
            np.where(highest < 0, highest / down, highest * up) + bounds.stock_delta[d]
        )
    return low, high


def typical_bounds(
    device_constraints: list[pd.DataFrame], clock: TypicalClock
) -> tuple[DeviceBounds, DeviceBounds, dict[int, list[TypicalMode]]]:
    """The devices' bounds during the schedule, those after it, and the operation modes after it of devices whose modes convert at efficiencies of their own.

    Operation modes only narrow down the lowest and highest power:
    whether a device can run at a power in between does not matter much for the value of its stock.
    Where modes convert at efficiencies of their own, the bounds during the schedule get the efficiency at which full power moves the stock the fastest.
    """
    during = device_bounds(device_constraints)
    during.stock_delta = np.nan_to_num(during.stock_delta)
    modes: dict[int, list[TypicalMode]] = {}
    for d, constraints in enumerate(device_constraints):
        bands = constraints.attrs.get("operation_modes")
        if bands:
            lows, highs = zip(*(band[:2] for band in bands))
            during.derivative_min[d] = np.maximum(during.derivative_min[d], min(lows))
            during.derivative_max[d] = np.minimum(during.derivative_max[d], max(highs))
            if any(band.has_own_efficiency for band in bands):
                modes[d] = _modes_with_efficiencies(d, bands, during, clock)
    after = DeviceBounds(
        **{
            f.name: np.array(
                [clock.repeat_last_day(values) for values in getattr(during, f.name)]
            )
            for f in fields(DeviceBounds)
        }
    )
    # A stock that loses everything still needs a positive efficiency for its losses to be computed.
    after.efficiency = np.maximum(after.efficiency**clock.slots_per_step, 1e-9)
    return during, after, modes


def _modes_with_efficiencies(
    d: int, bands: list[PowerBand], during: DeviceBounds, clock: TypicalClock
) -> list[TypicalMode]:
    """The operation modes of device ``d`` after the schedule, at the power that its capacity leaves them.

    Also sets the device's efficiencies in the given bounds to those at which it moves its stock the fastest, relative to its full power.
    """
    most_in, most_out = during.derivative_max[d], -during.derivative_min[d]
    modes = []
    fastest_in, fastest_out = np.zeros_like(most_in), np.zeros_like(most_out)
    for band in bands:
        # A mode that needs more power than the device's capacity allows cannot run.
        consumption = np.where(band.min <= most_in, np.minimum(band.max, most_in), 0)
        production = np.where(-band.max <= most_out, np.minimum(-band.min, most_out), 0)
        consumption, production = np.maximum(consumption, 0), np.maximum(production, 0)
        up, down = np.asarray(band.up_efficiency), np.asarray(band.down_efficiency)
        fastest_in = np.maximum(fastest_in, consumption * up)
        lost = np.divide(
            production, down, out=np.zeros_like(production), where=production > 0
        )
        fastest_out = np.maximum(fastest_out, lost)
        modes.append(
            TypicalMode(
                *(
                    clock.repeat_last_day(values)
                    for values in (consumption, production, up, down)
                )
            )
        )
    can_consume, can_produce = most_in > 0, fastest_out > 0
    during.derivative_up_efficiency[d][can_consume] = (
        fastest_in[can_consume] / most_in[can_consume]
    )
    during.derivative_down_efficiency[d][can_produce] = (
        most_out[can_produce] / fastest_out[can_produce]
    )
    return modes


def stock_value_commitments(
    stock_key: int,
    device: int,
    soc_at_start: float,
    breakpoints: np.ndarray,
    values: np.ndarray,
    index: pd.DatetimeIndex,
) -> list[StockCommitment]:
    """Commitments that together charge what the stock at the end of the schedule is worth less than a full stock.

    Each commitment charges the fall in value beyond its breakpoint for every unit the stock falls short of it.
    As the values never rise with the fill level, no commitment needs a binary variable.
    """
    slots_per_hour = pd.Timedelta("PT1H") / index.freq
    commitments = []
    for breakpoint_, value, next_value in zip(
        breakpoints[1:], values, np.append(values[1:], 0)
    ):
        if value - next_value <= 1e-6 * abs(values[0]):
            continue
        price = pd.Series(0.0, index=index)
        price.iloc[-1] = -(value - next_value) / slots_per_hour
        # Without a quantity, a commitment does not apply, which keeps the other time slots out of the problem.
        quantity = pd.Series(np.nan, index=index)
        quantity.iloc[-1] = (breakpoint_ - soc_at_start) * slots_per_hour
        commitments.append(
            StockCommitment(
                name=STOCK_VALUE_NAME,
                quantity=quantity,
                upwards_deviation_price=0,
                downwards_deviation_price=price,
                index=index,
                device=device,
                stock=stock_key,
            )
        )
    return commitments


def value_of_unchanged_stock(commitment: Commitment) -> float:
    """What the given commitment on the value of a stock costs if the stock ends as it started.

    Subtracting this from what the commitment does cost gives the value that the stock lost during the schedule (negative if it gained value).
    """
    return max(commitment.quantity.iloc[-1], 0) * -(
        commitment.downwards_deviation_price.iloc[-1]
    )
