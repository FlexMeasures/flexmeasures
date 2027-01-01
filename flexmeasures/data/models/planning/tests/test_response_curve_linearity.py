"""The response curve builder takes a device's setpoint to be linear between the breakpoints it enumerates: tests that guard that assumption.

With ``StorageScheduler.CHECK_CURVE_SEGMENTS`` on (as for every test here, see conftest.py), the builder checks each segment and raises where one does not give the best setpoint.
These tests drop breakpoints on purpose, to see that check raise, and see it accept setpoints that cost the same.
"""

from __future__ import annotations

import numpy as np
import pytest

from flexmeasures.data.models.planning.curve_chain import ConvexPWL
from flexmeasures.data.models.planning.exceptions import ResponseCurveSegmentError
from flexmeasures.data.models.planning.storage import StorageScheduler

HARD = StorageScheduler.HARD_KINK_PRICE
TOLERANCE = 1e-6

#: Sites whose curves have breakpoints of every kind the builder enumerates:
#: where an edge, the plan or a group kink puts the connection on a kink, where a range starts to cross a hard capacity, and where two ranges' costs cross.
SITES = {
    "a battery at the price kink, in a group, between breach-priced capacities": dict(
        ranges=[(-5.0, 5.0)],
        p=-2.0,
        planned=0.0,
        kinks=[(0.0, 100.0), (2.0, 2.5e6, 1), (-1.0, 2.5e6, -1)],
        device_kinks=[(1.0, 50.0)],
        energy_value=(100.0, 200.0, 150.0, 150.0),
    ),
    "a charger with modes under a hard export limit": dict(
        ranges=[(0.0, 0.0), (1.4, 7.4), (9.0, 11.0)],
        p=0.0,
        planned=-10.0,
        # The kink at the plan makes every deviation cost something: without it, powers tie between the export limit and the price kink, and a breakpoint missed there costs nothing.
        kinks=[(-12.0, HARD, -1), (-10.0, 0.1), (0.0, 0.5), (4.0, 0.2, 1)],
    ),
    "a battery in a group, before another battery in the chain": dict(
        ranges=[(-3.0, 3.0)],
        p=1.0,
        planned=2.0,
        kinks=[(0.0, 0.3), (6.0, HARD, 1)],
        device_kinks=[(2.0, 0.1)],
        energy_value=(0.1, 0.4, 0.25, 0.3),
        downstream=[
            dict(ranges=[(-2.0, 2.0)], p=0.5, value_up=0.2, value_down=0.35),
        ],
    ),
}


def _curve(site: dict):
    kwargs = {
        key: value
        for key, value in site.items()
        if key not in ("ranges", "p", "planned", "kinks")
    }
    return StorageScheduler._response_curve(
        site["ranges"], site["p"], site["planned"], site["kinks"], TOLERANCE, **kwargs
    )


def _drop_breakpoints(monkeypatch, drop: str):
    """Let the builder enumerate only its outermost breakpoints and the plan's (``"all"``), or besides those only every other one."""
    enumerate_all = StorageScheduler._kink_deviations

    def missing_some(positions, values, offset):
        deviations = enumerate_all(positions, values, offset)
        # The outermost ones stay, as they set how far out the builder looks.
        kept = {deviations[0], 0.0, deviations[-1]}
        if drop == "every other":
            kept |= set(deviations[::2])
        return sorted(kept)

    monkeypatch.setattr(
        StorageScheduler, "_kink_deviations", staticmethod(missing_some)
    )


@pytest.mark.parametrize("drop", ["all", "every other"])
@pytest.mark.parametrize("site", SITES.values(), ids=SITES.keys())
def test_a_breakpoint_the_builder_misses_makes_the_check_raise(monkeypatch, site, drop):
    """Dropping breakpoints from the ones the builder enumerates (all but the outermost, or every other one) leaves a segment that is not straight, and the check says so.

    With every breakpoint, the same site builds its curve without an error.
    """
    assert StorageScheduler.CHECK_CURVE_SEGMENTS, "the tests check every curve"
    assert len(_curve(site)[0]) > 2, "the curve has breakpoints to miss"

    _drop_breakpoints(monkeypatch, drop)
    with pytest.raises(ResponseCurveSegmentError, match="a breakpoint is missing"):
        _curve(site)


def test_a_tie_between_ranges_is_no_missing_breakpoint():
    """A PV panel before a charger, while an export pays nothing: curtailing 1.4 kW costs as much as letting the charger take it.

    Which of the two is nearest the plan changes along the curve, but both are right, so the check lets the curve keep to one.
    """
    curve = StorageScheduler._response_curve(
        [(-6.0, 0.0)],
        -0.8,
        0.0,
        [(0.0, 190.0), (12.0, HARD, 1), (-12.0, HARD, -1)],
        TOLERANCE,
        device_kinks=[],
        energy_value=(-27.0, 163.0, 0.0, 0.0),
        downstream=[
            dict(
                ranges=[(-4.8, -1.4), (0.0, 0.0)],
                p=-4.8,
                value_up=0.0,
                value_down=0.0,
                device_kinks=[(0.45, HARD)],
            ),
        ],
    )
    assert len(curve[0]) > 1


def test_a_missing_breakpoint_that_costs_nothing_is_accepted(monkeypatch):
    """Between the export limit and the price kink, every power costs this charger the same, so a curve that takes another one than the nearest to the plan is not refused."""
    site = {
        **SITES["a charger with modes under a hard export limit"],
        "kinks": [(-12.0, HARD, -1), (0.0, 0.5), (4.0, 0.2, 1)],
    }
    complete = _curve(site)
    _drop_breakpoints(monkeypatch, "every other")
    assert _curve(site) != complete, "the curve misses a breakpoint"


@pytest.mark.parametrize("deviation", np.linspace(-0.0019, -0.0001, 7))
def test_rounding_errors_in_a_tie_do_not_bend_the_curve(deviation):
    """A battery with efficiencies per operation mode, which values its energy at just the price: making up for less load costs as much as leaving it.

    So any setpoint from the plan (8 kW) up to all of the deviation is right.
    Rounding errors decide which of the two a tie goes to, and they may do so differently along the segment.
    A line through one of each once served less than the plan (7.75 kW) when 2 kW of load fell away.
    """
    plan = 0.008
    curve = StorageScheduler._response_curve(
        [(-0.007200000029591121, 0.01)],
        plan,
        0.01,
        [(0.0, 35.0), (0.1, HARD, 1), (-0.1, HARD, -1)],
        TOLERANCE,
        energy_value=(40.0, 40.0, 40.0, 40.0),
        own_costs=[
            ConvexPWL(
                xs=(-0.007200000029591121, 0.0, 0.0008887834431015199, plan, 0.01),
                ys=(
                    0.7280160868449281,
                    0.3608059479770892,
                    0.32000966153149635,
                    6.938893903907228e-18,
                    -0.08,
                ),
                left_slope=None,
                right_slope=None,
            )
        ],
    )
    setpoint = np.interp(deviation, *curve)
    assert plan - TOLERANCE <= setpoint <= plan - deviation + TOLERANCE


def test_rounding_errors_at_the_ends_of_a_segment_are_no_missing_breakpoint():
    """A battery behind a feeder with a breach price, before two others, whose curve costs up to 3e-8 more than the best at a segment's end.

    A tie at the midpoint of a segment allows for rounding errors, and what they leave there can double towards an end, which the check has to allow for.
    """
    breach = 1e7
    StorageScheduler._response_curve(
        [(0.0, 0.01)],
        0.007777777777777779,
        0.02477777777777778,
        [(0.0, 43.0), (0.1, 1.02e9, 1), (-0.1, 1.02e9, -1)],
        TOLERANCE,
        device_kinks=[
            (0.008, breach, 1),
            (-0.008, breach, -1),
            (0.0, 999999901.8992054),
        ],
        energy_value=(48.0, 48.0, 42.001475541343936, 98.10079452226212),
        downstream=[
            dict(
                ranges=[(0.0, 0.01)],
                p=0.0,
                value_up=35.70143396843256,
                value_down=HARD,
                device_kinks=[
                    (0.00022222222222222088, breach, 1),
                    (-0.01577777777777778, breach, -1),
                ],
            ),
            dict(
                ranges=[(0.0, 0.01)],
                p=0.0,
                value_up=42.00139115372029,
                value_down=HARD,
                device_kinks=[(0.008, breach, 1), (-0.008, breach, -1)],
            ),
        ],
    )
