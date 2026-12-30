"""Send notifications from the host to users, and manage which types of them a user is subscribed to."""

from __future__ import annotations

from dataclasses import dataclass

from flask import current_app
from flask_mail import Message
from sqlalchemy import and_, delete, or_, select

from flexmeasures.auth.policy import ACCOUNT_ADMIN_ROLE
from flexmeasures.data import db
from flexmeasures.data.models.system_notifications import (
    SystemNotification,
    SystemNotificationSubscription,
    SystemNotificationType,
)
from flexmeasures.data.models.user import Role, User


@dataclass(frozen=True)
class SystemNotificationChoice:
    """One checkbox of the notifications dialogue: a type of system notification, and whether the user is subscribed to it."""

    type: SystemNotificationType
    subscribed: bool


def get_system_notification_types() -> list[SystemNotificationType]:
    """Return all types of system notifications, in the order they were added."""
    return list(
        db.session.scalars(
            select(SystemNotificationType).order_by(SystemNotificationType.id)
        )
    )


def is_subscribed_by_default(user: User) -> bool:
    """Return whether the user is subscribed to system notifications they made no explicit choice about."""
    return user.has_role(ACCOUNT_ADMIN_ROLE)


def get_system_notification_choices(user: User) -> list[SystemNotificationChoice]:
    """Return each type of system notification, with whether the user is subscribed to it."""
    choices = dict(
        db.session.execute(
            select(
                SystemNotificationSubscription.notification_type_id,
                SystemNotificationSubscription.subscribed,
            ).where(SystemNotificationSubscription.user_id == user.id)
        ).all()
    )
    default = is_subscribed_by_default(user)
    return [
        SystemNotificationChoice(
            type=notification_type,
            subscribed=choices.get(notification_type.id, default),
        )
        for notification_type in get_system_notification_types()
    ]


def set_system_notification_types(user: User, type_ids: list[int]) -> None:
    """Subscribe the user to exactly the given types of system notifications.

    Only a choice that differs from the role's default is stored, so that the other types keep following the role.
    The changes are flushed, not committed: the caller commits, so that one user action is one transaction.

    :raises ValueError: When a type does not exist.
    """
    known_ids = {
        notification_type.id for notification_type in get_system_notification_types()
    }
    unknown_ids = sorted(set(type_ids) - known_ids)
    if unknown_ids:
        raise ValueError(f"Unknown type(s) of system notifications: {unknown_ids}.")
    db.session.execute(
        delete(SystemNotificationSubscription).where(
            SystemNotificationSubscription.user_id == user.id
        )
    )
    default = is_subscribed_by_default(user)
    for type_id in sorted(known_ids):
        subscribed = type_id in type_ids
        if subscribed != default:
            db.session.add(
                SystemNotificationSubscription(
                    user_id=user.id,
                    notification_type_id=type_id,
                    subscribed=subscribed,
                )
            )
    db.session.flush()


def get_subscribers(notification_type: SystemNotificationType) -> list[User]:
    """Return the active users with an email address who are subscribed to this type, by choice or by default."""
    return list(
        db.session.scalars(
            select(User)
            .outerjoin(
                SystemNotificationSubscription,
                and_(
                    SystemNotificationSubscription.user_id == User.id,
                    SystemNotificationSubscription.notification_type_id
                    == notification_type.id,
                ),
            )
            .where(
                User.active.is_(True),
                # In SQL, this also leaves out users whose email is NULL.
                User.email != "",
                or_(
                    SystemNotificationSubscription.subscribed.is_(True),
                    and_(
                        SystemNotificationSubscription.subscribed.is_(None),
                        User.flexmeasures_roles.any(Role.name == ACCOUNT_ADMIN_ROLE),
                    ),
                ),
            )
            .order_by(User.id)
        )
    )


def compose_email(
    notification: SystemNotification, recipient: User, subscriptions_url: str
) -> Message:
    """Return the email that tells this recipient about the notification, and how to unsubscribe."""
    return Message(
        subject=notification.title,
        recipients=[recipient.email],
        body=(
            f"{notification.body}\n\n"
            "--\n"
            f"You receive this email because you are subscribed to notifications of the type '{notification.type.name}'.\n"
            f"To unsubscribe, use the Notifications button on {subscriptions_url}\n"
        ),
    )


def send_system_notification(
    notification: SystemNotification, subscriptions_url: str
) -> tuple[int, list[User]]:
    """Store the notification and email it to each subscriber of its type.

    Each subscriber gets an email of their own, so that they do not see each other's addresses.
    The notification is committed before the first email goes out, so that there is a record of it even if sending is cut short.
    It is removed again if no email could be sent at all, so the history lists only what somebody received.

    :param subscriptions_url:   Where recipients can change their subscriptions.
    :returns:                   The number of emails sent, and the subscribers who could not be emailed.
    """
    subscribers = get_subscribers(notification.type)
    if not subscribers:
        return 0, []
    db.session.add(notification)
    db.session.commit()

    messages = [
        (user, compose_email(notification, user, subscriptions_url))
        for user in subscribers
    ]
    delivered_ids = set()
    try:
        # One connection for all emails, as setting one up for each takes most of the time.
        with current_app.mail.connect() as connection:
            for user, message in messages:
                try:
                    connection.send(message)
                except OSError as exc:  # SMTP errors are OSErrors, too
                    current_app.logger.error(
                        f"Could not email system notification {notification.id} to user {user.id}: {exc}"
                    )
                else:
                    delivered_ids.add(user.id)
    except OSError as exc:
        current_app.logger.error(
            f"Problem with the mail server while sending system notification {notification.id}: {exc}"
        )
    undelivered = [user for user in subscribers if user.id not in delivered_ids]
    if not delivered_ids:
        db.session.delete(notification)
        db.session.commit()
    return len(delivered_ids), undelivered


def get_sent_system_notifications() -> list[SystemNotification]:
    """Return all system notifications that were sent, the latest first."""
    return list(
        db.session.scalars(
            select(SystemNotification).order_by(
                SystemNotification.sent_at.desc(), SystemNotification.id.desc()
            )
        )
    )
