"""Who is subscribed to which system notifications, and what sending one does."""

from __future__ import annotations

import smtplib

import pytest
from flask_mail import Connection
from sqlalchemy import select

from flexmeasures.auth.policy import ACCOUNT_ADMIN_ROLE
from flexmeasures.data.models.system_notifications import (
    SystemNotification,
    SystemNotificationSubscription,
)
from flexmeasures.data.models.user import Role, User
from flexmeasures.data.services.system_notifications import (
    get_subscribers,
    get_system_notification_choices,
    send_system_notification,
    set_system_notification_types,
)
from flexmeasures.data.services.users import find_user_by_email

ACCOUNT_ADMIN = "test_prosumer_user_2@seita.nl"
PLAIN_USER = "test_prosumer_user@seita.nl"
SUBSCRIPTIONS_URL = "https://flexmeasures.example.com/logged-in-user"


def account_admin_emails(db) -> set[str]:
    return set(
        db.session.scalars(
            select(User.email).where(
                User.flexmeasures_roles.any(Role.name == ACCOUNT_ADMIN_ROLE)
            )
        )
    )


def subscriber_emails(notification_type) -> set[str]:
    return {user.email for user in get_subscribers(notification_type)}


def new_notification(notification_type) -> SystemNotification:
    return SystemNotification(
        title="Maintenance on Sunday",
        body="We will be back at noon.",
        type=notification_type,
        sending_user=find_user_by_email("test_admin_user@seita.nl"),
    )


def test_account_admins_are_subscribed_by_default(
    fresh_db, setup_roles_users_fresh_db, system_notification_types_fresh_db
):
    """Without any choice on record, exactly the account admins are subscribed."""
    downtime, _ = system_notification_types_fresh_db
    account_admins = account_admin_emails(fresh_db)
    assert ACCOUNT_ADMIN in account_admins and PLAIN_USER not in account_admins

    assert subscriber_emails(downtime) == account_admins


def test_choices_override_the_default_per_type(
    fresh_db, setup_roles_users_fresh_db, system_notification_types_fresh_db
):
    """An account admin can unsubscribe and another user can subscribe, for one type and not the other."""
    downtime, releases = system_notification_types_fresh_db
    account_admins = account_admin_emails(fresh_db)
    set_system_notification_types(find_user_by_email(ACCOUNT_ADMIN), [releases.id])
    set_system_notification_types(find_user_by_email(PLAIN_USER), [downtime.id])

    assert subscriber_emails(downtime) == account_admins - {ACCOUNT_ADMIN} | {
        PLAIN_USER
    }
    assert subscriber_emails(releases) == account_admins
    for email, expected in (
        (ACCOUNT_ADMIN, [False, True]),
        (PLAIN_USER, [True, False]),
    ):
        choices = get_system_notification_choices(find_user_by_email(email))
        assert [choice.subscribed for choice in choices] == expected


def test_only_choices_that_differ_from_the_default_are_stored(
    fresh_db, setup_roles_users_fresh_db, system_notification_types_fresh_db
):
    """Going back to the default forgets the choice, so that the subscription follows the role again."""
    downtime, releases = system_notification_types_fresh_db
    user = find_user_by_email(ACCOUNT_ADMIN)
    stored = select(SystemNotificationSubscription.notification_type_id)

    set_system_notification_types(user, [releases.id])
    assert fresh_db.session.scalars(stored).all() == [downtime.id]

    set_system_notification_types(user, [downtime.id, releases.id])
    assert fresh_db.session.scalars(stored).all() == []


def test_unknown_types_are_refused(
    fresh_db, setup_roles_users_fresh_db, system_notification_types_fresh_db
):
    with pytest.raises(ValueError, match="Unknown type"):
        set_system_notification_types(find_user_by_email(PLAIN_USER), [987654])


def test_inactive_users_are_not_emailed(
    fresh_db, setup_roles_users_fresh_db, system_notification_types_fresh_db
):
    downtime, _ = system_notification_types_fresh_db
    find_user_by_email(ACCOUNT_ADMIN).active = False

    assert ACCOUNT_ADMIN not in subscriber_emails(downtime)


def test_each_subscriber_gets_an_email_of_their_own(
    app, fresh_db, setup_roles_users_fresh_db, system_notification_types_fresh_db
):
    """Subscribers do not see each other's addresses, and are told how to unsubscribe."""
    downtime, _ = system_notification_types_fresh_db
    account_admins = account_admin_emails(fresh_db)

    with app.mail.record_messages() as outbox:
        result = send_system_notification(new_notification(downtime), SUBSCRIPTIONS_URL)

    assert result == (len(account_admins), [])
    assert all(len(message.send_to) == 1 for message in outbox)
    assert {message.recipients[0] for message in outbox} == account_admins
    assert outbox[0].subject == "Maintenance on Sunday"
    assert outbox[0].body.startswith("We will be back at noon.\n")
    assert SUBSCRIPTIONS_URL in outbox[0].body
    notification = fresh_db.session.scalars(select(SystemNotification)).one()
    assert notification.sending_user.email == "test_admin_user@seita.nl"
    assert notification.sent_at.tzinfo is not None


@pytest.mark.parametrize("refuse_all", [False, True])
def test_refused_emails_are_reported(
    app,
    fresh_db,
    setup_roles_users_fresh_db,
    system_notification_types_fresh_db,
    monkeypatch,
    refuse_all,
):
    """One refused address does not keep the others from being notified, and only a notification that somebody received is kept."""
    downtime, _ = system_notification_types_fresh_db
    number_of_subscribers = len(account_admin_emails(fresh_db))
    send = Connection.send

    def refuse(self, message, *args, **kwargs):
        if refuse_all or message.recipients == [ACCOUNT_ADMIN]:
            raise smtplib.SMTPRecipientsRefused({})
        return send(self, message, *args, **kwargs)

    monkeypatch.setattr(Connection, "send", refuse)
    number_sent, undelivered = send_system_notification(
        new_notification(downtime), SUBSCRIPTIONS_URL
    )

    kept = fresh_db.session.scalars(select(SystemNotification)).all()
    if refuse_all:
        assert (number_sent, len(undelivered)) == (0, number_of_subscribers)
        assert kept == []
    else:
        assert number_sent == number_of_subscribers - 1
        assert [user.email for user in undelivered] == [ACCOUNT_ADMIN]
        assert len(kept) == 1


def test_an_unreachable_mail_server_is_reported(
    app,
    fresh_db,
    setup_roles_users_fresh_db,
    system_notification_types_fresh_db,
    monkeypatch,
):
    """Without a mail server, nobody is notified, and nothing is kept."""
    downtime, _ = system_notification_types_fresh_db

    def refuse_connection(self):
        raise ConnectionRefusedError("no mail server")

    monkeypatch.setattr(Connection, "__enter__", refuse_connection)
    number_sent, undelivered = send_system_notification(
        new_notification(downtime), SUBSCRIPTIONS_URL
    )

    assert number_sent == 0
    assert len(undelivered) == len(account_admin_emails(fresh_db))
    assert fresh_db.session.scalars(select(SystemNotification)).all() == []


def test_without_subscribers_nothing_is_kept(
    app, fresh_db, setup_roles_users_fresh_db, system_notification_types_fresh_db
):
    downtime, _ = system_notification_types_fresh_db
    for user in get_subscribers(downtime):
        set_system_notification_types(user, [])

    assert send_system_notification(new_notification(downtime), SUBSCRIPTIONS_URL) == (
        0,
        [],
    )
    fresh_db.session.commit()
    assert fresh_db.session.scalars(select(SystemNotification)).all() == []
