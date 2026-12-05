from __future__ import annotations

from typing import TYPE_CHECKING
from datetime import datetime, timezone

from flask_security import UserMixin, RoleMixin, current_user
import pandas as pd
from sqlalchemy import select, func
from sqlalchemy.orm import relationship, backref
from sqlalchemy import Boolean, DateTime, Column, Integer, String, ForeignKey
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.ext.mutable import MutableDict
from sqlalchemy.dialects.postgresql import JSONB
from timely_beliefs import utils as tb_utils

from flexmeasures.data import db
from flexmeasures.data.models.annotations import (
    Annotation,
    AccountAnnotationRelationship,
    to_annotation_frame,
)
from flexmeasures.data.models.parsing_utils import parse_source_arg
from flexmeasures.data.queries.annotations import filter_by_belief_time
from flexmeasures.auth.policy import (
    AuthModelMixin,
    ROLE_PERMISSION_GRANTS,
    CONSULTANT_ROLE,
    ACCOUNT_ADMIN_ROLE,
)
from flexmeasures.utils.time_utils import server_now

if TYPE_CHECKING:
    from flexmeasures.data.models.data_sources import DataSource


class RolesAccounts(db.Model):
    __tablename__ = "roles_accounts"
    id = Column(Integer(), primary_key=True)
    account_id = Column("account_id", Integer(), ForeignKey("account.id"))
    role_id = Column("role_id", Integer(), ForeignKey("account_role.id"))
    __table_args__ = (
        db.UniqueConstraint(
            "role_id",
            "account_id",
            name="roles_accounts_role_id_key",
        ),
    )


class AccountRole(db.Model):
    __tablename__ = "account_role"
    id = Column(Integer(), primary_key=True)
    name = Column(String(80), unique=True)
    description = Column(String(255))

    def __repr__(self):
        return "<AccountRole:%s (ID:%s)>" % (self.name, self.id)


class Plan(db.Model):
    """
    A plan bundles the rate limits and quotas that apply to the accounts assigned to it.

    Rate limits (how often an account may call the API) and quotas (how many users or assets
    an account may create) are enforced through separate code paths, but share this table because
    they are both first-class properties of a commercial plan rather than ad hoc account attributes.

    Quota fields are not enforced yet; enforcement is left to a follow-up.
    """

    __tablename__ = "plan"
    id = Column(Integer, primary_key=True)
    name = Column(String(80), unique=True, nullable=False)

    # Rate limits, as flask-limiter limit strings (e.g. "500 per minute"), or "unlimited".
    # NULL falls back to the server-wide config setting.
    default_rate_limit = Column(String(80), nullable=True)
    trigger_rate_limit = Column(String(80), nullable=True)

    # Quotas, not enforced yet. NULL means no quota (falls back to server-wide behaviour).
    max_users = Column(Integer, nullable=True)
    max_assets = Column(Integer, nullable=True)
    # For consultancy accounts, capping the number of client accounts they may manage.
    max_clients = Column(Integer, nullable=True)

    # A plan usually reflects a contractual agreement, so rather than editing one that accounts are on,
    # retire it: a legacy plan keeps applying to the accounts already on it, but is no longer handed out.
    legacy = Column(Boolean, nullable=False, default=False, server_default="false")

    def __repr__(self):
        return "<Plan %s (ID:%s)>" % (self.name, self.id)


class Account(db.Model, AuthModelMixin):
    """
    Account of a tenant on the server.
    Bundles Users as well as GenericAssets.
    """

    __tablename__ = "account"
    id = Column(Integer, primary_key=True)
    name = Column(String(100), default="", unique=True)
    account_roles = relationship(
        "AccountRole",
        secondary="roles_accounts",
        order_by="AccountRole.id",
        backref=backref("accounts", lazy="dynamic", order_by="Account.id"),
    )
    primary_color = Column(String(7), default=None)
    secondary_color = Column(String(7), default=None)
    logo_url = Column(String(255), default=None)
    attributes = Column(MutableDict.as_mutable(JSONB), nullable=False, default={})
    secrets = Column(MutableDict.as_mutable(JSONB), nullable=False, default={})
    annotations = db.relationship(
        "Annotation",
        secondary="annotations_accounts",
        order_by="Annotation.id",
        backref=db.backref("accounts", lazy="dynamic", order_by="Account.id"),
    )

    # Setup self-referential relationship between consultancy account and consultancy client account
    consultancy_account_id = Column(
        Integer, db.ForeignKey("account.id"), default=None, nullable=True
    )
    consultancy_client_accounts = db.relationship(
        "Account", back_populates="consultancy_account", order_by="Account.id"
    )
    consultancy_account = db.relationship(
        "Account", back_populates="consultancy_client_accounts", remote_side=[id]
    )

    plan_id = Column(Integer, db.ForeignKey("plan.id"), default=None, nullable=True)
    plan = db.relationship(
        "Plan", backref=backref("accounts", lazy="dynamic", order_by="Account.id")
    )

    def __repr__(self):
        return "<Account %s (ID:%s)>" % (self.name, self.id)

    def __acl__(self):
        """
        Only account admins and consultants can create things in the account (e.g. users or assets),
        and edit the account itself (e.g. its name, colors, logo or attributes).
        Consultants (i.e. users with the consultant role) can read and update things in the account,
        but only if their organization is set as a consultancy for the given account.
        Within same account, everyone can read.
        Deletion of accounts is left to site admins, using the CLI.
        """

        read_access = [f"account:{self.id}"]
        if self.consultancy_account_id is not None:
            read_access.append(
                (f"account:{self.consultancy_account_id}", f"role:{CONSULTANT_ROLE}")
            )
        create_access = [
            (f"account:{self.id}", f"role:{ACCOUNT_ADMIN_ROLE}"),
            (
                f"account:{self.consultancy_account_id}",
                f"role:{CONSULTANT_ROLE}",
            ),
        ]
        update_access = create_access
        return {
            "read": read_access,
            "edit-account": update_access,
            "manage-users": create_access,
            "edit-assets": create_access,
            "annotate": create_access,
            # Compatibility for callers still checking broad CRUD permissions.
            "create-children": create_access,
            "update": update_access,
        }

    def get_path(self, separator: str = ">"):
        return self.name

    def has_role(self, role: str | AccountRole) -> bool:
        """Returns `True` if the account has the specified role.

        :param role: An account role name or `AccountRole` instance"""
        if isinstance(role, str):
            return role in (role.name for role in self.account_roles)
        else:
            return role in self.account_roles

    def search_annotations(
        self,
        annotation_starts_after: datetime | None = None,  # deprecated
        annotations_after: datetime | None = None,
        annotation_ends_before: datetime | None = None,  # deprecated
        annotations_before: datetime | None = None,
        beliefs_after: datetime | None = None,
        beliefs_before: datetime | None = None,
        source: (
            DataSource | list[DataSource] | int | list[int] | str | list[str] | None
        ) = None,
        as_frame: bool = False,
    ) -> list[Annotation] | pd.DataFrame:
        """Return annotations assigned to this account.

        :param annotations_after: only return annotations that end after this datetime (exclusive)
        :param annotations_before: only return annotations that start before this datetime (exclusive)
        :param beliefs_after: only return annotations recorded after this datetime (exclusive)
        :param beliefs_before: only return annotations recorded before this datetime (inclusive);
                               annotations without a belief time are always returned
        """

        # todo: deprecate the 'annotation_starts_after' argument in favor of 'annotations_after' (announced v0.11.0)
        annotations_after = tb_utils.replace_deprecated_argument(
            "annotation_starts_after",
            annotation_starts_after,
            "annotations_after",
            annotations_after,
            required_argument=False,
        )

        # todo: deprecate the 'annotation_ends_before' argument in favor of 'annotations_before' (announced v0.11.0)
        annotations_before = tb_utils.replace_deprecated_argument(
            "annotation_ends_before",
            annotation_ends_before,
            "annotations_before",
            annotations_before,
            required_argument=False,
        )

        parsed_sources = parse_source_arg(source)
        query = (
            select(Annotation)
            .join(AccountAnnotationRelationship)
            .filter(
                AccountAnnotationRelationship.account_id == self.id,
                AccountAnnotationRelationship.annotation_id == Annotation.id,
            )
        )
        if annotations_after is not None:
            query = query.filter(
                Annotation.end > annotations_after,
            )
        if annotations_before is not None:
            query = query.filter(
                Annotation.start < annotations_before,
            )
        query = filter_by_belief_time(query, beliefs_after, beliefs_before)
        if parsed_sources:
            query = query.filter(
                Annotation.source.in_(parsed_sources),
            )
        annotations = db.session.scalars(query).all()

        return to_annotation_frame(annotations) if as_frame else annotations

    @property
    def number_of_assets(self):
        from flexmeasures.data.models.generic_assets import GenericAsset

        return db.session.execute(
            select(func.count()).where(GenericAsset.account_id == self.id)
        ).scalar_one_or_none()

    @property
    def number_of_users(self):
        return db.session.execute(
            select(func.count()).where(User.account_id == self.id)
        ).scalar_one_or_none()

    def get_consultancy_ancestors(self) -> list[Account]:
        """Get all consultancy accounts above this one, nearest first.

        Walks up the consultancy chain, so it returns the direct consultancy, its consultancy, and so on.
        The walk is cycle-safe: a consultancy loop is cut off at the first repeated account.
        """
        ancestors = []
        seen_ids = {self.id}
        ancestor = self.consultancy_account
        while ancestor is not None and ancestor.id not in seen_ids:
            ancestors.append(ancestor)
            seen_ids.add(ancestor.id)
            ancestor = ancestor.consultancy_account
        return ancestors

    def get_all_client_accounts(self) -> list[Account]:
        """Get all consultancy client accounts for this account, recursively.

        The walk is cycle-safe: a consultancy loop is cut off at the first repeated account.
        """
        all_clients = []
        seen_ids = {self.id}

        def _get_clients(account: Account):
            for client in account.consultancy_client_accounts:
                if client.id in seen_ids:
                    continue
                seen_ids.add(client.id)
                all_clients.append(client)
                _get_clients(client)

        _get_clients(self)
        return all_clients


class RolesUsers(db.Model):
    __tablename__ = "roles_users"
    id = Column(Integer(), primary_key=True)
    user_id = Column("user_id", Integer(), ForeignKey("fm_user.id"))
    role_id = Column("role_id", Integer(), ForeignKey("role.id"))
    __table_args__ = (
        db.UniqueConstraint(
            "role_id",
            "user_id",
            name="roles_users_role_id_key",
        ),
    )


class Role(db.Model, RoleMixin):
    """A code-defined bundle of named permissions."""

    __tablename__ = "role"
    id = Column(Integer(), primary_key=True)
    name = Column(String(80), unique=True)
    description = Column(String(255))

    @property
    def permissions(self) -> frozenset[str]:
        """Return this role's grants. Unknown roles grant no named permissions."""
        return ROLE_PERMISSION_GRANTS.get(self.name, frozenset())

    def __repr__(self):
        return "<Role:%s (ID:%s)>" % (self.name, self.id)


class User(db.Model, UserMixin, AuthModelMixin):
    """
    We use the flask security UserMixin, which does include functionality,
    but not the fields (those are in flask_security/models::FsUserMixin).
    We went with a pick&choose approach. This gives us more freedom, e.g.
    to choose our own table name or add logic around the activation status.
    If we add new FS functionality (e.g. 2FA), the fields needed for that
    need to be added here.
    """

    __tablename__ = "fm_user"

    id = Column(Integer, primary_key=True)
    email = Column(String(255), unique=True)
    username = Column(String(255), unique=True)
    password = Column(String(255))
    # Last time the user logged in (provided credentials to get access)
    last_login_at = Column(DateTime())
    # Last time the user made a request (authorized by session or auth token)
    last_seen_at = Column(DateTime())
    # How often have they logged in?
    login_count = Column(Integer)
    active = Column(Boolean())

    tf_totp_secret = db.Column(db.String(255), nullable=True)
    tf_primary_method = db.Column(db.String(255), nullable=True, default="email")
    # Faster token checking
    fs_uniquifier = Column(String(64), unique=True, nullable=False)
    timezone = Column(String(255), default="Europe/Amsterdam")
    account_id = Column(Integer, db.ForeignKey("account.id"), nullable=False)

    account = db.relationship(
        "Account", backref=db.backref("users", lazy=True, order_by="User.id")
    )
    flexmeasures_roles = relationship(
        "Role",
        secondary="roles_users",
        order_by="Role.id",
        backref=backref("users", lazy="dynamic", order_by="User.id"),
    )

    def __repr__(self):
        return "<User %s (ID:%s)>" % (self.username, self.id)

    def __acl__(self):
        """
        Within the same account, everyone can read. Consultants as well.
        Only the user themselves, consultants or account-admins can edit their user record.
        Check policy.can_modify_role() for special treatment of roles.
        Creation and deletion are left to site admins in CLI.
        """
        admin_access = [
            (f"account:{self.account_id}", f"role:{ACCOUNT_ADMIN_ROLE}"),
            (
                f"account:{self.account.consultancy_account_id}",
                f"role:{CONSULTANT_ROLE}",
            ),
        ]
        return {
            "read": [
                f"account:{self.account_id}",
                (
                    f"account:{self.account.consultancy_account_id}",
                    f"role:{CONSULTANT_ROLE}",
                ),
            ],
            "edit-profile": f"user:{self.id}",
            "manage-users": admin_access,
            "reset-password": [f"user:{self.id}", *admin_access],
            # Compatibility for callers still checking broad CRUD permissions.
            "update": [f"user:{self.id}", *admin_access],
        }

    @property
    def is_authenticated(self) -> bool:
        """We are overloading this, so it also considers being active.
        Inactive users can by definition not be authenticated."""
        return super(UserMixin, self).is_authenticated and self.active

    @hybrid_property
    def roles(self):
        """The roles attribute is being used by Flask-Security in the @roles_required decorator (among others).
        With this little overload fix, it will only return the user's roles if they are authenticated.
        We do this to prevent that if a user is logged in while the admin deactivates them, their session would still work.
        In effect, we strip unauthenticated users from their roles. To read roles of an unauthenticated user
        (e.g. being inactive), use the `flexmeasures_roles` attribute.
        If our auth model has moved to an improved way, e.g. requiring modern tokens, we should consider relaxing this.
        Note: This needed to become a hybrid property when moving to Flask-Security 3.4
        """
        if not self.is_authenticated and self is not User:
            return []
        else:
            return self.flexmeasures_roles

    @roles.setter
    def roles(self, new_roles):
        """See comment in roles property why we overload."""
        self.flexmeasures_roles = new_roles

    def has_role(self, role: str | Role) -> bool:
        """Returns `True` if the user identifies with the specified role.
            Overwritten from flask_security.core.UserMixin.

        :param role: A role name or `Role` instance"""
        if isinstance(role, str):
            return role in (role.name for role in self.flexmeasures_roles)
        else:
            return role in self.flexmeasures_roles


def remember_login(the_app, user):
    """We do not use the tracking feature of flask_security, but this basic meta data are quite handy to know"""
    user.last_login_at = datetime.now(timezone.utc)
    if user.login_count is None:
        user.login_count = 0
    user.login_count = user.login_count + 1


def remember_last_seen(user):
    """Update the last_seen field"""
    if user is not None and user.is_authenticated:
        user.last_seen_at = datetime.now(timezone.utc)
        db.session.add(user)
        db.session.commit()


def log_password_reset(the_app, user):
    """Record in an audit log when a password gets reset"""
    from flexmeasures.data.models.audit_log import AuditLog

    active_user_id, active_user_name = None, None
    if hasattr(current_user, "id"):
        active_user_id, active_user_name = current_user.id, current_user.username
    user_audit_log = AuditLog(
        event_datetime=server_now(),
        event=f"Password reset for user {user.username}",
        active_user_id=active_user_id,
        active_user_name=active_user_name,
        affected_user_id=user.id,
    )
    db.session.add(user_audit_log)
    db.session.commit()


def log_password_changed(the_app, user):
    """Record in an audit log when a password gets changed"""
    from flexmeasures.data.models.audit_log import AuditLog

    active_user_id, active_user_name = None, None
    if hasattr(current_user, "id"):
        active_user_id, active_user_name = current_user.id, current_user.username
    user_audit_log = AuditLog(
        event_datetime=server_now(),
        event=f"Password changed for user {user.username}",
        active_user_id=active_user_id,
        active_user_name=active_user_name,
        affected_user_id=user.id,
    )
    db.session.add(user_audit_log)
    db.session.commit()


def log_reset_password_instructions_sent(the_app, user, *args, **kwargs):
    """Record in an audit log when reset password instructions get sent"""
    from flexmeasures.data.models.audit_log import AuditLog

    active_user_id, active_user_name = None, None
    if hasattr(current_user, "id"):
        active_user_id, active_user_name = current_user.id, current_user.username
    user_audit_log = AuditLog(
        event_datetime=server_now(),
        event=f"Reset password instructions sent for user {user.username}",
        active_user_id=active_user_id,
        active_user_name=active_user_name,
        affected_user_id=user.id,
    )
    db.session.add(user_audit_log)
    db.session.commit()


def is_user(o) -> bool:
    """True if object is or proxies a User, False otherwise.

    Takes into account that object can be of LocalProxy type, and
    uses get_current_object to get the underlying (User) object.
    """
    return isinstance(o, User) or (
        hasattr(o, "_get_current_object") and isinstance(o._get_current_object(), User)
    )
