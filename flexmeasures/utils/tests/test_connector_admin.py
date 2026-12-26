import base64
import http.server
import ipaddress
import json
import os
import re
import ssl
import threading
import warnings
from datetime import datetime, timedelta, timezone

import pytest
import requests

from flexmeasures.tests.fake_connector_admin import SAMPLE_QR_SVG
from flexmeasures.utils.connector_admin import (
    ConnectorAdminClient,
    ConnectorConfig,
    ConnectorDeviceNotFound,
    ConnectorRateLimited,
    ConnectorUnavailable,
    normalize_connectors,
    validate_connectors,
    parse_timestamp,
    qr_svg_data_uri,
    slugify,
)


def make_config(fake, **overrides) -> ConnectorConfig:
    settings = dict(
        name="S2 Connect lab",
        slug="s2-connect-lab",
        admin_url=fake.base_url,
        token=fake.token,
        verify_tls=False,
    )
    settings.update(overrides)
    return ConnectorConfig(**settings)


# --- configuration -------------------------------------------------------------------------------------------------


def test_normalize_connectors_fills_defaults_and_derives_slugs():
    connectors = normalize_connectors(
        [
            {"name": " S2 Connect lab ", "admin_url": "https://cem.local:8443/admin/"},
            {
                "name": "OCPP (test)",
                "admin_url": "http://127.0.0.1:9100/admin",
                "token": "t",
                "verify_tls": False,
            },
        ]
    )
    assert [c.slug for c in connectors] == ["s2-connect-lab", "ocpp-test"]
    assert connectors[0].name == "S2 Connect lab"
    assert connectors[0].admin_url == "https://cem.local:8443/admin"
    assert connectors[0].token is None
    assert connectors[0].verify_tls is True
    assert connectors[1].token == "t"
    assert connectors[1].verify_tls is False
    assert normalize_connectors(None) == []
    assert normalize_connectors([]) == []


@pytest.mark.parametrize(
    "raw, problem",
    [
        ({"name": "x", "admin_url": "https://a/admin"}, "must be a list"),
        (["x"], "must be a dict"),
        ([{"admin_url": "https://a/admin"}], "non-empty 'name'"),
        ([{"name": "x"}], "needs an 'admin_url'"),
        ([{"name": "x", "admin_url": "http://cem.local/admin"}], "must use https"),
        ([{"name": "x", "admin_url": "ftp://cem.local/admin"}], "must use https"),
        ([{"name": "x", "admin_url": "https:///admin"}], "has no host"),
        (
            [{"name": "x", "admin_url": "https://cem.local/admin?x=1"}],
            "query string",
        ),
        (
            [
                {"name": "Lab", "admin_url": "https://a/admin"},
                {"name": "lab", "admin_url": "https://b/admin"},
            ],
            "must be unique",
        ),
        ([{"name": "x", "admin_url": "https://a/admin", "token": ""}], "'token'"),
        (
            [{"name": "x", "admin_url": "https://a/admin", "verify_tls": "no"}],
            "'verify_tls'",
        ),
        (
            [{"name": "x", "admin_url": "https://a/admin", "verify-tls": False}],
            "unknown keys",
        ),
        ([{"name": "***", "admin_url": "https://a/admin"}], "URL slug"),
    ],
)
def test_normalize_connectors_refuses_bad_settings(raw, problem):
    with pytest.raises(ValueError, match=problem):
        normalize_connectors(raw)


@pytest.mark.parametrize(
    "admin_url",
    ["http://localhost:8443/admin", "http://127.0.0.1/admin", "http://[::1]:9/admin"],
)
def test_plain_http_is_allowed_on_loopback_only(admin_url):
    assert normalize_connectors([{"name": "x", "admin_url": admin_url}])[
        0
    ].admin_url == admin_url.rstrip("/")


def test_plain_http_elsewhere_needs_an_explicit_opt_in():
    entry = {"name": "x", "admin_url": "http://10.0.0.5:8080/admin"}
    with pytest.raises(ValueError, match="allow_http"):
        normalize_connectors([entry])
    with pytest.raises(ValueError, match="must be a boolean"):
        normalize_connectors([{**entry, "allow_http": "yes"}])
    connector = normalize_connectors([{**entry, "allow_http": True}])[0]
    assert connector.admin_url == "http://10.0.0.5:8080/admin"
    assert connector.allow_http is True
    # The flag is off by default.
    assert (
        normalize_connectors([{"name": "x", "admin_url": "https://a/admin"}])[
            0
        ].allow_http
        is False
    )


def test_allow_http_does_not_weaken_other_schemes():
    with pytest.raises(ValueError, match="must use https"):
        normalize_connectors(
            [{"name": "x", "admin_url": "ftp://a/admin", "allow_http": True}]
        )


def test_startup_warns_about_allow_http_off_loopback(app, mocker):
    warning = mocker.patch("flexmeasures.utils.connector_admin.logger.warning")

    def warned(entries) -> bool:
        warning.reset_mock()
        app.config["FLEXMEASURES_CONNECTORS"] = entries
        validate_connectors(app)
        return warning.called

    try:
        assert warned(
            [{"name": "x", "admin_url": "http://10.0.0.5/admin", "allow_http": True}]
        )
        assert "allow_http" in warning.call_args[0][0]
        assert not warned(
            [{"name": "x", "admin_url": "http://localhost/admin", "allow_http": True}]
        )
        assert not warned([{"name": "x", "admin_url": "https://a/admin"}])
    finally:
        app.config["FLEXMEASURES_CONNECTORS"] = []


def test_a_connector_can_name_the_asset_whose_devices_it_pairs():
    entry = {"name": "x", "admin_url": "https://a/admin"}
    assert normalize_connectors([entry])[0].asset_id is None
    assert normalize_connectors([{**entry, "asset": 42}])[0].asset_id == 42


@pytest.mark.parametrize("asset", ["42", 0, -1, True, 4.2, {"asset": 42}])
def test_the_asset_of_a_connector_must_be_an_id(asset):
    with pytest.raises(ValueError, match="'asset' must be the ID of an asset"):
        normalize_connectors(
            [{"name": "x", "admin_url": "https://a/admin", "asset": asset}]
        )


def test_slugify():
    assert slugify("S2 Connect lab") == "s2-connect-lab"
    assert slugify("--Ocpp__2.0.1--") == "ocpp-2-0-1"


def test_parse_timestamp():
    assert parse_timestamp("2026-10-17T08:00:00Z") == datetime(
        2026, 10, 17, 8, tzinfo=timezone.utc
    )
    assert parse_timestamp("2026-10-17T10:00:00+02:00") == datetime(
        2026, 10, 17, 8, tzinfo=timezone.utc
    )
    # A missing offset is read as UTC rather than as a naive datetime.
    assert parse_timestamp("2026-10-17T08:00:00").tzinfo is timezone.utc
    assert parse_timestamp("yesterday") is None
    assert parse_timestamp(None) is None
    # What some daemons write for "never", and what no page can show in another timezone
    assert parse_timestamp("0001-01-01T00:00:00Z") is None
    assert parse_timestamp("9999-12-31T23:59:59Z") is None


def test_qr_svg_becomes_an_image_uri_and_never_markup():
    uri = qr_svg_data_uri(SAMPLE_QR_SVG)
    assert uri.startswith("data:image/svg+xml;base64,")
    assert base64.b64decode(uri.split(",", 1)[1]).decode() == SAMPLE_QR_SVG
    assert qr_svg_data_uri('<?xml version="1.0"?><svg/>').startswith(
        "data:image/svg+xml;base64,"
    )
    assert qr_svg_data_uri(None) is None
    assert qr_svg_data_uri("<div>not svg</div>") is None
    assert qr_svg_data_uri("<svg>" + "x" * 70_000 + "</svg>") is None
    # Whatever the SVG holds, what comes back is base64 only, so it cannot close an attribute or open a tag.
    for hostile in [
        "<svg><script>alert(1)</script></svg>",
        '"><script>alert(1)</script><svg>',
    ]:
        uri = qr_svg_data_uri(hostile)
        assert uri is None or re.fullmatch(
            r"data:image/svg\+xml;base64,[A-Za-z0-9+/=]+", uri
        )


# --- client --------------------------------------------------------------------------------------------------------


def test_health_carries_the_token_and_parses_timestamps(fake_connector_admin):
    client = ConnectorAdminClient(make_config(fake_connector_admin))
    health = client.health()
    assert health["status"] == "ok"
    assert health["connector"] == "s2connect"
    assert health["devices_paired"] == 2
    assert health["devices_connected"] == 1
    assert health["started_at"] == fake_connector_admin.started_at
    request = fake_connector_admin.requests[-1]
    assert request.headers["Authorization"] == "Bearer secret-admin-token"
    assert request.verify is False


def test_wrong_token_is_reported_as_unavailable(fake_connector_admin):
    client = ConnectorAdminClient(make_config(fake_connector_admin, token="wrong"))
    with pytest.raises(ConnectorUnavailable, match="refused the admin token") as info:
        client.health()
    assert info.value.status_code == 401
    assert info.value.connector == "S2 Connect lab"


def test_a_daemon_which_is_down_is_unavailable(fake_connector_admin):
    fake_connector_admin.down = True
    client = ConnectorAdminClient(make_config(fake_connector_admin))
    with pytest.raises(ConnectorUnavailable, match="Could not reach"):
        client.devices()


def test_a_timeout_is_unavailable(requests_mock):
    requests_mock.get(
        "https://slow.test/admin/health", exc=requests.exceptions.ConnectTimeout
    )
    client = ConnectorAdminClient(
        ConnectorConfig(name="Slow", slug="slow", admin_url="https://slow.test/admin")
    )
    with pytest.raises(ConnectorUnavailable, match="in time"):
        client.health()
    assert requests_mock.last_request.timeout == (3.05, 10)
    assert "Authorization" not in requests_mock.last_request.headers


def test_non_json_and_unexpected_status_are_unavailable(requests_mock):
    requests_mock.get("https://odd.test/admin/health", text="<html>proxy</html>")
    requests_mock.get(
        "https://odd.test/admin/devices", status_code=502, text="bad gateway"
    )
    client = ConnectorAdminClient(
        ConnectorConfig(name="Odd", slug="odd", admin_url="https://odd.test/admin")
    )
    with pytest.raises(ConnectorUnavailable, match="did not answer with JSON"):
        client.health()
    with pytest.raises(ConnectorUnavailable, match="answered 502") as info:
        client.devices()
    assert info.value.status_code == 502


def test_a_redirect_is_not_followed(requests_mock):
    """A pinned certificate only guards the daemon's own address, so the client never follows the daemon elsewhere."""
    requests_mock.get(
        "https://cem.test:8443/admin/health",
        status_code=302,
        headers={"Location": "https://elsewhere.test:9443/admin/health"},
    )
    elsewhere = requests_mock.get(
        "https://elsewhere.test:9443/admin/health", json={"status": "ok"}
    )
    client = ConnectorAdminClient(
        ConnectorConfig(
            name="Pinned",
            slug="pinned",
            admin_url="https://cem.test:8443/admin",
            tls_fingerprint="ab" * 32,
        )
    )
    with pytest.raises(ConnectorUnavailable, match="answered 302") as info:
        client.health()
    assert info.value.status_code == 302
    assert not elsewhere.called


def test_devices_are_listed_with_parsed_timestamps(fake_connector_admin):
    client = ConnectorAdminClient(make_config(fake_connector_admin))
    devices = client.devices()
    assert [d["node_id"] for d in devices] == [
        "rm-11111111-aaaa-bbbb-cccc-000000000001",
        "rm-22222222-aaaa-bbbb-cccc-000000000002",
    ]
    assert devices[0]["paired_at"] == datetime(2026, 10, 10, 9, 15, tzinfo=timezone.utc)
    assert devices[0]["last_seen"].tzinfo is not None
    assert devices[1]["name"] is None
    assert devices[1]["asset_id"] is None


def test_pairing_code_is_created_once_per_interval(fake_connector_admin):
    client = ConnectorAdminClient(make_config(fake_connector_admin))
    pairing = client.create_pairing_code()
    assert pairing["code"] == "flexmeasures-A7k2Q0"
    assert pairing["ttl"] == 300
    assert pairing["fingerprint"] == fake_connector_admin.fingerprint
    assert (
        base64.b64decode(pairing["qr_src"].split(",", 1)[1]).decode() == SAMPLE_QR_SVG
    )
    assert "qr_svg" not in pairing, "the daemon's markup is not passed on"
    assert pairing["expires_at"] > datetime.now(timezone.utc)
    assert fake_connector_admin.requests[-1].method == "POST"
    with pytest.raises(ConnectorRateLimited, match="try again in 4 seconds") as info:
        client.create_pairing_code()
    assert info.value.retry_after == 4
    assert info.value.status_code == 429
    assert fake_connector_admin.codes_issued == ["flexmeasures-A7k2Q0"]


def test_pairing_code_without_qr_or_with_something_else(
    fake_connector_admin, requests_mock
):
    requests_mock.post(
        fake_connector_admin.base_url + "/pairing-code",
        status_code=201,
        json={
            "code": "flexmeasures-X",
            "expires-at": "2026-10-17T09:00:00Z",
            "ttl": 300,
            "qr-svg": None,
        },
    )
    client = ConnectorAdminClient(make_config(fake_connector_admin))
    assert client.create_pairing_code()["qr_src"] is None
    requests_mock.post(
        fake_connector_admin.base_url + "/pairing-code",
        status_code=201,
        json={
            "code": "flexmeasures-X",
            "expires-at": "2026-10-17T09:00:00Z",
            "qr-svg": "<div>no svg</div>",
        },
    )
    assert client.create_pairing_code()["qr_src"] is None
    requests_mock.post(
        fake_connector_admin.base_url + "/pairing-code", status_code=201, json={}
    )
    with pytest.raises(ConnectorUnavailable, match="carries no code"):
        client.create_pairing_code()


def test_unpair_sends_delete_and_knows_unknown_devices(fake_connector_admin):
    client = ConnectorAdminClient(make_config(fake_connector_admin))
    node_id = "rm-11111111-aaaa-bbbb-cccc-000000000001"
    assert client.unpair(node_id) is None
    assert fake_connector_admin.unpaired == [node_id]
    assert fake_connector_admin.requests[-1].method == "DELETE"
    assert fake_connector_admin.requests[-1].path.endswith("/devices/" + node_id)
    with pytest.raises(ConnectorDeviceNotFound, match="knows no device") as info:
        client.unpair(node_id)
    assert info.value.node_id == node_id
    assert len(client.devices()) == 1


def test_unpair_quotes_the_node_id(fake_connector_admin):
    fake_connector_admin.devices[0]["node-id"] = "rm/odd id"
    client = ConnectorAdminClient(make_config(fake_connector_admin))
    client.unpair("rm/odd id")
    assert (
        fake_connector_admin.requests[-1]
        .path.lower()
        .endswith("/devices/rm%2fodd%20id")
    )
    assert fake_connector_admin.unpaired == ["rm/odd id"]


def test_pairing_attempts_are_optional(fake_connector_admin):
    client = ConnectorAdminClient(make_config(fake_connector_admin))
    attempts = client.pairing_attempts()
    assert [a["outcome"] for a in attempts] == ["paired", "expired"]
    assert attempts[0]["at"] == datetime(2026, 10, 16, 17, 40, tzinfo=timezone.utc)
    fake_connector_admin.attempts_supported = False
    assert client.pairing_attempts() == []


# --- pairing candidates (v0.1 extension) ---------------------------------------------------------------------------

CANDIDATE = "rm-33333333-aaaa-bbbb-cccc-000000000003"


def test_pairing_candidates_are_listed_or_none_on_an_older_daemon(fake_connector_admin):
    client = ConnectorAdminClient(make_config(fake_connector_admin))
    candidates = client.pairing_candidates()
    assert [c["node_id"] for c in candidates] == [CANDIDATE]
    assert candidates[0]["kind"] == "longpolling"
    assert candidates[0]["brand"] == "Acme"
    fake_connector_admin.candidates_supported = False
    assert client.pairing_candidates() is None


def test_pair_candidate_posts_the_code_and_maps_refusals(fake_connector_admin):
    from flexmeasures.utils.connector_admin import ConnectorInvalidPairingCode

    client = ConnectorAdminClient(make_config(fake_connector_admin))
    with pytest.raises(ConnectorInvalidPairingCode, match="refused this pairing code"):
        client.pair_candidate(CANDIDATE, "wrong")
    assert fake_connector_admin.requests[-1].json() == {"pairing-code": "wrong"}
    assert fake_connector_admin.paired_candidates == []
    assert client.pair_candidate(CANDIDATE, "rm-7Hk3Pz") is None
    assert fake_connector_admin.paired_candidates == [(CANDIDATE, "rm-7Hk3Pz")]
    assert fake_connector_admin.requests[-1].path.endswith(
        f"/pairing-candidates/{CANDIDATE}/pair"
    )
    with pytest.raises(ConnectorDeviceNotFound):
        client.pair_candidate(CANDIDATE, "rm-7Hk3Pz")


def test_prepare_and_cancel_a_candidate(fake_connector_admin):
    client = ConnectorAdminClient(make_config(fake_connector_admin))
    assert client.prepare_candidate(CANDIDATE) is None
    # the device is asked to show its own code, and keeps waiting for it to be typed in
    assert fake_connector_admin.asked_for_their_code == [CANDIDATE]
    assert client.pairing_candidates()[0]["kind"] == "longpolling"
    fake_connector_admin.candidates[0].update(
        kind="prepare", prepared=True, pairing_code="flexmeasures-P0x"
    )
    assert client.cancel_prepare(CANDIDATE) is None
    assert fake_connector_admin.requests[-1].method == "DELETE"
    assert client.pairing_candidates()[0]["kind"] == "longpolling"
    with pytest.raises(ConnectorDeviceNotFound):
        client.prepare_candidate("rm-unknown")
    with pytest.raises(ConnectorDeviceNotFound):
        client.cancel_prepare("rm-unknown")
    fake_connector_admin.candidates_supported = False
    with pytest.raises(ConnectorDeviceNotFound):
        client.prepare_candidate(CANDIDATE)


# --- TLS: pinning the daemon's certificate, or a CA bundle --------------------------------------------------------


def _self_signed_certificate(directory) -> tuple[str, str, str]:
    """Write a self-signed certificate for 127.0.0.1 and its key, and return their paths and the certificate's fingerprint as a daemon shows it."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "test daemon")])
    now = datetime.now(timezone.utc)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName(
                [x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
            ),
            critical=False,
        )
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    cert_path = os.path.join(directory, "daemon.pem")
    key_path = os.path.join(directory, "daemon.key")
    with open(cert_path, "wb") as f:
        f.write(certificate.public_bytes(serialization.Encoding.PEM))
    with open(key_path, "wb") as f:
        f.write(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
    digest = certificate.fingerprint(hashes.SHA256()).hex().upper()
    fingerprint = "SHA256:" + ":".join(digest[i : i + 2] for i in range(0, 64, 2))
    return cert_path, key_path, fingerprint


@pytest.fixture
def tls_daemon(tmp_path):
    """A real HTTPS server on 127.0.0.1 with a self-signed certificate, answering ``GET /admin/health``."""

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = json.dumps({"status": "ok", "connector": "s2connect"}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    cert_path, key_path, fingerprint = _self_signed_certificate(tmp_path)
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert_path, key_path)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield dict(
        admin_url=f"https://127.0.0.1:{server.server_address[1]}/admin",
        fingerprint=fingerprint,
        cert_path=cert_path,
    )
    server.shutdown()
    server.server_close()


def _tls_client(tls_daemon, **settings) -> ConnectorAdminClient:
    (config,) = normalize_connectors(
        [{"name": "TLS lab", "admin_url": tls_daemon["admin_url"], **settings}]
    )
    return ConnectorAdminClient(config)


def test_a_self_signed_daemon_is_refused_without_a_pin(tls_daemon):
    with pytest.raises(ConnectorUnavailable, match="TLS connection") as info:
        _tls_client(tls_daemon).health()
    # the reason, rather than urllib3's whole retry message
    assert info.value.message.endswith("failed: certificate verify failed")


def test_a_pinned_daemon_certificate_is_trusted(tls_daemon):
    with warnings.catch_warnings():
        warnings.simplefilter(
            "error"
        )  # no InsecureRequestWarning: the connection counts as verified
        assert (
            _tls_client(tls_daemon, tls_fingerprint=tls_daemon["fingerprint"]).health()[
                "status"
            ]
            == "ok"
        )


def test_a_certificate_with_another_fingerprint_is_refused(tls_daemon, caplog):
    other = "SHA256:" + ":".join(["AB"] * 32)
    with caplog.at_level("WARNING", logger="flexmeasures.utils.connector_admin"):
        with pytest.raises(ConnectorUnavailable, match="TLS connection") as info:
            _tls_client(tls_daemon, tls_fingerprint=other).health()
    assert "does not match its 'tls_fingerprint'" in info.value.message
    assert "HTTPSConnectionPool" not in info.value.message
    # urllib3's whole message is kept for the page to show on demand, and logged.
    assert "Fingerprints did not match" in info.value.details
    assert "Max retries exceeded" in info.value.details
    assert info.value.details in caplog.text


def test_a_daemon_which_refuses_the_connection_says_so_briefly(caplog):
    import socket

    with socket.socket() as closed:
        closed.bind(("127.0.0.1", 0))
        port = closed.getsockname()[1]
    (config,) = normalize_connectors(
        [{"name": "Gone", "admin_url": f"http://127.0.0.1:{port}/admin"}]
    )
    with caplog.at_level("WARNING", logger="flexmeasures.utils.connector_admin"):
        with pytest.raises(ConnectorUnavailable) as info:
            ConnectorAdminClient(config).health()
    assert info.value.message == (
        f"Could not reach http://127.0.0.1:{port}/admin: Connection refused"
    )
    # urllib3's whole message is kept for the page to show on demand, and logged.
    assert "Max retries exceeded" in info.value.details
    assert info.value.details in caplog.text


def test_a_ca_bundle_verifies_the_daemon_certificate(tls_daemon):
    assert (
        _tls_client(tls_daemon, ca_bundle=tls_daemon["cert_path"]).health()["status"]
        == "ok"
    )


@pytest.mark.parametrize(
    "settings, problem",
    [
        ({"tls_fingerprint": "SHA256:AB:CD"}, "SHA-256 fingerprint"),
        ({"tls_fingerprint": 42}, "must be a string"),
        ({"ca_bundle": "/no/such/bundle.pem"}, "existing PEM file"),
        ({"tls_fingerprint": "ab" * 32, "verify_tls": False}, "switches off the check"),
    ],
)
def test_tls_settings_are_validated(settings, problem):
    with pytest.raises(ValueError, match=problem):
        normalize_connectors(
            [{"name": "x", "admin_url": "https://cem.local/admin", **settings}]
        )


def test_tls_settings_need_https_and_exclude_each_other(tmp_path):
    bundle = tmp_path / "ca.pem"
    bundle.write_text("")
    with pytest.raises(ValueError, match="need an https"):
        normalize_connectors(
            [
                {
                    "name": "x",
                    "admin_url": "http://127.0.0.1/admin",
                    "tls_fingerprint": "ab" * 32,
                }
            ]
        )
    with pytest.raises(ValueError, match="not both"):
        normalize_connectors(
            [
                {
                    "name": "x",
                    "admin_url": "https://cem.local/admin",
                    "tls_fingerprint": "ab" * 32,
                    "ca_bundle": str(bundle),
                }
            ]
        )
    (config,) = normalize_connectors(
        [
            {
                "name": "x",
                "admin_url": "https://cem.local/admin",
                "tls_fingerprint": "SHA256:" + ":".join(["AB"] * 32),
            }
        ]
    )
    assert config.tls_fingerprint == "ab" * 32
    assert config.requests_verify is False
