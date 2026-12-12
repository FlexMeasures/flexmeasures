from __future__ import annotations

from flask import redirect, request
from flask_classful import FlaskView, route
from flask_security import login_required, current_user
from werkzeug.exceptions import BadRequest, Forbidden, Unauthorized
from sqlalchemy import select

from flexmeasures.auth.policy import check_access, ADMIN_ROLE, ROLE_DISPLAY_ORDER
from flexmeasures.data import db
from flexmeasures.data.models.audit_log import AuditLog
from flexmeasures.data.models.user import User, Role, Account
from flexmeasures.data.services.automation_monitoring import (
    get_notification_subscriptions,
    set_monitored_accounts,
)
from flexmeasures.data.services.users import (
    get_user_by_id_or_raise_notfound,
)
from flexmeasures.ui.utils.view_utils import render_flexmeasures_template
from flexmeasures.ui.utils.breadcrumb_utils import get_breadcrumb_info
from flexmeasures.utils.time_utils import server_now

"""
User Crud views for admins and consultants.
"""


def render_user(user: User | None, msg: str | None = None):
    """Renders the user details page."""
    user_can_view_account_auditlog = True
    try:
        check_access(AuditLog.account_table_acl(user.account), "read")
    except (Forbidden, Unauthorized):
        user_can_view_account_auditlog = False
    user_view_user_auditlog = True
    try:
        check_access(AuditLog.user_table_acl(user), "read")
    except (Forbidden, Unauthorized):
        user_view_user_auditlog = False

    can_edit_user_details = True
    try:
        check_access(
            user, "edit-profile" if current_user.id == user.id else "manage-users"
        )
    except (Forbidden, Unauthorized):
        can_edit_user_details = False
    can_reset_password = True
    try:
        check_access(user, "reset-password")
    except (Forbidden, Unauthorized):
        can_reset_password = False

    roles = {}
    role_descriptions = {}
    role_rank = {name: rank for rank, name in enumerate(ROLE_DISPLAY_ORDER)}

    def role_sort_key(name: str) -> tuple[int, str]:
        return role_rank.get(name, len(role_rank)), name.casefold()

    available_roles = sorted(
        db.session.scalars(select(Role)).all(),
        key=lambda role: role_sort_key(role.name),
    )
    for role in available_roles:
        role_descriptions[role.name] = role.description or ""
        if role.name != ADMIN_ROLE:
            roles[role.name] = role.id

    user_roles = []
    if user is not None:
        user_roles = sorted(
            (role.name for role in user.flexmeasures_roles), key=role_sort_key
        )

    return render_flexmeasures_template(
        "users/user.html",
        can_view_account_auditlog=user_can_view_account_auditlog,
        can_view_user_auditlog=user_view_user_auditlog,
        can_edit_user_details=can_edit_user_details,
        can_reset_password=can_reset_password,
        user=user,
        user_roles=user_roles,
        roles=roles,
        role_descriptions=role_descriptions,
        role_display_order=ROLE_DISPLAY_ORDER,
        asset_count=user.account.number_of_assets,
        msg=msg,
        notification_subscriptions=(
            get_notification_subscriptions(user) if user is not None else []
        ),
        breadcrumb_info=get_breadcrumb_info(user),
    )


class UserCrudUI(FlaskView):
    route_base = "/users"
    trailing_slash = False

    @login_required
    def index(self):
        """/users"""
        include_inactive = request.args.get("include_inactive", "0") != "0"
        accounts = db.session.scalars(select(Account).order_by(Account.name)).all()
        return render_flexmeasures_template(
            "users/users.html", include_inactive=include_inactive, accounts=accounts
        )

    @login_required
    def get(self, id: str):
        """GET from /users/<id>"""
        user: User = get_user_by_id_or_raise_notfound(id)
        check_access(user, "read")
        return render_user(user)

    @login_required
    def auditlog(self, id: str):
        """/users/auditlog/<id>
        View all user actions.
        """
        user: User = get_user_by_id_or_raise_notfound(id)
        check_access(AuditLog.user_table_acl(user), "read")
        return render_flexmeasures_template(
            "users/user_audit_log.html",
            user=user,
        )

    @route("/<id>/notifications", methods=["POST"])
    @login_required
    def notifications(self, id: str):
        """POST /users/<id>/notifications
        Save the user's automation notification subscriptions.
        """
        user: User = get_user_by_id_or_raise_notfound(id)
        check_access(
            user, "edit-profile" if current_user.id == user.id else "manage-users"
        )
        try:
            account_ids = [
                int(account_id) for account_id in request.form.getlist("account_id")
            ]
        except ValueError:
            raise BadRequest("Invalid account ID.")
        try:
            set_monitored_accounts(user, account_ids)
        except ValueError as exc:
            raise BadRequest(str(exc))
        db.session.add(
            AuditLog(
                event_datetime=server_now(),
                event=f"Updated automation monitoring subscriptions for user {user.username}",
                active_user_id=current_user.id,
                active_user_name=current_user.username,
                affected_user_id=user.id,
            )
        )
        db.session.commit()
        return redirect(f"/users/{user.id}")
