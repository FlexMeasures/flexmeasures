"""Pages for admins to send notifications to the users of this server, and to look back at the ones that were sent."""

from __future__ import annotations

from flask import flash, redirect, url_for
from flask_classful import FlaskView, route
from flask_security import current_user, login_required, roles_required
from flask_wtf import FlaskForm
from wtforms import SelectField, StringField, TextAreaField
from wtforms.validators import DataRequired, Length, Regexp

from flexmeasures.auth.policy import ADMIN_ROLE
from flexmeasures.data import db
from flexmeasures.data.models.system_notifications import (
    SystemNotification,
    SystemNotificationType,
)
from flexmeasures.data.models.user import User
from flexmeasures.data.services.system_notifications import (
    get_sent_system_notifications,
    get_system_notification_types,
    send_system_notification,
)
from flexmeasures.ui.utils.view_utils import render_flexmeasures_template


class NotificationForm(FlaskForm):
    """What an admin fills in to notify users."""

    title = StringField(
        "Title",
        validators=[
            DataRequired(),
            Length(max=255),
            # It becomes the email's subject, which is a header.
            Regexp(r"^[^\r\n]*\Z", message="The title cannot contain line breaks."),
        ],
        description="The subject of the email.",
    )
    type_id = SelectField(
        "Type",
        coerce=int,
        description="Only users who are subscribed to this type of notification will receive it.",
    )
    body = TextAreaField(
        "Email body",
        validators=[DataRequired()],
        description="Plain text. A note on how to unsubscribe is added below it.",
    )


class NotificationUI(FlaskView):
    """The form to send a notification, and the history of notifications."""

    route_base = "/notifications"
    trailing_slash = False
    decorators = [roles_required(ADMIN_ROLE), login_required]

    def _form(self) -> tuple[NotificationForm, list[SystemNotificationType]]:
        """Return the form, with the types to choose from."""
        notification_types = get_system_notification_types()
        form = NotificationForm()
        form.type_id.choices = [
            (notification_type.id, notification_type.name)
            for notification_type in notification_types
        ]
        return form, notification_types

    def index(self):
        """GET /notifications: the form to send a notification."""
        form, notification_types = self._form()
        return render_flexmeasures_template(
            "notifications/notification_new.html",
            form=form,
            notification_types=notification_types,
        )

    @route("", methods=["POST"])
    def post(self):
        """POST /notifications: send the notification to the subscribers of its type.

        When nothing was sent, the form is shown again as it was filled in.
        """
        form, notification_types = self._form()
        if form.validate_on_submit():
            notification = SystemNotification(
                title=form.title.data.strip(),
                body=form.body.data.replace("\r\n", "\n").strip(),
                type=db.session.get(SystemNotificationType, form.type_id.data),
                sending_user=db.session.get(User, current_user.id),
            )
            number_sent, undelivered = send_system_notification(
                notification,
                subscriptions_url=url_for(
                    "flexmeasures_ui.logged_in_user_view", _external=True
                ),
            )
            if undelivered:
                flash(
                    f"The notification could not be emailed to {len(undelivered)} subscriber(s): "
                    + ", ".join(user.email for user in undelivered),
                    "error",
                )
            if number_sent:
                flash(
                    f"The notification was sent to {number_sent} subscriber(s).",
                    "success",
                )
                # The history page forgets the draft that the browser kept.
                return redirect(url_for("NotificationUI:history", sent=1))
            if not undelivered:
                flash(
                    "Nobody is subscribed to this type of notification, so nothing was sent.",
                    "warning",
                )
        return render_flexmeasures_template(
            "notifications/notification_new.html",
            form=form,
            notification_types=notification_types,
        )

    @route("/history", methods=["GET"])
    def history(self):
        """GET /notifications/history: the notifications that were sent."""
        return render_flexmeasures_template(
            "notifications/notification_history.html",
            notifications=get_sent_system_notifications(),
        )
