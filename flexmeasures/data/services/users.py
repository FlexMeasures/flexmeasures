from __future__ import annotations

from passlib.totp import TOTP
import secrets
import string

from flask import current_app
from flask_security import current_user, SQLAlchemySessionUserDatastore
from flask_security.recoverable import update_password, send_reset_password_instructions
from email_validator import (
    validate_email,
    EmailNotValidError,
    EmailUndeliverableError,
)
from email_validator.deliverability import validate_email_deliverability
from flask_security.utils import hash_password
from werkzeug.exceptions import NotFound
from sqlalchemy import select, delete

from flexmeasures.data import db
from flexmeasures.data.models.data_sources import DataSource
from flexmeasures.data.models.audit_log import AuditLog, truncate_string
from flexmeasures.data.models.user import User, Role, Account
from flexmeasures.auth.policy import (
    ACCOUNT_DATA_INTEGRATOR_ROLE,
    ACCOUNT_MEMBER_ROLE,
    ACCOUNT_READER_ROLE,
)
from flexmeasures.data.services.accounts import create_account
from flexmeasures.utils.time_utils import server_now


class InvalidFlexMeasuresUser(Exception):
    pass


def get_user_by_id_or_raise_notfound(id: str) -> User:
    """Get a user, raise if not found."""
    user: User = db.session.get(User, int(id))
    if user is None:
        raise NotFound
    return user


def find_user_by_email(user_email: str, keep_in_session: bool = True) -> User:
    user_datastore = SQLAlchemySessionUserDatastore(db.session, User, Role)
    user = user_datastore.find_user(email=user_email)
    if not keep_in_session:
        # we might need this object persistent across requests
        db.session.expunge(user)
    return user


def create_user(  # noqa: C901
    password: str = None,
    user_roles: dict[str, str] | list[dict[str, str]] | str | list[str] | None = None,
    check_email_deliverability: bool = True,
    account_name: str | None = None,
    **kwargs,
) -> User:
    """
    Convenience wrapper to create a new User object.

    It hashes the password.

    In addition to the user, this function can create
    - new Role objects (if user roles do not already exist)
    - an Account object (if it does not exist yet)
    - a new DataSource object that corresponds to the user

    Remember to commit the session after calling this function!
    """

    # Check necessary input explicitly before anything happens
    if password is None or password == "":
        raise InvalidFlexMeasuresUser("No password provided.")
    if "email" not in kwargs:
        raise InvalidFlexMeasuresUser("No email address provided.")
    email = kwargs.pop("email").strip()
    try:
        email_info = validate_email(email, check_deliverability=False)
        # The mx check talks to the SMTP server. During testing, we skip it because it
        # takes a bit of time and without internet connection it fails.
        if check_email_deliverability and not current_app.testing:
            try:
                validate_email_deliverability(
                    email_info.domain, email_info["domain_i18n"]
                )
            except EmailUndeliverableError as eue:
                raise InvalidFlexMeasuresUser(
                    "The email address %s does not seem to be deliverable: %s"
                    % (email, str(eue))
                )
    except EmailNotValidError as enve:
        raise InvalidFlexMeasuresUser(
            "%s is not a valid email address: %s" % (email, str(enve))
        )
    if "username" not in kwargs:
        username = email.split("@")[0]
    else:
        username = kwargs.pop("username").strip()

    # Check integrity explicitly before anything happens
    existing_user_by_email = db.session.execute(
        select(User).filter_by(email=email)
    ).scalar_one_or_none()
    if existing_user_by_email is not None:
        raise InvalidFlexMeasuresUser("User with email %s already exists." % email)
    existing_user_by_username = db.session.execute(
        select(User).filter_by(username=username)
    ).scalar_one_or_none()
    if existing_user_by_username is not None:
        raise InvalidFlexMeasuresUser(
            "User with username %s already exists." % username
        )

    # check if we can link/create an account
    if account_name is None:
        raise InvalidFlexMeasuresUser(
            "Cannot create user without knowing the name of the account which this user is associated with."
        )
    account = db.session.execute(
        select(Account).filter_by(name=account_name)
    ).scalar_one_or_none()
    active_user_id, active_user_name = None, None
    if hasattr(current_user, "id"):
        active_user_id, active_user_name = current_user.id, current_user.username
    if account is None:
        print(f"Creating account {account_name} ...")
        account = create_account(
            name=account_name, context=f"while creating user {username}"
        )

    user_datastore = SQLAlchemySessionUserDatastore(db.session, User, Role)
    kwargs.update(password=hash_password(password), email=email, username=username)
    try:
        user = user_datastore.create_user(**kwargs)
    except EmailNotValidError as e:
        raise InvalidFlexMeasuresUser(str(e))

    # create TOTP secret
    totp = TOTP.new()
    jsonified_totp = totp.to_json()
    user.tf_totp_secret = jsonified_totp

    user.account = account

    # A new user's implicit home-account rights are represented by account-member.
    # Account-reader and account-data-integrator are narrower alternatives.
    if not user_roles:
        user_roles = [ACCOUNT_MEMBER_ROLE]
    elif user_roles:
        if not isinstance(user_roles, list):
            user_roles = [user_roles]
        names = {
            role["name"] if isinstance(role, dict) else role for role in user_roles
        }
        if not names.intersection(
            {ACCOUNT_READER_ROLE, ACCOUNT_DATA_INTEGRATOR_ROLE, ACCOUNT_MEMBER_ROLE}
        ):
            user_roles = [ACCOUNT_MEMBER_ROLE, *user_roles]

    # add roles to user (creating new roles if necessary)
    if user_roles:
        if not isinstance(user_roles, list):
            user_roles = [user_roles]  # type: ignore
        for user_role in user_roles:
            if isinstance(user_role, dict):
                role = user_datastore.find_role(user_role["name"])
            else:
                role = user_datastore.find_role(user_role)
            if role is None:
                if isinstance(user_role, dict):
                    role = user_datastore.create_role(**user_role)
                else:
                    role = user_datastore.create_role(name=user_role)
            user_datastore.add_role_to_user(user, role)

    # create data source
    db.session.add(DataSource(user=user))
    db.session.flush()

    user_audit_log = AuditLog(
        event_datetime=server_now(),
        event=f"User {user.username} created",
        active_user_id=active_user_id,
        active_user_name=active_user_name,
        affected_user_id=user.id,
        affected_account_id=account.id,
    )
    db.session.add(user_audit_log)

    return user


def reset_password(user: User):
    """
    Reset the password and enable the user to set a new one.
    Does not commit the session.
    """
    set_random_password(user)
    remove_cookie_and_token_access(user)
    send_reset_password_instructions(user)


def send_email_change_notice(user: User, old_email: str):
    """
    Tell the previous email address of a user that the account's email address was changed.

    This way, the owner of the account notices when someone else redirects their account's mail
    (e.g. to receive a password reset link).
    Raises if the mail cannot be sent.
    """
    from flask_mail import Message

    platform_name = current_app.config.get("FLEXMEASURES_PLATFORM_NAME", "FlexMeasures")
    if not isinstance(platform_name, str):
        platform_name = "FlexMeasures"
    changed_by = ""
    if hasattr(current_user, "id") and current_user.id != user.id:
        changed_by = f" by {current_user.username} (user {current_user.id})"
    message = Message(
        subject=f"The email address of your {platform_name} account was changed",
        recipients=[old_email],
    )
    message.body = (
        f"Hello {user.username},\n\n"
        f"The email address of your {platform_name} account was changed{changed_by}"
        f" from {old_email} to {user.email}.\n"
        "From now on, messages for this account, such as password reset links, go to the new address.\n\n"
        "If you did not expect this change, contact your account administrator or the platform's support right away.\n"
    )
    current_app.mail.send(message)


def set_random_password(user: User):
    """
    Randomize a user's password.

    Does not commit the session.
    """
    new_random_password = "".join(
        [secrets.choice(string.ascii_lowercase) for _ in range(24)]
    )
    update_password(user, new_random_password)


def remove_cookie_and_token_access(user: User):
    """
    Remove access of current cookies and auth tokens for a user.
    This might be useful if you feel their password, cookie or tokens
    are compromised. in the former case, you can also call `set_random_password`.

    Does not commit the session.
    """
    user_datastore = SQLAlchemySessionUserDatastore(db.session, User, Role)
    user_datastore.reset_user_access(user)


def delete_user(user: User):
    """
    Delete the user (and also his assets and power measurements!).

    Deleting oneself is not allowed.

    Does not commit the session.
    """
    if hasattr(current_user, "id") and user.id == current_user.id:
        raise Exception("You cannot delete yourself.")

    # Lock the user before the ORM writes to their refresh-token families.
    # Refreshing a token locks the user first and the family second, so writing in the opposite order could deadlock with it.
    # Without autoflush, as that would write pending changes to the families before the lock is taken.
    with db.session.no_autoflush:
        db.session.execute(select(User.id).where(User.id == user.id).with_for_update())

    user_datastore = SQLAlchemySessionUserDatastore(db.session, User, Role)
    user_datastore.delete_user(user)
    db.session.execute(delete(User).filter_by(id=user.id))
    current_app.logger.info("Deleted %s." % user)

    active_user_id, active_user_name = None, None
    if hasattr(current_user, "id"):
        active_user_id, active_user_name = current_user.id, current_user.username
    user_audit_log = AuditLog(
        event_datetime=server_now(),
        event=f"User {user.username} deleted",
        active_user_id=active_user_id,
        active_user_name=active_user_name,
        affected_user_id=user.id,  # add the audit log record even if the user will be gone
        affected_account_id=user.account_id,
    )
    db.session.add(user_audit_log)


def create_user_audit_log(audit_event: str, user: User) -> AuditLog:
    """Create an audit log entry for a change on the user, visible in the organisation's audit log as well."""
    active_user_id, active_user_name = None, None
    if hasattr(current_user, "id"):
        active_user_id, active_user_name = (
            current_user.id,
            current_user.username,
        )
    return AuditLog(
        event_datetime=server_now(),
        event=truncate_string(
            f"Updated user {user.username!r} (ID: {user.id}): {audit_event.strip()}",
            500,
        ),
        active_user_id=active_user_id,
        active_user_name=active_user_name,
        affected_user_id=user.id,
        affected_account_id=user.account_id,
    )
