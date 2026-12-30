from __future__ import annotations

from flask import current_app, request
from sqlalchemy import or_, select
from werkzeug.exceptions import Forbidden, Unauthorized
from flask_classful import FlaskView, route
from flask_security import login_required
from flask_security.core import current_user

from flexmeasures.auth.policy import (
    user_can_add_accounts,
    user_has_admin_access,
    check_access,
    FlexMeasuresPlatform,
    CONSULTANCY_ACCOUNT_ROLE,
)

from flexmeasures.ui.utils.view_utils import (
    asset_type_icons,
    render_flexmeasures_template,
)
from flexmeasures.ui.utils.breadcrumb_utils import get_breadcrumb_info
from flexmeasures.data.models.audit_log import AuditLog
from flexmeasures.data.models.user import Account, AccountRole, Plan
from flexmeasures.data.services.accounts import (
    get_account_by_id_or_raise_notfound,
    get_accounts,
    get_audit_log_records,
)
from flexmeasures.data.services.plan_quotas import (
    get_plan_quota_warning,
    get_plan_usage,
)
from flexmeasures.data import db
from flexmeasures.ui.views import (
    ATTRIBUTES_FIELD_LABEL,
    ATTRIBUTES_FIELD_DESCRIPTION,
)
from flexmeasures.utils.secrets_utils import get_secret_overview


class AccountCrudUI(FlaskView):
    route_base = "/accounts"
    trailing_slash = False

    @login_required
    def index(self):
        """/accounts"""

        user_can_create_account = user_can_add_accounts()
        if user_has_admin_access(current_user, "read"):
            accessible_accounts = get_accounts()
        else:
            accessible_accounts = [current_user.account] + (
                current_user.account.get_all_client_accounts()
                if "consultant" in current_user.roles
                else []
            )
        account_role_options = sorted(
            {
                role.name
                for account in accessible_accounts
                for role in account.account_roles
            }
        )

        return render_flexmeasures_template(
            "accounts/accounts.html",
            user_can_create_account=user_can_create_account,
            account_role_options=account_role_options,
        )

    @route("/new", methods=["GET"])
    @login_required
    def new(self):
        """/accounts/new"""
        check_access(FlexMeasuresPlatform.init(), "edit-account")
        user_is_admin = user_has_admin_access(current_user, "read")
        if user_is_admin:
            potential_consultant_accounts = get_accounts()
        else:
            # Consultants may attach the new account to their own account, or to any of
            # their client accounts (at any depth) that is a consultancy itself.
            potential_consultant_accounts = [current_user.account] + [
                client
                for client in current_user.account.get_all_client_accounts()
                if client.has_role(CONSULTANCY_ACCOUNT_ROLE)
            ]
        selected_consultancy_account_id = request.args.get(
            "consultancy_account_id", default=None, type=int
        )
        if selected_consultancy_account_id is not None and not any(
            account.id == selected_consultancy_account_id
            for account in potential_consultant_accounts
        ):
            # Not an account this user may attach the new account to
            selected_consultancy_account_id = None
        selected_consultancy_account_name = None
        if selected_consultancy_account_id is not None:
            selected_consultancy_account = db.session.get(
                Account, selected_consultancy_account_id
            )
            if selected_consultancy_account is not None:
                selected_consultancy_account_name = selected_consultancy_account.name
        if not user_is_admin and selected_consultancy_account_id is None:
            selected_consultancy_account_id = current_user.account.id
            selected_consultancy_account_name = current_user.account.name
        return render_flexmeasures_template(
            "accounts/account_create.html",
            user_is_admin=user_is_admin,
            accounts=potential_consultant_accounts,
            selected_consultancy_account_id=selected_consultancy_account_id,
            selected_consultancy_account_name=selected_consultancy_account_name,
        )

    @login_required
    def get(self, account_id: str):
        """/accounts/<account_id>"""
        account = get_account_by_id_or_raise_notfound(account_id)
        check_access(account, "read")
        if account.consultancy_account_id:
            consultancy_account = db.session.execute(
                select(Account).filter_by(id=account.consultancy_account_id)
            ).scalar_one_or_none()
            if consultancy_account:
                account.consultancy_account.name = consultancy_account.name
        # admins can set all accounts as admins, others cannot set any
        potential_consultant_accounts = (
            get_accounts() if user_has_admin_access(current_user, "read") else []
        )
        # Only admins get to assign a plan, and only a plan we still hand out
        # (or the legacy plan the account happens to be on already).
        # Assigning is an update, so admin-readers do not get the plans to choose from.
        assignable_plans = (
            db.session.scalars(
                select(Plan)
                .filter(or_(Plan.legacy.is_(False), Plan.id == account.plan_id))
                .order_by(Plan.name)
            ).all()
            if user_has_admin_access(current_user, "update")
            else []
        )

        user_can_view_account_auditlog = True
        try:
            check_access(AuditLog.account_table_acl(account), "read")
        except (Forbidden, Unauthorized):
            user_can_view_account_auditlog = False

        user_can_update_account = True
        try:
            check_access(account, "edit-account")
        except (Forbidden, Unauthorized):
            user_can_update_account = False

        user_can_create_children = True
        try:
            check_access(account, "manage-users")
        except (Forbidden, Unauthorized):
            user_can_create_children = False

        user_is_admin = user_has_admin_access(current_user, "read")
        can_add_client_account = user_can_add_accounts() and (
            user_is_admin
            or account.id == current_user.account.id
            or (
                # a consultancy client of the current user's account may get new clients of its own
                account.has_role(CONSULTANCY_ACCOUNT_ROLE)
                and any(
                    client.id == account.id
                    for client in current_user.account.get_all_client_accounts()
                )
            )
        )

        account_role_options = {
            role.name: role.id for role in db.session.scalars(select(AccountRole)).all()
        }
        selected_account_roles = [role.name for role in account.account_roles]
        plan = account.plan
        effective_default_rate_limit = (
            plan.default_rate_limit
            if plan is not None and plan.default_rate_limit is not None
            else current_app.config["FLEXMEASURES_API_DEFAULT_RATE_LIMIT"]
        )
        effective_trigger_rate_limit = (
            plan.trigger_rate_limit
            if plan is not None and plan.trigger_rate_limit is not None
            else current_app.config["FLEXMEASURES_API_TRIGGER_RATE_LIMIT"]
        )
        rate_limits_disabled_in_play_mode = (
            current_app.config.get("FLEXMEASURES_MODE") == "play"
        )
        plan_usage = get_plan_usage(db.session, account.id)

        return render_flexmeasures_template(
            "accounts/account.html",
            account=account,
            accounts=potential_consultant_accounts,
            plans=assignable_plans,
            user_is_admin=user_is_admin,
            can_add_client_account=can_add_client_account,
            account_role_options=account_role_options,
            selected_account_roles=selected_account_roles,
            effective_default_rate_limit=effective_default_rate_limit,
            effective_trigger_rate_limit=effective_trigger_rate_limit,
            rate_limits_disabled_in_play_mode=rate_limits_disabled_in_play_mode,
            plan_usage=plan_usage,
            plan_quota_warnings={
                plan.id: get_plan_quota_warning(plan, plan_usage)
                for plan in assignable_plans
            },
            user_can_update_account=user_can_update_account,
            user_can_create_children=user_can_create_children,
            can_view_account_auditlog=user_can_view_account_auditlog,
            asset_type_icons=asset_type_icons(),
            attributes_label=ATTRIBUTES_FIELD_LABEL,
            attributes_description=ATTRIBUTES_FIELD_DESCRIPTION,
            stored_secrets=get_secret_overview(account.secrets),
            breadcrumb_info=get_breadcrumb_info(account),
        )

    @login_required
    def auditlog(self, account_id: str):
        """/accounts/auditlog/<account_id>"""
        account = get_account_by_id_or_raise_notfound(account_id)
        check_access(AuditLog.account_table_acl(account), "read")

        audit_logs = get_audit_log_records(account)

        return render_flexmeasures_template(
            "accounts/account_audit_log.html",
            audit_logs=audit_logs,
            account=account,
            breadcrumb_info=get_breadcrumb_info(account),
        )
