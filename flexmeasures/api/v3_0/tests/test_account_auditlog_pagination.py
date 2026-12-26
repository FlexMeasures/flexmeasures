from __future__ import annotations

from flask import url_for
import pytest

from flexmeasures.data.services.users import find_user_by_email


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user_2@seita.nl"], indirect=True
)
def test_get_account_audit_log_paginated(
    client, setup_api_test_data, requesting_user
):
    """With a page parameter, the account audit log is paginated like the asset and user audit logs."""
    account_id = find_user_by_email("test_prosumer_user@seita.nl").account.id
    response = client.get(
        url_for("AccountAPI:auditlog", id=account_id),
        query_string={
            "page": 1,
            "per-page": 1,
            "sort-by": "event_datetime",
            "sort-dir": "desc",
        },
    )
    assert response.status_code == 200, response.json
    assert response.json["num-records"] >= 1
    assert response.json["filtered-records"] == response.json["num-records"]
    assert len(response.json["data"]) == 1
    entry = response.json["data"][0]
    assert entry["event"]
    assert entry["event_datetime"]
    assert "active_user_name" in entry
    assert "active_user_id" in entry

    # Without a page parameter, the full list is returned, as before.
    response = client.get(url_for("AccountAPI:auditlog", id=account_id))
    assert response.status_code == 200, response.json
    assert isinstance(response.json, list)
    assert len(response.json) >= 1
