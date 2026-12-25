"""The channel a paired connector keeps open to FlexMeasures, and admin requests over it.

A connector dials out to FlexMeasures and keeps a WebSocket open (``/api/connector-link/v1/channel``),
so it needs no open port, and works from behind a home router.
FlexMeasures then sends it the requests of the connector admin API contract (``GET /health``, ``POST /pairing-code`` and so on) as frames,
and the connector answers each from its own admin handlers:

- FlexMeasures to connector: ``{"type": "request", "id": "<uuid>", "method": "GET", "path": "/health", "body": null}``
- connector to FlexMeasures: ``{"type": "response", "id": "<uuid>", "status": 200, "body": {...}}``
- connector to FlexMeasures, unasked: ``{"type": "status", "body": {...}}``, which FlexMeasures accepts but does not use yet
- FlexMeasures to connector, before it closes the channel: ``{"type": "close", "reason": "revoked"}``

The WebSocket lives in whichever web worker accepted it, while the page asking for the connector's health may be served by another one.
So both meet in Redis: the page pushes its request onto the connector's outbox and waits for the reply under the request's id,
and the worker holding the WebSocket forwards the outbox and files the replies.
"""

from __future__ import annotations

import json
import secrets
import time
import uuid
from http import HTTPStatus
from typing import Any, Callable

from flask import current_app

from flexmeasures.utils.connector_admin import (
    ConnectorAdminClient,
    ConnectorConfig,
    ConnectorUnavailable,
)

KEY_PREFIX = "fm:connector-link"
#: How long a channel counts as open without the worker holding it saying so again.
ONLINE_TTL = 15
REPLY_TTL = 30
DEFAULT_REQUEST_TIMEOUT = 10.0
POLL_INTERVAL = 0.05
#: How often the worker holding a channel checks the database for a revoked connector, as a backstop to the kick in Redis.
DB_CHECK_INTERVAL = 5.0


class ConnectorNotConnected(ConnectorUnavailable):
    """The connector has no channel open, or did not answer over it; unlike other transport errors, this says nothing about the server."""


def _key(registration_id: int, what: str) -> str:
    return f"{KEY_PREFIX}:{registration_id}:{what}"


def _reply_key(registration_id: int, request_id: str) -> str:
    # Scoped per connector, so that one connector cannot answer a request meant for another.
    return _key(registration_id, f"reply:{request_id}")


def _redis():
    return current_app.redis_connection


def is_online(registration_id: int) -> bool:
    return _redis().get(_key(registration_id, "online")) is not None


def kick(registration_id: int) -> None:
    """Have the worker holding the connector's channel close it."""
    _redis().set(_key(registration_id, "kick"), "1", ex=ONLINE_TTL * 4)


def send_request(
    registration_id: int,
    method: str,
    path: str,
    body: Any = None,
    timeout: float = DEFAULT_REQUEST_TIMEOUT,
) -> tuple[Any, Any]:
    """Send one admin request to the connector over its channel, and wait for its status and body.

    :raises ConnectorNotConnected: When the connector has no channel open, or does not answer in time.
    """
    redis = _redis()
    name = f"connector {registration_id}"
    if not is_online(registration_id):
        raise ConnectorNotConnected(name, "The connector is not connected.")
    request_id = str(uuid.uuid4())
    frame = {
        "type": "request",
        "id": request_id,
        "method": method,
        "path": path,
        "body": body,
    }
    outbox_key = _key(registration_id, "outbox")
    redis.rpush(outbox_key, json.dumps(frame))
    redis.expire(outbox_key, REPLY_TTL)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        raw = redis.lpop(_reply_key(registration_id, request_id))
        if raw is not None:
            reply = json.loads(raw)
            # The connector may answer anything here; whoever checks the status refuses all but the ones it expects.
            return reply.get("status"), reply.get("body")
        time.sleep(POLL_INTERVAL)
    raise ConnectorNotConnected(name, "No answer from the connector in time.")


class ChannelResponse:
    """What ``ConnectorAdminClient`` needs from a response, for one that came over the channel."""

    def __init__(self, status_code: Any, body: Any, path: str):
        self.status_code = status_code
        self._body = body
        self.url = f"channel:{path}"
        try:
            self.reason = HTTPStatus(status_code).phrase
        except ValueError:
            self.reason = "Unknown"

    def json(self) -> Any:
        if self._body is None:
            raise ValueError("No body.")
        return self._body


class ChannelAdminClient(ConnectorAdminClient):
    """The admin API client, for a connector which dials in: requests go over its channel instead of HTTP."""

    def __init__(
        self, config: ConnectorConfig, timeout: float = DEFAULT_REQUEST_TIMEOUT
    ):
        if config.registration_id is None:
            raise ValueError(f"Connector {config.name} did not pair with FlexMeasures.")
        self.config = config
        self.timeout = timeout  # type: ignore[assignment]

    def _send(self, method: str, path: str, json: dict | None = None) -> Any:
        try:
            status, body = send_request(
                self.config.registration_id,  # type: ignore[arg-type]
                method,
                path,
                body=json,
                timeout=self.timeout,  # type: ignore[arg-type]
            )
        except ConnectorNotConnected as exc:
            raise ConnectorNotConnected(self.name, exc.message) from exc
        return ChannelResponse(status, body, path)


def serve_channel(
    ws,
    registration_id: int,
    still_paired: Callable[[], bool],
    poll_interval: float = POLL_INTERVAL,
    db_check_interval: float = DB_CHECK_INTERVAL,
) -> str:
    """Relay between a connector's WebSocket and Redis until either side ends it; returns why it ended.

    :param ws:            A WebSocket with ``receive(timeout)``, ``send(text)`` and ``close(reason, message)``, as flask-sock gives.
    :param still_paired:  Checks the database, so a revoke reaches the channel even if the kick in Redis got lost.
    """
    redis = _redis()
    session = secrets.token_hex(8)
    online_key = _key(registration_id, "online")
    outbox_key = _key(registration_id, "outbox")
    kick_key = _key(registration_id, "kick")
    # A new session replaces an older one (say, of a daemon restarted before its old connection timed out); stale requests are dropped.
    redis.delete(kick_key, outbox_key)
    redis.set(online_key, session, ex=ONLINE_TTL)
    last_beat = last_db_check = time.monotonic()
    try:
        while True:
            if redis.get(kick_key) is not None:
                _close(ws, "revoked")
                return "revoked"
            current = redis.get(online_key)
            if current is not None and _text(current) != session:
                _close(ws, "replaced")
                return "replaced"
            now = time.monotonic()
            if now - last_db_check >= db_check_interval:
                last_db_check = now
                if not still_paired():
                    _close(ws, "revoked")
                    return "revoked"
            if now - last_beat >= ONLINE_TTL / 3:
                last_beat = now
                redis.set(online_key, session, ex=ONLINE_TTL)
            message = ws.receive(timeout=poll_interval)
            if message is not None:
                _file(registration_id, message)
            while (frame := redis.lpop(outbox_key)) is not None:
                ws.send(_text(frame))
    finally:
        if _text(redis.get(online_key) or b"") == session:
            redis.delete(online_key)


def _text(value) -> str:
    return value.decode() if isinstance(value, bytes) else value


def _close(ws, reason: str) -> None:
    ws.send(json.dumps({"type": "close", "reason": reason}))
    ws.close(reason=1000, message=reason)


def _file(registration_id: int, message) -> None:
    """File a frame from the connector: a reply under its request id, anything else is ignored."""
    redis = _redis()
    try:
        frame = json.loads(message)
    except ValueError:
        current_app.logger.warning(
            f"Connector {registration_id} sent a frame which is not JSON."
        )
        return
    if not isinstance(frame, dict):
        return
    if frame.get("type") == "response" and isinstance(frame.get("id"), str):
        key = _reply_key(registration_id, frame["id"])
        redis.rpush(
            key, json.dumps({"status": frame.get("status"), "body": frame.get("body")})
        )
        redis.expire(key, REPLY_TTL)
