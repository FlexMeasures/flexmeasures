"""CLI payload validation and UI inspection for plugin-defined automations."""

import re
from dataclasses import replace
import json

from flask_login import login_user, logout_user
import pytest
from sqlalchemy import select

from flexmeasures.data.models.automations import Automation
from flexmeasures.data.models.user import User
from flexmeasures.data.tests.test_plugin_automations_fresh_db import (
    ingestion_assets as _ingestion_assets,
    ingestion_plugin as _ingestion_plugin,
    make_automation,
)
from flexmeasures.ui.views.assets.views import AssetCrudUI

ingestion_assets = _ingestion_assets
ingestion_plugin = _ingestion_plugin


def ingestion_cli_args(tmp_path, root, sensor, parameters):
    """Build an ingestion creation command with independent YAML payloads."""
    config_file = tmp_path / "config.yml"
    parameters_file = tmp_path / "parameters.yml"
    config_file.write_text(f"sensor: {sensor.id}\n")
    parameters_file.write_text(parameters)
    return [
        "--asset",
        str(root.id),
        "--name",
        "CLI site ingestion",
        "--type",
        "mock-ingestion",
        "--config",
        str(config_file),
        "--parameters",
        str(parameters_file),
    ]


def test_custom_cli_yaml_payloads(
    app, fresh_db, ingestion_plugin, ingestion_assets, tmp_path
):
    from flexmeasures.cli.data_add import add_automation

    root, sensors = ingestion_assets
    result = app.test_cli_runner().invoke(
        add_automation, ingestion_cli_args(tmp_path, root, sensors[0], "value: 12.5\n")
    )
    assert result.exit_code == 0, result.output
    assert "Successfully created" in result.output
    automation = fresh_db.session.scalar(select(Automation))
    assert automation.type == "mock-ingestion"
    assert automation.parameters == {"value": 12.5}
    assert automation.generator.model == "MockIngestionGenerator"
    assert automation.generator.attributes["data_generator"]["config"] == {
        "sensor": sensors[0].id
    }


@pytest.mark.parametrize(
    "parameters", ["unrecognized: true\n", "value: invalid\n", "dry-run: false\n"]
)
def test_custom_cli_rejects_invalid_parameters(
    app, fresh_db, ingestion_plugin, ingestion_assets, tmp_path, parameters
):
    from flexmeasures.cli.data_add import add_automation

    root, sensors = ingestion_assets
    result = app.test_cli_runner().invoke(
        add_automation, ingestion_cli_args(tmp_path, root, sensors[0], parameters)
    )
    assert result.exit_code != 0
    assert "Invalid measurement automation" in result.output
    assert "Unknown field" in result.output or "Not a valid number" in result.output
    assert fresh_db.session.scalar(select(Automation)) is None


@pytest.mark.parametrize("available", [True, False])
def test_show_custom_automation_json(
    app, fresh_db, ingestion_plugin, ingestion_assets, available
):
    from flexmeasures.cli.data_show import list_automations

    root, sensors = ingestion_assets
    automation = make_automation(fresh_db, root, sensors[0], parameters={"value": 21.0})
    if not available:
        del app.automation_handlers["mock-ingestion"]
    result = app.test_cli_runner().invoke(
        list_automations, ["--asset", str(root.id), "--as-json"]
    )
    assert result.exit_code == 0, result.output
    records = json.loads(result.output)
    assert len(records) == 1
    record = records[0]
    assert record["id"] == automation.id
    assert record["type"] == "mock-ingestion"
    assert record["available"] is available
    assert record["parameters"] == {"value": 21.0}
    assert record["source"] == {
        "id": automation.generator_id,
        "model": "MockIngestionGenerator",
        "version": "1.0",
        "config": {"sensor": sensors[0].id},
    }


@pytest.mark.parametrize("available", [True, False])
def test_ui_inspects_custom_and_unavailable_type(
    app,
    fresh_db,
    ingestion_plugin,
    ingestion_assets,
    setup_roles_users_fresh_db,
    available,
):
    root, sensors = ingestion_assets
    user = fresh_db.session.get(User, setup_roles_users_fresh_db["Test Prosumer User"])
    root.owner = user.account
    fresh_db.session.commit()
    make_automation(fresh_db, root, sensors[0])
    if available:
        app.automation_handlers["mock-ingestion"] = replace(
            app.automation_handlers["mock-ingestion"],
            display_name='Measurements <script>alert("label")</script>',
        )
    else:
        del app.automation_handlers["mock-ingestion"]
    with app.test_request_context(f"/assets/{root.id}/automations"):
        login_user(user)
        try:
            response = AssetCrudUI().automations(str(root.id))
        finally:
            logout_user()
    assert 'id="automationsTable-mock-ingestion"' in response
    if available:
        assert "Measurements &lt;script&gt;" in response
        assert '<script>alert("label")</script>' not in response
        assert r"\u003cscript\u003e" in response
        # The creation form offers the installed type, under the escaped name its tab uses.
        assert '<option value="mock-ingestion">Measurements &lt;script&gt;' in response
    else:
        assert "mock-ingestion (plugin unavailable)" in response
        # A type whose plugin is gone keeps its tab, but cannot be created.
        assert '<optgroup label="Plugin types">' not in response


def test_the_page_has_a_tab_for_a_type_it_can_come_to_list(
    app, fresh_db, ingestion_plugin, ingestion_assets, setup_roles_users_fresh_db
):
    """The tabs cover the types of the assets below the asset, too, whatever the page is listing right now.

    The page widens its own scope, and refreshes the listing without rendering its tabs again,
    so an automation of a type without a tab would have nowhere to be listed.
    """
    from flask import session
    from flask_security import login_user, logout_user

    from flexmeasures.data.models.user import User
    from flexmeasures.ui.views.assets.views import AssetCrudUI

    root, sensors = ingestion_assets
    user = fresh_db.session.get(User, setup_roles_users_fresh_db["Test Prosumer User"])
    root.owner = user.account
    child = [asset for asset in root.child_assets if asset.name != root.name][0]
    child.owner = user.account
    fresh_db.session.commit()
    # The only automation of this type sits on a child asset, and its plugin is not installed here,
    # so the page knows the type from that automation alone.
    make_automation(fresh_db, child, sensors[1])
    del app.automation_handlers["mock-ingestion"]

    with app.test_request_context(f"/assets/{root.id}/automations"):
        login_user(user)
        try:
            # The page was last left listing the asset's own automations only.
            session["automations_page_include_child_assets"] = False
            response = AssetCrudUI().automations(str(root.id))
        finally:
            logout_user()

    assert 'id="automationsTable-mock-ingestion"' in response
    assert "mock-ingestion (plugin unavailable)" in response


def tab_is_rendered_hidden(page: str, type_id: str) -> bool:
    """Whether the page renders a type's tab hidden and disabled, as it does until the listing holds one of its automations."""
    match = re.search(
        rf'<li class="nav-item( d-none)?" role="presentation">\s*<button class="nav-link[^"]*"( disabled)? id="{type_id}-tab"',
        page,
    )
    assert match is not None, f"no tab for {type_id}"
    hidden, disabled = match.groups()
    # A hidden tab that is not disabled could still be reached with the arrow keys.
    assert bool(hidden) == bool(disabled)
    return bool(hidden)


def test_the_page_renders_the_tabs_its_first_listing_holds_visible(
    app, fresh_db, ingestion_plugin, ingestion_assets, setup_roles_users_fresh_db
):
    """A plugin type's tab is rendered visible when the scope the page first lists holds one of its automations, so it does not pop in later.

    The built-in types are always shown, whatever the asset holds.
    """
    from flask import session
    from flask_security import login_user, logout_user

    from flexmeasures.data.models.user import User
    from flexmeasures.ui.views.assets.views import AssetCrudUI

    root, sensors = ingestion_assets
    user = fresh_db.session.get(User, setup_roles_users_fresh_db["Test Prosumer User"])
    root.owner = user.account
    child = [asset for asset in root.child_assets if asset.name != root.name][0]
    child.owner = user.account
    fresh_db.session.commit()

    def render(include_child_assets: bool) -> str:
        with app.test_request_context(f"/assets/{root.id}/automations"):
            login_user(user)
            try:
                session["automations_page_include_child_assets"] = include_child_assets
                return AssetCrudUI().automations(str(root.id))
            finally:
                logout_user()

    page = render(include_child_assets=True)
    assert not tab_is_rendered_hidden(page, "reporting")
    assert tab_is_rendered_hidden(page, "mock-ingestion")

    make_automation(fresh_db, child, sensors[1])
    assert not tab_is_rendered_hidden(
        render(include_child_assets=True), "mock-ingestion"
    )
    # The automation sits below the asset, so a page listing the asset's own automations starts without its tab.
    assert tab_is_rendered_hidden(render(include_child_assets=False), "mock-ingestion")


def tab_count(page: str, type_id: str) -> str:
    """The count a type's tab is rendered with."""
    match = re.search(
        rf'id="{type_id}-tab"[^>]*>[^<]*<span class="automation-count">\((\d+)\)</span>',
        page,
    )
    assert match is not None, f"no count on the {type_id} tab"
    return match.group(1)


def tab_open_at_first(page: str) -> str:
    """The type whose tab and table the page is rendered with in front."""
    tabs = re.findall(r'<button class="nav-link( active)?"[^>]*id="([\w-]+)-tab"', page)
    panes = re.findall(
        r'<div class="tab-pane fade( show active)?" id="([\w-]+)-tab-pane"', page
    )
    open_tabs = [type_id for active, type_id in tabs if active]
    open_panes = [type_id for active, type_id in panes if active]
    assert len(open_tabs) == 1 and open_tabs == open_panes, (open_tabs, open_panes)
    return open_tabs[0]


def test_the_page_renders_each_tab_with_the_count_of_its_first_listing(
    app, fresh_db, ingestion_plugin, ingestion_assets, setup_roles_users_fresh_db
):
    """Each tab arrives saying how many automations of its type the first listing holds, following the scope the page was last left on."""
    from flask import session
    from flask_security import login_user, logout_user

    from flexmeasures.data.models.user import User
    from flexmeasures.ui.views.assets.views import AssetCrudUI

    root, sensors = ingestion_assets
    user = fresh_db.session.get(User, setup_roles_users_fresh_db["Test Prosumer User"])
    root.owner = user.account
    child = [asset for asset in root.child_assets if asset.name != root.name][0]
    child.owner = user.account
    fresh_db.session.commit()

    def render(include_child_assets: bool) -> str:
        with app.test_request_context(f"/assets/{root.id}/automations"):
            login_user(user)
            try:
                session["automations_page_include_child_assets"] = include_child_assets
                return AssetCrudUI().automations(str(root.id))
            finally:
                logout_user()

    # An asset without automations opens on the first tab.
    assert tab_open_at_first(render(include_child_assets=True)) == "forecasting"

    make_automation(fresh_db, root, sensors[0])
    make_automation(fresh_db, child, sensors[1])
    page = render(include_child_assets=True)
    # The page opens on the first tab with automations in it, rather than on the empty Forecasts tab.
    assert tab_open_at_first(page) == "mock-ingestion"
    assert tab_count(page, "mock-ingestion") == "2"
    assert tab_count(page, "scheduling") == "0"
    # The child asset's automation is not listed when the page lists the asset's own automations only.
    assert tab_count(render(include_child_assets=False), "mock-ingestion") == "1"


def test_an_empty_asset_opens_on_a_built_in_tab_when_a_plugin_type_registered_first(
    app,
    fresh_db,
    ingestion_plugin,
    ingestion_assets,
    setup_roles_users_fresh_db,
    monkeypatch,
):
    """An asset without automations opens on a tab that is shown, even when a plugin type registered before the built-in types.

    A plugin type's tab is hidden while it lists nothing, so opening on it would leave the page without a tab in front.
    """
    from flask_security import login_user, logout_user

    from flexmeasures.data.models.user import User
    from flexmeasures.ui.views.assets import views
    from flexmeasures.ui.views.assets.views import AssetCrudUI

    root, _ = ingestion_assets
    user = fresh_db.session.get(User, setup_roles_users_fresh_db["Test Prosumer User"])
    root.owner = user.account
    fresh_db.session.commit()

    registered_types = views.get_automation_types()
    plugin_first = {"mock-ingestion": registered_types["mock-ingestion"]} | {
        type_id: handler
        for type_id, handler in registered_types.items()
        if type_id != "mock-ingestion"
    }
    monkeypatch.setattr(views, "get_automation_types", lambda: plugin_first)

    with app.test_request_context(f"/assets/{root.id}/automations"):
        login_user(user)
        try:
            page = AssetCrudUI().automations(str(root.id))
        finally:
            logout_user()
    assert tab_open_at_first(page) == "forecasting"
    assert tab_is_rendered_hidden(page, "mock-ingestion")


def test_window_options_are_refused_for_a_plugin_type(
    app, fresh_db, ingestion_plugin, ingestion_assets, tmp_path
):
    """A plugin type says for itself when its runs compute, so a window option is refused rather than dropped."""
    from flexmeasures.cli.data_add import add_automation

    root, sensors = ingestion_assets
    result = app.test_cli_runner().invoke(
        add_automation,
        ingestion_cli_args(tmp_path, root, sensors[0], "value: 3\n")
        + ["--start-offset", "1D,DB"],
    )
    assert result.exit_code != 0
    assert "--start-offset" in result.output
    assert "cannot be used with" in result.output
