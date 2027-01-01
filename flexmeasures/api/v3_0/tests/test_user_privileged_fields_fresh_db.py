"""
Changing another user's email address, active status or password is restricted by the target user's roles,
and an email change is announced to the previous address.
"""

import pytest
from flask import url_for
from sqlalchemy import select

from flexmeasures.auth.policy import ACCOUNT_ADMIN_ROLE, ADMIN_ROLE
from flexmeasures.data.models.audit_log import AuditLog
from flexmeasures.data.models.user import Role
from flexmeasures.data.services.users import find_user_by_email


def _add_custom_role_to_client_user(fresh_db, requesting_user):
    """Add a custom role to the consultancy client user, without granting extra roles to the requesting user."""
    account_admin_role = fresh_db.session.execute(
        select(Role).filter_by(name=ACCOUNT_ADMIN_ROLE)
    ).scalar_one()
    target = find_user_by_email("test_consultant_client@seita.nl")
    target.flexmeasures_roles.extend(
        [account_admin_role, Role(name="HA-FM-Integrator")]
    )
    fresh_db.session.commit()
    return target


@pytest.mark.parametrize(
    "requesting_user",
    ["test_consultant@seita.nl", "test_admin_user@seita.nl"],
    indirect=True,
)
@pytest.mark.parametrize(
    "field, value", [("active", False), ("email", "new-address@seita.nl")]
)
def test_custom_roles_do_not_block_user_field_changes(
    fresh_db, app, client, setup_roles_users_fresh_db, requesting_user, field, value
):
    target = _add_custom_role_to_client_user(fresh_db, requesting_user)

    with app.mail.record_messages():
        response = client.patch(
            url_for("UserAPI:patch", id=target.id), json={field: value}
        )

    assert response.status_code == 200, response.json
    assert response.json[field] == value


@pytest.mark.parametrize(
    "requesting_user",
    ["test_consultant@seita.nl", "test_admin_user@seita.nl"],
    indirect=True,
)
def test_custom_roles_do_not_block_password_reset(
    fresh_db, app, client, setup_roles_users_fresh_db, requesting_user
):
    target = _add_custom_role_to_client_user(fresh_db, requesting_user)

    with app.mail.record_messages() as outbox:
        response = client.patch(url_for("UserAPI:reset_user_password", id=target.id))

    assert response.status_code == 200, response.json
    assert len(outbox) == 2


@pytest.mark.parametrize("requesting_user", ["test_consultant@seita.nl"], indirect=True)
def test_consultant_cannot_manage_user_with_more_privileged_builtin_role(
    fresh_db, client, setup_roles_users_fresh_db, requesting_user
):
    target = _add_custom_role_to_client_user(fresh_db, requesting_user)
    admin_role = fresh_db.session.execute(
        select(Role).filter_by(name=ADMIN_ROLE)
    ).scalar_one()
    target.flexmeasures_roles.append(admin_role)
    fresh_db.session.commit()

    response = client.patch(
        url_for("UserAPI:patch", id=target.id), json={"active": False}
    )

    assert response.status_code == 403, response.json
    fresh_db.session.expire_all()
    assert find_user_by_email("test_consultant_client@seita.nl").active is True


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user_2@seita.nl"], indirect=True
)
def test_custom_role_still_blocks_account_admin_without_consultant_role(
    fresh_db, client, setup_roles_users_fresh_db, requesting_user
):
    target = find_user_by_email("test_prosumer_user@seita.nl")
    target.flexmeasures_roles.append(Role(name="HA-FM-Integrator"))
    fresh_db.session.commit()

    response = client.patch(
        url_for("UserAPI:patch", id=target.id), json={"active": False}
    )

    assert response.status_code == 403, response.json
    fresh_db.session.expire_all()
    assert find_user_by_email("test_prosumer_user@seita.nl").active is True


@pytest.mark.parametrize("requesting_user", ["test_consultant@seita.nl"], indirect=True)
def test_consultant_custom_role_exemption_does_not_apply_to_unrelated_accounts(
    fresh_db, client, setup_roles_users_fresh_db, requesting_user
):
    """A consultant cannot ignore custom roles for users in accounts that are not their clients."""
    target = find_user_by_email("test_prosumer_user@seita.nl")
    target.flexmeasures_roles.append(Role(name="HA-FM-Integrator"))
    fresh_db.session.commit()

    response = client.patch(
        url_for("UserAPI:patch", id=target.id), json={"active": False}
    )

    assert response.status_code == 403, response.json
    fresh_db.session.expire_all()
    assert find_user_by_email("test_prosumer_user@seita.nl").active is True


@pytest.mark.parametrize("requesting_user", ["test_consultant@seita.nl"], indirect=True)
def test_consultant_custom_role_exemption_does_not_apply_to_own_account(
    fresh_db, client, setup_roles_users_fresh_db, requesting_user
):
    """A consultant with account-admin cannot ignore custom roles for colleagues in their own organisation."""
    account_admin_role = fresh_db.session.execute(
        select(Role).filter_by(name=ACCOUNT_ADMIN_ROLE)
    ).scalar_one()
    requesting_user.flexmeasures_roles.append(account_admin_role)
    target = find_user_by_email(
        "test_consultancy_user_without_consultant_access@seita.nl"
    )
    target.flexmeasures_roles.append(Role(name="HA-FM-Integrator"))
    fresh_db.session.commit()

    response = client.patch(
        url_for("UserAPI:patch", id=target.id), json={"active": False}
    )

    assert response.status_code == 403, response.json
    fresh_db.session.expire_all()
    assert (
        find_user_by_email(
            "test_consultancy_user_without_consultant_access@seita.nl"
        ).active
        is True
    )


@pytest.mark.parametrize("requesting_user", ["test_consultant@seita.nl"], indirect=True)
def test_consultant_cannot_reset_password_of_client_user_with_admin_role(
    fresh_db, app, client, setup_roles_users_fresh_db, requesting_user
):
    """A consultant cannot reset the password of a client user who has a more privileged built-in role."""
    target = _add_custom_role_to_client_user(fresh_db, requesting_user)
    admin_role = fresh_db.session.execute(
        select(Role).filter_by(name=ADMIN_ROLE)
    ).scalar_one()
    target.flexmeasures_roles.append(admin_role)
    fresh_db.session.commit()

    with app.mail.record_messages() as outbox:
        response = client.patch(url_for("UserAPI:reset_user_password", id=target.id))

    assert response.status_code == 403, response.json
    assert not outbox


@pytest.mark.parametrize(
    "requesting_user, target, field, value",
    [
        # the account-admin of the Dummy account vs. the admin and admin-reader in that account
        (
            "test_dummy_account_admin@seita.nl",
            "test_admin_user@seita.nl",
            "email",
            "taken-over@example.com",
        ),
        (
            "test_dummy_account_admin@seita.nl",
            "test_admin_user@seita.nl",
            "active",
            False,
        ),
        (
            "test_dummy_account_admin@seita.nl",
            "test_admin_reader_user@seita.nl",
            "email",
            "taken-over@example.com",
        ),
        (
            "test_dummy_account_admin@seita.nl",
            "test_admin_reader_user@seita.nl",
            "active",
            False,
        ),
    ],
    indirect=["requesting_user"],
)
def test_privileged_user_fields_need_the_target_users_privileges(
    fresh_db,
    app,
    client,
    setup_roles_users_fresh_db,
    requesting_user,
    target,
    field,
    value,
):
    user = find_user_by_email(target)
    user_id, old_value = user.id, getattr(user, field)

    with app.mail.record_messages() as outbox:
        response = client.patch(
            url_for("UserAPI:patch", id=user_id), json={field: value}
        )
        reset_response = client.patch(
            url_for("UserAPI:reset_user_password", id=user_id)
        )

    assert response.status_code == 403, response.json
    assert reset_response.status_code == 403, reset_response.json
    assert not outbox
    fresh_db.session.expire_all()
    assert getattr(find_user_by_email(target), field) == old_value


@pytest.mark.parametrize(
    "requesting_user, target",
    [
        (
            "test_prosumer_user_2@seita.nl",
            "test_prosumer_user@seita.nl",
        ),  # account-admin, plain member
        (
            "test_admin_user@seita.nl",
            "test_prosumer_user_2@seita.nl",
        ),  # admin, account-admin
        (
            "test_consultant@seita.nl",
            "test_consultant_client@seita.nl",
        ),  # consultant, client user
        ("test_prosumer_user@seita.nl", "test_prosumer_user@seita.nl"),  # oneself
    ],
    indirect=["requesting_user"],
)
def test_email_change_notifies_the_previous_address(
    fresh_db, app, client, setup_roles_users_fresh_db, requesting_user, target
):
    user = find_user_by_email(target)
    user_id = user.id

    with app.mail.record_messages() as outbox:
        response = client.patch(
            url_for("UserAPI:patch", id=user_id), json={"email": "new-address@seita.nl"}
        )

    assert response.status_code == 200, response.json
    assert response.json["email"] == "new-address@seita.nl"
    assert len(outbox) == 1
    assert outbox[0].recipients == [target]
    assert "email address" in outbox[0].subject
    assert "new-address@seita.nl" in outbox[0].body
    assert fresh_db.session.execute(
        select(AuditLog).filter_by(
            affected_user_id=user_id,
            active_user_id=requesting_user.id,
            event=f"Updated user {user.username!r} (ID: {user_id}): "
            f"Email changed from '{target}' to 'new-address@seita.nl'.",
        )
    ).scalar_one_or_none()


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user_2@seita.nl"], indirect=True
)
def test_unchanged_email_sends_no_notice(
    fresh_db, app, client, setup_roles_users_fresh_db, requesting_user
):
    user = find_user_by_email("test_prosumer_user@seita.nl")
    with app.mail.record_messages() as outbox:
        response = client.patch(
            url_for("UserAPI:patch", id=user.id),
            json={"email": user.email, "username": "Renamed"},
        )
    assert response.status_code == 200, response.json
    assert not outbox
