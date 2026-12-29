from datetime import datetime, timedelta

import pytest
from flask import url_for, request
from flask_security import url_for_security
from sqlalchemy import select

from flexmeasures.api.tests.utils import UserContext
from flexmeasures.data.services.users import find_user_by_email
from flexmeasures.data.models.audit_log import AuditLog
from flexmeasures.data.models.user import Account, User, Role
from flexmeasures.auth.policy import ACCOUNT_READER_ROLE
from flexmeasures.utils.time_utils import server_now


@pytest.mark.parametrize(
    "requesting_user, status_code",
    [
        (None, 401),
        ("test_prosumer_user@seita.nl", 403),
        ("test_prosumer_user_2@seita.nl", 200),
        ("test_admin_user@seita.nl", 200),
        ("inactive_user@seita.nl", 401),
        ("inactive_admin@seita.nl", 401),
    ],
    indirect=["requesting_user"],
)
def test_user_reset_password(
    fresh_db, app, client, setup_inactive_user_fresh_db, requesting_user, status_code
):
    """
    Reset the password of User 2.
    Only the admin user and User 2 themselves are allowed to do that.
    """
    with UserContext("test_prosumer_user_2@seita.nl") as user2:
        user2_id = user2.id
        old_password = user2.password
    with app.mail.record_messages() as outbox:
        pwd_reset_response = client.patch(
            url_for("UserAPI:reset_user_password", id=user2_id),
            query_string={},
        )
        print("Server responded with:\n%s" % pwd_reset_response.json)

        assert pwd_reset_response.status_code == status_code
        if status_code != 200:
            return

        assert fresh_db.session.execute(
            select(AuditLog).filter_by(
                affected_user_id=user2.id,
                event=f"Password reset for user {user2.username}",
                active_user_id=requesting_user.id,
            )
        ).scalar_one_or_none()

        user2 = find_user_by_email("test_prosumer_user_2@seita.nl")
        assert len(outbox) == 2
        assert "has been reset" in outbox[0].subject
        pwd_reset_instructions = outbox[1]
        assert old_password != user2.password
        assert "reset instructions" in pwd_reset_instructions.subject
        assert (
            "reset your password:\n\n%sreset/" % request.host_url
            in pwd_reset_instructions.body
        )


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_account_reader_cannot_initiate_password_reset(
    fresh_db, app, client, setup_roles_users_fresh_db, requesting_user
):
    """Account readers cannot reset themselves through API or public recovery."""
    role = Role(name=ACCOUNT_READER_ROLE)
    fresh_db.session.add(role)
    requesting_user.flexmeasures_roles = [role]
    fresh_db.session.flush()

    with app.mail.record_messages() as outbox:
        api_response = client.patch(
            url_for("UserAPI:reset_user_password", id=requesting_user.id)
        )
        recovery_response = client.post(
            url_for_security("forgot_password"), data={"email": requesting_user.email}
        )

    assert api_response.status_code == 403
    assert recovery_response.status_code == 200
    assert not outbox


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user_2@seita.nl"], indirect=True
)
def test_account_admin_can_reset_account_reader_password(
    fresh_db, app, client, setup_roles_users_fresh_db, requesting_user
):
    """An account admin can still initiate recovery for an account reader."""
    target = find_user_by_email("test_prosumer_user@seita.nl")
    role = Role(name=ACCOUNT_READER_ROLE)
    fresh_db.session.add(role)
    target.flexmeasures_roles = [role]
    fresh_db.session.flush()

    with app.mail.record_messages() as outbox:
        response = client.patch(url_for("UserAPI:reset_user_password", id=target.id))

    assert response.status_code == 200
    assert len(outbox) == 2


#  This test can also be found in test_api_v3_0_users.py, the difference is
#  that this makes modifications to the db(and thats best to be in a seperate db session,
#  in order not to affect other tests) while the other doesn't
@pytest.mark.parametrize(
    "requesting_user, expected_status_code, user_to_update, expected_role",
    [
        # Admin updates user 4 (initially no roles) to become admin-reader & consultant
        ("test_admin_user@seita.nl", 200, 4, ["admin-reader", "consultant"]),
        # Admin updates user 5 (initially an account-admin), removing the account-admin role
        ("test_admin_user@seita.nl", 200, 5, []),
    ],
    indirect=["requesting_user"],
)
def test_user_role_successful_modification_permission(
    fresh_db,
    client,
    setup_roles_users_fresh_db,
    requesting_user,
    expected_status_code,
    user_to_update,
    expected_role,
):
    user = fresh_db.session.get(User, user_to_update)
    username, account_id = user.username, user.account_id
    previous_ids = set(fresh_db.session.scalars(select(AuditLog.id)).all())
    patch_user_response = client.patch(
        url_for("UserAPI:patch", id=user_to_update),
        json={
            "flexmeasures_roles": list(
                fresh_db.session.scalars(
                    select(Role.id).where(Role.name.in_(expected_role))
                )
            )
        },
    )

    print("Server responded with:\n%s" % patch_user_response.data)
    assert patch_user_response.status_code == expected_status_code
    logs = fresh_db.session.scalars(
        select(AuditLog).filter_by(affected_user_id=user_to_update)
    ).all()
    logs = [log for log in logs if log.id not in previous_ids]
    assert len(logs) == 1
    event = logs[0].event
    assert username in event
    assert str(user_to_update) in event
    assert ("Added role(s)" if expected_role else "Removed role(s)") in event
    assert logs[0].active_user_id == requesting_user.id
    assert logs[0].affected_account_id == account_id

    account_audit_response = client.get(url_for("AccountAPI:auditlog", id=account_id))
    assert account_audit_response.status_code == 200
    assert event in [log["event"] for log in account_audit_response.json]


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
@pytest.mark.parametrize(
    "initial_active, active", [(True, True), (True, False), (False, True)]
)
def test_user_active_status_audit(
    fresh_db,
    client,
    setup_roles_users_fresh_db,
    requesting_user,
    initial_active,
    active,
):
    """Status changes identify the user and values; unchanged status adds no entry."""
    user = find_user_by_email("test_prosumer_user@seita.nl")
    user.active = initial_active
    fresh_db.session.commit()
    previous_ids = set(fresh_db.session.scalars(select(AuditLog.id)).all())

    response = client.patch(
        url_for("UserAPI:patch", id=user.id), json={"active": active}
    )

    assert response.status_code == 200, response.json
    logs = fresh_db.session.scalars(
        select(AuditLog).filter_by(affected_user_id=user.id)
    ).all()
    logs = [log for log in logs if log.id not in previous_ids]
    if active == initial_active:
        assert not logs
    else:
        assert len(logs) == 1
        assert user.username in logs[0].event
        assert str(user.id) in logs[0].event
        assert f"from '{initial_active}' to '{active}'" in logs[0].event


@pytest.mark.parametrize(
    "requesting_user, account_name, status_code",
    [
        (
            "test_prosumer_user_2@seita.nl",
            "Test Prosumer Account",
            201,
        ),  # An acct-admin of "Prosumer" account
        (
            "test_dummy_account_admin@seita.nl",
            "Test Prosumer Account",
            403,
        ),  # An acct-admin of another account (Dummy account)
        (
            "test_admin_reader_user@seita.nl",
            "Test Dummy Account",
            403,
        ),  # An admin-reader of "Dummy" account
    ],
    indirect=["requesting_user"],
)
def test_user_creation_api(
    fresh_db,
    client,
    setup_roles_users_fresh_db,
    setup_accounts_fresh_db,
    requesting_user,
    account_name,
    status_code,
):
    """
    Test user creation endpoint.

    Only user with the right permissions can create a user in a certain account.
    In this case the user is required to have the "create-children" perm for that account.
    """

    account = fresh_db.session.execute(
        select(Account).filter_by(name=account_name)
    ).scalar_one()

    user_creation_response = client.post(
        url_for("UserAPI:post"),
        json={
            "email": "new_user@seita.nl",
            "username": "new_user",
            "account_id": account.id,
        },
    )
    print("Server responded with:\n%s" % user_creation_response.data)
    assert user_creation_response.status_code == status_code


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
@pytest.mark.parametrize("sort_by", ["lastLogin", "lastSeen"])
@pytest.mark.parametrize("sort_dir", ["asc", "desc"])
def test_get_users_sorted_by_activity_lists_absent_users_last(
    fresh_db, client, setup_inactive_user_fresh_db, requesting_user, sort_by, sort_dir
):
    """Users who never logged in, or were never seen, come last in either sort direction, and the user ID breaks ties among them."""
    column = {"lastLogin": "last_login_at", "lastSeen": "last_seen_at"}[sort_by]
    user = find_user_by_email("test_prosumer_user_2@seita.nl")
    setattr(user, column, server_now() - timedelta(days=1))
    fresh_db.session.commit()

    response = client.get(
        url_for("UserAPI:index"),
        query_string={
            "include_inactive": True,
            "sort-by": sort_by,
            "sort-dir": sort_dir,
        },
    )
    assert response.status_code == 200, response.json
    users = response.json
    activity = [u[column] for u in users]
    assert any(a is None for a in activity), "the test needs users without activity"
    first_absent = activity.index(None)
    assert all(
        a is None for a in activity[first_absent:]
    ), f"users without activity should come last, got {activity}"
    present = [datetime.fromisoformat(a) for a in activity[:first_absent]]
    assert present, "the test needs users with activity"
    assert present == sorted(present, reverse=sort_dir == "desc")
    absent_ids = [u["id"] for u in users[first_absent:]]
    assert absent_ids == sorted(absent_ids)


@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
@pytest.mark.parametrize("sort_dir", ["asc", "desc"])
def test_get_users_sorted_by_id(
    fresh_db, client, setup_inactive_user_fresh_db, requesting_user, sort_dir
):
    """The user listing can be sorted by user ID."""
    response = client.get(
        url_for("UserAPI:index"),
        query_string={"include_inactive": True, "sort-by": "id", "sort-dir": sort_dir},
    )
    assert response.status_code == 200, response.json
    ids = [u["id"] for u in response.json]
    assert len(ids) > 1
    assert ids == sorted(ids, reverse=sort_dir == "desc")



@pytest.mark.parametrize(
    "requesting_user", ["test_admin_user@seita.nl"], indirect=True
)
def test_user_creation_with_refused_email(
    client,
    setup_roles_users_fresh_db,
    setup_accounts_fresh_db,
    requesting_user,
):
    """An email address the datastore refuses should not cause a 500."""
    account = setup_accounts_fresh_db["Test Prosumer Account"]
    response = client.post(
        url_for("UserAPI:post"),
        json={
            "username": "new_user",
            "email": "new_user@example.invalid",
            "account_id": account.id,
        },
    )
    print("Server responded with:\n%s" % response.json)
    assert response.status_code == 422
