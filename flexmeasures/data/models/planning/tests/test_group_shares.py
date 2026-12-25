"""Devices that belong to a group for a share of their power, or to several groups, such as the phases of a connection (issue #3098)."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest
from marshmallow import ValidationError

from flexmeasures.data.models.planning.storage import StorageScheduler
from flexmeasures.data.models.planning.tests.test_group_constraints import (
    make_group_sensor,
    make_output_sensor,
    make_sensors,
    make_sub_asset,
)
from flexmeasures.data.models.planning.tests.test_reaction import (
    _battery_flex_model,
    _build_site,
    _charger,
    _compute_reaction,
)
from flexmeasures.data.models.planning.tests.test_response_curve import (
    _feeder,
    _member_power,
    evaluate,
)
from flexmeasures.data.models.planning.utils import evaluate_curve

#: Run every test in this module under both scheduler backends (see conftest).
RUN_UNDER_EACH_SOLVER = True

START = pd.Timestamp("2023-01-01T00:00:00", tz="Europe/Amsterdam")
HOUR = pd.Timedelta(hours=1)
PHASES = ("L1", "L2", "L3")
#: 25 A at 230 V
PHASE_KW = 5.75


def _series(values: list[float], unit: str) -> list[dict]:
    """An hourly time series, as a flex-config takes it."""
    return [
        {
            "start": (START + i * HOUR).isoformat(),
            "duration": "PT1H",
            "value": f"{value} {unit}",
        }
        for i, value in enumerate(values)
    ]


def _schedule(site, flex_model: list[dict], prices: list[float], **flex_context):
    """Schedule the site for as many hours as there are prices, and return each sensor's schedule (kW) and the total costs."""
    scheduler = StorageScheduler(
        asset_or_sensor=site,
        start=START,
        end=START + len(prices) * HOUR,
        resolution=HOUR,
        belief_time=START,
        flex_model=flex_model,
        flex_context={
            "consumption-price": _series(prices, "EUR/MWh"),
            "production-price": _series(prices, "EUR/MWh"),
            "site-power-capacity": "100 kW",
            **flex_context,
        },
        return_multiple=True,
    )
    results = scheduler.compute()
    schedules = {
        result["sensor"]: result["data"] * 1000
        for result in results
        if result["name"] in ("storage_schedule", "consumption_schedule")
    }
    (costs,) = (r["data"] for r in results if r["name"] == "commitment_costs")
    return schedules, sum(costs.values())


def _phase_groups(db, site) -> tuple[list, list[dict]]:
    """A phase of the site's connection per group, each with its own asset, hard limit and output sensor for its flow."""
    phases = [make_sub_asset(db, site) for _ in PHASES]
    outputs = [make_output_sensor(db, phase) for phase in phases]
    entries = [
        {
            "asset": phase.id,
            "power-capacity": f"{PHASE_KW} kW",
            "consumption": {"sensor": output.id},
        }
        for phase, output in zip(phases, outputs)
    ]
    return list(zip(phases, outputs)), entries


#: Paid to consume in the first two hours, and paid well to produce in the last two.
PRICES = [-100, -90, 300, 310]
#: The single-phase charger has to charge 8 kWh in the first two hours, which leaves less room on its phase.
SINGLE_PHASE_TARGET = "0.008 MWh"


def _storage(sensor, power_kw, soc_kwh, share=1.0, **extra) -> dict:
    """A storage device, or (with a ``share``) that share of one."""
    return {
        "sensor": sensor.id,
        "power-capacity": f"{power_kw * share} kW",
        "soc-at-start": "0 MWh",
        "soc-min": "0 MWh",
        "soc-max": f"{soc_kwh * share / 1000} MWh",
        "roundtrip-efficiency": "100%",
        **extra,
    }


def _single_phase_charger(sensor, phase) -> dict:
    return _storage(
        sensor,
        7.4,
        8,
        **{
            "production-capacity": "0 kW",
            "soc-targets": [
                {
                    "datetime": (START + 2 * HOUR).isoformat(),
                    "value": SINGLE_PHASE_TARGET,
                }
            ],
            "group": {"asset": phase.id},
        },
    )


def _three_phase_site(db, building):
    """A site behind three phases of 25 A, with a three-phase battery, a three-phase charger, and a charger on L1 only, each scheduled as one device."""
    site = make_sub_asset(db, building)
    battery, charger, single = make_sensors(db, site, n=3)
    phases, group_entries = _phase_groups(db, site)
    all_phases = [{"asset": phase.id, "share": "1/3"} for phase, _ in phases]
    flex_model = [
        _storage(battery, 20, 100, group=all_phases),
        _storage(charger, 11, 100, group=all_phases, **{"production-capacity": "0 kW"}),
        _single_phase_charger(single, phases[0][0]),
        *group_entries,
    ]
    return site, (battery, charger, single), phases, flex_model


def test_every_phase_stays_within_its_limit(db, building):
    """A three-phase battery and charger and a single-phase charger keep every phase within 25 A, in both directions, and use the phases fully.

    The single-phase charger takes its room on L1 only, so L2 and L3 have room left there that no balanced device can use.
    """
    site, (battery, charger, single), phases, flex_model = _three_phase_site(
        db, building
    )
    schedules, _ = _schedule(site, flex_model, PRICES)

    balanced = schedules[battery] + schedules[charger]
    flows = [balanced / 3 + schedules[single], balanced / 3, balanced / 3]
    for flow, (_, output) in zip(flows, phases):
        assert (flow.abs() <= PHASE_KW + 1e-6).all(), flow
        # Each phase's own schedule is that phase's flow, not the full power of its devices.
        assert schedules[output].values == pytest.approx(flow.values, abs=1e-6)
    # Charging, L1 is full, with the single-phase charger on it.
    assert schedules[single].sum() == pytest.approx(8)
    assert flows[0].iloc[:2].values == pytest.approx([PHASE_KW] * 2, abs=1e-6)
    assert flows[1].iloc[:2].sum() == pytest.approx(2 * PHASE_KW - 8, abs=1e-6)
    # Discharging, the battery feeds in on all three phases, up to the limit of each.
    assert schedules[battery].iloc[3] == pytest.approx(-3 * PHASE_KW, abs=1e-6)
    assert (schedules[charger] >= -1e-6).all()


def test_a_battery_discharges_up_to_the_limit_of_its_phases(db, building):
    """With enough energy stored, a 20 kW battery on three phases of 5.75 kW discharges at the three phases' power together, 17.25 kW."""
    site = make_sub_asset(db, building)
    (battery,) = make_sensors(db, site, n=1)
    phases, group_entries = _phase_groups(db, site)
    group = [{"asset": phase.id, "share": "1/3"} for phase, _ in phases]
    flex_model = [
        {**_storage(battery, 20, 100, group=group), "soc-at-start": "0.1 MWh"},
        *group_entries,
    ]
    schedules, _ = _schedule(site, flex_model, [300, 310])
    assert schedules[battery].values == pytest.approx([-17.25] * 2, abs=1e-6)


def test_one_device_with_shares_equals_coupled_devices_per_phase(db, building):
    """A device with a share on each phase gives the schedule and costs of the model it replaces: an entry per device and phase, coupled to run in step.

    Coupled entries take devices that run one way only, so here the battery only charges
    (see test_highspy_equivalence for a battery that runs both ways, coupled in the solver).
    """
    site, (battery, charger, single), phases, flex_model = _three_phase_site(
        db, building
    )
    one_way = {"production-capacity": "0 kW"}
    # Each device's energy is limited, so the hours have to be shared out among them.
    flex_model[0] = _storage(battery, 9, 13, group=flex_model[0]["group"], **one_way)
    flex_model[1] = _storage(charger, 11, 12, group=flex_model[1]["group"], **one_way)
    prices = [-70, -60, -100, -80]
    schedules, costs = _schedule(site, flex_model, prices)

    coupled = []
    for name, power_kw, soc_kwh in (("battery", 9, 13), ("charger", 11, 12)):
        for sensor, (phase, _) in zip(make_sensors(db, site, n=3), phases):
            coupled.append(
                _storage(
                    sensor,
                    power_kw,
                    soc_kwh,
                    share=1 / 3,
                    group={"asset": phase.id},
                    coupling=name,
                    **one_way,
                )
            )
    coupled += flex_model[2:]
    coupled_schedules, coupled_costs = _schedule(site, coupled, prices)

    assert costs == pytest.approx(coupled_costs, abs=1e-6)
    assert schedules[phases[1][1]].sum() == pytest.approx((13 + 12) / 3, abs=1e-2)
    for _, output in phases:
        # The devices can swap energy among them, but not change what the phases carry.
        assert schedules[output].values == pytest.approx(
            coupled_schedules[output].values, abs=1e-6
        )


def test_a_list_with_one_full_share_is_the_same_as_one_group(db, building):
    """Naming one group, in a list or with a share of 100%, is the model of a plain ``group``."""
    site = make_sub_asset(db, building)
    (battery,) = make_sensors(db, site, n=1)
    feeder = make_group_sensor(db, site)

    results = []
    for group in (
        {"sensor": feeder.id},
        [{"sensor": feeder.id}],
        {"sensor": feeder.id, "share": "100%"},
    ):
        schedules, costs = _schedule(
            site,
            [
                _storage(battery, 10, 100, group=group),
                {"sensor": feeder.id, "power-capacity": "4 kW"},
            ],
            PRICES,
        )
        results.append((list(schedules[battery]), list(schedules[feeder]), costs))
    assert results[0][0] == pytest.approx([4, 4, -4, -4], abs=1e-6)
    assert results[1] == results[0]
    assert results[2] == results[0]


def test_a_soft_limit_and_a_scoped_commitment_count_shares(db, building):
    """A breach-priced limit, and a commitment scoped to the group, bind the group's flow, in which a device counts for its share.

    A battery with half its power on a feeder with a breach-priced 2 kW may charge at 4 kW;
    a commitment that prices the feeder's consumption beyond 1.5 kW, dearer than charging pays, holds it at 3 kW.
    """
    site = make_sub_asset(db, building)
    (battery,) = make_sensors(db, site, n=1)
    feeder = make_group_sensor(db, site)
    flex_model = [
        _storage(
            battery, 10, 100, group=[{"sensor": feeder.id, "share": 0.5}]
        ),  # a number will do, too
        {
            "sensor": feeder.id,
            "power-capacity": "100 kW",
            "consumption-capacity": "2 kW",
            "production-capacity": "1 kW",
        },
    ]
    schedules, _ = _schedule(site, flex_model, PRICES)
    assert schedules[battery].values == pytest.approx([4, 4, -2, -2], abs=1e-5)
    assert schedules[feeder].values == pytest.approx([2, 2, -1, -1], abs=1e-5)

    commitment = {
        "name": "a contract on the feeder",
        "baseline": "1.5 kW",
        "up-price": "10000 EUR/MWh",
        "down-price": "0 EUR/MWh",
        "group": {"sensor": feeder.id},
    }
    schedules, _ = _schedule(site, flex_model, PRICES, commitments=[commitment])
    assert schedules[battery].iloc[:2].values == pytest.approx([3, 3], abs=1e-5)


def test_shares_multiply_through_nested_groups(db, building):
    """A device in one group may still have nested groups, with a share at each level: half of half its power counts towards the outer group."""
    site = make_sub_asset(db, building)
    battery, load = make_sensors(db, site, n=2)
    inner, outer = make_group_sensor(db, site), make_group_sensor(db, site)
    schedules, _ = _schedule(
        site,
        [
            _storage(battery, 20, 100, group={"sensor": inner.id, "share": "50%"}),
            {
                "sensor": inner.id,
                "power-capacity": "100 kW",
                "group": {"sensor": outer.id, "share": "1/2"},
            },
            {"sensor": outer.id, "power-capacity": "3 kW"},
        ],
        PRICES,
    )
    assert schedules[battery].values == pytest.approx([12, 12, -12, -12], abs=1e-6)
    assert schedules[inner].values == pytest.approx([6, 6, -6, -6], abs=1e-6)
    assert schedules[outer].values == pytest.approx([3, 3, -3, -3], abs=1e-6)


# --- what is refused


def _refusal(site, flex_model) -> str:
    with pytest.raises(ValidationError) as error:
        _schedule(site, flex_model, PRICES)
    return str(error.value)


def test_overlapping_groups_that_nest_are_refused(db, building):
    """A device in several groups is refused if one of them belongs to a group itself, and so is a group that belongs to several groups."""
    site = make_sub_asset(db, building)
    (battery,) = make_sensors(db, site, n=1)
    a, b, outer = (make_group_sensor(db, site) for _ in range(3))
    capacity = {"power-capacity": "5 kW"}
    both = [{"sensor": a.id, "share": "1/2"}, {"sensor": b.id, "share": "1/2"}]

    message = _refusal(
        site,
        [
            _storage(battery, 10, 100, group=both),
            {"sensor": a.id, **capacity},
            {"sensor": b.id, **capacity, "group": {"sensor": outer.id}},
            {"sensor": outer.id, **capacity},
        ],
    )
    assert f"sensor {battery.id} belongs to several groups" in message
    assert f"sensor {b.id} belongs to a group itself (sensor {outer.id})" in message

    message = _refusal(
        site,
        [
            _storage(battery, 10, 100, group={"sensor": outer.id}),
            {"sensor": outer.id, **capacity, "group": both},
            {"sensor": a.id, **capacity},
            {"sensor": b.id, **capacity},
        ],
    )
    assert f"group on sensor {outer.id} belongs to several groups itself" in message


@pytest.mark.parametrize("capacity", ["consumption-capacity", "production-capacity"])
def test_reacting_in_several_groups_with_a_soft_limit_is_refused(
    db, building, capacity
):
    """How far overlapping groups give way to a reaction is not worked out, so a reacting device in several groups takes hard limits only.

    Without ``react``, or in one group, the same soft limit is fine.
    """
    site = make_sub_asset(db, building)
    (battery,) = make_sensors(db, site, n=1)
    a, b = make_group_sensor(db, site), make_group_sensor(db, site)
    groups = [{"sensor": a.id, "share": "1/2"}, {"sensor": b.id, "share": "1/2"}]
    entries = [
        {"sensor": a.id, "power-capacity": "5 kW"},
        {"sensor": b.id, "power-capacity": "5 kW", capacity: "3 kW"},
    ]
    message = _refusal(
        site, [_storage(battery, 10, 100, group=groups, react=True), *entries]
    )
    assert f"sensor {b.id} has a breach-priced limit (its {capacity})" in message

    _schedule(site, [_storage(battery, 10, 100, group=groups), *entries], PRICES)
    _schedule(
        site,
        [_storage(battery, 10, 100, group=groups[1], react=True), entries[1]],
        PRICES,
    )


# --- reactions


def _phase_flows(rules: list[dict], setpoints: list[float]) -> dict[str, float]:
    """Each group's flow at the given setpoints, from its reference and its members' shares."""
    moved = {
        rule["sensor"]: setpoint - float(rule["p"])
        for rule, setpoint in zip(rules, setpoints)
    }
    flows = {}
    for rule in rules:
        for group in rule["groups"]:
            flows[group["group"]] = group["reference"] + sum(
                share * moved.get(member, 0.0)
                for member, share in zip(group["members"], group["shares"])
            )
    return flows


def _in_series_with_shares(rules: list[dict], deviation: float) -> list[float]:
    """The setpoints of devices reacting in series, as a client that knows the shares works them out.

    Each device is given the deviation plus what the devices before it moved, takes its curve's value there,
    and is capped where a group's room runs out: that room, less the shares of the others' moves, divided by its own share.
    A group's range is widened as far as its curve goes at the deviation.
    """
    plans = [float(rule["p"]) for rule in rules]
    moves = {rule["sensor"]: 0.0 for rule in rules}
    residual = deviation
    for rule, plan in zip(rules, plans):
        low, high = -np.inf, np.inf
        for group in rule["groups"]:
            shares = dict(zip(group["members"], group["shares"]))
            share = shares.pop(rule["sensor"])
            others = sum(s * moves.get(member, 0.0) for member, s in shares.items())
            group_low, group_high = group["range"]
            if "curve" in group:
                move = evaluate_curve(group["curve"], deviation)
                group_low, group_high = min(group_low, move), max(group_high, move)
            low = max(low, (group_low - others) / share)
            high = min(high, (group_high - others) / share)
        move = min(max(evaluate(rule["curve"], residual) - plan, low), high)
        moves[rule["sensor"]] = move
        residual += move
    return [plan + moves[rule["sensor"]] for rule, plan in zip(rules, plans)]


def _rules(computed: dict, sensors: list) -> list[dict]:
    rules = []
    for sensor in sensors:
        rule = computed[sensor.id]["data"].iloc[0].to_dict()
        rule["sensor"] = sensor
        rules.append(rule)
    return rules


def _phase_sensors(db, site) -> list:
    return [_member_power(db, site, f"phase {phase}") for phase in PHASES]


def test_reactions_keep_every_phase_within_its_limit(app, db):
    """Three-phase and single-phase devices each react on their own curve; with the groups' ranges and the members' shares, no phase goes past 25 A.

    A car charging on L1 leaves little room there, so the three-phase battery is capped by L1, at three times the room L1 has left in its own power.
    """
    site, battery, load_sensor, price_fields, end = _build_site(
        db,
        site_name="Reactions on three phases",
        consumption_prices=[60, 50],
        production_prices=[5, 5],
        load_kw=[-6, 6],
        n_hours=2,
    )
    phases = _phase_sensors(db, site)
    single = _member_power(db, site, "single-phase charger")
    three_phase = [{"sensor": phase.id, "share": "1/3"} for phase in phases]
    computed = _compute_reaction(
        site,
        battery,
        load_sensor,
        price_fields,
        end,
        site_power_capacity="100 kW",
        flex_model=[
            _charger(single, group={"sensor": phases[0].id}),
            _battery_flex_model(
                battery,
                group=three_phase,
                **{
                    "soc-at-start": "0.02 MWh",
                    "soc-max": "0.1 MWh",
                    "power-capacity": "30 kW",
                },
            ),
            *(
                {"sensor": phase.id, "power-capacity": f"{PHASE_KW} kW"}
                for phase in phases
            ),
        ],
    )
    rules = _rules(computed, [single, battery])
    charger_rule, battery_rule = rules
    assert [g["group"] for g in charger_rule["groups"]] == [f"sensor:{phases[0].id}"]
    assert [g["group"] for g in battery_rule["groups"]] == [
        f"sensor:{phase.id}" for phase in phases
    ]
    l1, l2, l3 = battery_rule["groups"]
    assert dict(zip(l1["members"], l1["shares"])) == {
        single: 1,
        battery: pytest.approx(1 / 3),
    }
    # Each phase's reference is its planned flow, and its range runs to its limit, both in the phase's own flow.
    p_single, p_battery = float(charger_rule["p"]), float(battery_rule["p"])
    assert l1["reference"] == pytest.approx(p_single + p_battery / 3, abs=1e-9)
    assert l2["reference"] == l3["reference"] == pytest.approx(p_battery / 3, abs=1e-9)
    for group in (l1, l2, l3):
        assert group["range"] == pytest.approx(
            (
                -PHASE_KW / 1000 - group["reference"],
                PHASE_KW / 1000 - group["reference"],
            ),
            abs=1e-9,
        )
        assert "curve" not in group  # hard limits get none

    fullest = 0.0
    for deviation in np.linspace(-0.06, 0.06, 241):
        setpoints = _in_series_with_shares(rules, float(deviation))
        flows = _phase_flows(rules, setpoints)
        assert all(abs(flow) <= PHASE_KW / 1000 + 1e-9 for flow in flows.values()), (
            deviation,
            setpoints,
            flows,
        )
        fullest = max(fullest, max(abs(flow) for flow in flows.values()))
    # The phases are used in full, both ways.
    assert fullest == pytest.approx(PHASE_KW / 1000, abs=1e-9)
    assert _in_series_with_shares(rules, 0.06)[1] < -3 * PHASE_KW / 1000 + 1e-9


def _behind_a_feeder(
    db, name: str, members: dict[str, float], limits_kw, shares, site_kw: float = 1
):
    """Rules of batteries (name to kW) behind a feeder with a breach-priced and a hard limit (kW), at a site with a small connection and surplus sun."""
    site, first, load_sensor, price_fields, end = _build_site(
        db,
        site_name=name,
        consumption_prices=[60, 50],
        production_prices=[5, 5],
        load_kw=[-2, 0.5],
        n_hours=2,
    )
    feeder = _feeder(db, site)
    sensors = [first] + [_member_power(db, site, n) for n in list(members)[1:]]
    soft_kw, hard_kw = limits_kw
    computed = _compute_reaction(
        site,
        first,
        load_sensor,
        price_fields,
        end,
        site_power_capacity=f"{site_kw} kW",
        flex_model=[
            *(
                _battery_flex_model(
                    sensor,
                    group={"sensor": feeder.id, "share": share},
                    **{
                        "soc-at-start": "0 MWh",
                        "power-capacity": f"{power_kw} kW",
                        "soc-max": f"{2 * power_kw / 1000} MWh",
                    },
                )
                for sensor, power_kw, share in zip(sensors, members.values(), shares)
            ),
            {
                "sensor": feeder.id,
                "power-capacity": f"{hard_kw} kW",
                "consumption-capacity": f"{soft_kw} kW",
            },
        ],
    )
    return _rules(computed, sensors)


@pytest.mark.parametrize("site_kw", [1, 10])
def test_a_group_curve_scales_with_equal_shares(app, db, site_kw):
    """Two batteries with half their power behind a feeder with half the limits react as with all of it behind the full feeder: the group's own numbers are halved.

    Behind a 1 kW connection the feeder gives way right away, and behind a 10 kW one it first holds at its limit.
    """
    members = {"battery": 10, "second battery": 5}
    full, half = (
        _behind_a_feeder(
            db, f"{name} shares ({site_kw} kW)", members, limits_kw, shares, site_kw
        )
        for name, limits_kw, shares in (
            ("Full", (3, 12), (1, 1)),
            ("Half", (1.5, 6), ("1/2", "1/2")),
        )
    )
    for rule, half_rule in zip(full, half):
        assert float(half_rule["p"]) == pytest.approx(float(rule["p"]), abs=1e-9)
        (group,), (half_group,) = rule["groups"], half_rule["groups"]
        assert half_group["reference"] == pytest.approx(group["reference"] / 2)
        assert half_group["range"] == pytest.approx([x / 2 for x in group["range"]])
        assert "curve" in group
        for deviation in np.linspace(-0.03, 0.03, 121):
            assert evaluate_curve(half_group["curve"], deviation) == pytest.approx(
                evaluate_curve(group["curve"], deviation) / 2, abs=1e-9
            )
    for deviation in np.linspace(-0.03, 0.03, 61):
        assert _in_series_with_shares(half, deviation) == pytest.approx(
            _in_series_with_shares(full, deviation), abs=1e-9
        )


@pytest.mark.parametrize("shares", [("1/2", 1), (1, "1/4")])
def test_a_group_curve_weighs_members_with_different_shares(app, db, shares):
    """Where breaching the feeder pays, its curve goes as far as its members can take together, each counting for its share, and the site keeps within its export limit."""
    members = {"battery": 10, "second battery": 5}
    rules = _behind_a_feeder(db, f"Shares {shares}", members, (3, 100), shares)
    (group,) = rules[0]["groups"]
    rooms = [kw / 1000 - float(r["p"]) for kw, r in zip(members.values(), rules)]
    assert max(move for _, move in group["curve"]) == pytest.approx(
        sum(share * room for share, room in zip(group["shares"], rooms)), abs=1e-9
    )
    reference = float(rules[0]["reference"])
    for deviation in np.linspace(-0.02, 0.0, 201):
        setpoints = _in_series_with_shares(rules, float(deviation))
        if sum(setpoints) < sum(members.values()) / 1000 - 1e-9:
            assert reference + deviation + sum(setpoints) >= -0.001 - 1e-9, (
                deviation,
                setpoints,
            )
        # The feeder does go past its limit where the curve says so, and no further.
        moved = _phase_flows(rules, setpoints)[group["group"]] - group["reference"]
        assert (
            moved
            <= max(group["range"][1], evaluate_curve(group["curve"], deviation)) + 1e-9
        )


@pytest.mark.parametrize("up_price, setpoint_kw", [(100000, 4), (60, 5)])
def test_a_scoped_commitment_bends_the_curve_at_the_groups_share(
    app, db, up_price, setpoint_kw
):
    """A commitment on a group is a kink in the device's curve where the group's flow reaches its baseline, which half a battery does at twice that power.

    Beyond it, each kW of the battery costs half the commitment's price:
    a high price stops the battery there, whereas half of 60 EUR/MWh is less than storing the sun saves.
    """
    site, battery, load_sensor, price_fields, end = _build_site(
        db,
        site_name="Kink of a scoped commitment",
        consumption_prices=[60, 50],
        production_prices=[5, 5],
        load_kw=[-2, 6],
        n_hours=2,
    )
    feeder = _feeder(db, site)
    computed = _compute_reaction(
        site,
        battery,
        load_sensor,
        price_fields,
        end,
        site_power_capacity="100 kW",
        flex_model=[
            _battery_flex_model(
                battery,
                group={"sensor": feeder.id, "share": "1/2"},
                **{"soc-at-start": "0 MWh"},
            ),
            {"sensor": feeder.id, "power-capacity": "100 kW"},
        ],
        flex_context_extra={
            "commitments": [
                {
                    "name": "a contract on the feeder",
                    "baseline": "2 kW",
                    "up-price": f"{up_price} EUR/MWh",
                    "down-price": "0 EUR/MWh",
                    "group": {"sensor": feeder.id},
                }
            ]
        },
    )
    (rule,) = _rules(computed, [battery])
    assert float(rule["p"]) == pytest.approx(0.002, abs=1e-9)
    # 3 kW more sun: at 4 kW, the feeder carries the 2 kW of the commitment.
    assert evaluate(rule["curve"], -0.003) == pytest.approx(
        setpoint_kw / 1000, abs=1e-9
    )
