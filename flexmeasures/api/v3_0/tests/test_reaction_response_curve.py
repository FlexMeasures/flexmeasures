"""Serving a reaction curve, in the served unit and sign."""

from datetime import timedelta

import pandas as pd
import pytest

from flexmeasures.api.v3_0.sensors import _build_reaction_response
from flexmeasures.data.models.planning.utils import evaluate_curve

START = pd.Timestamp("2026-01-01T00:00:00+01:00")
# An idle charger (0, 1.4 to 7.4, or 9 to 11 kW) near a hard export limit, in MW.
CHARGER_CURVE = [
    [-0.0135, 0.011],
    [-0.0115, 0.009],
    [-0.0099, 0.009],
    [-0.0099, 0.0074],
    [-0.0039, 0.0014],
    [-0.0025, 0.0014],
    [-0.0025, 0.0],
]
# A battery that absorbs deviations one to one beyond a dead band, but only half of those beyond a soft group limit:
# a curve that react, band and headroom cannot express, since its slope changes within the band.
BATTERY_CURVE = [
    [-0.004, 0.003],
    [-0.002, 0.002],
    [-0.001, 0.0],
    [0.001, 0.0],
    [0.006, -0.005],
]


def _meta(curves, references=None, resolution="PT15M"):
    return {
        "start": START.isoformat(),
        "resolution": resolution,
        "unit": "MW",
        "reference": references or [-0.0075] * len(curves),
        "curve": curves,
    }


def _serve(meta, values, sign=1, resolution=timedelta(minutes=15)):
    return _build_reaction_response(
        meta,
        values=pd.Series(
            values,
            index=pd.date_range(START, periods=len(values), freq=resolution),
        ),
        resolution=resolution,
        to_unit="kW",
        sign=sign,
        device="charger",
    )


@pytest.mark.parametrize("sign", [1, -1])
def test_curve_is_served_as_pairs_in_kw_with_ascending_deviations(sign):
    """The curve is converted like the other power values; a production-positive convention negates it and reverses its order, keeping deviations ascending."""
    reaction = _serve(_meta([CHARGER_CURVE]), [0.0], sign=sign)[0]
    expected = [[sign * 1000 * d, sign * 1000 * s] for d, s in CHARGER_CURVE]
    if sign < 0:
        expected = expected[::-1]
    assert set(reaction) == {"reference", "curve"}
    assert reaction["curve"] == [pytest.approx(point) for point in expected]
    deviations = [d for d, _ in reaction["curve"]]
    assert deviations == sorted(deviations)
    # The jumps keep their meaning under either sign: right at a jump, the setpoint on the side of zero deviation.
    assert evaluate_curve(reaction["curve"], sign * -2.5) == 0
    assert evaluate_curve(reaction["curve"], sign * -9.9) == pytest.approx(sign * 7.4)


@pytest.mark.parametrize("sign", [1, -1])
def test_a_jump_at_zero_deviation_is_served_under_either_sign(sign):
    """An on/off pump planned on at a hard capacity jumps off at exactly zero deviation; the jump is served under either sign, not a flat curve.

    A production-positive convention reverses the jump's two points, so at exactly zero deviation the curve gives the plan, whichever of them comes first.
    """
    jump_at_zero = [[0.0, 0.003], [0.0, 0.0]]
    reaction = _serve(
        _meta([jump_at_zero], references=[0.007]), [sign * 3.0], sign=sign
    )[0]
    assert len(reaction["curve"]) == 2
    assert evaluate_curve(reaction["curve"], 0.0, plan=sign * 3.0) == pytest.approx(
        sign * 3.0
    )
    # 1 kW more uncontrolled consumption switches the pump off; 1 kW less keeps it on.
    assert evaluate_curve(reaction["curve"], sign * 1.0) == 0
    assert evaluate_curve(reaction["curve"], sign * -1.0) == pytest.approx(sign * 3.0)


def test_the_deprecated_react_and_band_are_neither_served_nor_documented():
    """The ``react`` and ``band`` of the release candidates were due for removal before v1.2.0: a reaction object holds only the curve and its reference."""
    import json
    from importlib.resources import files

    specs = json.loads(
        files("flexmeasures.ui").joinpath("static/openapi-specs.json").read_text()
    )
    schedule = specs["paths"]["/api/v3_0/sensors/{id}/schedules/{uuid}"]["get"]
    reaction = schedule["responses"]["200"]["content"]["application/json"]["schema"][
        "properties"
    ]["reaction"]
    documented = reaction["items"]["properties"]
    assert "curve" in documented
    assert "react" not in documented
    assert "band" not in documented
    flat = [[-0.005, 0.003], [0.005, 0.003]]
    for curve in (CHARGER_CURVE, flat, None):
        assert set(_serve(_meta([curve]), [0.0])[0]) == {"reference", "curve"}


@pytest.mark.parametrize("sign", [1, -1])
def test_a_flat_stored_curve_is_served_flat_at_the_plan(sign):
    """A curve stored flat (one setpoint for every deviation, as where nothing makes moving pay) keeps the device at its plan, whatever the deviation."""
    flat = [[-0.005, 0.003], [0.005, 0.003]]
    reaction = _serve(_meta([flat]), [sign * 3.0], sign=sign)[0]
    for deviation in (-10.0, 0.0, 10.0):
        assert evaluate_curve(reaction["curve"], deviation) == pytest.approx(sign * 3.0)


def test_a_curve_beyond_react_band_and_headroom_is_served_as_is():
    """A slope that changes within the reach of the curve is served point by point."""
    reaction = _serve(
        _meta([BATTERY_CURVE], references=[0.012]),
        [0.0],
    )[0]
    assert reaction["curve"] == [
        pytest.approx([1000 * d, 1000 * s]) for d, s in BATTERY_CURVE
    ]
    assert evaluate_curve(reaction["curve"], -3.0) == pytest.approx(2.5)
    assert evaluate_curve(reaction["curve"], -1.5) == pytest.approx(1.0)


def test_a_slot_without_a_curve_gets_a_flat_curve_at_the_served_value():
    """Where the device does not react, the curve is flat at the plan."""
    reaction = _serve(_meta([None]), [3.2])[0]
    assert reaction["curve"] == [[0.0, 3.2]]


def test_coarser_sensor_gets_the_curve_only_where_the_sub_slots_agree():
    """A 15-minute sensor over 5-minute curves: three equal sub-slots keep their curve, differing ones get a flat curve at the mean plan."""
    other = [[-0.001, 0.001], [0.0, 0.0]]
    meta = _meta(
        [CHARGER_CURVE] * 3 + [CHARGER_CURVE, CHARGER_CURVE, other],
        references=[-0.0075] * 3 + [-0.0075, -0.0075, -0.0065],
        resolution="PT5M",
    )
    served = _serve(meta, [0.0, 0.0])
    assert served[0]["curve"][0] == pytest.approx([-13.5, 11.0])
    assert served[0]["reference"] == pytest.approx(-7.5)
    assert served[1]["curve"] == [[0.0, 0.0]]
    assert served[1]["reference"] == pytest.approx((-7.5 - 7.5 - 6.5) / 3)


def test_rounded_plan_is_snapped_onto_the_curve():
    """The served value is rounded; a setpoint within the rounding tolerance of it is set to it, so the curve gives the plan exactly."""
    curve = [[-0.002, 0.0030000004], [0.002, 0.0030000004]]
    reaction = _serve(_meta([curve]), [3.0])[0]
    assert evaluate_curve(reaction["curve"], 0.0) == 3.0


@pytest.mark.parametrize("sign", [1, -1])
def test_groups_are_served_with_their_reference_and_range_in_kw(sign):
    """A device behind a feeder gets the feeder's own reference and range next to its curve, in the served unit and sign; a side without a limit stays null."""
    meta = _meta([BATTERY_CURVE])
    meta["groups"] = [
        [
            {
                "group": {"asset": 7},
                "members": [{"sensor": 1}, {"sensor": 2}],
                "reference": 0.002,
                "range": [None, 0.001],
            }
        ]
    ]
    (served,) = _serve(meta, [0.0], sign=sign)
    (group,) = served["groups"]
    assert group["group"] == {"asset": 7}
    assert group["members"] == [{"sensor": 1}, {"sensor": 2}]
    assert "curve" not in group
    assert group["reference"] == pytest.approx(2.0 * sign)
    if sign > 0:
        assert group["range"][0] is None
        assert group["range"][1] == pytest.approx(1.0)
    else:
        assert group["range"][0] == pytest.approx(-1.0)
        assert group["range"][1] is None


@pytest.mark.parametrize("sign", [1, -1])
def test_a_breach_priced_group_is_served_with_its_curve_in_kw(sign):
    """A group with a breach-priced limit gets its curve next to its range, in the served unit and sign, with ascending deviations; its hard range is not served, as the curve keeps within it."""
    meta = _meta([BATTERY_CURVE])
    meta["groups"] = [
        [
            {
                "group": {"asset": 7},
                "members": [{"sensor": 1}, {"sensor": 2}],
                "reference": 0.002,
                "range": [-0.1, 0.001],
                "hard-range": [-0.1, 0.098],
                "curve": [[-0.005, 0.004], [-0.001, 0.0], [0.002, -0.002]],
            }
        ]
    ]
    (served,) = _serve(meta, [0.0], sign=sign)
    (group,) = served["groups"]
    assert "hard-range" not in group
    if sign > 0:
        assert group["curve"] == [
            pytest.approx(p) for p in [[-5.0, 4.0], [-1.0, 0.0], [2.0, -2.0]]
        ]
    else:
        assert group["curve"] == [
            pytest.approx(p) for p in [[-2.0, 2.0], [1.0, 0.0], [5.0, -4.0]]
        ]


def test_a_device_in_no_group_gets_no_groups():
    (served,) = _serve(_meta([BATTERY_CURVE]), [0.0])
    assert "groups" not in served


@pytest.mark.parametrize(
    "label, reference",
    [("asset:8", {"asset": 8}), ("sensor:15", {"sensor": 15})],
)
def test_a_group_is_referenced_as_in_the_flex_model(label, reference):
    """A group's internal label is served as the flex-model's `group` field references it."""
    from flexmeasures.data.services.scheduling import _group_reference

    assert _group_reference(label) == reference


def test_a_members_share_is_served_only_where_it_does_not_count_in_full():
    """Members keep their form, a sensor reference, and one that counts for a share of its power says so, from the scheduling job up to the response."""
    from types import SimpleNamespace

    from flexmeasures.data.services.scheduling import _member_references

    members = _member_references(
        [SimpleNamespace(id=1), None, SimpleNamespace(id=2)], [1.0, 1.0, 1 / 3]
    )
    assert members == [{"sensor": 1}, {"sensor": 2, "share": pytest.approx(1 / 3)}]

    meta = _meta([BATTERY_CURVE])
    meta["groups"] = [
        [
            {
                "group": {"asset": 7},
                "members": members,
                "reference": 0.002,
                "range": [None, 0.001],
            }
        ]
    ]
    for sign in (1, -1):
        (served,) = _serve(meta, [0.0], sign=sign)
        assert served["groups"][0]["members"] == members
