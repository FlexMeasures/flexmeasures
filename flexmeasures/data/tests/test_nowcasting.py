"""Unit tests of the persistence nowcaster's blend of a measured level into a forecast."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest
from marshmallow import ValidationError

from flexmeasures.data.models.forecasting.nowcasting import (
    PersistenceNowcasterConfigSchema,
    blend_nowcast,
    measured_level_weights,
)

PRIOR = datetime(2026, 1, 1, 10, 0, tzinfo=timezone.utc)
HOLD = timedelta(minutes=15)
FADE_UNTIL = timedelta(minutes=60)


def forecast(values: list[float | None], resolution: timedelta, start=PRIOR):
    """A forecast with the given values, from `start` on, at the given resolution."""
    index = pd.date_range(start, periods=len(values), freq=resolution)
    return pd.Series(values, index=index, dtype=float)


def test_measured_level_holds_then_fades_into_the_forecast():
    """The measured level holds for 15 minutes, fades linearly, and from 60 minutes on the forecast is all that is left."""
    base = forecast([1.0] * 8, timedelta(minutes=15))
    nowcast, weights = blend_nowcast(
        5.0, base, timedelta(minutes=15), PRIOR, HOLD, FADE_UNTIL
    )
    # Over each 15-minute fade slot, the weight of the measured level falls by a third, so its mean falls by a third, too.
    np.testing.assert_allclose(weights, [1, 5 / 6, 1 / 2, 1 / 6, 0, 0, 0, 0])
    np.testing.assert_allclose(nowcast, [5, 13 / 3, 3, 5 / 3, 1, 1, 1, 1])


def test_missing_forecast_values_are_filled_with_the_measured_level():
    """Where the forecast on record has no value, the measured level persists, also after the fade."""
    base = forecast([2.0, None, 2.0, 2.0, 2.0, None], timedelta(minutes=15))
    nowcast, _ = blend_nowcast(
        5.0, base, timedelta(minutes=15), PRIOR, HOLD, FADE_UNTIL
    )
    assert nowcast.iloc[1] == 5.0
    assert nowcast.iloc[5] == 5.0
    assert nowcast.iloc[4] == 2.0


def test_blend_does_not_depend_on_the_resolution():
    """Three 5-minute nowcasts average to the 15-minute nowcast of the same period, as the weights are averaged over each event."""
    fine, _ = blend_nowcast(
        4.0,
        forecast([1.0] * 24, timedelta(minutes=5)),
        timedelta(minutes=5),
        PRIOR,
        HOLD,
        FADE_UNTIL,
    )
    coarse, _ = blend_nowcast(
        4.0,
        forecast([1.0] * 8, timedelta(minutes=15)),
        timedelta(minutes=15),
        PRIOR,
        HOLD,
        FADE_UNTIL,
    )
    np.testing.assert_allclose(
        fine.to_numpy().reshape(-1, 3).mean(axis=1), coarse.to_numpy()
    )


def test_hold_and_fade_count_from_the_prior_within_an_event_in_progress():
    """For an event already in progress at the prior, the part before the prior counts as held."""
    prior = PRIOR + timedelta(minutes=30)
    weights = measured_level_weights(
        pd.date_range(PRIOR, periods=3, freq=timedelta(hours=1)),
        timedelta(hours=1),
        prior,
        HOLD,
        FADE_UNTIL,
    )
    # From -30 to +30 minutes: held for 45 minutes, then the first third of the fade, at a mean weight of 5/6.
    # From +30 to +90 minutes: the last two thirds of the fade, at a mean weight of 1/3, then nothing.
    np.testing.assert_allclose(weights, [(45 + 15 * 5 / 6) / 60, (30 / 3) / 60, 0])


@pytest.mark.parametrize(
    "config, field",
    [
        ({"hold": "PT1H", "fade-until": "PT1H"}, "fade-until"),
        ({"fade-until": "PT3H"}, "horizon"),
        ({"measurement-window": "PT0M"}, "measurement-window"),
    ],
)
def test_nowcaster_config_refuses_inconsistent_durations(config, field):
    """The fade must end after the hold, the horizon must cover the fade, and every duration must be positive."""
    with pytest.raises(ValidationError) as refusal:
        PersistenceNowcasterConfigSchema().load(config)
    assert field in refusal.value.messages


def test_nowcaster_config_defaults():
    """By default, it holds the level measured over the last 15 minutes for 15 minutes, fades it out by 60 minutes, and looks 2 hours ahead."""
    assert PersistenceNowcasterConfigSchema().load({}) == {
        "measurement_window": timedelta(minutes=15),
        "hold": timedelta(minutes=15),
        "fade_until": timedelta(minutes=60),
        "horizon": timedelta(hours=2),
    }
