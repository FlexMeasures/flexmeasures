"""Tests for refreshing the forecasts of inflexible devices with nowcasts, before computing a schedule that reacts."""

from __future__ import annotations

from datetime import timedelta

import pandas as pd
import pytest
from flask import url_for
from rq.job import Job, JobStatus

from flexmeasures.data import db
from flexmeasures.data.models.data_sources import DataSource
from flexmeasures.data.models.generic_assets import GenericAsset, GenericAssetType
from flexmeasures.data.models.time_series import Sensor, TimedBelief
from flexmeasures.data.models.user import User
from flexmeasures.data.services.data_sources import get_or_create_source
from flexmeasures.data.services.scheduling import handle_scheduling_exception
from flexmeasures.utils.job_utils import work_on_rq

PRIOR = pd.Timestamp("2025-01-06T10:00:00+00:00")
MEASURED = 5.0  # kW, over the last 15 minutes before the prior
POSTED_FORECAST = 1.0  # kW, posted by a client
NEWER_FORECAST = 2.0  # kW, by a forecaster, more recently
#: The nowcast into the posted forecast: the measured level holds, then fades out by a third per 15 minutes, averaged per slot.
NOWCAST_INTO_POSTED = [5.0, 13 / 3, 3.0, 5 / 3]
#: The same, into the newer forecast.
NOWCAST_INTO_NEWER = [5.0, 4.5, 3.5, 2.5]


@pytest.fixture
def site_with_battery_and_load(
    fresh_db,
    setup_accounts_fresh_db,
    setup_roles_users_fresh_db,
    keep_scheduling_queue_empty,
) -> dict:
    """A battery next to a household load, whose last measured level (5 kW) is far above its forecasts on record.

    The load sits on a public site, so that any user can read it, though only an admin may record data on it.
    A client posted a forecast (1 kW), and a forecaster recorded a more recent one (2 kW).
    """
    account = setup_accounts_fresh_db["Prosumer"]
    asset_type = GenericAssetType(name="house")
    site = GenericAsset(name="House", generic_asset_type=asset_type, owner=account)
    battery = Sensor(
        name="battery power",
        unit="kW",
        event_resolution=timedelta(minutes=15),
        generic_asset=GenericAsset(
            name="Battery",
            generic_asset_type=asset_type,
            parent_asset=site,
            owner=account,
        ),
        attributes={"consumption_is_positive": True},
    )
    load = Sensor(
        name="household load",
        unit="kW",
        event_resolution=timedelta(minutes=15),
        generic_asset=GenericAsset(name="Meter", generic_asset_type=asset_type),
        attributes={"consumption_is_positive": True},
    )
    meter = DataSource(name="Test meter", type="demo script")
    client = get_or_create_source(
        fresh_db.session.get(User, setup_roles_users_fresh_db["Test Prosumer User"])
    )
    forecaster = DataSource(name="Test forecaster", type="forecaster", model="Test")
    fresh_db.session.add_all([site, battery, load, meter, client, forecaster])
    fresh_db.session.flush()

    def beliefs(source, values, start, belief_time=None):
        """Beliefs on the load, every 15 minutes from start, believed at the given time, or else when each event ended."""
        return [
            TimedBelief(
                sensor=load,
                source=source,
                event_start=event_start,
                belief_time=(
                    belief_time
                    if belief_time is not None
                    else event_start + load.event_resolution
                ),
                event_value=value,
            )
            for event_start, value in zip(
                pd.date_range(start, periods=len(values), freq="15min"), values
            )
        ]

    fresh_db.session.add_all(
        beliefs(meter, [0.0, MEASURED], PRIOR - timedelta(minutes=30))
        + beliefs(
            client,
            [POSTED_FORECAST] * 20,
            PRIOR - timedelta(hours=1),
            PRIOR - timedelta(hours=4),
        )
        + beliefs(
            forecaster,
            [NEWER_FORECAST] * 20,
            PRIOR - timedelta(hours=1),
            PRIOR - timedelta(hours=3),
        )
    )
    fresh_db.session.commit()
    return dict(
        site=site,
        battery=battery,
        load=load,
        meter=meter,
        client=client,
        forecaster=forecaster,
    )


def trigger_message(
    battery: Sensor, load_reference: dict, react: bool = True, **options
) -> dict:
    """A schedule for a battery that offsets the household load, as exporting costs money; it has more than enough energy to do so."""
    return {
        "start": PRIOR.isoformat(),
        "prior": PRIOR.isoformat(),
        "duration": "PT4H",
        "flex-model": [
            {
                "sensor": battery.id,
                "soc-at-start": "10 kWh",
                "soc-min": "0 kWh",
                "soc-max": "20 kWh",
                "power-capacity": "10 kW",
                "react": react,
            }
        ],
        "flex-context": {
            "consumption-price": "0.3 EUR/kWh",
            "production-price": "-0.1 EUR/kWh",
            "site-power-capacity": "100 kW",
            "inflexible-consumption": [load_reference],
        },
        **options,
    }


def run_schedule(app, client, site: GenericAsset, message: dict) -> tuple[dict, Job]:
    """Trigger a schedule, and run the scheduling job."""
    response = client.post(
        url_for("AssetAPI:trigger_schedule", id=site.id), json=message
    )
    assert response.status_code == 202, response.json
    work_on_rq(app.queues["scheduling"], exc_handler=handle_scheduling_exception)
    job = Job.fetch(
        response.json["job"], connection=app.queues["scheduling"].connection
    )
    assert job.get_status() == JobStatus.FINISHED, job.latest_result()
    return response.json, job


def planned_battery_power(battery: Sensor) -> list[float]:
    """The planned battery power in the first slots, in kW, consumption positive."""
    schedule = battery.search_beliefs(
        event_starts_after=PRIOR, source_types=["scheduler"]
    )
    return schedule.event_value.to_list()[:5]


def nowcasts(load: Sensor) -> pd.Series:
    """The nowcasts recorded on the load, indexed by event start."""
    bdf = load.search_beliefs(
        event_starts_after=PRIOR - timedelta(hours=1), source_types=["forecaster"]
    )
    bdf = bdf[
        [
            source.model == "PersistenceNowcaster"
            for source in bdf.index.get_level_values("source")
        ]
    ]
    return bdf.reset_index().set_index("event_start")["event_value"]


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_react_trigger_schedules_on_nowcasts(
    app, site_with_battery_and_load, requesting_user
):
    """A device that reacts has the schedule start from the latest measurements, through a nowcast on the inflexible load.

    Without a source filter, the nowcast fades into the most recent forecast, and is read as the most recent belief itself.
    """
    site, battery, load = (
        site_with_battery_and_load[key] for key in ("site", "battery", "load")
    )
    with app.test_client() as client:
        response, job = run_schedule(
            app, client, site, trigger_message(battery, {"sensor": load.id})
        )
    assert response["forecast-refresh"] == [{"sensor": load.id, "status": "pending"}]

    [outcome] = job.return_value()["forecast-refresh"]
    assert outcome["status"] == "recorded", outcome
    nowcast_source = db.session.get(DataSource, outcome["source"])
    assert (nowcast_source.type, nowcast_source.model) == (
        "forecaster",
        "PersistenceNowcaster",
    )
    assert nowcast_source.attributes["data_generator"]["config"] == {
        "measurement-window": "PT15M",
        "hold": "PT15M",
        "fade-until": "PT1H",
        "horizon": "PT2H",
    }
    assert outcome["until"] == (PRIOR + timedelta(hours=1)).isoformat()

    recorded = nowcasts(load)
    assert list(recorded.index) == list(pd.date_range(PRIOR, periods=4, freq="15min"))
    assert list(recorded) == pytest.approx(NOWCAST_INTO_NEWER)
    assert set(
        load.search_beliefs(source=nowcast_source).index.get_level_values("belief_time")
    ) == {PRIOR}

    # The battery offsets the nowcast load, rather than the forecast, and the most recent forecast after that.
    assert planned_battery_power(battery) == pytest.approx(
        [-value for value in NOWCAST_INTO_NEWER] + [-NEWER_FORECAST]
    )


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_next_nowcast_builds_on_the_forecast_rather_than_on_the_last_nowcast(
    app, fresh_db, site_with_battery_and_load, requesting_user
):
    """A quarter of an hour later, the next nowcast fades into the forecast on record, not into the nowcast made before."""
    site, battery, load, meter = (
        site_with_battery_and_load[key] for key in ("site", "battery", "load", "meter")
    )
    with app.test_client() as client:
        run_schedule(app, client, site, trigger_message(battery, {"sensor": load.id}))
        later = PRIOR + timedelta(minutes=15)
        fresh_db.session.add(
            TimedBelief(
                sensor=load,
                source=meter,
                event_start=PRIOR,
                belief_time=later,
                event_value=MEASURED,
            )
        )
        fresh_db.session.commit()
        message = trigger_message(battery, {"sensor": load.id})
        message["start"] = message["prior"] = later.isoformat()
        _, job = run_schedule(app, client, site, message)
    [outcome] = job.return_value()["forecast-refresh"]
    assert outcome["status"] == "recorded", outcome
    latest = load.search_beliefs(
        event_starts_after=later,
        source=fresh_db.session.get(DataSource, outcome["source"]),
    )
    latest = latest[latest.index.get_level_values("belief_time") == later]
    assert list(latest.event_value) == pytest.approx(NOWCAST_INTO_NEWER)


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_trigger_without_react_does_not_nowcast(
    app, site_with_battery_and_load, requesting_user
):
    """Without a device that reacts, the forecasts on record are left as they are, and the schedule follows them."""
    site, battery, load = (
        site_with_battery_and_load[key] for key in ("site", "battery", "load")
    )
    with app.test_client() as client:
        response, job = run_schedule(
            app,
            client,
            site,
            trigger_message(battery, {"sensor": load.id}, react=False),
        )
    assert "forecast-refresh" not in response
    assert "forecast-refresh" not in job.return_value()
    assert nowcasts(load).empty
    assert planned_battery_power(battery) == pytest.approx([-NEWER_FORECAST] * 5)


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_react_stored_on_the_asset_also_nowcasts_once_in_sequence(
    app, fresh_db, site_with_battery_and_load, requesting_user
):
    """A device whose stored flex-model reacts has the schedule nowcast, too; in a sequence, once, and the wrap-up job reports on it."""
    site, battery, load = (
        site_with_battery_and_load[key] for key in ("site", "battery", "load")
    )
    battery.generic_asset.flex_model = {"react": True}
    fresh_db.session.commit()
    message = trigger_message(battery, {"sensor": load.id}, sequential=True)
    del message["flex-model"][0]["react"]
    with app.test_client() as client:
        response, wrap_up_job = run_schedule(app, client, site, message)
    assert response["forecast-refresh"] == [{"sensor": load.id, "status": "pending"}]
    [outcome] = wrap_up_job.return_value()["forecast-refresh"]
    assert outcome["status"] == "recorded", outcome
    assert planned_battery_power(battery) == pytest.approx(
        [-value for value in NOWCAST_INTO_NEWER] + [-NEWER_FORECAST]
    )


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_no_recent_measurements_skip_the_nowcast(
    app, fresh_db, site_with_battery_and_load, requesting_user
):
    """Without measurements over the last 15 minutes, the sensor is not nowcast, the job says why, and the schedule follows the forecast."""
    site, battery, load, meter = (
        site_with_battery_and_load[key] for key in ("site", "battery", "load", "meter")
    )
    # The measurements stop a quarter of an hour earlier.
    for belief in fresh_db.session.query(TimedBelief).filter_by(source=meter).all():
        fresh_db.session.delete(belief)
    fresh_db.session.add(
        TimedBelief(
            sensor=load,
            source=meter,
            event_start=PRIOR - timedelta(minutes=30),
            belief_time=PRIOR - timedelta(minutes=15),
            event_value=MEASURED,
        )
    )
    fresh_db.session.commit()
    with app.test_client() as client:
        _, job = run_schedule(
            app, client, site, trigger_message(battery, {"sensor": load.id})
        )
    [outcome] = job.return_value()["forecast-refresh"]
    assert outcome["status"] == "skipped"
    assert (
        "No measurements of events ending within 15 minutes before"
        in outcome["message"]
    )
    assert nowcasts(load).empty
    assert planned_battery_power(battery) == pytest.approx([-NEWER_FORECAST] * 5)


@pytest.mark.parametrize(
    "source_filter",
    [
        "sources",
        {"source-types": ["user"]},
        {"exclude-source-types": ["forecaster"]},
        "source-account",
    ],
)
@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_source_filters_select_the_posted_forecast_and_let_the_nowcast_through(
    app, site_with_battery_and_load, requesting_user, source_filter
):
    """With a source filter selecting the forecast posted by a client, the nowcast fades into that forecast, and the schedule reads the nowcast.

    The nowcast passes none of these filters, yet takes precedence over what they select, for the events it covers.
    """
    site, battery, load, client_source = (
        site_with_battery_and_load[key] for key in ("site", "battery", "load", "client")
    )
    if source_filter == "sources":
        source_filter = {"sources": [client_source.id]}
    elif source_filter == "source-account":
        source_filter = {"source-account": [client_source.account_id]}
    with app.test_client() as client:
        _, job = run_schedule(
            app,
            client,
            site,
            trigger_message(battery, {"sensor": load.id, **source_filter}),
        )
    [outcome] = job.return_value()["forecast-refresh"]
    assert outcome["status"] == "recorded", outcome
    assert list(nowcasts(load)) == pytest.approx(NOWCAST_INTO_POSTED)
    assert planned_battery_power(battery) == pytest.approx(
        [-value for value in NOWCAST_INTO_POSTED] + [-POSTED_FORECAST]
    )


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_no_nowcast_on_sensors_the_user_may_not_forecast(
    app, site_with_battery_and_load, requesting_user
):
    """An inflexible device the user may read but not record data on is not nowcast, and the response says so."""
    site, battery, load = (
        site_with_battery_and_load[key] for key in ("site", "battery", "load")
    )
    with app.test_client() as client:
        response, job = run_schedule(
            app, client, site, trigger_message(battery, {"sensor": load.id})
        )
    assert response["forecast-refresh"] == [
        {
            "sensor": load.id,
            "status": "skipped",
            "message": "You may not trigger forecasts on this sensor.",
        }
    ]
    assert "forecast-refresh" not in job.return_value()
    assert nowcasts(load).empty
    assert planned_battery_power(battery) == pytest.approx([-NEWER_FORECAST] * 5)
