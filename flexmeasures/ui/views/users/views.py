from __future__ import annotations

from flask import request
from flask_classful import FlaskView
from flask_security import login_required, current_user
from werkzeug.exceptions import Forbidden, Unauthorized
from sqlalchemy import select

from flexmeasures.auth.policy import check_access, ADMIN_ROLE, ROLE_DISPLAY_ORDER
from flexmeasures.data import db
from flexmeasures.data.models.audit_log import AuditLog
from flexmeasures.data.models.user import User, Role, Account
from flexmeasures.data.services.automation_monitoring import (
    get_notification_subscriptions,
)
from flexmeasures.data.services.system_notifications import (
    get_system_notification_choices,
)
from flexmeasures.data.services.users import (
    get_user_by_id_or_raise_notfound,
)
from flexmeasures.api.common.utils.api_utils import get_accessible_accounts
from flexmeasures.ui.utils.view_utils import render_flexmeasures_template
from flexmeasures.ui.utils.breadcrumb_utils import get_breadcrumb_info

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
            get_notification_subscriptions(user)
            if user is not None and can_edit_user_details
            else []
        ),
        system_notification_choices=(
            get_system_notification_choices(user)
            if user is not None and can_edit_user_details
            else []
        ),
        breadcrumb_info=get_breadcrumb_info(user),
    )


def accounts_to_create_users_in() -> list[Account]:
    """The organisations the current user may create users in, by name."""
    accounts = []
    for account in sorted(get_accessible_accounts(), key=lambda a: a.name.lower()):
        try:
            check_access(account, "manage-users")
        except (Forbidden, Unauthorized):
            continue
        accounts.append(account)
    return accounts


class UserCrudUI(FlaskView):
    route_base = "/users"
    trailing_slash = False

    @login_required
    def index(self):
        """/users"""
        include_inactive = request.args.get("include_inactive", "0") != "0"
        return render_flexmeasures_template(
            "users/users.html",
            include_inactive=include_inactive,
            accounts_to_create_users_in=accounts_to_create_users_in(),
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
