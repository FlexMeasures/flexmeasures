"""A stub connector which pairs with a running FlexMeasures over HTTP, checks in and answers admin requests."""

from __future__ import annotations

import base64
import secrets
import threading

import requests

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
        self.pairing_codes_issued = 0
        self.reported_paths: list[str] = []
        self.stopped = threading.Event()
        # The error with which FlexMeasures refused a check-in, which ends the thread.
        self.refusal: str | None = None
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
                "client-challenge": base64.b64encode(challenge).decode(),
            },
            timeout=5,
        )
        answer.raise_for_status()
        body = answer.json()
        if base64.b64decode(body["server-response"]) != pairing_proof(
            key, "server", challenge, origin
        ):
            raise ValueError("The server does not know the installation code.")
        response = pairing_proof(
            key, "client", base64.b64decode(body["server-challenge"]), origin
        )
        result = requests.post(
            self.origin + API + "/pairing/finalize",
            json={
                "installation": lookup,
                "client-response": base64.b64encode(response).decode(),
                "connector": {"kind": "s2connect", "version": "stub"},
            },
            timeout=5,
        )
        if result.status_code == 200:
            self.store["access_token"] = result.json()["access-token"]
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
        self.store["pending_token"] = initiated.json()["pending-token"]
        confirmed = self._post("/session/confirm", self.store["pending_token"])
        confirmed.raise_for_status()
        if crash_after_confirm:
            return confirmed.json()
        self.store["access_token"] = self.store.pop("pending_token")
        self.store["api_token"] = confirmed.json()["api-token"]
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

    def check_in(self, answers: list[dict] | None = None, **body) -> requests.Response:
        """Check in once, with the given answers, reporting what the server asked for (or else the given body)."""
        reports = {}
        for path in self.reported_paths:
            status, answer = self.handle("GET", path, None)
            reports[path] = {"status": status, "body": answer}
        return requests.post(
            self.origin + API + "/check-in",
            headers={"Authorization": f"Bearer {self.store['access_token']}"},
            json={"reports": reports, "answers": answers or [], **body},
            timeout=5,
        )

    def announce(self, *devices: dict) -> requests.Response:
        """Announce devices which the connector heard from."""
        return requests.post(
            self.origin + API + "/devices",
            headers={"Authorization": f"Bearer {self.store['access_token']}"},
            json={"devices": devices},
            timeout=5,
        )

    def devices(self) -> list[dict]:
        """The state of the devices which the connector announced."""
        response = requests.get(
            self.origin + API + "/devices",
            headers={"Authorization": f"Bearer {self.store['access_token']}"},
            timeout=5,
        )
        response.raise_for_status()
        return response.json()["devices"]

    def connect(self) -> None:
        """Start a session, check in, and keep checking in from a thread until stopped or refused."""
        self.reported_paths = self.start_session()["reported-paths"]
        response = self.check_in()
        response.raise_for_status()
        self.thread = threading.Thread(
            target=self._serve, args=(response.json(),), daemon=True
        )
        self.thread.start()

    def _serve(self, instructions: dict) -> None:
        while True:
            answers = []
            for request in instructions["requests"]:
                self.requests.append(request)
                status, body = self.handle(
                    request["method"], request["path"], request["body"]
                )
                answers.append({"id": request["id"], "status": status, "body": body})
            if not answers and self.stopped.wait(instructions["next-check-in"]):
                return
            response = self.check_in(answers)
            if response.status_code != 200:
                self.refusal = response.json()["error"]
                return
            instructions = response.json()

    def handle(self, method: str, path: str, body) -> tuple[int, object]:
        if (method, path) == ("GET", "/health"):
            return 200, {
                "status": "ok",
                "connector": "s2connect",
                "version": "stub",
                "endpoint-name": "Stub CEM",
                "node-id": "11111111-2222-3333-4444-555555555555",
                "fingerprint": "SHA256:AB:CD",
                "pairing-url": "https://cem.local:8443/pairing/",
                "deployment": "LAN",
                "devices-paired": 1,
                "devices-connected": 1,
            }
        if (method, path) == ("GET", "/devices"):
            return 200, [
                {
                    "node-id": "rm-stub-1",
                    "name": "Stub heat pump",
                    "asset-id": None,
                    "connected": True,
                    "control-type": "PEBC",
                }
            ]
        if (method, path) == ("POST", "/pairing-code"):
            self.pairing_codes_issued += 1
            return 201, {
                "code": f"flexmeasures-STUB{self.pairing_codes_issued}",
                "ttl": 300,
                "fingerprint": "SHA256:AB:CD",
                "pairing-url": "https://cem.local:8443/pairing/",
                "qr-svg": None,
            }
        if path in ("/pairing-attempts", "/pairing-candidates"):
            return 404, {"error": "not_found"}
        return 404, {"error": "not_found"}

    def stop(self) -> None:
        self.stopped.set()
        if self.thread is not None:
            self.thread.join(5)
