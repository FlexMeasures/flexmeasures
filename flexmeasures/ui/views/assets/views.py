from __future__ import annotations

from collections import Counter
import json
from sqlalchemy import select
from flask import redirect, url_for, current_app, request, session
from flask_classful import FlaskView, route
from flask_security import login_required, current_user
from webargs.flaskparser import use_kwargs
from marshmallow import ValidationError
from pytz import all_timezones

from flexmeasures.data import db
from flexmeasures.data.automations import get_automation_types
from flexmeasures.data.services.automations import (
    retries_failed_jobs,
    types_retrying_dispatch,
    user_administers_automations,
)
from flexmeasures.auth.policy import check_access
from flexmeasures.auth.error_handling import unauthorized_handler
from flexmeasures.data.schemas import StartEndTimeSchema
from flexmeasures.data.services.generic_assets import (
    check_parent_asset_access,
    create_asset,
    patch_asset,
    get_readable_offspring,
)
from flexmeasures.data.models.generic_assets import (
    GenericAsset,
    GenericAssetType,
    get_bounding_box_of_assets,
)
from flexmeasures.data.schemas.generic_assets import GenericAssetSchema as AssetSchema
from flexmeasures.ui.utils.view_utils import asset_type_icons
from flexmeasures.data.models.user import Account
from flexmeasures.utils.time_utils import duration_isoformat, get_timezone
from flexmeasures.utils.secrets_utils import get_secret_overview
from flexmeasures.ui.utils.view_utils import render_flexmeasures_template
from flexmeasures.ui.views.assets.forms import NewAssetForm, AssetForm
from flexmeasures.ui.views import (
    ATTRIBUTES_FIELD_LABEL,
    ATTRIBUTES_FIELD_DESCRIPTION,
)
from flexmeasures.ui.utils.auth_utils import (
    user_can_access,
    user_can_create_assets,
    user_can_create_children,
    user_can_delete,
    user_can_update,
)
from flexmeasures.ui.views.connectors import render_asset_connectors
from flexmeasures.ui.views.assets.utils import (
    get_asset_by_id_or_raise_notfound,
    get_inherited_flex_context,
    get_list_assets_chart,
    add_child_asset,
    readable_site_asset,
    schema_example,
)
from flexmeasures.ui.utils.breadcrumb_utils import (
    ANOTHER_ORGANISATION,
    get_breadcrumb_info,
    viewer_may_read,
)
from flexmeasures.data.services.sensors import (
    get_asset_sensors_metadata,
)
from flexmeasures.ui.utils.view_utils import available_units
from flexmeasures.data.models.charts.chart_types import ASSET_CHART_TYPES

"""
Asset crud view.
"""

asset_schema = AssetSchema()


def _account_and_parent_for_new_asset(
    account_id: str, parent_asset_id: str
) -> tuple[Account | None, GenericAsset | None, tuple[str, int] | None]:
    """Look up the account and parent asset given for a new asset, and check that the user may see the parent.

    Returns the account (the parent's owner, if no account is given), the parent asset, and a response if there is a problem.
    """
    account = None
    parent_asset = None
    if account_id:
        if not str(account_id).isdigit():
            return None, None, ("The account_id needs to be a number.", 422)
        account = db.session.get(Account, int(account_id))
        if account is None:
            return None, None, ("Organisation not found.", 404)
    if parent_asset_id:
        if not str(parent_asset_id).isdigit():
            return None, None, ("The parent_asset_id needs to be a number.", 422)
        parent_asset = db.session.get(GenericAsset, int(parent_asset_id))
        if parent_asset is None:
            return None, None, ("Parent asset not found.", 404)
        # Do not show anything about a parent asset the user may not see (its name, location or account)
        check_access(parent_asset, "read")
        if account is None:
            account = parent_asset.owner  # None for a public parent asset
        else:
            # A parent in another account than the given one is fine, if the user may place assets there
            check_parent_asset_access(parent_asset, account.id)
    return account, parent_asset, None


def _breadcrumb_for_new_asset(
    account: Account | None, parent_asset: GenericAsset | None
) -> dict | None:
    """Say where a new asset will belong: under its parent asset, or else its account, if either is known already."""
    entity = parent_asset or account
    return get_breadcrumb_info(entity) if entity is not None else None


def child_asset_row(asset: GenericAsset) -> dict:
    """An asset as the asset listings get it from the API, with the fields they show."""
    return {
        "id": asset.id,
        "name": asset.name,
        "generic_asset_type": {"name": asset.generic_asset_type.name},
        "owner": (
            {"id": asset.owner.id, "name": asset.owner.name}
            if asset.owner is not None
            else None
        ),
        "latitude": asset.latitude,
        "longitude": asset.longitude,
        "sensors": [sensor.id for sensor in asset.sensors],
    }


class AssetCrudUI(FlaskView):
    """
    These views help us offer a Jinja2-based UI.
    If endpoints create/change data, we aim to use the logic and authorization in the actual API,
    so these views simply call the API functions,and deal with the response.
    """

    route_base = "/assets"
    trailing_slash = False

    @login_required
    def index(self, msg="", **kwargs):
        """GET from /assets

        List the user's assets. For admins, list across all accounts.
        """

        return render_flexmeasures_template(
            "assets/assets.html",
            asset_type_icons=asset_type_icons(),
            message=msg,
            account=None,
            user_can_create_assets=user_can_create_assets(),
        )

    @login_required
    def owned_by(self, account_id: str):
        """GET /assets/owned_by/<account_id>"""
        msg = ""
        account: Account | None = (
            db.session.get(Account, int(account_id)) if account_id.isdigit() else None
        )
        if account is None:
            assets = []
            msg = f"Organisation {account_id} unknown."
        else:
            check_access(account, "read")
            assets = account.generic_assets
        return render_flexmeasures_template(
            "assets/assets.html",
            asset_type_icons=asset_type_icons(),
            account=account,
            assets=assets,
            msg=msg,
            user_can_create_assets=user_can_create_assets(),
            breadcrumb_info=get_breadcrumb_info(account) if account else None,
        )

    @login_required
    def get(self, id: str, **kwargs):
        """/assets/<id>"""
        """
        This is a kind of utility view that redirects to the default asset view, either Context or the one saved in the user session.
        """
        if id == "new":  # show empty asset creation form
            parent_asset_id = request.args.get("parent_asset_id", "")
            account_id = request.args.get("account_id", "")

            asset_form = NewAssetForm()
            asset_form.with_options()
            bounding_box = get_bounding_box_of_assets(user=current_user)

            # If the bounding box is the server default, prompt the user to share their location
            prompt_user_for_location = False
            if bounding_box == current_app.config["FLEXMEASURES_DEFAULT_BOUNDING_BOX"]:
                prompt_user_for_location = True

            parent_asset_name = ""
            account, parent_asset, problem = _account_and_parent_for_new_asset(
                account_id, parent_asset_id
            )
            if problem:
                return problem
            if parent_asset is not None:
                parent_asset_name = parent_asset.name
                if parent_asset.latitude and parent_asset.longitude:
                    asset_form.latitude.data = parent_asset.latitude
                    asset_form.longitude.data = parent_asset.longitude

            if account and not user_can_create_assets(account=account):
                return unauthorized_handler(None, [])

            if account:  # Pre-set account
                asset_form.account_id.data = str(account.id)

            asset_types = db.session.scalars(
                select(GenericAssetType).order_by(GenericAssetType.name)
            ).all()

            return render_flexmeasures_template(
                "assets/asset_new.html",
                asset_form=asset_form,
                msg="",
                bounding_box=bounding_box,
                prompt_user_for_location=prompt_user_for_location,
                mapboxAccessToken=current_app.config.get("MAPBOX_ACCESS_TOKEN", ""),
                parent_asset_name=parent_asset_name,
                parent_asset_id=parent_asset_id,
                account=account,
                asset_types=asset_types,
                breadcrumb_info=_breadcrumb_for_new_asset(account, parent_asset),
            )

        # otherwise, redirect to the default asset view
        default_asset_view = session.get("default_asset_view", "Context")
        return redirect(
            url_for(
                "AssetCrudUI:{}".format(default_asset_view.replace(" ", "").lower()),
                id=id,
                **kwargs,
            )
        )

    @login_required
    @route("/<id>/context")
    def context(self, id: str, **kwargs):
        """/assets/<id>/context"""
        asset = get_asset_by_id_or_raise_notfound(id)
        check_access(asset, "read")
        assets = get_list_assets_chart(asset, base_asset=asset)
        assets = add_child_asset(asset, assets)
        current_asset_sensors = [
            {
                "name": sensor.name,
                "resolution": duration_isoformat(sensor.event_resolution),
                "unit": sensor.unit,
                "link": url_for("SensorUI:get", id=sensor.id),
            }
            for sensor in asset.sensors
        ]

        site_asset = readable_site_asset(asset)

        from flexmeasures.data.schemas.scheduling import UI_FLEX_CONTEXT_SCHEMA

        return render_flexmeasures_template(
            "assets/asset_context.html",
            assets=assets,
            asset=asset,
            flex_context_schema=UI_FLEX_CONTEXT_SCHEMA,
            inherited_flex_context=get_inherited_flex_context(asset),
            current_asset_sensors=current_asset_sensors,
            site_asset=site_asset,
            user_can_create_children=user_can_create_children(asset),
            user_can_trigger_schedules=user_can_access(asset, "trigger-schedules"),
            mapboxAccessToken=current_app.config.get("MAPBOX_ACCESS_TOKEN", ""),
            current_page="Context",
            available_units=available_units(),
        )

    @login_required
    @route("/<id>/sensors/new")
    def create_sensor(self, id: str):
        """GET to /assets/<id>/sensors/new"""
        asset = get_asset_by_id_or_raise_notfound(id)
        check_access(asset, "edit-sensors")

        return render_flexmeasures_template(
            "sensors/sensor_new.html",
            asset=asset,
            available_units=available_units(),
            available_timezones=all_timezones,
            # Go by what the asset uses already, or else by the timezone of the user
            default_timezone=(
                asset.timezone
                if asset.has_attribute("timezone") or asset.sensors
                else str(get_timezone(of_user=True))
            ),
        )

    @login_required
    @route("/<id>/status")
    def status(self, id: str):
        """GET from /assets/<id>/status to show the staleness of the asset's sensors."""
        asset = get_asset_by_id_or_raise_notfound(id)
        check_access(asset, "read")

        status_data = get_asset_sensors_metadata(asset)

        return render_flexmeasures_template(
            "sensors/status.html",
            asset=asset,
            sensors=status_data,
            current_page="Status",
        )

    @login_required
    @route("/<id>/connectors")
    def connectors(self, id: str):
        """GET from /assets/<id>/connectors to show the connectors which pair the devices of the asset."""
        asset = get_asset_by_id_or_raise_notfound(id)
        check_access(asset, "read")
        return render_asset_connectors(asset)

    @login_required
    @route("/<id>/automations")
    def automations(self, id: str):
        """GET from /assets/<id>/automations to show the automations defined on the asset."""
        asset = get_asset_by_id_or_raise_notfound(id)
        check_access(asset, "read")
        # The page holds a tab for every type it can come to list, rather than the types its current scope holds:
        # the scope is widened on the page itself, which refreshes the listing without rendering the tabs again,
        # and an automation of a type without a tab would have nowhere to be listed.
        # The page then hides each plugin type's tab while the listing has none of that type,
        # so a server with many plugins does not crowd every asset with tabs it has no use for.
        assets_it_can_list = [asset] + get_readable_offspring(asset)
        registered_types = get_automation_types()
        # The built-in types keep their tab even when empty, as that is where their empty-table hint says how to create one.
        always_shown_automation_types = [
            type_id
            for type_id, handler in registered_types.items()
            if handler.generator_class is None
        ]
        # The page first lists the scope the user last chose, so the tabs of the types it holds are rendered visible rather than popping in once the listing arrives.
        assets_in_scope = (
            assets_it_can_list
            if session.get("automations_page_include_child_assets", True)
            else [asset]
        )
        # Each tab also says how many automations it lists, counted here for the first listing, as the monitoring filter starts at showing all of them.
        automation_counts_at_first = Counter(
            automation.type
            for asset_in_scope in assets_in_scope
            for automation in asset_in_scope.automations
        )
        automation_types_shown_at_first = set(always_shown_automation_types) | set(
            automation_counts_at_first
        )

        automation_types = {
            type_id: handler.display_name
            for type_id, handler in registered_types.items()
        } | {
            automation.type: f"{automation.type} (plugin unavailable)"
            for asset_it_can_list in assets_it_can_list
            for automation in asset_it_can_list.automations
            if automation.type not in registered_types
        }
        # The page opens on the first tab with automations in it, rather than on an empty one next to it.
        # An asset without any opens on the first built-in tab, as a plugin type's tab is hidden while it lists nothing,
        # and after that the tab stays where the user puts it.
        automation_type_open_at_first = next(
            (
                type_id
                for type_id in automation_types
                if automation_counts_at_first[type_id] > 0
            ),
            next(
                iter(always_shown_automation_types), next(iter(automation_types), None)
            ),
        )

        return render_flexmeasures_template(
            "assets/asset_automations.html",
            asset=asset,
            available_timezones=all_timezones,
            automation_types=automation_types,
            always_shown_automation_types=always_shown_automation_types,
            # The forms only offer the retry settings that the chosen type takes.
            automation_types_retrying_jobs=[
                type_id for type_id in registered_types if retries_failed_jobs(type_id)
            ],
            automation_types_retrying_dispatch=types_retrying_dispatch(),
            automation_types_shown_at_first=automation_types_shown_at_first,
            automation_counts_at_first=automation_counts_at_first,
            automation_type_open_at_first=automation_type_open_at_first,
            # Only an installed plugin type can be created, so a type whose plugin is gone gets a tab but no place in the creation form.
            # Its data sources are recorded under the generator's base, which is what narrows the form's source picker to sources of this type.
            plugin_automation_types=[
                dict(
                    type_id=type_id,
                    display_name=handler.display_name,
                    source_type=handler.generator_class.__data_generator_base__,
                    # A plugin type brings no example of its own, so its empty JSON fields show what its schemas load.
                    config_example=schema_example(
                        handler.generator_class._config_schema
                    ),
                    parameters_example=schema_example(
                        handler.generator_class._parameters_schema
                    ),
                    # Plugin types can share a generator base, and only a source of the type's own generator class can be reused.
                    source_model=handler.generator_class.__name__,
                )
                for type_id, handler in registered_types.items()
                if handler.generator_class is not None
            ],
            # Managing an automation is gated like running one, so both follow create-children.
            user_can_manage_automations=user_can_create_children(asset),
            user_can_create_children=user_can_create_children(asset),
            user_can_change_monitoring=user_administers_automations(
                current_user, asset
            ),
            user_can_assign_run_user=user_administers_automations(current_user, asset),
            current_page="Automations",
        )

    @login_required
    def post(self, id: str):  # noqa: C901
        """
        Either "create" a new asset from POST data.
        Or, if an actual ID is given, patch the existing asset with POST data.
        """
        asset: GenericAsset = None

        if id == "create":
            asset_form = NewAssetForm()
            asset_form.with_options()

            account, account_error = asset_form.set_account()
            asset_type, asset_type_error = asset_form.set_asset_type()

            check_access(account, "edit-assets")

            form_valid = asset_form.validate_on_submit()

            # Fill up the form with useful errors for the user
            if account_error is not None and asset_form.account_id:
                form_valid = False
                asset_form.account_id.errors.append(account_error)
            if asset_type_error is not None:
                form_valid = False
                asset_form.generic_asset_type_id.errors.append(asset_type_error)

            # Create new asset or return the form for new assets with a message
            if form_valid and asset_type is not None:
                post_args = asset_form.to_json()
                if post_args.get("account_id") == -1:
                    del post_args["account_id"]

                # do our validation here already, so we can display errors nicely
                errors = asset_schema.validate(post_args)
                if errors:
                    fields = list(asset_form._fields.keys())
                    for field in [f for f in fields if f in errors]:
                        asset_form._fields[field].errors.append(errors[field])
                    asset = None
                else:
                    loaded_data = asset_schema.load(post_args)
                    asset = create_asset(loaded_data)
                    db.session.commit()
                    session["msg"] = "Creation was successful."
            if asset is None:
                # Display the errors
                bounding_box = get_bounding_box_of_assets(user=current_user)
                parent_asset_id = str(asset_form.parent_asset_id.data or "")
                parent_asset = (
                    db.session.get(GenericAsset, int(parent_asset_id))
                    if parent_asset_id.isdigit()
                    else None
                )
                if parent_asset is not None and not viewer_may_read(parent_asset):
                    parent_asset = None
                return render_flexmeasures_template(
                    "assets/asset_new.html",
                    asset_form=asset_form,
                    msg="Cannot create asset.",
                    parent_asset_id=asset_form.parent_asset_id.data or "",
                    bounding_box=bounding_box,
                    mapboxAccessToken=current_app.config.get("MAPBOX_ACCESS_TOKEN", ""),
                    breadcrumb_info=_breadcrumb_for_new_asset(account, parent_asset),
                )

        else:
            asset = get_asset_by_id_or_raise_notfound(id)
            check_access(asset, "edit-assets")
            asset_form = AssetForm()
            asset_form.with_options()
            if not asset_form.validate_on_submit():
                session["msg"] = f"Cannot edit asset: {asset_form.errors}"
                return redirect(url_for("AssetCrudUI:properties", id=id))
            try:
                # A schema per request, with the asset under the key its validators read (e.g. the parent's account check).
                patch_asset_schema = AssetSchema(partial=True, exclude=["account_id"])
                patch_asset_schema.context = {"asset": asset}
                loaded_asset_data = patch_asset_schema.load(asset_form.to_json())
                patch_asset(asset, loaded_asset_data)
                db.session.commit()
                session["msg"] = "Editing was successful."
            except ValidationError as ve:
                db.session.rollback()
                # we are redirecting to the properties page, there we cannot show errors in form
                session["msg"] = f"Cannot edit asset: {ve.messages}"
            except Exception as exc:
                db.session.rollback()
                session["msg"] = "Cannot edit asset: An error occurred."
                current_app.logger.error(exc)

        return redirect(url_for("AssetCrudUI:properties", id=asset.id))

    @login_required
    @route("/<id>/auditlog")
    def auditlog(self, id: str):
        """/assets/<id>/auditlog"""
        asset = get_asset_by_id_or_raise_notfound(id)
        check_access(asset, "read")

        return render_flexmeasures_template(
            "assets/asset_audit_log.html",
            asset=asset,
            current_page="Audit Log",
        )

    @login_required
    @use_kwargs(StartEndTimeSchema, location="query")
    @route("/<id>/graphs")
    def graphs(self, id: str, start_time=None, end_time=None):
        """/assets/<id>/graphs"""

        asset = get_asset_by_id_or_raise_notfound(id)
        check_access(asset, "read")
        asset_kpis = asset.sensors_to_show_as_kpis

        has_kpis = False
        if len(asset_kpis) > 0:
            has_kpis = True

        asset_form = AssetForm()
        asset_form.with_options()
        asset_form.process(obj=asset)

        site_asset = readable_site_asset(asset)

        return render_flexmeasures_template(
            "assets/asset_graph.html",
            asset=asset,
            site_asset=site_asset,
            has_kpis=has_kpis,
            asset_kpis=asset_kpis,
            available_units=available_units(),
            chart_types=[
                chart_type
                for chart_type in ASSET_CHART_TYPES.values()
                if chart_type.applies_to(asset)
            ],
            current_page="Graphs",
        )

    @login_required
    @route("/<id>/properties")
    def properties(self, id: str):
        """/assets/<id>/properties"""
        # Extract the message from session
        if session.get("msg"):
            msg = session["msg"]
            session.pop("msg")
        else:
            msg = ""

        asset = get_asset_by_id_or_raise_notfound(id)
        check_access(asset, "read")

        asset_form = AssetForm()
        asset_form.with_options()
        asset_form.process(obj=asset)

        # JSON fields need to be pre-processed to be valid form data
        asset_form.sensors_to_show_as_kpis.data = json.dumps(
            asset.sensors_to_show_as_kpis
        )

        # The parent may be in an organisation the viewer may not read (asset trees may span organisations)
        parent_is_readable = asset.parent_asset is not None and viewer_may_read(
            asset.parent_asset
        )
        if asset.parent_asset is None:
            parent_summary = "No Parent"
        elif parent_is_readable:
            parent_summary = f"{asset.parent_asset.name} ({asset.parent_asset.generic_asset_type.name})"
        else:
            parent_summary = ANOTHER_ORGANISATION
        asset_summary = {
            "Name": asset.name,
            "Type": asset.generic_asset_type.name,
            "Description": asset.description or "",
            "Latitude": asset.latitude,
            "Longitude": asset.longitude,
            "Parent Asset": parent_summary,
        }
        if asset.external_id:
            asset_summary["External ID"] = asset.external_id

        site_asset = readable_site_asset(asset)

        from flexmeasures.data.schemas.scheduling import UI_FLEX_MODEL_SCHEMA

        # suggestions for the parent asset selection
        account_assets = (
            db.session.query(GenericAsset)
            .filter_by(account_id=asset.account_id)
            .order_by(GenericAsset.id.asc())
            .all()
        )
        # A parent in another organisation is no suggestion, but stays the selected option, so saving the form keeps it
        other_organisation_parent = None
        if (
            asset.parent_asset is not None
            and asset.parent_asset.account_id != asset.account_id
        ):
            other_organisation_parent = {
                "id": asset.parent_asset.id,
                "label": (
                    f"{asset.parent_asset.name} (ID: {asset.parent_asset.id})"
                    if parent_is_readable
                    else ANOTHER_ORGANISATION
                ),
            }

        # Info to help the user set the `group` field of the flex-model:
        # - if this asset has a parent, suggest referencing the parent as the group
        # - if the parent already defines a power-capacity, hint that this asset
        #   should join that group to count toward the parent's limit
        # - if this asset itself defines a power-capacity and has children, hint
        #   that those children can reference this asset as their group
        parent_asset_id = asset.parent_asset.id if parent_is_readable else None
        parent_asset_name = asset.parent_asset.name if parent_is_readable else None
        parent_has_power_capacity = bool(
            parent_is_readable
            and "power-capacity" in (asset.parent_asset.flex_model or {})
        )
        # No need to suggest joining the parent's group to an asset that has joined it already.
        # (An asset may belong to several groups, in which case the field holds a list.)
        own_groups = (asset.flex_model or {}).get("group")
        if not isinstance(own_groups, list):
            own_groups = [own_groups]
        joined_parent_group = parent_asset_id is not None and any(
            isinstance(own_group, dict)
            and str(own_group.get("asset")) == str(parent_asset_id)
            for own_group in own_groups
        )
        own_has_power_capacity = "power-capacity" in (asset.flex_model or {})
        has_child_assets = bool(asset.child_assets)

        # Can the user create a sibling of this asset?
        # - Has a parent → check create-children on that parent asset.
        # - No parent, owned account → check create-children on that account.
        # - Public asset (no owner) → only site admins can create public siblings.
        if asset.parent_asset:
            _can_copy_as_sibling = user_can_create_children(asset.parent_asset)
        elif asset.owner is not None:
            _can_copy_as_sibling = user_can_create_assets(account=asset.owner)
        else:
            _can_copy_as_sibling = current_user.has_role("admin")

        # Can the user copy the asset to their own account?
        # Independent of sibling-copy: e.g. a site admin viewing an asset in another
        # account can both create a sibling and copy it to their own account.
        # We only suppress the own-account button when the asset already belongs to
        # the current user's account (a sibling copy would land there anyway).
        _own_account = current_user.account
        _asset_in_own_account = (
            asset.account_id is not None and asset.account_id == _own_account.id
        )
        _can_copy_to_own_account = (
            not _asset_in_own_account and user_can_create_assets()
        )

        return render_flexmeasures_template(
            "assets/asset_properties.html",
            asset=asset,
            child_asset_rows=[child_asset_row(child) for child in asset.child_assets],
            asset_type_icons=asset_type_icons(),
            account_assets=account_assets,
            other_organisation_parent=other_organisation_parent,
            site_asset=site_asset,
            flex_model_schema=UI_FLEX_MODEL_SCHEMA,
            asset_flexmodel=asset.flex_model,
            available_units=available_units(),
            asset_summary=asset_summary,
            asset_form=asset_form,
            msg=msg,
            mapboxAccessToken=current_app.config.get("MAPBOX_ACCESS_TOKEN", ""),
            user_can_copy_as_sibling=_can_copy_as_sibling,
            user_can_copy_to_own_account=_can_copy_to_own_account,
            copy_target_account_id=(
                _own_account.id if _can_copy_to_own_account else None
            ),
            own_organisation_name=_own_account.name,
            user_can_create_assets=(
                user_can_create_assets(account=asset.owner)
                if asset.owner is not None
                else current_user.has_role("admin")
            ),
            user_can_create_children=user_can_create_children(asset),
            user_can_delete_asset=user_can_delete(asset),
            user_can_update_asset=user_can_update(asset),
            current_page="Properties",
            attributes_label=ATTRIBUTES_FIELD_LABEL,
            attributes_description=ATTRIBUTES_FIELD_DESCRIPTION,
            stored_secrets=get_secret_overview(asset.secrets),
            parent_asset_id=parent_asset_id,
            parent_asset_name=parent_asset_name,
            parent_has_power_capacity=parent_has_power_capacity,
            joined_parent_group=joined_parent_group,
            own_has_power_capacity=own_has_power_capacity,
            has_child_assets=has_child_assets,
        )
