"""Tests for refreshing the forecasts of inflexible devices before scheduling, in one trigger (the `refresh-forecasts` option)."""

from __future__ import annotations

from datetime import timedelta

import pytest
from flask import url_for
from marshmallow import ValidationError
from rq.job import Job, JobStatus
from sqlalchemy import select

from flexmeasures.api.common.rate_limiting import limiter
from flexmeasures.data import db
from flexmeasures.data.models.forecasting.pipelines import TrainPredictPipeline
from flexmeasures.data.models.generic_assets import GenericAsset, GenericAssetType
from flexmeasures.data.models.time_series import Sensor
from flexmeasures.data.services.automations import create_automation
from flexmeasures.data.services.forecasting import handle_forecasting_exception
from flexmeasures.data.services.scheduling import handle_scheduling_exception
from flexmeasures.utils.job_utils import work_on_rq

SCHEDULE_START = "2025-01-05T00:00:00+00:00"


@pytest.fixture
def site_with_battery_and_pv(
    fresh_db, setup_fresh_test_forecast_data, clean_redis
) -> dict:
    """A site with recorded PV production (see `setup_fresh_test_forecast_data`), to which we add a battery to schedule."""
    pv_sensor = setup_fresh_test_forecast_data["solar-sensor"]
    site = pv_sensor.generic_asset
    battery_type = GenericAssetType(name="battery")
    battery = GenericAsset(
        name="Battery next to the PV",
        generic_asset_type=battery_type,
        parent_asset=site,
    )
    battery_power = Sensor(
        name="battery power",
        unit="MW",
        event_resolution=timedelta(hours=1),
        generic_asset=battery,
    )
    fresh_db.session.add_all([battery_type, battery, battery_power])
    fresh_db.session.commit()
    return {"site": site, "pv": pv_sensor, "battery-power": battery_power}


def trigger_message(battery_power: Sensor, pv: Sensor, **options) -> dict:
    """A schedule for the battery, on a site whose PV production is an inflexible device."""
    return {
        "start": SCHEDULE_START,
        "duration": "PT6H",
        "flex-model": [
            {
                "sensor": battery_power.id,
                "soc-at-start": "5 kWh",
                "soc-min": "0 kWh",
                "soc-max": "10 kWh",
                "power-capacity": "5 kW",
            }
        ],
        "flex-context": {
            "consumption-price": "0.3 EUR/kWh",
            "production-price": "0.1 EUR/kWh",
            "site-power-capacity": "100 MW",
            "inflexible-production": [{"sensor": pv.id}],
        },
        **options,
    }


def trigger(client, site: GenericAsset, message: dict):
    return client.post(url_for("AssetAPI:trigger_schedule", id=site.id), json=message)


def scheduling_job(app, job_id: str) -> Job:
    return Job.fetch(job_id, connection=app.queues["scheduling"].connection)


def count_forecasts(sensor: Sensor) -> int:
    return len(
        sensor.search_beliefs(
            event_starts_after=SCHEDULE_START,
            source_types=["forecaster"],
        )
    )


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_refresh_forecasts_is_off_by_default(
    app, site_with_battery_and_pv, setup_roles_users_fresh_db, requesting_user
):
    """Without the option, the scheduling job waits for nothing and no forecasting job is queued."""
    site, pv, battery_power = (
        site_with_battery_and_pv[key] for key in ("site", "pv", "battery-power")
    )
    with app.test_client() as client:
        response = trigger(client, site, trigger_message(battery_power, pv))
    assert response.status_code == 202, response.json
    assert "forecast-refresh" not in response.json

    job = scheduling_job(app, response.json["job"])
    assert job.dependency_ids == []
    assert job.get_status() == JobStatus.QUEUED
    assert len(app.queues["forecasting"]) == 0


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_refresh_forecasts_before_scheduling(
    app, site_with_battery_and_pv, setup_roles_users_fresh_db, requesting_user
):
    """The option queues a forecasting job for the inflexible PV sensor, and the scheduling job waits for it.

    The forecasts are recorded before the schedule is computed, and the scheduling job's result says they were refreshed.
    """
    site, pv, battery_power = (
        site_with_battery_and_pv[key] for key in ("site", "pv", "battery-power")
    )
    with app.test_client() as client:
        response = trigger(
            client,
            site,
            trigger_message(battery_power, pv, **{"refresh-forecasts": True}),
        )
    assert response.status_code == 202, response.json
    [refresh] = response.json["forecast-refresh"]
    assert refresh["sensor"] == pv.id
    assert refresh["status"] == "queued"
    assert "automation" not in refresh

    # The scheduling job waits for the forecasting job.
    job = scheduling_job(app, response.json["job"])
    assert job.dependency_ids == [refresh["job"]]
    assert job.get_status() == JobStatus.DEFERRED
    assert len(app.queues["scheduling"]) == 0
    assert refresh["job"] in app.queues["forecasting"].job_ids

    # Once the forecasts are recorded, the scheduling job is queued.
    assert count_forecasts(pv) == 0
    work_on_rq(app.queues["forecasting"], exc_handler=handle_forecasting_exception)
    assert count_forecasts(pv) > 0
    assert job.get_status(refresh=True) == JobStatus.QUEUED

    work_on_rq(app.queues["scheduling"], exc_handler=handle_scheduling_exception)
    assert job.get_status(refresh=True) == JobStatus.FINISHED, job.latest_result()
    [outcome] = job.return_value()["forecast-refresh"]
    assert outcome["sensor"] == pv.id
    assert outcome["job"] == refresh["job"]
    assert outcome["status"] == "refreshed"
    forecasting_job = Job.fetch(refresh["job"], connection=job.connection)
    assert outcome["source"] == forecasting_job.meta["data_source_info"]["id"]


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_refresh_forecasts_before_sequential_scheduling(
    app, site_with_battery_and_pv, setup_roles_users_fresh_db, requesting_user
):
    """In a sequential schedule, the first device's job waits for the forecasts, and the wrap-up job reports on them."""
    site, pv, battery_power = (
        site_with_battery_and_pv[key] for key in ("site", "pv", "battery-power")
    )
    with app.test_client() as client:
        response = trigger(
            client,
            site,
            trigger_message(
                battery_power, pv, **{"refresh-forecasts": True, "sequential": True}
            ),
        )
    assert response.status_code == 202, response.json
    [refresh] = response.json["forecast-refresh"]
    wrap_up_job = scheduling_job(app, response.json["job"])
    [device_job_id] = wrap_up_job.args[0]
    assert scheduling_job(app, device_job_id).dependency_ids == [refresh["job"]]

    work_on_rq(app.queues["forecasting"], exc_handler=handle_forecasting_exception)
    work_on_rq(app.queues["scheduling"], exc_handler=handle_scheduling_exception)
    assert (
        wrap_up_job.get_status(refresh=True) == JobStatus.FINISHED
    ), wrap_up_job.latest_result()
    [outcome] = wrap_up_job.return_value()["forecast-refresh"]
    assert outcome["job"] == refresh["job"]
    assert outcome["status"] == "refreshed"


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_refresh_forecasts_with_the_sensors_forecasting_automation(
    app, site_with_battery_and_pv, setup_roles_users_fresh_db, requesting_user
):
    """A sensor with a forecasting automation is forecast with that automation's forecaster, recording under its data source.

    The automation's window parameters make way for the schedule's window,
    as a 48-hour max-forecast-horizon would otherwise be refused for a 6-hour schedule.
    """
    site, pv, battery_power = (
        site_with_battery_and_pv[key] for key in ("site", "pv", "battery-power")
    )
    automation, _ = create_automation(
        asset=site,
        name="Hourly PV forecasts",
        cronstr="0 * * * *",
        timezone="UTC",
        parameters={"sensor": pv.id, "max-forecast-horizon": "PT48H"},
        config={"retrain-frequency": "PT1H"},
    )
    db.session.commit()

    with app.test_client() as client:
        response = trigger(
            client,
            site,
            trigger_message(battery_power, pv, **{"refresh-forecasts": True}),
        )
    assert response.status_code == 202, response.json
    [refresh] = response.json["forecast-refresh"]
    assert refresh["status"] == "queued"
    assert refresh["automation"] == automation.id

    work_on_rq(app.queues["forecasting"], exc_handler=handle_forecasting_exception)
    work_on_rq(app.queues["scheduling"], exc_handler=handle_scheduling_exception)
    job = scheduling_job(app, response.json["job"])
    assert job.get_status() == JobStatus.FINISHED, job.latest_result()
    [outcome] = job.return_value()["forecast-refresh"]
    assert outcome["status"] == "refreshed", outcome
    assert outcome["source"] == automation.generator_id

    forecasts = pv.search_beliefs(
        event_starts_after=SCHEDULE_START, source_types=["forecaster"]
    )
    assert set(forecasts.sources) == {automation.generator}
    # The forecasts cover the scheduled period, from its start.
    assert forecasts.index.get_level_values("event_start").min().isoformat() == (
        SCHEDULE_START
    )


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_failing_forecast_refresh_still_lets_the_schedule_run(
    app,
    site_with_battery_and_pv,
    setup_roles_users_fresh_db,
    requesting_user,
    monkeypatch,
):
    """If the forecasting job fails, the schedule is computed on the data on record, and its result says the refresh failed."""
    site, pv, battery_power = (
        site_with_battery_and_pv[key] for key in ("site", "pv", "battery-power")
    )

    def fail(*args, **kwargs):
        raise ValueError("No forecast today.")

    monkeypatch.setattr(TrainPredictPipeline, "compute_cycle", fail)

    with app.test_client() as client:
        response = trigger(
            client,
            site,
            trigger_message(battery_power, pv, **{"refresh-forecasts": True}),
        )
    assert response.status_code == 202, response.json
    [refresh] = response.json["forecast-refresh"]

    work_on_rq(app.queues["forecasting"], exc_handler=handle_forecasting_exception)
    forecasting_job = Job.fetch(
        refresh["job"], connection=app.queues["forecasting"].connection
    )
    assert forecasting_job.get_status() == JobStatus.FAILED

    job = scheduling_job(app, response.json["job"])
    assert job.get_status(refresh=True) == JobStatus.QUEUED
    work_on_rq(app.queues["scheduling"], exc_handler=handle_scheduling_exception)
    assert job.get_status(refresh=True) == JobStatus.FINISHED, job.latest_result()
    [outcome] = job.return_value()["forecast-refresh"]
    assert outcome["sensor"] == pv.id
    assert outcome["status"] == "failed"
    assert "No forecast today." in outcome["message"]
    job.refresh()
    assert job.meta["forecast-refresh"] == [outcome]
    assert count_forecasts(pv) == 0


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_refresh_forecasts_skips_sensors_the_user_may_not_forecast(
    app, site_with_battery_and_pv, setup_roles_users_fresh_db, requesting_user
):
    """An inflexible device the user may read but not record data on is not forecast, and the response says so."""
    site, pv, battery_power = (
        site_with_battery_and_pv[key] for key in ("site", "pv", "battery-power")
    )
    # Move the battery onto a site of the user's own organisation, next to a PV sensor on a public site.
    own_site = GenericAsset(
        name="Own site",
        generic_asset_type=site.generic_asset_type,
        owner=requesting_user.account,
    )
    battery_power.generic_asset.parent_asset = own_site
    battery_power.generic_asset.owner = requesting_user.account
    db.session.add(own_site)
    db.session.commit()

    with app.test_client() as client:
        response = trigger(
            client,
            own_site,
            trigger_message(battery_power, pv, **{"refresh-forecasts": True}),
        )
    assert response.status_code == 202, response.json
    assert response.json["forecast-refresh"] == [
        {
            "sensor": pv.id,
            "status": "skipped",
            "message": "You may not trigger forecasts on this sensor.",
        }
    ]
    job = scheduling_job(app, response.json["job"])
    assert job.dependency_ids == []
    assert len(app.queues["forecasting"]) == 0


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_refresh_forecasts_counts_as_one_trigger(
    app,
    site_with_battery_and_pv,
    setup_roles_users_fresh_db,
    requesting_user,
    monkeypatch,
):
    """A trigger that also refreshes forecasts spends one trigger of the budget, not one per forecast on top."""
    site, pv, battery_power = (
        site_with_battery_and_pv[key] for key in ("site", "pv", "battery-power")
    )
    # A second inflexible device with recorded data, so that each trigger queues two forecasting jobs.
    pv_1 = db.session.scalars(select(Sensor).filter_by(name="solar-sensor-1")).one()
    message = trigger_message(battery_power, pv, **{"refresh-forecasts": True})
    message["flex-context"]["inflexible-production"].append({"sensor": pv_1.id})

    limiter.reset()
    monkeypatch.setitem(
        app.config, "FLEXMEASURES_API_TRIGGER_RATE_LIMIT", "2 per 5 minutes"
    )
    try:
        with app.test_client() as client:
            for _ in range(2):
                response = trigger(client, site, message)
                assert response.status_code == 202, response.json
                assert len(response.json["forecast-refresh"]) == 2
            assert trigger(client, site, message).status_code == 429
    finally:
        limiter.reset()
    assert len(app.queues["forecasting"]) == 4


def test_schedule_automations_refuse_to_refresh_forecasts(
    app, site_with_battery_and_pv
):
    """A schedule automation waits for forecast automations instead, so it refuses the option rather than ignoring it."""
    site, pv, battery_power = (
        site_with_battery_and_pv[key] for key in ("site", "pv", "battery-power")
    )
    message = trigger_message(battery_power, pv, **{"refresh-forecasts": True})
    # A recurring schedule starts at each run, and its flex-model may not fix a state of charge.
    del message["start"]
    del message["flex-model"]
    with pytest.raises(ValidationError) as refusal:
        create_automation(
            asset=site,
            name="Schedule refreshing forecasts",
            cronstr="0 * * * *",
            timezone="UTC",
            automation_type="scheduling",
            parameters=message,
        )
    assert "refresh-forecasts" in str(refusal.value.messages)
