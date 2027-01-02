"""A connector announces the devices it heard from, which get an asset once an admin approves them."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
import requests

from flexmeasures.api.connector_link.tests.stub_connector import API, StubConnector
from flexmeasures.api.connector_link.tests.test_connector_link_fresh_db import (  # noqa: F401
    link_server,
    register,
)
from flexmeasures.data import db
from flexmeasures.data.models.announced_devices import AnnouncedDevice
from flexmeasures.data.models.audit_log import AssetAuditLog
from flexmeasures.data.models.connector_registrations import ConnectorRegistration
from flexmeasures.data.models.generic_assets import GenericAsset, GenericAssetType
from flexmeasures.data.models.user import Account, Plan
from flexmeasures.data.services import announced_devices, connector_pairing
from flexmeasures.data.services.announced_devices import (
    DeviceNotApproved,
    approve_device,
    possible_parents,
    reject_device,
)


def charger(identifier: str = "CP001", **template) -> dict:
    return {
        "protocol": "ocpp",
        "identifier": identifier,
        "details": {"vendor": "ACME"},
        "template": {
            "asset-type": "building",
            "name": f"Charger {identifier}",
            "attributes": {"ocpp": {"device-key": identifier}},
            "flex-model": {"consumption-capacity": "11 kW"},
            "sensors": [
                {"name": "power", "unit": "kW", "event-resolution": "PT15M"},
                {
                    "name": "energy",
                    "unit": "kWh",
                    "event-resolution": "PT0M",
                    "timezone": "Europe/Amsterdam",
                },
            ],
            **template,
        },
    }


def paired_connector(origin: str, name: str = "Home CEM") -> tuple[int, StubConnector]:
    registration_id, code = register(name)
    connector = StubConnector(origin)
    assert connector.pair(code).status_code == 200
    return registration_id, connector


@pytest.fixture
def connector(link_server) -> tuple[int, StubConnector]:  # noqa: F811
    return paired_connector(link_server)


def registration_of(registration_id: int) -> ConnectorRegistration:
    return db.session.get(ConnectorRegistration, registration_id)


def the_device(identifier: str = "CP001") -> AnnouncedDevice:
    return db.session.execute(
        db.select(AnnouncedDevice).filter_by(identifier=identifier)
    ).scalar_one()


def device_assets() -> list[GenericAsset]:
    return list(
        db.session.scalars(
            db.select(GenericAsset).filter(GenericAsset.name.like("Charger%"))
        )
    )


def decided_at(connector: StubConnector) -> str | None:
    return connector.check_in().json()["devices-decided-at"]


def test_a_device_gets_its_asset_once_approved_and_the_connector_hears_so(connector):
    registration_id, stub = connector
    waiting = {
        "protocol": "ocpp",
        "identifier": "CP001",
        "status": "pending",
        "asset-id": None,
        "sensors": {},
    }
    announced = stub.announce(charger())
    assert announced.status_code == 200, announced.text
    assert announced.json() == {"devices": [waiting]}
    assert announced.headers["Cache-Control"] == "no-store"
    assert stub.devices() == [waiting]
    assert device_assets() == []
    assert decided_at(stub) is None

    site = registration_of(registration_id).asset
    site.latitude, site.longitude = 52, 5
    asset = approve_device(the_device())
    db.session.commit()

    assert decided_at(stub) == the_device().decided_at.isoformat()
    sensors = {sensor.name: sensor for sensor in asset.sensors}
    assert stub.devices() == [
        {
            **waiting,
            "status": "approved",
            "asset-id": asset.id,
            "sensors": {name: sensor.id for name, sensor in sensors.items()},
        }
    ]
    assert asset.name == "Charger CP001"
    assert asset.parent_asset == site
    assert asset.owner == site.owner
    assert (asset.latitude, asset.longitude) == (52, 5)
    assert asset.attributes == {"ocpp": {"device-key": "CP001"}}
    assert asset.flex_model == {"consumption-capacity": "11 kW"}
    assert sensors["power"].event_resolution == timedelta(minutes=15)
    assert sensors["energy"].event_resolution == timedelta(0)
    assert sensors["energy"].timezone == "Europe/Amsterdam"
    # Announcing it again changes nothing.
    assert stub.announce(charger()).json()["devices"] == stub.devices()
    assert device_assets() == [asset]
    with pytest.raises(DeviceNotApproved, match="approved already"):
        approve_device(the_device())


def test_the_connector_records_data_on_the_sensors_of_an_approved_device(connector):
    _, stub = connector
    stub.start_session()
    stub.announce(charger())
    approve_device(the_device())
    db.session.commit()
    sensor_id = stub.devices()[0]["sensors"]["power"]
    posted = stub.api(
        "POST",
        f"/api/v3_0/sensors/{sensor_id}/data",
        json={
            "start": "2026-12-26T12:00:00+01:00",
            "duration": "PT15M",
            "values": [7.4],
            "unit": "kW",
        },
    )
    assert posted.status_code in (200, 202), posted.text


def test_a_rejected_device_stays_rejected_until_an_admin_approves_it(connector):
    registration_id, stub = connector
    stub.announce(charger())
    reject_device(the_device())
    db.session.commit()
    first_decision = decided_at(stub)
    assert first_decision is not None
    # Also for a connector which adds its devices without asking.
    registration_of(registration_id).approves_devices_automatically = True
    db.session.commit()
    [state] = stub.announce(charger()).json()["devices"]
    assert state["status"] == "rejected"
    assert device_assets() == []

    approve_device(the_device())
    db.session.commit()
    assert stub.devices()[0]["status"] == "approved"
    assert decided_at(stub) > first_decision


def test_a_connector_which_need_not_ask_gets_its_devices_approved_right_away(connector):
    registration_id, stub = connector
    registration_of(registration_id).approves_devices_automatically = True
    db.session.commit()
    [state] = stub.announce(charger()).json()["devices"]
    assert state["status"] == "approved"
    [asset] = device_assets()
    assert state["asset-id"] == asset.id
    events = db.session.scalars(
        db.select(AssetAuditLog.event).filter_by(affected_asset_id=asset.id)
    ).all()
    assert any("approves devices automatically" in event for event in events)

    # Someone deleted its asset, which the connector does not undo.
    db.session.delete(asset)
    db.session.commit()
    [state] = stub.announce(charger()).json()["devices"]
    assert state["status"] == "pending" and state["asset-id"] is None
    assert device_assets() == []


def test_a_connector_which_is_installed_again_has_to_ask_again(connector):
    """As somebody else may run it from then on."""
    registration_id, stub = connector
    registration = registration_of(registration_id)
    registration.approves_devices_automatically = True
    site = registration.asset_id
    code = connector_pairing.new_installation_code(registration).code
    db.session.commit()
    # Handing out a code changes nothing yet.
    [state] = stub.announce(charger("CP001")).json()["devices"]
    assert state["status"] == "approved"

    again = StubConnector(stub.origin)
    assert again.pair(code).status_code == 200
    again.start_session()
    [state] = again.announce(charger("CP002")).json()["devices"]
    assert state["status"] == "pending"
    assert not registration_of(registration_id).approves_devices_automatically
    events = db.session.scalars(
        db.select(AssetAuditLog.event).filter_by(affected_asset_id=site)
    ).all()
    assert any("Stopped adding devices without asking" in event for event in events)


def test_a_device_which_cannot_be_approved_automatically_waits_and_the_others_do_not(
    connector,
):
    registration_id, stub = connector
    registration_of(registration_id).approves_devices_automatically = True
    db.session.commit()
    announced = stub.announce(
        charger("CP001"), charger("CP002", name="Charger CP001"), charger("CP003")
    )
    assert [state["status"] for state in announced.json()["devices"]] == [
        "approved",
        "pending",
        "approved",
    ]
    with pytest.raises(DeviceNotApproved, match="Give this one another name"):
        approve_device(the_device("CP002"))
    assert approve_device(the_device("CP002"), name="Charger 2").name == "Charger 2"


def test_a_plan_without_room_keeps_a_device_waiting(connector):
    registration_id, stub = connector
    stub.announce(charger())
    account = registration_of(registration_id).account
    account.plan = Plan(name="Tiny", max_assets=1)
    db.session.commit()
    with pytest.raises(DeviceNotApproved, match="allows at most 1 asset"):
        approve_device(the_device())
    db.session.rollback()
    assert the_device().status == "pending"

    # Also without asking, where the devices are still recorded.
    registration_of(registration_id).approves_devices_automatically = True
    db.session.commit()
    announced = stub.announce(charger("CP001"), charger("CP002"))
    assert announced.status_code == 200, announced.text
    assert [device["status"] for device in stub.devices()] == ["pending"] * 2
    assert device_assets() == []


def test_connectors_have_their_own_devices(link_server):  # noqa: F811
    _, one = paired_connector(link_server, "One")
    _, other = paired_connector(link_server, "Other")
    one.announce(charger())
    assert other.devices() == []
    # The other may hear from a device with the same identifier, and does not learn that there is one already.
    assert other.announce(charger()).json()["devices"][0]["status"] == "pending"
    approve_device(
        db.session.scalar(db.select(AnnouncedDevice).order_by(AnnouncedDevice.id))
    )
    db.session.commit()
    assert one.devices()[0]["status"] == "approved"
    assert other.devices()[0]["status"] == "pending"
    assert decided_at(other) is None


def test_a_device_keeps_its_asset_when_the_connector_is_replaced(connector):
    """So that its data goes on in the same place."""
    registration_id, stub = connector
    stub.announce(charger())
    asset = approve_device(the_device())
    asset.name = "Charger in the garage"
    db.session.commit()
    registration = registration_of(registration_id)
    replacement, code = connector_pairing.create_registration(
        "New CEM", registration.asset
    )
    db.session.commit()
    new_stub = StubConnector(stub.origin)
    new_stub.pair(code.code)
    new_stub.announce(charger())
    device = db.session.execute(
        db.select(AnnouncedDevice).filter_by(registration_id=replacement.id)
    ).scalar_one()
    # Not while the earlier connector still uses it.
    assert announced_devices._earlier_asset(device, possible_parents(replacement)) is (
        None
    )
    connector_pairing.revoke(registration)
    assert new_stub.devices()[0]["status"] == "pending"

    device.template = {
        **device.template,
        "sensors": device.template["sensors"]
        + [{"name": "soc", "unit": "kWh", "event-resolution": "PT0M"}],
    }
    db.session.commit()
    assert approve_device(device) == asset
    db.session.commit()
    assert asset.name == "Charger in the garage"
    assert set(new_stub.devices()[0]["sensors"]) == {"power", "energy", "soc"}
    assert device_assets() == [asset]


def test_a_device_goes_under_the_asset_of_its_connector_or_one_below(connector):
    registration_id, stub = connector
    stub.announce(charger())
    site = registration_of(registration_id).asset
    building = site.generic_asset_type
    garage = GenericAsset(
        name="Garage", generic_asset_type=building, owner=site.owner, parent_asset=site
    )
    other_account = db.session.scalar(
        db.select(Account).filter(Account.id != site.account_id)
    )
    tenant = GenericAsset(
        name="Tenant",
        generic_asset_type=building,
        owner=other_account,
        parent_asset=site,
    )
    elsewhere = GenericAsset(
        name="Elsewhere", generic_asset_type=building, owner=site.owner
    )
    db.session.add_all([garage, tenant, elsewhere])
    db.session.commit()
    assert possible_parents(registration_of(registration_id)) == [site, garage]
    for refused in (tenant, elsewhere):
        with pytest.raises(DeviceNotApproved, match="can only go under"):
            approve_device(the_device(), parent_asset=refused)
    assert approve_device(the_device(), parent_asset=garage).parent_asset == garage


def test_a_device_of_a_connector_whose_asset_is_gone_cannot_be_approved(connector):
    registration_id, stub = connector
    db.session.delete(registration_of(registration_id).asset)
    db.session.commit()
    assert stub.announce(charger()).json()["devices"][0]["status"] == "pending"
    with pytest.raises(DeviceNotApproved, match="does not exist anymore"):
        approve_device(the_device())


@pytest.mark.parametrize(
    "device, problem",
    [
        ({"protocol": "ocpp"}, "Missing data"),
        ({**charger(), "identifier": "CP\x00"}, "printable"),
        ({**charger(), "identifier": " "}, "Length"),
        ({**charger(), "details": {"vendor": "\x00"}}, "can be stored"),
        ({**charger(), "details": {"vendor": "\ud800"}}, "can be stored"),
        ({**charger(), "details": ["vendor"]}, "Not a valid mapping"),
        ({**charger(), "status": "approved"}, "Unknown field"),
        (charger(**{"asset-type": "spaceship"}), "no such asset type"),
        (charger(**{"flex-model": {"soc": {"sensor": 1}}}), "no sensors here"),
        (charger(sensors=[{"name": "power", "unit": "kW"}]), "event-resolution"),
        (
            charger(
                sensors=[
                    {"name": "p", "unit": "zorkmid", "event-resolution": "PT15M"},
                ]
            ),
            "cannot be handled",
        ),
        (
            charger(
                sensors=[{"name": "p", "unit": "kW", "event-resolution": "-PT15M"}]
            ),
            "not negative",
        ),
        (
            charger(
                sensors=[
                    {"name": "p", "unit": "kW", "event-resolution": "P1000000000D"}
                ]
            ),
            "Cannot parse",
        ),
        (
            charger(
                sensors=[
                    {
                        "name": "p",
                        "unit": "*".join(["kW"] + ["h/h"] * 20),
                        "event-resolution": "PT15M",
                    }
                ]
            ),
            "Longer than maximum length 80",
        ),
        (charger(**{"flex-model": {"soc-max": "11 kW"}}), "Cannot convert"),
        (charger(**{"flex-model": {"max-powr": "11 kW"}}), "Unknown field"),
        (
            charger(
                sensors=[{"name": "p", "unit": "kW", "event-resolution": "PT15M"}] * 2
            ),
            "name of its own",
        ),
    ],
)
def test_a_bad_announcement_is_refused_as_a_whole(connector, device, problem):
    """With what is wrong with it, as organisations write and run connectors themselves."""
    _, stub = connector
    refused = stub.announce(charger("CP002"), device)
    assert refused.status_code == 422, refused.text
    assert refused.json()["error"] == "invalid_devices"
    assert problem in refused.text
    assert stub.devices() == []


def test_a_number_which_json_does_not_have_is_refused(connector):
    _, stub = connector
    body = json.dumps({"devices": [{**charger(), "details": {"power": float("nan")}}]})
    refused = requests.post(
        stub.origin + API + "/devices",
        headers={
            "Authorization": f"Bearer {stub.store['access_token']}",
            "Content-Type": "application/json",
        },
        data=body,
        timeout=5,
    )
    assert refused.status_code == 422
    assert "can be stored" in refused.text


def test_a_connector_cannot_announce_devices_without_end(connector, monkeypatch):
    _, stub = connector
    monkeypatch.setattr(announced_devices, "MAX_DEVICES_PER_CONNECTOR", 2)
    assert stub.announce(charger("CP001"), charger("CP002")).status_code == 200
    refused = stub.announce(charger("CP002"), charger("CP003"))
    assert refused.status_code == 422
    assert refused.json()["error"] == "too_many_devices"
    assert len(stub.devices()) == 2


def test_only_a_connector_which_was_not_removed_may_announce_devices(connector):
    registration_id, stub = connector
    url = stub.origin + API + "/devices"
    assert requests.get(url, timeout=5).status_code == 401
    assert requests.post(url, json={"devices": []}, timeout=5).status_code == 401
    connector_pairing.revoke(registration_of(registration_id))
    refused = stub.announce(charger())
    assert refused.status_code == 401
    assert refused.json()["error"] == "revoked"


@pytest.mark.parametrize("decide", [approve_device, reject_device])
def test_a_decision_waits_for_an_announcement_before_it_locks_the_device(
    connector, decide
):
    """As both change the connector and its device, and would otherwise end up waiting for each other."""
    registration_id, stub = connector
    stub.announce(charger())
    device = the_device()
    locked = []

    def note_lock(conn, cursor, statement, *args):
        if "FOR UPDATE" in statement:
            locked.append(
                "device" if "FROM announced_device" in statement else "connector"
            )

    db.event.listen(db.engine, "before_cursor_execute", note_lock)
    try:
        decide(device)
    finally:
        db.event.remove(db.engine, "before_cursor_execute", note_lock)
    assert locked == ["connector", "device"]


def test_an_asset_type_which_was_removed_keeps_a_device_waiting(connector):
    _, stub = connector
    asset_type = GenericAssetType(name="evse")
    db.session.add(asset_type)
    db.session.commit()
    stub.announce(charger(**{"asset-type": "evse"}))
    db.session.delete(asset_type)
    db.session.commit()
    with pytest.raises(DeviceNotApproved, match="no such asset type"):
        approve_device(the_device())
