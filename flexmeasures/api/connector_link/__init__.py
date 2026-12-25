"""The connector link: where a connector daemon pairs with FlexMeasures by an installation code, and dials in.

Routes, under ``/api/connector-link/v1``:

- ``POST pairing/request``   ``{"installation": <lookup>, "client_challenge": <base64>}`` -> ``{"server_response", "server_challenge", "origin"}``
- ``POST pairing/finalize``  ``{"installation", "client_response": <base64>, "connector": {"kind", "version"}}`` -> ``{"access_token", "connector_id"}``
- ``POST session/initiate``  (bearer: the access token) -> ``{"pending_token"}``
- ``POST session/confirm``   (bearer: the pending token) -> ``{"connection_token", "connector_id", "channel_url", "access_token_max_idle", "api_token", "api_token_max_age"}`` (both ages in seconds)
- ``POST session/api-token`` (bearer: the access token) -> ``{"api_token", "api_token_max_age"}``
- ``GET  channel``           a WebSocket (bearer: the connection token), see ``flexmeasures.utils.connector_channel``

See ``flexmeasures.data.services.connector_pairing`` for the exchange.
These routes take no session or API login, as the connector proves itself with the code, then with its tokens.
The API token is a regular FlexMeasures API token of the connector's user, which the connector sends in the ``Authorization`` header to the API,
such as to add assets for its devices.
"""

from __future__ import annotations

from flask import Blueprint, Flask, current_app, g, jsonify, request
from flask_sock import Sock
from sqlalchemy import select

from flexmeasures.data import db
from flexmeasures.data.models.connector_registrations import ConnectorRegistration
from flexmeasures.data.services import connector_pairing
from flexmeasures.data.services.connector_pairing import PairingError
from flexmeasures.utils.connector_channel import serve_channel

connector_link = Blueprint("connector_link", __name__)
sock = Sock()

URL_PREFIX = "/api/connector-link/v1"
CHANNEL_PATH = "/channel"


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
    result = connector_pairing.confirm_session(_bearer())
    origin = connector_pairing.link_origin()
    scheme, _, rest = origin.partition("://")
    ws_scheme = "wss" if scheme == "https" else "ws"
    result["channel_url"] = f"{ws_scheme}://{rest}{URL_PREFIX}{CHANNEL_PATH}"
    return jsonify(result)


@connector_link.route("/session/api-token", methods=["POST"])
def renew_api_token():
    return jsonify(connector_pairing.renew_api_token(_bearer()))


@connector_link.after_request
def do_not_store(response):
    """Tell browsers and proxies not to store what the link answers, as most answers carry a token."""
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    return response


@connector_link.before_request
def authenticate_channel():
    """Spend the connection token before the WebSocket handshake, so a connector without one gets a plain 401."""
    if request.endpoint != "connector_link.channel":
        return None
    try:
        registration = connector_pairing.open_channel(_bearer())
    except PairingError as exc:
        return pairing_error(exc)
    g.connector_registration_id = registration.id
    return None


@sock.route(CHANNEL_PATH, bp=connector_link)
def channel(ws):
    registration_id = g.connector_registration_id
    # End the transaction the token check left open, so that the channel holds no locks (which would block migrations, for one) for its whole life.
    db.session.rollback()

    def still_paired() -> bool:
        status = db.session.execute(
            select(ConnectorRegistration.status).filter_by(id=registration_id)
        ).scalar_one_or_none()
        # End the read-only transaction, so the next check sees a fresh state and no transaction stays open for the channel's life.
        db.session.rollback()
        return status == "paired"

    reason = serve_channel(ws, registration_id, still_paired)
    current_app.logger.info(f"Channel of connector {registration_id} closed: {reason}.")


def register_at(app: Flask):
    app.register_blueprint(connector_link, url_prefix=URL_PREFIX)
    sock.init_app(app)
