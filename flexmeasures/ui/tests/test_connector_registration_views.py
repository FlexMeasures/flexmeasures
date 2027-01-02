"""Registering a connector on the Connectors page of an asset, managing it by way of its check-ins, and removing it."""

from __future__ import annotations

import re
import time

import pytest

from flexmeasures.api.connector_link.tests.stub_connector import StubConnector
from flexmeasures.data import db
from flexmeasures.data.models.audit_log import AssetAuditLog
from flexmeasures.data.models.connector_registrations import ConnectorRegistration
from flexmeasures.data.models.generic_assets import GenericAsset
from flexmeasures.data.services import connector_pairing
from flexmeasures.data.services.announced_devices import (
    announce_devices,
    approve_device,
)
from flexmeasures.ui.tests.test_connector_views import asset_url, post_form
from flexmeasures.ui.tests.utils import login, logout
from flexmeasures.utils import connector_check_in
from flexmeasures.utils.connector_check_in import (
    KEY_PREFIX,
    ConnectorAnswerMissing,
    ConnectorNotConnected,
    check_in,
    is_online,
)

CODE = re.compile(r"FMC-[0-9A-Z]{6}(?:-[0-9A-Z]{5}){4}")


@pytest.fixture(scope="module")
def homes(db, setup_accounts, setup_generic_asset_types) -> dict[str, GenericAsset]:
    """An asset of the Prosumer organisation, one of the Supplier organisation, and a public one."""
    assets = {
        name: GenericAsset(
            name=f"Home of {name}",
            generic_asset_type=setup_generic_asset_types["battery"],
            owner=setup_accounts.get(name),
        )
        for name in ("Prosumer", "Supplier", "nobody")
    }
    db.session.add_all(assets.values())
    db.session.commit()
    return assets


@pytest.fixture
def home(homes) -> GenericAsset:
    return homes["Prosumer"]


@pytest.fixture
def as_admin_reader(client):
    login(client, "test_admin_reader_user@seita.nl", "testtest")
    yield
    logout(client)


def wait_until(condition, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.05)
    return False


def register(client, asset, name: str, **kwargs):
    return post_form(
        client,
        "/connectors/register",
        data={"name": name, "asset_id": asset.id},
        **kwargs,
    )


def registration_named(name: str) -> ConnectorRegistration | None:
    return db.session.execute(
        db.select(ConnectorRegistration).filter_by(name=name)
    ).scalar_one_or_none()


def test_organisation_admins_register_a_connector_and_see_its_code_once(
    client, home, connector_link_server, as_prosumer_account_admin
):
    page = client.get(asset_url(home)).get_data(as_text=True)
    assert 'id="registerConnector"' in page
    assert "Add one below" in page
    assert "Ask the host" not in page and "Ask an admin" not in page

    response = register(client, home, "Home CEM A")
    assert response.status_code == 200
    shown = response.get_data(as_text=True)
    code = CODE.search(shown).group(0)
    assert connector_link_server in shown
    assert "connector connector" not in shown
    registration = registration_named("Home CEM A")
    assert registration.asset == home
    assert registration.account == home.owner

    page = client.get(asset_url(home)).get_data(as_text=True)
    assert "Home CEM A" in page and "awaiting installation" in page
    assert code not in page

    response = post_form(
        client, f"/connectors/{registration.slug}/installation-code?origin=asset"
    )
    new_code = CODE.search(response.get_data(as_text=True)).group(0)
    assert new_code != code


def test_a_refused_name_is_explained_on_the_page(
    client, home, connector_link_server, as_prosumer_account_admin
):
    register(client, home, "Home CEM twice")
    page = register(client, home, "home cem TWICE").get_data(as_text=True)
    assert "already has a connector named" in page
    assert not CODE.search(page)


def test_managing_and_removing_a_connector(
    client, home, connector_link_server, as_prosumer_account_admin
):
    page = register(client, home, "Home CEM B").get_data(as_text=True)
    connector = StubConnector(connector_link_server)
    assert connector.pair(CODE.search(page).group(0)).status_code == 200
    connector.connect()
    registration = registration_named("Home CEM B")
    db.session.refresh(registration)
    slug = registration.slug
    try:
        assert is_online(registration.id)
        page = client.get(asset_url(home)).get_data(as_text=True)
        assert "Stub CEM" in page
        assert "Stub heat pump" in page
        assert "Last check-in:" in page
        # Both buttons say how long the connector may take: the one for a pairing code, and the one to unpair the device.
        assert page.count("data-check-in-interval=") == 2
        page = post_form(client, f"/connectors/{slug}/pairing-code").get_data(
            as_text=True
        )
        assert "flexmeasures-STUB1" in page

        response = post_form(client, f"/connectors/{slug}/revoke?origin=asset")
        assert response.status_code == 302
        assert response.headers["Location"].endswith(asset_url(home))
        assert wait_until(lambda: connector.refusal == "revoked")
    finally:
        connector.stop()
    # The first page shows the message on the removal, which names the connector.
    client.get(asset_url(home))
    assert "Home CEM B" not in client.get(asset_url(home)).get_data(as_text=True)


def test_a_connector_which_is_not_connected_says_so_without_a_problem(
    client, home, connector_link_server, as_prosumer_account_admin
):
    page = register(client, home, "Home CEM offline").get_data(as_text=True)
    StubConnector(connector_link_server).pair(CODE.search(page).group(0))
    db.session.refresh(registration_named("Home CEM offline"))
    page = client.get(asset_url(home)).get_data(as_text=True)
    card = page.split("Home CEM offline")[1]
    assert "not connected" in card
    assert "alert-warning" not in page
    assert "Last check-in:" not in page


@pytest.mark.parametrize(
    "error, logged",
    [(ConnectorAnswerMissing, True), (ConnectorNotConnected, False)],
)
@pytest.mark.parametrize(
    "action, event",
    [
        ("pairing-code", "Asked for a pairing code"),
        ("devices/one/unpair", "Asked to unpair device one"),
        ("candidates/one/pair", "Sent a pairing code for device one"),
    ],
)
def test_the_audit_log_tells_what_may_have_been_done_without_an_answer(
    client,
    home,
    registered,
    as_prosumer_account_admin,
    monkeypatch,
    action,
    event,
    error,
    logged,
):
    """But not what the connector never got to hear of."""

    def unanswered(*args, **kwargs):
        raise error("connector", "This is what happened.")

    monkeypatch.setattr(connector_check_in, "send_request", unanswered)

    def events() -> list[str]:
        return [
            record.event
            for record in db.session.scalars(
                db.select(AssetAuditLog).filter_by(affected_asset_id=home.id)
            )
            if record.event.startswith(event) and registered.name in record.event
        ]

    before = len(events())
    response = post_form(
        client,
        f"/connectors/{registered.slug}/{action}",
        data={"pairing_code": "123"},
        follow_redirects=True,
    )
    assert "This is what happened." in response.get_data(as_text=True)
    assert len(events()) - before == logged
    if logged:
        assert "may not have been carried out" in events()[-1]


def test_devices_without_a_node_id_do_not_break_the_page(
    client, home, connector_link_server, as_prosumer_account_admin, monkeypatch
):
    page = register(client, home, "Home CEM odd").get_data(as_text=True)
    connector = StubConnector(connector_link_server)
    connector.pair(CODE.search(page).group(0))
    normal = connector.handle

    def handle(method, path, body):
        if path in ("/devices", "/pairing-candidates"):
            return 200, [{}, {"node-id": None}, {"node-id": 5}, {"node-id": "fine"}]
        return normal(method, path, body)

    monkeypatch.setattr(connector, "handle", handle)
    connector.connect()
    try:
        response = client.get(asset_url(home))
        assert response.status_code == 200
        assert "fine" in response.get_data(as_text=True)
    finally:
        connector.stop()


@pytest.mark.parametrize(
    "odd",
    [
        {"last-seen": "0001-01-01T00:00:00Z"},
        {"paired-at": "9999-12-31T23:59:59Z"},
        {"asset-id": float("inf")},
        {"asset-id": "none"},
        {"name": "half a character: \ud800"},
    ],
    ids=lambda odd: next(iter(odd.items()))[0],
)
def test_odd_values_do_not_break_the_page(
    client, home, connector_link_server, as_prosumer_account_admin, odd
):
    """An organisation could otherwise not even remove such a connector, as the button for that is on the same page."""
    registration, _ = connector_pairing.create_registration("Home CEM odd value", home)
    registration.status = "paired"
    db.session.commit()
    ok = {"status": 200, "body": {"status": "ok"}}
    devices = {"status": 200, "body": [{"node-id": "fine", **odd}]}
    try:
        check_in(registration.id, {"reports": {"/health": ok, "/devices": devices}})
        response = client.get(asset_url(home))
        assert response.status_code == 200
        page = response.get_data(as_text=True)
        assert "fine" in page and "Remove connector" in page
    finally:
        connector_pairing.revoke(registration)


# --- who may do what -----------------------------------------------------------------------------------------------


@pytest.fixture
def registered(home, connector_link_server) -> ConnectorRegistration:
    """A connector of the Prosumer organisation, whose installation code nobody used yet."""
    registration, _ = connector_pairing.create_registration("Home CEM guarded", home)
    db.session.commit()
    yield registration
    if registration.status != "revoked":
        connector_pairing.revoke(registration)


@pytest.mark.parametrize("action", ["installation-code", "revoke", "pairing-code"])
@pytest.mark.parametrize(
    "user", ["as_prosumer_user1", "as_supplier_account_admin", "as_admin_reader"]
)
def test_others_may_not_act(client, request, registered, user, action):
    if user == "as_supplier_account_admin":
        login(client, "test_supplier_user_4@seita.nl", "testtest")
    else:
        request.getfixturevalue(user)
    key = registered.installation_key
    response = post_form(client, f"/connectors/{registered.slug}/{action}")
    assert response.status_code == 403
    db.session.refresh(registered)
    assert registered.status == "awaiting_installation"
    assert registered.installation_key == key
    logout(client)


def test_members_see_the_connector_but_no_buttons(
    client, home, registered, as_prosumer_user1
):
    page = client.get(asset_url(home)).get_data(as_text=True)
    assert "Home CEM guarded" in page
    assert "/installation-code" not in page and "/revoke" not in page
    assert 'id="registerConnector"' not in page


@pytest.mark.parametrize(
    "whose, status", [("Supplier", 403), ("nobody", 403), (None, 403)]
)
def test_no_registering_for_assets_one_may_not_manage(
    client, homes, connector_link_server, as_prosumer_account_admin, whose, status
):
    """An asset which does not exist gets the same answer as one of another organisation."""
    asset_id = homes[whose].id if whose else 999999
    response = post_form(
        client, "/connectors/register", data={"name": "Sneaky", "asset_id": asset_id}
    )
    assert response.status_code == status
    assert registration_named("Sneaky") is None


def test_members_may_not_register(
    client, home, connector_link_server, as_prosumer_user1
):
    assert register(client, home, "By a member").status_code == 403
    assert registration_named("By a member") is None


def test_registering_and_removing_need_a_csrf_token(
    client, home, registered, as_prosumer_account_admin
):
    data = {"name": "No token", "asset_id": home.id}
    assert client.post("/connectors/register", data=data).status_code == 400
    for action in ("installation-code", "revoke"):
        path = f"/connectors/{registered.slug}/{action}"
        assert client.post(path).status_code == 400
    assert registration_named("No token") is None


def test_a_server_connectors_cannot_dial_offers_no_registration(
    client, app, home, as_prosumer_account_admin
):
    assert not app.config["FLEXMEASURES_CONNECTOR_LINK_ORIGIN"]
    page = client.get(asset_url(home)).get_data(as_text=True)
    assert 'id="registerConnector"' not in page
    page = register(client, home, "Too early").get_data(as_text=True)
    assert "cannot pair with this server" in page
    assert registration_named("Too early") is None


def test_no_registering_for_a_public_asset(
    client, homes, connector_link_server, as_admin
):
    public = homes["nobody"]
    page = client.get(asset_url(public)).get_data(as_text=True)
    assert 'id="registerConnector"' not in page
    page = register(client, public, "For everybody").get_data(as_text=True)
    assert "public asset" in page
    assert registration_named("For everybody") is None


# --- platform admins -----------------------------------------------------------------------------------------------


def test_platform_admins_find_registered_connectors_without_waiting_for_them(
    client, home, registered, as_admin, monkeypatch
):
    """The list does not ask registered connectors anything, so a slow one cannot hold it up."""

    def no_request(*args, **kwargs):
        raise AssertionError("The list asked a registered connector.")

    monkeypatch.setattr(
        "flexmeasures.utils.connector_check_in.send_request", no_request
    )
    registered.status = "paired"
    db.session.commit()
    page = client.get("/connectors").get_data(as_text=True)
    assert (
        'href="/connectors"' in page
    )  # the menu item, without any configured connector
    row = page.split(f'href="/connectors/{registered.slug}"')[1].split("</tr>")[0]
    assert "not connected" in row
    assert f'href="{asset_url(home)}"' in row


def test_platform_admins_manage_a_registered_connector_on_its_own_page(
    client, home, registered, as_admin
):
    url = f"/connectors/{registered.slug}"
    page = client.get(url).get_data(as_text=True)
    assert "awaiting installation" in page
    # The breadcrumb leads back to the connector's asset
    breadcrumb = page.split('<ol class="breadcrumb')[1].split("</ol>")[0]
    assert f'href="/assets/{home.id}"' in breadcrumb
    # Without a button for a pairing code, no empty slot narrows the other button
    buttons = page.split('<div class="header-action-button')[1].split("col-md-8")[0]
    assert buttons.count("<div>") == 1
    page = post_form(client, url + "/installation-code").get_data(as_text=True)
    assert CODE.search(page)
    response = post_form(client, url + "/revoke")
    assert response.headers["Location"].endswith("/connectors")
    assert client.get(url).status_code == 404


@pytest.mark.parametrize(
    "user, attended",
    [("as_prosumer_account_admin", True), ("as_prosumer_user1", False)],
)
def test_opening_the_page_has_the_connector_check_in_more_often(
    client, app, request, home, registered, user, attended
):
    """Only for whoever may ask something of the connector."""
    request.getfixturevalue(user)
    registered.status = "paired"
    db.session.commit()
    client.get(asset_url(home))
    key = f"{KEY_PREFIX}:{registered.id}:attention"
    assert bool(app.redis_connection.exists(key)) is attended


@pytest.fixture
def announced(home, setup_generic_asset_types):
    """A connector on the home of the Prosumer organisation, which announced two chargers."""
    registration, _ = connector_pairing.create_registration("Home CEM chargers", home)
    registration.status = "paired"
    db.session.flush()
    devices = announce_devices(
        registration,
        [
            {
                "protocol": "ocpp",
                "identifier": f"CP00{i}",
                "details": {"vendor": "<b>ACME</b>"},
                "template": {
                    "asset-type": "battery",
                    "name": f"Charger {i}",
                    "sensors": [
                        {"name": "power", "unit": "kW", "event-resolution": "PT15M"}
                    ],
                },
            }
            for i in (1, 2)
        ],
    )
    db.session.commit()
    yield registration, devices
    db.session.rollback()
    for device in devices:
        if device.asset is not None:
            db.session.delete(device.asset)
        db.session.delete(device)
    connector_pairing.revoke(registration)


def test_organisation_admins_approve_and_reject_announced_devices(
    client, home, announced, as_prosumer_account_admin
):
    registration, (one, two) = announced
    page = client.get(asset_url(home)).get_data(as_text=True)
    assert "Waiting for approval" in page
    assert "Charger 1" in page and "ocpp CP001" in page
    assert "vendor: &lt;b&gt;ACME&lt;/b&gt;" in page
    url = f"/connectors/{registration.slug}/announced-devices"

    # The name of the home's other device is taken.
    post_form(client, f"{url}/{one.id}/approve?origin=asset", data={"name": "Garage 1"})
    page = post_form(
        client, f"{url}/{two.id}/approve?origin=asset", data={"name": "Garage 1"}
    ).get_data(as_text=True)
    assert "Give this one another name" in page
    assert one.asset.name == "Garage 1"
    assert one.asset.parent_asset == home
    assert two.status == "pending"

    response = post_form(client, f"{url}/{two.id}/reject?origin=asset")
    assert response.status_code == 302
    page = client.get(asset_url(home)).get_data(as_text=True)
    assert "ocpp CP001" not in page
    assert "ocpp CP002" in page and ">rejected<" in page
    assert f"{two.id}/approve" in page and f"{two.id}/reject" not in page
    event = db.session.scalars(
        db.select(AssetAuditLog)
        .filter_by(affected_asset_id=home.id)
        .order_by(AssetAuditLog.id.desc())
    ).first()
    assert event.event.startswith("Rejected ocpp device 'CP002'")
    assert event.active_user_name


@pytest.mark.parametrize("parent_id", ["9" * 5, "9" * 12, "garage"])
def test_a_device_does_not_go_elsewhere_when_the_picked_asset_is_gone(
    client, home, announced, as_prosumer_account_admin, parent_id
):
    registration, (device, _) = announced
    page = post_form(
        client,
        f"/connectors/{registration.slug}/announced-devices/{device.id}/approve",
        data={"name": "Garage 1", "parent_asset_id": parent_id},
    )
    assert "Pick another one" in page.get_data(as_text=True)
    assert device.status == "pending"


def test_the_page_says_so_when_a_device_gets_an_earlier_asset_back(
    client, home, announced, as_prosumer_account_admin
):
    registration, (device, _) = announced
    asset = approve_device(device, name="Driveway")
    registration.status = "revoked"
    replacement, _ = connector_pairing.create_registration("New CEM", home)
    [again] = announce_devices(
        replacement,
        [
            {
                "protocol": device.protocol,
                "identifier": device.identifier,
                "details": {},
                "template": device.template,
            }
        ],
    )
    db.session.commit()
    url = f"/connectors/{replacement.slug}/announced-devices/{again.id}/approve?origin=asset"
    assert post_form(client, url, data={"name": "Front"}).status_code == 302
    page = client.get(asset_url(home)).get_data(as_text=True)
    assert again.asset == asset
    assert f"earlier connector: Driveway, under {home.name}" in page
    connector_pairing.revoke(replacement)


def test_organisation_admins_let_a_connector_add_devices_without_asking(
    client, home, announced, as_prosumer_account_admin
):
    registration, _ = announced
    url = f"/connectors/{registration.slug}/device-approval?origin=asset"
    assert "Add devices without asking" in client.get(asset_url(home)).get_data(
        as_text=True
    )
    post_form(client, url, data={"automatic": "1"})
    assert registration.approves_devices_automatically
    assert "Ask before adding devices" in client.get(asset_url(home)).get_data(
        as_text=True
    )
    post_form(client, url, data={"automatic": "0"})
    assert not registration.approves_devices_automatically


def test_a_device_is_only_found_with_its_own_connector(
    client, home, announced, as_prosumer_account_admin
):
    registration, (device, _) = announced
    other, _ = connector_pairing.create_registration("Home CEM without devices", home)
    db.session.commit()
    for slug, device_id in ((other.slug, device.id), (registration.slug, "9" * 12)):
        response = post_form(
            client, f"/connectors/{slug}/announced-devices/{device_id}/approve"
        )
        assert response.status_code == 404
    assert device.status == "pending"


def test_others_do_not_approve_announced_devices(client, home, announced):
    """Members of the organisation see which devices wait, and admins of another organisation do not get to the connector at all."""
    registration, (device, _) = announced
    paths = [
        f"/connectors/{registration.slug}/announced-devices/{device.id}/approve",
        f"/connectors/{registration.slug}/announced-devices/{device.id}/reject",
        f"/connectors/{registration.slug}/device-approval",
    ]
    login(client, "test_prosumer_user@seita.nl", "testtest")
    page = client.get(asset_url(home)).get_data(as_text=True)
    assert "ocpp CP001" in page
    assert "announced-devices" not in page and "device-approval" not in page
    for path in paths:
        assert post_form(client, path).status_code == 403
    logout(client)
    login(client, "test_supplier_user_4@seita.nl", "testtest")
    for path in paths:
        assert post_form(client, path).status_code == 403
    logout(client)
    assert device.status == "pending"
