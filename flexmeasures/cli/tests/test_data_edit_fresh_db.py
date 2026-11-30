import pytest

import pandas as pd
from sqlalchemy import select

from flexmeasures.cli.tests.utils import check_command_ran_without_error, to_flags
from flexmeasures.data.models.time_series import TimedBelief
from flexmeasures.tests.utils import get_test_sensor


@pytest.mark.parametrize(
    "event_starts_after, event_ends_before",
    (
        ["2021-03-28 15:00:00+00:00", "2021-03-28 16:00:00+00:00"],
        ["2021-03-28 15:10:00+00:00", "2021-03-28 15:50:00+00:00"],
    ),
)
def test_resample_sensor_data_within_window(
    app,
    fresh_db,
    setup_beliefs_fresh_db,
    event_starts_after: str,
    event_ends_before: str,
):
    from flexmeasures.cli.data_edit import resample_sensor_data

    sensor = get_test_sensor(fresh_db)
    runner = app.test_cli_runner()
    for event_resolution in (30, 60):
        cli_input = {
            "sensor": sensor.id,
            "event-resolution": event_resolution,
            "from": event_starts_after,
            "until": event_ends_before,
        }
        result = runner.invoke(
            resample_sensor_data, to_flags(cli_input) + ["--skip-integrity-check"]
        )
        check_command_ran_without_error(result)
        assert "Successfully resampled" in result.output

    event_starts = fresh_db.session.scalars(
        select(TimedBelief.event_start)
        .filter(TimedBelief.sensor_id == sensor.id)
        .distinct()
        .order_by(TimedBelief.event_start)
    ).all()
    assert event_starts == [
        pd.Timestamp("2021-03-28 15:00:00+00:00"),
        pd.Timestamp("2021-03-28 16:00:00+00:00"),
    ]
