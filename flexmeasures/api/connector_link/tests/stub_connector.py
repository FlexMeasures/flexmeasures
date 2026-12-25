"""A stub connector which pairs with a running FlexMeasures over HTTP, dials in over the channel and answers admin requests."""

from __future__ import annotations

import base64
import json
import secrets
import threading

import requests
from simple_websocket import Client, ConnectionClosed

from flexmeasures.data.services.connector_pairing import (
    installation_key,
    pairing_proof,
    split_installation_code,
)

API = "/api/connector-link/v1"


class StubConnector:
    """Keeps its tokens in ``store`` (a dict), as a daemon keeps them in a file, so a restart can be played by a new stub with the same store."""

    def __init__(self, origin: str, store: dict | None = None):
        self.origin = origin
        self.store = store if store is not None else {}
        self.requests: list[dict] = []
        # Events FlexMeasures pushed unasked, such as device-approved.
        self.events: list[dict] = []
        self.pairing_codes_issued = 0
        self.ws: Client | None = None
        self.closed = threading.Event()
        self.close_reason: str | None = None
        self.thread: threading.Thread | None = None

    def pair(self, code: str, origin: str | None = None) -> requests.Response:
        """Pair with the installation code; returns the finalize response, or raises when the server's proof is wrong."""
        origin = origin or self.origin
        lookup, secret = split_installation_code(code)
        key = installation_key(secret)
        challenge = secrets.token_bytes(32)
        answer = requests.post(
            self.origin + API + "/pairing/request",
            json={
                "installation": lookup,
                "client_challenge": base64.b64encode(challenge).decode(),
            },
            timeout=5,
        )
        answer.raise_for_status()
        body = answer.json()
        if base64.b64decode(body["server_response"]) != pairing_proof(
            key, "server", challenge, origin
        ):
            raise ValueError("The server does not know the installation code.")
        response = pairing_proof(
            key, "client", base64.b64decode(body["server_challenge"]), origin
        )
        result = requests.post(
            self.origin + API + "/pairing/finalize",
            json={
                "installation": lookup,
                "client_response": base64.b64encode(response).decode(),
                "connector": {"kind": "s2connect", "version": "stub"},
            },
            timeout=5,
        )
        if result.status_code == 200:
            self.store["access_token"] = result.json()["access_token"]
        return result

    def _post(self, path: str, token: str) -> requests.Response:
        return requests.post(
            self.origin + API + path,
            headers={"Authorization": f"Bearer {token}"},
            timeout=5,
        )

    def start_session(self, crash_after_confirm: bool = False) -> dict:
        """Renew the access token (persisting the pending one first), then confirm it; recovers a pending token left by a crash."""
        details = None
        pending = self.store.get("pending_token")
        if pending:
            confirmed = self._post("/session/confirm", pending)
            if confirmed.status_code == 200:
                details = confirmed.json()
            else:
                # It may have been confirmed already, before the crash: then it is the access token now.
                initiated = self._post("/session/initiate", pending)
                if initiated.status_code == 200:
                    self.store["access_token"] = pending
            self.store.pop("pending_token")
            if details is not None:
                self.store["access_token"] = pending
                return details
        initiated = self._post("/session/initiate", self.store["access_token"])
        initiated.raise_for_status()
        self.store["pending_token"] = initiated.json()["pending_token"]
        confirmed = self._post("/session/confirm", self.store["pending_token"])
        confirmed.raise_for_status()
        if crash_after_confirm:
            return confirmed.json()
        self.store["access_token"] = self.store.pop("pending_token")
        self.store["api_token"] = confirmed.json()["api_token"]
        return confirmed.json()

    def api(self, method: str, path: str, **kwargs) -> requests.Response:
        """Call the FlexMeasures API as the connector's user, with the API token of its session."""
        return requests.request(
            method,
            self.origin + path,
            headers={"Authorization": self.store["api_token"]},
            timeout=5,
            **kwargs,
        )

    def connect(self, details: dict | None = None) -> None:
        details = details or self.start_session()
        self.ws = Client.connect(
            details["channel_url"],
            headers={"Authorization": f"Bearer {details['connection_token']}"},
        )
        self.ws.send(json.dumps({"type": "status", "body": {"status": "ok"}}))
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self) -> None:
        try:
            while True:
                message = self.ws.receive()
                if message is None:
                    continue
                frame = json.loads(message)
                if frame["type"] == "close":
                    self.close_reason = frame.get("reason")
                    continue
                if frame["type"] == "event":
                    self.events.append(frame)
                    continue
                self.requests.append(frame)
                status, body = self.handle(
                    frame["method"], frame["path"], frame["body"]
                )
                self.ws.send(
                    json.dumps(
                        {
                            "type": "response",
                            "id": frame["id"],
                            "status": status,
                            "body": body,
                        }
                    )
                )
        except ConnectionClosed:
            pass
        finally:
            self.closed.set()

    def handle(self, method: str, path: str, body) -> tuple[int, object]:
        if (method, path) == ("GET", "/health"):
            return 200, {
                "status": "ok",
                "connector": "s2connect",
                "version": "stub",
                "endpoint_name": "Stub CEM",
                "node_id": "11111111-2222-3333-4444-555555555555",
                "fingerprint": "SHA256:AB:CD",
                "pairing_url": "https://cem.local:8443/pairing/",
                "deployment": "LAN",
                "devices_paired": 1,
                "devices_connected": 1,
            }
        if (method, path) == ("GET", "/devices"):
            return 200, [
                {
                    "node_id": "rm-stub-1",
                    "name": "Stub heat pump",
                    "asset_id": None,
                    "connected": True,
                    "control_type": "PEBC",
                }
            ]
        if (method, path) == ("POST", "/pairing-code"):
            self.pairing_codes_issued += 1
            return 201, {
                "code": f"flexmeasures-STUB{self.pairing_codes_issued}",
                "ttl": 300,
                "fingerprint": "SHA256:AB:CD",
                "pairing_url": "https://cem.local:8443/pairing/",
                "qr_svg": None,
            }
        if path in ("/pairing-attempts", "/pairing-candidates"):
            return 404, {"error": "not_found"}
        return 404, {"error": "not_found"}

    def stop(self) -> None:
        if self.ws is not None:
            try:
                self.ws.close()
            except ConnectionClosed:
                pass
        self.closed.wait(5)
