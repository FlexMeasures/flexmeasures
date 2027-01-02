"""Tests for the ``users`` and ``roles`` commands, which Flask-Security provides."""

import pytest
from flask import g
from sqlalchemy import select

from flexmeasures.data.models.audit_log import AuditLog
from flexmeasures.data.services.users import find_user_by_email

EMAIL = "test_prosumer_user@seita.nl"


def run(app, *args: str) -> bool:
    """Run a command, and return whether it reported success."""
    return app.test_cli_runner().invoke(args=args).exit_code == 0


def role_names(fresh_db) -> set[str]:
    fresh_db.session.expire_all()
    return {role.name for role in find_user_by_email(EMAIL).flexmeasures_roles}


@pytest.mark.parametrize("active", [True, False])
def test_add_and_remove_role(app, fresh_db, setup_roles_users_fresh_db, active):
    """The roles of a user can be changed also while the user is inactive."""
    if not active:
        assert run(app, "users", "deactivate", EMAIL)
    original_roles = role_names(fresh_db)
    assert "consultant" not in original_roles

    assert run(app, "roles", "add", EMAIL, "consultant")
    assert role_names(fresh_db) == original_roles | {"consultant"}
    # Adding a role the user already has is refused.
    assert not run(app, "roles", "add", EMAIL, "consultant")

    # An inactive user still has no rights, whatever their roles.
    user = find_user_by_email(EMAIL)
    assert user.active is active
    assert bool(user.roles) is active

    assert run(app, "roles", "remove", EMAIL, "consultant")
    assert role_names(fresh_db) == original_roles
    # Removing a role the user does not have is refused.
    assert not run(app, "roles", "remove", EMAIL, "consultant")


@pytest.mark.parametrize(
    "command, args, expected_event",
    [
        (
            "users deactivate",
            [],
            "Active status changed from 'True' to 'False'.",
        ),
        (
            "users activate",
            [],
            "Active status changed from 'False' to 'True'.",
        ),
        ("roles add", ["consultant"], "Added role(s): [consultant]."),
        ("roles remove", ["account-member"], "Removed role(s): [account-member]."),
        (
            "users reset_access",
            [],
            "Reset access (sessions, tokens and two-factor authentication, not the password).",
        ),
    ],
)
def test_changes_are_recorded_in_audit_log(
    app, fresh_db, setup_roles_users_fresh_db, command, args, expected_event
):
    """Each change leaves one record, for the user and their organisation. Changing nothing leaves none."""
    user = find_user_by_email(EMAIL)
    user_id, account_id, username = user.id, user.account_id, user.username
    if command == "users activate":
        user.active = False
        fresh_db.session.commit()

    def audit_records() -> list[AuditLog]:
        fresh_db.session.expire_all()
        return list(
            fresh_db.session.scalars(
                select(AuditLog)
                .filter_by(affected_user_id=user_id)
                .order_by(AuditLog.id)
            )
        )

    records_before = audit_records()
    assert run(app, *command.split(), EMAIL, *args)
    new_records = audit_records()[len(records_before) :]
    assert [record.event for record in new_records] == [
        f"Updated user {username!r} (ID: {user_id}): {expected_event}"
    ]
    assert new_records[0].affected_account_id == account_id
    # Nobody is logged in on the command line.
    assert new_records[0].active_user_id is None

    if command != "users reset_access":
        run(app, *command.split(), EMAIL, *args)
        assert len(audit_records()) == len(records_before) + 1


def test_password_change_is_recorded_in_audit_log(
    app, fresh_db, setup_roles_users_fresh_db
):
    """Changing a password leaves one record, for the user and their organisation."""
    user = find_user_by_email(EMAIL)
    user_id, account_id = user.id, user.account_id
    event = f"Password changed for user {user.username}"

    assert run(app, "users", "change_password", EMAIL, "--password", "a-new-Passw0rd")
    record = fresh_db.session.scalars(select(AuditLog).filter_by(event=event)).one()
    assert record.affected_user_id == user_id
    assert record.affected_account_id == account_id


def test_toggling_active_status_is_recorded_in_audit_log(
    app, fresh_db, setup_roles_users_fresh_db
):
    """Plugins can also change the active status with ``toggle_active``."""
    user = find_user_by_email(EMAIL)
    for _ in range(2):
        app.security.datastore.toggle_active(user)
    fresh_db.session.commit()
    assert user.active
    events = fresh_db.session.scalars(
        select(AuditLog.event)
        .filter(
            AuditLog.affected_user_id == user.id,
            AuditLog.event.contains("Active status"),
        )
        .order_by(AuditLog.id)
    ).all()
    assert [event.split("): ", 1)[1] for event in events] == [
        "Active status changed from 'True' to 'False'.",
        "Active status changed from 'False' to 'True'.",
    ]


def test_deactivating_user_invalidates_sessions_and_tokens(
    app, fresh_db, setup_roles_users_fresh_db
):
    """Sessions and tokens from before the deactivation stay invalid once the user is activated again.

    The user keeps their two-factor authentication setup, so they still need their second factor to log in.
    """
    user = find_user_by_email(EMAIL)
    user_id = user.id
    app.security.datastore.tf_set(user, "authenticator", totp_secret="a secret")
    fresh_db.session.commit()
    headers = {"Authorization": user.get_auth_token()}
    session_client = app.test_client()
    with session_client.session_transaction() as session:
        session["_user_id"] = user.fs_uniquifier
        session["_fresh"] = True
    url = f"/api/v3_0/users/{user_id}"

    def status(client, **kwargs) -> int:
        # The session-scoped app context otherwise caches authentication across requests.
        for key in ("_login_user", "fs_authn_via", "fs_paa", "csrf_valid"):
            g.pop(key, None)
        fresh_db.session.expire_all()
        return client.get(url, **kwargs).status_code

    def statuses() -> list[int]:
        """Request the user with the token, and with the session."""
        return [status(app.test_client(), headers=headers), status(session_client)]

    assert statuses() == [200, 200]

    assert run(app, "users", "deactivate", EMAIL)
    assert statuses() == [401, 401]

    assert run(app, "users", "activate", EMAIL)
    assert statuses() == [401, 401]

    user = find_user_by_email(EMAIL)
    assert user.tf_primary_method == "authenticator"
    assert user.tf_totp_secret == "a secret"
