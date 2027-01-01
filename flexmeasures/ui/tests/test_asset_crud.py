from datetime import datetime, timedelta, timezone

from flask import url_for
from sqlalchemy import event, select

import pytest
import json
import copy
import re

from flexmeasures.data.services.users import find_user_by_email
from flexmeasures.data.models.annotations import Annotation
from flexmeasures.data.models.data_sources import DataSource
from flexmeasures.data.models.generic_assets import GenericAsset
from flexmeasures.data.models.time_series import Sensor, TimedBelief
from flexmeasures.ui.tests.utils import (
    assert_asset_listing_filter_row,
    mock_asset_data,
    mock_asset_data_with_kpis,
    mock_asset_data_as_form_input,
    login,
    logout,
)

"""
Testing if our asset UI proceeds with the expected round trip.
Here, we mock the API responses (we have to, as our UI layer contacts FlexMeasures as a server, which does not run during tests).
The real logic tests are done in the api package, which is also the better place for that.
"""

api_path_assets = "http://localhost//api/v3_0/assets"


def sensor_has_beliefs(db, sensor) -> bool:
    return (
        db.session.scalar(
            select(TimedBelief.sensor_id)
            .where(TimedBelief.sensor_id == sensor.id)
            .limit(1)
        )
        is not None
    )


def test_assets_page_empty(db, client, as_prosumer_user1):
    asset_index = client.get(url_for("AssetCrudUI:index"), follow_redirects=True)
    assert asset_index.status_code == 200


def test_assets_page_filter_checkboxes(db, client, as_prosumer_user1):
    """The asset listing offers both filter checkboxes in one row: 'Top-level only' checked, 'Include public assets' not."""
    asset_index = client.get(url_for("AssetCrudUI:index"), follow_redirects=True)
    assert asset_index.status_code == 200
    assert_asset_listing_filter_row(asset_index.data)


def test_new_asset_page(client, setup_assets, as_admin):
    asset_page = client.get(url_for("AssetCrudUI:get", id="new"), follow_redirects=True)
    assert asset_page.status_code == 200
    assert b"Creating a new asset" in asset_page.data
    assert b'id="copySearchInput"' in asset_page.data
    assert b'value="Template"' in asset_page.data
    assert (
        b"You can search for any accessible asset here. We start by showing templates."
        in asset_page.data
    )


def test_asset_pages_tolerate_a_reference_to_a_sensor_that_is_gone(
    db, client, setup_assets, as_prosumer_user1
):
    """An asset's pages still render when its configuration refers to a sensor which no longer exists.

    References to a deleted sensor are cleaned up when the sensor is deleted through the code,
    so a sensor removed directly in the database leaves them in place.
    The pages have to show such a reference, rather than fail on it.
    """
    user = find_user_by_email("test_prosumer_user@seita.nl")
    asset = user.account.generic_assets[0]
    sensor_that_is_gone = 10**6  # No sensor has this id.
    asset.flex_context = {
        "consumption-price": {"sensor": sensor_that_is_gone},
        "inflexible-device-sensors": [sensor_that_is_gone],
    }
    asset.flex_model = {"state-of-charge": {"sensor": sensor_that_is_gone}}
    asset.sensors_to_show = [{"title": "Gone", "sensor": sensor_that_is_gone}]
    asset.sensors_to_show_as_kpis = [
        {"sensor": sensor_that_is_gone, "function": "sum", "title": "Gone"}
    ]
    db.session.add(asset)
    db.session.commit()
    asset_id = asset.id

    for view in ("context", "graphs", "properties"):
        page = client.get(
            url_for("AssetCrudUI:" + view, id=asset_id), follow_redirects=True
        )
        assert page.status_code == 200, f"the {view} page did not render"

    asset = db.session.get(GenericAsset, asset_id)
    assert (
        asset.validate_sensors_to_show() == []
    ), "a graph of a sensor which is gone is not offered to the chart"


@pytest.mark.parametrize(
    "view",
    [
        "get",  # tests redirect to context
        "context",
        "graphs",
        "properties",
        "auditlog",
        "automations",
    ],
)
def test_asset_page(db, client, setup_assets, as_prosumer_user1, view):
    user = find_user_by_email("test_prosumer_user@seita.nl")
    asset = user.account.generic_assets[0]
    db.session.expunge(user)

    asset_page = client.get(
        url_for(
            f"AssetCrudUI:{view}",
            id=asset.id,
            start_time="2022-10-01T00:00:00+02:00",
            end_time="2022-10-02T00:00:00+02:00",
        ),
        follow_redirects=True,
    )
    assert asset_page.status_code == 200
    if view == "graphs":
        assert b'id="fullBeliefInfoToggle"' in asset_page.data
        assert b"Full belief info" in asset_page.data
    if view == "automations":
        assert "Automations of".encode() in asset_page.data
        assert "Forecasts".encode() in asset_page.data
        assert "Schedules".encode() in asset_page.data
        assert "Reports".encode() in asset_page.data
        assert b'id="automationsTable-forecasting"' in asset_page.data
        assert b'id="automationsTable-scheduling"' in asset_page.data
        assert b'id="automationsTable-reporting"' in asset_page.data
        assert b"automation.type === automationType" in asset_page.data
        assert b"No automations of type" in asset_page.data
        assert b'id="automations_err"' in asset_page.data
        assert b"Could not load automations:" in asset_page.data
        # NB the automations listing is now one table per automation type, so there is no single #automationsTable to hide.
        assert b"`#automationsTable-${automationType}`" in asset_page.data
        assert b"columns.adjust();" in asset_page.data
        assert b'title: "Recurrence timezone"' in asset_page.data
        # The cell says how far off the run is; the clock time moved to its tooltip.
        assert b'title: "Next run"' in asset_page.data
        assert b"timeZone: timezone" in asset_page.data
        assert b'"next-run": nextRun(automation)' in asset_page.data
        assert (
            b'getHumanFriendlyDeltaOrTimeStr(automation["next-run"]' in asset_page.data
        )
        # The cursor is rendered in the automation's own timezone, so the label no longer says UTC.
        assert b"Cursor (UTC)" not in asset_page.data
        assert b">Cursor</h6>" in asset_page.data
        assert b"timezone: esc(automation.timezone)" in asset_page.data
        assert b'esc(res.cursor || "Not initialized yet")' in asset_page.data
        # The listing reaches below the asset, and refreshes itself.
        assert b"include-child-assets=${includeChildAssets}" in asset_page.data
        assert (
            b"setInterval(refreshAutomationsWhenIdle, REFRESH_INTERVAL_MS)"
            in asset_page.data
        )
        # A forecast or report automation can be given its generator's configuration on creation.
        assert b'id="automationConfig"' in asset_page.data
        assert b'id="automationGenerator"' in asset_page.data
        assert (
            b'readJsonField("#automationConfig", "Data generator config")'
            in asset_page.data
        )
        # It is the sending that matters, so pin the payload lines, not just the parsing.
        # The payload is assembled before it is sent, because a reused data source replaces both of these.
        assert (
            b'automationData["data-generator"] = generator || null;' in asset_page.data
        )
        assert b"automationData.config = config;" in asset_page.data
        assert (
            b"automationData.source = selectedAutomationSource.id;" in asset_page.data
        )
        # A schedule automation's generator follows from the asset, so it is not offered one.
        assert (
            b'$(".chooses-generator").toggle(typeChoosesGenerator() && template === null)'
            in asset_page.data
        )
        assert b'$("#automationType").val() !== "scheduling"' in asset_page.data
        # The per-automation panel is called Info, and reports the data source's configuration.
        assert b">Info</button>" in asset_page.data
        assert b"<h6>Data source</h6>" in asset_page.data
        assert b"res.source.config" in asset_page.data
    if view in ("get", "context"):
        assert "Show sensors".encode() in asset_page.data
        assert "Edit flex-context".encode() in asset_page.data
        assert "Structure".encode() in asset_page.data
        assert "Location".encode() in asset_page.data


def highlighted_menu_links(html: bytes) -> list[str]:
    """The links of the menu items marked active."""
    return re.findall(r'class="nav-item active".*?href="/([^"]*)"', html.decode(), re.S)


@pytest.mark.parametrize(
    "email, expected",
    [
        # Without the Assets item, a user reaches assets through My Account (#2864).
        ("test_prosumer_user@seita.nl", "accounts/{account_id}"),
        ("flexmeasures-admin@seita.nl", "assets"),
    ],
)
def test_asset_page_highlights_the_menu_item_leading_to_it(
    db, client, setup_assets, email, expected
):
    asset = find_user_by_email("test_prosumer_user@seita.nl").account.generic_assets[0]
    expected = expected.format(account_id=asset.account_id)
    login(client, email, "testtest")
    asset_page = client.get(
        url_for("AssetCrudUI:properties", id=asset.id), follow_redirects=True
    )
    logout(client)
    assert asset_page.status_code == 200
    assert highlighted_menu_links(asset_page.data) == [expected]


@pytest.mark.parametrize("default_view", ["Automations", "Graphs"])
def test_asset_page_opens_the_view_set_as_default(
    db, client, setup_assets, as_prosumer_user1, default_view
):
    """Clicking an asset opens the view the user set as their default, rather than Context."""
    user = find_user_by_email("test_prosumer_user@seita.nl")
    asset = user.account.generic_assets[0]
    db.session.expunge(user)

    with client.session_transaction() as session:
        session["default_asset_view"] = default_view

    asset_page = client.get(url_for("AssetCrudUI:get", id=asset.id))
    assert asset_page.status_code == 302
    assert asset_page.headers["Location"].endswith(
        "/assets/{}/{}".format(asset.id, default_view.lower())
    )


def test_automations_page_manager_can_set_timezones(client, setup_assets, as_admin):
    asset = setup_assets["wind-asset-1"]

    response = client.get(url_for("AssetCrudUI:automations", id=asset.id))

    assert response.status_code == 200
    assert b'id="automationTimezone"' in response.data
    assert f'value="{asset.timezone}"'.encode() in response.data
    assert b'<option value="Europe/Amsterdam"></option>' in response.data
    assert b'id="editAutomationModal"' in response.data
    assert b'id="editAutomationTimezone"' in response.data
    assert (
        b"Use five fields: minute, hour, day of month, month, day of week."
        in response.data
    )
    assert b"The local clock the recurrence is read in." in response.data
    assert b'timezone: $("#automationTimezone").val()' in response.data
    assert b'timezone: $("#editAutomationTimezone").val()' in response.data


def test_automations_page_offers_installed_plugin_types_for_creation(
    app, client, setup_assets, as_admin, monkeypatch
):
    """An installed plugin type can be created from the form, and its source picker searches the sources of its own generator class."""
    from flexmeasures.data.automations import register_automation_handler
    from flexmeasures.data.tests.plugins.mock_ingestion import __automation_types__

    asset = setup_assets["wind-asset-1"]
    response = client.get(url_for("AssetCrudUI:automations", id=asset.id))
    assert b'<optgroup label="Plugin types">' not in response.data

    monkeypatch.setattr(app, "automation_handlers", dict(app.automation_handlers))
    register_automation_handler(app, __automation_types__[0])
    response = client.get(url_for("AssetCrudUI:automations", id=asset.id))

    assert response.status_code == 200
    assert b'<optgroup label="Plugin types">' in response.data
    assert b'<option value="mock-ingestion">Mock ingestion</option>' in response.data
    assert (
        b'"display_name": "Mock ingestion", "parameters_example": "{\\"value\\": 42.0}", "source_model": "MockIngestionGenerator", "source_type": "ingestor", "type_id": "mock-ingestion"}'
        in response.data
    )
    # It declares its jobs safe to retry, so the form offers it those settings.
    assert (
        b'TYPES_RETRYING_JOBS = ["forecasting", "scheduling", "reporting", "mock-ingestion"]'
        in response.data
    )


@pytest.mark.parametrize(
    "args, error",
    [
        (
            {"start_time": "2022-10-01T00:00:00+02:00"},
            "Both start_time and end_time must be provided together.",
        ),
        (
            {"end_time": "2022-10-01T00:00:00+02:00"},
            "Both start_time and end_time must be provided together.",
        ),
        (
            {
                "start_time": "2022-10-01T00:00:00+02:00",
                "end_time": "2022-10-01T00:00:00+02:00",
            },
            "start_time must be before end_time.",
        ),
        (
            {
                "start_time": "2022-10-01T00:00:00",
                "end_time": "2022-10-02T00:00:00+02:00",
            },
            "Not a valid aware datetime",
        ),
    ],
)
def test_asset_page_dates_validation(
    db, client, setup_assets, as_prosumer_user1, args, error
):
    user = find_user_by_email("test_prosumer_user@seita.nl")
    asset = user.account.generic_assets[0]
    db.session.expunge(user)

    asset_page = client.get(
        url_for(
            "AssetCrudUI:graphs",
            id=asset.id,
            **args,
        ),
        follow_redirects=True,
    )
    assert error.encode() in asset_page.data
    assert "UNPROCESSABLE_ENTITY".encode() in asset_page.data


def test_graphs_page_preserves_saved_y_axis_setting_in_editor(
    db, client, setup_assets, as_admin
):
    """The graph editor keeps a saved per-graph y-axis setting when normalizing UI state."""
    asset = setup_assets["wind-asset-1"]
    asset.sensors_to_show = [
        {
            "title": "Power",
            "y-axis": "data",
            "plots": [{"sensor": asset.sensors[0].id}],
        }
    ]
    db.session.commit()

    page = client.get(
        url_for("AssetCrudUI:graphs", id=asset.id),
        follow_redirects=True,
    )

    assert page.status_code == 200
    assert b'"y-axis": "data"' in page.data
    assert b'item["y-axis"] = graph["y-axis"];' in page.data


@pytest.mark.parametrize(
    "sensors_to_show, stored",
    [
        (None, "null"),  # no graphs chosen: the editor starts from the suggested graphs
        ([], "[]"),  # no graphs: the editor starts from no graphs
    ],
)
def test_graphs_page_starts_editor_from_suggested_graphs_when_none_are_chosen(
    db, client, setup_assets, as_admin, sensors_to_show, stored
):
    """The graph editor starts from the suggested graphs (marked as such) only when sensors_to_show is not set, and does not save them unedited.

    Once graphs have been chosen, it offers to go back to suggested graphs.
    """
    asset = setup_assets["wind-asset-1"]
    asset.sensors_to_show = sensors_to_show
    db.session.commit()
    assert asset.sensors  # so there is something to suggest
    suggested_graphs = json.dumps(asset.suggested_sensors_to_show(), sort_keys=True)

    page = client.get(
        url_for("AssetCrudUI:graphs", id=asset.id),
        follow_redirects=True,
    )

    assert page.status_code == 200
    assert f"const storedSensorsToShow = {stored};".encode() in page.data
    assert b"let graphsAreSuggested = storedSensorsToShow === null;" in page.data
    assert (
        f"graphsAreSuggested ? {suggested_graphs} : storedSensorsToShow".encode()
        in page.data
    )
    assert b"if (graphsAreSuggested) {" in page.data
    assert b"Nothing to save: these graphs are suggested." in page.data
    # the subtle option to go back to suggested graphs shows only once graphs have been chosen
    assert (b'id="useSuggestedGraphsBtn"' in page.data) == (sensors_to_show is not None)


def test_add_asset(db, client, setup_assets, as_admin):
    """Add a new asset"""
    user = find_user_by_email("test_prosumer_user@seita.nl")
    mock_asset = mock_asset_data(account_id=user.account.id, as_list=False)

    response = client.post(
        url_for("AssetCrudUI:post", id="create"),
        follow_redirects=True,
        data=mock_asset_data_as_form_input(mock_asset),
    )
    assert response.status_code == 200  # response is HTML form
    assert "html" in response.content_type
    assert b"Creation was successful" in response.data
    assert mock_asset["name"] in str(response.data)
    assert str(mock_asset["latitude"]) in str(response.data)
    assert str(mock_asset["longitude"]) in str(response.data)


def test_edit_asset(db, client, setup_assets, as_admin):
    mock_asset = mock_asset_data_with_kpis(db=db, as_list=False)
    mock_asset["name"] = "Edited name"

    response = client.post(
        url_for("AssetCrudUI:post", id=1),
        follow_redirects=True,
        data=mock_asset_data_as_form_input(mock_asset),
    )
    assert response.status_code == 200
    assert b"Editing was successful" in response.data
    assert mock_asset["name"] in str(response.data)
    assert str(mock_asset["latitude"]) in str(response.data)
    assert str(mock_asset["longitude"]) in str(response.data)


def test_sensors_to_show_as_kpis_json(db, client, setup_assets, as_admin):
    mock_asset = mock_asset_data_with_kpis(db=db, as_list=False)

    # Test asset with invalid json
    ma_copy = copy.deepcopy(mock_asset)
    ma_copy["sensors_to_show_as_kpis"] = "not a json."
    response = client.post(
        url_for("AssetCrudUI:post", id=1),
        follow_redirects=True,
        data=mock_asset_data_as_form_input(ma_copy),
    )
    # how the UI works is that the page reloads with 200 but there is a an error message string that checks if the editing was successful or not
    assert response.status_code == 200
    assert b"Cannot edit asset:" in response.data
    assert b"Invalid JSON" in response.data

    # Test invalid function in the sensors_to_show_as_kpis
    ma_copy = copy.deepcopy(mock_asset)
    ma_copy["sensors_to_show_as_kpis"] = json.loads(ma_copy["sensors_to_show_as_kpis"])
    ma_copy["sensors_to_show_as_kpis"][0]["function"] = "not valid function"
    # Stringify the sensors_to_show_as_kpis
    ma_copy["sensors_to_show_as_kpis"] = json.dumps(ma_copy["sensors_to_show_as_kpis"])
    response = client.post(
        url_for("AssetCrudUI:post", id=1),
        follow_redirects=True,
        data=mock_asset_data_as_form_input(ma_copy),
    )
    assert response.status_code == 200
    assert b"Cannot edit asset:" in response.data
    assert b"Must be one of: sum, min, max, mean." in response.data


def test_delete_asset_with_data_requires_delete_data_permission(
    client, db, as_prosumer_user1, setup_assets
):
    """Deleting an asset that holds data requires the delete-data permission, which a member without a role lacks."""
    asset = setup_assets["wind-asset-2"]
    sensor = asset.sensors[0]
    assert sensor_has_beliefs(db, sensor)

    from flexmeasures.api.tests.utils import get_auth_token

    auth_token = get_auth_token(client, "test_prosumer_user@seita.nl", "testtest")
    api_response = client.delete(
        url_for("AssetAPI:delete", id=asset.id),
        headers={"Authorization": auth_token},
    )
    assert api_response.status_code == 403
    assert db.session.get(GenericAsset, asset.id) is not None
    assert sensor_has_beliefs(db, sensor)


@pytest.mark.parametrize("is_child", [False, True])
def test_delete_button_names_the_parent_and_the_ui_route_is_gone(
    client, db, as_admin, setup_accounts, setup_generic_asset_types, is_child
):
    """The delete button names the asset's parent, which the page moves on to after deleting the asset through the API.

    The button's script, which calls the API, is not run here.
    Deleting is no longer possible through a GET on a UI route.
    """
    parent = GenericAsset(
        name=f"parent-for-deletion-test-{is_child}",
        generic_asset_type=setup_generic_asset_types["battery"],
        owner=setup_accounts["Prosumer"],
        latitude=10,
        longitude=100,
    )
    db.session.add(parent)
    db.session.flush()
    child = GenericAsset(
        name=f"child-for-deletion-test-{is_child}",
        generic_asset_type=setup_generic_asset_types["battery"],
        owner=setup_accounts["Prosumer"],
        latitude=10,
        longitude=100,
        parent_asset_id=parent.id,
    )
    db.session.add(child)
    db.session.commit()
    asset = child if is_child else parent

    page = client.get(url_for("AssetCrudUI:properties", id=asset.id))
    expected_parent = str(parent.id) if is_child else ""
    assert (
        f'data-asset-id="{asset.id}" data-parent-asset-id="{expected_parent}"'.encode()
        in page.data
    )

    assert client.get(f"/assets/delete_with_data/{asset.id}").status_code == 404
    assert db.session.get(GenericAsset, asset.id) is not None


def test_assets_of_an_account_need_read_access_to_it(
    client, db, setup_assets, as_prosumer_user1
):
    """The page listing an account's assets names the account, so it is only for those who may read the account."""
    from flexmeasures.data.services.users import find_user_by_email

    own_account = find_user_by_email("test_prosumer_user@seita.nl").account
    other_account = find_user_by_email("test_dummy_user_3@seita.nl").account

    assert client.get(f"/assets/owned_by/{own_account.id}").status_code == 200
    response = client.get(f"/assets/owned_by/{other_account.id}")
    assert response.status_code == 403
    assert other_account.name.encode() not in response.data


def test_assets_of_an_account_offer_to_create_one_there(
    client, db, setup_assets, as_admin
):
    """The page listing an organisation's assets is titled after it, and creates new assets in it."""
    from flexmeasures.data.services.users import find_user_by_email

    account = find_user_by_email("test_prosumer_user@seita.nl").account
    response = client.get(f"/assets/owned_by/{account.id}")
    assert response.status_code == 200
    assert (
        f'<h2 class="fm-listing-title">Assets of {account.name}</h2>'.encode()
        in response.data
    )
    assert f'href="/assets/new?account_id={account.id}"'.encode() in response.data


def test_asset_listing_shows_asset_type_icons(client, db, setup_assets, as_admin):
    """The asset listing gets the icon of each asset type, the same as the asset tree shows."""
    from flexmeasures.ui.utils.view_utils import svg_asset_icon_name

    response = client.get(url_for("AssetCrudUI:index"))
    assert response.status_code == 200
    icons = re.search(rb"assetTypeIcons: (\{.*?\}),", response.data)
    assert icons is not None, "the asset listing does not embed the asset type icons"
    icons = json.loads(icons.group(1))
    assert icons["battery"] == svg_asset_icon_name("battery")
    assert icons["battery"] != svg_asset_icon_name("no-such-type")


def test_inherited_flex_context_in_editor(
    client, db, as_admin, setup_accounts, setup_generic_asset_types
):
    """The context page embeds the ancestor-defined flex-context fields for the editor.

    The editor renders these as uneditable cards for the fields not shadowed by a local field,
    so we assert on the embedded data rather than on rendered markup.
    """
    parent = GenericAsset(
        name="parent-for-flex-context-test",
        generic_asset_type=setup_generic_asset_types["battery"],
        owner=setup_accounts["Prosumer"],
    )
    db.session.add(parent)
    db.session.flush()
    price_sensor = Sensor(
        name="grid-price-for-flex-context-test",
        generic_asset=parent,
        event_resolution=timedelta(hours=1),
        unit="EUR/MWh",
    )
    db.session.add(price_sensor)
    db.session.flush()
    parent.flex_context = {
        "site-power-capacity": "2 MVA",
        "consumption-price": {"sensor": price_sensor.id},
    }

    child = GenericAsset(
        name="child-for-flex-context-test",
        generic_asset_type=setup_generic_asset_types["battery"],
        owner=setup_accounts["Prosumer"],
        parent_asset_id=parent.id,
        flex_context={"site-power-capacity": "1 MVA"},
    )
    db.session.add(child)
    db.session.commit()

    child_page = client.get(
        url_for("AssetCrudUI:context", id=child.id), follow_redirects=True
    )
    assert child_page.status_code == 200
    inherited = _extract_inherited_flex_context(child_page.data)
    # All ancestor-defined fields are embedded, each with its defining asset;
    # the editor decides at render time which are shadowed by local fields.
    assert inherited["site-power-capacity"]["value"] == "2 MVA"
    assert inherited["site-power-capacity"]["asset_id"] == parent.id
    assert (
        inherited["site-power-capacity"]["asset_name"] == "parent-for-flex-context-test"
    )
    assert inherited["consumption-price"]["value"] == {"sensor": price_sensor.id}
    # The child's own (shadowing) field is in the editor's local flex-context.
    assert b"1 MVA" in child_page.data

    # A top-level asset inherits nothing.
    parent_page = client.get(
        url_for("AssetCrudUI:context", id=parent.id), follow_redirects=True
    )
    assert parent_page.status_code == 200
    assert _extract_inherited_flex_context(parent_page.data) == {}


def _extract_inherited_flex_context(page_data: bytes) -> dict:
    """Parse the inherited flex-context JSON embedded in the context page for the editor."""
    match = re.search(rb"const inheritedFlexContext = (\{.*?\});", page_data)
    assert match, "inheritedFlexContext not found on the context page"
    return json.loads(match.group(1))


def test_asset_pages_point_at_fields_whose_sensor_was_deleted(
    client, db, as_admin, setup_accounts, setup_generic_asset_types
):
    """Each page of an asset whose flex-config lost a sensor shows a toast naming the fields, linking to the editor for them."""
    asset = GenericAsset(
        name="asset-with-fields-whose-sensor-was-deleted",
        generic_asset_type=setup_generic_asset_types["battery"],
        owner=setup_accounts["Prosumer"],
        flex_context={
            "site-power-capacity": "1 MVA",
            "production-price": {"sensor": None, "default": "10 EUR/MWh"},
            "commodities": [
                {
                    "commodity": "gas",
                    "consumption-price": {"sensor": None, "upper": "5 EUR/MWh"},
                }
            ],
        },
        flex_model={"soc-min": {"sensor": None, "lower": "0 kWh"}},
    )
    intact_asset = GenericAsset(
        name="asset-with-all-its-sensors",
        generic_asset_type=setup_generic_asset_types["battery"],
        owner=setup_accounts["Prosumer"],
        flex_context={"site-power-capacity": "1 MVA"},
    )
    db.session.add_all([asset, intact_asset])
    db.session.commit()

    for page in ("AssetCrudUI:context", "AssetCrudUI:graphs", "AssetCrudUI:properties"):
        response = client.get(url_for(page, id=asset.id), follow_redirects=True)
        assert response.status_code == 200
        toast = _extract_deleted_sensor_references_toast(response.data)
        assert toast is not None, f"no toast on {page}"
        assert (
            "Fields in the flex-context of this asset refer to a sensor that has been deleted: production-price, commodities &gt; 1 &gt; consumption-price."
            in toast
        )
        assert (
            url_for(
                "AssetCrudUI:context",
                id=asset.id,
                flex_context_field="production-price",
            )
            in toast
        )
        assert (
            "A field in the flex-model of this asset refers to a sensor that has been deleted: soc-min."
            in toast
        )
        assert url_for("AssetCrudUI:properties", id=asset.id) in toast

    response = client.get(
        url_for("AssetCrudUI:graphs", id=intact_asset.id), follow_redirects=True
    )
    assert response.status_code == 200
    assert _extract_deleted_sensor_references_toast(response.data) is None


def test_asset_pages_do_not_point_users_who_cannot_edit_at_the_editor(
    client, db, setup_accounts, setup_generic_asset_types
):
    """A user who can read an asset but not edit its flex-config cannot pick a new sensor, so gets no toast asking to."""
    public_asset = GenericAsset(
        name="public-asset-with-a-field-whose-sensor-was-deleted",
        generic_asset_type=setup_generic_asset_types["battery"],
        owner=None,
        flex_context={"production-price": {"sensor": None, "default": "10 EUR/MWh"}},
    )
    db.session.add(public_asset)
    db.session.commit()

    login(client, "test_prosumer_user_2@seita.nl", "testtest")
    response = client.get(url_for("AssetCrudUI:context", id=public_asset.id))
    logout(client)
    assert response.status_code == 200
    assert _extract_deleted_sensor_references_toast(response.data) is None


def _extract_deleted_sensor_references_toast(page_data: bytes) -> str | None:
    """Parse the message of the toast about fields whose sensor was deleted, if the page shows one."""
    match = re.search(
        rb'showToast\(("(?:[^"\\]|\\.)*"), "info", \{ delay: 15000, html: true \}\);',
        page_data,
    )
    return json.loads(match.group(1)) if match else None


def test_breadcrumb_cross_account_parent(
    db, client, setup_accounts, setup_generic_asset_types, as_prosumer_user1
):
    """
    When a Prosumer user views a child asset whose parent belongs to the Supplier
    account (asset trees may span organisations), the breadcrumb shows the parent
    as "(another organisation)", without its name, its account or a link to it,
    as the Prosumer user may not read it.
    """
    supplier_account = setup_accounts["Supplier"]
    prosumer_account = setup_accounts["Prosumer"]

    # Create a parent asset that lives in the Supplier account.
    supplier_parent = GenericAsset(
        name="breadcrumb-cross-account-parent",
        generic_asset_type=setup_generic_asset_types["wind"],
        owner=supplier_account,
        latitude=10.0,
        longitude=100.0,
    )
    db.session.add(supplier_parent)
    db.session.flush()

    # Create a child asset owned by the Prosumer account that points to the
    # Supplier-account parent. The validate_parent_asset schema validator only
    # runs when *editing* an existing asset (context.asset is set), so creating
    # this cross-account relationship directly in the DB is valid.
    prosumer_child = GenericAsset(
        name="breadcrumb-cross-account-child",
        generic_asset_type=setup_generic_asset_types["battery"],
        owner=prosumer_account,
        latitude=10.0,
        longitude=100.0,
        parent_asset_id=supplier_parent.id,
    )
    db.session.add(prosumer_child)
    db.session.commit()

    page = client.get(
        url_for("AssetCrudUI:context", id=prosumer_child.id),
        follow_redirects=True,
    )
    assert page.status_code == 200

    assert b"(another organisation)" in page.data
    assert supplier_account.name.encode() not in page.data
    assert supplier_parent.name.encode() not in page.data
    assert f"/assets/{supplier_parent.id}".encode() not in page.data


# ---------------------------------------------------------------------------
# Permission tests for the asset properties page
#
# ACL summary used by the tests below:
#   - GenericAsset.update    → any member of the owning organisation (+ consultants)
#   - GenericAsset.delete-data → organisation-admin or consultant only
#   - GenericAsset.create-children (child assets/sensors) → any organisation member
#   - Account.create-children (top-level assets) → organisation-admin or consultant
#
# "user_can_create_assets" (Account.edit-assets) gates the
# "Create asset" child-asset button on the properties page.
# The copy buttons have separate permission checks for their target locations.
# "user_can_update_asset" (GenericAsset.update) gates the "Edit asset" sidepanel.
# "user_can_delete_asset" (GenericAsset.edit-assets, plus delete-data if the asset holds data) gates the "Delete this asset" button.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "login_fixture, expect_copy_sibling, expect_copy_to_own",
    [
        # Site admin can create any asset → sibling copy;
        # asset is in their own organisation so "copy to own" is suppressed.
        ("as_admin", True, False),
        # Organisation-admin of same account → sibling copy; same suppression.
        ("as_prosumer_account_admin", True, False),
        # Plain organisation member: cannot create a top-level sibling,
        # and asset is already in their own organisation so "copy to own" is also False.
        ("as_prosumer_user1", False, False),
    ],
)
def test_copy_button_visibility_own_account_asset(
    db,
    client,
    setup_assets,
    request,
    login_fixture,
    expect_copy_sibling,
    expect_copy_to_own,
):
    """
    The copy-asset buttons on the properties page respect organisation-level
    'create-children' permissions.  The two buttons are independent:

    - "Copy this asset" (sibling copy) requires create-children on the owning
      organisation (organisation-admin or consultant).
    - "Copy to <org name>" requires create-children on the *current user's*
      organisation and is suppressed when the asset already belongs to it.

    Both can be visible simultaneously (e.g. a site admin viewing an asset in
    another organisation), but for these test cases the asset lives in the
    logged-in user's own organisation so the own-org button is always suppressed.
    """
    from flexmeasures.data.services.users import find_user_by_email

    user = find_user_by_email("test_prosumer_user@seita.nl")
    asset_id = user.account.generic_assets[0].id
    db.session.expunge(user)

    request.getfixturevalue(login_fixture)

    page = client.get(
        url_for("AssetCrudUI:properties", id=asset_id),
        follow_redirects=True,
    )
    assert page.status_code == 200

    if expect_copy_sibling:
        assert b"Copy this asset" in page.data
    else:
        assert b"Copy this asset" not in page.data

    # The own-org button label uses the actual organisation name, not a generic phrase.
    if expect_copy_to_own:
        assert b"Copy to Test Prosumer Account" in page.data
    else:
        assert b"Copy to Test Prosumer Account" not in page.data


def test_copy_to_own_account_button_for_cross_account_admin(
    db, client, public_asset, as_dummy_account_admin
):
    """
    An organisation-admin of a *different* organisation viewing a public asset should
    see 'Copy to Test Dummy Account' but not 'Copy this asset' (creating a public
    sibling requires site-admin privileges, which an organisation-admin does not have).
    """
    page = client.get(
        url_for("AssetCrudUI:properties", id=public_asset.id),
        follow_redirects=True,
    )
    assert page.status_code == 200
    assert b"Copy to Test Dummy Account" in page.data
    assert b"Copy this asset" not in page.data
    assert b"Create asset" not in page.data


@pytest.mark.parametrize(
    "login_fixture, expect_edit_panel",
    [
        # Site admin can update any asset.
        ("as_admin", True),
        # Account-admin of same account.
        ("as_prosumer_account_admin", True),
        # Plain account member: GenericAsset.update is open to all account
        # members by design, so the edit sidepanel IS shown.
        ("as_prosumer_user1", True),
    ],
)
def test_edit_panel_visibility_on_properties_page(
    db, client, setup_assets, request, login_fixture, expect_edit_panel
):
    """
    The 'Edit asset' sidepanel is gated on GenericAsset.update, which is
    intentionally open to every member of the owning account (not just admins).
    """
    from flexmeasures.data.services.users import find_user_by_email

    user = find_user_by_email("test_prosumer_user@seita.nl")
    asset_id = user.account.generic_assets[0].id
    db.session.expunge(user)

    request.getfixturevalue(login_fixture)

    page = client.get(
        url_for("AssetCrudUI:properties", id=asset_id),
        follow_redirects=True,
    )
    assert page.status_code == 200
    if expect_edit_panel:
        assert b"Edit asset" in page.data
    else:
        assert b"Edit asset" not in page.data


@pytest.mark.parametrize(
    "login_fixture, expect_delete_btn, expect_create_asset_btn",
    [
        # Site admin: can delete and create top-level assets.
        ("as_admin", True, True),
        # Account-admin of same account: same rights.
        ("as_prosumer_account_admin", True, True),
        # Plain account member: cannot delete an asset holding data or use the UI to add children.
        ("as_prosumer_user1", False, False),
    ],
)
def test_delete_and_create_buttons_on_properties_page(
    db,
    client,
    setup_assets,
    request,
    login_fixture,
    expect_delete_btn,
    expect_create_asset_btn,
):
    """
    Deleting an asset holding data and creating a child asset through the UI
    both require elevated rights.
    """
    from flexmeasures.data.services.users import find_user_by_email

    user = find_user_by_email("test_prosumer_user@seita.nl")
    asset_id = user.account.generic_assets[0].id
    db.session.expunge(user)

    request.getfixturevalue(login_fixture)

    page = client.get(
        url_for("AssetCrudUI:properties", id=asset_id),
        follow_redirects=True,
    )
    assert page.status_code == 200

    if expect_delete_btn:
        assert b"Delete this asset" in page.data
    else:
        assert b"Delete this asset" not in page.data

    if expect_create_asset_btn:
        assert b"Create asset" in page.data
    else:
        assert b"Create asset" not in page.data


def test_consultant_can_create_child_asset_from_properties_page(
    client, setup_generic_assets, as_consultant
):
    parent = setup_generic_assets["test_consultancy_client_asset"]

    page = client.get(url_for("AssetCrudUI:properties", id=parent.id))

    assert page.status_code == 200
    assert f"/assets/new?parent_asset_id={parent.id}".encode() in page.data


@pytest.mark.parametrize(
    "login_fixture, expect_data_query",
    [
        ("as_prosumer_account_admin", False),
        ("as_prosumer_user1", True),
    ],
)
def test_asset_page_checks_for_data_only_for_users_without_delete_data(
    db, client, setup_assets, request, login_fixture, expect_data_query
):
    """Who may delete data may delete the asset either way, so only for other users does the page query whether the asset holds data."""
    asset = setup_assets["wind-asset-2"]
    sensor = asset.sensors[0]
    assert sensor_has_beliefs(db, sensor)
    request.getfixturevalue(login_fixture)
    statements = []

    def record_statement(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement.lower())

    event.listen(db.engine, "before_cursor_execute", record_statement)
    try:
        response = client.get(url_for("AssetCrudUI:properties", id=asset.id))
    finally:
        event.remove(db.engine, "before_cursor_execute", record_statement)

    assert response.status_code == 200
    assert (
        any("from timed_belief" in statement for statement in statements)
        is expect_data_query
    )
    assert (b"Delete this asset" in response.data) is not expect_data_query


def test_member_may_delete_an_asset_without_data(
    db, client, setup_accounts, setup_generic_asset_types, as_prosumer_user1
):
    """A member without a role may delete an asset of their organisation whose sensors hold no data, as the API allows."""
    parent = GenericAsset(
        name="parent-a-member-may-delete",
        generic_asset_type=setup_generic_asset_types["battery"],
        owner=setup_accounts["Prosumer"],
    )
    child = GenericAsset(
        name="child-a-member-may-delete",
        generic_asset_type=setup_generic_asset_types["battery"],
        owner=setup_accounts["Prosumer"],
        parent_asset=parent,
    )
    sensor = Sensor(name="sensor-without-data", generic_asset=child, unit="kW")
    db.session.add_all([parent, child, sensor])
    db.session.commit()

    response = client.get(url_for("AssetCrudUI:properties", id=parent.id))
    assert response.status_code == 200
    assert b"Delete this asset" in response.data


def test_copy_button_does_not_claim_the_copy_cannot_be_deleted(
    db, client, setup_accounts, setup_generic_asset_types, as_prosumer_user1
):
    """A member may copy a child asset that holds data, and may delete the copy, as copies hold no data."""
    parent = GenericAsset(
        name="parent-of-an-asset-a-member-may-copy",
        generic_asset_type=setup_generic_asset_types["battery"],
        owner=setup_accounts["Prosumer"],
    )
    child = GenericAsset(
        name="asset-with-an-annotation-a-member-may-copy",
        generic_asset_type=setup_generic_asset_types["battery"],
        owner=setup_accounts["Prosumer"],
        parent_asset=parent,
    )
    db.session.add_all([parent, child])
    db.session.flush()
    child.annotations.append(
        Annotation(
            content="makes the asset hold data",
            start=datetime(2026, 1, 1, tzinfo=timezone.utc),
            end=datetime(2026, 1, 2, tzinfo=timezone.utc),
            source=DataSource(name="annotator", type="demo script"),
            type="label",
        )
    )
    db.session.commit()

    page = client.get(url_for("AssetCrudUI:properties", id=child.id))
    assert page.status_code == 200
    assert b"Copy this asset" in page.data
    assert b"Delete this asset" not in page.data
    assert b"you can copy but not delete" not in page.data


def test_group_field_hints_on_properties_page(
    db, client, as_admin, setup_accounts, setup_generic_asset_types
):
    """The properties page should hint at using the parent asset as `group`,
    depending on whether the (child's) parent or the asset itself defines a
    power-capacity in its flex-model."""

    # Parent with a power-capacity in its flex-model, and a child without a group set.
    parent_with_capacity = GenericAsset(
        name="parent-with-power-capacity",
        generic_asset_type=setup_generic_asset_types["battery"],
        owner=setup_accounts["Prosumer"],
        latitude=10,
        longitude=100,
        flex_model={"power-capacity": "400kW"},
    )
    db.session.add(parent_with_capacity)
    db.session.flush()

    child = GenericAsset(
        name="child-of-parent-with-power-capacity",
        generic_asset_type=setup_generic_asset_types["battery"],
        owner=setup_accounts["Prosumer"],
        latitude=10,
        longitude=100,
        parent_asset_id=parent_with_capacity.id,
    )
    db.session.add(child)
    db.session.flush()

    # A second child, which has joined its parent's group already.
    grouped_child = GenericAsset(
        name="child-in-parent-group",
        generic_asset_type=setup_generic_asset_types["battery"],
        owner=setup_accounts["Prosumer"],
        latitude=10,
        longitude=100,
        parent_asset_id=parent_with_capacity.id,
        flex_model={"group": {"asset": parent_with_capacity.id}},
    )
    db.session.add(grouped_child)

    # A third child, which lists its parent among several groups.
    child_in_two_groups = GenericAsset(
        name="child-in-two-groups",
        generic_asset_type=setup_generic_asset_types["battery"],
        owner=setup_accounts["Prosumer"],
        latitude=10,
        longitude=100,
        parent_asset_id=parent_with_capacity.id,
        flex_model={
            "group": [
                {"asset": child.id, "share": "1/3"},
                {"asset": parent_with_capacity.id, "share": "1/3"},
            ]
        },
    )
    db.session.add(child_in_two_groups)

    # Parent without children with power-capacity and without children (no hints).
    lone_asset = GenericAsset(
        name="lone-asset-no-hints",
        generic_asset_type=setup_generic_asset_types["battery"],
        owner=setup_accounts["Prosumer"],
        latitude=10,
        longitude=100,
    )
    db.session.add(lone_asset)
    db.session.commit()

    # (a) child whose parent has power-capacity: expect the "join parent group" hint.
    child_page = client.get(
        url_for("AssetCrudUI:properties", id=child.id),
        follow_redirects=True,
    )
    assert child_page.status_code == 200
    assert b"parent-with-power-capacity" in child_page.data
    assert b"power-capacity" in child_page.data
    assert f'group: {{"asset": {parent_with_capacity.id} }}'.encode() in child_page.data

    # (b) parent with power-capacity and children: expect the "children can join" hint.
    parent_page = client.get(
        url_for("AssetCrudUI:properties", id=parent_with_capacity.id),
        follow_redirects=True,
    )
    assert parent_page.status_code == 200
    assert b"Child assets can" in parent_page.data
    assert (
        f'group: {{"asset": {parent_with_capacity.id} }}'.encode() in parent_page.data
    )

    # (c) an asset with neither a parent with power-capacity, nor children with
    # power-capacity of its own: expect no hints.
    lone_page = client.get(
        url_for("AssetCrudUI:properties", id=lone_asset.id),
        follow_redirects=True,
    )
    assert lone_page.status_code == 200
    assert b"Consider setting" not in lone_page.data
    assert b"Child assets can" not in lone_page.data

    # (d) a child that has joined its parent's group already: no hint to join it.
    grouped_page = client.get(
        url_for("AssetCrudUI:properties", id=grouped_child.id),
        follow_redirects=True,
    )
    assert grouped_page.status_code == 200
    assert b"Consider setting" not in grouped_page.data
    # The page still knows the parent limits the group, for the `group` field's own info panel.
    assert b"const parentHasPowerCapacity = true;" in grouped_page.data

    # (e) nor for a child that lists its parent among several groups.
    two_groups_page = client.get(
        url_for("AssetCrudUI:properties", id=child_in_two_groups.id),
        follow_redirects=True,
    )
    assert two_groups_page.status_code == 200
    assert b"Consider setting" not in two_groups_page.data


def test_status_page_lists_only_real_sensors(
    db, client, setup_accounts, setup_generic_asset_types, as_admin
):
    """The status page asks the status endpoint about each sensor it lists.

    Fixed-value sensors stand in for flex-config quantities and have no row in the database,
    so listing them would only lead to status requests for their negative IDs, which cannot resolve to a sensor.
    """
    asset = GenericAsset(
        name="status-page-asset",
        generic_asset_type=setup_generic_asset_types["wind"],
        owner=setup_accounts["Prosumer"],
        latitude=10.0,
        longitude=100.0,
        flex_context={"site-power-capacity": "1 MVA"},
    )
    db.session.add(asset)
    power_sensor = Sensor(
        name="power",
        generic_asset=asset,
        event_resolution=timedelta(minutes=15),
        unit="MW",
    )
    db.session.add(power_sensor)
    db.session.flush()

    asset.sensors_to_show = [
        {"title": "Power", "sensor": power_sensor.id},
        {
            "title": "Capacity",
            "plots": [{"asset": asset.id, "flex-context": "site-power-capacity"}],
        },
    ]
    db.session.commit()

    page = client.get(url_for("AssetCrudUI:status", id=asset.id), follow_redirects=True)
    assert page.status_code == 200

    listed_sensors = json.loads(
        re.search(r"const sensors = (\[.*?\]);", page.data.decode(), re.DOTALL).group(1)
    )
    assert power_sensor.id in [sensor["id"] for sensor in listed_sensors]
    assert not [sensor for sensor in listed_sensors if sensor["id"] < 0]


def test_asset_status_page_tabs(db, client, setup_assets, as_prosumer_user1):
    """The status page splits sensor data from jobs, and opens the tab the user last looked at."""
    user = find_user_by_email("test_prosumer_user@seita.nl")
    asset = user.account.generic_assets[0]
    db.session.expunge(user)

    status_page = client.get(
        url_for("AssetCrudUI:status", id=asset.id), follow_redirects=True
    )
    assert status_page.status_code == 200
    assert b"Latest jobs of" in status_page.data
    assert b"Data connectivity for sensors of" in status_page.data
    # Without a recorded preference, the jobs tab opens, so only the jobs table loads.
    assert b'<a class="nav-link active" id="jobs-tab"' in status_page.data
    assert b'<a class="nav-link " id="sensors-tab"' in status_page.data
    assert b'initTable("jobs")' in status_page.data

    with client.session_transaction() as session:
        session["status_page_tab"] = "sensors"
    status_page = client.get(
        url_for("AssetCrudUI:status", id=asset.id), follow_redirects=True
    )
    assert status_page.status_code == 200
    assert b'<a class="nav-link active" id="sensors-tab"' in status_page.data
    assert b'<a class="nav-link " id="jobs-tab"' in status_page.data
    assert b'initTable("sensors")' in status_page.data


@pytest.mark.parametrize("remembered_tab", ["jobs", "sensors"])
def test_status_page_tables_are_not_built_on_page_load(
    db, client, setup_assets, as_prosumer_user1, remembered_tab
):
    """Neither status table opts into a class by which flexmeasures.js builds a DataTable on page load.

    Both the 'paginate' and the 'nav-on-click' class do so, the latter through clickableTable().
    Either one would build whichever table sits in the tab that is not open, using default options and no data source,
    and the page could then no longer initialise that table once its tab is opened, leaving it empty until a reload.
    """
    user = find_user_by_email("test_prosumer_user@seita.nl")
    asset = user.account.generic_assets[0]
    db.session.expunge(user)

    with client.session_transaction() as session:
        session["status_page_tab"] = remembered_tab
    status_page = client.get(
        url_for("AssetCrudUI:status", id=asset.id), follow_redirects=True
    )
    assert status_page.status_code == 200
    for table_id in (b"jobsTable", b"sensorStatusTable"):
        table_tag = re.search(
            rb'<table id="%s"[^>]*>' % table_id, status_page.data
        ).group()
        assert b"paginate" not in table_tag, table_tag
        assert b"nav-on-click" not in table_tag, table_tag
    # The jobs rows stay navigable, by the page applying that helper itself once it has built the table.
    assert (
        b'clickableTable(document.getElementById("jobsTable"), "URL")'
        in status_page.data
    )


def test_status_page_include_child_assets_toggle(
    db, client, setup_accounts, setup_generic_asset_types, as_prosumer_user1
):
    """The jobs tab offers a toggle for the jobs of sub-assets, which follows the user's session and is on by default."""
    parent = GenericAsset(
        name="parent-for-status-page-test",
        generic_asset_type=setup_generic_asset_types["battery"],
        owner=setup_accounts["Prosumer"],
    )
    db.session.add(parent)
    db.session.flush()
    child = GenericAsset(
        name="child-for-status-page-test",
        generic_asset_type=setup_generic_asset_types["battery"],
        owner=setup_accounts["Prosumer"],
        parent_asset_id=parent.id,
    )
    db.session.add(child)
    db.session.commit()

    status_page = client.get(
        url_for("AssetCrudUI:status", id=parent.id), follow_redirects=True
    )
    assert status_page.status_code == 200
    assert b"Include jobs of sub-assets" in status_page.data
    # Without a recorded preference, the jobs of sub-assets are included.
    assert b'id="includeChildAssets" checked' in status_page.data
    assert b"let includeChildAssets = true;" in status_page.data

    with client.session_transaction() as session:
        session["status_page_include_child_assets"] = False
    status_page = client.get(
        url_for("AssetCrudUI:status", id=parent.id), follow_redirects=True
    )
    assert status_page.status_code == 200
    assert b'id="includeChildAssets" checked' not in status_page.data
    assert b"let includeChildAssets = false;" in status_page.data

    # An asset without sub-assets has nothing to include, so it is not asked about.
    child_status_page = client.get(
        url_for("AssetCrudUI:status", id=child.id), follow_redirects=True
    )
    assert child_status_page.status_code == 200
    assert b"Include jobs of sub-assets" not in child_status_page.data


def test_edit_asset_refuses_a_parent_in_another_account(
    db, client, setup_accounts, setup_generic_asset_types, as_prosumer_user1
):
    """The UI edit form may not hang an asset under an asset of another account without permission to add assets under it."""
    own_asset = GenericAsset(
        name="own asset",
        generic_asset_type=setup_generic_asset_types["battery"],
        owner=setup_accounts["Prosumer"],
    )
    foreign_asset = GenericAsset(
        name="foreign site",
        generic_asset_type=setup_generic_asset_types["battery"],
        owner=setup_accounts["Supplier"],
    )
    db.session.add_all([own_asset, foreign_asset])
    db.session.commit()
    try:
        form_input = mock_asset_data_as_form_input(
            dict(
                id=own_asset.id,
                name=own_asset.name,
                generic_asset_type_id=own_asset.generic_asset_type_id,
                account_id=own_asset.account_id,
                latitude=None,
                longitude=None,
                external_id=None,
            )
        )
        form_input["latitude"] = ""
        form_input["longitude"] = ""
        form_input["parent_asset_id"] = foreign_asset.id
        response = client.post(
            url_for("AssetCrudUI:post", id=own_asset.id),
            follow_redirects=True,
            data=form_input,
        )
        assert response.status_code == 200
        assert b"Editing was successful" not in response.data
        assert b"belongs to another organisation" in response.data
        db.session.expire_all()
        assert db.session.get(GenericAsset, own_asset.id).parent_asset_id is None
    finally:
        db.session.rollback()
        db.session.delete(db.session.get(GenericAsset, own_asset.id))
        db.session.delete(db.session.get(GenericAsset, foreign_asset.id))
        db.session.commit()
