import re

import pytest
from flask import url_for
from flask_login import current_user

from flask_security import login_user, logout_user

from flexmeasures.data.services.users import find_user_by_email
from flexmeasures.ui.tests.utils import logout


def test_dashboard_responds(client, setup_assets, as_prosumer_user1):
    dashboard = client.get(
        url_for("flexmeasures_ui.dashboard_view"), follow_redirects=True
    )
    assert dashboard.status_code == 200
    assert b"Dashboard" in dashboard.data


def test_clearing_the_session_forgets_the_graph_date_range(client, as_prosumer_user1):
    """The graphs remember their date range in the browser, so clearing the session must reach it there."""
    dashboard = client.get(url_for("flexmeasures_ui.dashboard_view"))
    assert b"forgetChartDateRange()" not in dashboard.data
    cleared = client.get(
        url_for("flexmeasures_ui.dashboard_view", **{"clear-session": 1})
    )
    assert b"Your session was cleared." in cleared.data
    assert b"forgetChartDateRange()" in cleared.data


def test_dashboard_responds_only_for_logged_in_users(client, as_prosumer_user1):
    logout(client)
    dashboard = client.get(
        url_for("flexmeasures_ui.dashboard_view"), follow_redirects=True
    )
    assert b"Please log in" in dashboard.data


def test_assets_responds(client, requests_mock, as_prosumer_user1):
    requests_mock.get(
        "http://localhost//api/v3_0/assets",
        status_code=200,
        json=[],
    )
    requests_mock.get(
        "http://localhost//api/v3_0/assets/public",
        status_code=200,
        json=[],
    )
    assets_page = client.get(url_for("AssetCrudUI:index"), follow_redirects=True)
    assert assets_page.status_code == 200
    assert b'<h2 class="fm-listing-title">Assets</h2>' in assets_page.data


def test_logout(client, as_prosumer_user1):
    logout_response = logout(client)
    assert b"Please log in" in logout_response.data


def test_logged_in_user_page_breadcrumb(client, as_prosumer_user1):
    """The logged-in user overview page should show account and username in a breadcrumb."""
    from flask_login import current_user

    page = client.get(
        url_for("flexmeasures_ui.logged_in_user_view"), follow_redirects=True
    )
    assert page.status_code == 200
    assert b'aria-label="breadcrumb' in page.data
    assert current_user.account.name.encode() in page.data
    assert current_user.username.encode() in page.data


def test_logged_in_user_page_logs_out_by_post(client, as_prosumer_user1):
    """The user page's "Log out" button submits a POST form, as a plain link (a GET) no longer logs out."""
    page = client.get(
        url_for("flexmeasures_ui.logged_in_user_view"), follow_redirects=True
    )
    assert page.status_code == 200
    logout_url = url_for("security.logout").encode()
    assert (
        b'<form method="post" action="' + logout_url + b'" class="action-button-form">'
        in page.data
    )
    assert b'<a href="' + logout_url + b'"' not in page.data


def test_dashboard_keeps_asset_names_out_of_script(
    db, client, setup_accounts, setup_generic_asset_types, as_admin
):
    """Asset and account names land in the map popups and tooltips as JSON strings, never as raw text in the script.

    The popup is a JS template literal, so a raw name with ${...} or a backtick would run as code,
    and the popup and tooltip are set as HTML, so the strings hold HTML-escaped text.
    """

    from flexmeasures.data.models.generic_assets import GenericAsset

    marker = "${alert(1)}"
    asset = GenericAsset(
        name=f"Site {marker} `x` <img src=x onerror=alert(2)>",
        generic_asset_type=setup_generic_asset_types["battery"],
        owner=setup_accounts["Prosumer"],
        latitude=52.1,
        longitude=5.1,
    )
    db.session.add(asset)
    db.session.commit()
    try:
        dashboard = client.get(url_for("flexmeasures_ui.dashboard_view"))
        assert dashboard.status_code == 200
        page = dashboard.data.decode()
        lines_with_name = [line for line in page.splitlines() if marker in line]
        assert len(lines_with_name) >= 2  # the popup and the tooltip
        for line in lines_with_name:
            # Each occurrence of the name is inside a double-quoted JSON string on that line.
            assert re.search(r'"[^"]*' + re.escape(marker) + r'[^"]*"', line), line
        # The markup in the name is HTML-escaped before it is JSON-encoded (tojson writes & as &).
        assert "<img src=x" not in page
        assert "\\u0026lt;img src=x" in page
    finally:
        db.session.delete(asset)
        db.session.commit()


def test_dashboard_keeps_group_names_out_of_layer_control_script(
    db, client, setup_accounts, setup_generic_asset_types, as_admin
):
    """Group names (account names when grouping by account) reach the map's layer control as JSON strings of HTML-escaped text.

    Leaflet sets layer labels as HTML, and a JS string literal decodes escapes such as \\u003c,
    so HTML-escaping alone (which leaves backslashes alone) is not enough.
    """
    from flexmeasures.data.models.generic_assets import GenericAsset
    from flexmeasures.data.models.user import Account

    name = "Grp \\u003cimg src=x onerror=alert(3)\\u003e"
    account = Account(name=name)
    db.session.add(account)
    asset = GenericAsset(
        name="Layer label test site",
        generic_asset_type=setup_generic_asset_types["battery"],
        owner=account,
        latitude=52.2,
        longitude=5.2,
    )
    db.session.add(asset)
    db.session.commit()
    try:
        dashboard = client.get(
            url_for("flexmeasures_ui.dashboard_view", group_by_accounts=1)
        )
        assert dashboard.status_code == 200
        page = dashboard.data.decode()
        overlay_lines = [
            line
            for line in page.splitlines()
            if "{ label: " in line and "u003cimg" in line
        ]
        assert overlay_lines, "the account's layer is in the layer control"
        for line in overlay_lines:
            # The backslash is JSON-escaped, so the JS string holds the literal text "\\u003c", not "<".
            assert "\\\\u003cimg" in line, line
            assert '"Grp \\u003cimg' not in line, line
    finally:
        db.session.delete(asset)
        db.session.delete(account)
        db.session.commit()


def test_menu_names_a_members_own_organisation(client, as_prosumer_user1):
    """A user who sees only their own organisation finds it in the menu under its name."""
    page = client.get(url_for("AssetCrudUI:index"), follow_redirects=True).data.decode()
    own = current_user.account
    assert f'href="/accounts/{own.id}"' in page
    assert own.name in page
    assert "My Organisation" not in page
    assert "My Account" not in page


def test_menu_lists_organisations_for_admins(client, as_admin):
    page = client.get(url_for("AssetCrudUI:index"), follow_redirects=True).data.decode()
    assert 'href="/accounts"' in page
    assert "Organisations" in page


def test_rendering_a_page_without_its_optional_asset(app, client, as_prosumer_user1):
    """A (plugin) page that passes None as its asset is still rendered with all our template variables."""
    from flexmeasures.ui.utils.view_utils import render_flexmeasures_template

    with app.test_request_context("/"):
        user = find_user_by_email("test_prosumer_user@seita.nl")
        login_user(user)
        page = render_flexmeasures_template(
            "admin/logged_in_user.html", asset=None, logged_in_user=user
        )
        logout_user()
    assert 'title="Test Prosumer User"' in page


def test_dashboard_counts_each_asset_without_a_location_once(
    db, client, setup_accounts, setup_generic_asset_types, setup_assets, as_admin
):
    """The number of assets without a location does not depend on how we group them.

    An asset of a client is in the group of its own organisation and in that of its consultancy,
    and a public asset has no organisation.
    """

    from sqlalchemy import func, or_, select

    from flexmeasures.data.models.generic_assets import GenericAsset

    battery = setup_generic_asset_types["battery"]
    assets = [
        GenericAsset(name="Public", generic_asset_type=battery),
        GenericAsset(
            name="Of a client",
            generic_asset_type=battery,
            owner=setup_accounts["ConsultancyClient"],
        ),
    ]
    db.session.add_all(assets)
    db.session.commit()
    try:
        expected = db.session.scalar(
            select(func.count(GenericAsset.id)).filter(
                or_(GenericAsset.latitude.is_(None), GenericAsset.longitude.is_(None))
            )
        )
        for arguments in ({}, {"group_by_accounts": 1}):
            page = client.get(url_for("flexmeasures_ui.dashboard_view", **arguments))
            shown = re.search(
                r"Assets with no location: <span[^>]*>(\d+)<", page.data.decode()
            )
            assert int(shown[1]) == expected, arguments
    finally:
        for asset in assets:
            db.session.delete(asset)
        db.session.commit()


def test_dashboard_groups_by_type_and_organisation(
    client, setup_accounts, setup_assets, as_admin
):
    """The page holds both groupings, so it can switch without loading again.

    Organisations link to their page, and those without assets are left out.
    """

    page = client.get(url_for("flexmeasures_ui.dashboard_view")).data.decode()
    by_organisation = page[page.index('data-grouping="organisation"') :]
    by_organisation = by_organisation[: by_organisation.index("</ul>")]
    owner = setup_accounts["Prosumer"]
    assert re.search(rf'href="/accounts/{owner.id}">{owner.name}</a>', by_organisation)
    counts = re.findall(r'<span class="fm-count">(\d+)</span>', by_organisation)
    assert counts and "0" not in counts
    assert "Test Empty Account" not in by_organisation


def test_dashboard_offers_no_organisations_to_who_sees_only_their_own(
    client, setup_assets, as_prosumer_user1
):
    page = client.get(
        url_for("flexmeasures_ui.dashboard_view", group_by_accounts=1)
    ).data.decode()
    assert 'data-grouping="type"' in page
    assert 'data-grouping="organisation"' not in page
    assert "data-grouping-choice=" not in page


def test_menu_order(app, client, as_admin, monkeypatch):
    """The items that show their title come first, with support last, and then those with only an icon."""

    monkeypatch.setitem(
        app.jinja_env.globals,
        "FLEXMEASURES_MENU_LISTED_VIEWS",
        ["dashboard", "support", "demo"],
    )
    monkeypatch.setitem(app.config, "FLEXMEASURES_SUPPORT_PAGE", "/support")
    monkeypatch.setitem(
        app.config, "FLEXMEASURES_CONNECTOR_LINK_ORIGIN", "https://example.com"
    )
    page = client.get(url_for("flexmeasures_ui.dashboard_view")).data.decode()
    menu = page[page.index('id="navbarSupportedContent"') : page.index("themeDropdown")]
    paths = re.findall(r'href="/([^"]*)"', menu)
    expected = (
        "dashboard demo accounts assets users support tasks/ connectors logged-in-user"
    )
    assert paths[: len(expected.split())] == expected.split()
    # A divider sets apart what does not lead away from the current page
    before, after = menu.split("fm-menu-divider")
    assert 'href="/logged-in-user"' in before and 'target="_blank"' not in before
    assert re.findall(r'href="/([^"]*)"', after) == paths[len(expected.split()) :]
    assert after.count('target="_blank"') == len(paths) - len(expected.split())
    for title, is_shown in (("Support", True), ("Tasks", False), ("Connectors", False)):
        # An item with only an icon has its title as hover text (and shows it when a small screen collapses the menu)
        assert (f'title="{title}"' not in menu) == is_shown


@pytest.mark.parametrize(
    "page",
    [
        "organisation audit log",
        "user audit log",
        "sensor",
        "new asset of organisation",
        "new asset under parent",
        "rejected new asset",
        "assets of organisation",
        "new asset",
        "all assets",
    ],
)
def test_breadcrumb_on_pages_about_one_thing(
    db, client, setup_assets, as_admin, page: str
):
    """Pages about one organisation, user or asset say where they belong, also those that are not its main page."""
    user = find_user_by_email("test_prosumer_user@seita.nl")
    asset = next(a for a in setup_assets.values() if a.owner == user.account)
    url, crumbs = {
        "organisation audit log": (
            url_for("AccountCrudUI:auditlog", account_id=user.account_id),
            [user.account.name],
        ),
        "user audit log": (
            url_for("UserCrudUI:auditlog", id=user.id),
            [user.account.name, user.username],
        ),
        "sensor": (
            url_for("AssetCrudUI:create_sensor", id=asset.id),
            [user.account.name, asset.name],
        ),
        "new asset of organisation": (
            url_for("AssetCrudUI:get", id="new", account_id=user.account_id),
            [user.account.name],
        ),
        "new asset under parent": (
            url_for("AssetCrudUI:get", id="new", parent_asset_id=asset.id),
            [user.account.name, asset.name],
        ),
        "rejected new asset": (
            url_for("AssetCrudUI:post", id="create"),
            [user.account.name, asset.name],
        ),
        "assets of organisation": (
            url_for("AssetCrudUI:owned_by", account_id=user.account_id),
            [user.account.name],
        ),
        # These two are not about one organisation or asset
        "new asset": (url_for("AssetCrudUI:get", id="new"), []),
        "all assets": (url_for("AssetCrudUI:index"), []),
    }[page]
    if page == "rejected new asset":  # as it has no name
        data = dict(
            account_id=user.account_id,
            parent_asset_id=asset.id,
            generic_asset_type_id=asset.generic_asset_type_id,
        )
        response = client.post(url, data=data)
        assert b"Cannot create asset." in response.data
    else:
        response = client.get(url)
    assert response.status_code == 200
    breadcrumbs = re.findall(
        r'<ol class="breadcrumb.*?</ol>', response.data.decode(), re.DOTALL
    )
    assert len(breadcrumbs) == (1 if crumbs else 0)
    shown = re.findall(
        r'<li class="breadcrumb-item[^>]*>\s*<a [^>]*>(.*?)</a>', "".join(breadcrumbs)
    )
    # Nothing follows, such as a picker of asset views: none of these pages is one
    assert shown == crumbs
