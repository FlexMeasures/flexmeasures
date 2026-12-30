"""
Endpoints that manage a user's notification subscriptions, for the notifications dialogue of the UI.

They answer JSON, so that the dialogue can save without leaving the page, and report the outcome in a toast.
"""

from __future__ import annotations

from flask_classful import FlaskView, route
from flask_json import as_json
from flask_security import auth_required, current_user
from marshmallow import Schema, ValidationError, fields
from webargs.flaskparser import use_kwargs
from werkzeug.exceptions import UnprocessableEntity

from flexmeasures.auth.policy import check_access
from flexmeasures.data import db
from flexmeasures.data.services.automation_monitoring import (
    get_notification_subscriptions,
    set_monitored_accounts,
)
from flexmeasures.data.services.system_notifications import (
    get_system_notification_choices,
    set_system_notification_types,
)
from flexmeasures.data.services.users import (
    create_user_audit_log,
    get_user_by_id_or_raise_notfound,
)


def is_a_set_of_unique_account_ids(account_ids: list[int]) -> None:
    """Validate that no account is listed twice, since the request sets the user's subscriptions."""
    if len(set(account_ids)) != len(account_ids):
        raise ValidationError("Each account may be listed only once.")


class NotificationSubscriptionsSchema(Schema):
    """The accounts whose failed automations, and the types of system notifications, a user wants to hear about, replacing their current subscriptions."""

    account_ids = fields.List(
        fields.Int(),
        data_key="accounts",
        required=True,
        validate=is_a_set_of_unique_account_ids,
        metadata=dict(
            description="The IDs of the accounts whose failed automations the user subscribes to.",
            example=[1, 3],
        ),
    )
    system_notification_type_ids = fields.List(
        fields.Int(),
        data_key="system-notification-types",
        load_default=None,
        metadata=dict(
            description="The IDs of the types of system notifications the user subscribes to. If left out, these subscriptions stay as they are.",
            example=[1, 2],
        ),
    )


class UserNotificationsAPI(FlaskView):
    """
    The subscriptions of one user, as the notifications dialogue of the UI reads and writes them.

    Like the other endpoints of this blueprint, they are not part of the official API.
    They exist to support the FlexMeasures UI, and may change or disappear in any FlexMeasures version.
    """

    route_base = "/users"
    trailing_slash = False
    decorators = [auth_required()]

    @route("/<id>/notifications", methods=["PATCH"])
    @use_kwargs(NotificationSubscriptionsSchema, location="json")
    @as_json
    def notifications(
        self,
        id: str,
        account_ids: list[int],
        system_notification_type_ids: list[int] | None = None,
    ):
        """Replace the subscriptions of the user with these, and answer with the subscriptions that are saved.

        A user may set their own subscriptions, and an account admin those of the users in their account.
        Organisations the user may not monitor are refused, with the service's own message.
        """
        user = get_user_by_id_or_raise_notfound(id)
        check_access(
            user, "edit-profile" if current_user.id == user.id else "manage-users"
        )
        try:
            set_monitored_accounts(user, account_ids)
            if system_notification_type_ids is not None:
                set_system_notification_types(user, system_notification_type_ids)
        except ValueError as exc:
            raise UnprocessableEntity(str(exc))
        db.session.add(
            create_user_audit_log("updated their notification subscriptions", user)
        )
        db.session.commit()
        return {
            "accounts": [
                {
                    "account": subscription.account.id,
                    "subscribed": subscription.subscribed,
                    "effective": subscription.effective,
                }
                for subscription in get_notification_subscriptions(user)
            ],
            "system-notification-types": [
                {"type": choice.type.id, "subscribed": choice.subscribed}
                for choice in get_system_notification_choices(user)
            ],
        }
