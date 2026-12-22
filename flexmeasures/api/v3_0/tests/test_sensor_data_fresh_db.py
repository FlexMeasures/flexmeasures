from __future__ import annotations

import io

import pandas as pd
import pytest
from flask import current_app, url_for
from timely_beliefs.tests.utils import equal_lists
from sqlalchemy import select

from flexmeasures import Source
from flexmeasures.api.v3_0.tests.utils import make_sensor_data_request_for_gas_sensor
from flexmeasures.data.models.time_series import Sensor, TimedBelief
from flexmeasures.utils.job_utils import work_on_rq


@pytest.mark.parametrize(
    "num_values, expected_num_values, unit, include_a_null, expected_value, use_oldstyle_endpoint, expected_status",
    [
        (6, 6, "m³/h", False, -11.28, False, 200),
        (6, 6, "m³/h", False, -11.28, True, 200),
        (6, 5, "m³/h", True, -11.28, False, 200),  # NaN value does not enter database
        (6, 6, "m³", False, 6 * -11.28, False, 200),  # 6 * 10-min intervals per hour
        (6, 5, "m³", True, 6 * -11.28, False, 200),
        (6, 6, "l/h", False, -11.28 / 1000, False, 200),  # 1 m³ = 1000 l
        (3, 6, "m³/h", False, -11.28, False, 200),  # upsample from 20-min intervals
        (3, 6, "m³", False, 3 * -11.28, False, 200),  # 3 * 20-min intervals per hour
        (1, 6, "m³", False, -11.28, False, 200),  # 1 * 1-hour interval per hour
        (
            1,
            6,
            "m³/h",
            False,
            -11.28,
            False,
            200,
        ),  # upsample from single value for 1-hour interval, sent as float rather than list of floats
        (
            4,
            0,
            "m³/h",
            False,
            None,
            False,
            422,
        ),  # failed to resample from 15-min intervals to 10-min intervals
        (
            10,
            0,
            "m³/h",
            False,
            None,
            False,
            422,
        ),  # failed to resample from 6-min intervals to 10-min intervals
    ],
)
@pytest.mark.parametrize(
    "requesting_user", ["test_supplier_user_4@seita.nl"], indirect=True
)
def test_post_sensor_data(
    client,
    setup_api_fresh_test_data,
    num_values,
    expected_num_values,
    unit,
    include_a_null,
    expected_value,
    use_oldstyle_endpoint,
    expected_status,
    requesting_user,
    db,
):
    post_data = make_sensor_data_request_for_gas_sensor(
        num_values=num_values, unit=unit, include_a_null=include_a_null
    )
    sensor = setup_api_fresh_test_data["some gas sensor"]
    filters = (
        TimedBelief.sensor_id == sensor.id,
        TimedBelief.event_start >= pd.Timestamp(post_data["start"]),
    )
    beliefs_before = db.session.scalars(select(TimedBelief).filter(*filters)).all()
    print(f"BELIEFS BEFORE: {beliefs_before}")
    assert len(beliefs_before) == 0

    if use_oldstyle_endpoint:  # remove this when we remove those endpoints one day
        post_data["sensor"] = f"ea1.2021-01.io.flexmeasures:fm1.{sensor.id}"
        url = url_for("SensorEntityAddressAPI:post_data_deprecated")
    else:
        url = url_for("SensorAPI:post_data", id=sensor.id)
    response = client.post(url, json=post_data)
    print(response.json)
    assert response.status_code == expected_status
    beliefs = db.session.scalars(select(TimedBelief).filter(*filters)).all()
    print(f"BELIEFS AFTER: {beliefs}")
    assert len(beliefs) == expected_num_values
    # check that values are scaled to the sensor unit correctly
    assert equal_lists(
        [b.event_value for b in beliefs], [expected_value] * expected_num_values
    )


@pytest.mark.parametrize("requesting_user", ["improper_user@seita.nl"], indirect=True)
def test_auto_fix_missing_registration_of_user_as_data_source(
    client,
    setup_api_fresh_test_data,
    setup_user_without_data_source,
    requesting_user,
    db,
):
    """Try to post sensor data as a user that has not been properly registered as a data source.
    The API call should succeed and the user should be automatically registered as a data source.
    """
    sensor = setup_api_fresh_test_data["some gas sensor"]

    # Make sure the user is not yet registered as a data source
    data_source = db.session.execute(
        select(Source).filter_by(user=setup_user_without_data_source)
    ).scalar_one_or_none()
    assert data_source is None

    post_data = make_sensor_data_request_for_gas_sensor(
        num_values=6, unit="m³/h", include_a_null=False
    )
    response = client.post(
        url_for("SensorAPI:post_data", id=sensor.id),
        json=post_data,
    )
    assert response.status_code == 200

    # Make sure the user is now registered as a data source
    data_source = db.session.execute(
        select(Source).filter_by(user=setup_user_without_data_source)
    ).scalar_one_or_none()
    assert data_source is not None


@pytest.mark.parametrize(
    "requesting_user", ["test_supplier_user_4@seita.nl"], indirect=True
)
def test_post_sensor_instantaneous_data_round(
    client,
    setup_api_fresh_test_data,
    requesting_user,
):
    post_data = make_sensor_data_request_for_gas_sensor(
        num_values=1,
        unit="°C",
        duration="PT0H",
    )
    post_data["start"] = (
        pd.Timestamp(post_data["start"]) + pd.Timedelta(milliseconds=10)
    ).isoformat()
    sensor = setup_api_fresh_test_data["empty temperature sensor"]
    sensor.attributes["frequency"] = "15min"

    rows = len(sensor.search_beliefs())
    assert rows == 0

    response = client.post(
        url_for("SensorAPI:post_data", id=sensor.id),
        json=post_data,
    )

    assert response.status_code == 200

    data = sensor.search_beliefs()
    assert data.reset_index().event_start[0] == pd.Timestamp(
        "2021-06-06 22:00:00+0000", tz="UTC"
    )


@pytest.mark.parametrize("requesting_user", ["improper_user@seita.nl"], indirect=True)
def test_post_sensor_data_sets_account_id_on_data_source(
    client,
    setup_api_fresh_test_data,
    setup_user_without_data_source,
    requesting_user,
    db,
):
    """When sensor data is posted, the resulting data source should have account_id
    set to the posting user's account_id.
    """
    sensor = setup_api_fresh_test_data["some gas sensor"]
    post_data = make_sensor_data_request_for_gas_sensor(
        num_values=6, unit="m³/h", include_a_null=False
    )

    # Make sure the user is not yet registered as a data source
    data_source = db.session.execute(
        select(Source).filter_by(user=setup_user_without_data_source)
    ).scalar_one_or_none()
    assert data_source is None

    response = client.post(
        url_for("SensorAPI:post_data", id=sensor.id),
        json=post_data,
    )
    assert response.status_code == 200

    # Make sure the user is now registered as a data source with account_id set
    data_source = db.session.execute(
        select(Source).filter_by(user=setup_user_without_data_source)
    ).scalar_one_or_none()
    assert data_source is not None
    assert data_source.account_id == setup_user_without_data_source.account_id


@pytest.mark.parametrize(
    "form_data, expected_belief_time",
    [
        (
            {"prior": "2022-12-15T12:00:00+01:00"},
            pd.Timestamp("2022-12-15T11:00:00Z"),
        ),
        # A prior in the future is saved, not only queued
        (
            {"prior": "2099-01-01T00:00:00+00:00"},
            pd.Timestamp("2099-01-01T00:00:00Z"),
        ),
        # Measured instantly: each value is known when its event ends
        ({"belief-time-measured-instantly": "on"}, None),
    ],
)
@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_upload_sensor_data_with_prior(
    client,
    setup_api_fresh_test_data,
    requesting_user,
    form_data,
    expected_belief_time,
):
    """An uploaded file's beliefs are recorded at the requested prior."""
    sensor = setup_api_fresh_test_data["some gas sensor"]
    csv_content = (
        "event_start,event_value\n2022-12-16T05:00:00Z,4\n2022-12-16T05:10:00Z,2\n"
    )
    file = (io.BytesIO(csv_content.encode("utf-8")), "test.csv")

    response = client.post(
        url_for("SensorAPI:upload_data", id=sensor.id),
        data={"uploaded-files": file, **form_data},
        content_type="multipart/form-data",
    )
    assert response.status_code == 200

    bdf = sensor.search_beliefs(
        event_starts_after=pd.Timestamp("2022-12-16T05:00:00Z"),
        event_ends_before=pd.Timestamp("2022-12-16T05:20:00Z"),
    )
    belief_times = bdf.reset_index()["belief_time"].tolist()
    event_ends = (bdf.event_starts + sensor.event_resolution).tolist()
    assert belief_times == (
        [expected_belief_time] * 2 if expected_belief_time is not None else event_ends
    )


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_upload_sensor_data_refuses_replacement(
    client,
    setup_api_fresh_test_data,
    requesting_user,
):
    """Re-uploading changed values at the same belief time is refused as a replacement."""
    sensor = setup_api_fresh_test_data["some gas sensor"]

    def upload(value: int):
        csv_content = f"event_start,event_value\n2022-12-16T05:00:00Z,{value}\n"
        return client.post(
            url_for("SensorAPI:upload_data", id=sensor.id),
            data={
                "uploaded-files": (io.BytesIO(csv_content.encode("utf-8")), "test.csv"),
                "prior": "2022-12-15T12:00:00+01:00",
            },
            content_type="multipart/form-data",
        )

    assert upload(4).status_code == 200
    response = upload(5)
    assert response.status_code == 403
    assert response.json["status"] == "INVALID_REPLACEMENT"


@pytest.mark.parametrize(
    "requesting_user", ["test_supplier_user_4@seita.nl"], indirect=True
)
def test_post_sensor_data_refuses_an_unknown_cell_method(
    client, setup_api_fresh_test_data, requesting_user, db
):
    """A typo in the sensor's `cell-method` is not taken as the default: the POST is refused, naming the attribute."""
    sensor = setup_api_fresh_test_data["some gas sensor"]
    sensor.attributes["cell-method"] = "stock_change"
    db.session.commit()
    post_data = make_sensor_data_request_for_gas_sensor(num_values=6, unit="m³/h")
    response = client.post(url_for("SensorAPI:post_data", id=sensor.id), json=post_data)
    assert response.status_code == 422
    assert "cell-method" in str(response.json)


def count_beliefs(db, sensor: Sensor) -> int:
    return len(
        db.session.scalars(select(TimedBelief).filter_by(sensor_id=sensor.id)).all()
    )


INVALID_FILES = [
    ("2022-12-16T05:00:00Z,4\n2022-12-16T05:10:00Z,four\n", "should be numeric"),
    ("2022-12-16T05:00:00Z,4\nyesterday,2\n", 'time data "yesterday"'),
]


@pytest.mark.parametrize(
    "csv_content, expected_reason",
    [
        *[
            ("event_start,event_value\n" + rows, reason)
            for rows, reason in INVALID_FILES
        ],
        ("event_start;event_value\n2022-12-16T05:00:00Z;4\n", "a column is missing"),
        ("", "No columns"),
    ],
)
@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_upload_sensor_data_says_what_is_wrong_with_a_file(
    client, setup_api_fresh_test_data, requesting_user, db, csv_content, expected_reason
):
    """A file that cannot be read is refused by name, with the reason, and nothing is saved, not even from a valid file sent along."""
    sensor = setup_api_fresh_test_data["some gas sensor"]
    n_beliefs = count_beliefs(db, sensor)
    valid_content = "event_start,event_value\n2022-12-16T05:00:00Z,4\n"

    response = client.post(
        url_for("SensorAPI:upload_data", id=sensor.id),
        data={
            "uploaded-files": [
                (io.BytesIO(valid_content.encode()), "valid.csv"),
                (io.BytesIO(csv_content.encode()), "invalid.csv"),
            ]
        },
        content_type="multipart/form-data",
    )
    assert response.status_code == 422
    assert response.json["status"] == "UNPROCESSABLE_ENTITY"
    errors = response.json["message"]["combined_sensor_data_upload"]["uploaded-files"]
    assert list(errors) == ["1"], "only the second file is invalid"
    (message,) = errors["1"]
    assert "invalid.csv" in message
    assert expected_reason in message
    assert "You might want to try" not in message
    assert count_beliefs(db, sensor) == n_beliefs


@pytest.mark.parametrize("rows, expected_reason", INVALID_FILES)
@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_failed_upload_job_says_what_is_wrong_with_a_file(
    client,
    setup_api_fresh_test_data,
    requesting_user,
    monkeypatch,
    rows,
    expected_reason,
):
    """With a worker, the upload is accepted, and the status of the failed job names the file and the reason."""
    from flexmeasures.cli.jobs import get_exception_handler  # needs the app

    monkeypatch.setattr(
        "flexmeasures.api.common.utils.api_utils.Worker.all",
        lambda queue: [object()],
    )
    queue = current_app.queues["ingestion"]
    queue.empty()
    sensor = setup_api_fresh_test_data["some gas sensor"]
    csv_content = "event_start,event_value\n" + rows
    response = client.post(
        url_for("SensorAPI:upload_data", id=sensor.id),
        data={"uploaded-files": (io.BytesIO(csv_content.encode()), "invalid.csv")},
        content_type="multipart/form-data",
    )
    assert response.status_code == 202
    work_on_rq(queue, exc_handler=get_exception_handler("ingestion"))

    status = client.get(url_for("JobAPI:get_job_status", uuid=response.json["job"]))
    assert status.json["status"] == "FAILED"
    assert "invalid.csv" in status.json["message"]
    assert expected_reason in status.json["message"]


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_post_sensor_data_refused_after_request_validation(
    client, setup_api_fresh_test_data, requesting_user, db
):
    """Posted data that turns out invalid only when it is processed is refused with the reason, too."""
    sensor = Sensor(
        name="power",
        generic_asset=setup_api_fresh_test_data["some gas sensor"].generic_asset,
        event_resolution=pd.Timedelta(minutes=10).to_pytimedelta(),
        unit="MW",
    )
    db.session.add(sensor)
    db.session.commit()

    response = client.post(
        url_for("SensorAPI:post_data", id=sensor.id),
        json={
            "type": "PostMeterDataRequest",
            "values": [1, 2],
            "start": "2099-01-01T00:00:00+00:00",
            "duration": "PT20M",
            "unit": "MW",
        },
    )
    assert response.status_code == 422
    assert response.json["message"]["combined_sensor_data_description"] == {
        "_schema": ["Meter data must lie in the past."]
    }
    assert count_beliefs(db, sensor) == 0
