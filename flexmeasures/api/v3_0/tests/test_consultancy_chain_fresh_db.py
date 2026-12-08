"""
Consultants can work in client accounts of their clients, at any depth in the consultancy chain.

Row-level access follows the ``consultancy-of:<account_id>`` principal, listings follow the
recursive client walk, and a top-level consultancy can create new client accounts under a client
that is itself a consultancy.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from flask import url_for
from sqlalchemy import select

from flexmeasures.auth.policy import (
    ACCOUNT_MEMBER_ROLE,
    CONSULTANCY_ACCOUNT_ROLE,
    CONSULTANT_ROLE,
    user_matches_principals,
)
from flexmeasures.data.models.audit_log import AuditLog
from flexmeasures.data.models.automations import Automation
from flexmeasures.data.models.generic_assets import GenericAsset, GenericAssetType
from flexmeasures.data.models.time_series import Sensor
from flexmeasures.data.models.user import Account, AccountRole, Role
from flexmeasures.data.services.automations import user_administers_automations
from flexmeasures.data.services.users import find_user_by_email

# The documented key, and the snake_case key that remains accepted for backwards compatibility.
CONSULTANCY_KEYS = ["consultancy-account-id", "consultancy_account_id"]


def _account(db, name: str) -> Account:
    return db.session.execute(select(Account).filter_by(name=name)).scalar_one()


def _role(db, name: str) -> Role:
    return db.session.execute(select(Role).filter_by(name=name)).scalar_one()


@pytest.fixture
def level2_account(fresh_db, setup_api_fresh_test_data) -> Account:
    """An account that is a client of the consultancy's client (level 2 in the chain)."""
    client = _account(fresh_db, "Test ConsultancyClient Account")
    level2 = Account(
        name="Test ClientOfClient Account",
        consultancy_account_id=client.id,
    )
    fresh_db.session.add(level2)
    fresh_db.session.commit()
    return level2


@pytest.fixture
def level2_asset(fresh_db, setup_api_fresh_test_data, level2_account) -> GenericAsset:
    asset_type = fresh_db.session.execute(select(GenericAssetType)).scalars().first()
    asset = GenericAsset(
        name="Level 2 asset", generic_asset_type=asset_type, owner=level2_account
    )
    fresh_db.session.add(asset)
    fresh_db.session.commit()
    return asset


def test_consultancy_ancestor_of_principal_matches_at_any_depth(
    fresh_db, setup_api_fresh_test_data, level2_account
):
    consultant = find_user_by_email("test_consultant@seita.nl")
    colleague_without_role = find_user_by_email(
        "test_consultancy_user_without_consultant_access@seita.nl"
    )
    prosumer = find_user_by_email("test_prosumer_user@seita.nl")
    client = _account(fresh_db, "Test ConsultancyClient Account")

    principal = f"consultancy-of:{level2_account.id}"
    # the home account is an ancestor, and the user has the consultant role
    assert user_matches_principals(consultant, (principal, f"role:{CONSULTANT_ROLE}"))
    # the ancestor matches, but the consultant role does not
    assert user_matches_principals(colleague_without_role, principal)
    assert not user_matches_principals(
        colleague_without_role, (principal, f"role:{CONSULTANT_ROLE}")
    )
    # an unrelated account is not an ancestor
    assert not user_matches_principals(prosumer, principal)
    # the direct client still matches
    assert user_matches_principals(
        consultant,
        (f"consultancy-of:{client.id}", f"role:{CONSULTANT_ROLE}"),
    )


def test_consultancy_chain_walks_terminate_on_cycles(
    fresh_db, setup_api_fresh_test_data
):
    a = Account(name="Cycle A")
    b = Account(name="Cycle B")
    fresh_db.session.add_all([a, b])
    fresh_db.session.flush()
    a.consultancy_account_id = b.id
    b.consultancy_account_id = a.id
    fresh_db.session.commit()

    assert {c.id for c in a.get_all_client_accounts()} == {b.id}
    assert {c.id for c in a.get_consultancy_ancestors()} == {b.id}


@pytest.mark.parametrize("requesting_user", ["test_consultant@seita.nl"], indirect=True)
def test_consultant_can_read_and_edit_level2_account(
    client, setup_api_fresh_test_data, level2_account, requesting_user
):
    response = client.get(url_for("AccountAPI:get", id=level2_account.id))
    assert response.status_code == 200, response.json
    assert response.json["name"] == level2_account.name

    response = client.patch(
        url_for("AccountAPI:patch", id=level2_account.id),
        json={"name": "Renamed client-of-client account"},
    )
    assert response.status_code == 200, response.json
    assert response.json["name"] == "Renamed client-of-client account"


@pytest.mark.parametrize("requesting_user", ["test_consultant@seita.nl"], indirect=True)
def test_level2_account_shows_up_in_consultant_account_listing(
    client, setup_api_fresh_test_data, level2_account, requesting_user
):
    response = client.get(url_for("AccountAPI:index"))
    assert response.status_code == 200, response.json
    assert level2_account.id in [a["id"] for a in response.json]


@pytest.mark.parametrize("requesting_user", ["test_consultant@seita.nl"], indirect=True)
def test_consultant_can_read_and_create_assets_in_level2_account(
    client,
    fresh_db,
    setup_api_fresh_test_data,
    level2_account,
    level2_asset,
    requesting_user,
):
    response = client.get(url_for("AssetAPI:fetch_one", id=level2_asset.id))
    assert response.status_code == 200, response.json
    assert response.json["name"] == level2_asset.name

    asset_type = fresh_db.session.execute(select(GenericAssetType)).scalars().first()
    response = client.post(
        url_for("AssetAPI:post"),
        json={
            "name": "New level 2 asset",
            "latitude": 52.0,
            "longitude": 5.0,
            "generic_asset_type_id": asset_type.id,
            "account_id": level2_account.id,
        },
    )
    assert response.status_code == 201, response.json


@pytest.mark.parametrize("requesting_user", ["test_consultant@seita.nl"], indirect=True)
def test_consultant_can_manage_users_in_level2_account(
    client, fresh_db, setup_api_fresh_test_data, level2_account, requesting_user
):
    response = client.post(
        url_for("UserAPI:post"),
        json={
            "email": "level2_user@seita.nl",
            "username": "level2_user",
            "account_id": level2_account.id,
        },
    )
    assert response.status_code == 201, response.json

    new_user = find_user_by_email("level2_user@seita.nl")
    member_role = _role(fresh_db, ACCOUNT_MEMBER_ROLE)
    response = client.patch(
        url_for("UserAPI:patch", id=new_user.id),
        json={"flexmeasures_roles": [member_role.id]},
    )
    assert response.status_code == 200, response.json
    assert response.json["flexmeasures_roles"] == [member_role.id]


@pytest.mark.parametrize("key", CONSULTANCY_KEYS)
@pytest.mark.parametrize("requesting_user", ["test_consultant@seita.nl"], indirect=True)
def test_consultant_cannot_attach_new_account_to_client_without_consultancy_role(
    client, fresh_db, setup_api_fresh_test_data, requesting_user, key
):
    """The client account is not a consultancy, so it may not get clients of its own."""
    client_account = _account(fresh_db, "Test ConsultancyClient Account")
    response = client.post(
        url_for("AccountAPI:post"),
        json={
            "name": "Illegal level 2 account",
            key: client_account.id,
        },
    )
    assert response.status_code == 403, response.json


@pytest.mark.parametrize("key", CONSULTANCY_KEYS)
@pytest.mark.parametrize("requesting_user", ["test_consultant@seita.nl"], indirect=True)
def test_consultant_can_create_account_under_client_consultancy(
    client, fresh_db, setup_api_fresh_test_data, requesting_user, key
):
    """Once the client account has the Consultancy account role, the top consultancy may add clients to it."""
    client_account = _account(fresh_db, "Test ConsultancyClient Account")
    consultancy_role = fresh_db.session.execute(
        select(AccountRole).filter_by(name=CONSULTANCY_ACCOUNT_ROLE)
    ).scalar_one()
    client_account.account_roles.append(consultancy_role)
    fresh_db.session.commit()

    response = client.post(
        url_for("AccountAPI:post"),
        json={
            "name": "Test client-of-client account",
            key: client_account.id,
        },
    )
    assert response.status_code == 201, response.json
    new_account = fresh_db.session.get(Account, response.json["id"])
    assert new_account.consultancy_account_id == client_account.id

    # the top-level consultant can access the new account right away
    response = client.get(url_for("AccountAPI:get", id=new_account.id))
    assert response.status_code == 200, response.json


@pytest.mark.parametrize("key", CONSULTANCY_KEYS)
@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_patch_rejects_consultancy_cycle(
    client, fresh_db, setup_api_fresh_test_data, level2_account, requesting_user, key
):
    """Making the top consultancy a client of its own grandchild would create a cycle."""
    consultancy = _account(fresh_db, "Test Consultancy Account")
    response = client.patch(
        url_for("AccountAPI:patch", id=consultancy.id),
        json={key: level2_account.id},
    )
    assert response.status_code == 422, response.json
    assert "cycle" in str(response.json)


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_patch_refuses_both_consultancy_keys_with_different_values(
    client, fresh_db, setup_api_fresh_test_data, level2_account, requesting_user
):
    """Giving the consultancy account under both keys is fine only if they agree."""
    level2_consultancy_id = level2_account.consultancy_account_id
    consultancy = _account(fresh_db, "Test Consultancy Account")
    response = client.patch(
        url_for("AccountAPI:patch", id=level2_account.id),
        json={
            "consultancy-account-id": consultancy.id,
            "consultancy_account_id": level2_consultancy_id,
        },
    )
    assert response.status_code == 422, response.json
    assert (
        fresh_db.session.get(Account, level2_account.id).consultancy_account_id
        == level2_consultancy_id
    )

    response = client.patch(
        url_for("AccountAPI:patch", id=level2_account.id),
        json={
            "consultancy-account-id": consultancy.id,
            "consultancy_account_id": consultancy.id,
        },
    )
    assert response.status_code == 200, response.json
    assert response.json["consultancy_account_id"] == consultancy.id


def _consultant_in(db, account: Account, email: str):
    """Add a user with the consultant role to the given account."""
    from flexmeasures.data.services.users import create_user

    user = create_user(
        email=email,
        username=email.split("@")[0],
        password="testtest",
        account_name=account.name,
        user_roles=[CONSULTANT_ROLE],
        check_email_deliverability=False,
    )
    db.session.commit()
    return user


@pytest.mark.parametrize("requesting_user", ["test_consultant@seita.nl"], indirect=True)
def test_consultant_two_levels_up_administers_automations(
    client,
    fresh_db,
    setup_api_fresh_test_data,
    level2_account,
    level2_asset,
    requesting_user,
):
    """A consultant two levels up the chain may switch an automation's monitoring off, and pick another user to run it as."""
    sensor = Sensor(
        name="Level 2 power",
        unit="MW",
        event_resolution=timedelta(minutes=15),
        generic_asset=level2_asset,
    )
    fresh_db.session.add(sensor)
    fresh_db.session.commit()
    level2_user = _consultant_in(fresh_db, level2_account, "level2_colleague@seita.nl")

    response = client.post(
        url_for("AssetAPI:post_automation", id=level2_asset.id),
        json={
            "name": "Level 2 forecasts",
            "cron": "0 6 * * *",
            "type": "forecasting",
            "parameters": {"sensor": sensor.id},
            "monitored": False,
        },
    )
    assert response.status_code == 201, response.json
    assert response.json["monitored"] is False
    automation_id = response.json["id"]

    response = client.patch(
        url_for(
            "AssetAPI:patch_automation",
            id=level2_asset.id,
            automation_id=automation_id,
        ),
        json={"monitored": True, "run-as": level2_user.id},
    )
    assert response.status_code == 200, response.json
    automation = fresh_db.session.get(Automation, automation_id)
    assert automation.monitored is True
    assert automation.execution_user_id == level2_user.id


def test_consultants_sideways_or_below_do_not_administer_automations(
    fresh_db, setup_api_fresh_test_data, level2_account, level2_asset
):
    """Administering automations follows the consultancy chain downwards only, and only for consultants."""
    consultancy = _account(fresh_db, "Test Consultancy Account")
    client_account = _account(fresh_db, "Test ConsultancyClient Account")
    sideways = _account(fresh_db, "Test Prosumer Account")
    consultancy_asset = GenericAsset(
        name="Consultancy asset",
        generic_asset_type=level2_asset.generic_asset_type,
        owner=consultancy,
    )
    fresh_db.session.add(consultancy_asset)
    fresh_db.session.commit()

    # two levels up, with and without the consultant role
    assert user_administers_automations(
        find_user_by_email("test_consultant@seita.nl"), level2_asset
    )
    assert not user_administers_automations(
        find_user_by_email("test_consultancy_user_without_consultant_access@seita.nl"),
        level2_asset,
    )
    # a consultant in an organisation outside the chain
    sideways_consultant = _consultant_in(
        fresh_db, sideways, "sideways_consultant@seita.nl"
    )
    assert not user_administers_automations(sideways_consultant, level2_asset)
    # consultants below the asset's organisation in the chain
    client_consultant = _consultant_in(
        fresh_db, client_account, "client_consultant@seita.nl"
    )
    level2_consultant = _consultant_in(
        fresh_db, level2_account, "level2_consultant@seita.nl"
    )
    assert user_administers_automations(client_consultant, level2_asset)
    assert not user_administers_automations(client_consultant, consultancy_asset)
    assert not user_administers_automations(level2_consultant, consultancy_asset)


@pytest.fixture
def level2_sensor(fresh_db, setup_api_fresh_test_data, level2_asset) -> Sensor:
    sensor = Sensor(
        name="Level 2 power",
        unit="MW",
        event_resolution=timedelta(minutes=15),
        generic_asset=level2_asset,
    )
    fresh_db.session.add(sensor)
    fresh_db.session.commit()
    return sensor


@pytest.mark.parametrize(
    "requesting_user, expected_status",
    [
        ("test_consultant@seita.nl", 200),
        ("test_prosumer_user@seita.nl", 403),
    ],
    indirect=["requesting_user"],
)
def test_level2_sensor_read(
    client,
    setup_api_fresh_test_data,
    level2_sensor,
    requesting_user,
    expected_status,
):
    """A top-level consultant can read a sensor in a client-of-client account; an outsider cannot."""
    response = client.get(url_for("SensorAPI:fetch_one", id=level2_sensor.id))
    assert response.status_code == expected_status, response.json
    if expected_status == 200:
        assert response.json["name"] == level2_sensor.name


@pytest.mark.parametrize("requesting_user", ["test_consultant@seita.nl"], indirect=True)
def test_consultant_can_read_level2_account_audit_log(
    client, setup_api_fresh_test_data, level2_account, requesting_user
):
    """A top-level consultant can read the audit log of a client-of-client account, including changes made there."""
    # the consultant renames the level-2 account, which is audited on the account
    response = client.patch(
        url_for("AccountAPI:patch", id=level2_account.id),
        json={"name": "Audited rename"},
    )
    assert response.status_code == 200, response.json

    response = client.get(url_for("AccountAPI:auditlog", id=level2_account.id))
    assert response.status_code == 200, response.json
    assert any("Audited rename" in entry["event"] for entry in response.json)


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_outsider_cannot_read_level2_account_audit_log(
    client, setup_api_fresh_test_data, level2_account, requesting_user
):
    response = client.get(url_for("AccountAPI:auditlog", id=level2_account.id))
    assert response.status_code == 403, response.json


def _account_log(db, account: Account) -> list[str]:
    return [
        log.event
        for log in db.session.execute(
            select(AuditLog).filter_by(affected_account_id=account.id)
        ).scalars()
    ]


@pytest.mark.parametrize("requesting_user", ["test_consultant@seita.nl"], indirect=True)
def test_moving_a_client_is_logged_on_both_consultancies(
    client, fresh_db, setup_api_fresh_test_data, level2_account, requesting_user
):
    """The consultancy that loses a client can no longer read that client's audit log, so the move is logged on it, too."""
    consultancy = _account(fresh_db, "Test Consultancy Account")
    middle = _account(fresh_db, "Test ConsultancyClient Account")
    response = client.patch(
        url_for("AccountAPI:patch", id=level2_account.id),
        json={"consultancy-account-id": consultancy.id},
    )
    assert response.status_code == 200, response.json
    move = (
        f"Client organisation 'Test ClientOfClient Account' (ID {level2_account.id})"
        " moved from 'Test ConsultancyClient Account' to 'Test Consultancy Account'"
    )
    assert move in _account_log(fresh_db, middle)
    assert move in _account_log(fresh_db, consultancy)
    assert any(
        "consultancy_account_id" in event
        for event in _account_log(fresh_db, level2_account)
    )


@pytest.mark.parametrize("requesting_user", ["test_consultant@seita.nl"], indirect=True)
def test_detaching_a_client_is_logged_on_its_consultancy(
    client, fresh_db, setup_api_fresh_test_data, level2_account, requesting_user
):
    middle = _account(fresh_db, "Test ConsultancyClient Account")
    response = client.patch(
        url_for("AccountAPI:patch", id=level2_account.id),
        json={"consultancy-account-id": None},
    )
    assert response.status_code == 200, response.json
    assert (
        f"Client organisation 'Test ClientOfClient Account' (ID {level2_account.id})"
        " moved from 'Test ConsultancyClient Account' to no consultancy"
    ) in _account_log(fresh_db, middle)


@pytest.mark.parametrize("requesting_user", ["test_consultant@seita.nl"], indirect=True)
def test_other_account_edits_are_not_logged_on_the_consultancy(
    client, fresh_db, setup_api_fresh_test_data, level2_account, requesting_user
):
    middle = _account(fresh_db, "Test ConsultancyClient Account")
    before = _account_log(fresh_db, middle)
    response = client.patch(
        url_for("AccountAPI:patch", id=level2_account.id),
        json={"name": "Renamed level 2"},
    )
    assert response.status_code == 200, response.json
    assert _account_log(fresh_db, middle) == before
