"""Tests for refreshing the forecasts of inflexible devices with nowcasts, before computing a schedule that reacts."""

from __future__ import annotations

from datetime import timedelta

import pandas as pd
import pytest
from flask import url_for
from rq.job import Job, JobStatus

from flexmeasures.data import db
from flexmeasures.data.models.data_sources import DataSource
from flexmeasures.data.models.forecasting.nowcasting import PersistenceNowcaster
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

    The house lies in a neighbourhood of the same organisation, and the load is measured by a meter in the house.
    A client posted a forecast (1 kW), and a forecaster recorded a more recent one (2 kW).
    """
    account = setup_accounts_fresh_db["Prosumer"]
    asset_type = GenericAssetType(name="house")
    neighbourhood = GenericAsset(
        name="Neighbourhood", generic_asset_type=asset_type, owner=account
    )
    site = GenericAsset(
        name="House",
        generic_asset_type=asset_type,
        owner=account,
        parent_asset=neighbourhood,
    )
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
        generic_asset=GenericAsset(
            name="Meter",
            generic_asset_type=asset_type,
            parent_asset=site,
            owner=account,
        ),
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
        neighbourhood=neighbourhood,
        asset_type=asset_type,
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


def nowcast_job_id(app, job: Job) -> str:
    """The id of the nowcast job a scheduling job (or, for a sequential schedule, its first device's job) depended on."""
    if job.func_name.endswith("cb_done_sequential_scheduling_job"):
        [first_job_id, *_] = job.args[0]
        job = Job.fetch(first_job_id, connection=app.queues["scheduling"].connection)
    [dependency_id] = job.dependency_ids
    return dependency_id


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
    assert response["forecast-refresh"] == [
        {"sensor": load.id, "status": "pending", "job": nowcast_job_id(app, job)}
    ]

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
    assert response["forecast-refresh"] == [
        {
            "sensor": load.id,
            "status": "pending",
            "job": nowcast_job_id(app, wrap_up_job),
        }
    ]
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

    The nowcast passes none of these filters (except the organisation filter, as the nowcaster records under the organisation of the scheduled asset), yet takes precedence over what they select, for the events it covers.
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


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_nowcast_only_sensors_in_the_asset_tree_of_the_same_organisation(
    app, fresh_db, setup_accounts_fresh_db, site_with_battery_and_load, requesting_user
):
    """Only sensors of the scheduled asset's tree (itself, its ancestors, its descendants) and of its organisation are nowcast.

    A sensor on the neighbourhood (an ancestor) is in scope, while sensors on a descendant of another organisation,
    on an unrelated asset of the same organisation, and on a public asset are not, and the response says why.
    """
    site, battery, load, neighbourhood, asset_type = (
        site_with_battery_and_load[key]
        for key in ("site", "battery", "load", "neighbourhood", "asset_type")
    )
    account = site.owner

    def sensor_on(asset: GenericAsset) -> Sensor:
        sensor = Sensor(
            name=f"load of {asset.name}",
            unit="kW",
            event_resolution=timedelta(minutes=15),
            generic_asset=asset,
        )
        fresh_db.session.add(sensor)
        return sensor

    ancestors = sensor_on(neighbourhood)
    tenants = sensor_on(
        GenericAsset(
            name="Tenant's meter",
            generic_asset_type=asset_type,
            parent_asset=site,
            owner=setup_accounts_fresh_db["Supplier"],
        )
    )
    other_house = sensor_on(
        GenericAsset(name="Other house", generic_asset_type=asset_type, owner=account)
    )
    public = sensor_on(GenericAsset(name="Public meter", generic_asset_type=asset_type))
    fresh_db.session.commit()

    message = trigger_message(battery, {"sensor": load.id})
    message["flex-context"]["inflexible-consumption"] += [
        {"sensor": sensor.id} for sensor in (ancestors, tenants, other_house, public)
    ]
    with app.test_client() as client:
        response, job = run_schedule(app, client, site, message)
    outside_tree = "This sensor's asset lies outside the tree of the scheduled asset (the asset, its ancestors and its descendants)."
    other_organisation = "This sensor's asset does not belong to the organisation of the scheduled asset."
    nowcast_job = nowcast_job_id(app, job)
    assert response["forecast-refresh"] == [
        {"sensor": load.id, "status": "pending", "job": nowcast_job},
        {"sensor": ancestors.id, "status": "pending", "job": nowcast_job},
        {"sensor": tenants.id, "status": "skipped", "message": other_organisation},
        {"sensor": other_house.id, "status": "skipped", "message": outside_tree},
        {"sensor": public.id, "status": "skipped", "message": outside_tree},
    ]
    assert [
        (entry["sensor"], entry["status"])
        for entry in job.return_value()["forecast-refresh"]
    ] == [(load.id, "recorded"), (ancestors.id, "skipped")]


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_failed_nowcast_job_is_reported_and_the_schedule_still_runs(
    app, site_with_battery_and_load, requesting_user, monkeypatch
):
    """If the nowcast job fails, the scheduling job runs all the same, on the forecasts on record, and says the nowcast failed."""
    site, battery, load = (
        site_with_battery_and_load[key] for key in ("site", "battery", "load")
    )

    def fail(*args, **kwargs):
        raise ValueError("No nowcast today.")

    monkeypatch.setattr(PersistenceNowcaster, "_compute", fail)
    with app.test_client() as client:
        _, job = run_schedule(
            app, client, site, trigger_message(battery, {"sensor": load.id})
        )
    [outcome] = job.return_value()["forecast-refresh"]
    assert outcome["sensor"] == load.id
    assert outcome["status"] == "failed"
    assert "No nowcast today" in outcome["message"]
    assert nowcasts(load).empty
    assert planned_battery_power(battery) == pytest.approx([-NEWER_FORECAST] * 5)


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_scheduling_job_waits_for_the_nowcast_job_on_the_scheduling_queue(
    app, site_with_battery_and_load, requesting_user
):
    """The nowcast job runs on the scheduling queue, and the scheduling job waits for it, goes ahead if it fails, and then jumps the queue."""
    site, battery, load = (
        site_with_battery_and_load[key] for key in ("site", "battery", "load")
    )
    with app.test_client() as client:
        response = client.post(
            url_for("AssetAPI:trigger_schedule", id=site.id),
            json=trigger_message(battery, {"sensor": load.id}),
        )
    assert response.status_code == 202, response.json
    queue = app.queues["scheduling"]
    job = Job.fetch(response.json["job"], connection=queue.connection)
    [nowcast_job_id_] = job.dependency_ids
    assert queue.job_ids == [nowcast_job_id_]
    assert job.get_status() == JobStatus.DEFERRED
    assert job.allow_dependency_failures
    assert job.enqueue_at_front
    assert nowcast_job_id_ not in app.queues["forecasting"].job_ids


def load_seen_by(battery: Sensor, since, n: int) -> list[float]:
    """The load a battery offsets (all of it, here), read back from its latest schedule, from `since`.

    A schedule leaves out the values it repeats from the one before (they are not saved again), so this reads the latest belief per event.
    """
    bdf = battery.search_beliefs(
        event_starts_after=since,
        source_types=["scheduler"],
        most_recent_beliefs_only=True,
    )
    return [-value for value in bdf.event_value.to_list()[:n]]


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_every_device_in_a_sequence_reads_the_nowcasts(
    app, fresh_db, site_with_battery_and_load, requesting_user
):
    """In a sequence of two devices, the second device reads the nowcasts too, also through a source filter that leaves them out.

    The first device cannot move (0 kW), so the second offsets all of the load it reads.
    """
    site, battery, load, client_source, asset_type = (
        site_with_battery_and_load[key]
        for key in ("site", "battery", "load", "client", "asset_type")
    )
    idle = Sensor(
        name="idle battery power",
        unit="kW",
        event_resolution=timedelta(minutes=15),
        generic_asset=GenericAsset(
            name="Idle battery",
            generic_asset_type=asset_type,
            parent_asset=site,
            owner=site.owner,
        ),
        attributes={"consumption_is_positive": True},
    )
    fresh_db.session.add(idle)
    fresh_db.session.commit()
    message = trigger_message(
        battery, {"sensor": load.id, "sources": [client_source.id]}, sequential=True
    )
    first_device = dict(message["flex-model"][0], sensor=idle.id)
    first_device["power-capacity"] = "0 kW"
    message["flex-model"].insert(0, first_device)
    with app.test_client() as client:
        _, wrap_up_job = run_schedule(app, client, site, message)
    [outcome] = wrap_up_job.return_value()["forecast-refresh"]
    assert outcome["status"] == "recorded", outcome
    assert load_seen_by(battery, PRIOR, 5) == pytest.approx(
        NOWCAST_INTO_POSTED + [POSTED_FORECAST]
    )


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_an_earlier_nowcast_does_not_override_a_forecast_recorded_since(
    app, fresh_db, site_with_battery_and_load, requesting_user
):
    """A nowcast that filled a gap in the posted forecast stays on record, but the next schedule reads the forecast posted there since.

    The client's forecast ends an hour after the first schedule, so its nowcast keeps the measured level for the hour after.
    Ten minutes later, the client posts a forecast for the hours after that, and a quarter of an hour on, the site reschedules.
    """
    site, battery, load, client_source, meter = (
        site_with_battery_and_load[key]
        for key in ("site", "battery", "load", "client", "meter")
    )
    for belief in (
        fresh_db.session.query(TimedBelief).filter_by(source=client_source).all()
    ):
        if belief.event_start >= PRIOR + timedelta(hours=1):
            fresh_db.session.delete(belief)
    fresh_db.session.commit()
    reference = {"sensor": load.id, "sources": [client_source.id]}
    later = PRIOR + timedelta(minutes=15)
    with app.test_client() as client:
        run_schedule(app, client, site, trigger_message(battery, reference))
        # The nowcast filled the gap with the measured level.
        assert load_seen_by(battery, PRIOR, 8) == pytest.approx(
            NOWCAST_INTO_POSTED + [MEASURED] * 4
        )
        fresh_db.session.add_all(
            [
                TimedBelief(
                    sensor=load,
                    source=client_source,
                    event_start=event_start,
                    belief_time=PRIOR + timedelta(minutes=10),
                    event_value=POSTED_FORECAST,
                )
                for event_start in pd.date_range(
                    PRIOR + timedelta(hours=1), periods=12, freq="15min"
                )
            ]
            + [
                TimedBelief(
                    sensor=load,
                    source=meter,
                    event_start=PRIOR,
                    belief_time=later,
                    event_value=MEASURED,
                )
            ]
        )
        fresh_db.session.commit()
        message = trigger_message(battery, reference)
        message["start"] = message["prior"] = later.isoformat()
        run_schedule(app, client, site, message)
    assert load_seen_by(battery, later, 8) == pytest.approx(
        NOWCAST_INTO_POSTED + [POSTED_FORECAST] * 4
    )


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_the_latest_nowcast_fills_a_gap_the_client_never_filled(
    app, fresh_db, site_with_battery_and_load, requesting_user
):
    """Where no forecast is on record, the next schedule reads the latest nowcast's fill at the measured level, not nothing.

    The client's forecast ends an hour after the first schedule, and the client never posts for the hour after.
    A quarter of an hour on, the site reschedules: its nowcast fills that hour again, and only that nowcast overrides the source filter.
    """
    site, battery, load, client_source, meter = (
        site_with_battery_and_load[key]
        for key in ("site", "battery", "load", "client", "meter")
    )
    for belief in (
        fresh_db.session.query(TimedBelief).filter_by(source=client_source).all()
    ):
        if belief.event_start >= PRIOR + timedelta(hours=1):
            fresh_db.session.delete(belief)
    fresh_db.session.commit()
    reference = {"sensor": load.id, "sources": [client_source.id]}
    later = PRIOR + timedelta(minutes=15)
    with app.test_client() as client:
        run_schedule(app, client, site, trigger_message(battery, reference))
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
        message = trigger_message(battery, reference)
        message["start"] = message["prior"] = later.isoformat()
        run_schedule(app, client, site, message)
    # From 11:00 to 12:00, the latest nowcast holds the measured level.
    assert load_seen_by(battery, PRIOR + timedelta(hours=1), 4) == pytest.approx(
        [MEASURED] * 4
    )
