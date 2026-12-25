"""
Tests for the annotation API endpoints (under development).

These tests validate the three POST endpoints for creating annotations:
- POST /api/v3_0/accounts/<id>/annotations
- POST /api/v3_0/assets/<id>/annotations
- POST /api/v3_0/sensors/<id>/annotations
"""

from __future__ import annotations

import pandas as pd
import pytest
from flask import url_for
from sqlalchemy import select, func

from flexmeasures.data.models.annotations import Annotation
from flexmeasures.data.models.generic_assets import GenericAsset
from flexmeasures.data.models.time_series import Sensor
from flexmeasures.data.models.user import Account
from flexmeasures.data.services.data_sources import get_or_create_source
from flexmeasures.data.services.users import find_user_by_email


@pytest.mark.parametrize(
    "requesting_user, expected_status_code",
    [
        (
            "test_prosumer_user_2@seita.nl",
            201,
        ),  # account-admin can annotate own account
        ("test_admin_user@seita.nl", 201),  # admin can annotate any account
        ("test_prosumer_user@seita.nl", 403),  # member cannot annotate own account
        ("test_dummy_user_3@seita.nl", 403),  # user from different account
        (None, 401),  # no authentication
    ],
    indirect=["requesting_user"],
)
def test_post_account_annotation_permissions(
    client, setup_api_test_data, requesting_user, expected_status_code
):
    """Test permission validation for account annotations.

    Validates that:
    - Account admins can annotate their own account
    - Platform admins can annotate any account
    - Members cannot annotate their own account
    - Users from different accounts cannot annotate
    - Unauthenticated requests are rejected
    """
    # Get the Prosumer account ID
    prosumer_account = client.application.db.session.execute(
        select(Account).filter_by(name="Test Prosumer Account")
    ).scalar_one()

    annotation_data = {
        "content": "Test annotation",
        "start": "2024-01-01T00:00:00+01:00",
        "end": "2024-01-01T01:00:00+01:00",
        "type": "label",
    }

    response = client.post(
        url_for("AccountAPI:post_annotation", id=prosumer_account.id),
        json=annotation_data,
    )

    assert (
        response.status_code == expected_status_code
    ), f"Expected {expected_status_code}, but got {response.status_code} with {response.json}"

    if expected_status_code == 201:
        # Verify response contains expected fields
        assert "id" in response.json
        assert response.json["content"] == "Test annotation"
        assert response.json["type"] == "label"
        assert "source" in response.json

        # Verify annotation is linked to account
        annotation = client.application.db.session.get(Annotation, response.json["id"])
        assert annotation in prosumer_account.annotations


@pytest.mark.parametrize(
    "requesting_user, asset_name, expected_status_code",
    [
        (
            "test_supplier_user_4@seita.nl",
            "incineration line",
            201,
        ),  # supplier owns the asset
        (
            "test_admin_user@seita.nl",
            "incineration line",
            201,
        ),  # admin can annotate any asset
        (
            "test_prosumer_user@seita.nl",
            "incineration line",
            403,
        ),  # user doesn't own asset
        (None, "incineration line", 401),  # no authentication
    ],
    indirect=["requesting_user"],
)
def test_post_asset_annotation_permissions(
    client, setup_api_test_data, requesting_user, asset_name, expected_status_code
):
    """Test permission validation for asset annotations.

    Validates that:
    - Asset owners can annotate their assets
    - Platform admins can annotate any asset
    - Users without ownership cannot annotate
    - Unauthenticated requests are rejected
    """
    # Get the incineration line asset
    asset = client.application.db.session.execute(
        select(GenericAsset).filter_by(name=asset_name)
    ).scalar_one()

    annotation_data = {
        "content": "Asset maintenance scheduled",
        "start": "2024-02-01T00:00:00+01:00",
        "end": "2024-02-01T02:00:00+01:00",
        "type": "alert",
    }

    response = client.post(
        url_for("AssetAPI:post_annotation", id=asset.id),
        json=annotation_data,
    )

    assert (
        response.status_code == expected_status_code
    ), f"Expected {expected_status_code}, but got {response.status_code} with {response.json}"

    if expected_status_code == 201:
        # Verify response format
        assert "id" in response.json
        assert response.json["content"] == "Asset maintenance scheduled"
        assert response.json["type"] == "alert"

        # Verify annotation is linked to asset
        annotation = client.application.db.session.get(Annotation, response.json["id"])
        assert annotation in asset.annotations


@pytest.mark.parametrize(
    "requesting_user, sensor_name, expected_status_code",
    [
        (
            "test_supplier_user_4@seita.nl",
            "some gas sensor",
            201,
        ),  # supplier owns the sensor
        (
            "test_admin_user@seita.nl",
            "some gas sensor",
            201,
        ),  # admin can annotate any sensor
        (
            "test_prosumer_user@seita.nl",
            "some gas sensor",
            403,
        ),  # user doesn't own sensor
        (None, "some gas sensor", 401),  # no authentication
    ],
    indirect=["requesting_user"],
)
def test_post_sensor_annotation_permissions(
    client,
    setup_api_test_data,
    requesting_user,
    sensor_name,
    expected_status_code,
):
    """Test permission validation for sensor annotations.

    Validates that:
    - Sensor owners (via asset ownership) can annotate their sensors
    - Platform admins can annotate any sensor
    - Users without ownership cannot annotate
    - Unauthenticated requests are rejected
    """
    # Get the gas sensor
    sensor = client.application.db.session.execute(
        select(Sensor).filter_by(name=sensor_name)
    ).scalar_one()

    annotation_data = {
        "content": "Sensor calibration performed",
        "start": "2024-03-01T10:00:00+01:00",
        "end": "2024-03-01T10:30:00+01:00",
        "type": "feedback",
    }

    response = client.post(
        url_for("SensorAPI:post_annotation", id=sensor.id),
        json=annotation_data,
    )

    assert (
        response.status_code == expected_status_code
    ), f"Expected {expected_status_code}, but got {response.status_code} with {response.json}"

    if expected_status_code == 201:
        # Verify response format
        assert "id" in response.json
        assert response.json["content"] == "Sensor calibration performed"
        assert response.json["type"] == "feedback"

        # Verify annotation is linked to sensor
        annotation = client.application.db.session.get(Annotation, response.json["id"])
        assert annotation in sensor.annotations


@pytest.mark.parametrize(
    "annotation_type",
    ["alert", "holiday", "label", "feedback", "warning", "error"],
)
def test_post_annotation_valid_types(client, setup_api_test_data, annotation_type):
    """Test that all valid annotation types are accepted.

    Validates the six allowed annotation types:
    - alert
    - holiday
    - label
    - feedback
    - warning
    - error
    """
    # Use an admin user for permissions
    from flexmeasures.api.tests.utils import get_auth_token

    auth_token = get_auth_token(client, "test_admin_user@seita.nl", "testtest")

    account = client.application.db.session.execute(
        select(Account).filter_by(name="Test Prosumer Account")
    ).scalar_one()

    annotation_data = {
        "content": f"Test {annotation_type} annotation",
        "start": "2024-04-01T00:00:00+01:00",
        "end": "2024-04-01T01:00:00+01:00",
        "type": annotation_type,
    }

    response = client.post(
        url_for("AccountAPI:post_annotation", id=account.id),
        json=annotation_data,
        headers={"Authorization": auth_token},
    )

    assert (
        response.status_code == 201
    ), f"Expected 201, but got {response.status_code} with {response.json}"
    assert response.json["type"] == annotation_type


def test_post_annotation_invalid_type(client, setup_api_test_data):
    """Test that invalid annotation types are rejected with 422 Unprocessable Entity.

    The type field must be one of the six valid enum values.
    """
    from flexmeasures.api.tests.utils import get_auth_token

    auth_token = get_auth_token(client, "test_admin_user@seita.nl", "testtest")

    account = client.application.db.session.execute(
        select(Account).filter_by(name="Test Prosumer Account")
    ).scalar_one()

    annotation_data = {
        "content": "Test annotation with invalid type",
        "start": "2024-05-01T00:00:00+01:00",
        "end": "2024-05-01T01:00:00+01:00",
        "type": "invalid_type",  # Not in the allowed enum
    }

    response = client.post(
        url_for("AccountAPI:post_annotation", id=account.id),
        json=annotation_data,
        headers={"Authorization": auth_token},
    )

    assert (
        response.status_code == 422
    ), f"Expected 422, but got {response.status_code} with {response.json}"


@pytest.mark.parametrize(
    "missing_field",
    ["content", "start", "end"],
)
def test_post_annotation_missing_required_fields(
    client, setup_api_test_data, missing_field
):
    """Test that missing required fields are rejected with 422.

    Required fields are:
    - content
    - start
    - end
    """
    from flexmeasures.api.tests.utils import get_auth_token

    auth_token = get_auth_token(client, "test_admin_user@seita.nl", "testtest")

    account = client.application.db.session.execute(
        select(Account).filter_by(name="Test Prosumer Account")
    ).scalar_one()

    # Create a complete annotation, then remove the field to test
    annotation_data = {
        "content": "Test annotation",
        "start": "2024-06-01T00:00:00+01:00",
        "end": "2024-06-01T01:00:00+01:00",
    }
    del annotation_data[missing_field]

    response = client.post(
        url_for("AccountAPI:post_annotation", id=account.id),
        json=annotation_data,
        headers={"Authorization": auth_token},
    )

    assert (
        response.status_code == 422
    ), f"Expected 422, but got {response.status_code} with {response.json}"


def test_post_annotation_content_too_long(client, setup_api_test_data):
    """Test that content exceeding 1024 characters is rejected.

    The content field has a maximum length of 1024 characters.
    """
    from flexmeasures.api.tests.utils import get_auth_token

    auth_token = get_auth_token(client, "test_admin_user@seita.nl", "testtest")

    account = client.application.db.session.execute(
        select(Account).filter_by(name="Test Prosumer Account")
    ).scalar_one()

    # Create content that exceeds 1024 characters
    long_content = "x" * 1025

    annotation_data = {
        "content": long_content,
        "start": "2024-07-01T00:00:00+01:00",
        "end": "2024-07-01T01:00:00+01:00",
    }

    response = client.post(
        url_for("AccountAPI:post_annotation", id=account.id),
        json=annotation_data,
        headers={"Authorization": auth_token},
    )

    assert (
        response.status_code == 422
    ), f"Expected 422, but got {response.status_code} with {response.json}"


def test_post_annotation_end_before_start(client, setup_api_test_data):
    """Test that end time before start time is rejected.

    The schema validates that end must not be before start.
    """
    from flexmeasures.api.tests.utils import get_auth_token

    auth_token = get_auth_token(client, "test_admin_user@seita.nl", "testtest")

    account = client.application.db.session.execute(
        select(Account).filter_by(name="Test Prosumer Account")
    ).scalar_one()

    annotation_data = {
        "content": "Invalid time range",
        "start": "2024-08-01T02:00:00+01:00",
        "end": "2024-08-01T01:00:00+01:00",  # Before start
    }

    response = client.post(
        url_for("AccountAPI:post_annotation", id=account.id),
        json=annotation_data,
        headers={"Authorization": auth_token},
    )

    assert (
        response.status_code == 422
    ), f"Expected 422, but got {response.status_code} with {response.json}"


def test_post_annotation_end_equal_to_start(client, setup_api_test_data):
    """Test that an end time equal to the start time makes an instantaneous annotation."""
    from flexmeasures.api.tests.utils import get_auth_token

    auth_token = get_auth_token(client, "test_admin_user@seita.nl", "testtest")

    account = client.application.db.session.execute(
        select(Account).filter_by(name="Test Prosumer Account")
    ).scalar_one()

    annotation_data = {
        "content": "Zero duration annotation",
        "start": "2024-09-01T01:00:00+01:00",
        "end": "2024-09-01T01:00:00+01:00",  # Equal to start
    }

    response = client.post(
        url_for("AccountAPI:post_annotation", id=account.id),
        json=annotation_data,
        headers={"Authorization": auth_token},
    )

    assert (
        response.status_code == 201
    ), f"Expected 201, but got {response.status_code} with {response.json}"
    assert response.json["start"] == response.json["end"]


def test_post_annotation_not_found(client, setup_api_test_data):
    """Test error responses when posting to non-existent entity.

    Validates that:
    - Non-existent account ID returns 404 (uses api.common.schemas.users.AccountIdField)
    - Non-existent asset ID returns 422 (uses GenericAssetIdField with FMValidationError)
    - Non-existent sensor ID returns 422 (uses data.schemas.sensors.SensorIdField with FMValidationError)

    Note: There's currently an inconsistency in error handling:
    - AccountAPI uses AccountIdField from api.common.schemas.users which raises abort(404)
    - AssetAPI and SensorAPI use fields that raise FMValidationError (returns 422)

    This reflects different validation field implementations across the codebase.
    Consider making these consistent in a future refactoring.
    """
    from flexmeasures.api.tests.utils import get_auth_token

    auth_token = get_auth_token(client, "test_admin_user@seita.nl", "testtest")

    annotation_data = {
        "content": "Test annotation",
        "start": "2024-10-01T00:00:00+01:00",
        "end": "2024-10-01T01:00:00+01:00",
    }

    # Test with non-existent account (returns 404)
    response = client.post(
        url_for("AccountAPI:post_annotation", id=99999),
        json=annotation_data,
        headers={"Authorization": auth_token},
    )
    assert response.status_code == 404

    # Test with non-existent asset (returns 422)
    response = client.post(
        url_for("AssetAPI:post_annotation", id=99999),
        json=annotation_data,
        headers={"Authorization": auth_token},
    )
    assert (
        response.status_code == 422
    ), f"Expected 422, but got {response.status_code} with {response.json}"

    # Test with non-existent sensor (returns 422)
    response = client.post(
        url_for("SensorAPI:post_annotation", id=99999),
        json=annotation_data,
        headers={"Authorization": auth_token},
    )
    assert (
        response.status_code == 422
    ), f"Expected 422, but got {response.status_code} with {response.json}"


def test_post_annotation_idempotency(client, setup_api_test_data):
    """Test that posting the same annotation twice is idempotent.

    First POST should return 201 Created.
    Second POST with identical data should return 200 OK.
    Both should return the same annotation object.
    """
    from flexmeasures.api.tests.utils import get_auth_token

    auth_token = get_auth_token(client, "test_admin_user@seita.nl", "testtest")

    account = client.application.db.session.execute(
        select(Account).filter_by(name="Test Prosumer Account")
    ).scalar_one()

    annotation_data = {
        "content": "Idempotent annotation",
        "start": "2024-11-01T00:00:00+01:00",
        "end": "2024-11-01T01:00:00+01:00",
        "type": "label",
    }

    # First POST - should create new annotation
    response1 = client.post(
        url_for("AccountAPI:post_annotation", id=account.id),
        json=annotation_data,
        headers={"Authorization": auth_token},
    )

    assert response1.status_code == 201
    annotation_id_1 = response1.json["id"]

    # Count annotations before second POST
    annotation_count_before = client.application.db.session.scalar(
        select(func.count()).select_from(Annotation)
    )

    # Second POST - should return existing annotation
    response2 = client.post(
        url_for("AccountAPI:post_annotation", id=account.id),
        json=annotation_data,
        headers={"Authorization": auth_token},
    )

    assert response2.status_code == 200
    annotation_id_2 = response2.json["id"]

    # Should be the same annotation
    assert annotation_id_1 == annotation_id_2

    # Count annotations after second POST
    annotation_count_after = client.application.db.session.scalar(
        select(func.count()).select_from(Annotation)
    )

    # No new annotation should have been created
    assert annotation_count_before == annotation_count_after


def test_post_annotation_with_prior(client, setup_api_test_data):
    """Test that prior can be optionally specified.

    When prior is provided, it should be stored and returned.
    When omitted, the API should use the current time (tested implicitly).
    """
    from flexmeasures.api.tests.utils import get_auth_token

    auth_token = get_auth_token(client, "test_admin_user@seita.nl", "testtest")

    account = client.application.db.session.execute(
        select(Account).filter_by(name="Test Prosumer Account")
    ).scalar_one()

    prior = "2024-12-01T12:00:00+01:00"

    annotation_data = {
        "content": "Annotation with belief time",
        "start": "2024-12-01T00:00:00+01:00",
        "end": "2024-12-01T01:00:00+01:00",
        "prior": prior,
    }

    response = client.post(
        url_for("AccountAPI:post_annotation", id=account.id),
        json=annotation_data,
        headers={"Authorization": auth_token},
    )

    assert (
        response.status_code == 201
    ), f"Expected 201, but got {response.status_code} with {response.json}"
    assert "prior" in response.json
    # Compare times after parsing to handle timezone conversions
    import dateutil.parser

    expected_time = dateutil.parser.isoparse(prior)
    actual_time = dateutil.parser.isoparse(response.json["prior"])
    assert expected_time == actual_time


def test_post_annotation_default_type(client, setup_api_test_data):
    """Test that type defaults to 'label' when not specified.

    The type field is optional and should default to 'label'.
    """
    from flexmeasures.api.tests.utils import get_auth_token

    auth_token = get_auth_token(client, "test_admin_user@seita.nl", "testtest")

    account = client.application.db.session.execute(
        select(Account).filter_by(name="Test Prosumer Account")
    ).scalar_one()

    annotation_data = {
        "content": "Annotation with default type",
        "start": "2024-12-15T00:00:00+01:00",
        "end": "2024-12-15T01:00:00+01:00",
        # type is omitted
    }

    response = client.post(
        url_for("AccountAPI:post_annotation", id=account.id),
        json=annotation_data,
        headers={"Authorization": auth_token},
    )

    assert (
        response.status_code == 201
    ), f"Expected 201, but got {response.status_code} with {response.json}"
    assert response.json["type"] == "label"
    annotation = client.application.db.session.get(Annotation, response.json["id"])
    assert annotation.source.type == "user"
    assert (
        annotation.source.user_id == find_user_by_email("test_admin_user@seita.nl").id
    )


def test_post_annotation_all_three_endpoints(client, setup_api_test_data):
    """Test that all three endpoints work correctly with the same annotation data.

    This comprehensive test validates that:
    - Account annotation endpoint works
    - Asset annotation endpoint works
    - Sensor annotation endpoint works

    All with the same user and similar data.
    The user is an admin, because annotating an account requires the account-admin role, which the supplier user does not have.
    """
    from flexmeasures.api.tests.utils import get_auth_token

    auth_token = get_auth_token(client, "test_admin_user@seita.nl", "testtest")

    # Get test entities
    supplier_account = find_user_by_email("test_supplier_user_4@seita.nl").account
    asset = client.application.db.session.execute(
        select(GenericAsset).filter_by(name="incineration line")
    ).scalar_one()
    sensor = client.application.db.session.execute(
        select(Sensor).filter_by(name="some gas sensor")
    ).scalar_one()

    # Test account annotation
    response = client.post(
        url_for("AccountAPI:post_annotation", id=supplier_account.id),
        json={
            "content": "Account-level annotation",
            "start": "2025-01-01T00:00:00+01:00",
            "end": "2025-01-01T01:00:00+01:00",
        },
        headers={"Authorization": auth_token},
    )
    assert (
        response.status_code == 201
    ), f"Expected 201, but got {response.status_code} with {response.json}"
    account_annotation_id = response.json["id"]

    # Test asset annotation
    response = client.post(
        url_for("AssetAPI:post_annotation", id=asset.id),
        json={
            "content": "Asset-level annotation",
            "start": "2025-01-02T00:00:00+01:00",
            "end": "2025-01-02T01:00:00+01:00",
        },
        headers={"Authorization": auth_token},
    )
    assert (
        response.status_code == 201
    ), f"Expected 201, but got {response.status_code} with {response.json}"
    asset_annotation_id = response.json["id"]

    # Test sensor annotation
    response = client.post(
        url_for("SensorAPI:post_annotation", id=sensor.id),
        json={
            "content": "Sensor-level annotation",
            "start": "2025-01-03T00:00:00+01:00",
            "end": "2025-01-03T01:00:00+01:00",
        },
        headers={"Authorization": auth_token},
    )
    assert (
        response.status_code == 201
    ), f"Expected 201, but got {response.status_code} with {response.json}"
    sensor_annotation_id = response.json["id"]

    # Verify all annotations are distinct
    assert account_annotation_id != asset_annotation_id
    assert account_annotation_id != sensor_annotation_id
    assert asset_annotation_id != sensor_annotation_id

    # Verify annotations are correctly linked
    db = client.application.db
    account_annotation = db.session.get(Annotation, account_annotation_id)
    asset_annotation = db.session.get(Annotation, asset_annotation_id)
    sensor_annotation = db.session.get(Annotation, sensor_annotation_id)

    assert account_annotation in supplier_account.annotations
    assert asset_annotation in asset.annotations
    assert sensor_annotation in sensor.annotations


def test_post_annotation_response_schema(client, setup_api_test_data):
    """Test that the response schema includes all expected fields.

    The response should include:
    - id (integer)
    - content (string)
    - start (ISO 8601 datetime)
    - end (ISO 8601 datetime)
    - type (string)
    - prior (ISO 8601 datetime)
    - source (integer)
    """
    from flexmeasures.api.tests.utils import get_auth_token

    auth_token = get_auth_token(client, "test_admin_user@seita.nl", "testtest")

    account = client.application.db.session.execute(
        select(Account).filter_by(name="Test Prosumer Account")
    ).scalar_one()

    annotation_data = {
        "content": "Complete response test",
        "start": "2025-02-01T00:00:00+01:00",
        "end": "2025-02-01T01:00:00+01:00",
        "type": "warning",
    }

    response = client.post(
        url_for("AccountAPI:post_annotation", id=account.id),
        json=annotation_data,
        headers={"Authorization": auth_token},
    )

    assert (
        response.status_code == 201
    ), f"Expected 201, but got {response.status_code} with {response.json}"

    # Check all expected fields are present
    assert "id" in response.json
    assert "content" in response.json
    assert "start" in response.json
    assert "end" in response.json
    assert "type" in response.json
    assert "prior" in response.json
    assert "source" in response.json

    # Verify field types and values
    assert isinstance(response.json["id"], int)
    assert response.json["content"] == "Complete response test"
    assert response.json["type"] == "warning"
    assert isinstance(response.json["source"], int)

    # Verify datetime fields are in ISO format
    assert "T" in response.json["start"]
    assert "T" in response.json["end"]
    # prior may be None if not explicitly set
    if response.json["prior"] is not None:
        assert "T" in response.json["prior"]


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_delete_sensor_annotations(client, setup_api_test_data, requesting_user, db):
    """Deleting a sensor's annotations respects the source and time filters, and spares what is registered elsewhere.

    Only annotations lying entirely between start and end are deleted.
    An annotation that is also registered on the sensor's asset is only removed from the sensor.
    """
    sensor = setup_api_test_data["some gas sensor"]
    asset = sensor.generic_asset
    source = get_or_create_source("annotation deleter", source_type="script")
    other_source = get_or_create_source("annotation keeper", source_type="script")

    def annotate(content, start, end, annotation_source=source):
        annotation = Annotation(
            content=content,
            start=pd.Timestamp(start),
            end=pd.Timestamp(end),
            source=annotation_source,
            type="label",
        )
        db.session.add(annotation)
        sensor.annotations.append(annotation)
        return annotation

    inside = annotate("inside", "2031-01-01T01:00+00:00", "2031-01-01T02:00+00:00")
    shared = annotate("shared", "2031-01-01T01:00+00:00", "2031-01-01T01:30+00:00")
    asset.annotations.append(shared)
    ends_too_late = annotate(
        "ends too late", "2031-01-01T03:00+00:00", "2031-01-01T05:00+00:00"
    )
    other = annotate(
        "other source",
        "2031-01-01T01:00+00:00",
        "2031-01-01T02:00+00:00",
        annotation_source=other_source,
    )
    db.session.commit()
    inside_id, shared_id = inside.id, shared.id

    response = client.delete(
        url_for("SensorAPI:delete_annotations", id=sensor.id),
        json={
            "source": source.id,
            "start": "2031-01-01T00:00:00+00:00",
            "end": "2031-01-01T04:00:00+00:00",
        },
    )
    assert response.status_code == 200, response.json
    assert response.json["deleted"] == 2

    db.session.expire_all()
    assert db.session.get(Annotation, inside_id) is None
    shared = db.session.get(Annotation, shared_id)
    assert shared is not None, "an annotation still registered on the asset is kept"
    assert shared in asset.annotations
    assert shared not in sensor.annotations
    assert ends_too_late in sensor.annotations
    assert other in sensor.annotations


@pytest.mark.parametrize(
    "requesting_user", ["test_dummy_user_3@seita.nl"], indirect=True
)
def test_delete_sensor_annotations_of_another_organisation(
    client, setup_api_test_data, requesting_user
):
    sensor = setup_api_test_data["some gas sensor"]
    response = client.delete(
        url_for("SensorAPI:delete_annotations", id=sensor.id), json={}
    )
    assert response.status_code == 403


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_delete_sensor_annotations_end_before_start(
    client, setup_api_test_data, requesting_user
):
    sensor = setup_api_test_data["some gas sensor"]
    response = client.delete(
        url_for("SensorAPI:delete_annotations", id=sensor.id),
        json={
            "start": "2031-01-02T00:00:00+00:00",
            "end": "2031-01-01T00:00:00+00:00",
        },
    )
    assert response.status_code == 422


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_delete_sensor_annotations_refuses_until(
    client, setup_api_test_data, requesting_user
):
    """Unlike DELETE /sensors/<id>/data, this endpoint never shipped with ``until``, so it takes no such alias."""
    sensor = setup_api_test_data["some gas sensor"]
    response = client.delete(
        url_for("SensorAPI:delete_annotations", id=sensor.id),
        json={"until": "2031-01-01T00:00:00+00:00"},
    )
    assert response.status_code == 422
    assert "until" in response.json["message"]["json"]


def test_post_annotation_with_prior_updates_end_everywhere_it_is_shared(
    client, setup_api_test_data, monkeypatch
):
    """With data overwrites allowed, re-posting with a later end updates the annotation, also on other sensors showing it."""
    from flexmeasures.api.tests.utils import get_auth_token

    monkeypatch.setitem(
        client.application.config, "FLEXMEASURES_ALLOW_DATA_OVERWRITE", True
    )

    auth_token = get_auth_token(client, "test_admin_user@seita.nl", "testtest")
    db = client.application.db
    sensor, other_sensor = db.session.scalars(select(Sensor).limit(2)).all()
    annotation_data = {
        "content": "EV target with prior",
        "start": "2024-12-03T07:45:00+01:00",
        "prior": "2024-12-02T12:00:00+01:00",
    }

    def post(sensor_id, end):
        return client.post(
            url_for("SensorAPI:post_annotation", id=sensor_id),
            json=dict(annotation_data, end=end),
            headers={"Authorization": auth_token},
        )

    # Extending the end of an annotation on one sensor updates it.
    first = post(sensor.id, "2024-12-03T08:00:00+01:00")
    assert first.status_code == 201, first.json
    extended = post(sensor.id, "2024-12-03T08:15:00+01:00")
    assert extended.status_code == 200, extended.json
    assert extended.json["id"] == first.json["id"]
    assert pd.Timestamp(extended.json["end"]) == pd.Timestamp(
        "2024-12-03T08:15:00+01:00"
    )

    # Reusing it on another sensor links the same annotation there, too.
    shared = post(other_sensor.id, "2024-12-03T08:15:00+01:00")
    assert shared.status_code == 200, shared.json
    assert shared.json["id"] == first.json["id"]

    # Changing its end from the other sensor changes it for both sensors.
    moved = post(other_sensor.id, "2024-12-03T09:00:00+01:00")
    assert moved.status_code == 200, moved.json
    db.session.expire_all()
    for s in (sensor, other_sensor):
        ends = [
            a.end
            for a in db.session.get(Sensor, s.id).annotations
            if a.id == first.json["id"]
        ]
        assert ends == [pd.Timestamp("2024-12-03T09:00:00+01:00")]


def test_post_annotation_without_prior_makes_a_new_annotation_for_a_new_end(
    client, setup_api_test_data
):
    """Without a prior, the prior stays empty and a different end makes a separate annotation, as the API docs say."""
    import json
    from pathlib import Path

    import flexmeasures
    from flexmeasures.api.tests.utils import get_auth_token

    auth_token = get_auth_token(client, "test_admin_user@seita.nl", "testtest")
    sensor = client.application.db.session.scalars(select(Sensor).limit(1)).first()

    def post(end):
        return client.post(
            url_for("SensorAPI:post_annotation", id=sensor.id),
            json={
                "content": "EV target without prior",
                "start": "2024-12-04T07:45:00+01:00",
                "end": end,
            },
            headers={"Authorization": auth_token},
        )

    first = post("2024-12-04T08:00:00+01:00")
    assert first.status_code == 201, first.json
    assert first.json["prior"] is None
    other_end = post("2024-12-04T08:15:00+01:00")
    assert other_end.status_code == 201, other_end.json
    assert other_end.json["id"] != first.json["id"]

    # The published OpenAPI spec says the same.
    spec_path = (
        Path(flexmeasures.__file__).parent / "ui" / "static" / "openapi-specs.json"
    )
    spec = json.loads(spec_path.read_text())
    post_descriptions = [
        operation["post"]["description"]
        for path, operation in spec["paths"].items()
        if path.endswith("/annotations") and "post" in operation
    ]
    assert len(post_descriptions) == 3
    for description in post_descriptions:
        assert (
            "Without a prior, a different end creates a separate annotation."
            in description
        )
    prior = spec["components"]["schemas"]["AnnotationSchema"]["properties"]["prior"]
    assert "Stays empty if omitted." in prior["description"]
    assert "default: now" not in prior["description"]


def test_post_annotation_end_change_refused_without_data_overwrite(
    client, setup_api_test_data, monkeypatch
):
    """With data overwrites not allowed, an end change is refused with 409, shared or not, and nothing moves."""
    from flexmeasures.api.tests.utils import get_auth_token

    monkeypatch.setitem(
        client.application.config, "FLEXMEASURES_ALLOW_DATA_OVERWRITE", False
    )
    auth_token = get_auth_token(client, "test_admin_user@seita.nl", "testtest")
    db = client.application.db
    sensor, other_sensor = db.session.scalars(select(Sensor).limit(2)).all()
    annotation_data = {
        "content": "EV target, overwrite off",
        "start": "2024-12-05T07:45:00+01:00",
        "prior": "2024-12-04T12:00:00+01:00",
    }

    def post(sensor_id, end):
        return client.post(
            url_for("SensorAPI:post_annotation", id=sensor_id),
            json=dict(annotation_data, end=end),
            headers={"Authorization": auth_token},
        )

    first = post(sensor.id, "2024-12-05T08:00:00+01:00")
    assert first.status_code == 201, first.json

    # Not shared: refused, pointing to the setting.
    moved = post(sensor.id, "2024-12-05T08:15:00+01:00")
    assert moved.status_code == 409, moved.json
    assert "FLEXMEASURES_ALLOW_DATA_OVERWRITE" in moved.json["message"]
    assert "also shown" not in moved.json["message"]

    # A new end posted through another sensor is refused, too, and does not link it there.
    linked = post(other_sensor.id, "2024-12-05T08:15:00+01:00")
    assert linked.status_code == 409, linked.json
    db.session.expire_all()
    assert first.json["id"] not in [
        a.id for a in db.session.get(Sensor, other_sensor.id).annotations
    ]

    # An identical re-post through another sensor still links it there.
    shared = post(other_sensor.id, "2024-12-05T08:00:00+01:00")
    assert shared.status_code == 200, shared.json
    assert shared.json["id"] == first.json["id"]

    # Shared: refused, naming where else it is shown, and suggesting a remedy.
    moved = post(other_sensor.id, "2024-12-05T09:00:00+01:00")
    assert moved.status_code == 409, moved.json
    assert (
        f"This annotation is also shown on sensor {sensor.id}." in moved.json["message"]
    )
    assert "post it with a distinct content" in moved.json["message"]

    db.session.expire_all()
    annotation = db.session.get(Annotation, first.json["id"])
    assert annotation.end == pd.Timestamp("2024-12-05T08:00:00+01:00")


def test_post_annotation_end_change_refused_without_annotate_permission_everywhere(
    client, setup_api_test_data, monkeypatch
):
    """With data overwrites allowed, moving the end of a shared annotation needs annotate-permission on every item it is linked to.

    Otherwise, it is refused with 403, nothing moves, and the message names only the items the user can read.
    """
    from flexmeasures.api.tests.utils import get_auth_token
    from flexmeasures.auth.policy import ACCOUNT_ADMIN_ROLE

    monkeypatch.setitem(
        client.application.config, "FLEXMEASURES_ALLOW_DATA_OVERWRITE", True
    )
    db = client.application.db
    user = find_user_by_email("test_prosumer_user_2@seita.nl")
    account = user.account
    asset = db.session.scalars(
        select(GenericAsset).filter(GenericAsset.account_id == account.id).limit(1)
    ).one()
    sensor_elsewhere = db.session.scalars(
        select(Sensor)
        .join(GenericAsset)
        .filter(GenericAsset.account_id != account.id)
        .limit(1)
    ).one()
    auth_token = get_auth_token(client, user.email, "testtest")
    annotation_data = {
        "content": "Offline, shared with the organisation",
        "start": "2024-12-06T07:45:00+01:00",
        "end": "2024-12-06T08:00:00+01:00",
        "prior": "2024-12-05T12:00:00+01:00",
    }

    # The account admin annotates both their organisation and one of its assets.
    on_account = client.post(
        url_for("AccountAPI:post_annotation", id=account.id),
        json=annotation_data,
        headers={"Authorization": auth_token},
    )
    assert on_account.status_code == 201, on_account.json
    on_asset = client.post(
        url_for("AssetAPI:post_annotation", id=asset.id),
        json=annotation_data,
        headers={"Authorization": auth_token},
    )
    assert on_asset.status_code == 200, on_asset.json
    annotation_id = on_account.json["id"]
    # It is also shown on a sensor of another organisation, which the user cannot read.
    sensor_elsewhere.annotations.append(db.session.get(Annotation, annotation_id))
    # The user is no longer an account admin, so they may still read their organisation, but no longer annotate it.
    admin_role = next(role for role in user.roles if role.name == ACCOUNT_ADMIN_ROLE)
    user.roles.remove(admin_role)
    db.session.commit()
    try:
        moved = client.post(
            url_for("AssetAPI:post_annotation", id=asset.id),
            json=dict(annotation_data, end="2024-12-06T09:00:00+01:00"),
            headers={"Authorization": auth_token},
        )
        assert moved.status_code == 403, moved.json
        assert (
            f"This annotation is also shown on account {account.id}, and elsewhere, where you may not annotate."
            in moved.json["message"]
        )
        assert f"sensor {sensor_elsewhere.id}" not in moved.json["message"]
        assert "post it to them with a distinct content" in moved.json["message"]

        db.session.expire_all()
        annotation = db.session.get(Annotation, annotation_id)
        assert annotation.end == pd.Timestamp("2024-12-06T08:00:00+01:00")
        assert [a.id for a in db.session.get(Account, account.id).annotations].count(
            annotation_id
        ) == 1
    finally:
        user = find_user_by_email("test_prosumer_user_2@seita.nl")
        user.roles.append(admin_role)
        db.session.commit()
