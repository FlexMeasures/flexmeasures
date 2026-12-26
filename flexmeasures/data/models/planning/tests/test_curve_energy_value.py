"""Response curves that weigh the connection's cost against each device's own marginal value of energy.

Each case schedules a small site, reads the curves of its reacting devices, and walks them in series for one deviation in the first slot.
An independent linear program of the same site then prices that reaction:
its regret is what the rest of the horizon costs more, re-planned optimally, than reacting optimally would have.
The curves must leave no regret, where the plan's marginal price standing in for the device's value
(and a capacity at the plan counted one way for a device without a stock) does leave some.
"""

from __future__ import annotations

import json
import os

import numpy as np
import pandas as pd
import pytest
from scipy.optimize import linprog

from flexmeasures.data.models.planning.storage import StorageScheduler
from flexmeasures.data.models.planning.tests.test_reaction import START
from flexmeasures.data.models.planning.tests.test_response_curve import evaluate

#: Every test runs under each solver backend (see conftest).
RUN_UNDER_EACH_SOLVER = True

#: Write each case's numbers as a JSON line to this file, if set (for the comparison in the spike's notes).
RESULTS_FILE = os.environ.get("CURVE_ENERGY_VALUE_RESULTS")


def _site_cost(  # noqa: C901
    load: list[float],
    import_price: list[float],
    export_price: list[float],
    batteries: list[dict],
    pvs: list[dict],
    hard_import: float = np.inf,
    hard_export: float = np.inf,
    soft_import: float = np.inf,
    breach_price: float = 0.0,
    soft_export: float = np.inf,
    pinned: dict[tuple[str, int], float] | None = None,
    peak_breach_price: float | None = None,
) -> tuple[float, dict]:
    """The least cost of the site over the horizon (EUR, hourly slots, MW and EUR/MWh), and the devices' powers in the first slot.

    ``batteries`` have a ``power`` capacity and stock limits ``soc_min``/``soc_max`` and ``soc_start`` (MWh);
    ``pvs`` produce up to ``sun`` (MW).
    ``pinned`` fixes the power of a device (``("battery", i)`` or ``("pv", i)``) in the first slot.
    ``peak_breach_price`` prices the window's largest breach once (by default at ``breach_price``; 0 for a stepped tariff, which prices each slot only).
    """
    pinned = pinned or {}
    n = len(load)
    nb, npv = len(batteries), len(pvs)
    # Variables: battery powers, PV powers, import, export, breach per slot, and the window's largest breach.
    nvar = (nb + npv + 3) * n + 1

    def battery(i, t):
        return i * n + t

    def pv(i, t):
        return (nb + i) * n + t

    def imp(t):
        return (nb + npv) * n + t

    def exp(t):
        return (nb + npv + 1) * n + t

    def brk(t):
        return (nb + npv + 2) * n + t

    peak = nvar - 1
    cost = np.zeros(nvar)
    bounds = [(None, None)] * nvar
    a_eq, b_eq, a_ub, b_ub = [], [], [], []
    for t in range(n):
        cost[imp(t)] = import_price[t]
        cost[exp(t)] = -export_price[t]
        cost[brk(t)] = breach_price
        bounds[imp(t)] = (0, hard_import)
        bounds[exp(t)] = (0, hard_export)
        bounds[brk(t)] = (0, None)
        row = np.zeros(nvar)
        for i in range(nb):
            row[battery(i, t)] = 1
        for i in range(npv):
            row[pv(i, t)] = 1
        row[imp(t)] = -1
        row[exp(t)] = 1
        a_eq.append(row)
        b_eq.append(-load[t])
        if np.isfinite(soft_import):
            row = np.zeros(nvar)
            row[imp(t)] = 1
            row[brk(t)] = -1
            a_ub.append(row)
            b_ub.append(soft_import)
        if np.isfinite(soft_export):
            row = np.zeros(nvar)
            row[exp(t)] = 1
            row[brk(t)] = -1
            a_ub.append(row)
            b_ub.append(soft_export)
        if np.isfinite(soft_import) or np.isfinite(soft_export):
            # The window's largest breach, priced once.
            row = np.zeros(nvar)
            row[brk(t)] = 1
            row[peak] = -1
            a_ub.append(row)
            b_ub.append(0)
    cost[peak] = breach_price if peak_breach_price is None else peak_breach_price
    bounds[peak] = (0, None)
    for i, b in enumerate(batteries):
        for t in range(n):
            bounds[battery(i, t)] = (-b["power"], b["power"])
            row = np.zeros(nvar)
            row[[battery(i, k) for k in range(t + 1)]] = 1
            a_ub.append(row)
            b_ub.append(b["soc_max"] - b["soc_start"])
            a_ub.append(-row)
            b_ub.append(b["soc_start"] - b["soc_min"])
    for i, b in enumerate(batteries):
        # Soft stock minima: a shortage per slot, priced per slot, and its largest priced once.
        for t, minimum in (b.get("soft_min") or {}).items():
            short = len(cost)
            cost = np.append(cost, b["soft_price"])
            bounds.append((0, None))
            peak_short = len(cost)
            cost = np.append(cost, b["soft_price"])
            bounds.append((0, None))
            a_ub = [np.append(row, np.zeros(len(cost) - len(row))) for row in a_ub]
            a_eq = [np.append(row, np.zeros(len(cost) - len(row))) for row in a_eq]
            row = np.zeros(len(cost))
            row[[battery(i, k) for k in range(t + 1)]] = -1
            row[short] = -1
            a_ub.append(row)
            b_ub.append(b["soc_start"] - minimum)
            row = np.zeros(len(cost))
            row[short] = 1
            row[peak_short] = -1
            a_ub.append(row)
            b_ub.append(0)
    nvar = len(cost)
    a_ub = [np.append(row, np.zeros(nvar - len(row))) for row in a_ub]
    for i, p in enumerate(pvs):
        for t in range(n):
            sun = p["sun"][t] if isinstance(p["sun"], list) else p["sun"]
            bounds[pv(i, t)] = (-sun, 0)
    for (kind, i), value in pinned.items():
        index = battery(i, 0) if kind == "battery" else pv(i, 0)
        bounds[index] = (value, value)
    result = linprog(
        cost,
        A_ub=np.array(a_ub) if a_ub else None,
        b_ub=b_ub or None,
        A_eq=np.array(a_eq),
        b_eq=b_eq,
        bounds=bounds,
        method="highs",
    )
    assert result.status == 0, result.message
    first = {("battery", i): result.x[battery(i, 0)] for i in range(nb)}
    first.update({("pv", i): result.x[pv(i, 0)] for i in range(npv)})
    return float(result.fun), first


def _pv_sensor(db, site, name="pv power"):
    from flexmeasures.data.models.time_series import Sensor

    sensor = next((s for s in site.sensors if s.name == name), None)
    if sensor is None:
        sensor = Sensor(
            name=name,
            generic_asset=site,
            unit="MW",
            event_resolution=pd.Timedelta(hours=1),
        )
        db.session.add(sensor)
        db.session.commit()
    return sensor


def _curves(
    monkeypatch,
    device_values: bool,
    chain: str = "series",
    steps: bool = False,
    **kwargs,
) -> dict[int, pd.Series]:
    """The first slot's rule of each reacting device, by sensor id, with or without the devices' own values of energy, for a chain built as ``chain`` (see :attr:`StorageScheduler.CURVE_CHAIN`)."""
    from flexmeasures.data.models.planning.tests.test_reaction import (
        _compute_reaction,
    )

    monkeypatch.setattr(StorageScheduler, "CURVE_DEVICE_VALUES", device_values)
    monkeypatch.setattr(StorageScheduler, "CURVE_CHAIN", chain)
    monkeypatch.setattr(StorageScheduler, "CURVE_VALUE_STEPS", steps)
    rules = _compute_reaction(**kwargs)
    return {sensor_id: rule["data"].iloc[0] for sensor_id, rule in rules.items()}


def _in_series(rules: dict[int, pd.Series], order: list[int], deviation: float):
    """Each device's setpoint (MW), walking the curves in flex-model order, each on the deviation the devices before it left."""
    setpoints = {}
    residual = deviation
    for sensor_id in order:
        rule = rules[sensor_id]
        if rule["curve"] is None:
            # No curve: the device keeps to its plan.
            setpoints[sensor_id] = rule["p"]
            continue
        setpoint = evaluate(rule["curve"], residual)
        setpoints[sensor_id] = setpoint
        residual += setpoint - rule["p"]
    return setpoints


def _regret(case: dict, setpoints: dict, deviation: float) -> tuple[float, dict]:
    """What reacting with ``setpoints`` costs more than reacting optimally, both re-planned optimally for the rest of the horizon (EUR)."""
    load = list(case["load"])
    load[0] += deviation
    lp = {k: v for k, v in case.items() if k not in ("load", "devices")}
    best, first = _site_cost(load, **lp)
    pinned = {
        case["devices"][sensor_id]: value for sensor_id, value in setpoints.items()
    }
    reacted, _ = _site_cost(load, pinned=pinned, **lp)
    return reacted - best, first


def _record(name: str, deviation: float, outcome: dict):
    if RESULTS_FILE:
        with open(RESULTS_FILE, "a") as f:
            f.write(
                json.dumps({"case": name, "deviation_kw": deviation * 1000, **outcome})
                + "\n"
            )


#: The ways to build a device's curve, by label: with the plan's marginal price for its value of energy, or with the one-device exchange,
#: each device on its own ("series") or aware of the devices after it in the chain ("joint"), with or without stepped values.
MODES = (
    ("value", True, "series"),
    ("plan_price", False, "series"),
    ("joint", True, "joint"),
    ("value_steps", True, "series", True),
    ("joint_steps", True, "joint", True),
)


def _compare(monkeypatch, name, case, order, deviation, **kwargs):
    """Regret (EUR) and setpoints (kW) with the devices' own values, and with the plan's marginal price standing in for them,
    and with each curve aware of the devices after it ("joint").
    """
    outcome = {}
    for label, device_values, chain, *steps in MODES:
        rules = _curves(monkeypatch, device_values, chain, *steps, **kwargs)
        setpoints = _in_series(rules, order, deviation)
        regret, best = _regret(case, setpoints, deviation)
        outcome[label] = {
            "regret_eur": regret,
            "setpoints_kw": {
                str(case["devices"][s]): v * 1000 for s, v in setpoints.items()
            },
        }
        outcome["optimal_kw"] = {str(k): v * 1000 for k, v in best.items()}
    _record(name, deviation, outcome)
    return outcome


def test_curtailed_pv_takes_a_rise_in_load_at_an_export_limit(app, db, monkeypatch):
    """A PV panel curtailed to a 5 kW hard export limit (8 kW of sun, 1 kW of load), while exporting pays 100 EUR/MWh.

    When the load rises by 2 kW, the panel should produce 2 kW more, keeping the export at the limit: the sun is free.
    Counted one way, the capacity at the plan costs nothing above it for a device without a stock, so the panel ignores the rise.
    """
    from flexmeasures.data.models.planning.tests.test_reaction import _build_site

    site, battery_power, load_sensor, price_fields, end = _build_site(
        db,
        site_name="Curve value (PV at an export limit)",
        consumption_prices=[300, 300],
        production_prices=[100, 100],
        load_kw=[1, 1],
        n_hours=2,
    )
    pv = _pv_sensor(db, site)
    kwargs = dict(
        site=site,
        battery_power=battery_power,
        load_sensor=load_sensor,
        price_fields=price_fields,
        end=end,
        site_power_capacity="5 kW",
        flex_model=[
            {
                "sensor": pv.id,
                "consumption-capacity": "0 kW",
                "production-capacity": "8 kW",
                "power-capacity": "8 kW",
                "react": True,
            }
        ],
    )
    case = dict(
        load=[0.001, 0.001],
        import_price=[300, 300],
        export_price=[100, 100],
        batteries=[],
        pvs=[{"sun": 0.008}],
        hard_import=0.005,
        hard_export=0.005,
        devices={pv.id: ("pv", 0)},
    )
    outcome = _compare(
        monkeypatch, "pv-export-limit-rise", case, [pv.id], 0.002, **kwargs
    )
    assert outcome["value"]["regret_eur"] == pytest.approx(0, abs=1e-6)
    assert outcome["value"]["setpoints_kw"][str(("pv", 0))] == pytest.approx(-8)
    assert outcome["plan_price"]["regret_eur"] > 0.1


def test_a_full_battery_leaves_a_rise_in_load_to_curtailed_pv(app, db, monkeypatch):
    """A battery charges its full 10 kW from the sun for two dear hours that use all it stores, while a PV panel is curtailed to a 5 kW hard export limit.

    When the load rises by 2 kW, the panel should produce 2 kW more, and the battery keep charging:
    its energy saves importing at 300 EUR/MWh later, the panel's extra sun is free.
    With the plan's marginal price standing in for its value, the battery, first in the chain, takes the rise, and the panel stays curtailed.
    """
    from flexmeasures.data.models.planning.tests.test_reaction import (
        _battery_flex_model,
        _build_site,
    )

    site, battery_power, load_sensor, price_fields, end = _build_site(
        db,
        site_name="Curve value (battery and PV at an export limit)",
        consumption_prices=[300, 300, 300],
        production_prices=[100, 100, 100],
        load_kw=[1, 30, 28],
        n_hours=3,
    )
    pv = _pv_sensor(db, site)
    kwargs = dict(
        site=site,
        battery_power=battery_power,
        load_sensor=load_sensor,
        price_fields=price_fields,
        end=end,
        site_power_capacity="5 kW",
        flex_model=[
            _battery_flex_model(battery_power),
            {
                "sensor": pv.id,
                "consumption-capacity": "0 kW",
                "production-capacity": "20 kW",
                "power-capacity": "20 kW",
                "react": True,
            },
        ],
    )
    case = dict(
        load=[0.001, 0.030, 0.028],
        import_price=[300, 300, 300],
        export_price=[100, 100, 100],
        batteries=[{"power": 0.01, "soc_min": 0, "soc_max": 0.02, "soc_start": 0.005}],
        pvs=[{"sun": 0.02}],
        hard_import=0.005,
        hard_export=0.005,
        devices={battery_power.id: ("battery", 0), pv.id: ("pv", 0)},
    )
    outcome = _compare(
        monkeypatch,
        "battery-and-pv-export-limit-rise",
        case,
        [battery_power.id, pv.id],
        0.002,
        **kwargs,
    )
    assert outcome["value"]["regret_eur"] == pytest.approx(0, abs=1e-6)
    assert outcome["value"]["setpoints_kw"][str(("battery", 0))] == pytest.approx(10)
    assert outcome["plan_price"]["regret_eur"] > 0.1


def test_a_battery_discharging_all_it_can_keeps_discharging_when_the_load_drops(
    app, db, monkeypatch
):
    """A 5 kW battery discharges all it can into a dear hour (300 EUR/MWh), holding the site at its 12 kW import capacity, before a cheap one (50 EUR/MWh).

    When the load drops by 3 kW, the battery should keep discharging, and the import drop to 9 kW:
    the energy it would keep is worth only the cheap hour's price, or nothing.
    With the plan's marginal price standing in for its value, it holds the import at the capacity, buying dear energy it hardly needs.
    """
    from flexmeasures.data.models.planning.tests.test_reaction import (
        _battery_flex_model,
        _build_site,
    )

    site, battery_power, load_sensor, price_fields, end = _build_site(
        db,
        site_name="Curve value (battery discharging at an import capacity)",
        consumption_prices=[300, 50],
        production_prices=[0, 0],
        load_kw=[17, 1],
        n_hours=2,
    )
    kwargs = dict(
        site=site,
        battery_power=battery_power,
        load_sensor=load_sensor,
        price_fields=price_fields,
        end=end,
        site_power_capacity="100 kW",
        flex_context_extra={
            "site-consumption-capacity": "12 kW",
            "site-consumption-breach-price": "1000 EUR/MW",
        },
        flex_model=[_battery_flex_model(battery_power, **{"power-capacity": "5 kW"})],
    )
    case = dict(
        load=[0.017, 0.001],
        import_price=[300, 50],
        export_price=[0, 0],
        batteries=[{"power": 0.005, "soc_min": 0, "soc_max": 0.02, "soc_start": 0.005}],
        pvs=[],
        hard_import=0.1,
        hard_export=0.1,
        soft_import=0.012,
        breach_price=1000,
        devices={battery_power.id: ("battery", 0)},
    )
    outcome = _compare(
        monkeypatch,
        "battery-max-discharge-import-capacity-drop",
        case,
        [battery_power.id],
        -0.003,
        **kwargs,
    )
    assert outcome["value"]["regret_eur"] == pytest.approx(0, abs=1e-6)
    assert outcome["value"]["setpoints_kw"][str(("battery", 0))] == pytest.approx(-5)
    assert outcome["plan_price"]["regret_eur"] > 0.1


@pytest.mark.parametrize("hard", [True, False], ids=["hard", "breach-priced"])
def test_a_charger_kept_off_by_the_site_capacity_uses_room_that_opens_up(app, db, hard):
    """A charger is planned to charge in the dear second hour, as its least power (1.4 kW) does not fit within the site's 9 kW import capacity in the cheap first one.

    When the load drops by 6 kW in the first hour, it should charge there, although that saves more than charging costs there.
    """
    from flexmeasures.data.models.planning.tests.test_reaction import (
        _battery_flex_model,
        _build_site,
        _compute_reaction,
    )

    site, power, load_sensor, price_fields, end = _build_site(
        db,
        site_name=f"Curve value (charger kept off, {hard})",
        consumption_prices=[100, 300],
        production_prices=[0, 0],
        load_kw=[8, 0],
        n_hours=2,
    )
    charger = _battery_flex_model(
        power,
        **{
            "power-capacity": "5 kW",
            "production-capacity": "0 kW",
            "soc-at-start": "0 kWh",
            "soc-minima": [{"datetime": end.isoformat(), "value": "4 kWh"}],
            "charging-efficiency": "90 %",
            "operation-modes": [
                {"consumption-range": ["0 kW", "0 kW"]},
                {"consumption-range": ["1.4 kW", "5 kW"]},
            ],
        },
    )
    rules = _compute_reaction(
        site,
        power,
        load_sensor,
        price_fields,
        end,
        site_power_capacity="9 kW" if hard else "100 kW",
        flex_model=[charger],
        flex_context_extra=None if hard else {"site-consumption-capacity": "9 kW"},
    )
    row = rules[power.id]["data"].iloc[0]
    assert 1000 * row["p"] == pytest.approx(0, abs=1e-3)

    def setpoint(load):
        deviations, powers = row["curve"]
        return 1000 * np.interp(load / 1000 - row["reference"], deviations, powers)

    assert setpoint(7.9) == pytest.approx(0, abs=1e-3), "1.4 kW does not fit here"
    assert setpoint(2) >= 3


def test_pv_fills_an_import_capacity_at_a_negative_price(app, db, monkeypatch):
    """Importing pays (-50 EUR/MWh), so the plan imports up to the 4 kW hard capacity, curtailing a PV panel from 3 kW to 2 kW under a 6 kW load.

    When the load drops by 1 kW, the panel should curtail 1 kW more, importing 4 kW again.
    Counted one way, the capacity at the plan costs nothing below it for a device without a stock, so the panel ignores the drop.
    """
    from flexmeasures.data.models.planning.tests.test_reaction import _build_site

    site, battery_power, load_sensor, price_fields, end = _build_site(
        db,
        site_name="Curve value (PV at an import capacity, negative price)",
        consumption_prices=[-50, -50],
        production_prices=[-100, -100],
        load_kw=[6, 6],
        n_hours=2,
    )
    pv = _pv_sensor(db, site)
    kwargs = dict(
        site=site,
        battery_power=battery_power,
        load_sensor=load_sensor,
        price_fields=price_fields,
        end=end,
        site_power_capacity="4 kW",
        flex_model=[
            {
                "sensor": pv.id,
                "consumption-capacity": "0 kW",
                "production-capacity": "3 kW",
                "power-capacity": "3 kW",
                "react": True,
            }
        ],
    )
    case = dict(
        load=[0.006, 0.006],
        import_price=[-50, -50],
        export_price=[-100, -100],
        batteries=[],
        pvs=[{"sun": 0.003}],
        hard_import=0.004,
        hard_export=0.004,
        devices={pv.id: ("pv", 0)},
    )
    outcome = _compare(
        monkeypatch,
        "pv-import-capacity-negative-price-drop",
        case,
        [pv.id],
        -0.001,
        **kwargs,
    )
    assert outcome["value"]["regret_eur"] == pytest.approx(0, abs=1e-6)
    assert outcome["value"]["setpoints_kw"][str(("pv", 0))] == pytest.approx(-1)
    assert outcome["plan_price"]["regret_eur"] > 0.01


@pytest.mark.parametrize("seed", range(60))
def test_random_sites_regret_no_more_with_device_values(app, db, monkeypatch, seed):
    """Random small sites (a battery and a PV panel, random prices, loads and capacities) and a random deviation in the first slot.

    Weighing each device's own value of energy should never leave more regret than the plan's marginal price standing in for it,
    and a cost-ordered chain, or curves aware of the devices after them, never more than series curves.
    """
    outcome = _random_site_outcome(db, monkeypatch, seed)
    assert outcome["value"]["regret_eur"] <= outcome["plan_price"]["regret_eur"] + 1e-6
    assert outcome["joint"]["regret_eur"] <= outcome["value"]["regret_eur"] + 1e-6
    assert outcome["joint_steps"]["regret_eur"] <= (
        outcome["joint"]["regret_eur"] + 1e-6
    )


def test_a_battery_that_runs_out_of_room_partway_leaves_the_rest_to_the_pv(
    app, db, monkeypatch
):
    """Random site 31: the load drops by 4.8 kW while the battery discharges and the PV panel exports.

    The battery's first MW less is worth little (it can discharge it later), but after about 1.4 kW its stock runs out of that exchange, and the next one is dear.
    With a value of energy that holds however much the battery moves, the battery leaves the drop to the panel's curtailment too early, and too little to itself;
    with its value stepping down where each exchange runs out, and curves aware of the panel after it, the chain reaches its optimum.
    """
    outcome = _random_site_outcome(db, monkeypatch, 31)
    assert outcome["joint"]["regret_eur"] > 0.3
    assert outcome["joint_steps"]["regret_eur"] == pytest.approx(0, abs=1e-6)
    assert outcome["joint_steps"]["setpoints_kw"][str(("battery", 0))] == (
        pytest.approx(outcome["optimal_kw"][str(("battery", 0))], abs=1e-3)
    )


def test_a_value_of_energy_steps_down_where_an_exchange_runs_out():
    """A battery planned idle in slot 0 of three, with 1 MW of stock room above its plan until slot 2, and 1.5 MW below it throughout.

    Taking more now is worth what taking less in slot 1 saves there (80), but only for the 1 MW of stock room until slot 2;
    beyond that, no exchange is open, and taking more is worth nothing at any price.
    Taking less now costs nothing while the stock can do without it to the end of the horizon, which the plan's 50 below caps,
    and beyond the stock's 1.5 MW of room below, it is not possible at any price.
    """
    scheduler = object.__new__(StorageScheduler)
    hard = StorageScheduler.HARD_KINK_PRICE
    ones = np.ones(3)
    scheduler._exchange_inputs = {
        0: dict(
            p=np.zeros(3),
            own_lo=-ones,
            own_hi=ones,
            reach_lo=-3 * ones,
            reach_hi=3 * ones,
            rate_up=ones,
            rate_down=ones,
            room_above=np.array([1.0, 1.0, 10.0]),
            room_below=np.full(3, 1.5),
            gain_higher=np.zeros(3),
            cost_lower=np.zeros(3),
            slope_below=np.array([50.0, 80.0, 60.0]),
            cap_down=np.array([50.0, 80.0, 60.0]),
            slope_above=np.array([200.0, 90.0, 70.0]),
            cap_up=np.array([200.0, 90.0, 70.0]),
        )
    }
    kinks = scheduler._device_energy_value_kinks(0, 1e-9)[0]
    above = sorted((pos, slope) for pos, slope in kinks if pos > 0)
    below = sorted((pos, slope) for pos, slope in kinks if pos < 0)
    # Up: 80 (slot 1) for the 1 MW of stock room until slot 2; slot 2 and keeping it to the end find no room left.
    assert above == [(pytest.approx(1.0), pytest.approx(80 + hard))]
    # Down: doing without costs nothing, capped at the plan's 50, for the stock's 1.5 MW of room; the exchanges with slots 1 and 2 find no room left.
    assert below == [(pytest.approx(-1.5), pytest.approx(hard - 50))]


def test_a_soft_stock_limit_prices_an_exchange_from_where_it_is_crossed():
    """As above, with 2 MW of stock room until slot 2, and a soft maximum 0.5 MW above the planned stock at the end of slot 0, breached at 100 per MW.

    Taking more now and less in slot 1 is worth 80 for the first 0.5 MW, until the stock reaches the soft maximum, and 80 - 100 = -20 beyond it;
    the exchange with slot 2 is then worth 60 - 100 = -40, as its stock crosses the same soft maximum, up to the stock's room.
    A soft limit priced for the whole exchange or not at all (at the planned stock, below it) would miss the breach, and value both exchanges at 80 and 60 throughout.
    """
    scheduler = object.__new__(StorageScheduler)
    hard = StorageScheduler.HARD_KINK_PRICE
    ones = np.ones(3)
    scheduler._exchange_inputs = {
        0: dict(
            p=np.zeros(3),
            own_lo=-ones,
            own_hi=ones,
            reach_lo=-5 * ones,
            reach_hi=5 * ones,
            rate_up=ones,
            rate_down=ones,
            room_above=np.full(3, 2.0),
            room_below=np.full(3, 1.5),
            gain_higher=np.zeros(3),
            cost_lower=np.zeros(3),
            stock=np.zeros(3),
            soft_limits=[
                (np.array([0.5, np.nan, np.nan]), np.full(3, 100.0), np.zeros(3))
            ],
            stock_tolerance=1e-9,
            slope_below=np.array([50.0, 80.0, 60.0]),
            cap_down=np.array([50.0, 80.0, 60.0]),
            slope_above=np.array([200.0, 90.0, 70.0]),
            cap_up=np.array([200.0, 90.0, 70.0]),
        )
    }
    kinks = scheduler._device_energy_value_kinks(0, 1e-9)[0]
    above = sorted((pos, slope) for pos, slope in kinks if pos > 0)
    assert [pos for pos, _ in above] == [
        pytest.approx(0.5),
        pytest.approx(1.0),
        pytest.approx(2.0),
    ]
    assert [slope for _, slope in above] == [
        pytest.approx(100),
        pytest.approx(20),
        pytest.approx(hard - 40),
    ]


@pytest.mark.parametrize("seed", [20, 43])
def test_random_sites_where_the_chain_order_matters(app, db, monkeypatch, seed):
    """Two random sites where the battery, first in the chain, absorbs a deviation the PV panel after it could absorb for less.

    Walked in flex-model order with the other device at its plan, the battery's curve leaves regret;
    a chain ordered by the devices' cost of absorbing, or curves aware of the devices after them, leave none.
    """
    outcome = _random_site_outcome(db, monkeypatch, seed)
    assert outcome["value"]["regret_eur"] > 1e-3
    assert outcome["joint"]["regret_eur"] == pytest.approx(0, abs=1e-6)


def _random_site_outcome(db, monkeypatch, seed: int) -> dict:
    """Build random site ``seed``, deviate its first slot, and compare the regret of each way to build the curves (see :func:`_compare`)."""
    from flexmeasures.data.models.planning.tests.test_reaction import (
        _battery_flex_model,
        _build_site,
    )

    rng = np.random.default_rng(seed)
    n = 3
    import_price = [float(v) for v in np.round(rng.uniform(-20, 300, n))]
    export_price = [
        float(v - d) for v, d in zip(import_price, np.round(rng.uniform(0, 250, n)))
    ]
    load = [float(v) for v in np.round(rng.uniform(-8, 15, n), 1)]
    sun = float(np.round(rng.uniform(0, 10), 1))
    battery_kw = float(rng.choice([5, 10]))
    soc_start = float(np.round(rng.uniform(0, 20), 1))
    hard = float(np.round(rng.uniform(8, 20)))
    soft = float(np.round(rng.uniform(4, hard))) if rng.uniform() < 0.5 else None
    deviation = float(np.round(rng.uniform(-6, 6), 1))

    site, battery_power, load_sensor, price_fields, end = _build_site(
        db,
        site_name=f"Curve value (random site {seed})",
        consumption_prices=import_price,
        production_prices=export_price,
        load_kw=load,
        n_hours=n,
    )
    pv = _pv_sensor(db, site)
    extra = {}
    if soft is not None:
        extra = {
            "site-consumption-capacity": f"{soft} kW",
            "site-consumption-breach-price": "1000 EUR/MW",
        }
    kwargs = dict(
        site=site,
        battery_power=battery_power,
        load_sensor=load_sensor,
        price_fields=price_fields,
        end=end,
        site_power_capacity=f"{hard} kW",
        flex_context_extra=extra,
        flex_model=[
            _battery_flex_model(
                battery_power,
                **{
                    "power-capacity": f"{battery_kw} kW",
                    "soc-at-start": f"{soc_start / 1000} MWh",
                },
            ),
            {
                "sensor": pv.id,
                "consumption-capacity": "0 kW",
                "production-capacity": f"{sun} kW",
                "power-capacity": f"{max(sun, 0.1)} kW",
                "react": True,
            },
        ],
    )
    case = dict(
        load=[v / 1000 for v in load],
        import_price=import_price,
        export_price=export_price,
        batteries=[
            {
                "power": battery_kw / 1000,
                "soc_min": 0,
                "soc_max": 0.02,
                "soc_start": soc_start / 1000,
            }
        ],
        pvs=[{"sun": sun / 1000}],
        hard_import=hard / 1000,
        hard_export=hard / 1000,
        soft_import=soft / 1000 if soft is not None else np.inf,
        breach_price=1000 if soft is not None else 0.0,
        devices={battery_power.id: ("battery", 0), pv.id: ("pv", 0)},
    )
    try:
        _site_cost(
            case["load"],
            **{k: v for k, v in case.items() if k not in ("load", "devices")},
        )
        load_deviated = list(case["load"])
        load_deviated[0] += deviation / 1000
        _site_cost(
            load_deviated,
            **{k: v for k, v in case.items() if k not in ("load", "devices")},
        )
    except AssertionError:
        pytest.skip("infeasible site")
    return _compare(
        monkeypatch,
        f"random-{seed}",
        case,
        [battery_power.id, pv.id],
        deviation / 1000,
        **kwargs,
    )


def test_a_battery_short_of_a_soft_target_takes_a_drop_in_load_at_a_capacity(
    app, db, monkeypatch
):
    """A 10 kW battery charges 5 kW, up to a 6 kW hard import capacity (1 kW of load), towards a soft target of 20 kWh it cannot reach in 3 hours.

    Later hours are cheaper (20 EUR/MWh) than now (100 EUR/MWh), but every kWh it misses costs 500 EUR/MWh.
    When the load drops by 1 kW, the battery should charge 1 kW more: it saves on the shortfall, not on a later hour.
    Valuing the stock by an exchange with another slot only, it holds its plan.
    """
    from flexmeasures.data.models.planning.tests.test_reaction import (
        _battery_flex_model,
        _build_site,
    )

    site, battery_power, load_sensor, price_fields, end = _build_site(
        db,
        site_name="Curve value (battery short of a soft target)",
        consumption_prices=[100, 20, 20],
        production_prices=[0, 0, 0],
        load_kw=[1, 1, 1],
        n_hours=3,
    )
    kwargs = dict(
        site=site,
        battery_power=battery_power,
        load_sensor=load_sensor,
        price_fields=price_fields,
        end=end,
        site_power_capacity="6 kW",
        flex_context_extra={
            "relax-soc-constraints": True,
            "soc-minima-breach-price": "0.5 EUR/kWh",
        },
        flex_model=[
            _battery_flex_model(
                battery_power,
                **{
                    "soc-at-start": "0 MWh",
                    "soc-max": "0.03 MWh",
                    "soc-minima": [
                        {
                            "datetime": (START + pd.Timedelta(hours=3)).isoformat(),
                            "value": "20 kWh",
                        }
                    ],
                },
            )
        ],
    )
    case = dict(
        load=[0.001] * 3,
        import_price=[100, 20, 20],
        export_price=[0, 0, 0],
        batteries=[
            {
                "power": 0.01,
                "soc_min": 0,
                "soc_max": 0.03,
                "soc_start": 0,
                "soft_min": {2: 0.02},
                "soft_price": 500,
            }
        ],
        pvs=[],
        hard_import=0.006,
        hard_export=0.006,
        devices={battery_power.id: ("battery", 0)},
    )
    outcome = _compare(
        monkeypatch,
        "battery-short-of-soft-target-drop",
        case,
        [battery_power.id],
        -0.001,
        **kwargs,
    )
    for mode in ("value",):
        assert outcome[mode]["regret_eur"] == pytest.approx(0, abs=1e-6), mode
        assert outcome[mode]["setpoints_kw"][str(("battery", 0))] == pytest.approx(6)


def test_on_a_tie_a_battery_keeps_its_plan():
    """A battery planned at 1 MW, on a site importing 3 MW, values its energy at the import price: absorbing a deviation off the price kink costs nothing either way.

    The battery keeps its plan, letting deviations pass until the connection reaches the price kink.
    """
    kinks = [(0.0, 100.0)]
    value = (200.0, 200.0, 200.0, 200.0)
    hold = StorageScheduler._response_curve(
        [(-5.0, 5.0)], 1.0, 3.0, kinks, 1e-9, energy_value=value
    )
    assert evaluate(hold, -1.0) == pytest.approx(1.0)
    assert evaluate(hold, -5.0) == pytest.approx(3.0)


@pytest.mark.parametrize("price_scale", [1, 1e-3, 1e3])
def test_a_value_of_energy_just_below_the_import_price_absorbs_without_a_jump(
    price_scale,
):
    """A battery discharging 2 kW to hold a site at the price kink values its energy a hair below the import price, as the tie-break that prefers a full storage sooner leaves it.

    Absorbing a rise in load then pays, if only just, so the battery discharges one-to-one until it reaches its 3 kW limit:
    the curve runs straight from the plan to that limit, without a jump at zero deviation, and never rises.
    Costs that differ this little must not count as a tie, however the prices are scaled.
    """
    kinks = [(0.0, 100.0 * price_scale)]
    value = 200.0 * price_scale - 2e-6 * price_scale
    curve = StorageScheduler._response_curve(
        [(-0.003, 0.005)],
        -0.002,
        0.0,
        kinks,
        1e-6,
        energy_value=(100.0 * price_scale, 200.0 * price_scale, value, value),
    )
    deviations, powers = curve
    assert all(
        later <= earlier + 1e-9 for earlier, later in zip(powers, powers[1:])
    ), f"the setpoint rises somewhere: {curve}"
    assert len(set(deviations)) == len(deviations), f"the curve jumps: {curve}"
    for deviation in (0.0, 0.0001, 0.0004, 0.0005, 0.0006, 0.0009, 0.001, 0.002):
        assert evaluate(curve, deviation) == pytest.approx(
            max(-0.002 - deviation, -0.003), abs=1e-9
        ), deviation


#: Spot prices per hour of the day on the demo rig (EUR/kWh); import costs 0.12 EUR/kWh more.
RIG_SPOT = [
    0.08,
    0.07,
    0.07,
    0.06,
    0.06,
    0.07,
    0.10,
    0.16,
    0.18,
    0.14,
    0.08,
    0.03,
    0.00,
    -0.01,
    0.01,
    0.05,
    0.12,
    0.22,
    0.26,
    0.24,
    0.18,
    0.14,
    0.11,
    0.09,
]


@pytest.mark.parametrize("sun_hours", [5, 0], ids=["sun-to-refill", "no-sun-later"])
def test_a_battery_under_a_stepped_tariff_takes_a_rise_in_load_when_refilling_later_is_cheaper(
    app, db, monkeypatch, sun_hours
):
    """The rig's stepped-tariff case (K3), from 12:00: a battery stores 1.5 kW of surplus sun, and import above 3 kW costs 200 EUR/MWh more.

    A 4 kW rise in load: the battery takes all of it (charging 1.5 kW less and discharging 2.5 kW), so the import stays at 0,
    where the step at 3 kW never binds. That is optimal where the sun of the next hours can refill the battery for less than importing now:
    the energy it gives up is worth only the feed-in price it would otherwise earn, at most 0.05 EUR/kWh, against 0.12 EUR/kWh for importing.
    Without sun later, refilling means importing in the evening, so the battery should let the import rise up to the step instead.
    """
    from flexmeasures.data.models.planning.tests.test_reaction import (
        _battery_flex_model,
        _build_site,
    )

    n = 12
    spot = [RIG_SPOT[(12 + t) % 24] * 1000 for t in range(n)]
    imports = [price + 120 for price in spot]
    load_kw = [1.5 - (3 if t < max(sun_hours, 1) else 0) for t in range(n)]
    site, battery_power, load_sensor, price_fields, end = _build_site(
        db,
        site_name=f"Curve value (stepped tariff, K3, {sun_hours} sun hours)",
        consumption_prices=imports,
        production_prices=spot,
        load_kw=load_kw,
        n_hours=n,
    )
    kwargs = dict(
        site=site,
        battery_power=battery_power,
        load_sensor=load_sensor,
        price_fields=price_fields,
        end=end,
        site_power_capacity="17 kW",
        flex_context_extra={
            "commitments": [
                {"name": "import step", "baseline": "3 kW", "up-price": "200 EUR/MWh"}
            ]
        },
        flex_model=[
            _battery_flex_model(
                battery_power,
                **{
                    "power-capacity": "5 kW",
                    "soc-max": "0.01 MWh",
                    "soc-at-start": "0.005 MWh",
                },
            )
        ],
    )
    case = dict(
        load=[kw / 1000 for kw in load_kw],
        import_price=imports,
        export_price=spot,
        batteries=[{"power": 0.005, "soc_min": 0, "soc_max": 0.01, "soc_start": 0.005}],
        pvs=[],
        hard_import=0.017,
        hard_export=0.017,
        soft_import=0.003,
        breach_price=200,
        peak_breach_price=0,
        devices={battery_power.id: ("battery", 0)},
    )
    outcome = _compare(
        monkeypatch,
        f"stepped-tariff-k3-{sun_hours}-sun-hours",
        case,
        [battery_power.id],
        0.004,
        **kwargs,
    )
    assert outcome["joint_steps"]["regret_eur"] == pytest.approx(0, abs=1e-6), outcome
