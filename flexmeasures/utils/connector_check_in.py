"""Check-ins of a paired connector, and admin requests which travel with them.

A connector which paired with FlexMeasures checks in every few seconds (``POST /api/connector-link/v1/check-in``),
so it needs no open port, and works from behind a home router, while no connection stays open and no web server thread is held in between.
Each check-in goes both ways:

- the connector reports what it answers to the read-only requests of the connector admin API contract (``REPORTED_PATHS``, such as ``GET /health``),
  and its answers to the admin requests it got earlier:
  ``{"reports": {"/health": {"status": 200, "body": {...}}}, "answers": [{"id": "<uuid>", "status": 201, "body": {...}}]}``
- FlexMeasures answers with the admin requests which wait for the connector, and in how many seconds it should check in again:
  ``{"requests": [{"id": "<uuid>", "method": "POST", "path": "/pairing-code", "body": null}], "next-check-in": 10}``
  (the API adds when a device of the connector was last approved or rejected, see ``flexmeasures.data.services.announced_devices``)

So the pages show what the connector last reported, without waiting for it, and only an action (such as asking for a pairing code) waits for the next check-in.
While somebody has the connector's page open, or an action waits, FlexMeasures asks the connector to check in more often.

The check-in and the page may be served by different web workers, so both meet in Redis.
"""

from __future__ import annotations

import json
import time
import uuid
from datetime import datetime, timedelta
from http import HTTPStatus
from typing import Any

from flask import current_app

from flexmeasures.utils.connector_admin import (
    ConnectorAdminClient,
    ConnectorConfig,
    ConnectorUnavailable,
)
from flexmeasures.utils.time_utils import server_now

KEY_PREFIX = "fm:connector-link"
#: What a connector reports at every check-in: its answers to these ``GET`` requests.
REPORTED_PATHS = ("/health", "/devices", "/pairing-attempts", "/pairing-candidates")
#: The largest check-in FlexMeasures reads, in bytes; reports and answers need far less.
MAX_CHECK_IN_SIZE = 1024**2
#: Seconds between check-ins while somebody has the connector's page open, or waits for an answer.
BUSY_INTERVAL = 1.0
#: How long after somebody opened the connector's page it counts as open, in seconds.
ATTENTION_TTL = 60
#: Seconds the connector gets to answer a request, on top of the time until its next check-in.
ANSWER_TIMEOUT = 10.0
POLL_INTERVAL = 0.05


class ConnectorNotConnected(ConnectorUnavailable):
    """The connector did not check in lately, or did not pick up the request in time; unlike other transport errors, this says nothing about the server."""


class ConnectorAnswerMissing(ConnectorNotConnected):
    """The connector got the request, but did not answer in time, so nobody knows whether it carried it out."""


def _key(registration_id: int, what: str) -> str:
    return f"{KEY_PREFIX}:{registration_id}:{what}"


def _unclaimed_key(registration_id: int, request_id: str) -> str:
    """The key which exists until the connector picks the request up, or somebody gives up on it: whoever deletes it, decides."""
    return _key(registration_id, f"unclaimed:{request_id}")


def _awaited_key(registration_id: int, request_id: str) -> str:
    return _key(registration_id, f"awaited:{request_id}")


def _reply_key(registration_id: int, request_id: str) -> str:
    # Scoped per connector, so that one connector cannot answer a request meant for another.
    return _key(registration_id, f"reply:{request_id}")


def _redis():
    return current_app.redis_connection


def _dump(data: Any) -> str:
    """Write what a connector sent as JSON, with a question mark for each half of a character (a lone surrogate), as no page can show those."""
    return json.dumps(data, ensure_ascii=False).encode(errors="replace").decode()


def check_in_interval() -> float:
    """Seconds between check-ins while nobody needs the connector."""
    interval: timedelta = current_app.config["FLEXMEASURES_CONNECTOR_CHECK_IN_INTERVAL"]
    return interval.total_seconds()


def _online_ttl() -> float:
    """How long a connector counts as connected after a check-in: long enough to miss one or two."""
    return max(30.0, 3 * check_in_interval())


def is_online(registration_id: int) -> bool:
    """Whether the connector checked in lately."""
    return bool(_redis().exists(_key(registration_id, "reports")))


def attend(registration_id: int) -> None:
    """Have the connector check in more often for a while, as somebody opened its page and may want something from it."""
    _redis().set(_key(registration_id, "attention"), "1", ex=ATTENTION_TTL)


def forget(registration_id: int) -> None:
    """Drop what the connector reported and what waits for it, such as when it is revoked."""
    _redis().delete(
        *(_key(registration_id, what) for what in ("reports", "outbox", "attention"))
    )


def check_in(registration_id: int, body: dict) -> dict:
    """Take in what a connector reports and answers, and return the requests which wait for it, with when to check in again.

    An organisation runs its connector itself, so whatever does not have the expected form is left out rather than trusted.
    """
    redis = _redis()
    reports = body.get("reports")
    if not isinstance(reports, dict):
        reports = {}
    # The reports go first, so that whoever waits for one of the answers finds the state after it.
    redis.set(
        _key(registration_id, "reports"),
        _dump(
            {
                "at": server_now().isoformat(),
                "reports": {
                    path: reports[path]
                    for path in REPORTED_PATHS
                    if isinstance(reports.get(path), dict)
                },
            }
        ),
        px=int(_online_ttl() * 1000),
    )
    answers = body.get("answers")
    for answer in answers if isinstance(answers, list) else []:
        _file(registration_id, answer)
    requests = _waiting_requests(registration_id)
    busy = requests or redis.exists(_key(registration_id, "attention"))
    interval = check_in_interval()
    return {
        "requests": requests,
        "next-check-in": min(BUSY_INTERVAL, interval) if busy else interval,
    }


def _waiting_requests(registration_id: int) -> list[dict]:
    """Take the requests which wait for the connector, each once, leaving out those nobody waits for anymore.

    A request may get lost with the response which carries it, and then goes unanswered; it is never carried out twice, or long after somebody gave up on it.
    """
    redis = _redis()
    requests = []
    while (raw := redis.lpop(_key(registration_id, "outbox"))) is not None:
        request = json.loads(raw)
        if redis.delete(_unclaimed_key(registration_id, request["id"])):
            requests.append(request)
    return requests


def _file(registration_id: int, answer: Any) -> None:
    """File an answer under the ID of its request, if somebody waits for it."""
    if not isinstance(answer, dict) or not isinstance(answer.get("id"), str):
        return
    redis = _redis()
    if not redis.exists(_awaited_key(registration_id, answer["id"])):
        return
    redis.set(
        _reply_key(registration_id, answer["id"]),
        _dump({"status": answer.get("status"), "body": answer.get("body")}),
        ex=int(ANSWER_TIMEOUT) + 1,
    )


def last_check_in(registration_id: int) -> datetime | None:
    """When the connector last reported what the pages show, or None if it did not check in lately."""
    raw = _redis().get(_key(registration_id, "reports"))
    return None if raw is None else datetime.fromisoformat(json.loads(raw)["at"])


def reported(registration_id: int, path: str) -> tuple[Any, Any]:
    """The status and body the connector last reported for this path.

    :raises ConnectorNotConnected: When the connector did not check in lately.
    :raises ConnectorUnavailable:  When it did, without reporting on this path.
    """
    name = f"connector {registration_id}"
    raw = _redis().get(_key(registration_id, "reports"))
    if raw is None:
        raise ConnectorNotConnected(name, "The connector is not connected.")
    report = json.loads(raw)["reports"].get(path)
    if report is None:
        raise ConnectorUnavailable(name, f"The connector did not report its {path}.")
    return report.get("status"), report.get("body")


def send_request(
    registration_id: int,
    method: str,
    path: str,
    body: Any = None,
    answer_timeout: float = ANSWER_TIMEOUT,
) -> tuple[Any, Any]:
    """Leave one admin request for the connector to pick up at its next check-in, and wait for its status and body.

    :param answer_timeout:          Seconds the connector gets to answer, on top of the time until its next check-in.
    :raises ConnectorNotConnected:  When the connector did not check in lately, or does not pick up the request in time, which it then never does.
    :raises ConnectorAnswerMissing: When it picked up the request, but does not answer in time, so that it may still carry it out.
    """
    redis = _redis()
    name = f"connector {registration_id}"
    if not is_online(registration_id):
        raise ConnectorNotConnected(name, "The connector is not connected.")
    request_id = str(uuid.uuid4())
    timeout = check_in_interval() + answer_timeout
    unclaimed_key = _unclaimed_key(registration_id, request_id)
    awaited_key = _awaited_key(registration_id, request_id)
    reply_key = _reply_key(registration_id, request_id)
    outbox_key = _key(registration_id, "outbox")
    # These are deleted below; they expire (a bit after the deadline) only in case this process dies first.
    for key in (unclaimed_key, awaited_key):
        redis.set(key, "1", px=int((timeout + 5) * 1000))
    redis.rpush(
        outbox_key,
        json.dumps({"id": request_id, "method": method, "path": path, "body": body}),
    )
    # Longer than anybody waits: a connector which returns finds out per request whether somebody still does.
    redis.expire(outbox_key, int(timeout) + 60)
    attend(registration_id)
    deadline = time.monotonic() + timeout
    try:
        while time.monotonic() < deadline:
            raw = redis.get(reply_key)
            if raw is not None:
                reply = json.loads(raw)
                # The connector may answer anything here; whoever checks the status refuses all but the ones it expects.
                return reply.get("status"), reply.get("body")
            time.sleep(POLL_INTERVAL)
        if redis.delete(unclaimed_key):
            raise ConnectorNotConnected(
                name,
                "The connector did not check in in time, so it did not get this request. Try again once it is connected.",
            )
        raise ConnectorAnswerMissing(
            name,
            "The connector got this request, but did not answer in time. It may still have carried it out, so reload this page to check before you try again.",
        )
    finally:
        redis.delete(unclaimed_key, awaited_key, reply_key)


class CheckInResponse:
    """What ``ConnectorAdminClient`` needs from a response, for one that came with a check-in."""

    def __init__(self, status_code: Any, body: Any, path: str):
        self.status_code = status_code
        self._body = body
        self.url = f"check-in:{path}"
        try:
            self.reason = HTTPStatus(status_code).phrase
        except ValueError:
            self.reason = "Unknown"

    def json(self) -> Any:
        if self._body is None:
            raise ValueError("No body.")
        return self._body


class CheckInAdminClient(ConnectorAdminClient):
    """The admin API client, for a connector which checks in: it reads what the connector last reported, and leaves other requests for its next check-in."""

    def __init__(self, config: ConnectorConfig, answer_timeout: float = ANSWER_TIMEOUT):
        if config.registration_id is None:
            raise ValueError(f"Connector {config.name} did not pair with FlexMeasures.")
        self.config = config
        self.registration_id: int = config.registration_id
        self.answer_timeout = answer_timeout

    def _send(self, method: str, path: str, json: dict | None = None) -> Any:
        try:
            if method == "GET" and path in REPORTED_PATHS:
                status, body = reported(self.registration_id, path)
            else:
                status, body = send_request(
                    self.registration_id,
                    method,
                    path,
                    body=json,
                    answer_timeout=self.answer_timeout,
                )
        except ConnectorUnavailable as exc:
            raise type(exc)(self.name, exc.message) from exc
        return CheckInResponse(status, body, path)
