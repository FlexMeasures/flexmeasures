"""A connector pairs with a running FlexMeasures over HTTP, checks in, and FlexMeasures manages it by way of those check-ins."""

from __future__ import annotations

import json
import re
import threading
import time
from datetime import timedelta

import pytest
import requests
from flask import current_app

from flexmeasures.data import db
from flexmeasures.data.models.connector_registrations import ConnectorRegistration
from flexmeasures.data.models.data_sources import DataSource
from flexmeasures.data.models.generic_assets import GenericAsset, GenericAssetType
from flexmeasures.data.models.time_series import Sensor
from flexmeasures.data.models.user import Account
from flexmeasures.data.services import connector_pairing
from flexmeasures.utils import connector_check_in
from flexmeasures.utils.time_utils import server_now
from flexmeasures.utils.connector_admin import ConnectorConfig, ConnectorUnavailable
from flexmeasures.utils.connector_check_in import (
    MAX_CHECK_IN_SIZE,
    CheckInAdminClient,
    ConnectorAnswerMissing,
    ConnectorNotConnected,
    attend,
    is_online,
    send_request,
)
from flexmeasures.api.connector_link.tests.stub_connector import API, StubConnector


@pytest.fixture
def link_server(fresh_db, setup_accounts_fresh_db, connector_link_server):
    """The test app served for a connector to check in with, on a fresh database with the test organisations."""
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


def admin_client(registration_id: int) -> CheckInAdminClient:
    return CheckInAdminClient(
        ConnectorConfig(
            name="Home CEM",
            slug="home-cem",
            admin_url="",
            registration_id=registration_id,
        ),
        answer_timeout=5,
    )


def wait_until(condition, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.05)
    return False


def test_pairs_checks_in_and_answers_admin_requests(link_server):
    registration_id, code = register()
    connector = StubConnector(link_server)
    assert connector.pair(code).status_code == 200
    assert not is_online(registration_id)
    connector.connect()
    try:
        assert is_online(registration_id)
        client = admin_client(registration_id)
        # What the connector reported is there without asking it.
        assert client.health()["endpoint_name"] == "Stub CEM"
        assert [d["name"] for d in client.devices()] == ["Stub heat pump"]
        assert client.pairing_attempts() == []
        assert client.pairing_candidates() is None
        assert connector.requests == []
        pairing = client.create_pairing_code()
        assert pairing["code"] == "flexmeasures-STUB1"
        assert [(r["method"], r["path"]) for r in connector.requests] == [
            ("POST", "/pairing-code")
        ]
    finally:
        connector.stop()


def test_field_names_on_the_wire_are_in_kebab_case(link_server, monkeypatch):
    """In what the connector and FlexMeasures send each other, reports and answers included."""
    names: set[str] = set()

    def collect(data):
        if isinstance(data, dict):
            for name, value in data.items():
                names.add(name)
                collect(value)
        elif isinstance(data, list):
            for item in data:
                collect(item)

    send = requests.Session.send

    def recording(session, request, **kwargs):
        response = send(session, request, **kwargs)
        if request.body:
            collect(json.loads(request.body))
        collect(response.json())
        return response

    monkeypatch.setattr(requests.Session, "send", recording)
    registration_id, code = register()
    connector = StubConnector(link_server)
    connector.pair(code)
    connector.connect()
    try:
        admin_client(registration_id).create_pairing_code()
    finally:
        connector.stop()
    connector._post("/session/api-token", connector.store["access_token"])
    assert {
        "client-challenge",
        "server-response",
        "pending-token",
        "api-token-max-age",
        "next-check-in",
        "node-id",
        "qr-svg",
    } <= names
    assert [name for name in names if "_" in name] == []


def test_whoever_waits_for_an_answer_finds_the_state_after_it(link_server, monkeypatch):
    """The page shows the devices right after unpairing one, so the unpaired one should not be among them anymore."""
    registration_id, code = register()
    connector = StubConnector(link_server)
    connector.pair(code)
    normal = connector.handle
    devices = [{"node-id": "one"}, {"node-id": "two"}]

    def handle(method, path, body):
        if (method, path) == ("DELETE", "/devices/one"):
            devices.pop(0)
            return 204, None
        if path == "/devices":
            return 200, list(devices)
        return normal(method, path, body)

    monkeypatch.setattr(connector, "handle", handle)
    connector.connect()
    try:
        client = admin_client(registration_id)
        client.unpair("one")
        assert [device["node_id"] for device in client.devices()] == ["two"]
    finally:
        connector.stop()


def test_the_server_says_when_to_check_in_again(link_server, monkeypatch):
    """Seldom while nobody needs the connector, and often once somebody opened its page."""
    monkeypatch.setitem(
        current_app.config,
        "FLEXMEASURES_CONNECTOR_CHECK_IN_INTERVAL",
        timedelta(seconds=10),
    )
    registration_id, code = register()
    connector = StubConnector(link_server)
    connector.pair(code)
    assert connector.check_in().json() == {"requests": [], "next-check-in": 10}
    attend(registration_id)
    assert connector.check_in().json() == {"requests": [], "next-check-in": 1}


def test_pairing_again_drops_what_the_connector_reported_before(link_server):
    registration_id, code = register()
    connector = StubConnector(link_server)
    connector.pair(code)
    connector.check_in()
    assert is_online(registration_id)
    registration = db.session.get(ConnectorRegistration, registration_id)
    db.session.refresh(registration)
    new_code = connector_pairing.new_installation_code(registration)
    db.session.commit()
    connector.pair(new_code.code)
    assert not is_online(registration_id)


def test_a_connector_which_stops_checking_in_counts_as_not_connected(
    link_server, monkeypatch
):
    registration_id, code = register()
    connector = StubConnector(link_server)
    connector.pair(code)
    monkeypatch.setattr(connector_check_in, "_online_ttl", lambda: 0.3)
    connector.check_in()
    assert is_online(registration_id)
    assert wait_until(lambda: not is_online(registration_id))
    with pytest.raises(ConnectorNotConnected):
        admin_client(registration_id).health()
    with pytest.raises(ConnectorNotConnected):
        admin_client(registration_id).create_pairing_code()


def test_a_request_nobody_waits_for_anymore_is_not_carried_out(link_server):
    """An admin who was told that the connector did not answer does not expect it to act later on."""
    registration_id, code = register()
    connector = StubConnector(link_server)
    connector.pair(code)
    connector.check_in()
    with pytest.raises(ConnectorNotConnected, match="did not get this request") as exc:
        send_request(registration_id, "POST", "/pairing-code", answer_timeout=0.1)
    assert not isinstance(exc.value, ConnectorAnswerMissing)
    assert connector.check_in().json()["requests"] == []


def test_a_request_which_was_picked_up_but_not_answered_may_have_been_carried_out(
    link_server,
):
    registration_id, code = register()
    connector = StubConnector(link_server)
    connector.pair(code)
    connector.check_in()
    outcome: list = []

    def ask():
        try:
            send_request(registration_id, "DELETE", "/devices/one", answer_timeout=1)
        except ConnectorNotConnected as exc:
            outcome.append(exc)

    waiting = threading.Thread(target=_in_app_context(ask))
    waiting.start()
    picked_up: list[dict] = []
    try:
        assert wait_until(
            lambda: picked_up.extend(connector.check_in().json()["requests"])
            or picked_up
        )
    finally:
        waiting.join(5)
    assert [type(exc) for exc in outcome] == [ConnectorAnswerMissing]
    # An answer which comes too late is not kept.
    connector.check_in([{"id": picked_up[0]["id"], "status": 204, "body": None}])
    for what in ("reply", "awaited", "unclaimed"):
        assert current_app.redis_connection.keys(f"*{what}*") == []


def test_a_connector_cannot_answer_for_another(link_server):
    registration_id, code = register("One")
    connector = StubConnector(link_server)
    connector.pair(code)
    connector.check_in()
    _, other_code = register("Other")
    other = StubConnector(link_server)
    other.pair(other_code)
    answers: list = []
    waiting = threading.Thread(
        target=_in_app_context(
            lambda: answers.append(send_request(registration_id, "POST", "/x"))
        )
    )
    waiting.start()
    try:
        requests_: list[dict] = []
        assert wait_until(
            lambda: requests_.extend(connector.check_in().json()["requests"])
            or requests_
        )
        answer = {"id": requests_[0]["id"], "status": 200}
        other.check_in([{**answer, "body": "forged"}])
        time.sleep(0.2)
        assert answers == []
        connector.check_in([{**answer, "body": "real"}])
    finally:
        waiting.join(5)
    assert answers == [(200, "real")]


def _in_app_context(function):
    app = current_app._get_current_object()

    def run():
        with app.app_context():
            function()

    return run


def test_a_transferred_connector_keeps_running(link_server):
    """When its asset moves to another organisation, the connector goes on recording data with the tokens it has, under the same data sources."""
    registration_id, code = register()
    connector = StubConnector(link_server)
    connector.pair(code)
    connector.connect()
    registration = db.session.get(ConnectorRegistration, registration_id)
    home, old = registration.asset, registration.account
    new = db.session.scalar(db.select(Account).filter(Account.id != old.id))
    left_behind = GenericAsset(
        name="Left behind", generic_asset_type=home.generic_asset_type, owner=old
    )
    sensors = [
        Sensor("power", generic_asset=asset, unit="kW", event_resolution=timedelta(0))
        for asset in (home, left_behind)
    ]
    db.session.add_all([left_behind, *sensors])
    db.session.commit()

    def record(sensor: Sensor, hour: int, **source) -> int:
        return connector.api(
            "POST",
            f"/api/v3_0/sensors/{sensor.id}/data",
            json={
                "start": f"2026-12-01T{hour:02}:00:00+01:00",
                "duration": "PT0H",
                "values": [1.0],
                "unit": "kW",
                **source,
            },
        ).status_code

    try:
        assert [record(sensor, 10) for sensor in sensors] == [200, 200]
        assert record(sensors[0], 12, **{"source-type": "forecaster"}) == 200
        tokens = dict(connector.store)
        home.owner = new
        connector_pairing.hand_over_connectors(home)
        db.session.commit()
        assert [record(sensor, 11) for sensor in sensors] == [200, 403]
        assert record(sensors[0], 13, **{"source-type": "forecaster"}) == 200
        assert admin_client(registration_id).create_pairing_code()["code"]
        assert connector.refusal is None
        assert connector.store == tokens
    finally:
        connector.stop()
    sources = db.session.scalars(
        db.select(DataSource).filter_by(user_id=registration.user_id)
    ).all()
    assert sorted(source.type for source in sources) == ["forecaster", "user"]
    assert [source.account for source in sources] == [new, new]


def request_auth_token(server: str, email: str, password: str, **fields):
    return requests.post(
        server + "/api/requestAuthToken",
        json={"email": email, "password": password, **fields},
        timeout=10,
    )


@pytest.mark.parametrize("transferred", [True, False])
def test_pairing_again_locks_out_a_password_of_an_earlier_installer(
    link_server, app, transferred
):
    """With the connector's API token, whoever ran it could give its user an email address of their own, and choose a password by way of that address."""
    registration_id, code = register()
    first = StubConnector(link_server)
    first.pair(code)
    first.start_session()
    registration = db.session.get(ConnectorRegistration, registration_id)
    user_id, home = registration.user_id, registration.asset
    email, password = "first-installer@seita.nl", "correct-horse-battery-staple-91"
    changed = first.api("PATCH", f"/api/v3_0/users/{user_id}", json={"email": email})
    assert changed.status_code == 200, changed.text
    with app.mail.record_messages() as outbox:
        requests.post(link_server + "/reset", json={"email": email}, timeout=10)
    link = re.search(r"/reset/([^\s\"'<>]+)", outbox[0].body).group(1)
    chosen = requests.post(
        f"{link_server}/reset/{link}",
        json={"password": password, "password_confirm": password},
        timeout=10,
    )
    assert chosen.status_code == 200, chosen.text
    granted = request_auth_token(
        link_server, email, password, **{"include-refresh-token": True}
    )
    assert granted.status_code == 200, granted.text
    # They ask for another link, too, to use later.
    with app.mail.record_messages() as outbox:
        requests.post(link_server + "/reset", json={"email": email}, timeout=10)
    unused_link = re.search(r"/reset/([^\s\"'<>]+)", outbox[0].body).group(1)

    db.session.rollback()
    if transferred:
        home.owner = db.session.scalar(
            db.select(Account).filter(Account.id != registration.account_id)
        )
        connector_pairing.hand_over_connectors(home)
    new_code = connector_pairing.new_installation_code(registration).code
    db.session.commit()
    second = StubConnector(link_server)
    assert second.pair(new_code).status_code == 200

    own_email = db.session.get(ConnectorRegistration, registration_id).user.email
    for address in (email, own_email):
        assert request_auth_token(link_server, address, password).status_code == 401
    assert own_email != email
    refreshed = requests.post(
        link_server + "/api/refreshAuthToken",
        json={"refresh-token": granted.json()["refresh-token"]},
        timeout=10,
    )
    assert refreshed.status_code == 401
    old_token = {"Authorization": granted.json()["auth_token"]}
    me = f"{link_server}/api/v3_0/users/{user_id}"
    assert requests.get(me, headers=old_token, timeout=10).status_code == 401
    late = requests.post(
        f"{link_server}/reset/{unused_link}",
        json={"password": password, "password_confirm": password},
        timeout=10,
    )
    assert late.status_code == 400
    # The new installation works, as the same user.
    second.start_session()
    assert second.api("GET", f"/api/v3_0/users/{user_id}").status_code == 200


def test_revoking_ends_the_check_ins_and_says_why(link_server):
    registration_id, code = register()
    connector = StubConnector(link_server)
    connector.pair(code)
    connector.connect()
    connector_pairing.revoke(db.session.get(ConnectorRegistration, registration_id))
    assert not is_online(registration_id)
    with pytest.raises(ConnectorUnavailable):
        admin_client(registration_id).health()
    assert wait_until(lambda: connector.refusal is not None)
    assert connector.refusal == "revoked"
    for path in ("/session/initiate", "/session/api-token"):
        refused = connector._post(path, connector.store["access_token"])
        assert (refused.status_code, refused.json()["error"]) == (401, "revoked")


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
        assert admin_client(registration_id).create_pairing_code()["code"]
        assert store["access_token"] != original
        assert "pending_token" not in store
    finally:
        restarted.stop()


def test_a_newer_session_ends_an_older_one(link_server):
    """A copy of a connector does not check in along with it."""
    _, code = register()
    first = StubConnector(link_server)
    first.pair(code)
    second = StubConnector(link_server, dict(first.store))
    first.connect()
    pending = first._post("/session/initiate", first.store["access_token"]).json()
    second.store["access_token"] = first.store["access_token"]
    assert second._post("/session/confirm", pending["pending-token"]).status_code == 200
    try:
        assert wait_until(lambda: first.refusal == "unauthorized")
    finally:
        first.stop()


def test_a_check_in_needs_an_access_token(link_server):
    for headers in ({}, {"Authorization": "Bearer forged"}):
        response = requests.post(
            link_server + API + "/check-in", json={}, headers=headers, timeout=5
        )
        assert response.status_code == 401


def test_pairing_over_http_refuses_a_relay(link_server):
    """A connector which dialled a relay computes its proofs for the relay's origin, and so refuses the real server's proof."""
    _, code = register()
    connector = StubConnector(link_server)
    with pytest.raises(ValueError):
        connector.pair(code, origin="https://relay.example")
    assert "access_token" not in connector.store


@pytest.mark.parametrize(
    "installation, error",
    [("NOPE22", "no_valid_installation_code"), ("NOPE\x00", "bad_request")],
)
def test_pairing_answers_errors_as_json(link_server, installation, error):
    response = requests.post(
        link_server + API + "/pairing/request",
        json={
            "installation": installation,
            "client-challenge": "Y2hhbGxlbmdlY2hhbGxlbmdlY2hhbGxlbmdl",
        },
        timeout=5,
    )
    assert response.status_code == 400
    assert response.json()["error"] == error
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
    assert renewed.json()["api-token-max-age"] > 0
    connector.store["api_token"] = renewed.json()["api-token"]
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
    pending = responses["/session/initiate"].json()["pending-token"]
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
        with pytest.raises(ConnectorUnavailable):
            admin_client(registration_id).health()
        with pytest.raises(ConnectorUnavailable):
            admin_client(registration_id).create_pairing_code()
    finally:
        connector.stop()


def test_a_check_in_which_makes_no_sense_does_no_harm(link_server):
    registration_id, code = register()
    connector = StubConnector(link_server)
    connector.pair(code)
    for body in (
        {},
        {"reports": None, "answers": None},
        {"reports": ["x"], "answers": {"x": 1}},
        {"reports": {"/health": 5, "/other": {}}, "answers": [None, {}, {"id": 5}]},
        {"answers": [{"id": "never-asked", "status": 200, "body": "x"}]},
    ):
        response = connector.check_in(**{"reports": {}, **body})
        assert response.status_code == 200, body
        assert response.json()["requests"] == []
        with pytest.raises(ConnectorUnavailable, match="did not report"):
            admin_client(registration_id).health()
    # An answer nobody asked for is not kept.
    keys = current_app.redis_connection.keys("*reply*")
    assert keys == []


def test_a_huge_check_in_is_refused_unread(link_server):
    registration_id, code = register()
    connector = StubConnector(link_server)
    connector.pair(code)
    response = connector.check_in(padding="x" * MAX_CHECK_IN_SIZE)
    assert (response.status_code, response.json()["error"]) == (413, "too_large")
    unsized = requests.post(
        link_server + API + "/check-in",
        headers={"Authorization": f"Bearer {connector.store['access_token']}"},
        data=iter([b"{}"]),
        timeout=5,
    )
    assert unsized.status_code == 411
    assert not is_online(registration_id)
