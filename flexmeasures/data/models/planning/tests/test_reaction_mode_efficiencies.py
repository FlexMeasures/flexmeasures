"""Reaction rules of devices whose operation modes convert at their own efficiencies.

Each case schedules a small site, reads the device's curve in the first slot, and lets the uncontrolled load deviate there.
An independent mixed-integer program of the same site then prices the reaction:
its regret is what the horizon costs more with the curve's setpoint in the first slot than with the best one, both re-planned optimally afterwards.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest
from scipy.optimize import LinearConstraint, milp

from flexmeasures.data.models.planning.storage import (
    ModePiece,
    StorageScheduler,
)
from flexmeasures.data.models.planning.scheduling_problem import PowerBand
from flexmeasures.data.models.planning.tests.test_curve_energy_value import _pv_sensor
from flexmeasures.data.models.planning.tests.test_reaction import (
    START,
    _battery_flex_model,
    _build_site,
    _compute_reaction,
)
from flexmeasures.data.models.planning.tests.test_response_curve import evaluate
from flexmeasures.data.models.planning.utils import initialize_index
from flexmeasures.data.schemas.scheduling.storage import REACTION_DIRECTIONS

#: Every test runs under each solver backend (see conftest).
RUN_UNDER_EACH_SOLVER = True

#: The modes of a bidirectional charger, in kW (positive is consumption), each with its charging or discharging efficiency:
#: it converts worse at low power, both ways.
CHARGER = [
    (-4.8, -2.5, 0.95),
    (-2.5, -1.4, 0.8),
    (0, 0, 1),
    (1.4, 2.5, 0.8),
    (2.5, 4.8, 0.95),
]


def _operation_modes(modes: list[tuple[float, float, float | list]]) -> list[dict]:
    """The modes as a flex-model field, where an efficiency given as a list varies per slot."""
    fields = []
    for lo, hi, efficiency in modes:
        if isinstance(efficiency, list):
            efficiency = [
                {
                    "start": (START + pd.Timedelta(hours=t)).isoformat(),
                    "duration": "PT1H",
                    "value": f"{value * 100} %",
                }
                for t, value in enumerate(efficiency)
            ]
        else:
            efficiency = f"{efficiency * 100} %"
        if lo >= 0:
            field = {"consumption-range": [f"{lo} kW", f"{hi} kW"]}
            if hi > 0:
                field["charging-efficiency"] = efficiency
        else:
            field = {
                "production-range": [f"{-hi} kW", f"{-lo} kW"],
                "discharging-efficiency": efficiency,
            }
        fields.append(field)
    return fields


def _site_cost(
    load: list[float],
    import_price: list[float],
    export_price: list[float],
    modes: list[tuple[float, float, float | list]],
    soc: tuple[float, float, float],
    hard: float,
    sun: float = 0,
    target: float | None = None,
    first: float | None = None,
    first_pv: float | None = None,
    planned_mode: int | None = None,
) -> tuple[float | None, float | None]:
    """The least cost of the site over the horizon (EUR, hourly slots, kW and EUR/MWh), and the device's power in the first slot.

    ``soc`` is the stock at the start, the least and the greatest (kWh), and ``hard`` the site's capacity both ways.
    A PV panel can produce up to ``sun`` (kW), and the stock has to end at ``target`` (kWh) or higher.
    ``first`` fixes the device's power in the first slot, and ``first_pv`` that of the panel.
    The device takes that power in its ``planned_mode`` if that covers it, or else in the most efficient mode that does.
    Without a feasible plan, both are None.
    """
    n, k = len(load), len(modes)
    # Variables per slot: a power and a binary per mode, import, export and the panel's power.
    nvar = n * (2 * k + 3)

    def power(t, m):
        return t * (2 * k + 3) + m

    def runs(t, m):
        return power(t, k + m)

    cost = np.zeros(nvar)
    lower = np.full(nvar, -np.inf)
    upper = np.full(nvar, np.inf)
    rows, low, high = [], [], []

    def constrain(terms: dict[int, float], at_least: float, at_most: float):
        row = np.zeros(nvar)
        for i, value in terms.items():
            row[i] = value
        rows.append(row)
        low.append(at_least)
        high.append(at_most)

    def rate(t, m):
        lo, _, efficiency = modes[m]
        if isinstance(efficiency, list):
            efficiency = efficiency[t]
        return 1 / efficiency if lo < 0 else efficiency

    stock: dict[int, float] = {}
    for t in range(n):
        imported, exported, panel = (power(t, 2 * k + i) for i in range(3))
        lower[panel], upper[panel] = -sun, 0
        cost[imported], cost[exported] = import_price[t], -export_price[t]
        lower[[imported, exported]], upper[[imported, exported]] = 0, hard
        for m, (lo, hi, _) in enumerate(modes):
            lower[runs(t, m)], upper[runs(t, m)] = 0, 1
            constrain({power(t, m): 1, runs(t, m): -lo}, 0, np.inf)
            constrain({power(t, m): 1, runs(t, m): -hi}, -np.inf, 0)
            stock[power(t, m)] = rate(t, m)
        constrain({runs(t, m): 1 for m in range(k)}, 1, 1)
        constrain(
            {
                **{power(t, m): 1 for m in range(k)},
                panel: 1,
                imported: -1,
                exported: 1,
            },
            -load[t],
            -load[t],
        )
        least = target if target is not None and t == n - 1 else soc[1]
        constrain(stock, least - soc[0], soc[2] - soc[0])
    if first is not None:
        covering = [
            m for m, (lo, hi, _) in enumerate(modes) if lo - 1e-4 <= first <= hi + 1e-4
        ]
        assert covering, f"The setpoint {first} kW lies in none of the modes."
        mode = planned_mode
        if mode not in covering:
            mode = max(
                covering, key=lambda m: rate(0, m) if modes[m][0] >= 0 else -rate(0, m)
            )
        lower[runs(0, mode)] = 1
        # A slack of a tenth of a watt, for the curve's own tolerance.
        lower[power(0, mode)], upper[power(0, mode)] = first - 1e-4, first + 1e-4
    if first_pv is not None:
        lower[power(0, 2 * k + 2)] = first_pv - 1e-4
        upper[power(0, 2 * k + 2)] = first_pv + 1e-4
    integrality = np.zeros(nvar)
    integrality[[runs(t, m) for t in range(n) for m in range(k)]] = 1
    result = milp(
        cost,
        constraints=LinearConstraint(np.array(rows), low, high),
        bounds=(lower, upper),
        integrality=integrality,
        options={"mip_rel_gap": 0},
    )
    if result.x is None:
        return None, None
    return result.fun / 1000, sum(result.x[power(0, m)] for m in range(k))


def _first_rules(
    db,
    name: str,
    case: dict,
    more_devices: list[dict] | None = None,
    pv_first: bool = False,
    **device,
) -> list[tuple[str, pd.Series]]:
    """Schedule the site of ``case`` (as in :func:`_site_cost`), and return the rules of its devices in the first slot, in the order of the chain.

    ``device`` adds to the flex-model of the storage device, and ``more_devices`` to the whole flex-model.
    A PV panel comes after the storage device in the chain, unless ``pv_first``.
    """
    site, power, load, price_fields, end = _build_site(
        db,
        site_name=f"Reacting modes ({name})",
        consumption_prices=case["import_price"],
        production_prices=case["export_price"],
        load_kw=case["load"],
        n_hours=len(case["load"]),
    )
    start, least, greatest = case["soc"]
    if case.get("target") is not None:
        device["soc-minima"] = [
            {"datetime": end.isoformat(), "value": f"{case['target']} kWh"}
        ]
    flex_model = [
        _battery_flex_model(
            power,
            **{
                "power-capacity": "5 kW",
                "soc-at-start": f"{start} kWh",
                "soc-min": f"{least} kWh",
                "soc-max": f"{greatest} kWh",
                "prefer-charging-sooner": False,
                "operation-modes": _operation_modes(case["modes"]),
                **device,
            },
        )
    ]
    names = {power.id: "first"}
    if case.get("sun"):
        pv = _pv_sensor(db, site)
        names[pv.id] = "first_pv"
        flex_model.append(
            {
                "sensor": pv.id,
                "consumption-capacity": "0 kW",
                "production-capacity": f"{case['sun']} kW",
                "power-capacity": f"{case['sun']} kW",
                "react": True,
            }
        )
        if pv_first:
            flex_model.reverse()
    rules = _compute_reaction(
        site,
        power,
        load,
        price_fields,
        end,
        site_power_capacity=f"{case['hard']} kW",
        flex_model=flex_model + (more_devices or []),
    )
    return [
        (names[model["sensor"]], rules[model["sensor"]]["data"].iloc[0])
        for model in flex_model
    ]


def _planned_mode(rules, case: dict) -> int:
    """The mode the storage device plans to run in, which the rules do not name: of the modes that cover its plan, the one with which the site costs least."""
    plan = {name: rule["p"] * 1000 for name, rule in rules}
    costs = {}
    for m, (lo, hi, _) in enumerate(case["modes"]):
        if lo - 1e-4 <= plan["first"] <= hi + 1e-4:
            cost, _ = _site_cost(**case, **plan, planned_mode=m)
            costs[m] = np.inf if cost is None else cost
    return min(costs, key=costs.get)


def _regrets(rules, case: dict, deviations) -> dict[float, tuple[float, float, float]]:
    """Per deviation (kW), the regret of walking the curves (EUR), the storage device's setpoint and its best one (kW), leaving out deviations no plan can meet."""
    regrets = {}
    planned_mode = _planned_mode(rules, case)
    for deviation in deviations:
        load = [case["load"][0] + deviation, *case["load"][1:]]
        deviated = {**case, "load": load}
        best, best_power = _site_cost(**deviated)
        if best is None:
            continue
        setpoints = {}
        residual = deviation / 1000
        for name, rule in rules:
            setpoint = rule["p"]
            # Right at a jump at zero, the device keeps its plan, which a rounding error in the residual must not hide.
            residual = round(residual, 9)
            if rule["curve"] is not None and residual != 0:
                setpoint = evaluate(rule["curve"], residual)
            residual += setpoint - rule["p"]
            setpoints[name] = setpoint * 1000
        reacted, _ = _site_cost(**deviated, **setpoints, planned_mode=planned_mode)
        regrets[deviation] = (
            np.inf if reacted is None else reacted - best,
            setpoints["first"],
            best_power,
        )
    return regrets


#: Deviations of the uncontrolled load in the first slot (kW).
DEVIATIONS = [-6, -4, -2.7, -1.5, -0.7, 0, 0.7, 1.5, 2.7, 4]


#: The modes of a charger that also has a wide low-power mode each way, next to a better one that starts higher and overlaps it.
OVERLAPPING_CHARGER = [
    (-4.8, -1.4, 0.9),
    (-3, 0, 0.7),
    (0, 0, 1),
    (0, 3, 0.7),
    (1.4, 4.8, 0.9),
]


@pytest.mark.parametrize(
    "case, setpoints",
    [
        pytest.param(
            # What is not discharged now serves the third hour. The charger stops at the edge of the better mode before it goes on in the poorer one.
            dict(
                import_price=[180, 170, 230],
                export_price=[20, 70, 80],
                load=[5, 2.5, -0.5],
                soc=(11.5, 0, 12),
                modes=CHARGER,
            ),
            {-6: -1.4, -2.7: -2.5, -1.5: -3.5, -0.7: -4.3, 0: -4.8, 4: -4.8},
            id="across a mode boundary",
        ),
        pytest.param(
            # Room for 2.1 kWh, and exporting costs money: the poorer mode fits it up to 2.5 kW, where the better mode would overfill the stock.
            dict(
                import_price=[20, 20, 20],
                export_price=[-50, 0, 0],
                load=[-2, 0, 0],
                soc=(9.9, 0, 12),
                modes=CHARGER,
            ),
            {-6: 2.5, -0.7: 2.5, 0: 2, 0.7: 1.4, 2.7: 0, 4: -2},
            id="nearly full",
        ),
        pytest.param(
            # 3 kWh left: it gives 2.4 kW in the poorer mode, and 2.85 kW in the better one.
            dict(
                import_price=[300, 20, 20],
                export_price=[-50, 0, 0],
                load=[2, 0, 0],
                soc=(3, 0, 12),
                modes=CHARGER,
            ),
            {-6: 4, -4: 2, -1.5: -1.4, 0: -2, 0.7: -2.7, 4: -2.85},
            id="nearly empty",
        ),
        pytest.param(
            dict(
                import_price=[220, 20, 300],
                export_price=[80, -80, 250],
                load=[2.5, -1, 2],
                soc=(0.6, 0, 12),
                modes=[
                    (-4.8, -2.5, [0.84, 0.95, 0.63]),
                    (-2.5, -1.4, [0.94, 0.99, 0.74]),
                    (0, 0, 1),
                    (1.4, 2.5, [0.68, 0.71, 0.89]),
                    (2.5, 4.8, [0.73, 0.82, 0.76]),
                ],
            ),
            {-6: 3.5, -4: 1.5, -2.7: 0, 0: 0, 4: 0},
            id="varying efficiencies",
        ),
        pytest.param(
            # Room for 0.5 kWh, which only the poorer mode fits; discharging, 0.583 kW is what makes room for the sun of the later hours.
            dict(
                import_price=[34, 162, 165],
                export_price=[-19, 136, 161],
                load=[-0.5, -0.7, -5.7],
                soc=(11.5, 0, 12),
                modes=OVERLAPPING_CHARGER,
            ),
            {-6: 0.714, -0.7: 0.714, 0: 0.5, 0.7: -0.2, 1.5: -0.583, 4: -0.583},
            id="overlapping modes",
        ),
        pytest.param(
            # The trades with one other slot at a time overrate the energy here, which must not tempt the charger away from its plan.
            dict(
                import_price=[100, 150, 260],
                export_price=[-100, 50, 210],
                load=[4.5, 4, 0.5],
                soc=(6.9, 0, 12),
                modes=CHARGER,
            ),
            {-6: 2.5, -0.7: 2.5, 0: 2.5, 0.7: 2.5, 4: 2.5},
            id="charging as planned",
        ),
        pytest.param(
            dict(
                import_price=[30, -40, 230],
                export_price=[-90, -240, 90],
                load=[-1.5, -4.5, -0.5],
                soc=(7.1, 0, 12),
                modes=CHARGER,
            ),
            {-6: 0, -0.7: 0, 0: 0, 0.7: 0, 2.7: -1.4, 4: -2.5},
            id="idle as planned",
        ),
    ],
)
def test_curve_gives_the_best_setpoint(app, db, request, case, setpoints):
    """The curve of a two-way charger that converts worse at low power gives what re-optimising the site would, whatever the mode that takes."""
    case = {"hard": 12, **case}
    name = request.node.callspec.id
    rules = _first_rules(db, name, case)
    regrets = _regrets(rules, case, DEVIATIONS)
    assert len(regrets) == len(DEVIATIONS)
    for deviation, setpoint in setpoints.items():
        assert regrets[deviation][1] == pytest.approx(setpoint, abs=5e-3), deviation
    assert max(regret for regret, _, _ in regrets.values()) <= 1e-4


@pytest.mark.parametrize(
    "case, setpoints",
    [
        (
            # Extra sun first spares the charger's stock, down to the edge of its better mode, and beyond that the panel is curtailed only to bridge the charger's hole.
            dict(
                import_price=[110, 270, 90],
                export_price=[60, 100, 60],
                load=[-1.5, -4, 1.5],
                soc=(11.1, 0, 12),
            ),
            {-6: 0, -4: -1.4, -2.7: -1.8, 0: -4.5, 4: -4.5},
        ),
        (
            dict(
                import_price=[180, 250, 50],
                export_price=[110, 210, 20],
                load=[-6, 7.5, -4.5],
                soc=(5.1, 0, 12),
            ),
            {-6: 4.8, -4: 4, -1.5: 1.5, 0: 0, 4: 0},
        ),
    ],
)
def test_an_earlier_device_counts_on_the_modes_of_a_later_one(
    app, db, request, case, setpoints
):
    """A PV panel that reacts before the charger leaves it what is worth more to the charger, given how the charger converts in each mode."""
    case = {"hard": 12, "modes": CHARGER, "sun": 6, **case}
    rules = _first_rules(db, request.node.callspec.id, case, pv_first=True)
    regrets = _regrets(rules, case, DEVIATIONS)
    for deviation, setpoint in setpoints.items():
        assert regrets[deviation][1] == pytest.approx(setpoint, abs=5e-3), deviation
    assert max(regret for regret, _, _ in regrets.values()) <= 1e-4


def _random_case(kind: str, seed: int) -> dict:
    """A random small site over three hours (see :func:`_site_cost`), in half the cases with a stock near one of its limits."""
    rng = np.random.default_rng(seed)
    n = 3
    import_price = [float(v) for v in np.round(rng.uniform(20, 300, n))]
    case = dict(
        import_price=import_price,
        export_price=[
            float(v - d) for v, d in zip(import_price, np.round(rng.uniform(0, 200, n)))
        ],
        load=[float(v) for v in np.round(rng.uniform(-6, 8, n), 1)],
        soc=([0.6, 11.5, *np.round(rng.uniform(0, 12, 2), 1)][seed % 4], 0.0, 12.0),
        hard=12.0,
        modes=CHARGER,
    )
    if kind == "varying":
        case["modes"] = [
            (
                (lo, hi, [float(v) for v in np.round(rng.uniform(0.6, 1, n), 2)])
                if (lo, hi) != (0, 0)
                else (lo, hi, 1)
            )
            for lo, hi, _ in CHARGER
        ]
    elif kind == "overlapping":
        case["modes"] = OVERLAPPING_CHARGER
    elif kind == "with PV":
        case["sun"] = 6.0
    elif kind == "with a target":
        target = case["soc"][0] + np.round(rng.uniform(-3, 6), 1)
        case["target"] = float(np.clip(target, 0, 12))
    return case


@pytest.mark.parametrize(
    "kind", ["plain", "varying", "overlapping", "with PV", "with a target"]
)
def test_random_sites_react_safely_and_mostly_at_best(app, db, kind):
    """On random sites, the curves keep the stock within its limits, keep the plan where nothing deviates, and mostly give the best setpoint.

    Some regret remains, as for any device with a hole between its modes: a trade that needs a jump to another mode in the other slot is not counted.
    """
    regrets = []
    for seed in range(30, 42):
        case = _random_case(kind, seed)
        rules = _first_rules(db, f"random {seed} {kind}", case)
        per_deviation = _regrets(rules, case, DEVIATIONS)
        assert per_deviation[0][0] <= 1e-4, f"seed {seed} leaves its plan"
        regrets += [regret for regret, _, _ in per_deviation.values()]
    assert np.isfinite(regrets).all(), "a setpoint takes the stock past its limits"
    assert np.mean(np.array(regrets) <= 1e-4) >= 0.8


@pytest.mark.parametrize("seed", [0, 1, 2, 3, 4, 5])
def test_modes_that_state_the_devices_efficiency_change_nothing(app, db, seed):
    """Modes that all state what the device states give the curve of a device whose modes state nothing."""
    case = _random_case("plain", seed)
    case["modes"] = [(lo, hi, 0.9) for lo, hi, _ in CHARGER]
    modes = _operation_modes(case["modes"])
    for mode in modes:
        mode.pop("charging-efficiency", None)
        mode.pop("discharging-efficiency", None)
    (_, own), (_, plain) = (
        *_first_rules(db, f"equal {seed}", case),
        *_first_rules(
            db,
            f"equal {seed}",
            case,
            **{
                "operation-modes": modes,
                "charging-efficiency": "90%",
                "discharging-efficiency": "90%",
            },
        ),
    )
    np.testing.assert_allclose(own["curve"], plain["curve"], atol=1e-6)
    np.testing.assert_allclose(own["band"], plain["band"], atol=1e-6)


def test_a_gap_in_the_efficiencies_of_a_mode_takes_that_of_the_device(app, db):
    """Where a mode's time series has no value, its reaction converts at the device's own efficiency, as its plan does."""
    case = _random_case("plain", 2)
    given = _operation_modes([*CHARGER[:4], (2.5, 4.8, [0.7, 0.9, 0.9])])
    gapped = _operation_modes([*CHARGER[:4], (2.5, 4.8, [0.7, 0.9, 0.9])])
    del gapped[-1]["charging-efficiency"][0]
    curves = [
        _first_rules(
            db,
            "gap",
            case,
            **{"operation-modes": modes, "charging-efficiency": efficiency},
        )[0][1]["curve"]
        for modes, efficiency in [(given, "95%"), (gapped, "70%"), (gapped, "95%")]
    ]
    np.testing.assert_allclose(curves[0], curves[1], atol=1e-9)
    assert curves[1] != curves[2]


def _pieces(
    bands: list[PowerBand],
    p: float,
    planned: int,
    stock_changes=None,
    directions=frozenset(REACTION_DIRECTIONS),
) -> list[ModePiece]:
    """The pieces of a device with these modes (in kW, for legibility) and a planned power, in a single slot."""
    index = initialize_index(START, START + pd.Timedelta(hours=1), pd.Timedelta("1h"))
    constraints = pd.DataFrame(
        {
            "derivative min": -5.0,
            "derivative max": 5.0,
            "derivative equals": np.nan,
            "derivative up efficiency": 1.0,
            "derivative down efficiency": 1.0,
        },
        index=index,
    )
    constraints.attrs["operation_modes"] = [
        band._replace(
            up_efficiency=(band.up_efficiency or 1.0,),
            down_efficiency=(band.down_efficiency or 1.0,),
        )
        for band in bands
    ]
    constraints.attrs["planned_modes"] = [planned]
    if stock_changes is not None:
        stock_changes = tuple(np.array([change]) for change in stock_changes)
    return StorageScheduler.__new__(StorageScheduler)._mode_pieces(
        0,
        [pd.Series([p], index=index)],
        [constraints],
        set(directions),
        1e-6,
        stock_changes=stock_changes,
    )[0]


OVERLAPPING = [PowerBand(0, 0), PowerBand(0, 3, 0.7), PowerBand(1.4, 4.8, 0.9)]


@pytest.mark.parametrize(
    "p, planned, expected",
    [
        # Idle: below 1.4 only the poor mode runs, and from there on the better one is taken.
        (0, 0, [(0, 1.4, 0.7, True), (1.4, 4.8, 0.9, False)]),
        # The plan runs in the poor mode, so the device stays in it as long as it can.
        (2, 1, [(0, 3, 0.7, True), (3, 4.8, 0.9, False)]),
        (2, 2, [(0, 1.4, 0.7, False), (1.4, 4.8, 0.9, True)]),
    ],
)
def test_each_power_belongs_to_one_of_the_overlapping_modes(p, planned, expected):
    """A setpoint does not name a mode, so where modes overlap, it means the planned one if that covers it, or else the most efficient one."""
    assert _pieces(OVERLAPPING, p, planned) == [ModePiece(*piece) for piece in expected]


def test_room_in_the_stock_is_room_in_power_per_mode():
    """The same room of 2.1 kWh is worth more power in a mode that stores less of it, and a better mode that starts too high for it is left out.

    As the better mode would start right where the poor one ends, that very power is left out as well.
    """
    bands = [PowerBand(0, 0), PowerBand(1.4, 2.5, 0.8), PowerBand(2.5, 4.8, 0.95)]
    idle, poor, better = _pieces(bands, 0, 0, stock_changes=(-1, 3.8))
    assert (poor.lo, poor.hi) == (1.4, 2.5)
    assert (better.lo, better.hi) == pytest.approx((2.5, 4))
    idle, poor = _pieces(bands, 0, 0, stock_changes=(-1, 2.1))
    assert poor.lo == 1.4
    assert poor.hi == pytest.approx(2.5, abs=1e-5) and poor.hi < 2.5
    idle, poor = _pieces(bands, 0, 0, stock_changes=(-1, 1.6))
    assert poor.hi == pytest.approx(2)


def test_a_mode_that_discharges_draws_more_than_it_gives():
    """Discharging takes one over its efficiency from the stock, and only the reaction's directions are open."""
    bands = [PowerBand(-5, 5, 0.9, 0.8)]
    assert _pieces(bands, 0, 0) == [
        ModePiece(-5, 0, 1 / 0.8, True),
        ModePiece(0, 5, 0.9, True),
    ]
    assert _pieces(bands, 1, 0, directions={"consumption-up"}) == [
        ModePiece(1, 5, 0.9, True)
    ]


def test_a_mode_that_stores_nothing_reacts_for_free(app, db):
    """A mode with a charging efficiency of 0% takes surplus sun without filling the stock, which pays where exporting costs money."""
    case = dict(
        import_price=[100, 100, 100],
        export_price=[-50, 50, 50],
        load=[0.0, 1, 1],
        soc=(12, 0, 12),
        modes=[(0, 0, 1), (0, 4.8, 0)],
        hard=12,
    )
    ((_, rule),) = _first_rules(db, "stores nothing", case)
    assert evaluate(rule["curve"], -0.003) == pytest.approx(0.003)
    assert evaluate(rule["curve"], 0.003) == pytest.approx(0)


def test_a_charger_with_mode_efficiencies_shares_a_feeder(app, db):
    """Behind a feeder with a breach-priced capacity, the charger gets its groups' reference, range and curve, and its own curve leaves the feeder to the client."""
    from flexmeasures.data.models.generic_assets import GenericAsset

    case = _random_case("plain", 2)
    case["load"][0] = -5.0
    ((_, alone),) = _first_rules(db, "feeder", case)
    site = (
        db.session.query(GenericAsset).filter_by(name="Reacting modes (feeder)").one()
    )
    feeder = (
        db.session.query(GenericAsset)
        .filter_by(name="feeder", parent_asset_id=site.id)
        .one_or_none()
    )
    if feeder is None:
        feeder = GenericAsset(
            name="feeder",
            generic_asset_type=site.generic_asset_type,
            parent_asset_id=site.id,
        )
        db.session.add(feeder)
        db.session.flush()
    rules = _first_rules(
        db,
        "feeder",
        case,
        more_devices=[
            {
                "asset": feeder.id,
                "power-capacity": "20 kW",
                "consumption-capacity": "10 kW",
            }
        ],
        group={"asset": feeder.id},
    )
    ((_, behind_feeder),) = rules
    np.testing.assert_allclose(behind_feeder["curve"], alone["curve"], atol=1e-9)
    (group,) = behind_feeder["groups"]
    assert group["range"][1] == pytest.approx(0.01 - alone["p"])
    # The feeder never binds, so its flow follows the charger's own curve.
    for deviation in (-0.004, -0.002, 0.001):
        assert evaluate(tuple(zip(*group["curve"])), deviation) == pytest.approx(
            evaluate(alone["curve"], deviation) - alone["p"], abs=1e-6
        )
