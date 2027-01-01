"""
Tests for updating an asset or sensor with If-Match, so as not to overwrite what another client changed meanwhile.
"""

from __future__ import annotations

import json

import pytest
from flask import url_for
from sqlalchemy import select

from flexmeasures import Sensor
from flexmeasures.data.models.audit_log import AssetAuditLog, truncate_string
from flexmeasures.data.models.generic_assets import GenericAsset
from flexmeasures.api.common.utils.attribute_etags import json_etag
from flexmeasures.api.tests.utils import AccountContext


def stored_attributes(fresh_db, kind: str, entity_id: int) -> dict:
    fresh_db.session.expire_all()
    model = GenericAsset if kind == "asset" else Sensor
    return fresh_db.session.get(model, entity_id).attributes


def get_entity(fresh_db, kind: str):
    if kind == "asset":
        with AccountContext("Test Supplier Account") as supplier:
            return supplier.generic_assets[0]
    return fresh_db.session.execute(
        select(Sensor).filter_by(name="some gas sensor")
    ).scalar_one()


ENDPOINTS = {"asset": "AssetAPI", "sensor": "SensorAPI"}


def get(client, kind: str, entity_id: int):
    return client.get(url_for(f"{ENDPOINTS[kind]}:fetch_one", id=entity_id))


def patch_attributes(
    client, kind: str, entity_id: int, attributes: dict, if_match: str | None = None
):
    headers = {"If-Match": if_match} if if_match is not None else {}
    return client.patch(
        url_for(f"{ENDPOINTS[kind]}:patch", id=entity_id),
        json={"attributes": json.dumps(attributes)},
        headers=headers,
    )


def stored_name(fresh_db, kind: str, entity_id: int) -> str:
    fresh_db.session.expire_all()
    model = GenericAsset if kind == "asset" else Sensor
    return fresh_db.session.get(model, entity_id).name


def patch_fields(
    client, kind: str, entity_id: int, fields: dict, if_match: str | None = None
):
    headers = {"If-Match": if_match} if if_match is not None else {}
    return client.patch(
        url_for(f"{ENDPOINTS[kind]}:patch", id=entity_id), json=fields, headers=headers
    )


def test_json_etag_ignores_key_order():
    assert json_etag({"a": 1, "s2": {"x": 1, "y": 2}}) == json_etag(
        {"s2": {"y": 2, "x": 1}, "a": 1}
    )
    assert json_etag({"a": 1}) != json_etag({"a": 2})
    assert json_etag(None) == json_etag({})
    assert json_etag({}).startswith('"') and json_etag({}).endswith('"')


@pytest.mark.parametrize("kind", ["asset", "sensor"])
@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_get_sends_an_etag_that_changes_with_the_attributes(
    client, setup_api_fresh_test_data, requesting_user, fresh_db, kind
):
    entity = get_entity(fresh_db, kind)
    first = get(client, kind, entity.id)
    assert first.status_code == 200
    etag = first.headers.get("ETag")
    # The ETag is of what GET returns (flask-json adds the status field to the body).
    assert etag == json_etag({k: v for k, v in first.json.items() if k != "status"})

    patched = patch_attributes(client, kind, entity.id, {"s2": {"node-id": "n1"}})
    assert patched.status_code == 200
    assert patched.headers.get("ETag") not in (None, etag)
    assert get(client, kind, entity.id).headers.get("ETag") == patched.headers["ETag"]


@pytest.mark.parametrize("kind", ["asset", "sensor"])
@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_patch_with_a_matching_if_match_updates(
    client, setup_api_fresh_test_data, requesting_user, fresh_db, kind
):
    entity = get_entity(fresh_db, kind)
    etag = get(client, kind, entity.id).headers["ETag"]
    response = patch_attributes(
        client, kind, entity.id, {"s2": {"node-id": "n1"}}, if_match=etag
    )
    assert response.status_code == 200
    assert stored_attributes(fresh_db, kind, entity.id) == {"s2": {"node-id": "n1"}}


@pytest.mark.parametrize("kind", ["asset", "sensor"])
@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_patch_with_a_stale_if_match_is_refused(
    client, setup_api_fresh_test_data, requesting_user, fresh_db, kind
):
    """Two clients read the same attributes; the second to write gets a 412 rather than overwriting the first one's change."""
    entity = get_entity(fresh_db, kind)
    etag_read_by_both = get(client, kind, entity.id).headers["ETag"]

    first = patch_attributes(
        client, kind, entity.id, {"s2": {"node-id": "n1"}}, if_match=etag_read_by_both
    )
    assert first.status_code == 200

    second = patch_attributes(
        client, kind, entity.id, {"other": {"x": 1}}, if_match=etag_read_by_both
    )
    assert second.status_code == 412
    assert second.json["status"] == "PRECONDITION_FAILED"
    assert first.headers["ETag"] in second.json["message"]
    assert stored_attributes(fresh_db, kind, entity.id) == {"s2": {"node-id": "n1"}}


@pytest.mark.parametrize("kind", ["asset", "sensor"])
@pytest.mark.parametrize("if_match", [None, "*"])
@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_patch_without_if_match_or_with_a_star_updates_as_before(
    client, setup_api_fresh_test_data, requesting_user, fresh_db, kind, if_match
):
    entity = get_entity(fresh_db, kind)
    patch_attributes(client, kind, entity.id, {"s2": {"node-id": "n1"}})
    response = patch_attributes(
        client, kind, entity.id, {"other": {"x": 1}}, if_match=if_match
    )
    assert response.status_code == 200
    assert stored_attributes(fresh_db, kind, entity.id) == {"other": {"x": 1}}


@pytest.mark.parametrize("kind", ["asset", "sensor"])
@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_patch_with_the_weak_form_of_the_etag_updates(
    client, setup_api_fresh_test_data, requesting_user, fresh_db, kind
):
    """A proxy that compresses responses sends the ETag on as W/"...": the weak form names the same attributes."""
    entity = get_entity(fresh_db, kind)
    etag = get(client, kind, entity.id).headers["ETag"]
    response = patch_attributes(
        client, kind, entity.id, {"s2": {"node-id": "n1"}}, if_match=f"W/{etag}"
    )
    assert response.status_code == 200
    stale = patch_attributes(
        client, kind, entity.id, {"other": {"x": 1}}, if_match=f"W/{etag}"
    )
    assert stale.status_code == 412
    assert stored_attributes(fresh_db, kind, entity.id) == {"s2": {"node-id": "n1"}}


@pytest.mark.parametrize("kind", ["asset", "sensor"])
@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_etag_covers_the_whole_resource(
    client, setup_api_fresh_test_data, requesting_user, fresh_db, kind
):
    """Changing the name alone changes the ETag, so a name change with a stale If-Match gets a 412."""
    entity = get_entity(fresh_db, kind)
    etag_read_by_both = get(client, kind, entity.id).headers["ETag"]

    renamed = patch_fields(
        client, kind, entity.id, {"name": "renamed"}, if_match=etag_read_by_both
    )
    assert renamed.status_code == 200
    assert renamed.headers["ETag"] != etag_read_by_both
    assert get(client, kind, entity.id).headers["ETag"] == renamed.headers["ETag"]

    stale = patch_fields(
        client, kind, entity.id, {"name": "renamed again"}, if_match=etag_read_by_both
    )
    assert stale.status_code == 412
    assert stale.json["status"] == "PRECONDITION_FAILED"
    assert stored_name(fresh_db, kind, entity.id) == "renamed"


def audit_events(fresh_db, kind: str, entity_id: int) -> list[str]:
    fresh_db.session.expire_all()
    model = GenericAsset if kind == "asset" else Sensor
    entity = fresh_db.session.get(model, entity_id)
    asset_id = entity.id if kind == "asset" else entity.generic_asset_id
    return list(
        fresh_db.session.scalars(
            select(AssetAuditLog.event).filter_by(affected_asset_id=asset_id)
        )
    )


@pytest.mark.parametrize("kind", ["asset", "sensor"])
@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_attribute_changes_are_audited_per_namespace(
    client, setup_api_fresh_test_data, requesting_user, fresh_db, kind
):
    """Adding, changing and removing a namespace each get an audit entry naming it, with its old and new value.

    An entry of over 500 characters is shortened in the middle, as any asset audit log entry is.
    """
    entity = get_entity(fresh_db, kind)
    prefix = "" if kind == "asset" else f"Updated sensor '{entity.name}': {entity.id}. "
    long_value = "x" * 1000  # longer than an audit entry holds
    # Keys in the order in which the database (JSONB) keeps them, as they come back from it.
    added = {"s2": {"long": long_value, "node-id": "n1"}, "steady": 1}
    changed = {"s2": {"long": long_value, "node-id": "n2"}, "steady": 1}
    removed = {"steady": 1}
    for attributes in (added, changed, removed):
        assert patch_attributes(client, kind, entity.id, attributes).status_code == 200

    events = audit_events(fresh_db, kind, entity.id)
    expected = [
        f"Updated attributes.s2, From: None, To: {added['s2']}",
        f"Updated attributes.s2, From: {added['s2']}, To: {changed['s2']}",
        f"Updated attributes.s2, From: {changed['s2']}, To: None",
    ]
    for entry in expected:
        assert len(prefix + entry) > 500
        shortened = truncate_string(prefix + entry, 500)
        assert " ... " in shortened and len(shortened) <= 500
        assert shortened in events, entry
    # The namespace that did not change after it was added is audited once, when it was added.
    assert len([event for event in events if "Updated attributes.steady" in event]) == 1


def get_namespace(client, kind: str, entity_id: int, namespace: str):
    return client.get(
        url_for(f"{ENDPOINTS[kind]}:fetch_one", id=entity_id, namespace=namespace)
    )


def patch_namespace(
    client,
    kind: str,
    entity_id: int,
    namespace: str,
    contents,
    if_match: str | None = None,
):
    headers = {"If-Match": if_match} if if_match is not None else {}
    return client.patch(
        url_for(f"{ENDPOINTS[kind]}:patch", id=entity_id, namespace=namespace),
        json=contents,
        headers=headers,
    )


@pytest.mark.parametrize("kind", ["asset", "sensor"])
@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_namespace_get_and_patch_touch_only_that_namespace(
    client, setup_api_fresh_test_data, requesting_user, fresh_db, kind
):
    entity = get_entity(fresh_db, kind)
    patch_attributes(client, kind, entity.id, {"other": {"x": 1}})
    name = stored_name(fresh_db, kind, entity.id)

    # A namespace that does not exist yet reads as {}, with its ETag, so a client can create it with If-Match.
    missing = get_namespace(client, kind, entity.id, "s2")
    assert missing.status_code == 200
    assert missing.json == {}
    assert missing.headers["ETag"] == json_etag({})

    patched = patch_namespace(
        client,
        kind,
        entity.id,
        "s2",
        {"node-id": "n1", "status": "on"},
        if_match=missing.headers["ETag"],
    )
    assert patched.status_code == 200
    assert patched.json == {"node-id": "n1", "status": "on"}
    assert patched.headers["ETag"] == json_etag({"node-id": "n1", "status": "on"})
    assert stored_attributes(fresh_db, kind, entity.id) == {
        "other": {"x": 1},
        "s2": {"node-id": "n1", "status": "on"},
    }
    assert stored_name(fresh_db, kind, entity.id) == name

    read = get_namespace(client, kind, entity.id, "s2")
    assert read.json == {"node-id": "n1", "status": "on"}
    assert read.headers["ETag"] == patched.headers["ETag"]
    assert [
        event
        for event in audit_events(fresh_db, kind, entity.id)
        if "Updated attributes.s2, From: None, To: {" in event
        and "'node-id': 'n1'" in event
        and "'status': 'on'" in event
    ]

    # Without the parameter, GET returns the whole asset or sensor, as before.
    whole = get(client, kind, entity.id)
    assert whole.json["name"] == name
    assert whole.headers["ETag"] != read.headers["ETag"]


@pytest.mark.parametrize("kind", ["asset", "sensor"])
@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_namespace_patch_with_a_stale_if_match_is_refused(
    client, setup_api_fresh_test_data, requesting_user, fresh_db, kind
):
    entity = get_entity(fresh_db, kind)
    etag_read_by_both = get_namespace(client, kind, entity.id, "s2").headers["ETag"]
    first = patch_namespace(
        client, kind, entity.id, "s2", {"node-id": "n1"}, if_match=etag_read_by_both
    )
    assert first.status_code == 200

    second = patch_namespace(
        client, kind, entity.id, "s2", {"node-id": "n2"}, if_match=etag_read_by_both
    )
    assert second.status_code == 412
    assert second.json["status"] == "PRECONDITION_FAILED"
    assert first.headers["ETag"] in second.json["message"]
    assert stored_attributes(fresh_db, kind, entity.id)["s2"] == {"node-id": "n1"}


@pytest.mark.parametrize("kind", ["asset", "sensor"])
@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_namespace_writes_to_two_namespaces_both_land(
    client, setup_api_fresh_test_data, requesting_user, fresh_db, kind
):
    """Two clients each read their own namespace, then both write: a change in another namespace does not make an ETag stale, and neither change is lost."""
    entity = get_entity(fresh_db, kind)
    s2_etag = get_namespace(client, kind, entity.id, "s2").headers["ETag"]
    other_etag = get_namespace(client, kind, entity.id, "other").headers["ETag"]

    s2 = patch_namespace(
        client, kind, entity.id, "s2", {"node-id": "n1"}, if_match=s2_etag
    )
    other = patch_namespace(
        client, kind, entity.id, "other", {"x": 1}, if_match=other_etag
    )
    assert (s2.status_code, other.status_code) == (200, 200)
    attributes = stored_attributes(fresh_db, kind, entity.id)
    assert attributes["s2"] == {"node-id": "n1"}
    assert attributes["other"] == {"x": 1}

    # The weak form of the namespace's ETag matches too.
    weak = patch_namespace(
        client,
        kind,
        entity.id,
        "s2",
        {"node-id": "n2"},
        if_match=f"W/{s2.headers['ETag']}",
    )
    assert weak.status_code == 200


@pytest.mark.parametrize("kind", ["asset", "sensor"])
@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_namespace_must_be_named(
    client, setup_api_fresh_test_data, requesting_user, fresh_db, kind
):
    entity = get_entity(fresh_db, kind)
    empty = get_namespace(client, kind, entity.id, "")
    assert empty.status_code == 422
    assert "namespace" in empty.json["message"]["query"]
    response = patch_namespace(client, kind, entity.id, " ", {"node-id": "n1"})
    assert response.status_code == 422
    assert "namespace" in response.json["message"]["query"]
    assert " " not in stored_attributes(fresh_db, kind, entity.id)


@pytest.mark.parametrize(
    "requesting_user", ["test_supplier_user_4@seita.nl"], indirect=True
)
def test_namespace_patch_has_the_same_permission_checks(
    client, setup_api_fresh_test_data, requesting_user, fresh_db
):
    """Only admins may update a sensor, with or without a namespace."""
    entity = get_entity(fresh_db, "sensor")
    before = stored_attributes(fresh_db, "sensor", entity.id)
    response = patch_namespace(client, "sensor", entity.id, "s2", {"node-id": "n1"})
    assert response.status_code == 403
    assert stored_attributes(fresh_db, "sensor", entity.id) == before
