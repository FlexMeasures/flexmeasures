"""Tests for the unified job status endpoint (GET /api/v3_0/jobs/<uuid>)."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytz
import pytest
from flask import url_for
from redis.exceptions import ConnectionError as RedisConnectionError
from rq.job import Job, JobStatus

from flexmeasures.api.v3_0.tests.utils import message_for_trigger_schedule
from flexmeasures.data.services.scheduling import (
    create_scheduling_job,
    handle_scheduling_exception,
)
from flexmeasures.data.tests.test_scheduling_repeated_jobs_fresh_db import (
    FailingScheduler,
)
from flexmeasures.utils.job_utils import work_on_rq

JOB_STATUS_LEGACY_FIELD_ALIASES = {
    "func_name": "func-name",
    "enqueued_at": "enqueued-at",
    "started_at": "started-at",
    "ended_at": "ended-at",
    "exc_info": "exc-info",
}


def assert_legacy_job_status_fields(data: dict):
    for legacy_key, canonical_key in JOB_STATUS_LEGACY_FIELD_ALIASES.items():
        assert data[legacy_key] == data[canonical_key]


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_get_job_status_unknown_uuid(
    app,
    setup_roles_users,
    add_battery_assets,
    keep_scheduling_queue_empty,
    requesting_user,
):
    """Requesting a non-existent job UUID should return 404."""
    with app.test_client() as client:
        response = client.get(
            url_for("JobAPI:get_job_status", uuid="non-existent-uuid"),
        )
    assert response.status_code == 404
    assert "not found" in response.json["message"]


@pytest.mark.parametrize(
    "requesting_user, expected_status_code",
    [
        ("test_prosumer_user@seita.nl", 202),
        ("test_dummy_user_3@seita.nl", 403),
    ],
    indirect=["requesting_user"],
)
def test_get_job_status_requires_read_access(
    app,
    add_market_prices,
    add_battery_assets,
    battery_soc_sensor,
    keep_scheduling_queue_empty,
    clean_redis,
    requesting_user,
    expected_status_code,
):
    sensor = add_battery_assets["Test battery"].sensors[0]
    timezone = pytz.timezone("Europe/Amsterdam")
    start = timezone.localize(datetime(2015, 1, 2))
    end = timezone.localize(datetime(2015, 1, 3))

    job = create_scheduling_job(
        asset_or_sensor=sensor,
        start=start,
        end=end,
        belief_time=start,
        resolution=timedelta(minutes=15),
        flex_model={
            "roundtrip-efficiency": "98%",
            "storage-efficiency": 0.999,
        },
    )

    assert job.meta["asset_or_sensor"]["id"] == sensor.id
    assert job.meta["asset_or_sensor"]["class"] == "Sensor"

    with app.test_client() as client:
        response = client.get(
            url_for("JobAPI:get_job_status", uuid=job.id),
        )

    assert response.status_code == expected_status_code
    if expected_status_code == 202:
        assert response.json["status"] == "QUEUED"
    else:
        assert response.json["status"] == "INVALID_SENDER"


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_get_job_status_queued(
    app,
    add_market_prices,
    add_battery_assets,
    battery_soc_sensor,
    keep_scheduling_queue_empty,
    requesting_user,
):
    """A job that is still queued should be reported as QUEUED with metadata fields."""
    sensor = add_battery_assets["Test battery"].sensors[0]
    message = message_for_trigger_schedule()

    with app.test_client() as client:
        # trigger a schedule job
        trigger_response = client.post(
            url_for("SensorAPI:trigger_schedule", id=sensor.id),
            json=message,
        )
        assert trigger_response.status_code == 202
        job_id = trigger_response.json["schedule"]

        # immediately query the generic job endpoint – job is still queued
        response = client.get(
            url_for("JobAPI:get_job_status", uuid=job_id),
        )

    print("Server responded with:\n%s" % response.json)
    assert response.status_code == 202
    data = response.json
    assert data["status"] == "QUEUED"
    assert "waiting" in data["message"].lower()
    # metadata fields present
    assert "func-name" in data
    assert "origin" in data
    assert data["origin"] == "scheduling"
    # enqueued-at is set when a job is queued; started-at and ended-at are not yet
    assert data["enqueued-at"] is not None
    assert data["started-at"] is None
    assert data["ended-at"] is None
    # result is not yet available
    assert data["result"] is None
    assert data["exc-info"] is None
    assert_legacy_job_status_fields(data)


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_get_job_status_started(
    app,
    add_market_prices,
    add_battery_assets,
    battery_soc_sensor,
    keep_scheduling_queue_empty,
    requesting_user,
):
    """A job whose status has been set to STARTED should be reported as STARTED."""
    sensor = add_battery_assets["Test battery"].sensors[0]
    message = message_for_trigger_schedule()

    with app.test_client() as client:
        trigger_response = client.post(
            url_for("SensorAPI:trigger_schedule", id=sensor.id),
            json=message,
        )
        assert trigger_response.status_code == 202
        job_id = trigger_response.json["schedule"]

        # simulate the job being picked up by a worker
        job = Job.fetch(job_id, connection=app.queues["scheduling"].connection)
        job.set_status(JobStatus.STARTED)

        response = client.get(
            url_for("JobAPI:get_job_status", uuid=job_id),
        )

    print("Server responded with:\n%s" % response.json)
    assert response.status_code == 202
    data = response.json
    assert data["status"] == "STARTED"
    assert "in progress" in data["message"].lower()
    # metadata fields present
    assert "func-name" in data
    assert data["origin"] == "scheduling"
    # enqueued-at is set; ended-at is not yet available
    assert data["enqueued-at"] is not None
    assert data["ended-at"] is None
    # result is not yet available
    assert data["result"] is None
    assert data["exc-info"] is None
    assert_legacy_job_status_fields(data)


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_get_job_status_deferred(
    app,
    add_market_prices,
    add_battery_assets,
    battery_soc_sensor,
    keep_scheduling_queue_empty,
    requesting_user,
):
    """A job waiting for another job should be reported as DEFERRED, naming the job it waits for and that job's status.

    Both the job endpoint and the sensor's schedule endpoint are polled, since a client may poll either.
    """
    sensor = add_battery_assets["Test battery"].sensors[0]
    timezone = pytz.timezone("Europe/Amsterdam")
    start = timezone.localize(datetime(2015, 1, 2))
    end = timezone.localize(datetime(2015, 1, 3))
    scheduler_kwargs = dict(
        asset_or_sensor=sensor,
        start=start,
        end=end,
        belief_time=start,
        resolution=timedelta(minutes=15),
        flex_model={"roundtrip-efficiency": "98%", "storage-efficiency": 0.999},
    )
    first_job = create_scheduling_job(**scheduler_kwargs)
    deferred_job = create_scheduling_job(
        **scheduler_kwargs, depends_on=first_job, force_new_job_creation=True
    )
    try:
        assert deferred_job.get_status() == JobStatus.DEFERRED
        with app.test_client() as client:
            job_response = client.get(
                url_for("JobAPI:get_job_status", uuid=deferred_job.id),
            )
            schedule_response = client.get(
                url_for("SensorAPI:get_schedule", id=sensor.id, uuid=deferred_job.id),
            )
    finally:
        # Emptying the queue (see keep_scheduling_queue_empty) leaves deferred jobs in place, so delete both jobs here
        deferred_job.delete()
        first_job.delete()

    print("Server responded with:\n%s" % job_response.json)
    assert job_response.status_code == 202
    assert job_response.json["status"] == "DEFERRED"
    assert (
        job_response.json["message"]
        == f'Scheduling job waiting for queued job "{first_job.id}" to be processed.'
    )
    assert_legacy_job_status_fields(job_response.json)

    print("Server responded with:\n%s" % schedule_response.json)
    assert schedule_response.status_code == 202
    assert schedule_response.json["status"] == "DEFERRED"
    assert first_job.id in schedule_response.json["message"]


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_get_job_status_finished(
    app,
    add_market_prices,
    add_battery_assets,
    battery_soc_sensor,
    add_charging_station_assets,
    keep_scheduling_queue_empty,
    requesting_user,
    db,
):
    """After the job has been processed the response should include timing fields."""
    sensor = add_battery_assets["Test battery"].sensors[0]
    message = message_for_trigger_schedule()

    with app.test_client() as client:
        trigger_response = client.post(
            url_for("SensorAPI:trigger_schedule", id=sensor.id),
            json=message,
        )
        assert trigger_response.status_code == 202
        job_id = trigger_response.json["schedule"]

        # run the scheduling job
        work_on_rq(app.queues["scheduling"], exc_handler=handle_scheduling_exception)
        job = Job.fetch(job_id, connection=app.queues["scheduling"].connection)
        assert job.is_finished

        # query the generic job endpoint
        response = client.get(
            url_for("JobAPI:get_job_status", uuid=job_id),
        )

    print("Server responded with:\n%s" % response.json)
    assert response.status_code == 200
    data = response.json
    assert data["status"] == "FINISHED"
    assert "finished" in data["message"].lower()
    # metadata fields present
    assert "func-name" in data
    assert data["origin"] == "scheduling"
    # timing fields
    assert data["enqueued-at"] is not None
    assert data["started-at"] is not None
    assert data["ended-at"] is not None
    # every finished scheduling job now returns an object (not the boolean
    # True it used to return unconditionally); this is a StorageScheduler
    # job, so `result` is the soft SoC constraint analysis dict, and since
    # this flex model defines no soc-minima/soc-maxima, both arrays are
    # simply empty here; a 24-hour schedule at 15-minute resolution yields
    # 96 beliefs
    result = data["result"]
    assert result["unresolved"] == []
    assert result["resolved"] == []
    assert set(result.keys()) == {"unresolved", "resolved", "outputs", "num-beliefs"}
    assert result["outputs"] == [
        {"sensor": sensor.id, "num-computed-beliefs": 96, "num-recorded-beliefs": 96}
    ]
    assert result["num-beliefs"] == 96
    assert data["exc-info"] is None
    assert_legacy_job_status_fields(data)


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_get_job_status_finished_with_unresolved_soc_minima(
    app,
    add_market_prices,
    add_battery_assets,
    battery_soc_sensor,
    add_charging_station_assets,
    keep_scheduling_queue_empty,
    requesting_user,
    db,
):
    """A finished StorageScheduler job whose flex model defines an unreachable
    soc-minima (as a soft constraint, via a breach price) should surface that
    violation directly under `result`, replacing the boolean `True` that a
    finished scheduling job would otherwise return. The old separate
    `scheduling_result` field must no longer be present.
    """
    sensor = add_battery_assets["Test battery"].sensors[0]
    message = message_for_trigger_schedule()
    # soc-max is 40 kWh, so a soc-minima target beyond that is unreachable
    # regardless of power capacity.
    message["flex-model"]["soc-minima"] = [
        {"value": 1000, "datetime": "2015-01-01T12:00:00+01:00"}
    ]
    message["flex-context"] = {
        "soc-minima-breach-price": "1 EUR/kWh",  # makes it a soft constraint
    }

    with app.test_client() as client:
        trigger_response = client.post(
            url_for("SensorAPI:trigger_schedule", id=sensor.id),
            json=message,
        )
        assert trigger_response.status_code == 202
        job_id = trigger_response.json["schedule"]

        # run the scheduling job
        work_on_rq(app.queues["scheduling"], exc_handler=handle_scheduling_exception)
        job = Job.fetch(job_id, connection=app.queues["scheduling"].connection)
        assert job.is_finished

        # query the generic job endpoint
        response = client.get(
            url_for("JobAPI:get_job_status", uuid=job_id),
        )

    print("Server responded with:\n%s" % response.json)
    assert response.status_code == 200
    data = response.json
    assert data["status"] == "FINISHED"

    result = data["result"]
    assert isinstance(result, dict)
    assert set(result.keys()) == {
        "unresolved",
        "resolved",
        "outputs",
        "num-beliefs",
    }
    assert isinstance(result["num-beliefs"], int)
    assert result["num-beliefs"] > 0
    assert result["num-beliefs"] == sum(
        output["num-computed-beliefs"] for output in result["outputs"]
    )

    asset_id = add_battery_assets["Test battery"].id
    unresolved_entry = next(
        (e for e in result["unresolved"] if e["asset"] == asset_id), None
    )
    assert unresolved_entry is not None, "Expected an unresolved soc-minima entry"
    assert "soc-minima" in unresolved_entry
    assert isinstance(unresolved_entry["soc-minima"], list)
    assert len(unresolved_entry["soc-minima"]) >= 1
    for violation in unresolved_entry["soc-minima"]:
        assert "datetime" in violation
        assert "violation" in violation

    # the old separate field must really be gone
    assert "scheduling_result" not in data


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_get_job_status_failed_custom_scheduler_includes_exc_info(
    app,
    db,
    add_market_prices,
    add_battery_assets,
    battery_soc_sensor,
    keep_scheduling_queue_empty,
    requesting_user,
    monkeypatch,
):
    def fail_with_assertion(self):
        assert 1 == 2

    monkeypatch.setattr(FailingScheduler, "compute", fail_with_assertion)

    sensor = add_battery_assets["Test battery"].sensors[0]
    # Attributes may only name a registered scheduler.
    monkeypatch.setitem(
        app.data_generators["scheduler"], "FailingScheduler", FailingScheduler
    )
    sensor.attributes["custom-scheduler"] = "FailingScheduler"
    db.session.add(sensor)
    db.session.commit()

    with app.test_client() as client:
        trigger_response = client.post(
            url_for("SensorAPI:trigger_schedule", id=sensor.id),
            json=message_for_trigger_schedule(),
        )
        assert trigger_response.status_code == 202
        job_id = trigger_response.json["schedule"]

        work_on_rq(
            app.queues["scheduling"],
            exc_handler=handle_scheduling_exception,
            max_jobs=1,
        )

        response = client.get(url_for("JobAPI:get_job_status", uuid=job_id))

    assert response.status_code == 422
    data = response.json
    assert data["status"] == "FAILED"
    assert "assert 1 == 2" in data["message"]
    assert "AssertionError: assert 1 == 2" in data["exc-info"]
    assert_legacy_job_status_fields(data)


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_get_job_status_failed_infeasible_schedule_includes_exc_info(
    app,
    setup_roles_users,
    add_market_prices,
    add_charging_station_assets,
    keep_scheduling_queue_empty,
    requesting_user,
):
    charging_station = add_charging_station_assets["Test charging station"].sensors[0]
    message = message_for_trigger_schedule(with_targets=True, realistic_targets=False)
    # Unreachable SoC constraints only yield an infeasible problem while relaxation is off;
    # by default they are breached at a price instead.
    message["flex-context"] = {"relax-constraints": False}

    with app.test_client() as client:
        trigger_response = client.post(
            url_for("SensorAPI:trigger_schedule", id=charging_station.id),
            json=message,
        )
        assert trigger_response.status_code == 202
        job_id = trigger_response.json["schedule"]

        work_on_rq(
            app.queues["scheduling"],
            exc_handler=handle_scheduling_exception,
            max_jobs=1,
        )

        response = client.get(url_for("JobAPI:get_job_status", uuid=job_id))

    assert response.status_code == 422
    data = response.json
    assert data["status"] == "FAILED"
    assert "infeasible problem" in data["message"].lower()
    assert (
        "ValueError: The input data yields an infeasible problem." in data["exc-info"]
    )
    assert_legacy_job_status_fields(data)


def test_get_job_status_unauthenticated(
    app,
    add_battery_assets,
    keep_scheduling_queue_empty,
):
    """Unauthenticated requests should be rejected with 401."""
    with app.test_client() as client:
        response = client.get(
            url_for("JobAPI:get_job_status", uuid="any-uuid"),
        )
    assert response.status_code == 401


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_get_job_status_returns_503_when_redis_is_unavailable(
    app,
    add_battery_assets,
    keep_scheduling_queue_empty,
    requesting_user,
    monkeypatch,
):
    def fail_ping():
        raise RedisConnectionError("Connection refused")

    monkeypatch.setattr(app.redis_connection, "ping", fail_ping)

    with app.test_client() as client:
        response = client.get(
            url_for("JobAPI:get_job_status", uuid="any-uuid"),
        )

    assert response.status_code == 503
    assert response.json["status"] == "ERROR"
    assert response.json["message"] == "Job queues are currently unavailable."
