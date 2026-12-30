"""Notifications which the host of this server sends to the users who subscribed to their type."""

from __future__ import annotations

from flexmeasures.data import db
from flexmeasures.utils.time_utils import server_now


class SystemNotificationType(db.Model):
    """A type of notification that users can subscribe to, such as announcements of downtime.

    The database migrations add the types; there is no form to edit them.
    """

    __tablename__ = "system_notification_type"

    id = db.Column(db.Integer, autoincrement=True, primary_key=True)
    name = db.Column(db.String(80), nullable=False, unique=True)
    description = db.Column(db.Text, nullable=False, default="")

    def __repr__(self) -> str:
        return f"<SystemNotificationType {self.id}: {self.name}>"


class SystemNotificationSubscription(db.Model):
    """A user's explicit choice about a type of system notification.

    A row stores an explicit choice (`subscribed`); without a row, the role decides:
    account admins are subscribed to every type, and other users to none.
    This is how `AutomationMonitoring` works, too.
    """

    __tablename__ = "users_system_notification_types"

    user_id = db.Column(
        db.Integer,
        db.ForeignKey("fm_user.id", ondelete="CASCADE"),
        primary_key=True,
    )
    notification_type_id = db.Column(
        db.Integer,
        db.ForeignKey(
            "system_notification_type.id",
            # The name our naming convention gives is longer than Postgres allows.
            name="users_system_notification_types_type_id_fkey",
            ondelete="CASCADE",
        ),
        primary_key=True,
        index=True,
    )
    subscribed = db.Column(db.Boolean, nullable=False)

    def __repr__(self) -> str:
        return f"<SystemNotificationSubscription: user {self.user_id}, type {self.notification_type_id}, subscribed: {self.subscribed}>"


class SystemNotification(db.Model):
    """A notification that was sent to the subscribers of its type."""

    __tablename__ = "system_notification"

    id = db.Column(db.Integer, autoincrement=True, primary_key=True)
    sent_at = db.Column(db.DateTime(timezone=True), nullable=False, default=server_now)
    type_id = db.Column(
        db.Integer, db.ForeignKey("system_notification_type.id"), nullable=False
    )
    title = db.Column(db.String(255), nullable=False)
    body = db.Column(db.Text, nullable=False)
    # Stays on record when the sender is deleted.
    sending_user_id = db.Column(
        db.Integer, db.ForeignKey("fm_user.id", ondelete="SET NULL"), nullable=True
    )

    type = db.relationship("SystemNotificationType")
    sending_user = db.relationship("User")

    def __repr__(self) -> str:
        return f"<SystemNotification {self.id}: {self.title!r}>"
