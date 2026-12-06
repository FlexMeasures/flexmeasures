"""JSON API token lifecycle backed by Flask-Security refresh trackers."""

import time

from flask import current_app
from flask_security.tokens import (
    new_refresh_tracker,
    get_refresh_token,
    verify_refresh_token,
    RefreshTokenErrors,
)
from flask_security.signals import refresh_tracker_revoked
from sqlalchemy import func, select

from flexmeasures.auth.event_logging import log_authentication_event
from flexmeasures.data import db
from flexmeasures.data.models.refresh_tokens import RefreshTokenTracker


def token_response(user, refresh_token: str) -> dict:
    """Report the effective lifetime, including a deployment's per-token expiry."""
    security = current_app.extensions["security"]
    access_token = user.get_auth_token()
    data, issued_at = security.remember_token_serializer.loads(
        access_token, return_timestamp=True
    )
    max_age = current_app.config["SECURITY_TOKEN_MAX_AGE"].total_seconds()
    deadlines = [issued_at.timestamp() + max_age]
    # Flask-Security uses a zero exp value to mean no additional token deadline.
    if data.get("exp"):
        deadlines.append(data["exp"])
    expires_in = max(0, int(min(deadlines) - time.time()))
    return {
        "auth_token": access_token,
        "user_id": user.id,
        "refresh-token": refresh_token,
        "expires-in": expires_in,
    }


def issue_refresh_token(user) -> tuple[dict, int]:
    """Caller must hold the user lock and have verified their credentials."""
    datastore = current_app.extensions["security"].datastore
    datastore.cleanup_inactive_api_refresh_trackers(user)
    active_families = db.session.scalar(
        select(func.count(RefreshTokenTracker.id)).where(
            RefreshTokenTracker.user_id == user.id,
            RefreshTokenTracker.name == "api",
        )
    )
    if active_families >= current_app.config["FLEXMEASURES_REFRESH_TOKEN_FAMILY_LIMIT"]:
        db.session.commit()
        return {
            "error": "refresh_token_family_limit",
            "errors": [
                "Refresh-token family limit reached. Request an access token without "
                "include-refresh-token, or wait for an unused family to expire after inactivity."
            ],
        }, 409
    _, refresh_token = new_refresh_tracker(user, name="api")
    payload = token_response(user, refresh_token)
    db.session.commit()
    return payload, 200


def exchange_refresh_token(token: str, *, revoke: bool = False) -> tuple[dict, int]:
    """Validate, rotate or revoke within one transaction holding the family lock."""
    security = current_app.extensions["security"]
    datastore = security.datastore
    tracker, error, uid = verify_refresh_token(token)
    # Treat a family as revoked as soon as revoked_at is set.
    # The upstream time comparison can miss revocation at the same instant or on a worker with a slower clock.
    if tracker is not None and tracker.revoked_at is not None:
        error = RefreshTokenErrors.REVOKED
    user = (
        datastore.find_user(**{datastore.get_token_uniquifier_name(): uid})
        if uid
        else None
    )
    if tracker is not None and (revoke or error == RefreshTokenErrors.GEN_MISMATCH):
        datastore.revoke_refresh_tracker(tracker)
        refresh_tracker_revoked.send(
            current_app._get_current_object(),
            _async_wrapper=current_app.ensure_sync,
            user=user,
            refresh_tracker=tracker,
            refresh_errors=error,
        )
    if error or user is None or not user.active:
        reuse_user_id = (
            tracker.user_id
            if tracker is not None and error == RefreshTokenErrors.GEN_MISMATCH
            else None
        )
        # Commit replay revocation even though authentication failed.
        db.session.commit()
        if reuse_user_id is not None:
            log_authentication_event(
                f"refresh token reuse revoked a family for user {reuse_user_id}",
                failed=True,
            )
        return {
            "error": "invalid_refresh_token",
            "errors": ["Refresh token is invalid or expired. Authenticate again."],
        }, 401
    if revoke:
        db.session.commit()
        return {"revoked": True}, 200
    datastore.exchange_refresh_tracker(tracker)
    payload = token_response(user, get_refresh_token(tracker, user))
    db.session.commit()
    log_authentication_event(f"refresh token rotated for user {payload['user_id']}")
    return payload, 200
