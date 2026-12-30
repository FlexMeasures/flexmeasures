"""The endpoint the notifications dialogue saves a user's automation notification subscriptions through."""

from __future__ import annotations

import pytest
from flask import url_for
from sqlalchemy import select

from flexmeasures.data.models.audit_log import AuditLog
from flexmeasures.data.models.user import User
from flexmeasures.data.services.automation_monitoring import (
    get_monitored_account_ids,
    set_monitored_accounts,
)
from flexmeasures.data.services.users import find_user_by_email


def account_id_of(email: str) -> int:
    return find_user_by_email(email).account_id


def user_id_of(email: str) -> int:
    return find_user_by_email(email).id


def reload_user(fresh_db, email: str) -> User:
    """Read the user back, since a request works on a session of its own."""
    return fresh_db.session.scalars(select(User).filter_by(email=email)).one()


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_saving_your_own_subscriptions(
    client, fresh_db, setup_roles_users_fresh_db, requesting_user
):
    """A user sets their own subscriptions, and the endpoint answers with the saved set."""
    account_id = requesting_user.account_id

    response = client.patch(
        url_for("UserNotificationsAPI:notifications", id=requesting_user.id),
        json={"accounts": [account_id]},
    )

    assert response.status_code == 200
    assert response.json["accounts"] == [
        {"account": account_id, "subscribed": True, "effective": True}
    ]
    assert get_monitored_account_ids(reload_user(fresh_db, requesting_user.email)) == {
        account_id
    }


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_saving_an_empty_set_unsubscribes(
    client, fresh_db, setup_roles_users_fresh_db, requesting_user
):
    """Sending no accounts at all unsubscribes the user, which is how the dialogue unticks the last box."""
    set_monitored_accounts(requesting_user, [requesting_user.account_id])

    response = client.patch(
        url_for("UserNotificationsAPI:notifications", id=requesting_user.id),
        json={"accounts": []},
    )

    assert response.status_code == 200
    assert response.json["accounts"] == [
        {
            "account": requesting_user.account_id,
            "subscribed": False,
            "effective": True,
        }
    ]
    assert (
        get_monitored_account_ids(reload_user(fresh_db, requesting_user.email)) == set()
    )


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user_2@seita.nl"], indirect=True
)
def test_an_account_admin_saves_the_subscriptions_of_their_users(
    client, fresh_db, setup_roles_users_fresh_db, requesting_user
):
    """An account admin may set the subscriptions of a user in their account."""
    user_id = user_id_of("test_prosumer_user@seita.nl")
    account_id = account_id_of("test_prosumer_user@seita.nl")

    response = client.patch(
        url_for("UserNotificationsAPI:notifications", id=user_id),
        json={"accounts": [account_id]},
    )

    assert response.status_code == 200
    assert get_monitored_account_ids(
        reload_user(fresh_db, "test_prosumer_user@seita.nl")
    ) == {account_id}


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_saving_the_subscriptions_of_a_user_of_another_account_is_forbidden(
    client, fresh_db, setup_roles_users_fresh_db, requesting_user
):
    """A plain user may not set the subscriptions of a user in another account."""
    other_user_id = user_id_of("test_dummy_user_3@seita.nl")

    response = client.patch(
        url_for("UserNotificationsAPI:notifications", id=other_user_id),
        json={"accounts": []},
    )

    assert response.status_code == 403
    assert (
        get_monitored_account_ids(reload_user(fresh_db, "test_dummy_user_3@seita.nl"))
        == set()
    )


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_a_plain_member_may_not_save_another_users_subscriptions(
    client, fresh_db, setup_roles_users_fresh_db, requesting_user
):
    """Reading another user of your account does not allow setting their subscriptions: that takes the account admin role."""
    same_account_user_id = user_id_of("test_prosumer_user_3@seita.nl")

    response = client.patch(
        url_for("UserNotificationsAPI:notifications", id=same_account_user_id),
        json={"accounts": []},
    )

    assert response.status_code == 403
    assert (
        get_monitored_account_ids(
            reload_user(fresh_db, "test_prosumer_user_3@seita.nl")
        )
        == set()
    )


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_an_account_the_user_may_not_monitor_is_refused(
    client, fresh_db, setup_roles_users_fresh_db, requesting_user
):
    """Subscribing to an account outside the user's own (and, as a consultant, its clients) is refused with the service's own message."""
    response = client.patch(
        url_for("UserNotificationsAPI:notifications", id=requesting_user.id),
        json={"accounts": [account_id_of("test_dummy_user_3@seita.nl")]},
    )

    assert response.status_code == 422
    assert "may not monitor" in response.json["message"]
    assert (
        get_monitored_account_ids(reload_user(fresh_db, requesting_user.email)) == set()
    )


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_listing_an_account_twice_is_refused(
    client, fresh_db, setup_roles_users_fresh_db, requesting_user
):
    """The saved set holds each account once, so a request listing one twice is refused rather than silently deduplicated."""
    response = client.patch(
        url_for("UserNotificationsAPI:notifications", id=requesting_user.id),
        json={"accounts": [requesting_user.account_id, requesting_user.account_id]},
    )

    assert response.status_code == 422
    assert (
        get_monitored_account_ids(reload_user(fresh_db, requesting_user.email)) == set()
    )


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_saving_subscriptions_is_visible_in_the_organisations_audit_log(
    client, fresh_db, setup_roles_users_fresh_db, requesting_user
):
    """The subscription change is audit-logged with the affected account set, so the organisation's audit log shows it."""
    response = client.patch(
        url_for("UserNotificationsAPI:notifications", id=requesting_user.id),
        json={"accounts": [requesting_user.account_id]},
    )

    assert response.status_code == 200
    record = fresh_db.session.scalars(
        select(AuditLog).where(
            AuditLog.affected_user_id == requesting_user.id,
            AuditLog.event.ilike("%notification subscriptions%"),
        )
    ).one()
    assert record.affected_account_id == requesting_user.account_id
    assert "notification subscriptions" in record.event


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_an_unknown_user_is_not_found(
    client, fresh_db, setup_roles_users_fresh_db, requesting_user
):
    """The endpoint answers 404 for a user ID that does not exist."""
    response = client.patch(
        url_for("UserNotificationsAPI:notifications", id=987654),
        json={"accounts": []},
    )

    assert response.status_code == 404


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_saving_system_notification_types(
    client,
    fresh_db,
    setup_roles_users_fresh_db,
    system_notification_types_fresh_db,
    requesting_user,
):
    """A user subscribes to a type of system notification, and a request that leaves the types out keeps that subscription."""
    downtime_id, releases_id = [
        notification_type.id for notification_type in system_notification_types_fresh_db
    ]
    url = url_for("UserNotificationsAPI:notifications", id=requesting_user.id)
    expected = [
        {"type": downtime_id, "subscribed": False},
        {"type": releases_id, "subscribed": True},
    ]

    response = client.patch(
        url, json={"accounts": [], "system-notification-types": [releases_id]}
    )
    assert response.status_code == 200
    assert response.json["system-notification-types"] == expected

    response = client.patch(url, json={"accounts": []})
    assert response.json["system-notification-types"] == expected


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_an_unknown_system_notification_type_saves_nothing(
    client, fresh_db, setup_roles_users_fresh_db, requesting_user
):
    """The request is refused as a whole, so the accounts in it are not saved either."""
    response = client.patch(
        url_for("UserNotificationsAPI:notifications", id=requesting_user.id),
        json={
            "accounts": [requesting_user.account_id],
            "system-notification-types": [987654],
        },
    )

    assert response.status_code == 422
    fresh_db.session.rollback()
    assert (
        get_monitored_account_ids(reload_user(fresh_db, requesting_user.email)) == set()
    )
