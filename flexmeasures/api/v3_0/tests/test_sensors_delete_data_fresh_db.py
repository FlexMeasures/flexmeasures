"""Tests for DELETE /api/v3_0/sensors/<id>/data with source, start and end filters.

These tests use fresh_db (function-scoped) to ensure data isolation between tests,
since each test mutates the sensor data.
"""

from __future__ import annotations

import pandas as pd
import pytest

from flask import url_for
from sqlalchemy import func, select

from flexmeasures.data.models.annotations import Annotation
from flexmeasures.data.models.data_sources import DataSource
from flexmeasures.data.models.time_series import TimedBelief
from flexmeasures import Sensor
from flexmeasures.api.v3_0.tests.utils import check_audit_log_event


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_delete_sensor_data_by_source(
    client, setup_api_fresh_test_data, requesting_user, fresh_db
):
    """Deleting sensor data with a source filter only removes beliefs from that source."""
    existing_sensor = setup_api_fresh_test_data["some gas sensor"]
    existing_sensor_id = existing_sensor.id

    # Collect distinct source ids for this sensor
    all_beliefs = fresh_db.session.scalars(
        select(TimedBelief).filter(TimedBelief.sensor_id == existing_sensor_id)
    ).all()
    assert len(all_beliefs) > 0
    source_ids = list({b.source_id for b in all_beliefs})
    assert len(source_ids) >= 2, "Need at least two sources for this test"

    # Pick one source to delete
    source_id_to_delete = source_ids[0]

    # Delete sensor data for that source only
    delete_data_response = client.delete(
        url_for("SensorAPI:delete_data", id=existing_sensor_id),
        json={"source": source_id_to_delete},
    )
    assert delete_data_response.status_code == 204

    remaining_beliefs = fresh_db.session.scalars(
        select(TimedBelief).filter(TimedBelief.sensor_id == existing_sensor_id)
    ).all()

    # Beliefs from the deleted source should be gone
    deleted_source_beliefs = [
        b for b in remaining_beliefs if b.source_id == source_id_to_delete
    ]
    assert deleted_source_beliefs == []

    # Beliefs from other sources should remain
    other_beliefs = [b for b in remaining_beliefs if b.source_id != source_id_to_delete]
    assert len(other_beliefs) > 0

    deleted_sensor = fresh_db.session.get(Sensor, existing_sensor_id)
    assert deleted_sensor is not None, "Sensor itself should not be deleted"

    check_audit_log_event(
        db=fresh_db,
        event=f"Deleted data for sensor '{existing_sensor.name}': {existing_sensor.id}, source: {source_id_to_delete}",
        user=requesting_user,
        asset=existing_sensor.generic_asset,
    )


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_delete_sensor_data_by_start(
    client, setup_api_fresh_test_data, requesting_user, fresh_db
):
    """Deleting sensor data with a start filter only removes beliefs at or after that time."""
    existing_sensor = setup_api_fresh_test_data["some gas sensor"]
    existing_sensor_id = existing_sensor.id

    all_beliefs = fresh_db.session.scalars(
        select(TimedBelief).filter(TimedBelief.sensor_id == existing_sensor_id)
    ).all()
    assert len(all_beliefs) >= 2

    # Use the second distinct event_start as the cutoff: beliefs at or after it should be deleted
    event_starts = sorted({b.event_start for b in all_beliefs})
    cutoff = event_starts[1]

    delete_data_response = client.delete(
        url_for("SensorAPI:delete_data", id=existing_sensor_id),
        json={"start": cutoff.isoformat()},
    )
    assert delete_data_response.status_code == 204

    remaining_beliefs = fresh_db.session.scalars(
        select(TimedBelief).filter(TimedBelief.sensor_id == existing_sensor_id)
    ).all()

    # All remaining beliefs should have event_start < cutoff
    for b in remaining_beliefs:
        assert b.event_start < cutoff

    deleted_sensor = fresh_db.session.get(Sensor, existing_sensor_id)
    assert deleted_sensor is not None, "Sensor itself should not be deleted"

    check_audit_log_event(
        db=fresh_db,
        event=f"Deleted data for sensor '{existing_sensor.name}': {existing_sensor.id}, from: {cutoff}",
        user=requesting_user,
        asset=existing_sensor.generic_asset,
    )


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
@pytest.mark.parametrize(
    "end_field",
    [
        "end",
        "until",  # the name until v1.1.0, still accepted
    ],
)
def test_delete_sensor_data_by_end(
    client, setup_api_fresh_test_data, requesting_user, fresh_db, end_field
):
    """Deleting sensor data with an end filter only removes beliefs before that time."""
    existing_sensor = setup_api_fresh_test_data["some gas sensor"]
    existing_sensor_id = existing_sensor.id

    all_beliefs = fresh_db.session.scalars(
        select(TimedBelief).filter(TimedBelief.sensor_id == existing_sensor_id)
    ).all()
    assert len(all_beliefs) >= 2

    # Use the last distinct event_start as the end cutoff:
    # beliefs strictly before it should be deleted
    event_starts = sorted({b.event_start for b in all_beliefs})
    cutoff = event_starts[-1]

    delete_data_response = client.delete(
        url_for("SensorAPI:delete_data", id=existing_sensor_id),
        json={end_field: cutoff.isoformat()},
    )
    assert delete_data_response.status_code == 204

    remaining_beliefs = fresh_db.session.scalars(
        select(TimedBelief).filter(TimedBelief.sensor_id == existing_sensor_id)
    ).all()

    # All remaining beliefs should have event_start >= cutoff
    for b in remaining_beliefs:
        assert b.event_start >= cutoff

    deleted_sensor = fresh_db.session.get(Sensor, existing_sensor_id)
    assert deleted_sensor is not None, "Sensor itself should not be deleted"

    check_audit_log_event(
        db=fresh_db,
        event=f"Deleted data for sensor '{existing_sensor.name}': {existing_sensor.id}, until: {cutoff}",
        user=requesting_user,
        asset=existing_sensor.generic_asset,
    )


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_delete_sensor_data_end_before_start_rejected(
    client, setup_api_fresh_test_data, requesting_user, fresh_db
):
    """Passing end < start must be rejected with 422."""
    existing_sensor = setup_api_fresh_test_data["some gas sensor"]

    response = client.delete(
        url_for("SensorAPI:delete_data", id=existing_sensor.id),
        json={
            "start": "2021-05-02T00:10:00+02:00",
            "end": "2021-05-02T00:00:00+02:00",  # before start
        },
    )
    assert response.status_code == 422


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_delete_sensor_data_end_too_close_to_start_rejected(
    client, setup_api_fresh_test_data, requesting_user, fresh_db
):
    """For a non-instantaneous sensor (10-min resolution), end must be at least one
    resolution step after start.  Providing end == start must be rejected with 422."""
    existing_sensor = setup_api_fresh_test_data["some gas sensor"]
    # sensor has 10-minute resolution; start == end is less than one resolution step
    assert existing_sensor.event_resolution.total_seconds() == 600

    response = client.delete(
        url_for("SensorAPI:delete_data", id=existing_sensor.id),
        json={
            "start": "2021-05-02T00:00:00+02:00",
            "end": "2021-05-02T00:00:00+02:00",  # same as start — too close
        },
    )
    assert response.status_code == 422


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_delete_sensor_data_instantaneous_sensor_same_datetime(
    client, setup_api_fresh_test_data, requesting_user, fresh_db
):
    """For an instantaneous sensor (zero resolution), start == end is valid and
    deletes the single data point recorded at that moment."""
    temperature_sensor = setup_api_fresh_test_data["some temperature sensor"]
    sensor_id = temperature_sensor.id
    assert temperature_sensor.event_resolution.total_seconds() == 0

    # Confirm a belief exists at the target moment
    target_dt = "2021-05-02T00:00:00+02:00"
    target_ts = pd.Timestamp(target_dt)
    all_beliefs_before = fresh_db.session.scalars(
        select(TimedBelief).filter(TimedBelief.sensor_id == sensor_id)
    ).all()
    assert any(b.event_start == target_ts for b in all_beliefs_before)

    response = client.delete(
        url_for("SensorAPI:delete_data", id=sensor_id),
        json={"start": target_dt, "end": target_dt},
    )
    assert response.status_code == 204

    remaining = fresh_db.session.scalars(
        select(TimedBelief).filter(TimedBelief.sensor_id == sensor_id)
    ).all()
    # The belief at the exact target moment must be gone
    assert not any(b.event_start == target_ts for b in remaining)
    # Other beliefs must be untouched
    assert len(remaining) == len(all_beliefs_before) - 1


FILTERS = b'{"start": "2021-05-02T00:10:00+02:00"}'
URL_FILTERS = {"start": "2021-05-02T00:10:00+02:00"}


@pytest.mark.parametrize(
    "query, body, content_type, expected_status_code",
    [
        ({}, FILTERS[:-1], "application/json", 400),
        ({}, b"\xff\xfe\x00", "application/json", 400),
        ({}, b"null", "application/json", 422),
        ({}, b"[]", "application/json", 422),
        ({}, b"0", "application/json", 422),
        ({}, b'""', "application/json", 422),
        # What curl -d sends, unless told that it is JSON
        ({}, FILTERS, "application/x-www-form-urlencoded", 422),
        ({}, FILTERS, None, 422),
        # Filters in the URL, without a body, with an empty one and with other filters in the body
        (URL_FILTERS, None, None, 422),
        (URL_FILTERS, b"{}", "application/json", 422),
        (URL_FILTERS, FILTERS, "application/json", 422),
        # Not the name of a filter, such as a typo in one
        ({"strat": "2021-05-02T00:10:00+02:00"}, None, None, 422),
    ],
)
@pytest.mark.parametrize("endpoint", ["delete_data", "delete_annotations"])
@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_filters_that_cannot_be_read_delete_nothing(
    client,
    setup_api_fresh_test_data,
    requesting_user,
    fresh_db,
    endpoint,
    query,
    body,
    content_type,
    expected_status_code,
):
    """Filters in a request body that we cannot read, or in the URL, are refused, rather than taken for a request to delete everything."""
    sensor = setup_api_fresh_test_data["some gas sensor"]
    add_annotation(fresh_db, sensor)
    before = count_records(fresh_db, sensor)
    assert min(before) > 0

    response = client.delete(
        url_for(f"SensorAPI:{endpoint}", id=sensor.id),
        query_string=query,
        data=body,
        content_type=content_type,
    )

    print(f"Response: {response.json}")
    assert response.status_code == expected_status_code
    assert count_records(fresh_db, sensor) == before


@pytest.mark.parametrize("kwargs", [{}, {"json": {}}])
@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_delete_everything_without_filters(
    client, setup_api_fresh_test_data, requesting_user, fresh_db, kwargs
):
    """Without a request body, or with an empty JSON object, all data and annotations of the sensor are deleted."""
    sensor = setup_api_fresh_test_data["some gas sensor"]
    add_annotation(fresh_db, sensor)
    assert min(count_records(fresh_db, sensor)) > 0

    for endpoint in ("delete_data", "delete_annotations"):
        response = client.delete(
            url_for(f"SensorAPI:{endpoint}", id=sensor.id), **kwargs
        )
        assert response.status_code in (200, 204)

    assert count_records(fresh_db, sensor) == (0, 0)


def add_annotation(db, sensor: Sensor):
    """Add an annotation to the sensor."""
    sensor.annotations.append(
        Annotation(
            content="Maintenance",
            start=pd.Timestamp("2021-05-02T00:00:00+02:00"),
            end=pd.Timestamp("2021-05-02T01:00:00+02:00"),
            source=db.session.scalars(select(DataSource)).first(),
            type="label",
        )
    )
    db.session.commit()


def count_records(db, sensor: Sensor) -> tuple[int, int]:
    """The number of beliefs and annotations of the sensor in the database."""
    db.session.expire_all()
    beliefs = db.session.scalar(
        select(func.count()).filter(TimedBelief.sensor_id == sensor.id)
    )
    return beliefs, len(sensor.annotations)
