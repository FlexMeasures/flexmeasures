from __future__ import annotations

from datetime import timedelta
import pytest
import math
import io
import json
import pandas as pd
from timely_beliefs import NominalDuration

from flask import current_app, url_for
from sqlalchemy import select, func

from flexmeasures.data.models.time_series import TimedBelief
from flexmeasures import Sensor
from flexmeasures.api.tests.utils import get_auth_token
from flexmeasures.api.v3_0.tests.utils import (
    get_sensor_post_data,
    check_audit_log_event,
)
from flexmeasures.data.schemas.sensors import SensorSchema
from flexmeasures.data.models.generic_assets import GenericAsset
from flexmeasures.tests.utils import QueryCounter
from flexmeasures.utils.time_utils import server_now
from flexmeasures.utils.unit_utils import is_valid_unit, unit_fits

sensor_schema = SensorSchema()


@pytest.mark.parametrize(
    "requesting_user, search_by, search_value, exp_sensor_name, exp_num_results, include_consultancy_clients, use_pagination, expected_status_code, filter_account_id, filter_asset_id, asset_id_of_first_sensor_result",
    [
        (
            "test_supplier_user_4@seita.nl",
            "unit",
            "°C",
            "some temperature sensor",
            2,
            True,
            False,
            200,
            None,
            5,
            None,
        ),
        (
            "test_prosumer_user@seita.nl",
            None,
            None,
            "power",
            6,
            False,
            False,
            200,
            None,
            7,
            8,  # We test that the endpoint returns the sensor on a battery asset (ID: 8) while we filter for the building asset (ID: 7) that includes it
        ),
        (
            "test_supplier_user_4@seita.nl",
            "unit",
            "m³/h",
            "some gas sensor",
            1,
            True,
            False,
            200,
            None,
            5,
            None,
        ),
        (
            "test_supplier_user_4@seita.nl",
            None,
            None,
            None,
            None,
            None,
            None,
            422,  # Error expected due to both asset_id and account_id being provided
            1,
            5,
            None,
        ),
        (
            "test_dummy_account_admin@seita.nl",
            None,
            None,
            None,
            None,
            None,
            None,
            403,  # Error expected as the user lacks access to the specified asset
            None,
            5,
            None,
        ),
        (
            "test_supplier_user_4@seita.nl",
            None,
            None,
            None,
            None,
            None,
            None,
            403,  # Error expected as the user lacks access to the specified account
            1,
            None,
            None,
        ),
        (
            "test_supplier_user_4@seita.nl",
            None,
            None,
            "some temperature sensor",
            3,
            True,
            True,
            200,
            None,
            5,
            None,
        ),
        (
            "test_supplier_user_4@seita.nl",
            "filter",
            "'some temperature sensor'",
            "some temperature sensor",
            1,
            False,
            False,
            200,
            None,
            5,
            None,
        ),
    ],
    indirect=["requesting_user"],
)
def test_fetch_sensors(
    client,
    setup_api_test_data,
    add_battery_assets,
    requesting_user,
    search_by,
    search_value,
    exp_sensor_name,
    exp_num_results,
    include_consultancy_clients,
    use_pagination,
    expected_status_code,
    filter_account_id,
    filter_asset_id,
    asset_id_of_first_sensor_result,
):
    """
    Retrieve all sensors.

    Our user here is admin, so is allowed to see all sensors.
    Pagination is tested only in passing, we should test filtering and page > 1

    The `filter_asset_id` specifies the asset_id to filter for.

    The `asset_id_of_first_sensor_result` specifies the asset_id of the first sensor
    in the result list. This sensors is expected to be from a child asset of the asset
    specified in `filter_asset_id`.

    The `filter_account_id` specifies the account_id to filter for.

    `check_errors` is used to test the error handling of the endpoint.
    """
    query = {search_by: search_value}

    if use_pagination:
        query["page"] = 1

    if search_by == "unit":
        query["unit"] = search_value
    elif search_by == "filter":
        query["filter"] = search_value

    if include_consultancy_clients:
        query["include_consultancy_clients"] = True

    if filter_account_id:
        query["account_id"] = filter_account_id

    if filter_asset_id:
        query["asset_id"] = filter_asset_id

    response = client.get(
        url_for("SensorAPI:index"),
        query_string=query,
    )

    print("Server responded with:\n%s" % response.json)

    assert response.status_code == expected_status_code
    if expected_status_code == 200:
        if use_pagination:
            assert isinstance(response.json["data"][0], dict)
            assert is_valid_unit(response.json["data"][0]["unit"])
            assert response.json["num-records"] == exp_num_results, (
                f"If this line fails, a conftest may have added another sensor "
                f"accessible to {requesting_user}. Update the exp_num_results in the test parameters accordingly."
            )
            assert response.json["filtered-records"] == exp_num_results
        else:
            assert isinstance(response.json, list)
            assert is_valid_unit(response.json[0]["unit"])
            assert response.json[0]["name"] == exp_sensor_name
            assert len(response.json) == exp_num_results, (
                f"If this line fails, a conftest may have added another sensor "
                f"accessible to {requesting_user}. Update the exp_num_results in the test parameters accordingly."
            )

            if asset_id_of_first_sensor_result is not None:
                assert (
                    response.json[0]["generic_asset_id"]
                    == asset_id_of_first_sensor_result
                )
            elif filter_asset_id:
                assert response.json[0]["generic_asset_id"] == filter_asset_id

            if search_by == "unit":
                assert response.json[0]["unit"] == search_value


@pytest.mark.parametrize(
    "requesting_user, unit_filter",
    [
        ("test_prosumer_user@seita.nl", {"compatible-unit": "kW"}),
        ("test_prosumer_user@seita.nl", {"unit-dimension": "energy price"}),
        ("test_supplier_user_4@seita.nl", {"unit-dimension": "temperature"}),
    ],
    indirect=["requesting_user"],
)
def test_fetch_sensors_in_a_fitting_unit(
    client, setup_api_test_data, add_battery_assets, requesting_user, unit_filter
):
    """Narrowing the sensors to a compatible unit or a unit dimension returns exactly the sensors whose unit fits, from those listed without it."""
    all_sensors = client.get(url_for("SensorAPI:index")).json
    response = client.get(url_for("SensorAPI:index"), query_string=unit_filter)
    assert response.status_code == 200, response.json

    expected = [
        sensor["id"]
        for sensor in all_sensors
        if unit_fits(
            sensor["unit"],
            compatible_unit=unit_filter.get("compatible-unit"),
            dimension=unit_filter.get("unit-dimension"),
        )
    ]
    assert [sensor["id"] for sensor in response.json] == expected
    assert (
        0 < len(expected) < len(all_sensors)
    ), "the filter is meant to leave some sensors out, and keep others"


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_fetch_sensors_refuses_an_unknown_compatible_unit(
    client, setup_api_test_data, requesting_user
):
    response = client.get(
        url_for("SensorAPI:index"), query_string={"compatible-unit": "not a unit"}
    )
    assert response.status_code == 422, response.json


@pytest.mark.parametrize(
    "requesting_user", ["test_supplier_user_4@seita.nl"], indirect=True
)
def test_fetch_one_sensor(
    client, setup_api_test_data: dict[str, Sensor], requesting_user, db
):
    sensor_id = 1
    response = client.get(
        url_for("SensorAPI:fetch_one", id=sensor_id),
    )
    print("Server responded with:\n%s" % response.json)
    assert response.status_code == 200
    assert response.json["name"] == "some gas sensor"
    assert response.json["unit"] == "m³/h"
    assert response.json["timezone"] == "UTC"
    assert response.json["event_resolution"] == "PT10M"
    asset = db.session.get(GenericAsset, response.json["generic_asset_id"])
    assert asset.name == "incineration line"


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_fetch_one_sensor_which_is_gone(
    client, setup_api_test_data: dict[str, Sensor], requesting_user
):
    """A sensor which does not exist is not found, rather than a request the client got wrong.

    A configuration can still refer to a sensor which was deleted, and the UI looks such a reference up,
    so it has to be able to tell a sensor which is gone apart from a request that failed for another reason.
    """
    response = client.get(url_for("SensorAPI:fetch_one", id=10**6))
    assert response.status_code == 404
    assert "No sensor found with ID 1000000." in response.json["message"]

    # An id which is no id at all is still a request the client got wrong.
    response = client.get(url_for("SensorAPI:fetch_one", id="not-an-id"))
    assert response.status_code == 422


@pytest.mark.parametrize(
    "requesting_user, status_code",
    [(None, 401), ("test_prosumer_user_2@seita.nl", 403)],
    indirect=["requesting_user"],
)
def test_fetch_one_sensor_no_auth(
    client, setup_api_test_data: dict[str, Sensor], requesting_user, status_code
):
    """Test 1: Sensor with id 1 is not in the test_prosumer_user_2@seita.nl's account.
    The Supplier Account as can be seen in flexmeasures/api/v3_0/tests/conftest.py
    Test 2: There is no authentication int the headers"""
    sensor_id = 1

    response = client.get(url_for("SensorAPI:fetch_one", id=sensor_id))
    assert response.status_code == status_code
    if status_code == 403:
        assert (
            response.json["message"]
            == "You cannot be authorized for this content or functionality."
        )
        assert response.json["status"] == "INVALID_SENDER"
    elif status_code == 401:
        assert (
            response.json["message"]
            == "You could not be properly authenticated for this content or functionality."
        )
        assert response.json["status"] == "UNAUTHORIZED"
    else:
        raise NotImplementedError(f"Test did not expect status code {status_code}")


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_post_a_sensor(client, setup_api_test_data, requesting_user, db):
    post_data = get_sensor_post_data()
    response = client.post(
        url_for("SensorAPI:post"),
        json=post_data,
    )
    print("Server responded with:\n%s" % response.json)
    assert response.status_code == 201
    assert response.json["name"] == "power"
    assert response.json["event_resolution"] == "PT1H"
    assert response.json["generic_asset_id"] == post_data["generic_asset_id"]

    sensor: Sensor = db.session.execute(
        select(Sensor).filter_by(name="power", unit="kWh")
    ).scalar_one_or_none()

    assert sensor is not None
    assert sensor.unit == "kWh"
    assert sensor.generic_asset.flex_model["power-capacity"] == "7.4 kW"

    check_audit_log_event(
        db=db,
        event=f"Created sensor '{sensor.name}': {sensor.id}",
        user=requesting_user,
        asset=sensor.generic_asset,
    )


@pytest.mark.parametrize(
    "event_resolution, expected",
    [
        ("P1D", NominalDuration(days=1)),
        ("PT24H", timedelta(hours=24)),
        ("P1W", NominalDuration(days=7)),
        ("P1M", NominalDuration(months=1)),
        ("P1Y", NominalDuration(months=12)),
        ("PT0M", timedelta(0)),
    ],
)
@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_post_a_sensor_keeps_its_resolution(
    client, setup_api_test_data, requesting_user, db, event_resolution, expected
):
    """A calendar day is not stored, nor shown, as 24 hours, or the other way around."""
    post_data = get_sensor_post_data()
    post_data["name"] = f"energy per {event_resolution}"
    post_data["event_resolution"] = event_resolution
    del post_data["attributes"]
    response = client.post(url_for("SensorAPI:post"), json=post_data)
    print("Server responded with:\n%s" % response.json)
    assert response.status_code == 201
    sensor_id = response.json["id"]
    db.session.expire_all()  # load it from the database again
    sensor = db.session.get(Sensor, sensor_id)
    assert sensor.event_resolution == expected
    response = client.get(url_for("SensorAPI:fetch_one", id=sensor_id))
    shown = {"P1W": "P7D", "PT0M": "P0D"}.get(event_resolution, event_resolution)
    assert response.json["event_resolution"] == shown


@pytest.mark.parametrize(
    "event_resolution, message",
    [
        ("-PT1H", "negative resolution"),
        ("P0.5D", "whole, positive number of days"),
        ("P1DT12H", "either calendar units (such as P1D) or time (such as PT36H)"),
        ("PT30S", "multiples of 1 minute"),
        ("1 day", "Cannot parse"),
    ],
)
@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_post_a_sensor_with_unusable_resolution(
    client, setup_api_test_data, requesting_user, event_resolution, message
):
    post_data = get_sensor_post_data()
    post_data["name"] = "unusable"
    post_data["event_resolution"] = event_resolution
    response = client.post(url_for("SensorAPI:post"), json=post_data)
    assert response.status_code == 422
    assert message in response.json["message"]["json"]["event_resolution"][0]


@pytest.mark.parametrize(
    "sensor_name",
    [
        "some gas sensor",  # 10-min resolution
        "some temperature sensor",  # instantaneous resolution
    ],
)
@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_upload_csv_file(client, db, setup_api_test_data, sensor_name, requesting_user):
    auth_token = get_auth_token(client, "test_admin_user@seita.nl", "testtest")
    csv_content = """event_start,event_value
2022-12-16T05:11:00Z,4
2022-12-16T06:11:00Z,2
2022-12-16T07:11:00Z,6
"""
    sensor = setup_api_test_data[sensor_name]
    file = (io.BytesIO(csv_content.encode("utf-8")), "test.csv")

    # Match what the schema expects
    data = {"uploaded-files": file}

    response = client.post(
        url_for("SensorAPI:upload_data", id=sensor.id),
        data=data,
        content_type="multipart/form-data",
        headers={"Authorization": auth_token},
    )
    print("Server responded with:\n%s" % response.json)
    assert response.status_code == 200 or response.status_code == 400

    check_audit_log_event(
        db=db,
        event=f"Data from test.csv uploaded to sensor '{sensor.name}': {sensor.id}",
        user=requesting_user,
        asset=sensor.generic_asset,
    )


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_upload_csv_file_returns_accepted_job(
    client, setup_api_test_data, requesting_user, monkeypatch
):
    monkeypatch.setattr(
        "flexmeasures.api.common.utils.api_utils.Worker.all",
        lambda queue: [object()],
    )
    current_app.queues["ingestion"].empty()
    auth_token = get_auth_token(client, "test_admin_user@seita.nl", "testtest")
    csv_content = """event_start,event_value
2022-12-16T05:11:00Z,4
"""
    sensor = setup_api_test_data["some gas sensor"]
    file = (io.BytesIO(csv_content.encode("utf-8")), "test.csv")

    response = client.post(
        url_for("SensorAPI:upload_data", id=sensor.id),
        data={"uploaded-files": file},
        content_type="multipart/form-data",
        headers={"Authorization": auth_token},
    )

    assert response.status_code == 202
    assert response.json["status"] == "ACCEPTED"
    assert response.json["job-url"] == url_for(
        "JobAPI:get_job_status", uuid=response.json["job"]
    )
    job = current_app.queues["ingestion"].fetch_job(response.json["job"])
    assert job.kwargs["sensor_id"] == sensor.id
    assert job.kwargs["uploaded_files"][0]["filename"] == "test.csv"
    assert job.kwargs["uploaded_files"][0]["content"] == csv_content.encode("utf-8")
    assert "data" not in job.kwargs


@pytest.mark.parametrize(
    "form_data, expected_belief_time",
    [
        ({}, None),  # the time of upload
        (
            {"prior": "2022-12-15T12:00:00+01:00"},
            "2022-12-15T12:00:00+01:00",
        ),
        # A prior in the future is accepted, as on POST /sensors/<id>/data
        (
            {"prior": "2099-01-01T00:00:00+00:00"},
            "2099-01-01T00:00:00+00:00",
        ),
    ],
)
@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_upload_csv_file_job_carries_prior(
    client,
    setup_api_test_data,
    requesting_user,
    monkeypatch,
    form_data,
    expected_belief_time,
):
    """A queued upload is believed at the time of the request, not at the time the job runs."""
    monkeypatch.setattr(
        "flexmeasures.api.common.utils.api_utils.Worker.all",
        lambda queue: [object()],
    )
    current_app.queues["ingestion"].empty()
    sensor = setup_api_test_data["some gas sensor"]
    file = (
        io.BytesIO(b"event_start,event_value\n2022-12-16T05:11:00Z,4\n"),
        "test.csv",
    )

    before_request = server_now()
    response = client.post(
        url_for("SensorAPI:upload_data", id=sensor.id),
        data={"uploaded-files": file, **form_data},
        content_type="multipart/form-data",
    )
    assert response.status_code == 202

    job = current_app.queues["ingestion"].fetch_job(response.json["job"])
    belief_time = pd.Timestamp(job.kwargs["upload_data"]["prior"])
    if expected_belief_time is None:
        assert before_request <= belief_time <= server_now()
    else:
        assert belief_time == pd.Timestamp(expected_belief_time)


@pytest.mark.parametrize(
    "form_data, expected_message",
    [
        (
            {
                "prior": "2022-12-15T12:00:00+01:00",
                "belief-time-measured-instantly": "on",
            },
            "cannot be combined",
        ),
        ({"prior": "2022-12-15T12:00:00"}, "Not a valid aware datetime"),
        # Beyond pandas' Timestamp bounds, so saving it would crash
        ({"prior": "2999-01-01T00:00:00+00:00"}, "can be stored"),
        ({"prior": "1600-01-01T00:00:00+00:00"}, "can be stored"),
    ],
)
@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_upload_csv_file_rejects_invalid_prior(
    client, setup_api_test_data, requesting_user, form_data, expected_message
):
    sensor = setup_api_test_data["some gas sensor"]
    file = (
        io.BytesIO(b"event_start,event_value\n2022-12-16T05:11:00Z,4\n"),
        "test.csv",
    )

    response = client.post(
        url_for("SensorAPI:upload_data", id=sensor.id),
        data={"uploaded-files": file, **form_data},
        content_type="multipart/form-data",
    )
    assert response.status_code == 422
    assert expected_message in str(response.json["message"])


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_upload_csv_file_is_synchronous_for_legacy_client(
    client, setup_api_test_data, requesting_user, monkeypatch
):
    monkeypatch.setattr(
        "flexmeasures.api.common.utils.api_utils.Worker.all",
        lambda queue: [object()],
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
    auth_token = get_auth_token(client, "test_admin_user@seita.nl", "testtest")
    csv_content = """event_start,event_value
2024-12-16T05:11:00Z,4
"""
    sensor = setup_api_test_data["empty temperature sensor"]
    file = (io.BytesIO(csv_content.encode("utf-8")), "test.csv")

    response = client.post(
        url_for("SensorAPI:upload_data", id=sensor.id),
        data={"uploaded-files": file},
        content_type="multipart/form-data",
        headers={"Authorization": auth_token},
    )

    assert response.status_code == 200
    assert response.json["status"] == "PROCESSED"
    assert current_app.queues["ingestion"].count == 0


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_upload_csv_file_rejects_large_upload(
    client, setup_api_test_data, requesting_user, monkeypatch
):
    monkeypatch.setitem(
        current_app.config,
        "FLEXMEASURES_MAX_SENSOR_DATA_INGESTION_BYTES",
        1,
    )
    auth_token = get_auth_token(client, "test_admin_user@seita.nl", "testtest")
    sensor = setup_api_test_data["some gas sensor"]
    file = (
        io.BytesIO(b"event_start,event_value\n2022-12-16T05:11:00Z,4\n"),
        "test.csv",
    )

    response = client.post(
        url_for("SensorAPI:upload_data", id=sensor.id),
        data={"uploaded-files": file},
        content_type="multipart/form-data",
        headers={"Authorization": auth_token},
    )

    assert response.status_code == 413
    assert response.json["status"] == "PAYLOAD_TOO_LARGE"


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_upload_csv_file_measured_instantly_with_resampling(
    client, db, setup_api_test_data, requesting_user
):
    """Regression test: uploading data with belief-time-measured-instantly=on and resampling
    needed should complete with a 200 status and not trigger the O(N²) slow path in
    resample_events that previously caused server hangs and OOM crashes.

    The "some gas sensor" has 10-minute resolution. We upload 5-minute data, triggering
    downsampling. With belief_time_measured_instantly=True, each event gets a unique belief_time
    which previously caused the slow track in resample_events with O(N²) memory usage.
    """
    auth_token = get_auth_token(client, "test_admin_user@seita.nl", "testtest")
    # 5-minute resolution data -> needs downsampling to sensor's 10-minute resolution
    csv_content = """event_start,event_value
2022-12-16T05:00:00Z,10
2022-12-16T05:05:00Z,20
2022-12-16T05:10:00Z,30
2022-12-16T05:15:00Z,40
2022-12-16T05:20:00Z,50
2022-12-16T05:25:00Z,60
"""
    sensor = setup_api_test_data["some gas sensor"]
    file = (io.BytesIO(csv_content.encode("utf-8")), "test.csv")

    data = {
        "uploaded-files": file,
        "belief-time-measured-instantly": "on",
    }

    response = client.post(
        url_for("SensorAPI:upload_data", id=sensor.id),
        data=data,
        content_type="multipart/form-data",
        headers={"Authorization": auth_token},
    )
    assert response.status_code == 200


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_upload_excel_file(client, setup_api_test_data, requesting_user):
    import openpyxl

    auth_token = get_auth_token(client, "test_admin_user@seita.nl", "testtest")
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["event_start", "event_value"])
    ws.append(["2022-12-16T08:11:00Z", 3])
    ws.append(["2022-12-16T09:11:00Z", 8])
    ws.append(["2022-12-16T10:11:00Z", 4])
    file_stream = io.BytesIO()
    wb.save(file_stream)
    file_stream.seek(0)

    data = {"uploaded-files": (file_stream, "test.xlsx")}

    response = client.post(
        url_for("SensorAPI:upload_data", id=1),
        data=data,
        content_type="multipart/form-data",
        headers={"Authorization": auth_token},
    )
    print("Server responded with:\n%s" % response.json)
    assert response.status_code == 200 or response.status_code == 400


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_verify_data_exists_for_sensor(
    client, setup_api_test_data, requesting_user, db
):
    sensors = (
        db.session.execute(select(TimedBelief).filter_by(sensor_id=1)).scalars().all()
    )
    assert len(sensors) > 6


@pytest.mark.parametrize(
    "requesting_user", ["test_supplier_user_4@seita.nl"], indirect=True
)
def test_post_sensor_to_asset_from_unrelated_account(
    client, setup_api_test_data, requesting_user
):
    """Tries to add sensor to account the user doesn't have access to"""
    post_data = get_sensor_post_data()
    response = client.post(
        url_for("SensorAPI:post"),
        json=post_data,
    )
    print("Server responded with:\n%s" % response.json)
    assert response.status_code == 403
    assert (
        response.json["message"]
        == "You cannot be authorized for this content or functionality."
    )
    assert response.json["status"] == "INVALID_SENDER"


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_patch_sensor(client, setup_api_test_data, requesting_user, db):
    sensor = db.session.execute(
        select(Sensor).filter_by(name="some gas sensor")
    ).scalar_one_or_none()
    response = client.patch(
        url_for("SensorAPI:patch", id=sensor.id),
        json={
            "name": "Changed name",
            "attributes": '{"test_attribute": "test_attribute_value"}',
        },
    )
    assert response.json["name"] == "Changed name"
    new_sensor = db.session.execute(
        select(Sensor).filter_by(name="Changed name")
    ).scalar_one_or_none()
    assert new_sensor.name == "Changed name"
    assert (
        db.session.execute(
            select(Sensor).filter_by(name="some gas sensor")
        ).scalar_one_or_none()
        is None
    )
    assert new_sensor.attributes["test_attribute"] == "test_attribute_value"

    check_audit_log_event(
        db=db,
        event=f"Updated sensor 'some gas sensor': {sensor.id}. Updated fields: Field name: name, Old value: some gas sensor, New value: Changed name",
        user=requesting_user,
        asset=sensor.generic_asset,
    )
    check_audit_log_event(
        db=db,
        event=f"Updated sensor 'some gas sensor': {sensor.id}. Updated attributes.test_attribute, From: None, To: test_attribute_value",
        user=requesting_user,
        asset=sensor.generic_asset,
    )


@pytest.mark.parametrize(
    "attribute, value",
    [
        ("generic_asset_id", 8),
        ("entity_address", "ea1.2025-01.io.flexmeasures:fm1.1"),
        ("id", 7),
    ],
)
@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_patch_sensor_for_excluded_attribute(
    client, setup_api_test_data, attribute, value, requesting_user, db
):
    """Test to change the generic_asset_id that should not be allowed.
    The generic_asset_id is excluded in the partial_sensor_schema"""
    sensor = db.session.execute(
        select(Sensor).filter_by(name="some temperature sensor")
    ).scalar_one_or_none()
    response = client.patch(
        url_for("SensorAPI:patch", id=sensor.id),
        json={
            attribute: value,
        },
    )

    print(response.json)
    assert response.status_code == 422
    assert response.json["status"] == "UNPROCESSABLE_ENTITY"
    assert response.json["message"]["json"][attribute] == ["Unknown field."]


@pytest.mark.parametrize(
    "requesting_user", ["test_supplier_user_4@seita.nl"], indirect=True
)
def test_patch_sensor_non_admin(client, setup_api_test_data, requesting_user, db):
    """Try to change the name of a sensor with a non admin account"""

    sensor = db.session.execute(
        select(Sensor).filter_by(name="some temperature sensor")
    ).scalar_one_or_none()
    response = client.patch(
        url_for("SensorAPI:patch", id=sensor.id),
        json={
            "name": "try to change the name",
        },
    )

    assert response.status_code == 403
    assert response.json["status"] == "INVALID_SENDER"


@pytest.mark.parametrize(
    "requesting_user", ["test_supplier_user_4@seita.nl"], indirect=True
)
def test_sensor_status_field_aliases(client, setup_api_test_data, requesting_user):
    """Both field spellings are returned, with identical values."""
    sensor = setup_api_test_data["some gas sensor"]
    response = client.get(url_for("SensorAPI:get_status", id=sensor.id))
    assert response.status_code == 200

    rows = response.json["sensors_data"]
    assert len(rows) >= 1

    for row in rows:
        for legacy in ("staleness_since", "source_type", "asset_id", "asset_name"):
            assert row[legacy.replace("_", "-")] == row[legacy]
        assert row["asset-id"] == sensor.generic_asset_id
        assert row["asset-name"] == sensor.generic_asset.name


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_delete_a_sensor_data(client, setup_api_test_data, requesting_user, db):
    existing_sensor = setup_api_test_data["some temperature sensor"]
    existing_sensor_id = existing_sensor.id
    sensor_data = db.session.scalars(
        select(TimedBelief).filter(TimedBelief.sensor_id == existing_sensor_id)
    ).all()

    # Check if sensor data has event value as float
    assert isinstance(sensor_data[0].event_value, float)

    # Check if sensor data exists before deletion
    assert (
        db.session.scalars(
            select(TimedBelief).filter(TimedBelief.sensor_id == existing_sensor_id)
        ).all()
        != []
    )

    # Delete sensor data
    delete_data_response = client.delete(
        url_for("SensorAPI:delete_data", id=existing_sensor_id),
    )
    assert delete_data_response.status_code == 204

    deleted_sensor = db.session.get(Sensor, existing_sensor_id)

    # Make sure sensor is not deleted
    assert deleted_sensor is not None

    # Make sure sensor data is deleted
    assert (
        db.session.scalars(
            select(TimedBelief).filter(TimedBelief.sensor_id == existing_sensor_id)
        ).all()
        == []
    )

    check_audit_log_event(
        db=db,
        event=f"Deleted data for sensor '{existing_sensor.name}': {existing_sensor.id}",
        user=requesting_user,
        asset=existing_sensor.generic_asset,
    )


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_delete_a_sensor(client, setup_api_test_data, requesting_user, db):
    existing_sensor = setup_api_test_data["some temperature sensor"]
    existing_sensor_id = existing_sensor.id
    sensor_count = db.session.scalar(select(func.count()).select_from(Sensor))

    asset = existing_sensor.generic_asset
    asset.flex_model = {
        "soc-max": {"sensor": existing_sensor_id},
        # a reference that carries a bound keeps it, for a new sensor to be picked
        "soc-min": {"sensor": existing_sensor_id, "lower": "0 kWh"},
        "static-limit": "10 kW",
    }
    asset.flex_context = {
        "consumption-price": {"sensor": existing_sensor_id},
        # a reference that carries a default keeps it, for a new sensor to be picked
        "production-price": {"sensor": existing_sensor_id, "default": "10 EUR/MWh"},
        "inflexible-device-sensors": [existing_sensor_id],
        # not a valid combination with the deprecated key above, but a deleted
        # sensor should be pruned from any of the inflexible-device keys
        "inflexible-production": [
            {"sensor": existing_sensor_id, "exclude-source-types": ["scheduler"]}
        ],
    }
    asset.sensors_to_show = [
        {"title": "Power", "plots": [{"sensor": existing_sensor_id}]},
        existing_sensor_id,
    ]
    asset.sensors_to_show_as_kpis = [
        {
            "sensor": existing_sensor_id,
            "title": "Temperature KPI",
            "function": "sum",
        }
    ]
    db.session.add(asset)
    db.session.commit()

    delete_sensor_response = client.delete(
        url_for("SensorAPI:delete", id=existing_sensor_id),
    )
    assert delete_sensor_response.status_code == 204
    deleted_sensor = db.session.get(Sensor, existing_sensor_id)
    assert deleted_sensor is None
    assert (
        db.session.scalars(
            select(TimedBelief).filter(TimedBelief.sensor_id == existing_sensor_id)
        ).all()
        == []
    )
    assert (
        db.session.scalar(select(func.count()).select_from(Sensor)) == sensor_count - 1
    )

    asset_after = db.session.get(GenericAsset, asset.id)
    assert asset_after.flex_model.get("soc-max") is None
    assert asset_after.flex_model.get("soc-min") == {"sensor": None, "lower": "0 kWh"}
    assert asset_after.flex_model.get("static-limit") == "10 kW"
    assert asset_after.flex_context.get("consumption-price") is None
    assert asset_after.flex_context.get("production-price") == {
        "sensor": None,
        "default": "10 EUR/MWh",
    }
    assert asset_after.flex_context.get("inflexible-device-sensors") == []
    assert asset_after.flex_context.get("inflexible-production") == []
    assert str(existing_sensor_id) not in json.dumps(asset_after.sensors_to_show)
    assert str(existing_sensor_id) not in json.dumps(
        asset_after.sensors_to_show_as_kpis
    )

    check_audit_log_event(
        db=db,
        event=f"Deleted sensor '{existing_sensor.name}': {existing_sensor.id}",
        user=requesting_user,
        asset=existing_sensor.generic_asset,
    )
    check_audit_log_event(
        db=db,
        event=f"Removed sensor reference '{existing_sensor.name}': {existing_sensor.id} from flex-model (because sensor has been deleted).",
        user=requesting_user,
        asset=existing_sensor.generic_asset,
    )
    check_audit_log_event(
        db=db,
        event=f"Removed sensor reference '{existing_sensor.name}': {existing_sensor.id} from flex-context (because sensor has been deleted).",
        user=requesting_user,
        asset=existing_sensor.generic_asset,
    )
    check_audit_log_event(
        db=db,
        event=f"Removed sensor reference '{existing_sensor.name}': {existing_sensor.id} from sensors-to-show (because sensor has been deleted).",
        user=requesting_user,
        asset=existing_sensor.generic_asset,
    )
    check_audit_log_event(
        db=db,
        event=f"Removed sensor reference '{existing_sensor.name}': {existing_sensor.id} from sensors-to-show-as-kpis (because sensor has been deleted).",
        user=requesting_user,
        asset=existing_sensor.generic_asset,
    )


@pytest.mark.parametrize(
    "requesting_user", ["test_supplier_user_4@seita.nl"], indirect=True
)
def test_fetch_sensor_stats(
    client, setup_api_test_data: dict[str, Sensor], requesting_user, db
):
    # gas sensor is set up in add_gas_measurements
    sensor_id = 1
    with QueryCounter(db.session.connection()) as counter1:
        response = client.get(
            url_for("SensorAPI:get_stats", id=sensor_id),
        )
        print("Server responded with:\n%s" % response.json)
        assert response.status_code == 200
        response_content = response.json

        del response_content["status"]
        assert sorted(list(response_content.keys())) == [
            "All sources",
            "Other source (ID: 12)",
            "Test Admin User (ID: 7)",
            "Test Supplier User (ID: 6)",
        ]

        # The combined entry summarises the sources rather than being one of them,
        # so take it out before checking the sources one by one.
        combined = response_content.pop("All sources")

        for source, record in response_content.items():
            assert record["First event start"]
            assert record["Last event end"]
            assert record["Min value"]
            assert record["Min value"]
            assert record["Max value"]
            if source == "Test Admin User (ID: 7)":
                # 36 values from CSV/Excel uploads (upsampled from 1H to 10min)
                # + 3 values from test_upload_csv_file_measured_instantly_with_resampling
                # (downsampled from 5min to 10min: values 15, 35, 55)
                sum_values = 267.0
                count_values = 39
                mean_value = 267.0 / 39
            elif source == "Test Supplier User (ID: 6)":
                sum_values = 275.1
                count_values = 3
                mean_value = 91.7
            else:
                sum_values = 183.4
                count_values = 3
                mean_value = 91.7
            assert math.isclose(
                record["Mean value"], mean_value, rel_tol=1e-5
            ), f"mean_value is close to {mean_value}"
            assert math.isclose(
                record["Sum over values"], sum_values, rel_tol=1e-5
            ), f"sum_values is close to {sum_values}"
            assert record["Number of values"] == count_values

        # The combined entry reports the sources as if they were one.
        assert combined["Number of values"] == 39 + 3 + 3
        assert math.isclose(
            combined["Sum over values"], 267.0 + 275.1 + 183.4, rel_tol=1e-5
        )
        # One of "Other source"'s three rows holds NaN, which is why that source's own mean is 183.4 / 2 rather than 183.4 / 3.
        # The combined mean divides by the 44 values that were summed, not by the 45 rows that were counted.
        assert math.isclose(
            combined["Mean value"], (267.0 + 275.1 + 183.4) / 44, rel_tol=1e-5
        )
        assert combined["Min value"] == min(
            record["Min value"] for record in response_content.values()
        )
        assert combined["Max value"] == max(
            record["Max value"] for record in response_content.values()
        )
        assert combined["First event start"] == min(
            record["First event start"] for record in response_content.values()
        )
        assert combined["Last event end"] == max(
            record["Last event end"] for record in response_content.values()
        )
        assert combined["Last recorded"] == max(
            record["Last recorded"] for record in response_content.values()
        )

    with QueryCounter(db.session.connection()) as counter2:
        response = client.get(
            url_for("SensorAPI:get_stats", id=sensor_id),
        )
        assert response.status_code == 200

    # Check stats cache works and stats query is executed only once
    assert counter1.count == counter2.count + 1


@pytest.mark.parametrize(
    "requesting_user",
    ["test_admin_user@seita.nl"],
    indirect=True,
)
def test_sensor_page(db, client, setup_api_test_data, requests_mock, requesting_user):
    sensor = db.session.get(Sensor, 1)
    sensor_page = client.get(
        url_for(
            "SensorUI:get",
            id=sensor.id,
            start_time="2022-10-01T00:00:00+02:00",
            end_time="2022-10-02T00:00:00+02:00",
        ),
        follow_redirects=True,
    )
    assert sensor_page.status_code == 200
    chart_query = {
        "event_starts_before": "2022-10-01T00:00:00%2B02:00",
        "event_ends_after": "2022-10-02T00:00:00%2B02:00",
    }
    chart_data_query = {
        "event_starts_after": "2025-04-30T19:00:00.000Z",
        "event_ends_before": "2025-05-15T19:00:00.000Z",
        "dataset_name": "asset_12561",
        "combine_legend": "false",
        "width": "container",
        "include_sensor_annotations": "false",
        "include_asset_annotations": "false",
        "chart_type": "chart_for_multiple_sensors",
    }
    chat_response = client.get(
        url_for("AssetAPI:get_chart", id=sensor.generic_asset_id),
        query_string=chart_query,
    )
    print("chart response: %s" % chat_response.json)
    assert chat_response.status_code == 200

    chat_data_response = client.get(
        url_for("AssetAPI:get_chart_data", id=sensor.generic_asset_id),
        query_string=chart_data_query,
    )
    print("chart data response: %s" % chat_data_response.json)
    assert chat_data_response.status_code == 200


@pytest.mark.parametrize(
    "args, error",
    [
        (
            {"start_time": "2022-10-01T00:00:00+02:00"},
            "Both start_time and end_time must be provided together.",
        ),
        (
            {"end_time": "2022-10-01T00:00:00+02:00"},
            "Both start_time and end_time must be provided together.",
        ),
        (
            {
                "start_time": "2022-10-01T00:00:00+02:00",
                "end_time": "2022-10-01T00:00:00+02:00",
            },
            "start_time must be before end_time.",
        ),
        (
            {
                "start_time": "2022-10-01T00:00:00",
                "end_time": "2022-10-02T00:00:00+02:00",
            },
            "Not a valid aware datetime",
        ),
    ],
)
def test_sensor_page_dates_validation(
    db, client, setup_api_test_data, requests_mock, args, error
):
    sensor = db.session.get(Sensor, 1)
    sensor_page = client.get(
        url_for(
            "SensorUI:get",
            id=sensor.id,
            **args,
        ),
        follow_redirects=True,
    )
    assert error.encode() in sensor_page.data
    assert "UNPROCESSABLE_ENTITY".encode() in sensor_page.data


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_sensor_status_reports_relation_to_the_given_asset(
    db, client, setup_api_test_data, requesting_user
):
    """The ``asset`` query parameter names the asset whose status page the sensor is reported on."""
    sensor = setup_api_test_data["some gas sensor"]
    other_asset = db.session.scalars(
        select(GenericAsset).where(GenericAsset.id != sensor.generic_asset_id)
    ).first()

    own = client.get(url_for("SensorAPI:get_status", id=sensor.id))
    other = client.get(
        url_for("SensorAPI:get_status", id=sensor.id),
        query_string={"asset": other_asset.id},
    )

    assert own.status_code == 200 and other.status_code == 200
    assert own.json["sensors_data"][0]["relation"] == "sensor belongs to this asset"
    assert (
        other.json["sensors_data"][0]["relation"]
        == f"sensor belongs to asset '{sensor.generic_asset.name}'"
    )


@pytest.mark.parametrize("attributes", [[1, 2], 5, "[1, 2]", '"text"'])
@pytest.mark.parametrize("method", ["post", "patch"])
@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_sensor_attributes_must_be_a_json_object(
    client, setup_api_test_data, requesting_user, db, method, attributes
):
    """Attributes that are not a JSON object are refused with a 422 that says so, rather than a 500."""
    if method == "post":
        post_data = get_sensor_post_data()
        post_data["attributes"] = attributes
        response = client.post(url_for("SensorAPI:post"), json=post_data)
    else:
        sensor = db.session.execute(
            select(Sensor).order_by(Sensor.id).limit(1)
        ).scalar_one()
        response = client.patch(
            url_for("SensorAPI:patch", id=sensor.id), json={"attributes": attributes}
        )
    print(f"Response: {response.json}")
    assert response.status_code == 422
    assert "Must be a JSON object" in response.json["message"]["json"]["attributes"][0]
