"""Pair a connector daemon with FlexMeasures by a one-time installation code, and renew its access token per session.

This follows the S2 Connect 1.0.0 pairing and token handling, with FlexMeasures always in the server role:

1. An admin of an organisation registers a connector for one of its assets and gets an installation code, ``FMC-<lookup>-<secret>``, valid for 15 minutes.
2. The connector sends the lookup, its own challenge and nothing else (``request_pairing``).
   FlexMeasures answers ``HMAC(K, "server" || client challenge || origin)`` and a challenge of its own,
   where K is derived from the code's secret and the origin is FlexMeasures' configured origin, never a request header.
3. The connector checks that answer before it gives away anything, so a server which does not know the code learns nothing,
   and then answers ``HMAC(K, "client" || server challenge || origin)`` (``finalize_pairing``).
   A connector which was led to another origin (a relay) computes a different answer and is refused.
4. FlexMeasures creates the connector's user, as a member of the organisation, and hands out an access token.
5. At the start of every session, the connector trades its access token for a pending one (``initiate_session``),
   stores it, and confirms it (``confirm_session``), which only then invalidates the old token,
   and returns an API token for the connector's user, with which it calls the FlexMeasures API (``renew_api_token`` hands out a fresh one).
6. From then on, the connector checks in every few seconds with its access token (``authenticate``), see ``flexmeasures.utils.connector_check_in``.

Tokens are stored as SHA-256 digests only.
An access token which the connector leaves unused for ``FLEXMEASURES_CONNECTOR_ACCESS_TOKEN_MAX_IDLE`` (7 days by default) expires,
and the connector then has to pair again; a connector keeps it alive by checking in.
Five wrong answers in a row withdraw the installation code; the admin then hands out a new one.

Organisations register connectors themselves, so FlexMeasures should not trust what a connector says any more than what another API client says.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from urllib.parse import urlsplit

from flask import current_app
from flask_security.utils import hash_password
from sqlalchemy import func, select
from sqlalchemy.orm import joinedload

from flexmeasures.auth.policy import (
    ACCOUNT_DATA_INTEGRATOR_ROLE,
    ACCOUNT_MEMBER_ROLE,
    ACCOUNT_READER_ROLE,
)
from flexmeasures.data import db
from flexmeasures.data.models.audit_log import AssetAuditLog
from flexmeasures.data.models.connector_registrations import ConnectorRegistration
from flexmeasures.data.models.data_sources import DataSource
from flexmeasures.data.models.generic_assets import GenericAsset
from flexmeasures.data.models.user import Account, Role, User
from flexmeasures.data.services.automation_status import (
    automations_run_by,
    commit_refreshed_automation_statuses,
)
from flexmeasures.data.services.plan_quotas import PlanQuotaExceeded
from flexmeasures.data.services.users import (
    create_user,
    create_user_audit_log,
    remove_cookie_and_token_access,
)
from flexmeasures.utils.connector_admin import slugify
from flexmeasures.utils.connector_check_in import REPORTED_PATHS, forget
from flexmeasures.utils.time_utils import server_now

#: Characters of an installation code: no 0/O, 1/I/L, so that a code read aloud or typed is not misread.
CODE_ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"
LOOKUP_LENGTH = 6
#: 20 characters from 31 carry 99 bits, which keeps an offline guess at the secret from a recorded exchange out of reach.
SECRET_LENGTH = 20
CODE_PREFIX = "FMC"
DEFAULT_CODE_TTL = timedelta(minutes=15)
CHALLENGE_TTL = timedelta(seconds=30)
PENDING_TOKEN_TTL = timedelta(seconds=60)
#: Note the use of an access token at most this often, as a connector uses it at every check-in.
TOKEN_USE_RESOLUTION = timedelta(minutes=1)
MAX_FAILED_ATTEMPTS = 5
MAX_NAME_LENGTH = 80
CHALLENGE_BYTES = 32
CONNECTOR_EMAIL_DOMAIN = "connectors.flexmeasures.io"
#: The roles of which every user has one, which reach no further than their own organisation, and allow no managing of its users.
HOME_ROLES = (ACCOUNT_READER_ROLE, ACCOUNT_DATA_INTEGRATOR_ROLE, ACCOUNT_MEMBER_ROLE)


class PairingError(Exception):
    """A pairing or session step is refused; ``status`` is the HTTP status the API answers with, ``code`` its error code."""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


@dataclass(frozen=True)
class InstallationCode:
    code: str
    expires_at: datetime


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def installation_key(secret: str) -> bytes:
    """The HMAC key both sides derive from the secret part of an installation code."""
    return hashlib.sha256(b"fm-connector-installation:" + secret.encode()).digest()


def split_installation_code(code: str) -> tuple[str, str]:
    """The lookup and the secret of an installation code, ignoring case, dashes and spaces.

    >>> split_installation_code("fmc-k7m2qx-9trb4-wz8hn-3pjdk-v6fac")
    ('K7M2QX', '9TRB4WZ8HN3PJDKV6FAC')
    """
    compact = re.sub(r"[\s-]", "", code).upper()
    if compact.startswith(CODE_PREFIX):
        compact = compact[len(CODE_PREFIX) :]
    if len(compact) != LOOKUP_LENGTH + SECRET_LENGTH or any(
        c not in CODE_ALPHABET for c in compact
    ):
        raise ValueError("Not an installation code.")
    return compact[:LOOKUP_LENGTH], compact[LOOKUP_LENGTH:]


def pairing_proof(key: bytes, role: str, challenge: bytes, origin: str) -> bytes:
    """``HMAC-SHA256(K, role || challenge || origin)``; the role keeps one side's answer from being replayed as the other's."""
    return hmac.new(
        key, role.encode() + challenge + origin.encode(), hashlib.sha256
    ).digest()


def link_origin() -> str:
    """FlexMeasures' own origin, as connectors dial it, which goes into every pairing proof.

    It comes from configuration only, since a Host header is under the control of whoever sends the request.
    """
    origin = current_app.config.get("FLEXMEASURES_CONNECTOR_LINK_ORIGIN")
    if not origin:
        raise PairingError(
            503,
            "not_configured",
            "This FlexMeasures server has no FLEXMEASURES_CONNECTOR_LINK_ORIGIN configured, so connectors cannot pair with it.",
        )
    try:
        return normalize_origin(origin)
    except ValueError as exc:
        current_app.logger.error(f"FLEXMEASURES_CONNECTOR_LINK_ORIGIN: {exc}")
        raise PairingError(
            503,
            "not_configured",
            "The FLEXMEASURES_CONNECTOR_LINK_ORIGIN of this FlexMeasures server is not an origin, so connectors cannot pair with it.",
        ) from exc


def normalize_origin(origin: str) -> str:
    """Write an origin in one way only, as both sides of a pairing have to put the same text in their proofs.

    >>> normalize_origin("https://FM.example.com:443/")
    'https://fm.example.com'
    >>> normalize_origin("http://127.0.0.1:5000")
    'http://127.0.0.1:5000'
    """
    parts = urlsplit(origin.strip())
    if (
        parts.scheme not in ("http", "https")
        or not parts.hostname
        or "@" in parts.netloc
        or parts.path not in ("", "/")
        or parts.query
        or parts.fragment
    ):
        raise ValueError(
            "An origin is a scheme and a host, such as https://flexmeasures.example.com, without a path."
        )
    host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
    default_port = {"http": 80, "https": 443}[parts.scheme]
    port = f":{parts.port}" if parts.port not in (None, default_port) else ""
    return f"{parts.scheme}://{host}{port}"


def _random_code(length: int) -> str:
    return "".join(secrets.choice(CODE_ALPHABET) for _ in range(length))


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def _unb64(value, field: str) -> bytes:
    try:
        return base64.b64decode(value, validate=True)
    except (TypeError, ValueError) as exc:
        raise PairingError(400, "bad_request", f"{field} is not base64.") from exc


def create_registration(
    name: str, asset: GenericAsset, ttl: timedelta = DEFAULT_CODE_TTL
) -> tuple[ConnectorRegistration, InstallationCode]:
    """Register a connector for an asset, with a first installation code (shown once, never stored).

    The connector acts for the organisation which owns the asset.
    Does not commit.

    :raises ValueError: When the name is unusable or taken within the organisation, or no organisation owns the asset.
    """
    name = name.strip()
    if not slugify(name):
        raise ValueError("A connector needs a name with at least one letter or digit.")
    if len(name) > MAX_NAME_LENGTH:
        raise ValueError(
            f"The name of a connector can have at most {MAX_NAME_LENGTH} characters."
        )
    if asset.owner is None:
        raise ValueError(
            "A connector acts for an organisation, so it cannot be registered for a public asset."
        )
    if _name_is_taken(name, asset.owner):
        raise ValueError(f"This organisation already has a connector named '{name}'.")
    registration = ConnectorRegistration(
        name=name,
        account=asset.owner,
        asset=asset,
        status="awaiting_installation",
        failed_attempts=0,
        created_at=server_now(),
    )
    db.session.add(registration)
    db.session.flush()
    _log(registration, "Registered")
    code = _hand_out_installation_code(registration, ttl)
    return registration, code


def _log(registration: ConnectorRegistration, action: str) -> None:
    """Note on the audit log of the connector's asset what was done with the connector."""
    if registration.asset is not None:
        AssetAuditLog.add_record(
            registration.asset,
            f"{action} connector '{registration.name}': {registration.id}",
        )


def registrations(asset_id: int | None = None) -> list[ConnectorRegistration]:
    """The registered connectors which are not revoked, of one asset or of all, in order of registration."""
    query = (
        select(ConnectorRegistration)
        .filter(ConnectorRegistration.status != "revoked")
        .order_by(ConnectorRegistration.id)
    )
    if asset_id is not None:
        query = query.filter(ConnectorRegistration.asset_id == asset_id)
    return list(db.session.scalars(query))


def registration_by_slug(slug: str) -> ConnectorRegistration | None:
    """The registered connector with this slug, unless it is revoked."""
    match = re.search(r"--(\d{1,9})$", slug, flags=re.ASCII)
    if match is None:
        return None
    registration = db.session.get(ConnectorRegistration, int(match.group(1)))
    if (
        registration is None
        or registration.status == "revoked"
        or registration.slug != slug
    ):
        return None
    return registration


def new_installation_code(
    registration: ConnectorRegistration, ttl: timedelta = DEFAULT_CODE_TTL
) -> InstallationCode:
    """Hand out a new installation code, replacing any earlier one, for a connector which is not paired yet, or needs pairing again."""
    if registration.status == "revoked":
        raise ValueError("This connector is revoked; register a new one.")
    _log(registration, "Handed out a new installation code for")
    return _hand_out_installation_code(registration, ttl)


def _hand_out_installation_code(
    registration: ConnectorRegistration, ttl: timedelta
) -> InstallationCode:
    lookup = _random_code(LOOKUP_LENGTH)
    secret = _random_code(SECRET_LENGTH)
    registration.installation_lookup = lookup
    registration.installation_key = installation_key(secret).hex()
    registration.installation_expires_at = server_now() + ttl
    registration.failed_attempts = 0
    registration.pairing_challenge = None
    registration.pairing_challenge_expires_at = None
    groups = [secret[i : i + 5] for i in range(0, SECRET_LENGTH, 5)]
    return InstallationCode(
        code="-".join([CODE_PREFIX, lookup, *groups]),
        expires_at=registration.installation_expires_at,
    )


def _registration_by_lookup(lookup) -> ConnectorRegistration:
    if not isinstance(lookup, str) or not lookup.isalnum():
        raise PairingError(400, "bad_request", "No installation given.")
    registration = db.session.execute(
        select(ConnectorRegistration).filter_by(installation_lookup=lookup.upper())
    ).scalar_one_or_none()
    if (
        registration is None
        or registration.installation_key is None
        or registration.status == "revoked"
    ):
        raise PairingError(
            400, "no_valid_installation_code", "No valid installation code."
        )
    if registration.installation_expires_at <= server_now():
        _withdraw_code(registration)
        db.session.commit()
        raise PairingError(
            400, "no_valid_installation_code", "No valid installation code."
        )
    return registration


def _withdraw_code(registration: ConnectorRegistration) -> None:
    registration.installation_key = None
    registration.installation_expires_at = None
    registration.pairing_challenge = None
    registration.pairing_challenge_expires_at = None


def request_pairing(lookup, client_challenge) -> dict:
    """Step 1: prove to the connector that we know the code, and challenge it in turn."""
    origin = link_origin()
    challenge = _unb64(client_challenge, "client-challenge")
    if len(challenge) < 16:
        raise PairingError(400, "bad_request", "client-challenge is too short.")
    registration = _registration_by_lookup(lookup)
    key = bytes.fromhex(registration.installation_key)
    server_challenge = secrets.token_bytes(CHALLENGE_BYTES)
    registration.pairing_challenge = _b64(server_challenge)
    registration.pairing_challenge_expires_at = server_now() + CHALLENGE_TTL
    db.session.commit()
    return {
        "server-response": _b64(pairing_proof(key, "server", challenge, origin)),
        "server-challenge": _b64(server_challenge),
        "origin": origin,
    }


def finalize_pairing(lookup, client_response, connector: dict | None = None) -> dict:
    """Step 2: check the connector's answer; on success, create its user and hand out its first access token."""
    origin = link_origin()
    response = _unb64(client_response, "client-response")
    registration = _registration_by_lookup(lookup)
    if (
        registration.pairing_challenge is None
        or registration.pairing_challenge_expires_at <= server_now()
    ):
        registration.pairing_challenge = None
        db.session.commit()
        raise PairingError(
            400, "no_pairing_attempt", "Request pairing first; challenges last 30 s."
        )
    key = bytes.fromhex(registration.installation_key)
    expected = pairing_proof(
        key, "client", base64.b64decode(registration.pairing_challenge), origin
    )
    # A challenge is answered once, right or wrong.
    registration.pairing_challenge = None
    registration.pairing_challenge_expires_at = None
    if not hmac.compare_digest(expected, response):
        registration.failed_attempts += 1
        if registration.failed_attempts >= MAX_FAILED_ATTEMPTS:
            current_app.logger.warning(
                f"Withdrew the installation code of connector {registration.id} after {registration.failed_attempts} wrong answers."
            )
            _withdraw_code(registration)
        db.session.commit()
        raise PairingError(403, "verification_failed", "Wrong answer.")
    _withdraw_code(registration)
    registration.installation_lookup = None
    registration.failed_attempts = 0
    connector = connector or {}
    registration.connector_kind = _short(connector.get("kind"))
    registration.connector_version = _short(connector.get("version"))
    try:
        if registration.user is None:
            registration.user = _create_connector_user(registration)
        else:
            # Pairing again (after a new code) gives the connector its user back, but not to whoever ran the connector before.
            _reset_connector_user(registration)
            if registration.approves_devices_automatically:
                # Likewise, an admin trusted the earlier installation with this, and may do so again for this one.
                registration.approves_devices_automatically = False
                _log(registration, "Stopped adding devices without asking for")
        db.session.flush()
    except PlanQuotaExceeded as exc:
        # The connector's user counts as one of the organisation's; the installation code stays valid, for once there is room.
        db.session.rollback()
        raise PairingError(403, "plan_quota_exceeded", str(exc)) from exc
    access_token = secrets.token_urlsafe(32)
    registration.access_token_hash = hash_token(access_token)
    registration.access_token_used_at = server_now()
    registration.pending_token_hash = None
    registration.status = "paired"
    registration.paired_at = server_now()
    _log(registration, "Paired")
    db.session.commit()
    # What an earlier installation of the connector reported does not hold for this one.
    forget(registration.id)
    # Whether the automations that run as the connector's user can run follows from its roles and whether it is active.
    commit_refreshed_automation_statuses(
        automations_run_by([registration.user_id]),
        after=f"connector {registration.id} paired",
    )
    return {"access-token": access_token, "connector-id": registration.id}


def _short(value) -> str | None:
    """What a connector says about itself, if the database can store it."""
    return (
        value[:40] if isinstance(value, str) and value and value.isprintable() else None
    )


def _create_connector_user(registration: ConnectorRegistration) -> User:
    return create_user(
        email=_connector_email(registration),
        username=f"Connector {registration.name} ({registration.id})",
        password=secrets.token_urlsafe(32),
        account_name=registration.account.name,
        check_email_deliverability=False,
    )


def _connector_email(registration: ConnectorRegistration) -> str:
    """The email address of the connector's own user, at which nobody receives mail.

    If another user took that address, a random part makes it unique, so that taking it does not keep the connector from pairing.
    """
    email = f"connector-{registration.id}@{CONNECTOR_EMAIL_DOMAIN}"
    query = select(User.id).filter(User.email == email)
    if registration.user_id is not None:
        query = query.filter(User.id != registration.user_id)
    if db.session.scalar(query) is not None:
        email = f"connector-{registration.id}-{secrets.token_hex(8)}@{CONNECTOR_EMAIL_DOMAIN}"
    return email


def _reset_connector_user(registration: ConnectorRegistration) -> None:
    """Lock whoever ran the connector before out of its user, and activate that user for the new installation.

    With an API token, an earlier installer could have given the user another email address, and chosen a password by way of that address.
    So besides ending its sessions and tokens, this resets its password and its email address.
    It also takes away roles which go beyond those of a new connector's user, but keeps a role which allows less.
    Does not commit, nor send mail (as resetting a password otherwise does), so pairing does not depend on a mail server.
    """
    user = registration.user
    changes = ["Connector paired again, so its password and tokens were reset."]
    user.active = True
    user.password = hash_password(secrets.token_urlsafe(32))
    email = _connector_email(registration)
    if user.email != email:
        changes.append(f"Email changed from '{user.email}' to '{email}'.")
        user.email = email
    kept = [role for role in user.flexmeasures_roles if role.name in HOME_ROLES]
    removed = [role.name for role in user.flexmeasures_roles if role not in kept]
    if removed:
        changes.append(f"Removed role(s): [{','.join(sorted(removed))}].")
    if not kept:
        kept = [_account_member_role()]
        changes.append(f"Added role(s): [{ACCOUNT_MEMBER_ROLE}].")
    user.flexmeasures_roles = kept
    remove_cookie_and_token_access(user)
    db.session.add(create_user_audit_log(" ".join(changes), user))


def _account_member_role() -> Role:
    """The role of a new connector's user."""
    role = db.session.scalar(select(Role).filter_by(name=ACCOUNT_MEMBER_ROLE))
    if role is None:
        role = Role(name=ACCOUNT_MEMBER_ROLE)
        db.session.add(role)
    return role


def _registration_by_token(column, token: str | None) -> ConnectorRegistration:
    if not token:
        raise PairingError(401, "unauthorized", "No token.")
    # Load the user with the registration, so a revoke committing between reading the two cannot look like an inactive user.
    registration = db.session.execute(
        select(ConnectorRegistration)
        .options(joinedload(ConnectorRegistration.user))
        .filter(column == hash_token(token))
    ).scalar_one_or_none()
    if registration is not None and registration.status == "revoked":
        raise PairingError(401, "revoked", "This connector was removed.")
    if registration is None or registration.status != "paired":
        raise PairingError(401, "unauthorized", "Unknown token.")
    if registration.user is None or not registration.user.active:
        raise PairingError(
            401,
            "user_inactive",
            "The connector's user was deactivated or deleted; pair again with a new installation code.",
        )
    return registration


def _registration_by_access_token(access_token: str | None) -> ConnectorRegistration:
    """The connector whose access token this is, unless the token lay unused for too long; using it restarts its idle period."""
    registration = _registration_by_token(
        ConnectorRegistration.access_token_hash, access_token
    )
    now = server_now()
    last_used = registration.access_token_used_at
    max_idle = current_app.config["FLEXMEASURES_CONNECTOR_ACCESS_TOKEN_MAX_IDLE"]
    if last_used is not None and last_used + max_idle <= now:
        raise PairingError(
            401,
            "access_token_expired",
            "The access token expired, as it was not used for too long; pair again with a new installation code.",
        )
    if last_used is None or now - last_used >= min(TOKEN_USE_RESOLUTION, max_idle / 10):
        registration.access_token_used_at = now
    return registration


def initiate_session(access_token: str | None) -> dict:
    """Hand out a renewed access token, which the connector must confirm within a minute; the current one stays valid until then."""
    registration = _registration_by_access_token(access_token)
    pending_token = secrets.token_urlsafe(32)
    registration.pending_token_hash = hash_token(pending_token)
    registration.pending_token_expires_at = server_now() + PENDING_TOKEN_TTL
    db.session.commit()
    return {"pending-token": pending_token}


def confirm_session(pending_token: str | None) -> dict:
    """The connector has stored its renewed token: make it the access token, and hand out an API token."""
    registration = _registration_by_token(
        ConnectorRegistration.pending_token_hash, pending_token
    )
    if registration.pending_token_expires_at <= server_now():
        registration.pending_token_hash = None
        db.session.commit()
        raise PairingError(401, "unauthorized", "The renewed token expired.")
    registration.access_token_hash = registration.pending_token_hash
    registration.access_token_used_at = server_now()
    registration.pending_token_hash = None
    registration.pending_token_expires_at = None
    db.session.commit()
    return {
        "connector-id": registration.id,
        # What to report at every check-in: the connector's answers to GET requests for these paths.
        "reported-paths": list(REPORTED_PATHS),
        **_api_token(registration),
    }


def _api_token(registration: ConnectorRegistration) -> dict:
    """An API token for the connector's user, with which the connector calls the FlexMeasures API as that user.

    It is a Flask-Security token, which lasts ``SECURITY_TOKEN_MAX_AGE`` (given in seconds as ``api_token_max_age``),
    and which revoking the connector invalidates, as that gives the user a new ``fs_uniquifier``.
    """
    max_age = current_app.config.get("SECURITY_TOKEN_MAX_AGE")
    if isinstance(max_age, timedelta):
        # Depending on the Flask-Security version, the setting is normalized to a timedelta, see normalize_security_durations.
        max_age = int(max_age.total_seconds())
    return {
        "api-token": registration.user.get_auth_token(),
        "api-token-max-age": max_age,
    }


def renew_api_token(access_token: str | None) -> dict:
    """Hand out a fresh API token for the connector's user, for a connector whose session outlasts its API token.

    Unlike starting a session, this leaves the access token as it is, but it does keep it from expiring.
    """
    registration = _registration_by_access_token(access_token)
    result = _api_token(registration)
    db.session.commit()
    return result


def authenticate(access_token: str | None) -> ConnectorRegistration:
    """The connector which checks in with this access token, which keeps the token from expiring."""
    registration = _registration_by_access_token(access_token)
    db.session.commit()
    return registration


def hand_over_connectors(asset: GenericAsset) -> list[ConnectorRegistration]:
    """Have the connectors of an asset act for the asset's owner, after the asset moved to another organisation, and return those which changed hands.

    They keep running without noticing: each keeps its tokens and its user, who moves along to the new organisation, and so do the data sources of that user.
    An installation code which was not used yet is withdrawn, as the old owner may still have it.
    Does not commit.
    """
    changed = [
        registration
        for registration in registrations(asset.id)
        if registration.account != asset.owner
    ]
    for registration in changed:
        registration.name = _free_name(registration.name, asset.owner)
        registration.account = asset.owner
        registration.installation_lookup = None
        _withdraw_code(registration)
        if registration.user is not None:
            registration.user.account = asset.owner
            for source in db.session.scalars(
                select(DataSource).filter(DataSource.user_id == registration.user_id)
            ):
                source.account = asset.owner
        _log(registration, f"Handed over to '{asset.owner.name}'")
        # Such that the next connector does not get the same name.
        db.session.flush()
    return changed


def _free_name(name: str, account: Account) -> str:
    """This name, or else the first one with a number behind it, which no connector of the organisation has yet."""
    candidate, number = name, 1
    while _name_is_taken(candidate, account):
        number += 1
        suffix = f" ({number})"
        candidate = name[: MAX_NAME_LENGTH - len(suffix)] + suffix
    return candidate


def _name_is_taken(name: str, account: Account) -> bool:
    return (
        db.session.scalar(
            select(ConnectorRegistration.id).filter(
                ConnectorRegistration.account_id == account.id,
                ConnectorRegistration.status != "revoked",
                func.lower(ConnectorRegistration.name) == name.lower(),
            )
        )
        is not None
    )


def revoke(registration: ConnectorRegistration) -> None:
    """Invalidate every token of the connector, and deactivate its user.

    The digest of the access token is kept, to tell the connector at its next check-in that it was revoked.
    """
    registration.status = "revoked"
    registration.revoked_at = server_now()
    _log(registration, "Revoked")
    registration.installation_lookup = None
    _withdraw_code(registration)
    registration.pending_token_hash = None
    if registration.user is not None:
        registration.user.active = False
        # A new uniquifier invalidates the API auth tokens Flask-Security issued to the connector's user.
        registration.user.fs_uniquifier = secrets.token_hex(32)
    db.session.commit()
    forget(registration.id)
