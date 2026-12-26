"""
The connectors pages, tested against the fake connector daemon.

Access control, what the pages show, and that the two actions reach the daemon as the contract says.
"""

import re

import pytest
import requests
from flask import current_app, session as flask_session, url_for
from flask_wtf.csrf import generate_csrf
from requests_mock import ANY
from sqlalchemy import select

from flexmeasures.data.models.audit_log import AssetAuditLog
from flexmeasures.data.models.generic_assets import GenericAsset
from flexmeasures.ui.tests.utils import login, logout

LAB_URL = "/connectors/s2-connect-lab"
DEVICE_1 = "rm-11111111-aaaa-bbbb-cccc-000000000001"


@pytest.fixture
def configured_connectors(app, requests_mock, fake_connector_admin):
    """Configure the fake daemon as connector 'S2 Connect lab', plus a second connector nothing listens on."""
    requests_mock.register_uri(
        ANY,
        re.compile(r"^https://nothing-listens\.test/"),
        exc=requests.exceptions.ConnectionError("connection refused"),
    )
    previous = app.config.get("FLEXMEASURES_CONNECTORS")
    app.config["FLEXMEASURES_CONNECTORS"] = [
        {
            "name": "S2 Connect lab",
            "admin_url": fake_connector_admin.base_url,
            "token": fake_connector_admin.token,
            "verify_tls": False,
        },
        {"name": "OCPP (unused)", "admin_url": "https://nothing-listens.test/admin"},
    ]
    yield fake_connector_admin
    app.config["FLEXMEASURES_CONNECTORS"] = previous


@pytest.fixture
def as_admin_reader(client):
    """Login the platform admin reader and log them out afterwards."""
    login(client, "test_admin_reader_user@seita.nl", "testtest")
    yield
    logout(client)


def csrf_token(client) -> str:
    """A CSRF token for the client's session, as the connector page would render it into its forms.

    The token is made in a request context which shares the client's session, so that the raw token lands in that session.
    """
    with client.session_transaction() as client_session:
        with current_app.test_request_context():
            flask_session.update(client_session)
            token = generate_csrf()
            client_session.update(flask_session)
    return token


def post_form(client, path, data=None, **kwargs):
    """Post a form with the CSRF token the page puts in it."""
    return client.post(
        path, data={**(data or {}), "csrf_token": csrf_token(client)}, **kwargs
    )


# --- access control ------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "method, path",
    [
        ("get", "/connectors"),
        ("get", LAB_URL),
        ("post", LAB_URL + "/pairing-code"),
        ("post", LAB_URL + f"/devices/{DEVICE_1}/unpair"),
    ],
)
def test_anonymous_users_are_asked_to_log_in(
    client, configured_connectors, method, path
):
    """As on every other UI page, an anonymous visitor is redirected to the login page rather than served a 401."""
    response = getattr(client, method)(path)
    assert response.status_code == 302
    assert "/login" in response.headers["Location"]
    assert b"Please log in" in getattr(client, method)(path, follow_redirects=True).data
    assert len(configured_connectors.requests) == 0


@pytest.mark.parametrize(
    "method, path",
    [
        ("get", "/connectors"),
        ("get", LAB_URL),
        ("post", LAB_URL + "/pairing-code"),
        ("post", LAB_URL + f"/devices/{DEVICE_1}/unpair"),
    ],
)
def test_non_admins_are_refused(
    client, configured_connectors, as_prosumer_account_admin, method, path
):
    response = getattr(client, method)(path)
    assert response.status_code == 403
    assert len(configured_connectors.requests) == 0


@pytest.mark.parametrize(
    "path",
    [LAB_URL + "/pairing-code", LAB_URL + f"/devices/{DEVICE_1}/unpair"],
)
def test_admin_readers_may_look_but_not_act(
    client, configured_connectors, as_admin_reader, path
):
    assert client.get("/connectors").status_code == 200
    assert client.get(LAB_URL).status_code == 200
    response = client.post(path)
    assert response.status_code == 403
    assert configured_connectors.codes_issued == []
    assert configured_connectors.unpaired == []


def test_the_menu_hides_connectors_from_non_admins(
    client, configured_connectors, as_prosumer_user1
):
    page = client.get("/", follow_redirects=True)
    assert page.status_code == 200
    assert b'href="/connectors"' not in page.data


def test_the_menu_lists_connectors_for_admins_when_some_are_configured(
    client, app, configured_connectors, as_admin
):
    page = client.get("/", follow_redirects=True)
    assert page.status_code == 200
    assert b'href="/connectors"' in page.data
    app.config["FLEXMEASURES_CONNECTORS"] = []
    page = client.get("/", follow_redirects=True)
    assert b'href="/connectors"' not in page.data


# --- pages ---------------------------------------------------------------------------------------------------------


def test_connector_list_shows_health_badges_and_counts(
    client, configured_connectors, as_admin
):
    page = client.get("/connectors")
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    assert 'href="/connectors/s2-connect-lab"' in html
    assert 'href="/connectors/ocpp-unused"' in html
    assert '<span class="badge text-bg-success">ok</span>' in html
    assert '<span class="badge text-bg-danger">unreachable</span>' in html
    assert "FlexMeasures CEM" in html
    assert "S2 Connect" in html
    # The whole transport error is shown on hover over the reason.
    unused = html.split('href="/connectors/ocpp-unused"')[1].split("</tr>")[0]
    assert 'title="connection refused"' in unused
    row = html.split('href="/connectors/s2-connect-lab"')[1].split("</tr>")[0]
    assert "<td>2</td>" in row and "<td>1</td>" in row
    assert configured_connectors.token not in html


def test_connector_list_shows_a_degraded_daemon(
    client, configured_connectors, as_admin
):
    configured_connectors.status = "degraded"
    configured_connectors.detail = "certificate expires in 2 days"
    html = client.get("/connectors").get_data(as_text=True)
    assert '<span class="badge text-bg-warning">degraded</span>' in html
    assert "certificate expires in 2 days" in html


def test_connector_list_without_connectors(client, app, as_admin):
    previous = app.config.get("FLEXMEASURES_CONNECTORS")
    app.config["FLEXMEASURES_CONNECTORS"] = []
    try:
        page = client.get("/connectors")
    finally:
        app.config["FLEXMEASURES_CONNECTORS"] = previous
    assert page.status_code == 200
    assert b"No connectors are configured" in page.data


def test_connector_page_shows_daemon_facts_devices_and_attempts(
    client, configured_connectors, as_admin
):
    page = client.get(LAB_URL)
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    fake = configured_connectors
    assert fake.endpoint_name in html
    assert fake.node_id in html
    assert fake.fingerprint in html
    assert fake.pairing_url in html
    assert ">LAN<" in html
    assert "2 paired, 1 connected now" in html
    # devices
    assert "Heat pump RM" in html
    assert 'href="/assets/42"' in html
    assert DEVICE_1 in html
    assert ">PEBC<" in html and ">FRBC<" in html
    assert '<span class="badge text-bg-success">connected</span>' in html
    assert '<span class="badge text-bg-secondary">offline</span>' in html
    assert ">not yet<" in html  # the second device has no asset yet
    assert html.count("Unpair</button>") == 2
    assert "New pairing code" in html
    # attempts
    assert "code flexmeasures-Qq1Zz9" in html
    assert '<span class="badge text-bg-success">paired</span>' in html
    assert '<span class="badge text-bg-secondary">expired</span>' in html
    assert fake.token not in html
    assert [r.method for r in fake.requests] == ["GET", "GET", "GET", "GET"]


def test_admin_reader_sees_no_action_buttons(
    client, configured_connectors, as_admin_reader
):
    html = client.get(LAB_URL).get_data(as_text=True)
    assert "Heat pump RM" in html
    assert "Unpair</button>" not in html
    assert "New pairing code" not in html


def test_unknown_connector_is_404(client, configured_connectors, as_admin):
    assert client.get("/connectors/no-such-connector").status_code == 404
    assert (
        post_form(client, "/connectors/no-such-connector/pairing-code").status_code
        == 404
    )


def test_unreachable_daemon_renders_the_page_in_the_unavailable_state(
    client, configured_connectors, as_admin
):
    configured_connectors.down = True
    page = client.get(LAB_URL)
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    assert 'id="connectorStatus">unreachable<' in html
    assert "Could not reach" in html
    # The whole transport error is shown on hover over the reason.
    assert f'title="fake daemon at {configured_connectors.base_url} is down"' in html
    assert "cannot be reached right now" in html
    assert "Heat pump RM" not in html
    assert "New pairing code" not in html
    # The daemon was asked once; nothing waits for its devices or attempts when its health check already failed.
    assert len(configured_connectors.requests) == 1


def test_wrong_token_is_explained_on_the_page(
    client, app, configured_connectors, as_admin
):
    app.config["FLEXMEASURES_CONNECTORS"][0]["token"] = "wrong"
    html = client.get(LAB_URL).get_data(as_text=True)
    assert "refused the admin token" in html
    assert "unreachable" in html


def test_a_daemon_without_pairing_attempts_is_fine(
    client, configured_connectors, as_admin
):
    configured_connectors.attempts_supported = False
    html = client.get(LAB_URL).get_data(as_text=True)
    assert "Heat pump RM" in html
    assert "No recent pairing attempts" in html
    assert "alert-warning" not in html


# --- actions -------------------------------------------------------------------------------------------------------


def test_new_pairing_code_is_proxied_and_rendered(
    client, configured_connectors, as_admin
):
    response = post_form(
        client, url_for("ConnectorUI:pairing_code", slug="s2-connect-lab")
    )
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    fake = configured_connectors
    assert fake.codes_issued == ["flexmeasures-A7k2Q0"]
    assert fake.requests[0].method == "POST"
    assert fake.requests[0].headers["Authorization"] == f"Bearer {fake.token}"
    assert 'id="pairingCodeValue">flexmeasures-A7k2Q0<' in html
    assert (
        html.count(fake.fingerprint) >= 2
    )  # with the code, and among the daemon's facts
    assert '<img id="pairingQr" src="data:image/svg+xml;base64,' in html
    assert "<svg" not in html, "the daemon's SVG is shown as an image, never as markup"
    assert 'id="pairingCountdown" data-expires-at="20' in html
    assert "Heat pump RM" in html  # the rest of the page is still there


@pytest.mark.parametrize(
    "hostile_svg",
    [
        # The two which passed the earlier regex filter, and a plain script for good measure.
        "<svg><image/onerror=alert(1) href=x></svg>",
        '<svg><a href="jav&#x61;script:alert(1)"><rect width="9" height="9"/></a></svg>',
        "<svg><script>alert(1)</script></svg>",
    ],
)
def test_a_hostile_qr_svg_never_becomes_markup_on_the_page(
    client, configured_connectors, as_admin, hostile_svg
):
    configured_connectors.qr_svg = hostile_svg
    html = post_form(client, LAB_URL + "/pairing-code").get_data(as_text=True)
    assert 'id="pairingCodeValue">flexmeasures-A7k2Q0<' in html
    assert "alert(1)" not in html
    assert "<svg" not in html
    match = re.search(r'<img id="pairingQr" src="([^"]+)"', html)
    assert match and re.fullmatch(
        r"data:image/svg\+xml;base64,[A-Za-z0-9+/=]+", match.group(1)
    )


def test_pairing_code_rate_limit_shows_as_a_message(
    client, configured_connectors, as_admin
):
    assert post_form(client, LAB_URL + "/pairing-code").status_code == 200
    response = post_form(client, LAB_URL + "/pairing-code")
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert "try again in 4 seconds" in html
    assert 'id="pairingCodeValue"' not in html
    assert configured_connectors.codes_issued == ["flexmeasures-A7k2Q0"]


def test_opening_the_pairing_code_address_leads_back_to_the_connector(
    client, configured_connectors, as_admin
):
    """Opening or reloading the address of a shown pairing code asks for no new code, and leads back to the connector's page with a hint, rather than to an error.

    A pairing code is only shown as the answer to asking for one, and never kept, so there is nothing to show again.
    """
    response = client.get(LAB_URL + "/pairing-code")
    assert response.status_code == 302
    assert response.headers["Location"].endswith(LAB_URL)
    assert configured_connectors.codes_issued == []
    html = client.get(LAB_URL).get_data(as_text=True)
    assert "A pairing code is shown only once" in html


def test_pairing_code_on_a_daemon_which_is_down(
    client, configured_connectors, as_admin
):
    configured_connectors.down = True
    response = post_form(client, LAB_URL + "/pairing-code")
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert "Could not reach" in html
    assert 'id="pairingCodeValue"' not in html


def test_unpair_sends_delete_and_reports_back(client, configured_connectors, as_admin):
    response = post_form(
        client, url_for("ConnectorUI:unpair", slug="s2-connect-lab", node_id=DEVICE_1)
    )
    assert response.status_code == 302
    assert response.headers["Location"].endswith(LAB_URL)
    fake = configured_connectors
    assert fake.unpaired == [DEVICE_1]
    assert fake.requests[0].method == "DELETE"
    page = client.get(LAB_URL)
    html = page.get_data(as_text=True)
    assert f"Device {DEVICE_1} is unpaired from S2 Connect lab" in html
    assert "Heat pump RM" not in html
    assert html.count("Unpair</button>") == 1


def test_unpair_of_an_unknown_device_is_explained(
    client, configured_connectors, as_admin
):
    response = post_form(
        client, LAB_URL + "/devices/rm-unknown/unpair", follow_redirects=True
    )
    assert response.status_code == 200
    assert b"knows no device rm-unknown" in response.data
    assert configured_connectors.unpaired == []


def test_unpair_on_a_daemon_which_is_down(client, configured_connectors, as_admin):
    configured_connectors.down = True
    response = post_form(
        client, LAB_URL + f"/devices/{DEVICE_1}/unpair", follow_redirects=True
    )
    assert response.status_code == 200
    assert b"Could not reach" in response.data


# --- waiting devices (pairing candidates) --------------------------------------------------------------------------

CANDIDATE = "rm-33333333-aaaa-bbbb-cccc-000000000003"
CANDIDATE_URL = LAB_URL + f"/candidates/{CANDIDATE}"


@pytest.mark.parametrize("path", ["/pair", "/prepare", "/prepare/cancel"])
def test_candidate_actions_are_for_admins_only(
    client, configured_connectors, as_admin_reader, path
):
    assert (
        client.post(
            CANDIDATE_URL + path, data={"pairing_code": "rm-7Hk3Pz"}
        ).status_code
        == 403
    )
    assert configured_connectors.paired_candidates == []
    assert configured_connectors.asked_for_their_code == []
    assert all(r.method == "GET" for r in configured_connectors.requests)


def test_waiting_devices_are_listed_with_their_pairing_forms(
    client, configured_connectors, as_admin
):
    html = client.get(LAB_URL).get_data(as_text=True)
    assert "Waiting to pair" in html
    assert (
        "Boiler RM" in html
        and ">Acme<" in html
        and ">HW-200<" in html
        and "192.168.1.51" in html
    )
    assert f'action="{CANDIDATE_URL}/pair"' in html
    assert f'action="{CANDIDATE_URL}/prepare"' in html
    assert 'name="pairing_code"' in html
    # the device's name goes along, for the message after pairing
    assert '<input type="hidden" name="device_name" value="Boiler RM">' in html
    assert ">Ask the device for its code</button>" in html
    assert "Show our code" not in html


def test_an_older_daemon_shows_no_waiting_section(
    client, configured_connectors, as_admin
):
    configured_connectors.candidates_supported = False
    html = client.get(LAB_URL).get_data(as_text=True)
    assert "Waiting to pair" not in html
    assert "Heat pump RM" in html
    assert "alert-warning" not in html


def test_admin_reader_sees_waiting_devices_without_forms(
    client, configured_connectors, as_admin_reader
):
    html = client.get(LAB_URL).get_data(as_text=True)
    assert "Boiler RM" in html
    assert 'name="pairing_code"' not in html
    assert "Ask the device for its code" not in html


def test_pairing_a_waiting_device_with_its_code(
    client, configured_connectors, as_admin
):
    response = post_form(
        client,
        CANDIDATE_URL + "/pair",
        data={"pairing_code": " rm-7Hk3Pz ", "device_name": "Boiler RM"},
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert configured_connectors.paired_candidates == [(CANDIDATE, "rm-7Hk3Pz")]
    html = response.get_data(as_text=True)
    # The daemon only passes the code on to the device, which checks it on its next poll: the page says so, rather than that the device paired.
    assert (
        f'<li class="info fs-error-msg">Code sent to device Boiler RM ({CANDIDATE}).'
        " It pairs on its next poll if the code is right: see Recent pairing attempts below.</li>"
        in html
    )
    assert "Pairing device" not in html
    assert 'class="candidate-row"' not in html


def test_a_refused_code_is_shown_inline_with_the_device(
    client, configured_connectors, as_admin
):
    response = post_form(client, CANDIDATE_URL + "/pair", data={"pairing_code": "nope"})
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert "refused this pairing code" in html
    row = html.split('class="candidate-row"')[1].split("</tr>")[0]
    assert 'class="text-danger small mt-1 candidate-error"' in row
    assert configured_connectors.paired_candidates == []
    response = post_form(client, CANDIDATE_URL + "/pair", data={"pairing_code": ""})
    assert "Type the pairing code" in response.get_data(as_text=True)
    assert all(r.method == "GET" for r in configured_connectors.requests[-4:])


def test_a_device_which_stopped_waiting(client, configured_connectors, as_admin):
    configured_connectors.candidates = []
    for path in ("/pair", "/prepare", "/prepare/cancel"):
        response = post_form(
            client,
            CANDIDATE_URL + path,
            data={"pairing_code": "rm-7Hk3Pz"},
            follow_redirects=True,
        )
        assert response.status_code == 200
        assert f"Device {CANDIDATE} stopped waiting to be paired" in response.get_data(
            as_text=True
        )


def test_ask_the_device_for_its_code(client, configured_connectors, as_admin):
    response = post_form(
        client,
        CANDIDATE_URL + "/prepare",
        data={"device_name": "Boiler RM"},
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert configured_connectors.asked_for_their_code == [CANDIDATE]
    html = response.get_data(as_text=True)
    # The device shows its own code (S2 Connect preparePairing): the page confirms the request, and keeps the row's field to type that code in.
    assert (
        f'<li class="info fs-error-msg">Asked device Boiler RM ({CANDIDATE}) to show its pairing code.'
        " Type it in its row when it does.</li>" in html
    )
    assert f'action="{CANDIDATE_URL}/pair"' in html
    assert "candidate-code" not in html


def test_a_device_which_asked_for_our_code_and_cancel_it(
    client, configured_connectors, as_admin
):
    configured_connectors.candidates[0].update(
        {"kind": "prepare", "prepared": True, "pairing-code": "flexmeasures-P0x"}
    )
    html = client.get(LAB_URL).get_data(as_text=True)
    assert 'class="fs-3 font-monospace candidate-code">flexmeasures-P0x<' in html
    assert "The device asked for our code. Accept it on the device" in html
    assert f'action="{CANDIDATE_URL}/prepare/cancel"' in html
    assert f'action="{CANDIDATE_URL}/pair"' not in html
    response = post_form(
        client, CANDIDATE_URL + "/prepare/cancel", follow_redirects=True
    )
    html = response.get_data(as_text=True)
    assert "flexmeasures-P0x" not in html
    assert f'action="{CANDIDATE_URL}/pair"' in html
    assert "DELETE" in [r.method for r in configured_connectors.requests]


def test_candidate_actions_on_a_daemon_which_is_down(
    client, configured_connectors, as_admin
):
    configured_connectors.down = True
    response = post_form(client, CANDIDATE_URL + "/prepare", follow_redirects=True)
    assert b"Could not reach" in response.data


# --- CSRF ----------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "path, data",
    [
        (LAB_URL + "/pairing-code", {}),
        (LAB_URL + f"/devices/{DEVICE_1}/unpair", {}),
        (CANDIDATE_URL + "/pair", {"pairing_code": "rm-7Hk3Pz"}),
        (CANDIDATE_URL + "/prepare", {}),
        (CANDIDATE_URL + "/prepare/cancel", {}),
    ],
)
@pytest.mark.parametrize("token", [None, "forged"])
def test_actions_without_a_valid_csrf_token_are_refused(
    client, configured_connectors, as_admin, path, data, token
):
    """A page elsewhere which makes the admin's browser post to these routes gets a 400, and the daemon is never asked."""
    if token is not None:
        data = {**data, "csrf_token": token}
    response = client.post(path, data=data)
    assert response.status_code == 400
    assert "Reload the page and try again" in response.data.decode()
    assert [r for r in configured_connectors.requests if r.method != "GET"] == []


def test_the_forms_on_the_page_carry_a_token_the_actions_accept(
    client, configured_connectors, as_admin
):
    html = client.get(LAB_URL).data.decode()
    tokens = re.findall(r'name="csrf_token" value="([^"]+)"', html)
    forms = html.count('<form method="post"')
    assert (
        forms >= 4 and len(tokens) == forms
    ), "every form on the page carries the token"
    response = client.post(
        LAB_URL + f"/devices/{DEVICE_1}/unpair", data={"csrf_token": tokens[0]}
    )
    assert response.status_code == 302
    assert configured_connectors.unpaired == [DEVICE_1]


# --- the Connectors page of an asset -------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def two_assets(db, setup_accounts, setup_generic_asset_types):
    """Two assets of the Prosumer organisation."""
    assets = [
        GenericAsset(
            name=name,
            generic_asset_type=setup_generic_asset_types["battery"],
            owner=setup_accounts["Prosumer"],
        )
        for name in ("Building with a connector", "Building without a connector")
    ]
    db.session.add_all(assets)
    db.session.commit()
    return assets


@pytest.fixture
def asset_with_connector(app, configured_connectors, two_assets):
    """An asset of the Prosumer organisation whose devices connector 'S2 Connect lab' pairs."""
    app.config["FLEXMEASURES_CONNECTORS"][0]["asset"] = two_assets[0].id
    return two_assets[0]


def asset_url(asset) -> str:
    return f"/assets/{asset.id}/connectors"


def test_every_asset_lists_the_page(
    client, asset_with_connector, two_assets, as_prosumer_user1
):
    for asset in two_assets:
        html = client.get(f"/assets/{asset.id}/auditlog").get_data(as_text=True)
        assert f'href="{asset_url(asset)}"' in html


def test_users_are_told_whom_to_ask_for_a_connector(
    client, asset_with_connector, two_assets, as_prosumer_account_admin
):
    asset = two_assets[1]
    html = client.get(asset_url(asset)).get_data(as_text=True)
    assert (
        f"Ask the host of this server to set one up for it, and mention asset ID {asset.id}"
        in html
    )
    assert "FLEXMEASURES_CONNECTORS" not in html
    assert "Heat pump RM" not in html
    html = client.get(asset_url(asset_with_connector)).get_data(as_text=True)
    assert 'id="noConnector"' not in html


def test_platform_admins_are_told_how_to_add_a_connector(
    client, asset_with_connector, two_assets, as_admin
):
    asset = two_assets[1]
    html = client.get(asset_url(asset)).get_data(as_text=True)
    assert "FLEXMEASURES_CONNECTORS" in html
    assert f'"asset": {asset.id}}}' in html


def test_an_asset_below_one_with_a_connector_leads_there(
    db, client, configured_connectors, asset_with_connector, as_prosumer_user1
):
    """Also from more than one level down, such as from a device in a group of devices."""
    parent = asset_with_connector
    for name in ("Group of devices", "Device"):
        parent = GenericAsset(
            name=name,
            generic_asset_type=asset_with_connector.generic_asset_type,
            owner=asset_with_connector.owner,
            parent_asset=parent,
        )
        db.session.add(parent)
    db.session.commit()
    html = client.get(asset_url(parent)).get_data(as_text=True)
    note = html.split('id="noConnector"')[1]
    assert f'href="{asset_url(asset_with_connector)}"' in note
    assert "Ask the host" not in note
    assert configured_connectors.requests == [], "the page asks no daemon"


def test_organisation_admins_manage_the_connector_of_their_asset(
    client, configured_connectors, asset_with_connector, as_prosumer_account_admin
):
    """They pair and unpair on the asset's page, and stay there, but do not see where the admin API is."""
    fake = configured_connectors
    html = client.get(asset_url(asset_with_connector)).get_data(as_text=True)
    assert "Heat pump RM" in html
    assert "New pairing code" in html
    assert html.count("Unpair</button>") == 2
    assert fake.base_url not in html
    assert "ocpp-unused" not in html, "only the asset's own connectors are shown"

    html = post_form(client, LAB_URL + "/pairing-code").get_data(as_text=True)
    assert 'id="pairingCodeValue">flexmeasures-A7k2Q0<' in html
    assert asset_with_connector.name in html

    response = post_form(client, LAB_URL + f"/devices/{DEVICE_1}/unpair")
    assert response.headers["Location"].endswith(asset_url(asset_with_connector))
    assert fake.unpaired == [DEVICE_1]
    html = client.get(asset_url(asset_with_connector)).get_data(as_text=True)
    assert f"Device {DEVICE_1} is unpaired from S2 Connect lab" in html

    response = post_form(client, CANDIDATE_URL + "/pair", {"pairing_code": "wrong"})
    assert response.status_code == 200
    assert "candidate-error" in response.get_data(as_text=True)


def test_organisation_admins_get_no_further_than_their_asset(
    client, configured_connectors, asset_with_connector, as_prosumer_account_admin
):
    """Managing one connector opens neither the server-wide pages nor the other connectors."""
    assert client.get("/connectors").status_code == 403
    assert client.get(LAB_URL).status_code == 403
    for slug in ("ocpp-unused", "no-such-connector"):
        assert post_form(client, f"/connectors/{slug}/pairing-code").status_code == 403
    assert configured_connectors.requests == []


@pytest.mark.parametrize(
    "path",
    [
        LAB_URL + "/pairing-code",
        LAB_URL + f"/devices/{DEVICE_1}/unpair",
        CANDIDATE_URL + "/pair",
        CANDIDATE_URL + "/prepare",
        CANDIDATE_URL + "/prepare/cancel",
    ],
)
def test_members_may_look_but_not_act(
    client, configured_connectors, asset_with_connector, as_prosumer_user1, path
):
    html = client.get(asset_url(asset_with_connector)).get_data(as_text=True)
    assert "Heat pump RM" in html
    assert "New pairing code" not in html
    assert "Unpair</button>" not in html
    assert 'name="pairing_code"' not in html
    assert "code flexmeasures-Qq1Zz9" not in html, "an attempt can name a pairing code"
    assert post_form(client, path).status_code == 403
    assert all(r.method == "GET" for r in configured_connectors.requests)


def test_admins_of_another_organisation_are_refused(
    client, configured_connectors, asset_with_connector, as_dummy_account_admin
):
    assert client.get(asset_url(asset_with_connector)).status_code == 403
    assert post_form(client, LAB_URL + "/pairing-code").status_code == 403
    assert configured_connectors.requests == []


def test_actions_need_a_csrf_token_from_organisation_admins_too(
    client, configured_connectors, asset_with_connector, as_prosumer_account_admin
):
    assert client.post(LAB_URL + "/pairing-code").status_code == 400
    assert configured_connectors.codes_issued == []


def test_an_unreachable_daemon_is_explained_without_its_address(
    client, configured_connectors, asset_with_connector, as_prosumer_account_admin
):
    configured_connectors.down = True
    for response in (
        client.get(asset_url(asset_with_connector)),
        post_form(client, LAB_URL + "/pairing-code"),
        post_form(
            client, LAB_URL + f"/devices/{DEVICE_1}/unpair", follow_redirects=True
        ),
    ):
        assert response.status_code == 200
        html = response.get_data(as_text=True)
        assert "could not get an answer from S2 Connect lab" in html
        assert configured_connectors.base_url not in html


def test_platform_admins_stay_on_the_page_they_act_from(
    client, configured_connectors, asset_with_connector, as_admin
):
    html = client.get(asset_url(asset_with_connector)).get_data(as_text=True)
    assert f'action="{LAB_URL}/pairing-code?origin=asset"' in html
    assert configured_connectors.base_url in html
    unpair = LAB_URL + "/devices/{}/unpair"
    response = post_form(client, unpair.format(DEVICE_1) + "?origin=asset")
    assert response.headers["Location"].endswith(asset_url(asset_with_connector))
    response = post_form(client, unpair.format("rm-unknown"))
    assert response.headers["Location"].endswith(LAB_URL)
    html = client.get(LAB_URL).get_data(as_text=True)
    assert f'href="{asset_url(asset_with_connector)}"' in html


def test_a_connector_whose_asset_is_gone_is_left_to_platform_admins(
    client, app, configured_connectors, as_admin
):
    app.config["FLEXMEASURES_CONNECTORS"][0]["asset"] = 987654
    html = client.get(LAB_URL).get_data(as_text=True)
    assert "asset 987654, which does not exist" in html
    response = post_form(client, LAB_URL + "/pairing-code?origin=asset")
    assert 'id="pairingCodeValue"' in response.get_data(as_text=True)


def test_members_are_not_told_to_type_a_code(
    client, configured_connectors, asset_with_connector, as_prosumer_user1
):
    html = client.get(asset_url(asset_with_connector)).get_data(as_text=True)
    assert "wait to be paired." in html
    assert "Type the code" not in html


def test_the_audit_log_of_the_asset_shows_who_paired_and_unpaired(
    db, client, configured_connectors, asset_with_connector, as_prosumer_account_admin
):
    def events() -> list[str]:
        return db.session.scalars(
            select(AssetAuditLog.event)
            .filter_by(affected_asset_id=asset_with_connector.id)
            .order_by(AssetAuditLog.id)
        ).all()

    before = len(events())
    html = post_form(client, LAB_URL + "/pairing-code").get_data(as_text=True)
    assert 'id="pairingCodeValue">flexmeasures-A7k2Q0<' in html
    post_form(client, CANDIDATE_URL + "/pair", {"pairing_code": "wrong"})  # refused
    post_form(client, CANDIDATE_URL + "/pair", {"pairing_code": "rm-7Hk3Pz"})
    post_form(client, LAB_URL + f"/devices/{DEVICE_1}/unpair")
    post_form(client, LAB_URL + "/devices/rm-unknown/unpair")  # no such device
    assert events()[before:] == [
        "Got a pairing code from connector 'S2 Connect lab'",
        f"Sent a pairing code to device {CANDIDATE} through connector 'S2 Connect lab'",
        f"Unpaired device {DEVICE_1} from connector 'S2 Connect lab'",
    ]
