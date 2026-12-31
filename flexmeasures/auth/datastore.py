"""Store refresh-token families without loading a user's full tracker collection."""

from uuid import uuid4

from flask import current_app
from flask_security import SQLAlchemySessionUserDatastore
from sqlalchemy import delete, or_, select, update

from flexmeasures.data.models.refresh_tokens import RefreshTokenTracker
from flexmeasures.data.models.user import User


class FlexMeasuresUserDatastore(SQLAlchemySessionUserDatastore):
    """The user datastore of the app, which Flask-Security's CLI commands (``users`` and ``roles``) use, too.

    Changes to a user's roles, active status or access made through this datastore are recorded in the audit log.
    The API endpoints do not make these changes through this datastore, and write their own audit records.
    """

    def _add_audit_record(self, user, event: str):
        """Record a change in the audit log of the user and their organisation, leaving the commit to the caller."""
        # Imported here, as the models these services use depend on the auth package.
        from flexmeasures.data.services.users import create_user_audit_log

        if user.id is None:
            # The user is still being created, so this is no change to an existing user.
            return
        self.put(create_user_audit_log(event, user))

    def add_role_to_user(self, user, role) -> bool:
        """Add a role to a user, who may be inactive. Returns True if the user did not have it yet.

        Flask-Security adds it to ``user.roles``, which is a new, empty list for an inactive user (see ``User.roles``),
        so the role would be lost.
        """
        role_obj = self._prepare_role_modify_args(role)
        if not role_obj:
            raise ValueError(f"Role: {role} doesn't exist")
        if role_obj in user.flexmeasures_roles:
            return False
        user.flexmeasures_roles.append(role_obj)
        self.put(user)
        self._add_audit_record(user, f"Added role(s): [{role_obj.name}].")
        return True

    def remove_role_from_user(self, user, role) -> bool:
        """Remove a role from a user, who may be inactive. Returns True if the user had it."""
        role_obj = self._prepare_role_modify_args(role)
        if role_obj not in user.flexmeasures_roles:
            return False
        user.flexmeasures_roles.remove(role_obj)
        self.put(user)
        self._add_audit_record(user, f"Removed role(s): [{role_obj.name}].")
        return True

    def activate_user(self, user) -> bool:
        """Activate a user, and record it in the audit log. Returns True if the user was inactive."""
        changed = super().activate_user(user)
        if changed:
            self._add_audit_record(
                user, "Active status changed from 'False' to 'True'."
            )
        return changed

    def deactivate_user(self, user) -> bool:
        """Deactivate a user, and record it in the audit log. Returns True if the user was active.

        This also invalidates the user's sessions and tokens for good.
        Otherwise, they would work again once the user is activated.
        """
        changed = super().deactivate_user(user)
        if changed:
            self.set_uniquifier(user)
            self._add_audit_record(
                user, "Active status changed from 'True' to 'False'."
            )
        return changed

    def toggle_active(self, user) -> bool:
        """Activate an inactive user or deactivate an active one, and record it in the audit log. Always returns True."""
        return self.deactivate_user(user) if user.active else self.activate_user(user)

    def reset_user_access(self, user) -> None:
        """Reset the user's sessions, tokens and two-factor secrets, and record it in the audit log."""
        super().reset_user_access(user)
        self._add_audit_record(
            user,
            "Reset access (sessions, tokens and two-factor authentication, not the password).",
        )

    def _delete_refresh_trackers(self, user, *conditions):
        """Delete matching trackers for one user and invalidate any loaded collection."""
        self.db.session.execute(
            delete(RefreshTokenTracker)
            .where(RefreshTokenTracker.user_id == user.id, *conditions)
            .execution_options(synchronize_session="fetch")
        )
        self.db.session.expire(user, ["refresh_trackers"])

    def cleanup_refresh_trackers(self, user, expired=True, revoked=False):
        """Preserve Flask-Security's cleanup options without hydrating every tracker."""
        self.put(user)
        # Flask-Security may call this outside the API; keep the same user-before-family lock order there too.
        with self.db.session.no_autoflush:
            if user.id is None:
                return
            self.db.session.scalar(
                select(User.id).where(User.id == user.id).with_for_update()
            )
        now = current_app.extensions["security"].datetime_factory()
        conditions = []
        if expired:
            conditions.append(RefreshTokenTracker.expires_at < now)
        if revoked:
            conditions.append(RefreshTokenTracker.revoked_at.is_not(None))
        if conditions:
            self._delete_refresh_trackers(user, or_(*conditions))

    def cleanup_inactive_api_refresh_trackers(self, user):
        """Remove only API families which can no longer be refreshed."""
        now = current_app.extensions["security"].datetime_factory()
        idle_before = now - current_app.config["SECURITY_REFRESH_TOKEN_MAX_IDLE"]
        self._delete_refresh_trackers(
            user,
            RefreshTokenTracker.name == "api",
            or_(
                RefreshTokenTracker.revoked_at.is_not(None),
                RefreshTokenTracker.expires_at < now,
                RefreshTokenTracker.last_used_at < idle_before,
            ),
        )

    def create_refresh_tracker(self, user, name, expires_at, **kwargs):
        """Create a tracker without loading the user's other families."""
        tracker = RefreshTokenTracker(
            user=user,
            gen=1,
            name=name,
            expires_at=expires_at,
            refresh_family=uuid4().hex,
            last_used_at=current_app.extensions["security"].datetime_factory(),
            **kwargs,
        )
        self.put(tracker)
        return tracker

    def find_refresh_tracker(self, refresh_family: str) -> RefreshTokenTracker | None:
        user_id = self.db.session.scalar(
            select(RefreshTokenTracker.user_id).where(
                RefreshTokenTracker.refresh_family == refresh_family
            )
        )
        if user_id is None:
            return None
        # Always lock user before family, matching credential changes and issuance.
        self.db.session.scalar(
            select(User)
            .where(User.id == user_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        # Hold the lock until the endpoint commits, including reuse revocation.
        # Refresh ORM state too: another transaction may have rotated this family.
        return self.db.session.scalar(
            select(RefreshTokenTracker)
            .where(RefreshTokenTracker.refresh_family == refresh_family)
            .with_for_update()
            .execution_options(populate_existing=True)
        )

    def exchange_refresh_tracker(
        self, refresh_tracker: RefreshTokenTracker
    ) -> tuple[bool, RefreshTokenTracker]:
        """Rotate the generation atomically, leaving the commit to the caller.

        Flask-Security 5.9.4 commits inside exchange_refresh_tracker (its fix for
        GHSA-vm9m-262m-x92p), which splits our rotation into two transactions: the
        generation bump commits before reuse_grace_until is set, so a concurrent
        retry can read the new generation with a NULL grace deadline and revoke the
        family. Keep the atomic compare-and-swap, but let exchange_refresh_token
        commit once, while the family lock is still held.
        """
        now = current_app.extensions["security"].datetime_factory()
        res = self.db.session.execute(
            update(RefreshTokenTracker)
            .where(
                RefreshTokenTracker.refresh_family == refresh_tracker.refresh_family,
                RefreshTokenTracker.gen == refresh_tracker.gen,
            )
            .values(gen=refresh_tracker.gen + 1, last_used_at=now)
            .execution_options(synchronize_session=False)
        )
        if res.rowcount == 1:
            # The compare-and-swap does not update the loaded object, which
            # get_refresh_token reads for the new token's gen and last_used_at.
            self.db.session.refresh(refresh_tracker)
            return True, refresh_tracker
        # Lost the race: mark the family revoked, like Flask-Security does.
        refresh_tracker.revoked_at = now
        self.put(refresh_tracker)
        return False, refresh_tracker
