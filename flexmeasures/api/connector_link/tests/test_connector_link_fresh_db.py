"""A connector pairs with a running FlexMeasures over HTTP, dials in over the channel, and FlexMeasures manages it over that channel."""

from __future__ import annotations

import time
from datetime import timedelta

import pytest
import requests
from flask import current_app

from flexmeasures.data import db
from flexmeasures.data.models.connector_registrations import ConnectorRegistration
from flexmeasures.data.models.generic_assets import GenericAsset, GenericAssetType
from flexmeasures.data.models.user import Account
from flexmeasures.data.services import connector_pairing
from flexmeasures.utils.time_utils import server_now
from flexmeasures.utils.connector_admin import ConnectorConfig, ConnectorUnavailable
from flexmeasures.utils.connector_channel import (
    ChannelAdminClient,
    is_online,
)
from flexmeasures.api.connector_link.tests.stub_connector import API, StubConnector


@pytest.fixture
def link_server(fresh_db, setup_accounts_fresh_db, connector_link_server):
    """The test app served for a connector to dial in to, on a fresh database with the test organisations."""
    return connector_link_server


def register(name: str = "Home CEM") -> tuple[int, str]:
    account = db.session.execute(
        db.select(Account).filter_by(name="Test Prosumer Account")
    ).scalar_one()
    asset_type = db.session.execute(
        db.select(GenericAssetType).filter_by(name="building")
    ).scalar_one_or_none() or GenericAssetType(name="building")
    asset = GenericAsset(
        name=f"Site of {name}", generic_asset_type=asset_type, owner=account
    )
    db.session.add(asset)
    registration, code = connector_pairing.create_registration(name, asset)
    db.session.commit()
    return registration.id, code.code


def channel_client(registration_id: int) -> ChannelAdminClient:
    return ChannelAdminClient(
        ConnectorConfig(
            name="Home CEM",
            slug="home-cem",
            admin_url="channel",
            registration_id=registration_id,
        ),
        timeout=5,
    )


def wait_until(condition, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.05)
    return False


def test_pairs_dials_in_and_answers_admin_requests_over_the_channel(link_server):
    registration_id, code = register()
    connector = StubConnector(link_server)
    assert connector.pair(code).status_code == 200
    connector.connect()
    try:
        assert wait_until(lambda: is_online(registration_id))
        # The open channel holds no transaction (and so no locks) in the database.
        db.session.commit()
        assert (
            db.session.execute(
                db.text(
                    "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()"
                    " AND state = 'idle in transaction' AND pid <> pg_backend_pid()"
                )
            ).scalar()
            == 0
        )
        client = channel_client(registration_id)
        health = client.health()
        assert health["endpoint_name"] == "Stub CEM"
        assert [d["name"] for d in client.devices()] == ["Stub heat pump"]
        pairing = client.create_pairing_code()
        assert pairing["code"] == "flexmeasures-STUB1"
        assert connector.pairing_codes_issued == 1
        assert client.pairing_attempts() == []
        assert [(r["method"], r["path"]) for r in connector.requests][:3] == [
            ("GET", "/health"),
            ("GET", "/devices"),
            ("POST", "/pairing-code"),
        ]
    finally:
        connector.stop()


def test_revoking_closes_the_channel_and_invalidates_the_token(link_server):
    registration_id, code = register()
    connector = StubConnector(link_server)
    connector.pair(code)
    connector.connect()
    assert wait_until(lambda: is_online(registration_id))
    connector_pairing.revoke(db.session.get(ConnectorRegistration, registration_id))
    # Faster than the database backstop (every 5 s), so the kick in Redis is what closes it.
    assert connector.closed.wait(3)
    assert connector.close_reason == "revoked"
    assert wait_until(lambda: not is_online(registration_id))
    with pytest.raises(ConnectorUnavailable):
        channel_client(registration_id).health()
    refused = requests.post(
        link_server + API + "/session/initiate",
        headers={"Authorization": f"Bearer {connector.store['access_token']}"},
        timeout=5,
    )
    assert refused.status_code == 401


def test_a_revoke_reaches_the_channel_through_the_database_too(
    link_server, monkeypatch
):
    """Should the kick in Redis get lost, the worker holding the channel still notices the revoke in the database."""
    import flexmeasures.api.connector_link as link
    import flexmeasures.utils.connector_channel as channel

    registration_id, code = register()
    connector = StubConnector(link_server)
    connector.pair(code)
    original = link.serve_channel
    monkeypatch.setattr(
        link,
        "serve_channel",
        lambda ws, rid, still_paired: original(
            ws, rid, still_paired, db_check_interval=0.2
        ),
    )
    connector.connect()
    assert wait_until(lambda: is_online(registration_id))
    monkeypatch.setattr(channel, "kick", lambda registration_id: None)
    connector_pairing.revoke(db.session.get(ConnectorRegistration, registration_id))
    assert connector.closed.wait(5)


def test_the_token_rotation_survives_a_crash_after_confirming(link_server):
    """The daemon stored its pending token, FlexMeasures confirmed it, and the daemon died before noting so: it still gets in."""
    registration_id, code = register()
    store: dict = {}
    first = StubConnector(link_server, store)
    first.pair(code)
    original = store["access_token"]
    first.start_session(crash_after_confirm=True)
    assert store["pending_token"]
    restarted = StubConnector(link_server, store)
    restarted.connect()
    try:
        assert wait_until(lambda: is_online(registration_id))
        assert channel_client(registration_id).health()["status"] == "ok"
        assert store["access_token"] != original
        assert "pending_token" not in store
    finally:
        restarted.stop()


def test_a_newer_session_replaces_an_older_one(link_server):
    registration_id, code = register()
    store: dict = {}
    first = StubConnector(link_server, store)
    first.pair(code)
    first.connect()
    assert wait_until(lambda: is_online(registration_id))
    second = StubConnector(link_server, store)
    second.connect()
    try:
        assert first.closed.wait(5)
        assert first.close_reason == "replaced"
        assert channel_client(registration_id).health()["status"] == "ok"
        assert second.requests and not first.requests
    finally:
        second.stop()


def test_the_channel_needs_a_connection_token(link_server):
    handshake = {
        "Upgrade": "websocket",
        "Connection": "Upgrade",
        "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ==",
        "Sec-WebSocket-Version": "13",
    }
    for headers in ({}, {"Authorization": "Bearer forged"}):
        response = requests.get(
            link_server + API + "/channel", headers={**handshake, **headers}, timeout=5
        )
        assert response.status_code == 401


def test_pairing_over_http_refuses_a_relay(link_server):
    """A connector which dialled a relay computes its proofs for the relay's origin, and so refuses the real server's proof."""
    _, code = register()
    connector = StubConnector(link_server)
    with pytest.raises(ValueError):
        connector.pair(code, origin="https://relay.example")
    assert "access_token" not in connector.store


def test_pairing_answers_errors_as_json(link_server):
    response = requests.post(
        link_server + API + "/pairing/request",
        json={
            "installation": "NOPE22",
            "client_challenge": "Y2hhbGxlbmdlY2hhbGxlbmdlY2hhbGxlbmdl",
        },
        timeout=5,
    )
    assert response.status_code == 400
    assert response.json()["error"] == "no_valid_installation_code"
    assert current_app.config["FLEXMEASURES_CONNECTOR_LINK_ORIGIN"] == link_server


def test_a_session_hands_out_an_api_token_for_the_connectors_user(link_server):
    registration_id, code = register()
    connector = StubConnector(link_server)
    connector.pair(code)
    connector.start_session()
    user = db.session.get(ConnectorRegistration, registration_id).user
    me = connector.api("GET", f"/api/v3_0/users/{user.id}")
    assert me.status_code == 200, me.text
    renewed = requests.post(
        link_server + API + "/session/api-token",
        headers={"Authorization": f"Bearer {connector.store['access_token']}"},
        timeout=5,
    )
    assert renewed.status_code == 200
    assert renewed.json()["api_token_max_age"] > 0
    connector.store["api_token"] = renewed.json()["api_token"]
    assert connector.api("GET", f"/api/v3_0/users/{user.id}").status_code == 200

    connector_pairing.revoke(db.session.get(ConnectorRegistration, registration_id))
    assert connector.api("GET", f"/api/v3_0/users/{user.id}").status_code == 401
    assert (
        requests.post(
            link_server + API + "/session/api-token",
            headers={"Authorization": f"Bearer {connector.store['access_token']}"},
            timeout=5,
        ).status_code
        == 401
    )


def test_token_responses_are_not_cached(link_server):
    """Every response which carries a token tells browsers and proxies not to store it."""
    _, code = register()
    connector = StubConnector(link_server)
    responses = {"/pairing/finalize": connector.pair(code)}
    responses["/session/initiate"] = connector._post(
        "/session/initiate", connector.store["access_token"]
    )
    pending = responses["/session/initiate"].json()["pending_token"]
    responses["/session/confirm"] = connector._post("/session/confirm", pending)
    responses["/session/api-token"] = connector._post("/session/api-token", pending)
    for path, response in responses.items():
        assert response.status_code == 200, (path, response.text)
        assert response.headers.get("Cache-Control") == "no-store", path
        assert response.headers.get("Pragma") == "no-cache", path


def test_an_idle_access_token_is_refused_with_a_hint_to_pair_again(link_server):
    registration_id, code = register()
    connector = StubConnector(link_server)
    connector.pair(code)
    registration = db.session.get(ConnectorRegistration, registration_id)
    registration.access_token_used_at = (
        server_now()
        - current_app.config["FLEXMEASURES_CONNECTOR_ACCESS_TOKEN_MAX_IDLE"]
        - timedelta(minutes=1)
    )
    db.session.commit()
    refused = connector._post("/session/api-token", connector.store["access_token"])
    assert refused.status_code == 401
    assert refused.json()["error"] == "access_token_expired"
    assert "pair again" in refused.json()["message"]


def test_a_connector_adds_an_asset_for_its_device_as_its_user(link_server):
    """The connector's user may add the asset of a device below the connector's asset, but not in another organisation."""
    registration_id, code = register()
    connector = StubConnector(link_server)
    connector.pair(code)
    connector.start_session()
    registration = db.session.get(ConnectorRegistration, registration_id)
    device = {
        "name": "Heat pump",
        "generic_asset_type_id": registration.asset.generic_asset_type_id,
        "parent_asset_id": registration.asset_id,
        "account_id": registration.account_id,
    }
    added = connector.api("POST", "/api/v3_0/assets", json=device)
    assert added.status_code == 201, added.text
    other = db.session.scalar(
        db.select(Account).filter(Account.id != registration.account_id)
    )
    elsewhere = {"name": "Not mine", "account_id": other.id, "parent_asset_id": None}
    refused = connector.api("POST", "/api/v3_0/assets", json={**device, **elsewhere})
    assert refused.status_code == 403


@pytest.mark.parametrize(
    "answer",
    [
        ("200", {"status": "ok"}),
        (None, None),
        (True, {"status": "ok"}),
        (200, ["not", "an", "object"]),
        (200, None),
        (999, "nonsense"),
    ],
)
def test_a_nonsensical_answer_counts_as_no_answer(link_server, monkeypatch, answer):
    """An organisation runs its connector itself, so whatever that answers should not make the pages fail."""
    registration_id, code = register()
    connector = StubConnector(link_server)
    connector.pair(code)
    monkeypatch.setattr(connector, "handle", lambda method, path, body: answer)
    connector.connect()
    try:
        assert wait_until(lambda: is_online(registration_id))
        with pytest.raises(ConnectorUnavailable):
            channel_client(registration_id).health()
    finally:
        connector.stop()


def test_frames_which_make_no_sense_are_ignored_and_a_huge_one_closes_the_channel(
    link_server,
):
    registration_id, code = register()
    connector = StubConnector(link_server)
    connector.pair(code)
    connector.connect()
    try:
        assert wait_until(lambda: is_online(registration_id))
        for frame in ("no JSON", "[]", '{"type": "response", "id": 5}', "{}"):
            connector.ws.send(frame)
        assert channel_client(registration_id).health()["status"] == "ok"
        connector.ws.send(
            "x" * (current_app.config["SOCK_SERVER_OPTIONS"]["max_message_size"] + 1)
        )
        assert connector.closed.wait(5)
        assert wait_until(lambda: not is_online(registration_id))
    finally:
        connector.stop()
