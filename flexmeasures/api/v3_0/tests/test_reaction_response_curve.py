"""Serving a reaction rule's response curve, in the served unit and sign."""

from datetime import timedelta

import pandas as pd
import pytest

from flexmeasures.api.v3_0.sensors import _build_reaction_response

START = pd.Timestamp("2026-01-01T00:00:00+01:00")
CURVE = [
    [-0.0135, -0.0115, -0.0099, -0.0099, -0.0039, -0.0025, -0.0025],
    [0.011, 0.009, 0.009, 0.0074, 0.0014, 0.0014, 0.0],
]


def _meta(response):
    return {
        "start": START.isoformat(),
        "resolution": "PT15M",
        "unit": "MW",
        "react": [1],
        "reference": [-0.0075],
        "band": [[[0.0, 0.0], [0.0014, 0.0074], [0.009, 0.011]]],
        "headroom": [[-0.0011, 0.0075]],
        "response": response,
    }


@pytest.mark.parametrize("sign", [1, -1])
def test_response_curve_is_served_in_kw_with_ascending_deviations(sign):
    """The curve is converted like the other power values; a production-positive convention negates it and reverses its order, keeping deviations ascending."""
    reaction = _build_reaction_response(
        _meta([CURVE]),
        values=pd.Series([0.0], index=[START]),
        resolution=timedelta(minutes=15),
        to_unit="kW",
        sign=sign,
        device="charger",
    )[0]
    deviations = [sign * 1000 * d for d in CURVE[0]]
    powers = [sign * 1000 * p for p in CURVE[1]]
    if sign < 0:
        deviations, powers = deviations[::-1], powers[::-1]
    assert reaction["response"]["deviation"] == pytest.approx(deviations)
    assert reaction["response"]["power"] == pytest.approx(powers)
    assert reaction["response"]["deviation"] == sorted(
        reaction["response"]["deviation"]
    )


def test_no_response_curve_where_none_was_stored():
    """Rules stored without a curve (or a slot where the device does not react) are served without one, as before."""
    meta = _meta([None])
    reaction = _build_reaction_response(
        meta,
        values=pd.Series([0.0], index=[START]),
        resolution=timedelta(minutes=15),
        to_unit="kW",
        sign=1,
        device="charger",
    )[0]
    assert "response" not in reaction
    del meta["response"]
    assert (
        "response"
        not in _build_reaction_response(
            meta,
            values=pd.Series([0.0], index=[START]),
            resolution=timedelta(minutes=15),
            to_unit="kW",
            sign=1,
            device="charger",
        )[0]
    )
