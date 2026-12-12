"""The serialization of reaction rules onto served schedule values, slot by slot."""

from datetime import timedelta
import math

import pandas as pd
import pytest

from flexmeasures.api.v3_0.sensors import _build_reaction_response

START = pd.Timestamp("2026-01-01T00:00:00+01:00")


def _meta(react, reference, band, headroom=None):
    """Rules at a 5-minute resolution, from per-slot lists; without a headroom, as stored before the headroom existed."""
    meta = {
        "start": START.isoformat(),
        "resolution": "PT5M",
        "unit": "MW",
        "react": react,
        "reference": reference,
        "band": band,
    }
    if headroom is not None:
        meta["headroom"] = headroom
    return meta


def test_coarser_sensor_gets_the_rule_only_where_the_sub_slots_agree():
    """Rules at 5 minutes served on 15-minute values keep a rule only where the sub-slots agree.

    An agreeing slot keeps its rule;
    a slot whose sub-slots disagree, or whose value lies outside the band, gets react 0, the mean reference and the value as band.
    """
    wide = [[0.0, 0.0], [0.0014, 0.0074]]
    narrow = [[0.002, 0.0074]]
    meta = _meta(
        react=[1, 1, 1, 1, 1, 1, 1, 1, 1],
        reference=[-0.0044] * 3 + [-0.0044, -0.0044, -0.0038] + [-0.0044] * 3,
        band=[wide] * 3 + [wide, wide, narrow] + [wide] * 3,
    )
    values = pd.Series(
        [0.0044, 0.0044, 0.001],  # the last value falls in the hole of an agreeing band
        index=pd.date_range(START, periods=3, freq="15min"),
    )
    reaction = _build_reaction_response(
        meta,
        values=values,
        resolution=timedelta(minutes=15),
        to_unit="MW",
        sign=1,
        device="charger",
    )
    assert reaction[0] == {
        "reference": -0.0044,
        "react": 1.0,
        "band": [[0.0, 0.0], [0.0014, 0.0074]],
        "headroom": [0.0, 0.0],
    }
    assert reaction[1]["react"] == 0 and reaction[1]["band"] == [[0.0044, 0.0044]]
    assert reaction[1]["reference"] == pytest.approx((-0.0044 * 2 - 0.0038) / 3)
    assert reaction[2] == {
        "reference": -0.0044,
        "react": 0.0,
        "band": [[0.001, 0.001]],
        "headroom": [0.0, 0.0],
    }


def test_finer_sensor_gets_each_rule_as_is():
    """Rules at 5 minutes served on 1-minute values: each value gets the one rule of its slot."""
    meta = _meta(
        react=[1, 0],
        reference=[-0.001, -0.002],
        band=[[[0.0, 0.002]], [[0.001, 0.001]]],
    )
    values = pd.Series(  # in kW, the served unit
        [1.0] * 10,
        index=pd.date_range(START, periods=10, freq="1min"),
    )
    reaction = _build_reaction_response(
        meta,
        values=values,
        resolution=timedelta(minutes=1),
        to_unit="kW",
        sign=1,
        device="charger",
    )
    assert [r["react"] for r in reaction] == [1.0] * 5 + [0.0] * 5
    assert reaction[0] == {
        "reference": -1.0,
        "react": 1.0,
        "band": [[0.0, 2.0]],
        "headroom": [0.0, 0.0],
    }
    assert reaction[-1] == {
        "reference": -2.0,
        "react": 0.0,
        "band": [[1.0, 1.0]],
        "headroom": [0.0, 0.0],
    }


def test_band_sides_at_the_plan_are_snapped_to_the_rounded_value():
    """The stored plan is rounded while the rules keep full precision; a band side at the plan is served as the rounded value.

    A one-sided band (off the kink) starts exactly at the served value, and a react-0 band is exactly the served value,
    so the served value lies in its band without any tolerance; a side further away is left alone.
    """
    p = 0.004386671371  # MW, the plan at full precision
    meta = _meta(
        react=[1, 0],
        reference=[-0.0035, -0.0035],
        band=[[[p, 0.0074]], [[p, p]]],
    )
    values = pd.Series(  # in kW, rounded to 6 decimals as stored
        [4.386671] * 10,
        index=pd.date_range(START, periods=10, freq="1min"),
    )
    reaction = _build_reaction_response(
        meta,
        values=values,
        resolution=timedelta(minutes=1),
        to_unit="kW",
        sign=1,
        device="charger",
    )
    assert reaction[0]["react"] == 1.0
    assert reaction[0]["band"] == [[4.386671, pytest.approx(7.4)]]
    assert reaction[-1]["react"] == 0.0
    assert reaction[-1]["band"] == [[4.386671, 4.386671]]
    for r, v in zip(reaction, values):
        assert any(lo <= v <= hi for lo, hi in r["band"])


@pytest.mark.parametrize(
    "sign, expected",
    [
        (1, [[None, 0.637], [-13.0, 0.0]]),
        # A production-positive sign convention negates the deviation, and so swaps the sides.
        (-1, [[-0.637, None], [0.0, 13.0]]),
    ],
)
def test_headroom_is_converted_with_the_values(sign, expected):
    """The headroom is served in the unit and sign convention of the values, with null for a side where the device never reacts."""
    meta = _meta(
        react=[1, 1],
        reference=[0.0015, 0.0015],
        band=[[[-0.005, 0.005]], [[-0.005, 0.005]]],
        headroom=[[None, 0.000637], [-0.013, 0.0]],
    )
    values = pd.Series(  # in kW, the served unit
        [sign * -1.137, 0.0],
        index=pd.date_range(START, periods=2, freq="5min"),
    )
    reaction = _build_reaction_response(
        meta,
        values=values,
        resolution=timedelta(minutes=5),
        to_unit="kW",
        sign=sign,
        device="battery",
    )
    assert [r["headroom"] for r in reaction] == [
        [pytest.approx(side) if side is not None else None for side in headroom]
        for headroom in expected
    ]
    for r in reaction:
        # Signed zeros would read oddly in JSON.
        assert all(math.copysign(1, side) == 1 for side in r["headroom"] if side == 0)


def test_coarser_sensor_needs_the_sub_slots_to_agree_on_the_headroom():
    """Sub-slots that agree on all but their headroom leave the served slot with react 0 and a headroom of 0 on both sides."""
    band = [[-0.005, 0.005]]
    meta = _meta(
        react=[1, 1, 1],
        reference=[0.0015] * 3,
        band=[band] * 3,
        headroom=[[0.0, 0.000637], [0.0, 0.000637], [0.0, 0.0005]],
    )
    values = pd.Series([-0.001137], index=pd.date_range(START, periods=1, freq="15min"))
    (reaction,) = _build_reaction_response(
        meta,
        values=values,
        resolution=timedelta(minutes=15),
        to_unit="MW",
        sign=1,
        device="battery",
    )
    assert reaction["react"] == 0
    assert reaction["headroom"] == [0.0, 0.0]


# Reaction rules of an idle charger (0, or 1.4 to 7.4 kW) with a 1.2 kW surplus that must hold 20 kWh after four hours,
# exactly as v1.2.0rc3 stored them in the job meta (computed at that tag, by its scheduler and its job-meta serialization).
RC3_RULES = {
    "start": "2025-12-31T23:00:00+00:00",
    "resolution": "PT1H",
    "unit": "MW",
    "retrigger-on-band-exit": True,
    "react": [0.0, 0.0, 1.0, 1.0],
    "reference": [-0.0012, -0.0012, -0.0012, -0.0012],
    "band": [
        [[0.0074, 0.0074]],
        [[0.007399999999999962, 0.007399999999999962]],
        [[0.003800000000000036, 0.0074]],
        [[0.0014000000000000017, 0.0074]],
    ],
}


def test_rules_stored_by_rc3_are_served_as_rc3_served_them():
    """Rules as v1.2.0rc3 stored them get exactly the response v1.2.0rc3 served for them: ``reference``, ``react`` and ``band`` per slot, nothing else."""
    values = pd.Series(  # the stored plan, in kW, the served unit
        [7.4, 7.4, 3.8, 1.4],
        index=pd.date_range(RC3_RULES["start"], periods=4, freq="1h"),
    )
    reaction = _build_reaction_response(
        RC3_RULES,
        values=values,
        resolution=timedelta(hours=1),
        to_unit="kW",
        sign=1,
        device="charger",
    )
    # As served by v1.2.0rc3 for these rules and values.
    assert reaction == [
        {"reference": -1.2, "react": 0.0, "band": [[7.4, 7.4]]},
        {"reference": -1.2, "react": 0.0, "band": [[7.4, 7.4]]},
        {"reference": -1.2, "react": 1.0, "band": [[3.8, 7.4]]},
        {"reference": -1.2, "react": 1.0, "band": [[1.4, 7.4]]},
    ]
