"""The connector link: where a connector daemon pairs with FlexMeasures by an installation code, and checks in.

Routes, under ``/api/connector-link/v1``:

- ``POST pairing/request``   ``{"installation": <lookup>, "client_challenge": <base64>}`` -> ``{"server_response", "server_challenge", "origin"}``
- ``POST pairing/finalize``  ``{"installation", "client_response": <base64>, "connector": {"kind", "version"}}`` -> ``{"access_token", "connector_id"}``
- ``POST session/initiate``  (bearer: the access token) -> ``{"pending_token"}``
- ``POST session/confirm``   (bearer: the pending token) -> ``{"connector_id", "reported_paths", "api_token", "api_token_max_age"}`` (the age in seconds)
- ``POST session/api-token`` (bearer: the access token) -> ``{"api_token", "api_token_max_age"}``
- ``POST check-in``          (bearer: the access token) ``{"reports", "answers"}`` -> ``{"requests", "next_check_in"}``, see ``flexmeasures.utils.connector_check_in``

See ``flexmeasures.data.services.connector_pairing`` for the exchange.
These routes take no session or API login, as the connector proves itself with the code, then with its tokens.
The API token is a regular FlexMeasures API token of the connector's user, which the connector sends in the ``Authorization`` header to the API,
such as to add assets for its devices.
"""

from __future__ import annotations

from flask import Blueprint, Flask, jsonify, request

from flexmeasures.data.services import connector_pairing
from flexmeasures.data.services.connector_pairing import PairingError
from flexmeasures.utils.connector_check_in import MAX_CHECK_IN_SIZE, check_in

connector_link = Blueprint("connector_link", __name__)

URL_PREFIX = "/api/connector-link/v1"


def _bearer() -> str | None:
    header = request.headers.get("Authorization", "")
    if not header.startswith("Bearer "):
        return None
    return header.removeprefix("Bearer ").strip() or None


@connector_link.errorhandler(PairingError)
def pairing_error(exc: PairingError):
    return jsonify(error=exc.code, message=exc.message), exc.status


def _body() -> dict:
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        raise PairingError(400, "bad_request", "Send a JSON object.")
    return body


@connector_link.route("/pairing/request", methods=["POST"])
def request_pairing():
    body = _body()
    return jsonify(
        connector_pairing.request_pairing(
            body.get("installation"), body.get("client_challenge")
        )
    )


@connector_link.route("/pairing/finalize", methods=["POST"])
def finalize_pairing():
    body = _body()
    connector = body.get("connector")
    return jsonify(
        connector_pairing.finalize_pairing(
            body.get("installation"),
            body.get("client_response"),
            connector if isinstance(connector, dict) else None,
        )
    )


@connector_link.route("/session/initiate", methods=["POST"])
def initiate_session():
    return jsonify(connector_pairing.initiate_session(_bearer()))


@connector_link.route("/session/confirm", methods=["POST"])
def confirm_session():
    return jsonify(connector_pairing.confirm_session(_bearer()))


@connector_link.route("/session/api-token", methods=["POST"])
def renew_api_token():
    return jsonify(connector_pairing.renew_api_token(_bearer()))


@connector_link.after_request
def do_not_store(response):
    """Tell browsers and proxies not to store what the link answers, as most answers carry a token."""
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    return response


@connector_link.route("/check-in", methods=["POST"])
def report_and_fetch_requests():
    registration = connector_pairing.authenticate(_bearer())
    # A body without a stated length is not read, so that it cannot grow past the limit.
    if request.content_length is None:
        raise PairingError(411, "length_required", "State the Content-Length.")
    if request.content_length > MAX_CHECK_IN_SIZE:
        raise PairingError(
            413, "too_large", f"A check-in has at most {MAX_CHECK_IN_SIZE} bytes."
        )
    return jsonify(check_in(registration.id, _body()))


def register_at(app: Flask):
    app.register_blueprint(connector_link, url_prefix=URL_PREFIX)
