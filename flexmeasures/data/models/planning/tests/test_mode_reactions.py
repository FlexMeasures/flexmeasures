"""Response curves of devices whose operation modes convert at efficiencies of their own.

What a reaction is worth to such a device depends on what each mode yields, in the slot itself and in the slots it trades against.
So the setpoints are checked against searches that know nothing of the scheduler's own way to value energy:
every sequence of modes tried out, or a mixed-integer program of the same site.
Their regret is what the site costs more than if it had reacted optimally, with the rest of the horizon re-planned optimally either way.
"""

from __future__ import annotations

from itertools import product

import numpy as np
import pytest
from scipy.optimize import Bounds, LinearConstraint, milp

from flexmeasures.data.models.planning.mode_exchanges import (
    ModeOption,
    StockCost,
    convex_pieces,
    costs_of_later_slots,
)
from flexmeasures.data.models.planning.storage import StorageScheduler
from flexmeasures.data.models.planning.tests.test_curve_energy_value import _pv_sensor
from flexmeasures.data.models.planning.tests.test_reaction import (
    RESOLUTION,
    START,
    _build_site,
    _compute_reaction,
    _react,
)

#: Run every test in this module under both scheduler backends (see conftest).
RUN_UNDER_EACH_SOLVER = True


@pytest.fixture
def end_values(monkeypatch) -> list[tuple[float, float]]:
    """What the scheduler takes the stock at the end of its last schedule to be worth: per step, a stock (kWh) and the price of ending short of it (EUR/kWh)."""
    value_stocks_at_end = StorageScheduler._value_stocks_at_end
    steps: list[tuple[float, float]] = []

    def record(
        self, start, end, resolution, belief_time, soc_at_start, *args, **kwargs
    ):
        commitments = value_stocks_at_end(
            self, start, end, resolution, belief_time, soc_at_start, *args, **kwargs
        )
        # The slots last an hour, so the quantities are in MWh.
        steps[:] = [
            (
                1000 * (soc_at_start[c.device.iloc[0]] + c.quantity.iloc[-1]),
                -c.downwards_deviation_price.iloc[-1] / 1000,
            )
            for c in commitments
        ]
        return commitments

    monkeypatch.setattr(StorageScheduler, "_value_stocks_at_end", record)
    return steps


#: A heat pump of 1.2 kW yielding 4.2 kW of heat, with a resistive backup heater of 3 kW next to it: per mode, its least and greatest power (kW) and its efficiency.
HEAT_PUMP = [(0, 0, 1), (1.2, 1.2, 3.5), (4.2, 4.2, 7.2 / 4.2)]

#: A heat pump that modulates, and is less efficient at high power.
MODULATING = [(0, 0, 1), (1, 2, 4), (2, 5, 2.5)]

#: A battery that is less efficient at low power, both ways.
BATTERY = [(-5, -1, 0.95), (-1, 1, 0.8), (1, 5, 0.95)]

#: A two-way charger with a minimum power, which is less efficient at low power.
CHARGER = [
    (-4.8, -2.5, 0.95),
    (-2.5, -1.4, 0.8),
    (0, 0, 1),
    (1.4, 2.5, 0.8),
    (2.5, 4.8, 0.95),
]

#: The same charger, with its low-power modes starting at zero and overlapping the better ones.
OVERLAPPING_CHARGER = [
    (-4.8, -1.4, 0.9),
    (-3, 0, 0.7),
    (0, 0, 1),
    (0, 3, 0.7),
    (1.4, 4.8, 0.9),
]

#: Regret that comes from the tiny preferences the scheduler adds to the prices, and from the rounding of its solver (EUR).
REGRET_TOLERANCE = 2e-5


def _operation_modes(modes) -> list[dict]:
    """The modes as a flex-model field, where an efficiency given as a list varies per hour."""

    def percentage(efficiency):
        if not isinstance(efficiency, list):
            return f"{100 * efficiency} %"
        return [
            {
                "start": (START + t * RESOLUTION).isoformat(),
                "duration": "PT1H",
                "value": f"{100 * value} %",
            }
            for t, value in enumerate(efficiency)
        ]

    fields = []
    for low, high, efficiency in modes:
        mode = {}
        if high > 0 or low == high == 0:
            mode["consumption-range"] = [f"{max(low, 0)} kW", f"{high} kW"]
            mode["charging-efficiency"] = percentage(efficiency)
        if low < 0:
            mode["production-range"] = [f"{max(-high, 0)} kW", f"{-low} kW"]
            mode["discharging-efficiency"] = percentage(efficiency)
        fields.append(mode)
    return fields


def _prices(site: dict) -> tuple[list[float], list[float]]:
    """The consumption and production prices, in EUR/MWh."""
    return tuple(
        [1000 * price for price in site[key]]
        for key in ("import_price", "export_price")
    )


def _site_rules(
    db,
    name: str,
    site: dict,
    modes: list,
    before=(),
    after=(),
    flex_context=None,
    **flex_model,
) -> dict:
    """Schedule the site with a device with these operation modes, and maybe others before or after it, and return the reaction rules by sensor ID."""
    asset, power, load, price_fields, end = _build_site(
        db, name, *_prices(site), site["load"], n_hours=len(site["load"])
    )
    usage = [
        {
            "start": (START + t * RESOLUTION).isoformat(),
            "duration": "PT1H",
            "value": f"{value} kW",
        }
        for t, value in enumerate(site["usage"])
    ]
    device = {
        "sensor": power.id,
        "power-capacity": "5 kW",
        "consumption-capacity": "5 kW",
        "production-capacity": f"{max(0, -min(low for low, *_ in modes))} kW",
        "soc-at-start": f"{site['soc_start']} kWh",
        "soc-min": "0 kWh",
        "soc-max": f"{site['soc_max']} kWh",
        "soc-usage": [usage],
        "operation-modes": _operation_modes(modes),
        "react": True,
        **flex_model,
    }
    return _compute_reaction(
        asset,
        power,
        load,
        price_fields,
        end,
        site_power_capacity=f"{site.get('capacity', 100)} kW",
        flex_model=[*before, device, *after],
        flex_context_extra=flex_context,
    )


def _rules(db, name: str, site: dict, modes: list, **flex_model):
    """Schedule the site with one device with these operation modes, and return its reaction rule per slot."""
    (rule,) = _site_rules(db, name, site, modes, **flex_model).values()
    return rule["data"]


def _setpoint(row, load: float) -> float:
    """The setpoint (kW) a client takes from the curve at this load: the reference need not be the forecast load where modes keep the plan from balancing the connection."""
    return 1000 * _react(row, load / 1000 - row["reference"])


def _stock_change(modes: list, mode: int, power: float) -> float:
    efficiency = modes[mode][2]
    return power * efficiency if power > 0 else power / efficiency


def _after_losses(site: dict, stock: float, stock_before: float) -> float:
    """The stock at the end of an hour, given what it would be without losses: a change spread over the hour loses part of what the stock before it does."""
    kept = site.get("kept", 1)
    if kept == 1:
        return stock
    return kept * stock_before + (kept - 1) / np.log(kept) * (stock - stock_before)


def _from_slot(site: dict, modes: list, plan: np.ndarray, t: int) -> dict:
    """The rest of the horizon from slot ``t`` on, with the slots before it run by the plan (kW)."""
    stock = site["soc_start"]
    for power, usage in zip(plan[:t], site["usage"]):
        # Where modes meet, the plan runs in the one that converts best.
        stock_before = stock
        stock += max(
            _stock_change(modes, mode, power)
            for mode, (low, high, _) in enumerate(modes)
            if low - 1e-3 <= power <= high + 1e-3
        )
        stock = _after_losses(site, stock - usage, stock_before)
    rest = {key: site[key][t:] for key in ("load", "import_price", "export_price")}
    return {**site, **rest, "usage": site["usage"][t:], "soc_start": stock}


def _least_costs_by_mode(site: dict, modes: list, deviation: float) -> dict:
    """Per mode of the first slot, the least the horizon costs if the load deviates in that slot, trying every sequence of modes (for modes of one power each)."""
    load = np.array(site["load"], dtype=float)
    load[0] += deviation
    costs: dict = {}
    for sequence in product(range(len(modes)), repeat=len(load)):
        powers = [modes[mode][0] for mode in sequence]
        changes = [_stock_change(modes, *step) for step in zip(sequence, powers)]
        stock, stocks = site["soc_start"], []
        for change, usage in zip(changes, site["usage"]):
            stock = _after_losses(site, stock + change - usage, stock)
            stocks.append(stock)
        if min(stocks) < -1e-3 or max(stocks) > site["soc_max"] + 1e-3:
            continue
        net = load + powers
        prices = np.where(net > 0, site["import_price"], site["export_price"])
        cost = float(net @ prices)
        for level, price in site.get("end_values", ()):
            cost += price * max(level - stock, 0)
        costs[sequence[0]] = min(cost, costs.get(sequence[0], np.inf))
    return costs


def _least_cost(
    site: dict, modes: list, deviation: float, setpoint: float | None = None
) -> float:
    """The least the horizon costs if the load deviates in the first slot, with the device's power there given or free, by a mixed-integer program.

    The stock has to end at the site's ``target`` or higher, if it has one.
    """
    n, m = len(site["load"]), len(modes)
    # Per slot and mode: whether it runs in it, its consumption and its production there; per slot: import, export and the stock at its end.
    on = np.arange(n * m).reshape(n, m)
    consumed, produced = on + n * m, on + 2 * n * m
    bought, sold, stock = np.arange(3 * n).reshape(3, n) + 3 * n * m
    size = 3 * n * m + 3 * n
    cost, lower, upper = np.zeros(size), np.zeros(size), np.full(size, np.inf)
    cost[bought], cost[sold] = site["import_price"], -np.array(site["export_price"])
    # A given setpoint may miss a stock limit by a fraction of a Wh, as a schedule may.
    slack = 0 if setpoint is None else 2e-4
    upper[on], upper[stock], lower[stock] = 1, site["soc_max"] + slack, -slack
    lower[stock[-1]] = site.get("target", 0) - slack
    rows, least, most = [], [], []

    def constrain(terms: list, low: float, high: float):
        row = np.zeros(size)
        for variables, factors in terms:
            row[variables] += factors
        rows.append(row)
        least.append(low)
        most.append(high)

    for k in range(n):
        up = np.array([e[k] if isinstance(e, list) else e for *_, e in modes])
        load = site["load"][k] + (0 if k else deviation)
        constrain([(on[k], 1)], 1, 1)
        for b, (low, high, _) in enumerate(modes):
            flow = [(consumed[k, b], 1), (produced[k, b], -1)]
            constrain(flow + [(on[k, b], -low)], 0, np.inf)
            constrain(flow + [(on[k, b], -high)], -np.inf, 0)
            # No consuming and producing at once: that would burn energy.
            constrain([(consumed[k, b], 1), (on[k, b], -max(high, 0))], -np.inf, 0)
            constrain([(produced[k, b], 1), (on[k, b], min(low, 0))], -np.inf, 0)
        power = [(consumed[k], 1), (produced[k], -1)]
        constrain(power + [(bought[k], -1), (sold[k], 1)], -load, -load)
        before = [(stock[k - 1], -1)] if k else []
        rhs = (0 if k else site["soc_start"]) - site["usage"][k]
        flows = [(consumed[k], -up), (produced[k], 1 / up)]
        constrain([(stock[k], 1), *before, *flows], rhs, rhs)
        if k == 0 and setpoint is not None:
            constrain(power, setpoint - 1e-7, setpoint + 1e-7)
    for level, price in site.get("end_values", ()):
        short = len(cost)
        cost, lower, upper = (
            np.append(cost, price),
            np.append(lower, 0),
            np.append(upper, np.inf),
        )
        rows = [np.append(row, 0) for row in rows]
        size += 1
        constrain([(stock[-1], 1), (short, 1)], level, np.inf)
    result = milp(
        cost,
        integrality=np.isin(np.arange(size), on),
        bounds=Bounds(lower, upper),
        constraints=LinearConstraint(np.array(rows), least, most),
        options={"mip_rel_gap": 1e-9},
    )
    return result.fun if result.status == 0 else np.inf


def _random_site(seed: int, usage: list[float], **site) -> dict:
    """Four hours with a random load (or surplus), prices and use of the stock."""
    rng = np.random.default_rng(seed)
    n = 4
    return {
        "load": rng.uniform(-5, 3, n).round(1).tolist(),
        "import_price": rng.uniform(0.15, 0.45, n).round(2).tolist(),
        "export_price": rng.uniform(0.0, 0.14, n).round(2).tolist(),
        "usage": rng.choice(usage, n).tolist(),
        **site,
    }


DEVIATIONS = [-6, -3.3, -1.7, -0.6, 0, 0.7, 1.3, 2.9, 4.6, 6.4]


@pytest.mark.parametrize("kept", [1, 0.9], ids=["without losses", "with losses"])
@pytest.mark.parametrize("seed", range(8))
def test_heat_pump_reacts_as_well_as_the_best_sequence_of_modes(
    app, db, end_values, seed, kept
):
    """In every slot and for every deviation, a heat pump with a backup heater switches to the mode that costs the least, over every way to run the later slots."""
    site = _random_site(
        seed, usage=[0, 2, 4.2, 5.7], soc_start=6, soc_max=14, kept=kept
    )
    data = _rules(
        db,
        f"Heat pump reacting ({seed})",
        site,
        HEAT_PUMP,
        **{"storage-efficiency": f"{100 * kept} %"},
    )
    site["end_values"] = end_values
    powers = [low for low, *_ in HEAT_PUMP]
    for t, (_, row) in enumerate(data.iterrows()):
        rest = _from_slot(site, HEAT_PUMP, 1000 * data["p"].to_numpy(), t)
        for deviation in DEVIATIONS:
            setpoint = _setpoint(row, site["load"][t] + deviation)
            mode = int(np.argmin([abs(power - setpoint) for power in powers]))
            assert setpoint == pytest.approx(powers[mode], abs=1e-3)
            costs = _least_costs_by_mode(rest, HEAT_PUMP, deviation)
            assert mode in costs, "the rest of the horizon must be able to make up"
            assert costs[mode] - min(costs.values()) < REGRET_TOLERANCE, (t, deviation)


@pytest.mark.parametrize(
    "modes, usage, stock",
    [
        (MODULATING, [0, 3, 6, 9], dict(soc_start=8, soc_max=20)),
        (BATTERY, [0], dict(soc_start=5, soc_max=10)),
    ],
    ids=["modulating heat pump", "battery"],
)
@pytest.mark.parametrize("seed", [0, 1, 2, 3, 10])
def test_modulating_modes_react_as_well_as_the_best_plan(
    app, db, end_values, modes, usage, stock, seed
):
    """Where modes leave the power free within a range, the setpoint costs no more than any other, within its mode or in another one."""
    site = _random_site(seed, usage=usage, **stock)
    name = f"Modulating {len(usage)} ({seed})"
    data = _rules(db, name, site, modes)
    site["end_values"] = end_values
    for t, (_, row) in enumerate(data.iterrows()):
        rest = _from_slot(site, modes, 1000 * data["p"].to_numpy(), t)
        for deviation in DEVIATIONS[::2]:
            setpoint = _setpoint(row, site["load"][t] + deviation)
            best = _least_cost(rest, modes, deviation)
            cost = _least_cost(rest, modes, deviation, setpoint)
            assert cost - best < REGRET_TOLERANCE, (t, deviation, setpoint)


@pytest.mark.parametrize("kind", ["plain", "varying", "overlapping", "with a target"])
@pytest.mark.parametrize("seed", range(6))
def test_charger_reacts_as_well_as_the_best_plan(
    app, db, request, end_values, kind, seed
):
    """A two-way charger with holes next to zero gets setpoints that cost no more than any other, also with a stock near one of its limits, or with a target for it.

    Every slot's curve is checked for missing breakpoints, too (see conftest).
    """
    rng = np.random.default_rng(seed)
    some_stock, other_stock = rng.uniform(0, 12, 2).round(1).tolist()
    soc_start = [0.6, 11.5, some_stock, other_stock][seed % 4]
    site = _random_site(seed, usage=[0], soc_start=soc_start, soc_max=12)
    modes = OVERLAPPING_CHARGER if kind == "overlapping" else CHARGER
    flex_model = {}
    if kind == "varying":
        modes = [
            (low, high, rng.uniform(0.6, 1, 4).round(2).tolist() if low or high else 1)
            for low, high, _ in CHARGER
        ]
    elif kind == "with a target":
        target = np.clip(soc_start + rng.uniform(-3, 6), 0, 12).round(1)
        site["target"] = float(target)
        # Without a value for what is left after it, the plan ends right at the target, where the cost of the stock soars within a watt.
        request.getfixturevalue("no_value_after_the_schedule")
        end = START + len(site["load"]) * RESOLUTION
        flex_model["soc-minima"] = [
            {"datetime": end.isoformat(), "value": f"{target} kWh"}
        ]
    data = _rules(db, f"Charger {kind} ({seed})", site, modes, **flex_model)
    site["end_values"] = end_values
    for deviation in DEVIATIONS:
        setpoint = _setpoint(data.iloc[0], site["load"][0] + deviation)
        best = _least_cost(site, modes, deviation)
        assert np.isfinite(best), "some plan must meet the target"
        cost = _least_cost(site, modes, deviation, setpoint)
        assert cost - best < REGRET_TOLERANCE, (deviation, setpoint)


def test_charger_planned_at_the_site_capacity_uses_room_that_opens_up(
    app, db, no_value_after_the_schedule
):
    """A charger that the site's capacity holds back in the plan charges faster once the load drops, although its plan could not have filled the stock that far."""
    site = dict(
        load=[7.5, 3.4, 5.6],
        import_price=[0.065, 0.18, 0.126],
        export_price=[0, 0.043, -0.068],
        usage=[0, 0, 0],
        soc_start=0.6,
        soc_max=12,
        capacity=12,
    )
    row = _rules(db, "Charger at the site capacity", site, CHARGER).iloc[0]
    assert 1000 * row["p"] == pytest.approx(4.5), "the capacity binds in the plan"
    for deviation, expected in [(-0.1, 4.6), (-0.2, 4.7), (-0.3, 4.8), (-3, 4.8)]:
        setpoint = _setpoint(row, site["load"][0] + deviation)
        assert setpoint == pytest.approx(expected, abs=2e-3), deviation
        # Here, the capacity does not bind in the least costly plan, so the program can leave it out.
        if deviation <= -0.3:
            best = _least_cost(site, CHARGER, deviation)
            cost = _least_cost(site, CHARGER, deviation, setpoint)
            assert cost - best < REGRET_TOLERANCE, deviation


def test_charger_kept_off_by_the_site_capacity_uses_room_that_opens_up(
    app, db, end_values
):
    """A charger whose least power does not fit within the site's capacity in the plan discharges once the load rises, although that saves more than its plan could."""
    site = dict(
        load=[-11.3, -3.5, 7.7],
        import_price=[0.273, 0.039, 0.208],
        export_price=[0.178, -0.096, 0.2],
        usage=[0, 0, 0],
        soc_start=7.1,
        soc_max=12,
        capacity=12,
    )
    row = _rules(db, "Charger kept off", site, CHARGER).iloc[0]
    assert 1000 * row["p"] == pytest.approx(0, abs=1e-3), "1.4 kW does not fit"
    site["end_values"] = end_values
    # Here, the program can leave the capacity out: it does not bind in the later hours, nor in the first one once the load rises this far.
    for deviation in (4.1, 5, 8):
        setpoint = _setpoint(row, site["load"][0] + deviation)
        best = _least_cost(site, CHARGER, deviation)
        cost = _least_cost(site, CHARGER, deviation, setpoint)
        assert cost - best < REGRET_TOLERANCE, (deviation, setpoint)


@pytest.mark.parametrize("hard", [True, False], ids=["hard", "breach-priced"])
def test_charger_with_one_efficiency_kept_off_by_the_site_capacity_uses_room_that_opens_up(
    app, db, end_values, hard
):
    """The same goes for a charger that converts at one efficiency, in whatever mode, and for a capacity with a breach price."""
    site = dict(
        load=[7.5, 3.4, 5.6],
        import_price=[0.065, 0.18, 0.126],
        export_price=[0, 0.043, -0.068],
        usage=[0, 0, 0],
        soc_start=0.6,
        soc_max=12,
        capacity=8.7 if hard else 100,
    )
    modes = [(low, high, 1 if low == high == 0 else 0.9) for low, high, _ in CHARGER]
    fields = [
        {field: value for field, value in mode.items() if field.endswith("range")}
        for mode in _operation_modes(modes)
    ]
    (rule,) = _site_rules(
        db,
        f"Charger with one efficiency kept off ({hard})",
        site,
        modes,
        flex_context=None if hard else {"site-consumption-capacity": "8.7 kW"},
        **{
            "operation-modes": fields,
            "charging-efficiency": "90 %",
            "discharging-efficiency": "90 %",
        },
    ).values()
    row = rule["data"].iloc[0]
    assert 1000 * row["p"] == pytest.approx(0, abs=1e-3), "1.4 kW does not fit"
    assert _setpoint(row, 7.4) == pytest.approx(0, abs=1e-3), "nor does it here"
    site["end_values"] = end_values
    # Here, the program can leave the capacity out: it does not bind in the later hours, nor in the first one once the load drops this far.
    for deviation in (-3.7, -5, -6):
        setpoint = _setpoint(row, site["load"][0] + deviation)
        best = _least_cost(site, modes, deviation)
        cost = _least_cost(site, modes, deviation, setpoint)
        assert cost - best < REGRET_TOLERANCE, (deviation, setpoint)


def test_heat_pump_reaction_moves_a_later_hour_to_another_mode(
    app, db, no_value_after_the_schedule
):
    """A surplus makes the heat pump run its backup now, so that a later hour that was to run the compressor can stay off.

    Two hours use 4.2 kWh of heat each, from an empty buffer, which the compressor covers in either hour at 1.2 kWh.
    The backup adds 3 kWh of heat for 3 kWh of electricity: not enough to skip the second hour's compressor, unless the buffer holds the 1.2 kWh missing.
    """
    site = dict(
        load=[0, 0],
        import_price=[0.30, 0.40],
        export_price=[0.05, 0.05],
        usage=[4.2, 4.2],
        soc_start=1.2,
        soc_max=10,
    )
    data = _rules(db, "Heat pump moving a later hour", site, HEAT_PUMP)
    np.testing.assert_allclose(1000 * data["p"], [1.2, 1.2], atol=1e-3)
    row = data.iloc[0]
    # Running the backup now, for 3 kWh more, saves 1.2 kWh at 0.40 EUR/kWh later (0.48 EUR).
    # With a surplus of 1.2 kW + x, those 3 kWh cost 0.05 EUR/kWh for x and 0.30 for the rest: 0.48 EUR where x is 1.68.
    assert _setpoint(row, -2.87) == pytest.approx(1.2, abs=1e-3)
    assert _setpoint(row, -2.89) == pytest.approx(4.2, abs=1e-3)
    # Off is not an option: the buffer falls short.
    assert _setpoint(row, 10) == pytest.approx(1.2, abs=1e-3)


def test_heat_pump_fills_up_to_a_soft_minimum_when_the_sun_is_out(app, db):
    """A soft stock minimum is worth its breach price: too little to import for, but enough to use a surplus for."""
    site = dict(
        load=[0],
        import_price=[0.30],
        export_price=[0.05],
        usage=[0],
        soc_start=0,
        soc_max=10,
    )
    (rule,) = _site_rules(
        db,
        "Heat pump and a soft minimum",
        site,
        HEAT_PUMP,
        flex_context={"soc-minima-breach-price": "0.04 EUR/kWh"},
        **{
            "soc-minima": [
                {"datetime": (START + RESOLUTION).isoformat(), "value": "3 kWh"}
            ]
        },
    ).values()
    row = rule["data"].iloc[0]
    assert 1000 * row["p"] == pytest.approx(0, abs=1e-3)
    assert _setpoint(row, 0) == pytest.approx(0, abs=1e-3)
    assert _setpoint(row, -1.2) == pytest.approx(1.2, abs=1e-3)


def test_plan_is_kept_where_later_hours_cannot_make_up(
    app, db, no_value_after_the_schedule
):
    """In the last hour, less heat than used cannot be made up for, and more is worth nothing."""
    site = dict(
        load=[0],
        import_price=[0.30],
        export_price=[0.05],
        usage=[4.2],
        soc_start=0,
        soc_max=10,
    )
    row = _rules(db, "Heat pump in its last hour", site, HEAT_PUMP).iloc[0]
    for load in (-10, 0, 10):
        assert _setpoint(row, load) == pytest.approx(1.2, abs=1e-3)


@pytest.mark.parametrize("seed", [2, 5])
def test_mode_that_converts_like_the_device_gets_the_same_curve(app, db, seed):
    """Stating the device's efficiency on a mode that spans its whole power range changes nothing about its reaction in the first hour.

    That goes where the battery keeps to charging or to discharging: values per MW take the efficiency of the planned direction beyond zero power, too.
    """
    rng = np.random.default_rng(seed)
    site = dict(
        load=[0.5, 20, 20, 20],
        import_price=rng.uniform(0.15, 0.45, 4).round(2).tolist(),
        export_price=rng.uniform(0, 0.14, 4).round(2).tolist(),
        usage=[0, 0, 0, 0],
        soc_start=5,
        soc_max=10,
    )
    name = f"Battery with one mode ({seed})"
    by_mode = _rules(db, name, site, [(-5, 5, 0.9)]).iloc[0]
    by_device = _rules(
        db,
        name,
        site,
        [(-5, 5, 0.9)],
        **{
            "operation-modes": [
                {
                    "consumption-range": ["0 kW", "5 kW"],
                    "production-range": ["0 kW", "5 kW"],
                }
            ],
            "charging-efficiency": "90%",
            "discharging-efficiency": "90%",
        },
    ).iloc[0]
    assert by_mode["p"] == pytest.approx(by_device["p"], abs=1e-6)
    setpoints = [
        [_setpoint(row, load) for load in np.linspace(-12, 12, 97)]
        for row in (by_mode, by_device)
    ]
    assert np.ptp(setpoints[1]) > 1, "the battery reacts"
    np.testing.assert_allclose(*setpoints, atol=2e-3)


@pytest.mark.parametrize("modes", [MODULATING, BATTERY], ids=["heat pump", "battery"])
def test_curves_stay_small_over_two_days(app, db, modes):
    """Over many slots, with prices that all differ a little, the curves keep to a few points, and to the plan where nothing deviates."""
    rng = np.random.default_rng(0)
    n = 48
    import_price = 0.3 + 0.1 * np.sin(np.arange(n) / 4) + rng.normal(0, 0.01, n)
    site = dict(
        load=rng.uniform(-4, 3, n).round(2).tolist(),
        import_price=import_price.round(4).tolist(),
        export_price=(import_price / 5).round(4).tolist(),
        usage=[4 if modes is MODULATING else 0] * n,
        soc_start=6,
        soc_max=14,
    )
    data = _rules(db, f"Two days of {len(modes)} modes ({modes[0][0]})", site, modes)
    for _, row in data.iterrows():
        assert _setpoint(row, 1000 * row["reference"]) == pytest.approx(
            1000 * row["p"], abs=2e-3
        )
        assert row["curve"] is None or len(row["curve"][0]) <= 40


@pytest.mark.parametrize("heat_pump_first", [True, False])
@pytest.mark.parametrize("seed", range(3))
def test_heat_pump_and_solar_panel_share_a_deviation(
    app, db, end_values, seed, heat_pump_first
):
    """In a chain with a solar panel that can be curtailed, while exporting costs money, both together react as well as the best combination."""
    site = _random_site(seed, usage=[2, 4.2, 5.7], soc_start=6, soc_max=14)
    # The other hours use more than the sun gives, so that the panel is curtailed in the first hour only.
    site["load"] = [0.5, 9, 9, 9]
    site["export_price"] = [-0.2, 0.05, 0.05, 0.05]
    sun = 5
    name = f"Heat pump and panel ({seed})"
    asset, *_ = _build_site(db, name, *_prices(site), site["load"], len(site["load"]))
    panel = _pv_sensor(db, asset)
    panel_model = {
        "sensor": panel.id,
        "consumption-capacity": "0 kW",
        "production-capacity": f"{sun} kW",
        "power-capacity": f"{sun} kW",
        "react": True,
    }
    rules = _site_rules(
        db,
        name,
        site,
        HEAT_PUMP,
        before=[] if heat_pump_first else [panel_model],
        after=[panel_model] if heat_pump_first else [],
    )
    site["end_values"] = end_values
    rows = {sensor_id: rule["data"].iloc[0] for sensor_id, rule in rules.items()}
    order = sorted(rows, key=lambda sensor_id: sensor_id == panel.id)
    if not heat_pump_first:
        order = order[::-1]
    moved = set()
    for deviation in DEVIATIONS:
        load = site["load"][0] + deviation
        residual = load
        setpoints = {}
        for sensor_id in order:
            row = rows[sensor_id]
            setpoints[sensor_id] = _setpoint(row, residual)
            residual += setpoints[sensor_id] - 1000 * row["p"]
        produced = -setpoints.pop(panel.id)
        (power,) = setpoints.values()
        moved.add(round(power, 1))
        # The later hours have the panel at its full power, as in the plan.
        rest = {**site, "load": [load, *(np.array(site["load"][1:]) - sun)]}

        def least_costs(panel_power: float) -> dict:
            return _least_costs_by_mode(rest, HEAT_PUMP, -panel_power)

        balanced = [load + low for low, *_ in HEAT_PUMP]
        options = [0, sun] + [power for power in balanced if 0 < power < sun]
        best = min(min(least_costs(option).values()) for option in options)
        mode = int(np.argmin([abs(low - power) for low, *_ in HEAT_PUMP]))
        assert least_costs(produced)[mode] - best < REGRET_TOLERANCE, deviation
    assert len(moved) > 1, "the heat pump switches between modes"


def _cost_through(points: list[tuple[float, float]]) -> StockCost:
    """A continuous cost through these points."""
    x, y = np.array(points, dtype=float).T
    left, right = y.copy(), y.copy()
    left[0] = right[-1] = np.inf
    return StockCost(x, y, left, right)


def test_a_steep_sliver_of_a_cost_is_a_jump():
    """Breakpoints within the tolerance of each other are one to the curve builder, so a cost that soars in between has to jump there."""
    cost = _cost_through([(0, 5), (2, 1), (2.0005, 9), (4, 13)])
    before, after = convex_pieces(cost, tolerance=1e-3)
    assert before.ys == pytest.approx((5, 1), abs=2e-3)
    assert after.ys == pytest.approx((9, 13), abs=2e-3)
    # Both sides of the jump are at one place.
    assert before.xs[-1] == after.xs[0] == pytest.approx(2, abs=1e-3)


def test_an_ordinary_sliver_of_a_cost_adds_no_breakpoint():
    """A bend within the tolerance of the start or of another bend is left out, where the cost changes no more than around it, and the others stay."""
    cost = _cost_through([(0, 0), (0.0005, 0), (2, 1), (2.0005, 1.0004), (4, 5)])
    (piece,) = convex_pieces(cost, tolerance=1e-3)
    assert piece.xs == (0, 2, 4)
    assert piece.ys == pytest.approx((0, 1, 5))


@pytest.mark.parametrize("seed", range(20))
def test_later_slots_cost_the_least_over_all_sequences_of_modes(seed):
    """With storage losses, soft stock minima, changing prices and efficiencies, and any stock, the least cost of the later slots matches trying every sequence."""
    rng = np.random.default_rng(seed)
    n = 5
    powers = np.array([0, 1.2, 4.2])
    changes = powers * rng.uniform([1, 3, 1.5], [1, 4, 2], (n, 3))
    costs = powers * rng.uniform(0.1, 0.4, (n, 1))
    kept = np.full(n, rng.choice([1.0, 0.95]))
    counted = np.full(n, rng.choice([1.0, 0.97]))
    usage = rng.uniform(0, 5, n)
    initial = rng.uniform(4, 10)
    soft_minimum, breach_price, soc_max = 3.0, 0.15, 12.0

    def shortage_cost(stock):
        return breach_price * np.maximum(soft_minimum - stock, 0)

    later = costs_of_later_slots(
        [
            [ModeOption(s, s, c, c) for s, c in zip(*slot)]
            for slot in zip(changes, costs)
        ],
        initial,
        np.zeros(n),
        np.full(n, soc_max),
        kept,
        -usage,
        counted,
        [(shortage_cost, np.array([soft_minimum]))] * n,
    )
    compared = 0
    for change in changes[0]:
        stock_after_first = kept[0] * initial + counted[0] * (change - usage[0])
        if not 0 <= stock_after_first <= soc_max:
            continue
        best = np.inf
        for sequence in product(range(3), repeat=n - 1):
            stock, cost = stock_after_first, shortage_cost(stock_after_first)
            for k, mode in enumerate(sequence, start=1):
                stock = kept[k] * stock + counted[k] * (changes[k, mode] - usage[k])
                if not 0 <= stock <= soc_max:
                    cost = np.inf
                    break
                cost += costs[k, mode] + shortage_cost(stock)
            best = min(best, cost)
        found = np.inf
        if later[0] is not None:
            found = later[0](np.array([stock_after_first]))[0]
        assert found == pytest.approx(best, abs=1e-9)
        compared += np.isfinite(best)
    assert compared, "some mode must leave the later slots feasible"
