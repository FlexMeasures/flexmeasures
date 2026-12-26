from flask import current_app
import isodate
import pytest
from flask import url_for

from rq.job import Job

from flexmeasures.api.tests.utils import get_auth_token
from flexmeasures.data.models.forecasting.pipelines import TrainPredictPipeline
from flexmeasures.data.services.forecasting import handle_forecasting_exception
from flexmeasures.utils.job_utils import work_on_rq


def forecast_trigger_payload() -> dict:
    return {
        "start": "2025-01-05T00:00:00+00:00",
        "end": "2025-01-05T02:00:00+00:00",
        "max-forecast-horizon": "PT1H",
        "forecast-frequency": "PT1H",
        "config": {
            "train-start": "2025-01-01T00:00:00+00:00",
            "retrain-frequency": "PT1H",
        },
    }


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_trigger_and_fetch_forecasts(
    app,
    setup_fresh_test_forecast_data,
    setup_roles_users_fresh_db,
    requesting_user,
):
    """
    Full test:
    1. Trigger forecasting 2 jobs for 2 forecasting cycles via /<sensor>/forecasts
    2. Execute forecasting queue synchronously
    3. Fetch each job's results via /<sensor>/forecasts/<job_id>
    4. Compare returned forecasts computed directly from the DB with those returned by the API
    """

    client = app.test_client()
    token = get_auth_token(client, "test_admin_user@seita.nl", "testtest")

    # This sensor is used to *trigger* the forecasting jobs via the API
    sensor_0 = setup_fresh_test_forecast_data["solar-sensor"]

    # Trigger job
    payload = forecast_trigger_payload()

    trigger_url = url_for("SensorAPI:trigger_forecast", id=sensor_0.id)
    trigger_res = client.post(
        trigger_url, json=payload, headers={"Authorization": token}
    )
    assert trigger_res.status_code == 202, trigger_res.json
    assert trigger_res.json["job"] == trigger_res.json["forecast"]
    assert trigger_res.json["results-url"] == url_for(
        "SensorAPI:get_forecast", id=sensor_0.id, uuid=trigger_res.json["forecast"]
    )

    trigger_json = trigger_res.get_json()
    wrap_up_job = app.queues["forecasting"].fetch_job(trigger_json["forecast"])
    job_ids = wrap_up_job.kwargs.get("cycle_job_ids", [])

    # Two forecast cycles expected from payload
    assert len(job_ids) == 2

    # Ensure jobs were successfully queued
    for job_id in job_ids:
        job = app.queues["forecasting"].fetch_job(job_id)
        assert job is not None, f"Job {job_id} should exist in the queue"

        # Fetch queued forecasting job
        fetch_url = url_for("SensorAPI:get_forecast", id=sensor_0.id, uuid=job_id)
        res = client.get(fetch_url, headers={"Authorization": token})
        assert res.status_code == 202, "expected a 202 (Accepted) status"
        assert res.json["status"].upper() == job.get_status().upper()

    # Run forecasting queue
    work_on_rq(
        app.queues["forecasting"],
        exc_handler=handle_forecasting_exception,
    )

    # This sensor is where the directly computed forecasts will be saved
    sensor_1 = setup_fresh_test_forecast_data["solar-sensor-1"]
    payload["sensor"] = sensor_1.id

    # Run pipeline manually to compute expected forecasts
    pipeline = TrainPredictPipeline(config=payload.pop("config", {}))
    pipeline.compute(parameters=payload)

    # Fetch forecasts for each job
    for job_id in job_ids:

        fetch_url = url_for("SensorAPI:get_forecast", id=sensor_0.id, uuid=job_id)
        res = client.get(fetch_url, headers={"Authorization": token})
        assert res.status_code == 200, res.json

        data = res.get_json()

        # Retrieve the job so we know which timestamps to query
        queue = current_app.queues["forecasting"]
        job = Job.fetch(job_id, connection=queue.connection)

        # Validate structure
        assert data["start"] == "2025-01-05T00:00:00+00:00"
        assert "duration" in data
        assert data["unit"] == sensor_0.unit
        assert "values" in data

        api_forecasts = data["values"]
        assert isinstance(api_forecasts, list)
        assert len(api_forecasts) > 0

        # Load only the latest belief per event_start
        forecasts_df = sensor_1.search_beliefs(
            event_starts_after=job.meta.get("start"),
            event_ends_before=job.meta.get("end"),
            source_types=["forecaster"],
            most_recent_beliefs_only=True,
            use_latest_version_per_event=True,
        ).reset_index()

        expected_values = forecasts_df["event_value"].tolist()

        # Validate duration matches DB result
        expected_start = forecasts_df["event_start"].min()
        expected_last_start = forecasts_df["event_start"].max()
        expected_duration = (
            expected_last_start + sensor_1.event_resolution - expected_start
        )

        assert data["duration"] == isodate.duration_isoformat(expected_duration)

        # API should return exactly these most-recent beliefs
        assert api_forecasts == expected_values


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_trigger_forecast_returns_200_for_legacy_client(
    app,
    setup_fresh_test_forecast_data,
    setup_roles_users_fresh_db,
    requesting_user,
    monkeypatch,
):
    monkeypatch.setitem(
        app.config,
        "FLEXMEASURES_LEGACY_JOB_RESPONSES_MAX_INCOMPATIBLE_CLIENT_VERSION",
        {"flexmeasures-client-version": "0.9.1"},
    )
    monkeypatch.setitem(
        app.config,
        "FLEXMEASURES_LEGACY_JOB_RESPONSES_ASSUME_THIS_CLIENT_VERSION",
        {"flexmeasures-client-version": "0.9.0"},
    )
    client = app.test_client()
    token = get_auth_token(client, "test_admin_user@seita.nl", "testtest")
    sensor = setup_fresh_test_forecast_data["solar-sensor"]

    response = client.post(
        url_for("SensorAPI:trigger_forecast", id=sensor.id),
        json=forecast_trigger_payload(),
        headers={"Authorization": token},
    )

    assert response.status_code == 200
    assert response.json["job"] == response.json["forecast"]


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
@pytest.mark.parametrize(
    "cli_exclusive_field, value",
    [
        ("model-save-dir", "/tmp/client-chosen-path"),
        ("output-path", "/tmp/client-chosen-path"),
        ("dry-run", True),
    ],
)
def test_trigger_forecast_refuses_cli_exclusive_fields(
    app,
    setup_fresh_test_forecast_data,
    setup_roles_users_fresh_db,
    requesting_user,
    cli_exclusive_field,
    value,
):
    """The API refuses CLI-exclusive fields (server paths, dry runs) as unknown fields.

    This guards the guarantee that no API client can make the server read or write
    files at client-chosen paths. Model files are deserialized with pickle, so
    client-controlled paths would allow arbitrary code execution, independently of
    any model-format vulnerability.
    """
    client = app.test_client()
    token = get_auth_token(client, "test_admin_user@seita.nl", "testtest")
    sensor = setup_fresh_test_forecast_data["solar-sensor"]

    payload = forecast_trigger_payload()
    payload[cli_exclusive_field] = value

    response = client.post(
        url_for("SensorAPI:trigger_forecast", id=sensor.id),
        json=payload,
        headers={"Authorization": token},
    )

    assert response.status_code == 422
    assert response.json["status"] == "UNPROCESSABLE_ENTITY"
    message = str(response.json["message"])
    assert cli_exclusive_field in message, message
    assert "Unknown field" in message, message
