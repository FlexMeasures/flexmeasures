"""
Client for the admin API which a connector daemon exposes.

A connector daemon (an S2 Connect CEM, an OCPP central system, ...) runs as its own process,
and FlexMeasures manages it through a small HTTP API the daemon exposes:
health, the paired devices, pairing codes, unpairing and recent pairing attempts.
Field names are in kebab-case there, such as ``node-id``; ``ConnectorAdminClient`` returns them with underscores.
FlexMeasures calls this API server-side, so the daemon's admin token never reaches a browser.

The daemons are configured in ``FLEXMEASURES_CONNECTORS``, a list of dicts::

    FLEXMEASURES_CONNECTORS = [
        {"name": "S2 Connect lab", "admin_url": "https://cem.local:8443/admin", "token": "...", "verify_tls": False},
    ]

``name`` is the display name and the source of the URL slug (lowercase, dashes), ``admin_url`` must use https,
or http when it points at the loopback interface, ``token`` is optional and ``verify_tls`` defaults to True.
``allow_http`` (default False) is an explicit opt-in to plain http for a daemon on a trusted network other than loopback,
at the risk that the admin token travels unencrypted; FlexMeasures logs a warning at startup for each connector using it.
"""

from __future__ import annotations

import base64

from dataclasses import dataclass
import logging
import os
from datetime import datetime, timezone
import re
import ssl
from typing import Any
from urllib.parse import quote, urlsplit

from flask import Flask, current_app
import isodate
import requests
from requests.adapters import HTTPAdapter

#: Seconds to wait for a connection and for a response, respectively. Pages wait for these in the request, so they are short.
DEFAULT_TIMEOUT: tuple[float, float] = (3.05, 10)

LOOPBACK_HOSTS = ("localhost", "127.0.0.1", "::1")

ALLOWED_CONFIG_KEYS = {
    "name",
    "admin_url",
    "token",
    "verify_tls",
    "allow_http",
    "tls_fingerprint",
    "ca_bundle",
    "asset",
}

logger = logging.getLogger(__name__)

# Timestamp fields per route (by their Python names), which are parsed into timezone-aware datetimes.
TIMESTAMP_FIELDS = {
    "health": ("started_at",),
    "devices": ("paired_at", "last_seen"),
    "pairing-code": ("expires_at",),
    "pairing-attempts": ("at",),
}


class ConnectorUnavailable(Exception):
    """The connector daemon could not be reached, refused the request or answered in a way the UI cannot work with.

    The UI shows the message and renders the page without the daemon's facts, rather than failing.
    ``details`` keeps the whole text of the underlying transport error, when the message only gives its reason in brief,
    for the page to show on demand.
    """

    def __init__(
        self,
        connector: str,
        message: str,
        status_code: int | None = None,
        details: str | None = None,
    ):
        self.connector = connector
        self.message = message
        self.status_code = status_code
        self.details = details
        super().__init__(f"{connector}: {message}")


class ConnectorRateLimited(ConnectorUnavailable):
    """The daemon refused to hand out another pairing code so soon after the last one."""

    def __init__(self, connector: str, retry_after: int):
        self.retry_after = retry_after
        super().__init__(
            connector,
            f"A pairing code was requested too soon after the last one, try again in {retry_after} seconds.",
            status_code=429,
        )


class ConnectorInvalidPairingCode(ConnectorUnavailable):
    """The daemon refused the pairing code typed for a waiting device."""

    def __init__(self, connector: str, node_id: str):
        self.node_id = node_id
        super().__init__(
            connector,
            "The connector refused this pairing code; check the code shown on or printed with the device.",
            status_code=400,
        )


class ConnectorDeviceNotFound(ConnectorUnavailable):
    """The daemon knows no device by the given node id, which may already have been unpaired."""

    def __init__(self, connector: str, node_id: str):
        self.node_id = node_id
        super().__init__(
            connector, f"The connector knows no device {node_id}.", status_code=404
        )


@dataclass(frozen=True)
class ConnectorConfig:
    """One entry of ``FLEXMEASURES_CONNECTORS``, validated and with its slug derived, or a connector which paired with FlexMeasures and checks in."""

    name: str
    slug: str
    admin_url: str
    token: str | None = None
    verify_tls: bool = True
    allow_http: bool = False
    #: The SHA-256 fingerprint of the daemon's certificate, as lowercase hex without colons; when set, FlexMeasures trusts that certificate only.
    tls_fingerprint: str | None = None
    #: A CA bundle (a PEM file or a directory) to verify the daemon's certificate against, instead of the system's.
    ca_bundle: str | None = None
    #: The ID of the asset whose devices this connector pairs, on whose Connectors page it shows; None for a connector on the server-wide page only.
    asset_id: int | None = None
    #: Set for a connector which paired with FlexMeasures and checks in, see ``flexmeasures.utils.connector_check_in``; its admin requests travel with its check-ins.
    registration_id: int | None = None

    @property
    def requests_verify(self) -> bool | str:
        """What to pass as ``verify`` to requests: a pinned certificate is checked by its fingerprint instead of against a CA."""
        if self.tls_fingerprint:
            return False
        if self.ca_bundle:
            return self.ca_bundle
        return self.verify_tls


def slugify(name: str) -> str:
    """Derive the URL slug of a connector from its name: lowercase, with runs of anything but letters and digits as one dash.

    >>> slugify("S2 Connect lab")
    's2-connect-lab'
    >>> slugify("  OCPP (test) ")
    'ocpp-test'
    """
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


def normalize_connectors(raw: Any) -> list[ConnectorConfig]:
    """Validate the ``FLEXMEASURES_CONNECTORS`` setting and return one ``ConnectorConfig`` per entry.

    :param raw:         The setting as configured: a list of dicts.
    :raises ValueError: When the setting is not a list of dicts, an entry misses or misspells a key,
                        a name or its slug is not unique, or an admin URL is neither https nor http on the loopback interface (nor http with ``allow_http`` set).
    """
    if raw is None:
        return []
    if not isinstance(raw, (list, tuple)):
        raise ValueError("FLEXMEASURES_CONNECTORS must be a list of dicts.")
    connectors: list[ConnectorConfig] = []
    names: set[str] = set()
    slugs: set[str] = set()
    for position, entry in enumerate(raw):
        where = f"FLEXMEASURES_CONNECTORS[{position}]"
        if not isinstance(entry, dict):
            raise ValueError(f"{where} must be a dict.")
        unknown = set(entry) - ALLOWED_CONFIG_KEYS
        if unknown:
            raise ValueError(
                f"{where} has unknown keys {sorted(unknown)}; allowed are {sorted(ALLOWED_CONFIG_KEYS)}."
            )
        name = entry.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f"{where} needs a non-empty 'name'.")
        name = name.strip()
        slug = slugify(name)
        if not slug:
            raise ValueError(
                f"{where}: the name {name!r} has no letters or digits to make a URL slug from."
            )
        if name in names or slug in slugs:
            raise ValueError(
                f"{where}: the name {name!r} (slug {slug!r}) is used by another connector; names must be unique."
            )
        allow_http = entry.get("allow_http", False)
        if not isinstance(allow_http, bool):
            raise ValueError(f"{where}: 'allow_http' must be a boolean.")
        admin_url = _validate_admin_url(entry.get("admin_url"), where, allow_http)
        token = entry.get("token")
        if token is not None and (not isinstance(token, str) or not token):
            raise ValueError(f"{where}: 'token' must be a non-empty string, or absent.")
        verify_tls = entry.get("verify_tls", True)
        if not isinstance(verify_tls, bool):
            raise ValueError(f"{where}: 'verify_tls' must be a boolean.")
        tls_fingerprint, ca_bundle = _validate_tls_settings(
            entry, where, admin_url, verify_tls
        )
        asset_id = entry.get("asset")
        if asset_id is not None and (
            isinstance(asset_id, bool) or not isinstance(asset_id, int) or asset_id < 1
        ):
            raise ValueError(
                f"{where}: 'asset' must be the ID of an asset, as a positive integer, or absent."
            )
        names.add(name)
        slugs.add(slug)
        connectors.append(
            ConnectorConfig(
                name=name,
                slug=slug,
                admin_url=admin_url,
                token=token,
                verify_tls=verify_tls,
                allow_http=allow_http,
                tls_fingerprint=tls_fingerprint,
                ca_bundle=ca_bundle,
                asset_id=asset_id,
            )
        )
    return connectors


def _validate_tls_settings(
    entry: dict, where: str, admin_url: str, verify_tls: bool
) -> tuple[str | None, str | None]:
    """Validate an entry's ``tls_fingerprint`` and ``ca_bundle``, and return the fingerprint as lowercase hex and the bundle path."""
    tls_fingerprint = _normalize_fingerprint(entry.get("tls_fingerprint"), where)
    ca_bundle = entry.get("ca_bundle")
    if ca_bundle is not None:
        if not isinstance(ca_bundle, str) or not os.path.exists(ca_bundle):
            raise ValueError(
                f"{where}: 'ca_bundle' must be the path of an existing PEM file or directory."
            )
    if tls_fingerprint and ca_bundle:
        raise ValueError(
            f"{where}: set 'tls_fingerprint' or 'ca_bundle', not both; a pinned certificate needs no CA."
        )
    if (tls_fingerprint or ca_bundle) and urlsplit(admin_url).scheme != "https":
        raise ValueError(
            f"{where}: 'tls_fingerprint' and 'ca_bundle' need an https 'admin_url'."
        )
    if (tls_fingerprint or ca_bundle) and not verify_tls:
        raise ValueError(
            f"{where}: 'verify_tls': False switches off the check which 'tls_fingerprint' or 'ca_bundle' configures; leave it out."
        )
    return tls_fingerprint, ca_bundle


def _normalize_fingerprint(value: Any, where: str) -> str | None:
    """Accept a SHA-256 certificate fingerprint as the daemon shows it (``SHA256:AB:CD:...``), or as plain hex, and return it as lowercase hex.

    >>> _normalize_fingerprint("SHA256:" + ":".join(["AB"] * 32), "here")[:8]
    'abababab'
    """
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{where}: 'tls_fingerprint' must be a string.")
    digits = re.sub(r"^sha-?256:", "", value.strip(), flags=re.IGNORECASE)
    digits = digits.replace(":", "").lower()
    if not re.fullmatch(r"[0-9a-f]{64}", digits):
        raise ValueError(
            f"{where}: 'tls_fingerprint' must be the SHA-256 fingerprint of the daemon's certificate, such as 'SHA256:AB:CD:...' (32 bytes in hex)."
        )
    return digits


def _validate_admin_url(admin_url: Any, where: str, allow_http: bool = False) -> str:
    """Accept an https URL, or an http URL on the loopback interface (or anywhere, if ``allow_http``), and return it without a trailing slash."""
    if not isinstance(admin_url, str) or not admin_url.strip():
        raise ValueError(f"{where} needs an 'admin_url'.")
    admin_url = admin_url.strip()
    parts = urlsplit(admin_url)
    if not parts.hostname:
        raise ValueError(f"{where}: 'admin_url' {admin_url!r} has no host.")
    if parts.query or parts.fragment:
        raise ValueError(
            f"{where}: 'admin_url' {admin_url!r} must not carry a query string or fragment."
        )
    if parts.scheme == "https":
        pass
    elif parts.scheme == "http" and parts.hostname in LOOPBACK_HOSTS:
        pass
    elif parts.scheme == "http" and allow_http:
        pass
    else:
        raise ValueError(
            f"{where}: 'admin_url' {admin_url!r} must use https, or http on the loopback interface only, as the admin token travels with every request;"
            " set 'allow_http': True on this connector to use http on a trusted network anyway."
        )
    return admin_url.rstrip("/")


def validate_connectors(app: Flask) -> None:
    """Check the app's ``FLEXMEASURES_CONNECTORS`` setting, raising ``ValueError`` on the first problem."""
    connectors = normalize_connectors(app.config.get("FLEXMEASURES_CONNECTORS"))
    for connector in connectors:
        if connector.allow_http and urlsplit(connector.admin_url).scheme == "http":
            if urlsplit(connector.admin_url).hostname in LOOPBACK_HOSTS:
                continue
            logger.warning(
                f"Connector {connector.name!r} is configured with allow_http: its admin token travels unencrypted to {connector.admin_url}."
                " Only use this on a trusted network."
            )
        elif not connector.verify_tls:
            logger.warning(
                f"Connector {connector.name!r} is configured with verify_tls: False, so anyone between FlexMeasures and {connector.admin_url} can read its admin token."
                " Pin the daemon's certificate with 'tls_fingerprint' instead."
            )


def configured_connectors() -> list[ConnectorConfig]:
    """The connectors configured on the current app, in configuration order."""
    return normalize_connectors(current_app.config.get("FLEXMEASURES_CONNECTORS"))


def get_connector(slug: str) -> ConnectorConfig | None:
    """The configured connector with this slug, or None."""
    for connector in configured_connectors():
        if connector.slug == slug:
            return connector
    return None


def connectors_of_asset(asset_id: int) -> list[ConnectorConfig]:
    """The configured connectors which pair the devices of this asset, in configuration order."""
    return [
        connector
        for connector in configured_connectors()
        if connector.asset_id == asset_id
    ]


def parse_timestamp(value: Any) -> datetime | None:
    """Parse an RFC 3339 timestamp into a timezone-aware datetime, taking a missing offset as UTC; None when it cannot be parsed, or stands for "never"."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = isodate.parse_datetime(value)
    except (isodate.ISO8601Error, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    if not 1 < parsed.year < 9999:
        # Some daemons write 0001-01-01 for "never"; at either end, there is no room left to convert to another timezone.
        return None
    return parsed


_SVG_START = re.compile(r"^\s*(<\?xml[^>]*>\s*)?<svg[\s/>]", re.IGNORECASE)

#: The largest QR code SVG FlexMeasures passes on to the page; a QR code needs a few kilobytes at most.
MAX_QR_SVG_BYTES = 64 * 1024


def qr_svg_data_uri(value: Any) -> str | None:
    """Turn the daemon's QR code SVG into a ``data:`` URI, for the page to show as an ``<img>``.

    The daemon's markup never becomes part of the page:
    an SVG shown as an image runs no scripts, handlers or links and loads nothing else,
    so the page needs no trust in the daemon's markup, rather than a filter which tries to recognise every dangerous construct.

    :param value: The ``qr-svg`` field of the daemon's answer.
    :returns:     A base64 ``data:image/svg+xml`` URI, or None when the value is no SVG document or is too large.
    """
    if not isinstance(value, str) or not _SVG_START.match(value):
        return None
    encoded = value.encode("utf-8")
    if len(encoded) > MAX_QR_SVG_BYTES:
        return None
    return "data:image/svg+xml;base64," + base64.b64encode(encoded).decode("ascii")


def _reason(exc: requests.exceptions.RequestException) -> str:
    """The innermost reason of a transport error, such as "Connection refused", rather than urllib3's whole retry message; the whole message otherwise."""
    reason: BaseException | None = exc
    while reason is not None:
        if isinstance(reason, ssl.SSLError) and reason.reason:
            return str(reason.reason).replace("_", " ").lower()
        if isinstance(reason, OSError) and reason.strerror:
            return reason.strerror
        if isinstance(getattr(reason, "reason", None), BaseException):
            reason = getattr(reason, "reason")  # urllib3's MaxRetryError
        elif reason.args and isinstance(reason.args[0], BaseException):
            reason = reason.args[0]
        else:
            reason = reason.__cause__ or reason.__context__
    return str(exc)


def _python_names(data: Any) -> Any:
    """Spell the fields of a daemon's answer (an object, or a list of them) as Python and the templates do, such as ``node_id`` for ``node-id``.

    A field which a daemon spells with an underscore is not part of the contract, so it is left out.

    >>> _python_names([{"node-id": "a", "asset_id": 1}])
    [{'node_id': 'a'}]
    """
    if isinstance(data, list):
        return [
            _python_names(item) if isinstance(item, dict) else item for item in data
        ]
    if not isinstance(data, dict):
        return data
    return {
        name.replace("-", "_"): value for name, value in data.items() if "_" not in name
    }


def _has_node_id(device: Any) -> bool:
    """Whether a daemon's entry for a device names the device, without which the pages can neither show nor act on it."""
    return (
        isinstance(device, dict)
        and isinstance(device.get("node_id"), str)
        and bool(device["node_id"])
    )


class FingerprintPinningAdapter(HTTPAdapter):
    """A transport adapter which accepts the one certificate whose SHA-256 fingerprint is given, and no other.

    urllib3 compares the fingerprint of the certificate the server presents, after the TLS handshake and before any request is sent,
    so a self-signed daemon certificate can be trusted without switching verification off.
    """

    def __init__(self, fingerprint: str, **kwargs: Any):
        self.fingerprint = fingerprint
        super().__init__(**kwargs)

    def init_poolmanager(self, *args: Any, **kwargs: Any) -> None:
        kwargs["assert_fingerprint"] = self.fingerprint
        super().init_poolmanager(*args, **kwargs)


class ConnectorAdminClient:
    """Talk to one connector daemon's admin API.

    Every method raises ``ConnectorUnavailable`` (or one of its subclasses) when the daemon cannot be used,
    so a caller has one exception to catch.
    """

    def __init__(
        self,
        config: ConnectorConfig,
        timeout: tuple[float, float] = DEFAULT_TIMEOUT,
        session: requests.Session | None = None,
    ):
        self.config = config
        self.timeout = timeout
        self.session = session or requests.Session()
        if config.tls_fingerprint:
            parts = urlsplit(config.admin_url)
            self.session.mount(
                f"{parts.scheme}://{parts.netloc}/",
                FingerprintPinningAdapter(config.tls_fingerprint),
            )

    @property
    def name(self) -> str:
        return self.config.name

    def health(self) -> dict:
        """``GET /health``: the daemon's status and facts, with ``started-at`` parsed, as ``started_at``."""
        data = self._json(self._request("GET", "/health", expected=(200,)))
        if not isinstance(data, dict):
            raise ConnectorUnavailable(
                self.name, "The health response is not a JSON object."
            )
        return self._with_timestamps(data, TIMESTAMP_FIELDS["health"])

    def devices(self) -> list[dict]:
        """``GET /devices``: the paired devices, with ``paired-at`` and ``last-seen`` parsed, as ``paired_at`` and ``last_seen``."""
        data = self._json(self._request("GET", "/devices", expected=(200,)))
        if not isinstance(data, list):
            raise ConnectorUnavailable(self.name, "The devices response is not a list.")
        return [
            self._with_timestamps(device, TIMESTAMP_FIELDS["devices"])
            for device in data
            if _has_node_id(device)
        ]

    def create_pairing_code(self) -> dict:
        """``POST /pairing-code``: a fresh pairing code, with ``expires-at`` parsed, as ``expires_at``, and ``qr-svg`` turned into an image URI, ``qr_src``.

        :raises ConnectorRateLimited: When codes are requested faster than the daemon allows.
        """
        response = self._request("POST", "/pairing-code", expected=(200, 201, 429))
        if response.status_code == 429:
            retry_after = self._json_or_none(response).get("retry_after", 5)
            try:
                retry_after = int(retry_after)
            except (TypeError, ValueError, OverflowError):
                retry_after = 5
            raise ConnectorRateLimited(self.name, retry_after)
        data = self._json(response)
        if not isinstance(data, dict) or not data.get("code"):
            raise ConnectorUnavailable(
                self.name, "The pairing-code response carries no code."
            )
        data = self._with_timestamps(data, TIMESTAMP_FIELDS["pairing-code"])
        data["qr_src"] = qr_svg_data_uri(data.pop("qr_svg", None))
        return data

    def unpair(self, node_id: str) -> None:
        """``DELETE /devices/{node_id}``: unpair the device, keeping its FlexMeasures asset.

        :raises ConnectorDeviceNotFound: When the daemon knows no such device.
        """
        response = self._request(
            "DELETE",
            f"/devices/{quote(node_id, safe='')}",
            expected=(200, 202, 204, 404),
        )
        if response.status_code == 404:
            raise ConnectorDeviceNotFound(self.name, node_id)

    def pairing_attempts(self) -> list[dict]:
        """``GET /pairing-attempts``: recent attempts with ``at`` parsed; an empty list when the daemon does not keep them (404)."""
        response = self._request("GET", "/pairing-attempts", expected=(200, 404))
        if response.status_code == 404:
            return []
        data = self._json(response)
        if not isinstance(data, list):
            raise ConnectorUnavailable(
                self.name, "The pairing-attempts response is not a list."
            )
        return [
            self._with_timestamps(attempt, TIMESTAMP_FIELDS["pairing-attempts"])
            for attempt in data
            if isinstance(attempt, dict)
        ]

    def pairing_candidates(self) -> list[dict] | None:
        """``GET /pairing-candidates``: the devices waiting to pair (S2 Connect long polling), or None when the daemon predates this route (404)."""
        response = self._request("GET", "/pairing-candidates", expected=(200, 404))
        if response.status_code == 404:
            return None
        data = self._json(response)
        if not isinstance(data, list):
            raise ConnectorUnavailable(
                self.name, "The pairing-candidates response is not a list."
            )
        return [candidate for candidate in data if _has_node_id(candidate)]

    def pair_candidate(self, node_id: str, pairing_code: str) -> None:
        """``POST /pairing-candidates/{node_id}/pair``: pair a waiting device with the code it shows.

        :raises ConnectorInvalidPairingCode: When the daemon refuses the code (400).
        :raises ConnectorDeviceNotFound:     When the device is no longer waiting (404).
        """
        response = self._request(
            "POST",
            f"/pairing-candidates/{quote(node_id, safe='')}/pair",
            expected=(200, 202, 400, 404),
            json={"pairing-code": pairing_code},
        )
        if response.status_code == 400:
            raise ConnectorInvalidPairingCode(self.name, node_id)
        if response.status_code == 404:
            raise ConnectorDeviceNotFound(self.name, node_id)

    def prepare_candidate(self, node_id: str) -> None:
        """``POST /pairing-candidates/{node_id}/prepare``: ask the device to show its pairing code, for the admin to type in with ``pair_candidate``.

        The daemon passes the request on to the device on its next poll (S2 Connect ``preparePairing``).

        :raises ConnectorDeviceNotFound: When the device is no longer waiting (404).
        """
        response = self._request(
            "POST",
            f"/pairing-candidates/{quote(node_id, safe='')}/prepare",
            expected=(200, 202, 404),
        )
        if response.status_code == 404:
            raise ConnectorDeviceNotFound(self.name, node_id)

    def cancel_prepare(self, node_id: str) -> None:
        """``DELETE /pairing-candidates/{node_id}/prepare``: withdraw the request for a pairing code (S2 Connect ``cancelPreparePairing``).

        A device of kind ``"prepare"`` asked the daemon for its code (``pairing-code``), to be accepted on the device; this withdraws that code.

        :raises ConnectorDeviceNotFound: When the device is no longer waiting (404).
        """
        response = self._request(
            "DELETE",
            f"/pairing-candidates/{quote(node_id, safe='')}/prepare",
            expected=(200, 202, 204, 404),
        )
        if response.status_code == 404:
            raise ConnectorDeviceNotFound(self.name, node_id)

    def _request(
        self,
        method: str,
        path: str,
        expected: tuple[int, ...],
        json: dict | None = None,
    ) -> Any:
        """Send one request, mapping transport errors and unexpected statuses to ``ConnectorUnavailable``."""
        response = self._send(method, path, json=json)
        return self._check(response, method, path, expected)

    def _send(self, method: str, path: str, json: dict | None = None) -> Any:
        """Send one request over HTTP, mapping transport errors to ``ConnectorUnavailable``.

        A subclass may carry the request differently, as long as it returns something shaped like a ``requests.Response``.
        """
        headers = {"Accept": "application/json"}
        if self.config.token:
            headers["Authorization"] = f"Bearer {self.config.token}"
        try:
            response = self.session.request(
                method,
                self.config.admin_url + path,
                headers=headers,
                json=json,
                timeout=self.timeout,
                verify=self.config.requests_verify,
                # A redirect to another host or port would leave the pinned certificate behind (the pinning adapter is mounted for the daemon's own address only),
                # so a daemon's answer is taken as it comes, and a redirect shows as an unexpected status.
                allow_redirects=False,
            )
        except requests.exceptions.SSLError as exc:
            # The message gives the reason in brief, so the whole text is logged, and kept on the exception, for a TLS failure that needs it.
            logger.warning("%s: %s", self.config.admin_url, exc)
            if "Fingerprints did not match" in str(exc):
                message = (
                    f"The TLS connection to {self.config.admin_url} was refused: the daemon's certificate does not match its 'tls_fingerprint'."
                    " If the daemon got a new certificate, read its fingerprint on the daemon itself and update FLEXMEASURES_CONNECTORS."
                )
            else:
                message = f"The TLS connection to {self.config.admin_url} failed: {_reason(exc)}"
            raise ConnectorUnavailable(self.name, message, details=str(exc)) from exc
        except requests.exceptions.Timeout as exc:
            raise ConnectorUnavailable(
                self.name, f"No answer from {self.config.admin_url} in time."
            ) from exc
        except requests.exceptions.RequestException as exc:
            logger.warning("%s: %s", self.config.admin_url, exc)
            raise ConnectorUnavailable(
                self.name,
                f"Could not reach {self.config.admin_url}: {_reason(exc)}",
                details=str(exc),
            ) from exc
        return response

    def _check(
        self, response: Any, method: str, path: str, expected: tuple[int, ...]
    ) -> Any:
        """Pass on a response with an expected status, and explain any other as ``ConnectorUnavailable``."""
        if response.status_code in expected:
            return response
        if response.status_code == 401:
            raise ConnectorUnavailable(
                self.name,
                "The connector refused the admin token; check the 'token' in FLEXMEASURES_CONNECTORS.",
                status_code=401,
            )
        if response.status_code == 403:
            raise ConnectorUnavailable(
                self.name,
                "The connector allows admin requests from the loopback interface only, as it has no admin token configured.",
                status_code=403,
            )
        detail = self._json_or_none(response).get("error") or response.reason
        raise ConnectorUnavailable(
            self.name,
            f"{method} {path} answered {response.status_code} ({detail}).",
            status_code=response.status_code,
        )

    def _json(self, response: Any) -> Any:
        try:
            return _python_names(response.json())
        except ValueError as exc:
            raise ConnectorUnavailable(
                self.name, f"{response.url} did not answer with JSON."
            ) from exc

    @staticmethod
    def _json_or_none(response: Any) -> dict:
        try:
            data = _python_names(response.json())
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}

    @staticmethod
    def _with_timestamps(data: dict, fields: tuple[str, ...]) -> dict:
        parsed = dict(data)
        for field_name in fields:
            if field_name in parsed:
                parsed[field_name] = parse_timestamp(parsed[field_name])
        return parsed
