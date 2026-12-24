"""
A fake connector daemon, implementing the connector admin API contract on a ``requests_mock`` mocker.

Tests of the client module and of the connectors pages run against this fake,
so that they exercise exactly the routes, status codes and payloads a daemon such as the S2 Connect CEM exposes.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import re
import time
from urllib.parse import unquote

import requests
from requests_mock import Mocker

SAMPLE_QR_SVG = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 21 21"><rect width="21" height="21" fill="#fff"/><path d="M1 1h7v7H1z"/></svg>'


class FakeConnectorAdmin:
    """In-memory stand-in for a connector daemon's admin API.

    Mount it on the ``requests_mock`` fixture and talk to ``base_url`` with ``requests``.
    Mutate its attributes to stage a scenario: ``status`` and ``detail`` for a degraded daemon,
    ``down`` to make every request fail at the transport level, ``attempts_supported`` False to answer 404 on pairing attempts,
    ``devices`` and ``attempts`` for what it reports.
    """

    def __init__(
        self,
        mocker: Mocker,
        base_url: str = "https://cem.test:8443/admin",
        token: str | None = "secret-admin-token",
        connector: str = "s2connect",
        min_code_interval: float = 5.0,
    ):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.connector = connector
        self.min_code_interval = min_code_interval
        self.started_at = datetime(2026, 10, 17, 8, 0, tzinfo=timezone.utc)
        self.status = "ok"
        self.detail: str | None = None
        self.down = False
        self.attempts_supported = True
        self.endpoint_name = "FlexMeasures CEM"
        self.node_id = "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0"
        self.fingerprint = "SHA256:AB:CD:EF:01:23:45:67:89:AB:CD:EF:01:23:45:67:89:AB:CD:EF:01:23:45:67:89:AB:CD:EF:01:23:45:67:89"
        self.pairing_url = "https://cem.test:8443/pairing/"
        self.deployment = "LAN"
        self.devices: list[dict] = [
            {
                "node_id": "rm-11111111-aaaa-bbbb-cccc-000000000001",
                "name": "Heat pump RM",
                "asset_id": 42,
                "paired_at": "2026-10-10T09:15:00+00:00",
                "connected": True,
                "last_seen": "2026-10-17T08:59:30+00:00",
                "control_type": "PEBC",
                "address": "192.168.1.23",
            },
            {
                "node_id": "rm-22222222-aaaa-bbbb-cccc-000000000002",
                "name": None,
                "asset_id": None,
                "paired_at": "2026-10-16T17:40:00+00:00",
                "connected": False,
                "last_seen": "2026-10-16T17:41:12+00:00",
                "control_type": "FRBC",
                "address": None,
            },
        ]
        self.attempts: list[dict] = [
            {
                "at": "2026-10-16T17:40:00+00:00",
                "address": "192.168.1.40",
                "outcome": "paired",
                "detail": "code flexmeasures-Qq1Zz9",
            },
            {
                "at": "2026-10-16T17:35:00+00:00",
                "address": "192.168.1.40",
                "outcome": "expired",
                "detail": "code flexmeasures-Hh7Yy3 expired",
            },
        ]
        # Devices waiting to pair over S2 Connect long polling; ``candidates_supported`` False models a daemon predating the route.
        self.candidates_supported = True
        self.candidates: list[dict] = [
            {
                "node_id": "rm-33333333-aaaa-bbbb-cccc-000000000003",
                "kind": "longpolling",
                "name": "Boiler RM",
                "brand": "Acme",
                "model": "HW-200",
                "address": "192.168.1.51",
                "prepared": False,
                "error": None,
            },
        ]
        self.candidate_codes: dict[str, str] = {
            "rm-33333333-aaaa-bbbb-cccc-000000000003": "rm-7Hk3Pz"
        }
        self.paired_candidates: list[tuple[str, str]] = []
        # Node ids of the devices asked to show their own pairing code (POST .../prepare), as cemlib queues preparePairing to them.
        self.asked_for_their_code: list[str] = []
        self.codes_issued: list[str] = []
        self.qr_svg: str | None = SAMPLE_QR_SVG
        self.unpaired: list[str] = []
        self.last_code_at: float | None = None
        self.clock = time.monotonic
        self.requests: list[requests.PreparedRequest] = []
        self._mount(mocker)

    def _mount(self, mocker: Mocker):
        mocker.get(self.base_url + "/health", json=self._health)
        mocker.get(self.base_url + "/devices", json=self._devices)
        mocker.post(self.base_url + "/pairing-code", json=self._pairing_code)
        mocker.get(self.base_url + "/pairing-attempts", json=self._pairing_attempts)
        mocker.register_uri(
            "DELETE",
            requests_mock_any_device(self.base_url),
            json=self._unpair,
        )
        mocker.get(self.base_url + "/pairing-candidates", json=self._candidates)
        candidate_action = re.compile(
            "^"
            + re.escape(self.base_url + "/pairing-candidates/")
            + "[^/?]+/(pair|prepare)$"
        )
        mocker.register_uri("POST", candidate_action, json=self._candidate_action)
        mocker.register_uri("DELETE", candidate_action, json=self._candidate_action)

    def _guard(self, request, context) -> dict | None:
        """Record the request, fail when down, and check the token; a dict is the error body to answer with."""
        self.requests.append(request)
        if self.down:
            raise requests.exceptions.ConnectionError(
                f"fake daemon at {self.base_url} is down"
            )
        if self.token is not None:
            if request.headers.get("Authorization") != f"Bearer {self.token}":
                context.status_code = 401
                return {"error": "unauthorized"}
        return None

    def _health(self, request, context):
        error = self._guard(request, context)
        if error is not None:
            return error
        health = {
            "status": self.status,
            "connector": self.connector,
            "version": "0.10.0",
            "started_at": self.started_at.isoformat(),
            "endpoint_name": self.endpoint_name,
            "node_id": self.node_id,
            "fingerprint": self.fingerprint,
            "pairing_url": self.pairing_url,
            "deployment": self.deployment,
            "devices_paired": len(self.devices),
            "devices_connected": sum(1 for d in self.devices if d["connected"]),
        }
        if self.detail is not None:
            health["detail"] = self.detail
        return health

    def _devices(self, request, context):
        error = self._guard(request, context)
        if error is not None:
            return error
        return [dict(device) for device in self.devices]

    def _pairing_code(self, request, context):
        error = self._guard(request, context)
        if error is not None:
            return error
        now = self.clock()
        if (
            self.last_code_at is not None
            and now - self.last_code_at < self.min_code_interval
        ):
            context.status_code = 429
            return {"error": "rate_limited", "retry_after": 5}
        self.last_code_at = now
        code = f"flexmeasures-A7k2Q{len(self.codes_issued)}"
        self.codes_issued.append(code)
        context.status_code = 201
        expires_at = datetime.now(timezone.utc) + timedelta(seconds=300)
        return {
            "code": code,
            "expires_at": expires_at.isoformat(),
            "ttl": 300,
            "fingerprint": self.fingerprint,
            "pairing_url": self.pairing_url,
            "qr_svg": self.qr_svg,
        }

    def _unpair(self, request, context):
        error = self._guard(request, context)
        if error is not None:
            return error
        node_id = unquote(request.path.rsplit("/", 1)[-1])
        remaining = [d for d in self.devices if d["node_id"] != node_id]
        if len(remaining) == len(self.devices):
            context.status_code = 404
            return {"error": "not_found"}
        self.devices = remaining
        self.unpaired.append(node_id)
        context.status_code = 204
        return None

    def _find_candidate(self, node_id: str) -> dict | None:
        return next((c for c in self.candidates if c["node_id"] == node_id), None)

    def _candidates(self, request, context):
        error = self._guard(request, context)
        if error is not None:
            return error
        if not self.candidates_supported:
            context.status_code = 404
            return {"error": "not_found"}
        return [dict(candidate) for candidate in self.candidates]

    def _candidate_action(self, request, context):
        error = self._guard(request, context)
        if error is not None:
            return error
        if not self.candidates_supported:
            context.status_code = 404
            return {"error": "not_found"}
        node_id, action = request.path.rsplit("/", 2)[-2:]
        node_id = unquote(node_id)
        candidate = self._find_candidate(node_id)
        if candidate is None:
            context.status_code = 404
            return {"error": "not_found"}
        if action == "pair":
            code = (request.json() or {}).get("pairing_code")
            if code != self.candidate_codes.get(node_id):
                context.status_code = 400
                return {"error": "invalid_pairing_code"}
            self.candidates.remove(candidate)
            self.paired_candidates.append((node_id, code))
        elif request.method == "POST":
            # Like cemlib: the device is asked to show its own code, and stays a candidate waiting for that code to be typed in.
            self.asked_for_their_code.append(node_id)
        else:
            # Withdraw the code of a device which asked for ours (kind "prepare"), as cemlib queues cancelPreparePairing to it.
            candidate.update(kind="longpolling", prepared=False)
            candidate.pop("pairing_code", None)
        context.status_code = 202
        return {}

    def _pairing_attempts(self, request, context):
        error = self._guard(request, context)
        if error is not None:
            return error
        if not self.attempts_supported:
            context.status_code = 404
            return {"error": "not_found"}
        return [dict(attempt) for attempt in self.attempts]


def requests_mock_any_device(base_url: str):
    """A matcher for ``DELETE <base_url>/devices/<anything>``."""
    return re.compile("^" + re.escape(base_url + "/devices/") + "[^/?]+$")
