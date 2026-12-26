from __future__ import annotations

from datetime import timedelta
import io
import json
from flask import current_app, url_for
import pandas as pd
import pytest
from redis.exceptions import ConnectionError as RedisConnectionError, RedisError
from sqlalchemy import event
from sqlalchemy.engine import Engine

from flexmeasures import Sensor, Source, User
from flexmeasures.api.v3_0.tests.conftest import GAS_MEASUREMENTS_10MIN
from flexmeasures.api.v3_0.tests.utils import make_sensor_data_request_for_gas_sensor
from flexmeasures.data.services.data_sources import get_or_create_source


def _fake_ingestion_worker(queue):
    return [object()]


@pytest.mark.parametrize(
    "requesting_user", ["test_supplier_user_4@seita.nl"], indirect=True
)
def test_get_no_sensor_data(
    client,
    setup_api_test_data: dict[str, Sensor],
    requesting_user,
):
    """Check the /sensors/data endpoint for fetching data for a period without any data."""
    sensor = setup_api_test_data["some gas sensor"]
    message = {
        "start": "1921-05-02T00:00:00+02:00",  # we have loaded no test data for this year
        "duration": "PT1H20M",
        "horizon": "PT0H",
        "unit": "m³/h",
        "resolution": "PT20M",
    }
    response = client.get(
        url_for("SensorAPI:get_data", id=sensor.id),
        query_string=message,
    )
    print("Server responded with:\n%s" % response.json)
    assert response.status_code == 200
    values = response.json["values"]
    # We expect only null values (which are converted to None by .json)
    assert all(a == b for a, b in zip(values, [None, None, None, None]))


@pytest.mark.parametrize("resolution", ["PT0S", "PT0M", "P0D", "-PT20M"])
@pytest.mark.parametrize(
    "requesting_user", ["test_supplier_user_4@seita.nl"], indirect=True
)
def test_get_sensor_data_with_non_positive_resolution(
    client,
    setup_api_test_data: dict[str, Sensor],
    resolution,
    requesting_user,
):
    """Check that the /sensors/data endpoint rejects a resolution that spans no positive time.

    A zero resolution used to result in an uncaught ZeroDivisionError (a 500 response).
    """
    sensor = setup_api_test_data["some gas sensor"]
    message = {
        "start": "2021-05-02T00:00:00+02:00",
        "duration": "PT1H20M",
        "horizon": "PT0H",
        "unit": "m³/h",
        "resolution": resolution,
    }
    response = client.get(
        url_for("SensorAPI:get_data", id=sensor.id),
        query_string=message,
    )
    print("Server responded with:\n%s" % response.json)
    assert response.status_code == 422
    assert (
        "FlexMeasures only supports a positive resolution"
        in response.json["message"]["combined_sensor_data_description"]["resolution"][0]
    )


@pytest.mark.parametrize("use_oldstyle_endpoint", [True, False])
@pytest.mark.parametrize(
    "requesting_user", ["test_supplier_user_4@seita.nl"], indirect=True
)
def test_get_sensor_data(
    client,
    setup_api_test_data: dict[str, Sensor],
    setup_roles_users: dict[str, User],
    use_oldstyle_endpoint,
    requesting_user,
    db,
):
    """Check the /sensors/data endpoint for fetching 1 hour of data of a 10-minute resolution sensor."""
    sensor = setup_api_test_data["some gas sensor"]
    source: Source = get_or_create_source(
        db.session.get(User, setup_roles_users["Test Supplier User"])
    )
    assert sensor.event_resolution == timedelta(minutes=10)
    message = {
        "start": "2021-05-02T00:00:00+02:00",
        "duration": "PT1H20M",
        "horizon": "PT0H",
        "unit": "m³/h",
        "source": source.id,
        "resolution": "PT20M",
    }
    if use_oldstyle_endpoint:  # remove this when we remove those endpoints one day
        message["sensor"] = f"ea1.2021-01.io.flexmeasures:fm1.{sensor.id}"
        url = url_for("SensorEntityAddressAPI:get_data_deprecated")
    else:
        url = url_for("SensorAPI:get_data", id=sensor.id)
    response = client.get(url, query_string=message)
    print("Server responded with:\n%s" % response.json)
    assert response.status_code == 200
    values = response.json["values"]
    # GAS_MEASUREMENTS_10MIN stores 10-minute values; resampled to 20-minute resolution:
    #   - 1st interval: average of [91.3, 91.7] = 91.5
    #   - 2nd interval: average of [92.1, None] = 92.1 (only one value present)
    #   - 3rd and 4th intervals: no data → None
    expected = [
        sum(GAS_MEASUREMENTS_10MIN[0:2]) / 2,  # 91.5
        GAS_MEASUREMENTS_10MIN[2],  # 92.1
        None,
        None,
    ]
    assert values == expected


@pytest.mark.parametrize(
    "requesting_user", ["test_supplier_user_4@seita.nl"], indirect=True
)
def test_get_instantaneous_sensor_data(
    client,
    setup_api_test_data: dict[str, Sensor],
    setup_roles_users: dict[str, User],
    requesting_user,
    db,
):
    """Check the /sensors/data endpoint for fetching 1 hour of data of an instantaneous sensor."""
    sensor = setup_api_test_data["some temperature sensor"]
    source: Source = get_or_create_source(
        db.session.get(User, setup_roles_users["Test Supplier User"])
    )
    assert sensor.event_resolution == timedelta(minutes=0)
    message = {
        "start": "2021-05-02T00:00:00+02:00",
        "duration": "PT1H20M",
        "horizon": "PT0H",
        "unit": "°C",
        "source": source.id,
        "resolution": "PT20M",
    }
    response = client.get(
        url_for("SensorAPI:get_data", id=sensor.id),
        query_string=message,
    )
    print("Server responded with:\n%s" % response.json)
    assert response.status_code == 200
    values = response.json["values"]
    # We expect two data point (from conftest) followed by 2 null values (which are converted to None by .json)
    # The first data point is the first of [815, 817], and the second data point is the first of [818, None].
    assert all(a == b for a, b in zip(values, [815, 818, None, None]))


@pytest.mark.parametrize(
    "requesting_user", ["test_supplier_user_4@seita.nl"], indirect=True
)
def test_get_sensor_data_filtered_by_source_account(
    client,
    setup_api_test_data: dict[str, Sensor],
    setup_roles_users: dict[str, User],
    requesting_user,
    db,
):
    """Check that GET /sensors/<id>/data can filter by the account linked to a source."""
    sensor = setup_api_test_data["some gas sensor"]
    source_user = db.session.get(User, setup_roles_users["Test Supplier User"])
    assert source_user.account_id is not None
    message = {
        "start": "2021-05-02T00:00:00+02:00",
        "duration": "PT1H20M",
        "horizon": "PT0H",
        "unit": "m³/h",
        "source-account": source_user.account_id,
        "resolution": "PT20M",
    }
    response = client.get(
        url_for("SensorAPI:get_data", id=sensor.id),
        query_string=message,
    )
    print("Server responded with:\n%s" % response.json)
    assert response.status_code == 200
    values = response.json["values"]
    # The fixture also stores data from an accountless "Other source".
    # Filtering by the user account should exclude those points.
    # GAS_MEASUREMENTS_10MIN stores 10-minute values; resampled to 20-minute resolution:
    #   - 1st interval: average of [91.3, 91.7] = 91.5
    #   - 2nd interval: average of [92.1, None] = 92.1 (only one value present)
    expected = [
        sum(GAS_MEASUREMENTS_10MIN[0:2]) / 2,  # 91.5
        GAS_MEASUREMENTS_10MIN[2],  # 92.1
        None,
        None,
    ]
    assert all(a == b for a, b in zip(values, expected))


@pytest.mark.parametrize(
    "source_type, expected_statuscode, expected_values",
    [
        (
            "user",
            200,
            [
                sum(GAS_MEASUREMENTS_10MIN[0:2]) / 2,  # 91.5
                GAS_MEASUREMENTS_10MIN[2],  # 92.1
                None,
                None,
            ],
        ),
        (
            "demo script",
            200,
            [
                GAS_MEASUREMENTS_10MIN[0],  # 91.3
                GAS_MEASUREMENTS_10MIN[2],  # 92.1
                None,
                None,
            ],
        ),
        ("scheduler", 422, [None, None, None, None]),
    ],
)
@pytest.mark.parametrize(
    "requesting_user", ["test_supplier_user_4@seita.nl"], indirect=True
)
def test_get_sensor_data_filtered_by_source_type(
    client,
    setup_api_test_data: dict[str, Sensor],
    requesting_user,
    source_type,
    expected_statuscode,
    expected_values,
):
    """Check that GET /sensors/<id>/data can filter by source type."""
    sensor = setup_api_test_data["some gas sensor"]
    message = {
        "start": "2021-05-02T00:00:00+02:00",
        "duration": "PT1H20M",
        "horizon": "PT0H",
        "unit": "m³/h",
        "source-type": source_type,
        "resolution": "PT20M",
    }
    response = client.get(
        url_for("SensorAPI:get_data", id=sensor.id),
        query_string=message,
    )
    print("Server responded with:\n%s" % response.json)
    assert response.status_code == expected_statuscode
    if expected_statuscode == 200:
        assert response.json["values"] == expected_values
    else:
        assert (
            f"No data source with source-type '{source_type}' has recorded any data on this sensor."
            in response.json["message"]["combined_sensor_data_description"][
                "source-type"
            ]
        )


@pytest.mark.parametrize(
    "requesting_user", ["test_supplier_user_4@seita.nl"], indirect=True
)
def test_get_sensor_data_rejects_empty_source_type(
    client,
    setup_api_test_data: dict[str, Sensor],
    requesting_user,
):
    """Check that GET /sensors/<id>/data rejects an empty source-type filter."""
    sensor = setup_api_test_data["some gas sensor"]
    message = {
        "start": "2021-05-02T00:00:00+02:00",
        "duration": "PT1H20M",
        "horizon": "PT0H",
        "unit": "m³/h",
        "source-type": "",
        "resolution": "PT20M",
    }
    response = client.get(
        url_for("SensorAPI:get_data", id=sensor.id),
        query_string=message,
    )
    print("Server responded with:\n%s" % response.json)
    assert response.status_code == 422
    assert (
        "Shorter than minimum length 1."
        in response.json["message"]["combined_sensor_data_description"]["source-type"][
            0
        ]
    )


@pytest.mark.parametrize(
    "requesting_user, status_code",
    [
        (None, 401),  # the case without auth: authentication will fail
        (
            "test_dummy_user_3@seita.nl",
            403,
        ),  # in this case, we successfully authenticate, but fail authorization (not member of the account in which the sensor lies)
        (
            "test_supplier_reader@seita.nl",
            403,
        ),  # same account, but read permission only
    ],
    indirect=["requesting_user"],
)
def test_post_sensor_data_bad_auth(
    client,
    setup_api_test_data,
    setup_supplier_account_reader,
    requesting_user,
    status_code,
):
    """
    Attempt to post sensor data with insufficient or missing auth.
    """
    post_data = make_sensor_data_request_for_gas_sensor()
    sensor = setup_api_test_data["some gas sensor"]
    post_data_response = client.post(
        url_for("SensorAPI:post_data", id=sensor.id),
        json=post_data,
    )
    print("Server responded with:\n%s" % post_data_response.data)
    assert post_data_response.status_code == status_code


@pytest.mark.parametrize(
    "requesting_user", ["test_supplier_user_4@seita.nl"], indirect=True
)
def test_post_sensor_data_returns_accepted_job(
    client,
    setup_api_test_data,
    requesting_user,
    monkeypatch,
):
    monkeypatch.setattr(
        "flexmeasures.api.common.utils.api_utils.Worker.all",
        _fake_ingestion_worker,
    )
    current_app.queues["ingestion"].empty()
    post_data = make_sensor_data_request_for_gas_sensor()
    sensor = setup_api_test_data["some gas sensor"]

    response = client.post(
        url_for("SensorAPI:post_data", id=sensor.id),
        json=post_data,
    )

    assert response.status_code == 202
    assert response.json["status"] == "ACCEPTED"
    assert response.json["job-url"] == url_for(
        "JobAPI:get_job_status", uuid=response.json["job"]
    )
    job = current_app.queues["ingestion"].fetch_job(response.json["job"])
    assert job.kwargs["sensor_id"] == sensor.id
    assert job.kwargs["sensor_data"] == post_data
    assert "data" not in job.kwargs
    assert [
        indexed.id
        for indexed in current_app.job_map.get(sensor.id, "ingestion", "sensor")
    ] == [job.id], "the job is indexed under its sensor, so the status page lists it"


@pytest.mark.parametrize(
    "requesting_user", ["test_supplier_user_4@seita.nl"], indirect=True
)
def test_post_sensor_data_is_accepted_when_indexing_its_job_fails(
    client,
    setup_api_test_data,
    requesting_user,
    monkeypatch,
):
    """A Redis error while indexing the queued job, after the connection check passed, only hides it from the status page."""
    monkeypatch.setattr(
        "flexmeasures.api.common.utils.api_utils.Worker.all",
        _fake_ingestion_worker,
    )

    def fail_to_index(*args, **kwargs):
        raise RedisError("The index could not be written.")

    monkeypatch.setattr(current_app.job_map.connection, "sadd", fail_to_index)
    current_app.queues["ingestion"].empty()
    sensor = setup_api_test_data["some gas sensor"]

    response = client.post(
        url_for("SensorAPI:post_data", id=sensor.id),
        json=make_sensor_data_request_for_gas_sensor(),
    )

    assert response.status_code == 202, response.json
    assert response.json["status"] == "ACCEPTED"
    assert current_app.queues["ingestion"].fetch_job(response.json["job"]) is not None


@pytest.mark.parametrize(
    "requesting_user", ["test_supplier_user_4@seita.nl"], indirect=True
)
def test_post_sensor_data_is_synchronous_for_legacy_client(
    client,
    setup_api_test_data,
    requesting_user,
    monkeypatch,
):
    monkeypatch.setattr(
        "flexmeasures.api.common.utils.api_utils.Worker.all",
        _fake_ingestion_worker,
    )
    monkeypatch.setitem(
        current_app.config,
        "FLEXMEASURES_LEGACY_JOB_RESPONSES_MAX_INCOMPATIBLE_CLIENT_VERSION",
        {"flexmeasures-client-version": "0.9.1"},
    )
    monkeypatch.setitem(
        current_app.config,
        "FLEXMEASURES_LEGACY_JOB_RESPONSES_ASSUME_THIS_CLIENT_VERSION",
        {"flexmeasures-client-version": "0.9.0"},
    )
    current_app.queues["ingestion"].empty()
    sensor = setup_api_test_data["some gas sensor"]
    post_data = make_sensor_data_request_for_gas_sensor()
    post_data["start"] = "2021-06-10T00:00:00+02:00"

    response = client.post(
        url_for("SensorAPI:post_data", id=sensor.id),
        json=post_data,
    )

    assert response.status_code == 200
    assert response.json["status"] == "PROCESSED"
    assert current_app.queues["ingestion"].count == 0


@pytest.mark.parametrize(
    "requesting_user", ["test_supplier_user_4@seita.nl"], indirect=True
)
def test_post_sensor_data_falls_back_when_redis_unavailable(
    client,
    setup_api_test_data,
    requesting_user,
    monkeypatch,
):
    def raise_connection_error(queue):
        raise RedisConnectionError("Connection refused")

    monkeypatch.setattr(
        "flexmeasures.api.common.utils.api_utils.Worker.all",
        raise_connection_error,
    )
    current_app.queues["ingestion"].empty()
    post_data = make_sensor_data_request_for_gas_sensor()
    sensor = setup_api_test_data["some gas sensor"]

    response = client.post(
        url_for("SensorAPI:post_data", id=sensor.id),
        json=post_data,
    )

    assert response.status_code == 200
    assert response.json["status"] == "PROCESSED"
    assert current_app.queues["ingestion"].count == 0


@pytest.mark.parametrize(
    "requesting_user", ["test_supplier_user_4@seita.nl"], indirect=True
)
def test_post_sensor_data_rejects_large_json(
    client,
    setup_api_test_data,
    requesting_user,
    monkeypatch,
):
    monkeypatch.setitem(
        current_app.config,
        "FLEXMEASURES_MAX_SENSOR_DATA_INGESTION_BYTES",
        1,
    )
    sensor = setup_api_test_data["some gas sensor"]

    response = client.post(
        url_for("SensorAPI:post_data", id=sensor.id),
        json=make_sensor_data_request_for_gas_sensor(),
    )

    assert response.status_code == 413
    assert response.json["status"] == "PAYLOAD_TOO_LARGE"


@pytest.mark.parametrize("limit, expected_status", [(100, 413), (1_000_000, 200)])
@pytest.mark.parametrize(
    "requesting_user", ["test_supplier_user_4@seita.nl"], indirect=True
)
def test_post_sensor_data_rejects_large_json_without_content_length(
    client,
    setup_api_test_data,
    requesting_user,
    monkeypatch,
    limit,
    expected_status,
):
    """A body sent without a Content-Length header (chunked) is held to the same limit, and processed if it is within it."""
    monkeypatch.setitem(
        current_app.config,
        "FLEXMEASURES_MAX_SENSOR_DATA_INGESTION_BYTES",
        limit,
    )
    sensor = setup_api_test_data["some gas sensor"]
    body = json.dumps(make_sensor_data_request_for_gas_sensor()).encode()
    assert 100 < len(body) < 1_000_000

    response = client.post(
        url_for("SensorAPI:post_data", id=sensor.id),
        input_stream=io.BytesIO(body),
        content_type="application/json",
        headers={
            "Transfer-Encoding": "chunked"
        },  # so the request has no content length
        # as WSGI servers that handle chunked transfer encoding (e.g. gunicorn) mark the stream
        environ_overrides={"wsgi.input_terminated": True},
    )

    assert response.status_code == expected_status, response.json
    if expected_status == 413:
        assert response.json["status"] == "PAYLOAD_TOO_LARGE"
    else:  # the body was read and parsed (earlier tests in this module may have posted the same data)
        assert response.json["status"] in (
            "PROCESSED",
            "ALREADY_RECEIVED_AND_SUCCESSFULLY_PROCESSED",
        )


@pytest.mark.parametrize(
    "requesting_user", ["test_supplier_user_4@seita.nl"], indirect=True
)
def test_any_request_body_has_a_size_limit(
    client, setup_api_test_data, requesting_user
):
    """Requests other than sensor data ingestion are held to Flask's MAX_CONTENT_LENGTH, which is set by default."""
    max_size = current_app.config["MAX_CONTENT_LENGTH"]
    assert max_size is not None
    sensor = setup_api_test_data["some gas sensor"]

    response = client.patch(
        url_for("SensorAPI:patch", id=sensor.id),
        data=b"{}",
        content_type="application/json",
        environ_overrides={"CONTENT_LENGTH": str(max_size + 1)},
    )

    assert response.status_code == 413


@pytest.mark.parametrize(
    "requesting_user", ["test_supplier_user_4@seita.nl"], indirect=True
)
def test_request_bodies_are_limited_by_the_ingestion_limit(
    client, setup_api_test_data, requesting_user
):
    """By default, one setting limits every request body: a body just above the ingestion limit gets 413 anywhere."""
    ingestion_limit = int(
        current_app.config["FLEXMEASURES_MAX_SENSOR_DATA_INGESTION_BYTES"]
    )
    assert current_app.config["MAX_CONTENT_LENGTH"] == ingestion_limit
    sensor = setup_api_test_data["some gas sensor"]

    response = client.patch(
        url_for("SensorAPI:patch", id=sensor.id),
        data=b"{}",
        content_type="application/json",
        environ_overrides={"CONTENT_LENGTH": str(ingestion_limit + 1)},
    )
    assert response.status_code == 413

    # Sensor data sent without a Content-Length (chunked) just above the limit is refused, too,
    # now that the stream itself is limited to the same size.
    response = client.post(
        url_for("SensorAPI:post_data", id=sensor.id),
        input_stream=io.BytesIO(b" " * (ingestion_limit + 1)),
        content_type="application/json",
        headers={"Transfer-Encoding": "chunked"},
        environ_overrides={"wsgi.input_terminated": True},
    )
    assert response.status_code == 413


@pytest.mark.parametrize(
    "host_settings, expected_limit",
    [
        # Raising the ingestion limit raises the limit on every request body.
        (
            {"FLEXMEASURES_MAX_SENSOR_DATA_INGESTION_BYTES": 10 * 1024 * 1024},
            10 * 1024 * 1024,
        ),
        ({"FLEXMEASURES_MAX_SENSOR_DATA_INGESTION_BYTES": None}, None),
        # A host may still set its own general limit, or none at all.
        ({"MAX_CONTENT_LENGTH": 1024}, 1024),
        ({"MAX_CONTENT_LENGTH": None}, None),
    ],
)
def test_max_content_length_follows_the_ingestion_limit(host_settings, expected_limit):
    from flask import Flask

    from flexmeasures.utils.config_defaults import ProductionConfig
    from flexmeasures.utils.config_utils import resolve_max_content_length

    app = Flask(__name__)
    app.config.from_object(ProductionConfig)
    app.config.pop(
        "MAX_CONTENT_LENGTH"
    )  # as read_config does, before reading the host's settings
    app.config.update(host_settings)
    resolve_max_content_length(app)
    assert app.config["MAX_CONTENT_LENGTH"] == expected_limit


@pytest.mark.parametrize(
    "request_field, new_value, error_field, error_text",
    [
        ("start", "2021-06-07T00:00:00", "start", "Not a valid aware datetime"),
        (
            "duration",
            "PT25M",
            "_schema",
            # PT25M / 6 values = 4m10s
            "Resolution of 0:04:10 is incompatible",
        ),
        ("unit", "m", "_schema", "Required unit"),
        ("type", "GetSensorDataRequest", "type", "Must be one of"),
        # Beyond pandas' Timestamp.max, so saving it would crash
        ("prior", "2999-01-01T00:00:00+00:00", "prior", "can be stored"),
    ],
)
@pytest.mark.parametrize(
    "requesting_user",
    [
        "test_supplier_user_4@seita.nl",  # this guy is allowed to post sensorData
    ],
    indirect=True,
)
def test_post_invalid_sensor_data(
    client,
    setup_api_test_data,
    request_field,
    new_value,
    error_field,
    error_text,
    requesting_user,
    monkeypatch,
):
    monkeypatch.setattr(
        "flexmeasures.api.common.utils.api_utils.Worker.all",
        _fake_ingestion_worker,
    )
    current_app.queues["ingestion"].empty()
    post_data = make_sensor_data_request_for_gas_sensor()
    sensor = setup_api_test_data["some gas sensor"]
    post_data[request_field] = new_value

    response = client.post(
        url_for("SensorAPI:post_data", id=sensor.id),
        json=post_data,
    )
    print(response.json)
    assert response.status_code == 422
    assert (
        error_text
        in response.json["message"]["combined_sensor_data_description"][error_field][0]
    )
    assert current_app.queues["ingestion"].count == 0


@pytest.mark.parametrize(
    "values, error_text",
    [
        ([], "Send at least one value."),
        (None, "Missing data for required field."),  # values left out
    ],
)
@pytest.mark.parametrize(
    "requesting_user", ["test_supplier_user_4@seita.nl"], indirect=True
)
def test_post_sensor_data_refuses_empty_values(
    client,
    setup_api_test_data,
    requesting_user,
    monkeypatch,
    values,
    error_text,
):
    """An empty or missing list of values, as a client may send for a period without new data, is refused with a 422 (not a 500)."""
    monkeypatch.setattr(
        "flexmeasures.api.common.utils.api_utils.Worker.all",
        _fake_ingestion_worker,
    )
    current_app.queues["ingestion"].empty()
    post_data = make_sensor_data_request_for_gas_sensor()
    if values is None:
        del post_data["values"]
    else:
        post_data["values"] = values
    sensor = setup_api_test_data["some gas sensor"]

    response = client.post(
        url_for("SensorAPI:post_data", id=sensor.id),
        json=post_data,
    )

    assert response.status_code == 422
    assert response.json["message"]["combined_sensor_data_description"]["values"] == [
        error_text
    ]
    assert current_app.queues["ingestion"].count == 0


@pytest.mark.parametrize(
    "body, sent",
    [
        ([1, 2], "an array"),
        ([], "an array"),
        ("values", "a single value"),
        (3.7, "a single value"),
    ],
)
@pytest.mark.parametrize(
    "requesting_user", ["test_supplier_user_4@seita.nl"], indirect=True
)
def test_post_sensor_data_refuses_a_body_that_is_not_an_object(
    client,
    setup_api_test_data,
    requesting_user,
    body,
    sent,
):
    """A JSON body other than an object is refused with a 422 that names the fields to send (not a 500)."""
    sensor = setup_api_test_data["some gas sensor"]

    response = client.post(
        url_for("SensorAPI:post_data", id=sensor.id),
        json=body,
    )

    assert response.status_code == 422
    assert response.json["message"]["combined_sensor_data_description"] == [
        f"Send the request body as a JSON object, rather than {sent}, with the fields start, duration, unit, values."
    ]


@pytest.mark.parametrize(
    "requesting_user", ["test_supplier_user_4@seita.nl"], indirect=True
)
def test_post_sensor_data_rejects_unknown_sensor_before_queueing(
    client,
    setup_roles_users,
    requesting_user,
    monkeypatch,
):
    monkeypatch.setattr(
        "flexmeasures.api.common.utils.api_utils.Worker.all",
        _fake_ingestion_worker,
    )
    current_app.queues["ingestion"].empty()

    response = client.post(
        url_for("SensorAPI:post_data", id=999999),
        json=make_sensor_data_request_for_gas_sensor(),
    )

    assert response.status_code == 404
    assert current_app.queues["ingestion"].count == 0


@pytest.mark.parametrize(
    "requesting_user", ["test_supplier_user_4@seita.nl"], indirect=True
)
@pytest.mark.parametrize(
    "offclock_start, precise_start, precise_end, values, expected_values",
    [
        (
            "2021-06-08T00:00:40+02:00",
            "2021-06-08T00:00:00+02:00",
            "2021-06-08T01:00:00+02:00",
            [-11.28] * 6,
            [-11.28] * 6,
        ),
        (
            "2021-06-09T00:04:40+02:00",  # floor rather than ceil to 5-min
            "2021-06-09T00:00:00+02:00",
            "2021-06-09T01:00:00+02:00",
            [100, 200, 300, 400, 500, 600, 700, 800, 900, 1000, 1100, 1200],
            [150, 350, 550, 750, 950, 1150],
        ),
    ],
)
def test_post_non_instantaneous_sensor_data_floor(
    client,
    setup_api_test_data,
    requesting_user,
    offclock_start,
    precise_start,
    precise_end,
    values,
    expected_values,
):
    post_data = make_sensor_data_request_for_gas_sensor(
        num_values=len(values), unit="m³/h"
    )
    post_data["start"] = offclock_start
    post_data["values"] = values
    sensor = setup_api_test_data["some gas sensor"]

    assert (
        len(sensor.search_beliefs(precise_start, precise_end)) == 0
    ), "No beliefs were expected before we post our test data."

    response = client.post(
        url_for("SensorAPI:post_data", id=sensor.id),
        json=post_data,
    )

    assert response.status_code == 200

    new_data = sensor.search_beliefs(precise_start, precise_end).reset_index()
    assert len(new_data) == 6
    assert list(new_data["event_start"]) == [
        pd.Timestamp(precise_start),
        pd.Timestamp(precise_start) + pd.Timedelta(minutes=10),
        pd.Timestamp(precise_start) + pd.Timedelta(minutes=20),
        pd.Timestamp(precise_start) + pd.Timedelta(minutes=30),
        pd.Timestamp(precise_start) + pd.Timedelta(minutes=40),
        pd.Timestamp(precise_start) + pd.Timedelta(minutes=50),
    ]
    assert new_data["event_value"].to_list() == expected_values


@pytest.mark.parametrize(
    "requesting_user", ["test_supplier_user_4@seita.nl"], indirect=True
)
def test_post_non_instantaneous_sensor_data_with_zero_duration_single_value(
    client, setup_api_test_data, requesting_user
):
    post_data = make_sensor_data_request_for_gas_sensor(
        num_values=1,
        duration="PT0M",
        unit="m³/h",
    )
    sensor = setup_api_test_data["some gas sensor"]

    response = client.post(
        url_for("SensorAPI:post_data", id=sensor.id),
        json=post_data,
    )

    assert response.status_code == 422
    assert (
        "Cannot infer a non-zero resolution from one value over zero duration"
        in response.json["message"]["combined_sensor_data_description"]["_schema"][0]
    )


@pytest.mark.parametrize(
    "requesting_user", ["test_supplier_user_4@seita.nl"], indirect=True
)
def test_post_sensor_data_twice(client, setup_api_test_data, requesting_user, db):
    sensor = setup_api_test_data["some gas sensor"]
    post_data = make_sensor_data_request_for_gas_sensor()

    @event.listens_for(Engine, "handle_error")
    def receive_handle_error(exception_context):
        """
        Check that the error that we are getting is of type IntegrityError.
        """
        error_info = exception_context.sqlalchemy_exception

        # If the assert failed, we would get a 500 status code
        assert error_info.__class__.__name__ == "IntegrityError"

    try:
        # Check that 1st time posting the data succeeds
        response = client.post(
            url_for("SensorAPI:post_data", id=sensor.id),
            json=post_data,
        )
        print(response.json)
        assert response.status_code == 200

        # Check that 2nd time posting the same data succeeds informatively
        response = client.post(
            url_for("SensorAPI:post_data", id=sensor.id),
            json=post_data,
        )
        print(response.json)
        assert response.status_code == 200
        assert "data has already been received" in response.json["message"]

        # Check that replacing data fails informatively
        post_data["values"][0] = 100
        response = client.post(
            url_for("SensorAPI:post_data", id=sensor.id),
            json=post_data,
        )
        print(response.json)
        assert response.status_code == 403
        assert "data represents a replacement" in response.json["message"]

        # at this point, the transaction has failed and needs to be rolled back.
        db.session.rollback()
    finally:
        # Without this, the listener would outlive the test and assert on every later database error in the process.
        event.remove(Engine, "handle_error", receive_handle_error)


@pytest.mark.parametrize(
    "num_values, status_code, message, saved_rows",
    [
        (1, 200, "Request has been processed.", 1),
        (
            2,
            422,
            "Cannot save multiple instantaneous values that overlap. That is, two values spanning the same moment (a zero duration). Try sending a single value or definining a non-zero duration.",
            0,
        ),
    ],
)
@pytest.mark.parametrize(
    "requesting_user", ["test_supplier_user_4@seita.nl"], indirect=True
)
def test_post_sensor_instantaneous_data(
    client,
    setup_api_test_data,
    num_values,
    status_code,
    message,
    saved_rows,
    requesting_user,
):
    post_data = make_sensor_data_request_for_gas_sensor(
        num_values=num_values,
        unit="°C",
        duration="PT0H",
    )
    sensor = setup_api_test_data["empty temperature sensor"]
    rows = len(sensor.search_beliefs())

    # Check that 1st time posting the data succeeds
    response = client.post(
        url_for("SensorAPI:post_data", id=sensor.id),
        json=post_data,
    )

    assert response.status_code == status_code
    if status_code == 422:
        assert (
            response.json["message"]["combined_sensor_data_description"]["_schema"][0]
            == message
        )
    else:
        assert response.json["message"] == message

    assert len(sensor.search_beliefs()) - rows == saved_rows
