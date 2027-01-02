"""Pairing a connector by its installation code, and renewing its token per session."""

from __future__ import annotations

import base64
import secrets
from datetime import timedelta

import pytest
from flask_security.utils import hash_password, verify_password
from sqlalchemy import event, update
from sqlalchemy.orm import Session

from flexmeasures.auth.policy import ACCOUNT_MEMBER_ROLE
from flexmeasures.data.models.connector_registrations import ConnectorRegistration
from flexmeasures.data.models.audit_log import AssetAuditLog, AuditLog
from flexmeasures.data.models.generic_assets import GenericAsset
from flexmeasures.data.models.user import Plan, Role, User
from flexmeasures.data.services import connector_pairing as pairing
from flexmeasures.data.services.connector_pairing import PairingError
from flexmeasures.data.services.users import create_user
from flexmeasures.utils.connector_admin import slugify
from flexmeasures.utils.time_utils import server_now

ORIGIN = "https://fm.test"


@pytest.fixture
def link_origin(app):
    previous = app.config.get("FLEXMEASURES_CONNECTOR_LINK_ORIGIN")
    app.config["FLEXMEASURES_CONNECTOR_LINK_ORIGIN"] = ORIGIN
    yield ORIGIN
    app.config["FLEXMEASURES_CONNECTOR_LINK_ORIGIN"] = previous


@pytest.fixture
def home(fresh_db, setup_accounts_fresh_db, setup_generic_asset_types_fresh_db):
    """An asset of the Prosumer organisation, whose devices the connector pairs."""
    return add_asset(
        fresh_db,
        "Home",
        setup_accounts_fresh_db["Prosumer"],
        setup_generic_asset_types_fresh_db,
    )


def add_asset(db, name, account, asset_types) -> GenericAsset:
    asset = GenericAsset(
        name=name, owner=account, generic_asset_type=asset_types["battery"]
    )
    db.session.add(asset)
    db.session.commit()
    return asset


@pytest.fixture
def registered(fresh_db, home, link_origin):
    registration, code = pairing.create_registration("Home CEM", home)
    fresh_db.session.commit()
    return registration, code.code


def connector_pairs(code: str, origin: str = ORIGIN, tamper: bool = False) -> dict:
    """What a connector does: request pairing, check the server's proof, answer the server's challenge."""
    lookup, secret = pairing.split_installation_code(code)
    key = pairing.installation_key(secret)
    client_challenge = secrets.token_bytes(32)
    answer = pairing.request_pairing(
        lookup, base64.b64encode(client_challenge).decode()
    )
    server_proof = pairing.pairing_proof(key, "server", client_challenge, origin)
    assert base64.b64decode(answer["server-response"]) == server_proof
    response = pairing.pairing_proof(
        key, "client", base64.b64decode(answer["server-challenge"]), origin
    )
    if tamper:
        response = bytes([response[0] ^ 1]) + response[1:]
    return pairing.finalize_pairing(
        lookup,
        base64.b64encode(response).decode(),
        {"kind": "s2connect", "version": "0.10.0"},
    )


def test_installation_code_pairs_the_connector_and_creates_its_user(registered):
    registration, code = registered
    assert code.startswith("FMC-")
    # The code itself is never stored, only the key derived from its secret.
    assert pairing.split_installation_code(code)[1] not in str(
        registration.installation_key
    )
    result = connector_pairs(code)
    assert result["connector-id"] == registration.id
    assert registration.status == "paired"
    assert registration.connector_kind == "s2connect"
    # Tokens are kept as digests only.
    assert registration.access_token_hash == pairing.hash_token(result["access-token"])
    assert result["access-token"] not in (registration.access_token_hash or "")
    # The code is used up.
    assert registration.installation_key is None
    assert registration.installation_lookup is None
    user = registration.user
    assert user.account.name == "Test Prosumer Account"
    assert user.has_role(ACCOUNT_MEMBER_ROLE)
    assert not user.has_role("admin")
    with pytest.raises(PairingError):
        connector_pairs(code)


def test_a_server_which_does_not_know_the_code_cannot_prove_it(registered):
    """The connector checks the server's proof first; a relay at another origin fails that check."""
    _, code = registered
    with pytest.raises(AssertionError):
        connector_pairs(code, origin="https://relay.example")


def test_an_answer_for_another_origin_is_refused(registered):
    """A connector led to another origin answers for that origin, which FlexMeasures refuses."""
    registration, code = registered
    lookup, secret = pairing.split_installation_code(code)
    key = pairing.installation_key(secret)
    answer = pairing.request_pairing(lookup, base64.b64encode(b"c" * 32).decode())
    response = pairing.pairing_proof(
        key,
        "client",
        base64.b64decode(answer["server-challenge"]),
        "https://relay.example",
    )
    with pytest.raises(PairingError) as exc:
        pairing.finalize_pairing(lookup, base64.b64encode(response).decode())
    assert exc.value.status == 403
    assert registration.status == "awaiting_installation"


def test_wrong_answers_withdraw_the_code(registered):
    registration, code = registered
    for _ in range(pairing.MAX_FAILED_ATTEMPTS - 1):
        with pytest.raises(PairingError) as exc:
            connector_pairs(code, tamper=True)
        assert exc.value.status == 403
    assert registration.installation_key is not None
    with pytest.raises(PairingError):
        connector_pairs(code, tamper=True)
    assert registration.installation_key is None
    # Even the right answer no longer helps.
    with pytest.raises(PairingError) as exc:
        connector_pairs(code)
    assert exc.value.code == "no_valid_installation_code"


def test_a_challenge_is_answered_once(registered):
    """A wrong answer spends the challenge, so the right answer cannot follow it; the connector has to request pairing again."""
    registration, code = registered
    lookup, secret = pairing.split_installation_code(code)
    key = pairing.installation_key(secret)
    answer = pairing.request_pairing(lookup, base64.b64encode(b"c" * 32).decode())
    response = pairing.pairing_proof(
        key, "client", base64.b64decode(answer["server-challenge"]), ORIGIN
    )
    wrong = bytes([response[0] ^ 1]) + response[1:]
    with pytest.raises(PairingError):
        pairing.finalize_pairing(lookup, base64.b64encode(wrong).decode())
    with pytest.raises(PairingError) as exc:
        pairing.finalize_pairing(lookup, base64.b64encode(response).decode())
    assert exc.value.code == "no_pairing_attempt"
    assert registration.status == "awaiting_installation"


def test_an_expired_code_is_refused(registered):
    registration, code = registered
    registration.installation_expires_at = server_now() - timedelta(seconds=1)
    with pytest.raises(PairingError) as exc:
        connector_pairs(code)
    assert exc.value.code == "no_valid_installation_code"
    assert registration.installation_key is None


def test_pairing_needs_a_configured_origin(registered, app):
    _, code = registered
    app.config["FLEXMEASURES_CONNECTOR_LINK_ORIGIN"] = None
    with pytest.raises(PairingError) as exc:
        connector_pairs(code)
    assert exc.value.status == 503


def test_the_old_token_stays_valid_until_the_renewed_one_is_confirmed(registered):
    registration, code = registered
    old = connector_pairs(code)["access-token"]
    pending = pairing.initiate_session(old)["pending-token"]
    # Not confirmed yet (say, the connector crashed before storing it): the old token still opens a session.
    pending = pairing.initiate_session(old)["pending-token"]
    pairing.confirm_session(pending)
    with pytest.raises(PairingError) as exc:
        pairing.initiate_session(old)
    assert exc.value.status == 401
    # The renewed token is now the access token, and a pending token cannot be confirmed twice.
    assert pairing.initiate_session(pending)["pending-token"]
    with pytest.raises(PairingError):
        pairing.confirm_session(pending)
    assert pairing.authenticate(pending) == registration
    with pytest.raises(PairingError):
        pairing.authenticate(old)


def test_a_pending_token_expires(registered):
    registration, code = registered
    old = connector_pairs(code)["access-token"]
    pending = pairing.initiate_session(old)["pending-token"]
    registration.pending_token_expires_at = server_now() - timedelta(seconds=1)
    with pytest.raises(PairingError):
        pairing.confirm_session(pending)
    assert pairing.initiate_session(old)


def test_an_idle_access_token_expires(registered, app):
    """An access token unused for longer than ``FLEXMEASURES_CONNECTOR_ACCESS_TOKEN_MAX_IDLE`` is refused, and the connector is told to pair again."""
    registration, code = registered
    token = connector_pairs(code)["access-token"]
    max_idle = app.config["FLEXMEASURES_CONNECTOR_ACCESS_TOKEN_MAX_IDLE"]
    assert max_idle == timedelta(days=7)
    registration.access_token_used_at = server_now() - max_idle - timedelta(seconds=1)
    for use in (pairing.initiate_session, pairing.renew_api_token):
        with pytest.raises(PairingError) as exc:
            use(token)
        assert exc.value.status == 401
        assert exc.value.code == "access_token_expired"
        assert "pair again" in exc.value.message


def test_using_the_access_token_keeps_it_alive(registered, app):
    """Each use of the access token, including renewing it, restarts its idle period."""
    registration, code = registered
    token = connector_pairs(code)["access-token"]
    max_idle = app.config["FLEXMEASURES_CONNECTOR_ACCESS_TOKEN_MAX_IDLE"]
    almost_idle = max_idle - timedelta(hours=1)
    just_now = timedelta(minutes=1)
    assert registration.access_token_used_at > server_now() - just_now

    registration.access_token_used_at = server_now() - almost_idle
    assert pairing.renew_api_token(token)["api-token"]
    assert registration.access_token_used_at > server_now() - just_now

    registration.access_token_used_at = server_now() - almost_idle
    pending = pairing.initiate_session(token)["pending-token"]
    assert registration.access_token_used_at > server_now() - just_now

    # The renewed token starts its own idle period.
    registration.access_token_used_at = server_now() - almost_idle
    pairing.confirm_session(pending)
    assert registration.access_token_used_at > server_now() - just_now


def test_the_access_token_idle_expiry_is_configurable(registered, app):
    registration, code = registered
    token = connector_pairs(code)["access-token"]
    previous = app.config["FLEXMEASURES_CONNECTOR_ACCESS_TOKEN_MAX_IDLE"]
    app.config["FLEXMEASURES_CONNECTOR_ACCESS_TOKEN_MAX_IDLE"] = timedelta(hours=1)
    try:
        registration.access_token_used_at = server_now() - timedelta(hours=2)
        with pytest.raises(PairingError) as exc:
            pairing.renew_api_token(token)
        assert exc.value.code == "access_token_expired"
    finally:
        app.config["FLEXMEASURES_CONNECTOR_ACCESS_TOKEN_MAX_IDLE"] = previous


def test_a_new_installation_code_replaces_the_token(registered):
    registration, code = registered
    old = connector_pairs(code)["access-token"]
    new_code = pairing.new_installation_code(registration).code
    new = connector_pairs(new_code)["access-token"]
    with pytest.raises(PairingError):
        pairing.initiate_session(old)
    assert pairing.initiate_session(new)


@pytest.mark.parametrize(
    "roles, expected",
    [
        (["account-member"], ["account-member"]),
        (["account-member", "account-admin", "consultant"], ["account-member"]),
        (["account-admin"], ["account-member"]),
        # An admin who restricted the connector does not see it get more access again.
        (["account-data-integrator"], ["account-data-integrator"]),
        (["account-reader", "account-admin"], ["account-reader"]),
    ],
)
def test_pairing_again_resets_the_connectors_user(
    registered, fresh_db, app, roles, expected
):
    """Whatever an earlier installer or an admin changed, the user starts afresh, without a mail to whoever ran it before."""
    registration, code = registered
    connector_pairs(code)
    user = registration.user
    own_email, uniquifier, password = user.email, user.fs_uniquifier, "a password"
    user.email = "earlier-installer@seita.nl"
    user.password = hash_password(password)
    user.flexmeasures_roles = [
        fresh_db.session.scalar(fresh_db.select(Role).filter_by(name=name))
        or Role(name=name)
        for name in roles
    ]
    user.active = False
    fresh_db.session.commit()
    new_code = pairing.new_installation_code(registration).code
    with app.mail.record_messages() as outbox:
        connector_pairs(new_code)
    assert outbox == []
    assert registration.user is user
    assert user.active
    assert user.email == own_email
    assert not verify_password(password, user.password)
    assert user.fs_uniquifier != uniquifier
    assert [role.name for role in user.flexmeasures_roles] == expected
    event = fresh_db.session.scalars(
        fresh_db.select(AuditLog.event)
        .filter_by(affected_user_id=user.id)
        .order_by(AuditLog.id.desc())
    ).first()
    assert "password and tokens were reset" in event
    assert f"Email changed from 'earlier-installer@seita.nl' to '{own_email}'" in event
    for role in set(roles) - set(expected):
        assert role in event


def test_a_taken_email_address_does_not_keep_a_connector_from_pairing(
    registered, fresh_db
):
    """Users choose their own email address, so somebody may have taken the one meant for the connector's user."""
    registration, code = registered
    address = f"connector-{registration.id}@connectors.flexmeasures.io"
    other = create_user(
        email=address,
        username="other",
        password="testtest",
        account_name=registration.account.name,
        check_email_deliverability=False,
    )
    fresh_db.session.commit()
    connector_pairs(code)
    first_address = registration.user.email
    assert first_address != address
    connector_pairs(pairing.new_installation_code(registration).code)
    assert registration.user.email not in (address, None)
    assert other.email == address


def test_revoking_invalidates_every_token_and_the_user(registered, fresh_db):
    registration, code = registered
    access = connector_pairs(code)["access-token"]
    pending = pairing.initiate_session(access)["pending-token"]
    user = registration.user
    uniquifier = user.fs_uniquifier
    pairing.revoke(registration)
    for step, token in (
        (pairing.initiate_session, access),
        (pairing.confirm_session, pending),
    ):
        with pytest.raises(PairingError) as exc:
            step(token)
        assert exc.value.status == 401
    assert not user.active
    assert user.fs_uniquifier != uniquifier
    assert pairing.registration_by_slug(registration.slug) is None
    assert pairing.registrations() == []
    # The name is free again.
    pairing.create_registration("Home CEM", registration.asset)


def test_names_are_unique_within_an_organisation_only(
    registered,
    fresh_db,
    setup_accounts_fresh_db,
    setup_generic_asset_types_fresh_db,
):
    registration, _ = registered
    with pytest.raises(ValueError, match="already has a connector"):
        pairing.create_registration("home cem", registration.asset)
    # Another organisation does not learn that the name is in use, and gets a page of its own.
    elsewhere = add_asset(
        fresh_db,
        "Elsewhere",
        setup_accounts_fresh_db["Supplier"],
        setup_generic_asset_types_fresh_db,
    )
    other, _ = pairing.create_registration("Home CEM", elsewhere)
    assert other.slug != registration.slug
    assert pairing.registration_by_slug(other.slug) is other
    assert pairing.registration_by_slug(registration.slug) is registration
    assert pairing.registrations(elsewhere.id) == [other]


def test_a_slug_never_equals_that_of_a_configured_connector(registered):
    """Whoever may manage a registered connector should not get to manage a configured one by giving it a clever name."""
    registration, _ = registered
    assert registration.slug == f"home-cem--{registration.id}"
    assert slugify(registration.slug) != registration.slug
    for slug in (
        f"other--{registration.id}",
        f"home-cem-{registration.id}",
        "home-cem",
    ):
        assert pairing.registration_by_slug(slug) is None


@pytest.mark.parametrize("name", ["", "  ", "!?", "x" * 81])
def test_unusable_names_are_refused(home, name):
    with pytest.raises(ValueError):
        pairing.create_registration(name, home)


def test_no_connector_for_a_public_asset(home):
    home.owner = None
    with pytest.raises(ValueError, match="public asset"):
        pairing.create_registration("Home CEM", home)


def test_a_full_plan_refuses_the_connector_and_keeps_its_code(registered, fresh_db):
    """The connector's user counts as one of the organisation's; once there is room, the same code still works."""
    registration, code = registered
    plan = Plan(name="No users", max_users=0)
    fresh_db.session.add(plan)
    registration.account.plan = plan
    fresh_db.session.commit()
    with pytest.raises(PairingError) as exc:
        connector_pairs(code)
    assert (exc.value.status, exc.value.code) == (403, "plan_quota_exceeded")
    assert registration.status == "awaiting_installation"
    assert registration.user is None
    plan.max_users = None
    fresh_db.session.commit()
    assert connector_pairs(code)["access-token"]


@pytest.mark.parametrize("deleted", [True, False])
def test_a_connector_without_an_active_user_has_to_pair_again(
    registered, fresh_db, deleted
):
    """An organisation may delete or deactivate the connector's user, as any other user of theirs."""
    registration, code = registered
    token = connector_pairs(code)["access-token"]
    if deleted:
        fresh_db.session.delete(registration.user)
    else:
        registration.user.active = False
    fresh_db.session.commit()
    fresh_db.session.refresh(registration)
    for use in (pairing.initiate_session, pairing.renew_api_token):
        with pytest.raises(PairingError) as exc:
            use(token)
        assert (exc.value.status, exc.value.code) == (401, "user_inactive")
    new_code = pairing.new_installation_code(registration).code
    assert pairing.initiate_session(connector_pairs(new_code)["access-token"])


def test_a_revoke_racing_a_token_lookup_does_not_report_its_user_as_inactive(
    registered, fresh_db
):
    """A revoke commits status and user activity together; a lookup must not see half of it."""
    registration, code = registered
    token = connector_pairs(code)["access-token"]
    user_id = registration.user_id
    other = Session(bind=fresh_db.engine)
    revoke_committed = False

    def revoke_before_the_user_is_read(
        conn, cursor, statement, parameters, context, executemany
    ):
        nonlocal revoke_committed
        if revoke_committed or "FROM fm_user" not in statement:
            return
        revoke_committed = True
        with other.begin():
            other.execute(
                update(ConnectorRegistration)
                .where(ConnectorRegistration.id == registration.id)
                .values(status="revoked", revoked_at=server_now())
            )
            other.execute(update(User).where(User.id == user_id).values(active=False))

    event.listen(
        fresh_db.engine, "before_cursor_execute", revoke_before_the_user_is_read
    )
    try:
        try:
            pairing.initiate_session(token)
            refusal = None
        except PairingError as exc:
            refusal = exc.code
    finally:
        event.remove(
            fresh_db.engine, "before_cursor_execute", revoke_before_the_user_is_read
        )
        other.close()
    assert refusal in (None, "revoked")


def test_deleting_the_asset_leaves_the_connector_to_revoke(registered, fresh_db, home):
    registration, code = registered
    connector_pairs(code)
    fresh_db.session.delete(home)
    fresh_db.session.commit()
    fresh_db.session.refresh(registration)
    assert registration.asset is None
    assert pairing.registrations() == [registration]
    pairing.revoke(registration)
    assert not registration.user.active


def test_the_asset_audit_log_tells_what_was_done_with_the_connector(
    registered, fresh_db, home
):
    registration, code = registered
    connector_pairs(code)
    new_code = pairing.new_installation_code(registration).code
    pairing.revoke(registration)
    events = [
        event.split(" connector ")[0]
        for event in fresh_db.session.scalars(
            fresh_db.select(AssetAuditLog.event)
            .filter_by(affected_asset_id=home.id)
            .order_by(AssetAuditLog.id)
        )
    ]
    assert events == [
        "Registered",
        "Paired",
        "Handed out a new installation code for",
        "Revoked",
    ]
    assert new_code.split("-", 2)[2] not in str(events)


def test_registrations_are_stored(registered, fresh_db):
    registration, _ = registered
    assert fresh_db.session.get(ConnectorRegistration, registration.id) is registration


@pytest.mark.parametrize(
    "configured", ["https://FM.test", "https://fm.test:443", " https://fm.test/ "]
)
def test_the_origin_may_be_configured_in_other_ways(registered, app, configured):
    """The connector writes the origin it dials in one way only, so FlexMeasures should do the same."""
    _, code = registered
    app.config["FLEXMEASURES_CONNECTOR_LINK_ORIGIN"] = configured
    assert connector_pairs(code)["access-token"]


@pytest.mark.parametrize(
    "configured",
    [
        "fm.test",
        "https://",
        "https://fm.test/path",
        "https://me:secret@fm.test",
        "https://fm.test:port",
    ],
)
def test_pairing_is_refused_when_the_configured_origin_is_none(
    registered, app, configured
):
    _, code = registered
    app.config["FLEXMEASURES_CONNECTOR_LINK_ORIGIN"] = configured
    with pytest.raises(PairingError) as exc:
        connector_pairs(code)
    assert (exc.value.status, exc.value.code) == (503, "not_configured")


def test_check_ins_keep_the_access_token_from_expiring(registered, app):
    """Checking in every few seconds does not write to the database every time, but often enough."""
    registration, code = registered
    token = connector_pairs(code)["access-token"]
    just_now = server_now() - timedelta(seconds=30)
    registration.access_token_used_at = just_now
    pairing.authenticate(token)
    assert registration.access_token_used_at == just_now
    registration.access_token_used_at = server_now() - timedelta(days=6)
    pairing.authenticate(token)
    assert server_now() - registration.access_token_used_at < timedelta(minutes=1)
    # Also where the host lets tokens expire soon.
    app.config["FLEXMEASURES_CONNECTOR_ACCESS_TOKEN_MAX_IDLE"] = timedelta(seconds=40)
    registration.access_token_used_at = just_now
    pairing.authenticate(token)
    assert registration.access_token_used_at > just_now
