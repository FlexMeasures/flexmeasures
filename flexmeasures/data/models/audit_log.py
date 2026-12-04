from __future__ import annotations

import warnings
from collections.abc import Mapping

from flask_security import current_user
from flask_security.core import AnonymousUser
from sqlalchemy import DateTime, Column, Integer, String, ForeignKey, select

from flexmeasures.auth.policy import AuthModelMixin, CONSULTANT_ROLE, ACCOUNT_ADMIN_ROLE
from flexmeasures.data import db
from flexmeasures.data.models.generic_assets import GenericAsset
from flexmeasures.data.models.time_series import Sensor
from flexmeasures.data.models.user import User, Account, Plan
from flexmeasures.utils.time_utils import server_now


def get_current_user_id_name():
    current_user_id, current_user_name = None, None
    if current_user and not isinstance(current_user, AnonymousUser):
        current_user_id, current_user_name = current_user.id, current_user.username
    return current_user_id, current_user_name


def _plan_value(value) -> str:
    """An unset plan field means unlimited, or the server-wide default, rather than Python's None."""
    return "unset" if value is None else repr(value)


class AuditLog(db.Model, AuthModelMixin):
    """
    Model for storing actions that happen to user and tenant accounts
    E.g user creation, password reset etc.
    """

    __tablename__ = "audit_log"
    id = Column(Integer, primary_key=True)
    event_datetime = Column(DateTime())
    event = Column(String(500))
    active_user_name = Column(String(255))
    # No DB-level FK with cascade for any user_id or account_id so that deleting a user preserves the lineage reference in this column.
    active_user_id = Column("active_user_id", Integer(), nullable=True)
    affected_user_id = Column("affected_user_id", Integer(), nullable=True)
    affected_account_id = Column("affected_account_id", Integer(), nullable=True)

    # Relationships to navigate to User and Account without database-level FK constraints
    # This allows audit logs to maintain references to deleted users/accounts for lineage purposes
    # The foreign_keys= parameter inside db.relationship(...) is a SQLAlchemy ORM hint only — it has zero effect on the database schema.
    # It's needed here because SQLAlchemy can't automatically infer which column is the "FK side" of the join when there's no actual ForeignKey() in the column definition
    active_user = db.relationship(
        "User",
        primaryjoin="AuditLog.active_user_id == User.id",
        foreign_keys="[AuditLog.active_user_id]",
        backref=db.backref(
            "active_audit_logs",
            lazy=True,
            passive_deletes="all",
            order_by="AuditLog.id",
        ),
        passive_deletes="all",
    )
    affected_user = db.relationship(
        "User",
        primaryjoin="AuditLog.affected_user_id == User.id",
        foreign_keys="[AuditLog.affected_user_id]",
        backref=db.backref(
            "affected_audit_logs",
            lazy=True,
            passive_deletes="all",
            order_by="AuditLog.id",
        ),
        passive_deletes="all",
    )
    affected_account = db.relationship(
        "Account",
        primaryjoin="AuditLog.affected_account_id == Account.id",
        foreign_keys="[AuditLog.affected_account_id]",
        backref=db.backref(
            "affected_audit_logs",
            lazy=True,
            passive_deletes="all",
            order_by="AuditLog.id",
        ),
        passive_deletes="all",
    )

    @classmethod
    def add_record_for_attribute_update(
        cls,
        attribute_key: str,
        attribute_value: float | int | bool | str | list | dict | None,
        account_or_user: Account | User,
    ) -> None:
        """Add audit log record about account or user attribute update.

        :param attribute_key:   attribute key to update
        :param attribute_value: new attribute value
        :param account_or_user: account or user object
        """
        current_user_id, current_user_name = get_current_user_id_name()

        old_value = account_or_user.attributes.get(attribute_key)
        if isinstance(account_or_user, User):
            event = f"Updated user '{account_or_user.name}': {account_or_user.id}; "
            affected_account_id = (account_or_user.account_id,)
        elif isinstance(account_or_user, Account):
            event = f"Updated account '{account_or_user.name}': {account_or_user.id}; "
            affected_account_id = account_or_user.id
        else:
            raise TypeError(f"Expected Account or User, got {type(account_or_user)!r}")
        event += f"Attr '{attribute_key}' To {attribute_value} From {old_value}"

        audit_log = cls(
            event_datetime=server_now(),
            event=truncate_string(
                event, 500
            ),  # we truncate the event string if it exceeds 500 characters by adding ellipses in the middle
            active_user_id=current_user_id,
            active_user_name=current_user_name,
            affected_account_id=affected_account_id,
        )
        db.session.add(audit_log)

    @classmethod
    def add_records_for_plan_update(
        cls, plan: Plan, updates: Mapping[str, str | int | bool | None]
    ) -> None:
        """Record pending edits in the audit history of each organisation on the plan.

        Call this before updating the plan so the audit records include its previous values.
        An edit to an unassigned plan is recorded without an organisation.
        """
        changes = []
        for field, value in updates.items():
            previous = getattr(plan, field)
            if previous != value:
                changes.append(
                    f"{field.replace('_', '-')} from {_plan_value(previous)} to {_plan_value(value)}"
                )
        if not changes:
            return

        account_ids = db.session.scalars(
            select(Account.id).where(Account.plan_id == plan.id)
        ).all()
        current_user_id, current_user_name = get_current_user_id_name()
        event_datetime = server_now()
        event = truncate_string(
            f"Updated plan '{plan.name}' (ID: {plan.id}): {', '.join(changes)}.", 500
        )
        db.session.add_all(
            cls(
                event_datetime=event_datetime,
                event=event,
                active_user_id=current_user_id,
                active_user_name=current_user_name,
                affected_account_id=account_id,
            )
            for account_id in account_ids or [None]
        )

    @classmethod
    def user_table_acl(cls, user: User):
        """
        Table-level access rules for user-affecting audit logs. Use directly in check_access or in @permission_required_for_context with pass_ctx_to_loader, ctx_loader=AuditLog.user_acl.
        Permissions:
            User can see his own audit logs.
            Account-admin users can see audit logs for all users of their account.
            Admins / admin-readers can see audit logs for all users.
            Consultant users can see the audit log of all users in the client accounts.
        """

        class AuditLogAccess(AuthModelMixin):
            def __init__(self, user: User):
                if user:
                    self.user_id = user.id
                    self.account_id = user.account_id
                    self.consultancy_account_id = user.account.consultancy_account_id

            def __acl__(self):
                if not self.user_id:
                    return {}
                return {
                    "read": [
                        f"user:{self.user_id}",
                        (f"account:{self.account_id}", f"role:{ACCOUNT_ADMIN_ROLE}"),
                        (
                            f"account:{self.consultancy_account_id}",
                            f"role:{CONSULTANT_ROLE}",
                        ),
                    ],
                }

        return AuditLogAccess(user)

    @classmethod
    def account_table_acl(cls, account: Account):
        """
        Table-level access rules for account-affecting audit logs. Use directly in check_access or in @permission_required_for_context with pass_ctx_to_loader, ctx_loader=AuditLog.user_acl.
        Permissions:
            Account-admin users can see audit logs for their account.
            Admins / admin-readers can see audit logs for all accounts.
            Consultant users can see the audit log of all client accounts.
        """

        class AuditLogAccess(AuthModelMixin):
            def __init__(self, account: Account):
                if account:
                    self.account_id = account.id
                    self.consultancy_account_id = account.consultancy_account_id

            def __acl__(self):
                if not self.account_id:
                    return {}
                return {
                    "read": [
                        (f"account:{self.account_id}", f"role:{ACCOUNT_ADMIN_ROLE}"),
                        (
                            f"account:{self.consultancy_account_id}",
                            f"role:{CONSULTANT_ROLE}",
                        ),
                    ],
                }

        return AuditLogAccess(account)


class AssetAuditLog(db.Model, AuthModelMixin):
    """
    Model for storing actions that happen to an asset.
    E.g asset creation, editing etc.
    """

    __tablename__ = "asset_audit_log"
    id = Column(Integer, primary_key=True)
    event_datetime = Column(DateTime())
    event = Column(String(500))
    active_user_name = Column(String(255))
    active_user_id = Column(
        "active_user_id", Integer(), ForeignKey("fm_user.id", ondelete="SET NULL")
    )
    affected_asset_id = Column(
        "affected_asset_id",
        Integer(),
        ForeignKey("generic_asset.id", ondelete="SET NULL"),
    )

    @classmethod
    def add_record_for_attribute_update(
        cls,
        attribute_key: str,
        attribute_value: float | int | bool | str | list | dict | None,
        asset_or_sensor: GenericAsset | Sensor,
        entity_type: str | None = None,
    ) -> None:
        """Add audit log record about asset or sensor attribute update.

        :param attribute_key:   attribute key to update
        :param attribute_value: new attribute value
        :param asset_or_sensor: asset or sensor object
        :param entity_type:     [deprecated]
        """
        if entity_type is not None:
            warnings.warn(
                "'entity_type' is deprecated and will be removed in a future release. "
                "The type is now inferred from 'asset_or_sensor'.",
                DeprecationWarning,
                stacklevel=2,
            )
        current_user_id, current_user_name = get_current_user_id_name()

        old_value = asset_or_sensor.attributes.get(attribute_key)
        if isinstance(asset_or_sensor, Sensor):
            event = f"Updated sensor '{asset_or_sensor.name}': {asset_or_sensor.id}; "
            affected_asset_id = asset_or_sensor.generic_asset_id
        elif isinstance(asset_or_sensor, GenericAsset):
            event = f"Updated asset '{asset_or_sensor.name}': {asset_or_sensor.id}; "
            affected_asset_id = asset_or_sensor.id
        else:
            raise TypeError(f"Expected Asset or Sensor, got {type(asset_or_sensor)!r}")
        event += f"Attr '{attribute_key}' To {attribute_value} From {old_value}"

        audit_log = cls(
            event_datetime=server_now(),
            event=truncate_string(
                event, 500
            ),  # we truncate the event string if it exceeds 500 characters by adding ellipses in the middle
            active_user_id=current_user_id,
            active_user_name=current_user_name,
            affected_asset_id=affected_asset_id,
        )
        db.session.add(audit_log)

    @classmethod
    def add_record(
        cls,
        asset: GenericAsset | Sensor,
        event: str,
    ) -> None:
        """Add audit log record about asset related crud actions.

        :param asset: asset or sensor object
        :param event: event to log
        """
        current_user_id, current_user_name = get_current_user_id_name()

        audit_log = AssetAuditLog(
            event_datetime=server_now(),
            event=truncate_string(
                event, 500
            ),  # we truncate the event string if it exceeds 500 characters by adding ellipses in the middle
            active_user_id=current_user_id,
            active_user_name=current_user_name,
            affected_asset_id=asset.id,
        )
        db.session.add(audit_log)


def truncate_string(value: str, max_length: int) -> str:
    """Truncate a string and add ellipses in the middle if it exceeds max_length."""
    if len(value) <= max_length:
        return value
    half_length = (max_length - 5) // 2
    return f"{value[:half_length]} ... {value[-half_length:]}"
