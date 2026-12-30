from flask import request, current_app
from flask_security import login_required
from flask_security.core import current_user
from sqlalchemy import Select, select

from flexmeasures.auth.policy import user_has_admin_access
from flexmeasures.data.queries.generic_assets import get_asset_group_queries
from flexmeasures.data import db
from flexmeasures.ui.views import flexmeasures_ui
from flexmeasures.ui.utils.view_utils import render_flexmeasures_template, clear_session
from flexmeasures.data.models.generic_assets import get_bounding_box_of_assets
from flexmeasures.data.models.user import Account
from flexmeasures.data.services.asset_grouping import (
    AssetGroup,
)


def load_asset_groups(queries: dict[str, Select]) -> list[AssetGroup]:
    """Load the assets of each group, leaving out empty groups, and putting the largest groups first."""
    groups = [AssetGroup(name, asset_query=query) for name, query in queries.items()]
    return sorted(
        (group for group in groups if group.count > 0),
        key=lambda group: group.count,
        reverse=True,
    )


# Dashboard (default root view, see utils/app_utils.py)
@flexmeasures_ui.route("/dashboard")
@login_required
def dashboard_view():
    """Dashboard view.
    This is the default landing page.
    It shows a map with the location of all of the assets in the user's account,
    or all assets if the user is an admin.
    Assets are grouped by asset type, which leads to map layers and asset counts by type.
    Admins get to see all assets.
    Admins and consultants can also group assets by organisation: the page holds both groupings, so it can switch between them by itself.
    """
    msg = ""
    session_cleared = "clear-session" in request.values
    if session_cleared:
        clear_session()
        msg = "Your session was cleared."
    aggregate_type_groups = current_app.config.get("FLEXMEASURES_ASSET_TYPE_GROUPS", {})

    # Each grouping we offer, by name, with its asset groups (largest first)
    groupings: dict[str, list[AssetGroup]] = {
        "type": load_asset_groups(
            get_asset_group_queries(
                group_by_type=True, custom_aggregate_type_groups=aggregate_type_groups
            )
        )
    }
    if user_has_admin_access(current_user, "read") or current_user.has_role(
        "consultant"
    ):
        groupings["organisation"] = load_asset_groups(
            get_asset_group_queries(group_by_type=False, group_by_account=True)
        )
    group_by_accounts = request.args.get("group_by_accounts", "0") != "0"
    selected_grouping = (
        "organisation" if group_by_accounts and "organisation" in groupings else "type"
    )

    # Every accessible asset has a type, and an asset can be in several groups, but we show and count it once
    assets = {
        asset.id: asset for group in groupings["type"] for asset in group.assets
    }.values()
    num_assets_without_location = sum(asset.location is None for asset in assets)

    # Organisation names are unique, so they tell which organisation page a group links to
    account_ids = dict(
        db.session.execute(
            select(Account.name, Account.id).filter(
                Account.name.in_(
                    [group.name for group in groupings.get("organisation", [])]
                )
            )
        ).all()
    )
    # The asset types of the assets on the map, for making icons, which the map refers to by the ID of the asset type:
    # the names of asset types are free text, so they make no names for JavaScript variables.
    asset_types = sorted(
        {asset.generic_asset_type for asset in assets if asset.location},
        key=lambda asset_type: asset_type.id,
    )

    bounding_box = get_bounding_box_of_assets(user=current_user)

    # If the bounding box is the server default, prompt the user to share their location
    prompt_user_for_location = False
    if bounding_box == current_app.config["FLEXMEASURES_DEFAULT_BOUNDING_BOX"]:
        prompt_user_for_location = True

    return render_flexmeasures_template(
        "dashboard.html",
        message=msg,
        session_cleared=session_cleared,
        mapboxAccessToken=current_app.config.get("MAPBOX_ACCESS_TOKEN", ""),
        bounding_box=bounding_box,
        prompt_user_for_location=prompt_user_for_location,
        asset_types=asset_types,
        assets=assets,
        groupings=groupings,
        selected_grouping=selected_grouping,
        account_ids=account_ids,
        num_assets_without_location=num_assets_without_location,
        aggregate_type_groups=aggregate_type_groups,
    )
