"""Login, activity and audit log times are stored in UTC without a timezone, and the API returns them aware, in the requesting user's timezone."""

from datetime import datetime, timezone

import pytest
from flask import url_for

from flexmeasures.data.models.audit_log import AssetAuditLog, AuditLog
from flexmeasures.data.services.users import find_user_by_email

# A moment in winter, so New York is five hours behind UTC.
STORED = datetime(2026, 1, 15, 9, 30)  # naive, in UTC, as the columns store it
EXPECTED = "2026-01-15T04:30:00-05:00"


@pytest.fixture
def times_in_new_york(
    fresh_db, setup_roles_users_fresh_db, setup_generic_assets_fresh_db, requesting_user
):
    """The requesting user lives in New York, and some user, audit log and asset audit log times are stored."""
    requesting_user.timezone = "America/New_York"
    user = find_user_by_email("test_prosumer_user_2@seita.nl")
    user.last_login_at = STORED
    user.last_seen_at = STORED
    asset = next(iter(setup_generic_assets_fresh_db.values()))
    fresh_db.session.add_all(
        [
            AuditLog(
                event_datetime=STORED,
                event="user event",
                affected_user_id=user.id,
                affected_account_id=user.account_id,
            ),
            AssetAuditLog(
                event_datetime=STORED, event="asset event", affected_asset_id=asset.id
            ),
        ]
    )
    fresh_db.session.commit()
    return user, asset


def assert_in_new_york(value: str):
    assert value == EXPECTED
    assert datetime.fromisoformat(value) == STORED.replace(tzinfo=timezone.utc)


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
@pytest.mark.parametrize("page", [None, 1])
def test_user_listing_times_are_aware(client, times_in_new_york, page):
    user, _ = times_in_new_york
    query = {"account": user.account_id, "per-page": 100}
    if page:
        query["page"] = page
    response = client.get(url_for("UserAPI:index"), query_string=query)
    assert response.status_code == 200, response.json
    users = response.json["data"] if page else response.json
    listed = next(u for u in users if u["id"] == user.id)
    assert_in_new_york(listed["last_login_at"])
    assert_in_new_york(listed["last_seen_at"])


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_user_times_are_aware(client, times_in_new_york):
    user, _ = times_in_new_york
    response = client.get(url_for("UserAPI:get", id=user.id))
    assert response.status_code == 200, response.json
    assert_in_new_york(response.json["last_login_at"])
    assert_in_new_york(response.json["last_seen_at"])


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_audit_log_times_are_aware(client, times_in_new_york):
    user, asset = times_in_new_york
    for endpoint, record_id, paginated in [
        ("UserAPI:auditlog", user.id, True),
        ("AccountAPI:auditlog", user.account_id, False),
        ("AssetAPI:auditlog", asset.id, True),
    ]:
        query = {"page": 1, "per-page": 100} if paginated else {}
        response = client.get(url_for(endpoint, id=record_id), query_string=query)
        assert response.status_code == 200, (endpoint, response.json)
        logs = response.json["data"] if paginated else response.json
        event = next(
            log for log in logs if log["event"] in ("user event", "asset event")
        )
        assert_in_new_york(event["event_datetime"])
