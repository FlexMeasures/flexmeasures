from __future__ import annotations

import json
from datetime import datetime, timedelta
from http import HTTPStatus

from flask import abort, request, current_app
from werkzeug.exceptions import Forbidden, Unauthorized
from flask_classful import FlaskView, route
from flask_login import current_user
from flask_security import auth_required
from flask_json import as_json
from flask_sqlalchemy.pagination import SelectPagination

from marshmallow import fields, post_load, ValidationError, Schema, validate
from redis.exceptions import RedisError

from webargs.flaskparser import use_kwargs, use_args
from sqlalchemy import select, func, or_, Select
from sqlalchemy import exc as sa_exc
from sqlalchemy.orm import selectinload, joinedload

from flexmeasures.data.services.generic_assets import (
    get_readable_offspring,
    create_asset,
    patch_asset,
    delete_asset,
    asset_contains_data,
)
from flexmeasures.data.services.sensors import (
    ASSET_JOB_QUEUES,
    build_asset_jobs_data,
)
from flexmeasures.api.common.schemas.scheduling import (
    flex_context_schema_openAPI,
    storage_flex_model_schema_openAPI,
)
from flexmeasures.api.common.schemas.generic_schemas import (
    PaginationSchema,
    EventWindowSchema,
    BeliefTimeFilterSchema,
)
from flexmeasures.api.common.schemas.assets import (
    AssetAPIQuerySchema,
    AssetPaginationSchema,
    PublicAssetAPISchema,
)
from flexmeasures.data.services.job_map import NoRedisConfigured
from flexmeasures.auth.decorators import permission_required_for_context
from flexmeasures.data import db
from flexmeasures.data.models.annotations import Annotation, get_or_create_annotation
from flexmeasures.data.automations import RunsRefused
from flexmeasures.data.models.automations import Automation
from flexmeasures.data.models.user import Account
from flexmeasures.data.models.audit_log import AssetAuditLog
from flexmeasures.data.schemas.automations import (
    AutomationCreationSchema,
    AutomationSchema,
    AutomationUpdateSchema,
)
from flexmeasures.data.services.automation_status import (
    automations_involving_assets,
    commit_refreshed_automation_statuses,
)
from flexmeasures.data.services.automations import (
    AssignedRunUserLacksAccess,
    UnnameableRunUser,
    AutomationSensorsUnknown,
    RunUserLacksAccess,
    create_automation,
    delete_automation as remove_automation,
    describe_cronstr,
    get_asset_automations_job_stats,
    get_automation_job_stats,
    get_automation_run_stats,
    get_automations_in_scope,
    get_automations_waiting_for,
    CHAIN_INCLUDES,
    get_upstream_ids_to_warn_about,
    get_upstream_warnings,
    plan_automation_chain,
    automation_min_interval,
    refuse_too_frequent_cron,
    resolve_automation_sensors,
    run_automation_chain,
    update_automation,
    user_administers_automations,
)
from flexmeasures.data.models.generic_assets import GenericAsset, GenericAssetType
from flexmeasures.data.models.reporting import Reporter
from flexmeasures.data.queries.generic_assets import (
    asset_is_in_subtree,
    filter_assets_under_root,
    query_assets_by_search_terms,
)
from flexmeasures.data.queries.utils import id_prefix_filter
from flexmeasures.data.schemas import AwareDateTimeField
from flexmeasures.data.schemas.annotations import AnnotationSchema
from flexmeasures.data.schemas.reporting import ReportTriggerSchema
from flexmeasures.data.services.data_generators import (
    check_sensor_access,
    resolve_data_generator_sensors,
)
from flexmeasures.data.services.data_sources import get_data_generator
from flexmeasures.data.services.annotations import prepare_annotations_for_chart
from flexmeasures.data.schemas.generic_assets import (
    GenericAssetSchema as AssetSchema,
    GenericAssetIdField as AssetIdField,
    GenericAssetTypeSchema as AssetTypeSchema,
)
from flexmeasures.data.models.charts.chart_types import DEFAULT_ASSET_CHART_TYPE
from flexmeasures.data.schemas.charts import (
    AssetChartTypeField,
    describe_asset_chart_types,
)
from flexmeasures.data.schemas.scheduling import AssetTriggerSchema
from flexmeasures.data.schemas.utils import SupportsLegacyFieldAliases
from flexmeasures.data.services.scheduling import (
    create_sequential_scheduling_job,
    create_simultaneous_scheduling_job,
    find_scheduler_class,
)
from flexmeasures.data.services.forecast_refresh import (
    FORECAST_REFRESH_KEY,
    dependency_on_nowcast_job,
    plan_nowcasts,
    queue_nowcast_job,
)
from flexmeasures.api.common.utils.api_utils import (
    get_accessible_accounts,
    copy_asset,
    json_text_response,
    refuse_annotation_end_change,
)
from flexmeasures.api.v3_0.utils import use_legacy_job_responses
from flexmeasures.api.common.responses import (
    invalid_sender,
    unprocessable_entity,
    request_accepted_for_processing,
)
from flexmeasures.api.common.utils.attribute_etags import (
    check_if_match,
    etag_header,
    namespace_response,
    patch_namespace,
    requested_namespace,
)
from flexmeasures.api.common.rate_limiting import limit_triggers
from flexmeasures.api.common.schemas.users import AccountIdField
from flexmeasures.api.common.schemas.assets import default_response_fields
from flexmeasures.ui.utils.view_utils import set_session_variables
from flexmeasures.utils.flexmeasures_inflection import pluralize
from flexmeasures.auth.policy import check_access, user_has_admin_access
from flexmeasures.cli import is_running as running_as_cli
from flexmeasures.auth.loaders import (
    flex_context_loader,
    flex_context_output_loader,
    flex_model_loader,
    flex_model_output_loader,
)
from flexmeasures.data.schemas.sensors import (
    SensorSchema,
)
from flexmeasures.data.models.time_series import Sensor
from flexmeasures.data.utils import get_downsample_function_and_value
from flexmeasures.utils.time_utils import (
    as_user_time_isoformat,
    with_epoch_milliseconds,
)

asset_type_schema = AssetTypeSchema()
asset_schema = AssetSchema()
annotation_schema = AnnotationSchema()
automation_schema = AutomationSchema()

# Listing automations across assets has no asset to bound it, so it is capped.


def _user_has_access(asset: GenericAsset, permission: str) -> bool:
    try:
        check_access(asset, permission)
    except (Forbidden, Unauthorized):
        return False
    return True


def _runs_refused_response(refused: RunsRefused) -> tuple[dict, int]:
    """Answer a run refused for the user the automation runs as, and say how an API client takes the runs over."""
    return {
        "message": f"{refused.refusal} Send run-as-me in a PATCH of this automation to have it run as you instead.",
        "status": "INVALID_SENDER",
        # As for a refused edit: the refusal without how to take over, and a code to recognise it by,
        # the same code the automation's status gives (`run-user-inactive` or `run-user-lacks-access`).
        "reason": refused.reason,
        "refusal": refused.refusal,
    }, 403


def _may_read_automation(automation: Automation) -> bool:
    return _user_has_access(automation.asset, "read")


def _may_manage_automation(automation: Automation) -> bool:
    return _user_has_access(automation.asset, "manage-automations")


# creating this once to avoid recreating it on every request
default_list_assets_schema = AssetSchema(many=True, only=default_response_fields)
sensor_schema = SensorSchema()
sensors_schema = SensorSchema(many=True)


def sensor_term_filter(term: str):
    filters = [Sensor.name.ilike(f"%{term}%")]
    if term.isdecimal():
        filters.append(id_prefix_filter(Sensor.id, term))
    return or_(*filters)


class AssetTriggerSchemaV3(SupportsLegacyFieldAliases, AssetTriggerSchema):
    """v3_0-only wrapper around the shared `AssetTriggerSchema`.

    `AssetTriggerSchema` itself stays canonical (no legacy field-name
    aliasing) since it's also used outside the versioned API, e.g. by the
    CLI. This subclass adds v3_0's backward compatibility for the legacy
    `force_new_job_creation` field name, so it can be deleted in one place,
    along with the rest of `flexmeasures/api/v3_0/`, once this API version is
    sunset -- without needing to touch the shared domain schema.
    """

    legacy_field_aliases = {
        "force_new_job_creation": "force-new-job-creation",
    }


class AssetTriggerOpenAPISchema(AssetTriggerSchema):

    def __init__(self, *args, **kwargs):
        kwargs["exclude"] = ["asset"]
        super().__init__(*args, **kwargs)

    flex_context = fields.List(
        fields.Nested(
            flex_context_schema_openAPI(),
        ),
        load_default=[],
        data_key="flex-context",
        metadata=dict(
            description="Flex-context per commodity. The flex-context is validated according to the scheduler's `FlexContextSchema`.",
        ),
    )
    flex_model = fields.List(
        fields.Nested(
            storage_flex_model_schema_openAPI(exclude=["asset"]),
        ),
        load_default=[],
        data_key="flex-model",
        metadata=dict(
            description="Flex-model per device (identified by `sensor`). The flex-model may (partly) also be defined on the asset, and sending it here overrides those settings for the schedule at hand. The flex-model validation is handled by the scheduler. What follows is the schema used by the `StorageScheduler`.",
        ),
    )


class AssetChartKwargsSchema(EventWindowSchema, BeliefTimeFilterSchema):
    legacy_field_aliases = {
        **EventWindowSchema.legacy_field_aliases,
        **BeliefTimeFilterSchema.legacy_field_aliases,
        "include_data": "include-data",
        "combine_legend": "combine-legend",
        "include_asset_annotations": "include-asset-annotations",
        "include_account_annotations": "include-account-annotations",
        "dataset_name": "dataset-name",
        "chart_type": "chart-type",
    }

    include_data = fields.Boolean(
        data_key="include-data",
        required=False,
        metadata=dict(
            description="If true, chart specs include the data; if false, fetch data separately from the `chart_data` endpoint.",
        ),
    )
    combine_legend = fields.Boolean(
        data_key="combine-legend",
        required=False,
        load_default=True,
        metadata=dict(
            description="If true (default), render one shared legend across all subcharts.",
        ),
    )
    include_asset_annotations = fields.Boolean(
        data_key="include-asset-annotations",
        required=False,
        metadata=dict(
            description="If true, include the asset's own annotations in the chart.",
        ),
    )
    include_account_annotations = fields.Boolean(
        data_key="include-account-annotations",
        required=False,
        metadata=dict(
            description="If true, include the asset's account annotations in the chart.",
        ),
    )
    dataset_name = fields.Str(
        data_key="dataset-name",
        required=False,
        metadata=dict(
            description="Name to use for the embedded chart dataset.",
        ),
    )
    height = fields.Str(
        required=False,
        metadata=dict(
            description="Chart height in pixels; without it, FlexMeasures sets a default.",
        ),
    )
    width = fields.Str(
        required=False,
        metadata=dict(
            description="Chart width in pixels; without it, the chart is scaled to the full width of its container.",
        ),
    )
    chart_type = AssetChartTypeField(
        data_key="chart-type",
        required=False,
        load_default=DEFAULT_ASSET_CHART_TYPE,
        accept_legacy_names=True,
        metadata=dict(
            description=f"Which chart to draw (default: '{DEFAULT_ASSET_CHART_TYPE}'): "
            f"{describe_asset_chart_types(include_legacy_names=True)}. "
            "Plugins may register more chart types.",
            example=DEFAULT_ASSET_CHART_TYPE,
        ),
    )


class AssetChartDataKwargsSchema(EventWindowSchema, BeliefTimeFilterSchema):
    legacy_field_aliases = {
        **EventWindowSchema.legacy_field_aliases,
        **BeliefTimeFilterSchema.legacy_field_aliases,
        "use_latest_version_per_event": "use-latest-version-per-event",
        "most_recent_beliefs_only": "most-recent-beliefs-only",
        "compress_json": "compress-json",
        "chart_type": "chart-type",
    }

    use_latest_version_per_event = fields.Boolean(
        data_key="use-latest-version-per-event",
        required=False,
        load_default=False,
        metadata=dict(
            description="If true, only the latest version of each event's belief is returned.",
        ),
    )
    most_recent_beliefs_only = fields.Boolean(
        data_key="most-recent-beliefs-only",
        required=False,
        metadata=dict(
            description="If true (default), return only the most recently recorded belief for each event; if false, return every recorded belief.",
        ),
    )
    compress_json = fields.Boolean(
        data_key="compress-json",
        required=False,
        metadata=dict(
            description="If true, compress the JSON response.",
        ),
    )
    chart_type = AssetChartTypeField(
        data_key="chart-type",
        required=False,
        accept_legacy_names=True,
        empty_means_absent=True,
        metadata=dict(
            description=f"Return only the data of the sensors that this chart type draws: {describe_asset_chart_types(include_legacy_names=True)}. "
            "Without it, or with an empty value, return the data of every sensor in the asset's sensors_to_show.",
            example=DEFAULT_ASSET_CHART_TYPE,
        ),
    )


class AssetChartAnnotationsKwargsSchema(EventWindowSchema, BeliefTimeFilterSchema):
    legacy_field_aliases = {
        **EventWindowSchema.legacy_field_aliases,
        **BeliefTimeFilterSchema.legacy_field_aliases,
    }

    clip = fields.Boolean(
        load_default=True,
        metadata=dict(
            description="If true (default), clip annotations to the requested time window.",
        ),
    )


class AssetChartOpenAPISchema(AssetChartKwargsSchema):
    """Doc-only variant of `AssetChartKwargsSchema` that hides `beliefs_after` from
    the generated OpenAPI/Swagger spec (see `BeliefTimeFilterSchema`'s docstring for
    why). Not used for actual request validation -- `AssetChartKwargsSchema` still
    accepts `beliefs_after`.
    """

    def __init__(self, *args, **kwargs):
        kwargs["exclude"] = list(kwargs.get("exclude", [])) + ["beliefs_after"]
        super().__init__(*args, **kwargs)


class AssetChartDataOpenAPISchema(AssetChartDataKwargsSchema):
    """Doc-only variant of `AssetChartDataKwargsSchema`; see `AssetChartOpenAPISchema`."""

    def __init__(self, *args, **kwargs):
        kwargs["exclude"] = list(kwargs.get("exclude", [])) + ["beliefs_after"]
        super().__init__(*args, **kwargs)


class AssetAuditLogPaginationSchema(PaginationSchema):
    sort_by = fields.Str(
        data_key="sort-by",
        required=False,
        validate=validate.OneOf(["event_datetime"]),
    )


class AssetJobsQuerySchema(Schema):
    page = fields.Int(required=False, validate=validate.Range(min=1))
    per_page = fields.Int(
        data_key="per-page",
        required=False,
        validate=validate.Range(min=1),
        load_default=10,
    )
    sort_by = fields.Str(
        data_key="sort-by",
        validate=validate.OneOf(["enqueued_at", "queue"]),
        load_default="enqueued_at",
    )
    sort_dir = fields.Str(
        data_key="sort-dir",
        validate=validate.OneOf(["asc", "desc"]),
        load_default="desc",
    )
    include_child_assets = fields.Bool(
        data_key="include-child-assets",
        required=False,
        load_default=True,
        metadata={
            "description": "Whether to also list the jobs of the assets below this one, at any depth, as far as you may read them.",
        },
    )
    queue = fields.Str(
        required=False,
        load_default=None,
        validate=validate.OneOf(ASSET_JOB_QUEUES),
        metadata={
            "description": "Only list the jobs of this queue: forecasting, scheduling, reporting or ingestion.",
        },
    )


class AssetAutomationsQuerySchema(Schema):
    include_child_assets = fields.Bool(
        data_key="include-child-assets",
        required=False,
        load_default=True,
        metadata={
            "description": "Whether to also list the automations of the assets below this one, at any depth, as far as you may read them.",
        },
    )


class KPIKwargsSchema(Schema):
    event_starts_after = AwareDateTimeField(format="iso", required=False)
    event_ends_before = AwareDateTimeField(format="iso", required=False)


class CopyAssetSchema(Schema):
    account = AccountIdField(
        data_key="account",
        required=False,
        metadata=dict(
            description="Target account to copy the asset to.",
            example=67,
        ),
    )
    parent_asset = AssetIdField(
        data_key="parent",
        required=False,
        metadata=dict(
            description="Target parent asset to copy the asset under.",
            example=482,
        ),
    )

    @post_load
    def resolve_account_and_parent(self, data, **kwargs):
        """
        Resolve the account/parent relationship after loading:

        - If ``account`` is explicitly given but ``parent_asset`` is not, the copy
          becomes a top-level asset (no parent) in the given account.
        - If ``parent_asset`` is explicitly given but ``account`` is not, the copy
          inherits the account of the parent asset.
        - If both are explicitly given, the copy can belong to a different account
          than its parent, which is a valid cross-account parent relationship.
        - If neither is given, the original asset's account and parent are preserved.
        """
        account_given = "account" in data
        parent_given = "parent_asset" in data

        if account_given and not parent_given:
            data["parent_asset"] = None
        elif parent_given and not account_given:
            data["account"] = data["parent_asset"].owner

        return data


class AssetTypesAPI(FlaskView):
    """
    This API view exposes generic asset types.
    """

    route_base = "/assets/types"
    trailing_slash = False
    decorators = [auth_required()]

    @route("", methods=["GET"])
    @as_json
    def index(self):
        """
        .. :quickref: Assets; Get list of available asset types
        ---
        get:
          summary: Get list of available asset types
          security:
            - ApiKeyAuth: []
          responses:
            200:
              description: PROCESSED
              content:
                application/json:
                  examples:
                    single_asset_type:
                      summary: One asset type being returned in the response
                      value:
                        - id: 1
                          name: solar
                          description: solar panel(s)
          tags:
            - Assets
        """
        response = asset_type_schema.dump(
            db.session.scalars(select(GenericAssetType)).all(), many=True
        )
        return response, 200


def _eager_load_asset_relations_dumped_by(
    query: Select, response_schema: Schema
) -> Select:
    """Eager-load the relations ``response_schema`` will dump, avoiding an N+1 lazy load per relation per asset.

    ``owner`` and ``generic_asset_type`` are many-to-one, so ``joinedload`` is cheapest; ``sensors`` and
    ``child_assets`` are one-to-many, so ``selectinload`` avoids row multiplication from the join.
    Failing to install a loader is never fatal: the relation then simply lazy-loads as before.
    """
    try:
        root_entity = query.column_descriptions[0]["entity"]
    except (KeyError, IndexError, sa_exc.ArgumentError):
        return query
    loaders_by_field = {
        "sensors": selectinload(root_entity.sensors),
        "owner": joinedload(root_entity.owner),
        "generic_asset_type": joinedload(root_entity.generic_asset_type),
        "child_assets": selectinload(root_entity.child_assets),
    }
    try:
        return query.options(
            *(
                loader
                for field, loader in loaders_by_field.items()
                if field in response_schema.dump_fields
            )
        )
    except sa_exc.ArgumentError:
        return query


def _may_read(sensor: Sensor) -> bool:
    """Whether the user making the request may read the given sensor."""
    try:
        check_access(sensor, "read")
    except (Forbidden, Unauthorized):
        return False
    return True


def _refuse_too_frequent_automation(
    automation_data: dict, automation_type: str
) -> None:
    """Refuse a cron expression that runs more often than FLEXMEASURES_AUTOMATION_MIN_INTERVAL allows for this type of automation,
    unless an admin sets it.

    :raises ValidationError: under the "cron" key.
    """
    cronstr = automation_data.get("cronstr")
    if cronstr is None or user_has_admin_access(current_user, "update"):
        return
    refuse_too_frequent_cron(
        cronstr, automation_min_interval(automation_type), automation_type
    )


def _check_copy_target_access(
    asset: GenericAsset,
    account: Account | None,
    parent_asset: GenericAsset | None,
) -> None:
    """Check that the current user may create the copy of an asset where copy_asset will put it.

    The target account and parent are resolved as in copy_asset:
    if neither is given, the copy goes into the source's account, under the source's parent.
    """
    resolved_parent = (
        parent_asset if account is not None else (parent_asset or asset.parent_asset)
    )
    if account is not None:
        target_account = account
    elif parent_asset is not None:
        target_account = parent_asset.owner
    else:
        target_account = asset.owner

    # When placing the copy under a parent asset, the parent's edit-assets
    # permission is sufficient (any account member may add children to an asset),
    # as long as the copy lands in the parent's account.
    # Otherwise (a top-level copy, or a copy in another account than its parent's), we check the
    # target account, which requires account-admin or consultant.
    # Special case: public copies (no account) require site admin.
    if resolved_parent is not None:
        check_access(resolved_parent, "edit-assets")
        if resolved_parent.account_id == (
            target_account.id if target_account is not None else None
        ):
            return
    if target_account is not None:
        check_access(target_account, "edit-assets")
    elif not running_as_cli() and not user_has_admin_access(current_user, "update"):
        raise Forbidden("Only site admins may create public assets (account_id=None).")


# Switching monitoring off silences the digest for whoever receives it, so it is not up to everyone who manages automations.
MONITORING_IS_FOR_ADMINS = "Only admins, the account admins of the asset's organisation and its consultants may switch the monitoring of an automation on or off."
# Every run uses the access of the user an automation runs as, without them choosing to take it over, so choosing them is up to admins too.
CHOOSING_THE_RUN_USER_IS_FOR_ADMINS = (
    "Only admins, the account admins of the asset's organisation and its consultants may choose someone else for an automation to run as."
    " Send run-as-me to have it run as you."
)


class AssetAPI(FlaskView):
    """
    This API view exposes generic assets.
    """

    route_base = "/assets"
    trailing_slash = False
    decorators = [auth_required()]

    @route("", methods=["GET"])
    @use_kwargs(AssetAPIQuerySchema, location="query")
    @as_json
    def index(
        self,
        fields_in_response: list[str] | None,
        all_accessible: bool,
        include_public: bool | None,
        asset_type: GenericAssetType | None = None,
        account: Account | None = None,
        root_asset: GenericAsset | None = None,
        max_depth: int | None = None,
        page: int | None = None,
        per_page: int | None = None,
        filter: list[str] | None = None,
        sort_by: str | None = None,
        sort_dir: str | None = None,
    ):
        """
        .. :quickref: Assets; List assets accessible by the user.
        ---
        get:
          summary: List assets accessible by the user.
          description: |
            This endpoint returns all assets that are accessible by the user after applying optional filters.

              - The `account` query parameter (legacy alias: `account_id`) can be used to list assets from any account (if the user is allowed to read them). Per default, the user's account is used.
              - Alternatively, the `all_accessible` query parameter can be used to list assets from all accounts the current_user has read-access to, plus all public assets. Defaults to `false`.
              - The `include_public` query parameter decides whether public assets are included in the response. It defaults to `true` when `all_accessible` or `root` is used, and to `false` otherwise, so pass `false` explicitly to leave public assets out of a listing across accounts.
              - The `asset_type` query parameter can be used to filter by generic asset type ID.
              - The `root` query parameter can be used to list only descendants of a given root asset (including the root itself).
              - The `depth` query parameter can be used to search only a max number of descendant generations from the root.

            The endpoint supports pagination of the asset list using the `page` and `per-page` (legacy alias: `per_page`) query parameters.
              - If the `page` parameter is not provided, all assets are returned, without pagination information. The result will be a list of assets.
              - If a `page` parameter is provided, the response will be paginated, showing a specific number of assets per page as defined by `per-page` (default is 10).
              - If a search 'filter' such as 'solar "ACME corp"' is provided, the response will return only assets where each search term is either present in their name, asset type or account name, or is a prefix of their ID.
              The response schema for pagination is inspired by [DataTables](https://datatables.net/manual/server-side#Returned-data)

            Per default, the response only includes a limited set of asset fields (id, name, account_id, generic_asset_type).
            You can use the `fields` query parameter to specify a custom set of fields to include in the response.
          security:
            - ApiKeyAuth: []
          parameters:
            - in: query
              schema: AssetAPIQuerySchema
          responses:
            200:
              description: PROCESSED
              content:
                application/json:
                  examples:
                    single_asset:
                      summary: One asset being returned in the response
                      value:
                        data:
                        - id: 1
                          name: Test battery
                          latitude: 10
                          longitude: 100
                          account_id: 2
                          generic_asset_type:
                            id: 1
                            name: battery
                    paginated_assets:
                      summary: A paginated list of assets being returned in the response
                      value:
                        data:
                        - id: 1
                          name: Test battery
                          latitude: 10
                          longitude: 100
                          account_id: 2
                          generic_asset_type:
                            id: 1
                            name: battery
                        num-records: 1
                        filtered-records: 1
            400:
              description: INVALID_REQUEST
            401:
              description: UNAUTHORIZED
            403:
              description: INVALID_SENDER
            422:
              description: UNPROCESSABLE_ENTITY
          tags:
            - Assets
        """

        # Per default, public assets come along when listing across accounts or under a root asset, and stay out otherwise.
        # An explicit `include_public` overrules that, which is how a client offers the choice as a checkbox.
        if include_public is None:
            include_public = account is None and (
                all_accessible or root_asset is not None
            )

        # Find out which accounts are relevant
        if account is not None:
            check_access(account, "read")
            account_ids = [account.id]
        else:
            use_all_accounts = all_accessible or (root_asset is not None)
            if use_all_accounts:
                account_ids = [a.id for a in get_accessible_accounts()]
            else:
                account_ids = [current_user.account.id]
        filter_statement = GenericAsset.account_id.in_(account_ids)
        if include_public:
            filter_statement = filter_statement | GenericAsset.account_id.is_(None)
        if asset_type is not None:
            filter_statement = filter_statement & (
                GenericAsset.generic_asset_type_id == asset_type.id
            )

        query = query_assets_by_search_terms(
            search_terms=filter,
            filter_statement=filter_statement,
            sort_by=sort_by,
            sort_dir=sort_dir,
        )

        query = filter_assets_under_root(
            query=query, root_asset=root_asset, max_depth=max_depth
        )

        if current_app.config["FLEXMEASURES_API_SUNSET_ACTIVE"]:
            # TODO: for v0.31, this is to be tested in sunset mode; in v0.32 we only do this
            response_schema = default_list_assets_schema
        else:
            response_schema = AssetSchema(
                many=True
            )  # in non-sunset, we default like usual, but still respect fields_in_response
        if fields_in_response != default_response_fields:
            response_schema = AssetSchema(many=True, only=fields_in_response)

        query = _eager_load_asset_relations_dumped_by(query, response_schema)

        if page is None:
            response = response_schema.dump(db.session.scalars(query).all(), many=True)
        else:
            if per_page is None:
                per_page = 10

            select_pagination: SelectPagination = db.paginate(
                query, per_page=per_page, page=page
            )
            # `num-records` reports the size of the scope the search filter was applied to,
            # so it must respect the same subtree constraint as the paginated query itself.
            num_records_query = select(func.count(GenericAsset.id)).filter(
                filter_statement
            )
            if root_asset is not None or max_depth is not None:
                num_records_query = filter_assets_under_root(
                    query=num_records_query, root_asset=root_asset, max_depth=max_depth
                )
            num_records = db.session.scalar(num_records_query)
            response = {
                "data": response_schema.dump(select_pagination.items, many=True),
                "num-records": num_records,
                "filtered-records": select_pagination.total,
            }

        return response, 200

    @route(
        "/<id>/sensors",
        methods=["GET"],
    )
    @use_kwargs(
        {
            "asset": AssetIdField(data_key="id"),
        },
        location="path",
    )
    @use_kwargs(AssetPaginationSchema, location="query")
    @permission_required_for_context("read", ctx_arg_name="asset")
    @as_json
    def asset_sensors(
        self,
        id: int,
        asset: GenericAsset | None,
        page: int | None = None,
        per_page: int | None = None,
        filter: list[str] | None = None,
        sort_by: str | None = None,
        sort_dir: str | None = None,
    ):
        """
        .. :quickref: Assets; Return all sensors under an asset.
        ---
        get:
          summary: Return all sensors under an asset.
          description: |
            This endpoint returns all sensors under an asset.

            The endpoint supports pagination of the sensor list using the `page` and `per-page` (legacy alias: `per_page`) query parameters.

            - If the `page` parameter is not provided, all sensors are returned, without pagination information. The result will be a list of sensors.
            - If a `page` parameter is provided, the response will be paginated, showing a specific number of sensors per page as defined by `per-page` (default is 10).
            - If a search 'filter' is provided, the response will return only sensors where a search term is either present in their name or is a prefix of their ID.
            The response schema for pagination is inspired by https://datatables.net/manual/server-side#Returned-data
          security:
            - ApiKeyAuth: []
          parameters:
            - in: path
              name: id
              description: ID of the asset to fetch sensors for
              schema:
                type: integer
            - in: query
              schema: AssetPaginationSchema
          responses:
            200:
              description: PROCESSED
              content:
                application/json:
                  examples:
                    single_sensor:
                      summary: One sensor being returned in the response
                      value:
                        data:
                        - id: 1
                          name: Test battery power
                          unit: kW
                          event_resolution: PT15M
                          generic_asset_id: 1
                          timezone: Europe/Amsterdam
                          entity_address: "ea1.2021-01.io.flexmeasures.company:fm1.42"
                    paginated_sensors:
                      summary: A paginated list of sensors being returned in the response
                      value:
                        data:
                        - id: 1
                          name: Test battery power
                          unit: kW
                          event_resolution: PT15M
                          generic_asset_id: 1
                          timezone: Europe/Amsterdam
                          entity_address: "ea1.2021-01.io.flexmeasures.company:fm1.42"
                        num-records: 1
                        filtered-records: 1
            400:
              description: INVALID_REQUEST
            401:
              description: UNAUTHORIZED
            403:
              description: INVALID_SENDER
            422:
              description: UNPROCESSABLE_ENTITY
          tags:
            - Assets
        """
        query_statement = Sensor.generic_asset_id == asset.id

        query = select(Sensor).filter(query_statement)

        if filter:
            query = query.filter(or_(*(sensor_term_filter(term) for term in filter)))

        if sort_by is not None:
            valid_sort_columns = {
                "id": Sensor.id,
                "name": Sensor.name,
                "resolution": Sensor.event_resolution,
            }
            sort_dir = sort_dir or "asc"

            query = query.order_by(
                valid_sort_columns[sort_by].asc()
                if sort_dir == "asc"
                else valid_sort_columns[sort_by].desc()
            )

        select_pagination: SelectPagination = db.paginate(
            query, per_page=per_page, page=page
        )

        num_records = db.session.scalar(
            select(func.count(Sensor.id)).where(query_statement)
        )

        sensors_response: list = [
            {
                **sensor_schema.dump(sensor),
            }
            for sensor in select_pagination.items
        ]

        response = {
            "data": sensors_response,
            "num-records": num_records,
            "filtered-records": select_pagination.total,
        }

        return response, 200

    @route("/public", methods=["GET"])
    @use_kwargs(PublicAssetAPISchema, location="query")
    @as_json
    def public(self, fields_in_response: list[str] | None):
        """
        .. :quickref: Assets; Return all public assets.
        ---
        get:
          summary: Return all public assets.
          description: This endpoint returns all public assets.
          security:
            - ApiKeyAuth: []
          parameters:
            - in: query
              schema: PublicAssetAPISchema
          responses:
            200:
              description: PROCESSED
            400:
              description: INVALID_REQUEST
            401:
              description: UNAUTHORIZED
            422:
              description: UNPROCESSABLE_ENTITY
          tags:
            - Assets
        """
        assets = db.session.scalars(
            select(GenericAsset).filter(GenericAsset.account_id.is_(None))
        ).all()
        if current_app.config["FLEXMEASURES_API_SUNSET_ACTIVE"]:
            # TODO: for v0.31, this is to be tested in sunset mode; in v0.32 we only do this
            response_schema = default_list_assets_schema
        else:
            response_schema = AssetSchema(
                many=True
            )  # in non-sunset, we default like usual, but still respect fields_in_response
        if fields_in_response != default_response_fields:
            response_schema = AssetSchema(many=True, only=fields_in_response)
        return response_schema.dump(assets), 200

    @route("", methods=["POST"])
    @use_args(asset_schema)
    def post(self, asset_data: dict):
        """
        .. :quickref: Assets; Creates a new asset.
        ---
        post:
          summary: Creates a new asset.
          description: |
            This endpoint creates a new asset.

            To establish a hierarchical relationship, you can optionally include the **parent_asset_id** in the request body to make the new asset a child of an existing asset.
            The parent asset may belong to another organisation than the new asset, if you may add assets under the parent asset and create assets in the new asset's organisation.

          security:
            - ApiKeyAuth: []
          requestBody:
            content:
              application/json:
                schema: AssetSchema
                examples:
                  single_asset:
                    summary: Request to create a standalone asset
                    value:
                      name: Test battery
                      generic_asset_type_id: 2
                      account_id: 2
                      latitude: 40
                      longitude: 170.3
                  child_asset:
                    summary: Request to create an asset with a parent
                    value:
                      name: Test battery
                      generic_asset_type_id: 2
                      account_id: 2
                      parent_asset_id: 10
                      latitude: 40
                      longitude: 170.3
          responses:
            201:
              description: PROCESSED
              content:
                application/json:
                  examples:
                    single_asset:
                      summary: One asset being returned in the response
                      value:
                        generic_asset_type_id: 2
                        name: Test battery
                        id: 1
                        latitude: 10
                        longitude: 100
                        account_id: 1
                    child_asset:
                      summary: A child asset being returned in the response
                      value:
                        generic_asset_type_id: 2
                        name: Test battery
                        id: 1
                        latitude: 10
                        longitude: 100
                        account_id: 1
            400:
              description: INVALID_REQUEST
            401:
              description: UNAUTHORIZED
            403:
              description: INVALID_SENDER
            422:
              description: UNPROCESSABLE_ENTITY
          tags:
            - Assets
        """
        # When placing the new asset under a parent, check create-children on the
        # parent asset (any account member may add children to an asset they can see).
        # When creating a top-level asset (no parent), check create-children on the
        # target account, which requires account-admin or consultant.
        # This aligns with the copy_assets endpoint.
        parent_asset_id = asset_data.get("parent_asset_id")
        if parent_asset_id is not None:
            parent_asset = db.session.get(GenericAsset, parent_asset_id)
            if parent_asset is None:
                abort(404, f"Parent asset with id {parent_asset_id} not found.")
            check_access(parent_asset, "edit-assets")
        else:
            account_id = asset_data.get("account_id")
            if account_id is not None:
                account = db.session.get(Account, account_id)
                check_access(account, "edit-assets")
            elif not running_as_cli() and not user_has_admin_access(
                current_user, "update"
            ):
                # Public asset (account_id is None). Only site admins and CLI may create
                # public assets. Note: GenericAssetSchema.validate_account only runs for
                # explicitly-provided account_id values; when account_id is absent from
                # the request body, that validator is not called by Marshmallow.
                raise Forbidden(
                    "Only site admins may create public assets (account_id=None)."
                )

        try:
            asset = create_asset(asset_data)
        except ValidationError as e:
            db.session.rollback()
            return unprocessable_entity(e.messages)
        db.session.commit()

        return asset_schema.dump(asset), 201

    @route("/<id>", methods=["GET"])
    @use_kwargs(
        {
            "asset": AssetIdField(
                data_key="id", status_if_not_found=HTTPStatus.NOT_FOUND
            )
        },
        location="path",
    )
    @permission_required_for_context("read", ctx_arg_name="asset")
    @as_json
    def fetch_one(self, id, asset):
        """
        .. :quickref: Assets; Fetch a given asset.
        ---
        get:
          summary: Fetch a given asset.
          description: |
            This endpoint gets an asset.

            Its ETag header changes when the asset changes (anything this endpoint returns, its attributes included).
            Send it back in an If-Match header when you update the asset, so that you do not overwrite what another client changed meanwhile.

            With the namespace parameter (e.g. ?namespace=s2), only that top-level key of the asset's attributes is returned, with an ETag of its own.
          security:
            - ApiKeyAuth: []
          parameters:
            - in: path
              name: id
              description: ID of the asset to fetch.
              schema:
                type: integer
            - in: query
              name: namespace
              required: false
              description: A top-level key of the asset's attributes, such as s2. With it, the response is only that namespace's contents (or {} if it does not exist yet), and the ETag is of those contents.
              schema:
                type: string
          responses:
            200:
              description: PROCESSED
              headers:
                ETag:
                  description: The ETag of the asset, as GET returns it. Send it back in If-Match on PATCH, so that the update is refused (412) if the asset changed meanwhile.
                  schema:
                    type: string
              content:
                application/json:
                  examples:
                    single_asset:
                      summary: One asset being returned in the response
                      value:
                        generic_asset_type_id: 2
                        name: Test battery
                        id: 1
                        latitude: 10
                        longitude: 100
                        account_id: 1
            400:
              description: INVALID_REQUEST, REQUIRED_INFO_MISSING, UNEXPECTED_PARAMS
            401:
              description: UNAUTHORIZED
            403:
              description: INVALID_SENDER
            422:
              description: UNPROCESSABLE_ENTITY
          tags:
            - Assets
        """
        namespace, invalid = requested_namespace()
        if invalid is not None:
            return invalid
        if namespace is not None:
            return namespace_response(asset.attributes, namespace)
        body = asset_schema.dump(asset)
        return body, 200, etag_header(body)

    @route("/<id>", methods=["PATCH"])
    @use_kwargs(
        {
            "db_asset": AssetIdField(
                data_key="id", status_if_not_found=HTTPStatus.NOT_FOUND
            )
        },
        location="path",
    )
    @permission_required_for_context("edit-assets", ctx_arg_name="db_asset")
    @as_json
    def patch(self, id: int, db_asset: GenericAsset):
        """
        .. :quickref: Assets; Update an asset given its identifier.
        ---
        patch:
          summary: Update an asset given its identifier.
          description: |
            This endpoint sets data for an existing asset.
            Any subset of asset fields can be sent.

            The following fields are not allowed to be updated:
            - id

            The optional `account_id` field is deprecated. If supplied, it must match the asset's current account; it cannot change ownership.

            Send the ETag from GET in an If-Match header to have the update refused (412) if the asset changed since you read it.
            Attributes are replaced as a whole, so this keeps you from overwriting what another client changed meanwhile.

            With the namespace parameter (e.g. ?namespace=s2), the body holds only that top-level key's new contents, which replace that namespace alone.
            Clients that each keep to their own namespace then do not get in each other's way.
          security:
            - ApiKeyAuth: []
          parameters:
            - in: path
              name: id
              description: ID of the asset to update.
              schema:
                type: integer
            - in: query
              name: namespace
              required: false
              description: A top-level key of the asset's attributes, such as s2. With it, the request body is that namespace's new contents, which replace only that namespace (the rest of the asset is untouched); If-Match is compared with the namespace's ETag (from GET with the same namespace), so a change elsewhere does not make it stale; and the response is the namespace's new contents with their new ETag.
              schema:
                type: string
            - in: header
              name: If-Match
              required: false
              description: The ETag of the asset, as read with GET. If the asset changed since, the update is refused with 412. Without it, the update is made regardless.
              schema:
                type: string
          requestBody:
            content:
              application/json:
                schema: AssetSchema
                examples:
                  single_asset:
                    summary: One asset being updated
                    value:
                      latitude: 11.1
                      longitude: 99.9
          responses:
            200:
              description: PROCESSED
              headers:
                ETag:
                  description: The ETag of the asset, as GET returns it. Send it back in If-Match on PATCH, so that the update is refused (412) if the asset changed meanwhile.
                  schema:
                    type: string
              content:
                application/json:
                  examples:
                    single_asset:
                      summary: the whole asset is returned in the response
                      value:
                        generic_asset_type_id: 2
                        name: Test battery
                        id: 1
                        latitude: 11.1
                        longitude: 99.9
                        account_id: 1
                        external_id: ""
            400:
              description: INVALID_REQUEST, REQUIRED_INFO_MISSING, UNEXPECTED_PARAMS
            401:
              description: UNAUTHORIZED
            403:
              description: INVALID_SENDER
            412:
              description: PRECONDITION_FAILED (the asset, or with the namespace parameter that namespace, changed since the ETag sent in If-Match)
            422:
              description: UNPROCESSABLE_ENTITY
          tags:
            - Assets
        """
        namespace, invalid = requested_namespace()
        if invalid is not None:
            return invalid
        if namespace is not None:

            def apply(attributes: dict):
                namespace_schema = AssetSchema(partial=True)
                namespace_schema.context = {"asset": db_asset}
                patch_asset(
                    db_asset,
                    namespace_schema.load({"attributes": json.dumps(attributes)}),
                )

            return patch_namespace(db_asset, "asset", namespace, apply)

        # For us to be able to add our own context, we need to validate the data ourselves
        asset_data = request.get_json()
        if not asset_data or not isinstance(asset_data, dict):
            # One branch for both, which keeps this method within flake8's complexity limit.
            return unprocessable_entity(
                'The request body must be a JSON object, such as {"name": "my asset"}.'
                if asset_data
                else "No JSON data provided."
            )
        if (
            stale := check_if_match(
                db_asset, "asset", lambda: AssetSchema().dump(db_asset)
            )
        ) is not None:
            return stale
        if {"flex_context", "flex_model"} & asset_data.keys():
            check_access(db_asset, "edit-flex-config")

        asset_schema = AssetSchema(partial=True)
        asset_schema.context = {
            "asset": db_asset
        }  # context for validating fields like parent_asset_id

        try:
            validated_data = asset_schema.load(asset_data)
        except ValidationError as e:
            return unprocessable_entity(e.messages)

        if "account_id" in validated_data:
            if validated_data.pop("account_id") != db_asset.account_id:
                return unprocessable_entity(
                    {"account_id": ["Cannot change the account of an asset."]}
                )

        try:
            db_asset = patch_asset(db_asset, validated_data)
        except ValidationError as e:
            return unprocessable_entity(e.messages)

        db.session.add(db_asset)
        db.session.commit()
        body = AssetSchema().dump(db_asset)
        return body, 200, etag_header(body)

    @route("/<id>", methods=["DELETE"])
    @use_kwargs(
        {
            "asset": AssetIdField(
                data_key="id", status_if_not_found=HTTPStatus.NOT_FOUND
            )
        },
        location="path",
    )
    @permission_required_for_context("edit-assets", ctx_arg_name="asset")
    @as_json
    def delete(self, id: int, asset: GenericAsset):
        """
        .. :quickref: Assets; Delete an asset.
        ---
        delete:
          summary: Delete an asset.
          description: |
            This endpoint deletes an existing asset, as well as its child assets, and all sensors and measurements recorded for them.
            A child asset may belong to another organisation: deleting it then needs permission to delete assets there, too.
          security:
            - ApiKeyAuth: []
          parameters:
            - in: path
              name: id
              description: ID of the asset to delete.
              schema:
                type: integer
          responses:
            204:
              description: DELETED
            400:
              description: INVALID_REQUEST, REQUIRED_INFO_MISSING, UNEXPECTED_PARAMS
            401:
              description: UNAUTHORIZED
            403:
              description: INVALID_SENDER
            422:
              description: UNPROCESSABLE_ENTITY
          tags:
            - Assets
        """
        # Deleting an asset deletes its offspring, too, which may belong to other organisations:
        # the user needs to be allowed to delete each of them (and any data in the subtree, checked on the asset itself).
        for descendant in asset.offspring:
            check_access(descendant, "edit-assets")
        if asset_contains_data(asset):
            check_access(asset, "delete-data")
        # An automation elsewhere may read from a sensor of this asset or its offspring, whose runs are refused once it is gone.
        involved_automations = automations_involving_assets([asset])
        delete_asset(asset)
        db.session.commit()
        # This comes after the commit, as working out a status may roll back the session.
        commit_refreshed_automation_statuses(
            involved_automations, after=f"asset {id} was deleted"
        )
        return {}, 204

    @route("/<id>/chart", strict_slashes=False)  # strict on next version? see #1014
    @use_kwargs(
        {
            "asset": AssetIdField(
                data_key="id", status_if_not_found=HTTPStatus.NOT_FOUND
            )
        },
        location="path",
    )
    @use_kwargs(AssetChartKwargsSchema, location="query")
    @permission_required_for_context("read", ctx_arg_name="asset")
    def get_chart(self, id: int, asset: GenericAsset, **kwargs):
        """
        .. :quickref: Charts; Download an embeddable chart with time series data
        ---
        get:
          summary: Download an embeddable chart with time series data
          description: |
            This endpoint returns a chart with time series for an asset.

            The response contains the HTML and JavaScript needed to embedded and render the chart in an HTML page.
            This is used by the FlexMeasures UI.

            To learn how to embed the response in your web page, see [this section](https://flexmeasures.readthedocs.io/latest/tut/building_uis.html#embedding-charts) in the developer documentation.
          security:
            - ApiKeyAuth: []
          parameters:
            - in: path
              name: id
              description: ID of the asset to download a chart for.
              schema:
                type: integer
            - in: query
              schema: AssetChartOpenAPISchema
          responses:
            200:
              description: PROCESSED
            400:
              description: INVALID_REQUEST, REQUIRED_INFO_MISSING, UNEXPECTED_PARAMS
            401:
              description: UNAUTHORIZED
            403:
              description: INVALID_SENDER
            422:
              description: UNPROCESSABLE_ENTITY
          tags:
            - Assets
        """
        # Store selected time range as session variables, for a consistent UX across UI page loads.
        set_session_variables(
            "event_starts_after",
            "event_ends_before",
            aliases={"event_starts_after": "start", "event_ends_before": "end"},
        )
        return json_text_response(json.dumps(asset.chart(**kwargs)))

    @route(
        "/<id>/chart_data", strict_slashes=False
    )  # strict on next version? see #1014
    @use_kwargs(
        {
            "asset": AssetIdField(
                data_key="id", status_if_not_found=HTTPStatus.NOT_FOUND
            )
        },
        location="path",
    )
    @use_kwargs(AssetChartDataKwargsSchema, location="query")
    @permission_required_for_context("read", ctx_arg_name="asset")
    def get_chart_data(self, id: int, asset: GenericAsset, **kwargs):
        """
        .. :quickref: Charts; Download time series for use in charts
        ---
        get:
          summary: Download time series for use in charts
          description: Data for use in charts (in case you have the chart specs already).
          security:
            - ApiKeyAuth: []
          parameters:
            - in: path
              name: id
              description: ID of the asset to download data for.
              schema:
                type: integer
            - in: query
              schema: AssetChartDataOpenAPISchema
          responses:
            200:
              description: PROCESSED
              content:
                application/json:
                  schema:
                    type: object
            400:
              description: INVALID_REQUEST, REQUIRED_INFO_MISSING, UNEXPECTED_PARAMS
            401:
              description: UNAUTHORIZED
            403:
              description: INVALID_SENDER
            422:
              description: UNPROCESSABLE_ENTITY
          tags:
            - Assets
        """
        sensors = asset.chart_sensors(kwargs.pop("chart_type", None))
        return json_text_response(asset.chart_data_json(sensors=sensors, **kwargs))

    @route("/<id>/chart_annotations", strict_slashes=False)
    @use_kwargs(
        {
            "asset": AssetIdField(
                data_key="id", status_if_not_found=HTTPStatus.NOT_FOUND
            )
        },
        location="path",
    )
    @use_kwargs(AssetChartAnnotationsKwargsSchema, location="query")
    @permission_required_for_context("read", ctx_arg_name="asset")
    def get_chart_annotations(self, id: int, asset: GenericAsset, **kwargs):
        """
        .. :quickref: Charts; Download annotations for use in charts
        ---
        get:
          summary: Download annotations for use in charts
          description: |
            Get annotations for use in charts (in case you have the chart specs already).
            Annotations on the asset and on the asset's account are returned.
          security:
            - ApiKeyAuth: []
          parameters:
            - in: path
              name: id
              description: ID of the asset to download annotations for.
              schema:
                type: integer
            - in: query
              name: start
              description: Only return annotations that end after this datetime (legacy alias `event_starts_after`). May be given alone, or paired with `duration` to derive `end`.
              schema:
                type: string
                format: date-time
            - in: query
              name: end
              description: Only return annotations that start before this datetime (legacy alias `event_ends_before`). May be given alone, or paired with `duration` to derive `start`.
              schema:
                type: string
                format: date-time
            - in: query
              name: duration
              description: Duration of the event window, in ISO 8601 duration format. Provide together with `start` or `end` to derive the other bound.
              schema:
                type: string
                format: duration
            - in: query
              name: prior
              description: Only return annotations recorded before this datetime (legacy alias `beliefs_before`).
              schema:
                type: string
                format: date-time
            - in: query
              name: clip
              description: If true (default), clip annotations to the requested time window.
              schema:
                type: boolean
          responses:
            200:
              description: PROCESSED
              content:
                application/json:
                  schema:
                    type: array
                    items:
                      type: object
            400:
              description: INVALID_REQUEST, REQUIRED_INFO_MISSING, UNEXPECTED_PARAMS
            401:
              description: UNAUTHORIZED
            403:
              description: INVALID_SENDER
            422:
              description: UNPROCESSABLE_ENTITY
          tags:
            - Assets
        """
        event_starts_after = kwargs.get("event_starts_after", None)
        event_ends_before = kwargs.get("event_ends_before", None)
        df = asset.search_annotations(
            annotations_after=event_starts_after,
            annotations_before=event_ends_before,
            beliefs_after=kwargs.get("beliefs_after", None),
            beliefs_before=kwargs.get("beliefs_before", None),
            include_account_annotations=True,
            as_frame=True,
        )
        if kwargs["clip"]:
            df["start"] = df["start"].clip(lower=event_starts_after)
            df["end"] = df["end"].clip(upper=event_ends_before)

        # Wrap and stack annotations
        df = prepare_annotations_for_chart(df)

        # Return JSON records
        df = df.reset_index()
        df["source"] = df["source"].astype(str)
        return json_text_response(with_epoch_milliseconds(df).to_json(orient="records"))

    @route("/<id>/auditlog")
    @use_kwargs(
        {"asset": AssetIdField(data_key="id")},
        location="path",
    )
    @permission_required_for_context("read", ctx_arg_name="asset")
    @use_kwargs(AssetAuditLogPaginationSchema, location="query")
    @as_json
    def auditlog(
        self,
        id: int,
        asset: GenericAsset,
        page: int | None = None,
        per_page: int | None = None,
        filter: list[str] | None = None,
        sort_by: str | None = None,
        sort_dir: str | None = None,
    ):
        """
        .. :quickref: Assets; Get history of asset related actions.
        ---
        get:
          summary: Get history of asset related actions.
          description: |
            The endpoint is paginated and supports search filters.
              - If the `page` parameter is not provided, all audit logs are returned paginated by `per-page` (legacy alias: `per_page`, default is 10).
              - If a `page` parameter is provided, the response will be paginated, showing a specific number of assets per page as defined by `per-page` (default is 10).
              - If `sort-by` (field name, legacy alias: `sort_by`) and `sort-dir` ("asc" or "desc", legacy alias: `sort_dir`) are provided, the list will be sorted.
              - If a search 'filter' is provided, the response will filter out audit logs where each search term is either present in the event or active user name.
                The response schema for pagination is inspired by [DataTables](https://datatables.net/manual/server-side)
          security:
            - ApiKeyAuth: []
          parameters:
            - in: path
              name: id
              required: true
              description: ID of the asset to get the history for.
              schema:
                type: integer
            - in: query
              schema: AssetAuditLogPaginationSchema
          responses:
            200:
              description: PROCESSED
              content:
                application/json:
                  schema:
                    type: object
                    examples:
                      pagination:
                        summary: Pagination response
                        value:
                          data:
                            - event: Asset test asset deleted
                              event_datetime: "2021-01-01T00:00:00+01:00"
                              active_user_name: 'Test user'
                          num_records: 1,
                          filtered_records: 1
            400:
              description: INVALID_REQUEST, REQUIRED_INFO_MISSING, UNEXPECTED_PARAMS
            401:
              description: UNAUTHORIZED
            403:
              description: INVALID_SENDER
            422:
              description: UNPROCESSABLE_ENTITY
          tags:
            - Assets
        """
        query_statement = AssetAuditLog.affected_asset_id == asset.id
        query = select(AssetAuditLog).filter(query_statement)

        if filter:
            search_terms = filter[0].split(" ")
            query = query.filter(
                or_(
                    *[AssetAuditLog.event.ilike(f"%{term}%") for term in search_terms],
                    *[
                        AssetAuditLog.active_user_name.ilike(f"%{term}%")
                        for term in search_terms
                    ],
                )
            )

        if sort_by is not None and sort_dir is not None:
            valid_sort_columns = {"event_datetime": AssetAuditLog.event_datetime}

            query = query.order_by(
                valid_sort_columns[sort_by].asc()
                if sort_dir == "asc"
                else valid_sort_columns[sort_by].desc()
            )

        select_pagination: SelectPagination = db.paginate(
            query, per_page=per_page, page=page
        )

        num_records = db.session.scalar(
            select(func.count(AssetAuditLog.id)).where(query_statement)
        )

        audit_logs_response: list = [
            {
                "event": audit_log.event,
                "event_datetime": as_user_time_isoformat(audit_log.event_datetime),
                "active_user_name": audit_log.active_user_name,
                "active_user_id": audit_log.active_user_id,
            }
            for audit_log in select_pagination.items
        ]

        response = {
            "data": audit_logs_response,
            "num-records": num_records,
            "filtered-records": select_pagination.total,
        }

        return response, 200

    @route("/<id>/automations", methods=["GET"])
    @use_kwargs(
        {"asset": AssetIdField(data_key="id")},
        location="path",
    )
    @use_kwargs(AssetAutomationsQuerySchema, location="query")
    @permission_required_for_context("read", ctx_arg_name="asset")
    @as_json
    def get_automations(
        self, id: int, asset: GenericAsset, include_child_assets: bool = True
    ):
        """
        .. :quickref: Assets; Get all automations defined on an asset.

        ---
        get:
          summary: Get all automations defined on an asset.
          description: |
            The response will be a list of automations: recurring forecasting, scheduling, reporting or plugin-defined tasks
            defined on the asset. Each entry shows the automation's ID, when it was created,
            its type, name, activation status, whether it is monitored, and its recurrence, both as a cron string
            and described in natural language. Each entry also shows the IANA timezone in which its cron expression is interpreted,
            and both its cursor and its next scheduled run as clock times in that same timezone (the next run is null while inactive).
            The next run excludes pending catch-up work.

            By default, the automations of the assets below it are included as well, at any depth, so that a site asset reports everything that runs below it.
            Pass `include-child-assets=false` to list only the automations defined on the asset itself.
            Only the assets below it which you may read are included.
            Each entry names the asset it is defined on, in `asset` and `asset-name`.
          security:
            - ApiKeyAuth: []
          parameters:
            - in: path
              name: id
              required: true
              description: ID of the asset to get the automations for.
              schema:
                type: integer
            - in: query
              name: include-child-assets
              required: false
              description: Whether to also list the automations of the assets below it, at any depth (default true).
              schema:
                type: boolean
          responses:
            200:
              description: PROCESSED
              content:
                application/json:
                  examples:
                    automations:
                      summary: List of automations
                      value:
                        automations:
                          - id: 1
                            created-at: "2026-07-11T00:00:00+00:00"
                            asset: 1
                            asset-name: Solar panels
                            type: forecasting
                            name: Day-ahead PV forecasts
                            cron: "0 6 * * *"
                            timezone: Europe/Amsterdam
                            cursor: "2026-07-11T06:00:00+02:00"
                            next-run: "2026-07-12T06:00:00+02:00"
                            recurrence-description: "At 06:00"
                            revision: 1
                            active: true
                            monitored: true
                            runs-as:
                              id: 2
                              name: toy-user
                            job-stats:
                              finished: 3
                        redis-connection-err: null
            401:
              description: UNAUTHORIZED
            403:
              description: INVALID_SENDER
            422:
              description: UNPROCESSABLE_ENTITY
          tags:
            - Assets
        """
        # A child asset can belong to another account than its parent, so only the ones the user may read are listed.
        assets = [asset] + (
            get_readable_offspring(asset) if include_child_assets else []
        )

        # Each asset's job counts are collected in one pass over the job cache, rather than one request per automation.
        redis_connection_err = None
        job_stats: dict[int, dict[str, int]] = {}
        try:
            for asset_to_report_on in assets:
                job_stats.update(get_asset_automations_job_stats(asset_to_report_on))
        except NoRedisConfigured as e:
            job_stats = {}
            redis_connection_err = e.args[0]
        except RedisError:
            current_app.logger.warning(
                "Could not load automation job statistics because Redis is unavailable.",
                exc_info=True,
            )
            job_stats = {}
            redis_connection_err = (
                "Redis is unavailable; job statistics could not be loaded."
            )

        automations_data = []
        for asset_to_report_on in assets:
            for automation in asset_to_report_on.automations:
                automation_data = automation_schema.dump(automation)
                automation_data["recurrence-description"] = describe_cronstr(
                    automation.cronstr
                )
                # Name the asset here, so that a listing spanning several of them stays readable.
                automation_data["asset-name"] = asset_to_report_on.name
                automation_data["job-stats"] = job_stats.get(automation.id, {})
                automations_data.append(automation_data)
        return {
            "automations": automations_data,
            "redis-connection-err": redis_connection_err,
        }, 200

    @route("/automations", methods=["GET"])
    @use_kwargs(
        {
            "scope": fields.Str(
                required=True,
                validate=validate.OneOf(["public", "all"]),
                metadata={
                    "description": "`public` for the automations on public assets, or `all` for every automation you may read."
                },
            ),
            "page": fields.Int(required=False, validate=validate.Range(min=1)),
            "per_page": fields.Int(
                data_key="per-page",
                required=False,
                validate=validate.Range(min=1),
                load_default=10,
            ),
        },
        location="query",
    )
    @as_json
    def get_automations_across_assets(
        self, scope: str, page: int | None = None, per_page: int = 10
    ):
        """
        .. :quickref: Assets; List automations across assets.

        ---
        get:
          summary: List automations across assets.
          description: |
            List the automations on public assets, or every automation you may read, such as to pick one to wait for.
            Job counts are left out, as those are looked up per asset.
            The automations are listed by ID.
            Without `page`, all of them are listed.
            Pass `page`, and optionally `per-page` (default 10), to list one page of them, along with `num-records`, how many there are in all.
          security:
            - ApiKeyAuth: []
          parameters:
            - in: query
              name: scope
              required: true
              description: "`public` for the automations on public assets, or `all` for every automation you may read."
              schema:
                type: string
                enum: [public, all]
            - in: query
              name: page
              required: false
              description: The page to list, starting at 1.
              schema:
                type: integer
            - in: query
              name: per-page
              required: false
              description: How many automations to list per page.
              schema:
                type: integer
                default: 10
          responses:
            200:
              description: PROCESSED
            401:
              description: UNAUTHORIZED
            422:
              description: UNPROCESSABLE_ENTITY
          tags:
            - Assets
        """
        # Read access is decided per asset, so what may not be read is dropped before paging,
        # and each page holds as many automations as asked for while there are more.
        readable_assets: dict[int, bool] = {}
        readable = []
        for automation in get_automations_in_scope(
            scope, [account.id for account in get_accessible_accounts()]
        ):
            if automation.asset_id not in readable_assets:
                readable_assets[automation.asset_id] = _may_read_automation(automation)
            if readable_assets[automation.asset_id]:
                readable.append(automation)
        listed = (
            readable
            if page is None
            else readable[(page - 1) * per_page : page * per_page]  # noqa: E203
        )
        automations_data = []
        for automation in listed:
            automation_data = automation_schema.dump(automation)
            automation_data["recurrence-description"] = describe_cronstr(
                automation.cronstr
            )
            automation_data["asset-name"] = automation.asset.name
            automations_data.append(automation_data)
        response: dict = {"automations": automations_data}
        if page is not None:
            response["num-records"] = len(readable)
        return response, 200

    @route("/<id>/automations/<int:automation_id>", methods=["GET"])
    @use_kwargs(
        {
            "asset": AssetIdField(data_key="id"),
            "automation_id": fields.Int(),
        },
        location="path",
    )
    @use_kwargs(
        {
            "include": fields.List(
                fields.Str(validate=validate.OneOf(["waited-for-by"])),
                load_default=list,
                metadata={
                    "description": "Extra fields to include: `waited-for-by`, the automations that wait for this one."
                },
            )
        },
        location="query",
    )
    @permission_required_for_context("read", ctx_arg_name="asset")
    @as_json
    def get_automation(
        self,
        id: int,
        automation_id: int,
        asset: GenericAsset,
        include: list[str] | None = None,
    ):
        """
        .. :quickref: Assets; Get details of one automation defined on an asset.

        ---
        get:
          summary: Get details of one automation defined on an asset.
          description: |
            In addition to the fields shown when listing automations, the response shows
            the automation's parameters (forecast parameters or a schedule trigger message),
            the data source it records under, as its `source` (null for schedule automations), including the configuration its data generator was set up with,
            the sensors it reads from and writes to,
            durable run status, and counts of recently created jobs, per job status.
            Anyone who may read the asset sees its automations, also where they involve sensors that this user may not read:
            such a sensor is listed with its ID only, its name null and `readable` false.
            Note that jobs in Redis have a limited TTL, so not all past jobs will be counted, while durable run status records queueing attempts and outcomes even after those jobs expire.
            The cursor is the time of the most recent run the automation committed to, in the automation's own timezone; runs at or before it are never queued again.
            It advances just before queueing, so it does not indicate that queueing or the forecast itself succeeded.

            Pass `include=waited-for-by` to also list the automations that wait for this one, such as before deleting it.
            They are looked up across all automations, and one you may not read is listed as a bare ID.
          security:
            - ApiKeyAuth: []
          parameters:
            - in: path
              name: id
              required: true
              description: ID of the asset.
              schema:
                type: integer
            - in: path
              name: automation-id
              required: true
              description: ID of the automation.
              schema:
                type: integer
            - in: query
              name: include
              required: false
              description: Extra fields to include, namely `waited-for-by`.
              schema:
                type: array
                items:
                  type: string
                  enum: [waited-for-by]
          responses:
            200:
              description: PROCESSED
              content:
                application/json:
                  examples:
                    automation:
                      summary: Automation details
                      value:
                        id: 1
                        created-at: "2026-07-11T00:00:00+00:00"
                        asset: 1
                        type: forecasting
                        name: Day-ahead PV forecasts
                        cron: "0 6 * * *"
                        timezone: Europe/Amsterdam
                        cursor: "2026-07-11T06:00:00+02:00"
                        next-run: "2026-07-12T06:00:00+02:00"
                        recurrence-description: "At 06:00"
                        revision: 1
                        active: true
                        monitored: true
                        runs-as:
                          id: 2
                          name: toy-user
                        parameters:
                          sensor: 2092
                        source:
                          id: 6
                          description: "forecaster 'TrainPredictPipeline' (v1)"
                          config:
                            model: CustomLGBM
                            train-period: P30D
                        input-sensors:
                          - id: 2092
                            name: power
                            readable: true
                          - id: 2093
                            name: null
                            readable: false
                        output-sensors:
                          - id: 2092
                            name: power
                            readable: true
                        job-stats:
                          finished: 3
                          failed: 1
                        run-stats:
                          total: 1
                          dispatch:
                            queued: 1
                          execution:
                            succeeded: 1
                          latest-run:
                            id: 12
                            scheduled-at: "2026-07-11T04:00:00+00:00"
                            revision: 1
                            dispatch-state: queued
                            execution-state: succeeded
                            attempt-count: 1
                            intended-job-count: 2
                            queued-job-count: 2
                            last-error: null
                          recent-runs: []
                        redis-connection-err: null
            401:
              description: UNAUTHORIZED
            403:
              description: INVALID_SENDER
            404:
              description: NOT_FOUND
            422:
              description: UNPROCESSABLE_ENTITY
          tags:
            - Assets
        """
        automation = db.session.get(Automation, automation_id)
        if automation is None or automation.asset_id != asset.id:
            return {
                "message": f"Asset {asset.id} has no automation with id {automation_id}."
            }, 404
        automation_data = automation_schema.dump(automation)
        automation_data["recurrence-description"] = describe_cronstr(automation.cronstr)
        automation_data["parameters"] = automation.parameters
        automation_data["source"] = (
            {
                "id": automation.generator.id,
                "description": automation.generator.description,
                # The static settings the data generator was configured with, such as the model it trains.
                # They are what distinguishes this source from another one of the same model, so they belong with it.
                "config": automation.generator.attributes.get("data_generator", {}).get(
                    "config", {}
                ),
            }
            if automation.generator is not None
            else None
        )
        try:
            automation_sensors = resolve_automation_sensors(automation)
        except AutomationSensorsUnknown as e:
            # One broken automation should not keep this response from rendering.
            current_app.logger.warning(str(e))
            automation_sensors = {"input_sensors": [], "output_sensors": []}
        # Whoever may read the asset may see what runs on it, as they may also manage it, or rely on what it computes.
        # A sensor they may not read is named by its ID alone, which its parameters or config show anyway.
        for key in ("input_sensors", "output_sensors"):
            automation_data[key.replace("_", "-")] = [
                (
                    {"id": sensor.id, "name": sensor.name, "readable": True}
                    if _may_read(sensor)
                    else {"id": sensor.id, "name": None, "readable": False}
                )
                for sensor in automation_sensors[key]
            ]
        if "waited-for-by" in (include or []):
            automation_data["waited-for-by"] = [
                {
                    "automation": waiting.id,
                    **(
                        {
                            "name": waiting.name,
                            "asset": waiting.asset_id,
                            "asset-name": waiting.asset.name,
                        }
                        if _may_read_automation(waiting)
                        else {}
                    ),
                }
                for waiting in get_automations_waiting_for(automation)
            ]
        redis_connection_err = None
        try:
            automation_data["job-stats"] = get_automation_job_stats(automation)
        except NoRedisConfigured as e:
            automation_data["job-stats"] = {}
            redis_connection_err = e.args[0]
        except RedisError:
            current_app.logger.warning(
                "Could not load automation job statistics because Redis is unavailable.",
                exc_info=True,
            )
            automation_data["job-stats"] = {}
            redis_connection_err = (
                "Redis is unavailable; job statistics could not be loaded."
            )
        # A run may wait for another organisation's automation, which a skipped run's error and its upstream runs should not name,
        # except to a reader who may read every automation, who gets them as stored, also once the upstream automation is deleted.
        automation_data["run-stats"] = get_automation_run_stats(
            automation,
            may_read=(
                None
                if user_has_admin_access(current_user, "read")
                else _may_read_automation
            ),
        )
        automation_data["redis-connection-err"] = redis_connection_err
        return automation_data, 200

    @route("/<id>/automations", methods=["POST"])
    # An automation sets off computation on its own, again and again, so creating one draws on the trigger budget.
    @limit_triggers()
    @use_kwargs(
        {"asset": AssetIdField(data_key="id")},
        location="path",
    )
    @use_args(AutomationCreationSchema(), location="json")
    # Managing an automation is gated like running one:
    # an automation exists to write data under the asset, so the same principals that may add data there may define it.
    # The sensors it involves are checked separately, against the user's own access.
    @permission_required_for_context("manage-automations", ctx_arg_name="asset")
    @as_json
    def post_automation(self, automation_data: dict, id: int, asset: GenericAsset):
        """
        .. :quickref: Assets; Create an automation on an asset.

        ---
        post:
          summary: Create an automation on an asset.
          description: |
            Create a recurring forecasting, scheduling, reporting or plugin-defined task on the asset.
            The parameters are validated by the schema matching the automation type:
            forecast parameters for type `forecasting`,
            a schedule trigger message (without the asset id) for type `scheduling`,
            report parameters for type `reporting`, or the registered plugin schema.
            Requires permission to add data under the asset.

            An automation runs again and again, so its parameters cannot fix a moment in time:
            a `start`, `end` or `prior` among them is refused.
            Say instead how the period each run covers relates to that run,
            with two of `start-offset`, `end-offset` and `duration`.
            The offsets are chains of comma-separated Pandas offsets, plus `DB` (day begin) and `HB` (hour begin),
            applied to the time the run was due, on the automation's own clock.
            Leave the timing out to start at the time of each run,
            or, for a report, to cover the period since the last successful report.

            The automation can only involve sensors that you have access to yourself:
            read access to the sensors it reads data from,
            and permission to record data on the sensors it writes to.

            An automation can wait for other automations that it consumes the results of, listed in `depends-on`.
            Each of its runs then waits for their latest runs due at or before its own scheduled time, and queues its jobs once those ended,
            or is skipped if one of them failed, unless that dependency has `allow-failure` set.
            The automations it waits for can be on any asset you can read, and may recur on another schedule.
            The response warns about each of them that does not deliver what this automation's runs need yet, under `upstream-warnings`,
            with its `automation`, `name`, `asset`, `asset-name`, `last-succeeded-at` (null if never), a `message`,
            and the `problem`: `never-succeeded`, `latest-run-failed` (and its failure is not allowed for), `runs-refused` (as its status says) or `inactive`.
            The messages are also listed under `warnings`.
            Nothing is run for it: to start the chain, trigger this automation with `with-upstream=true`.

            Unless you are an admin, the cron expression may not run more often than the minimum interval for the automation's type:
            by default once every 15 minutes, once an hour for automations whose jobs go to the forecasting queue,
            and once a minute for those whose jobs go to the ingestion queue, such as automations of plugins that import data
            (a host can change this with the `FLEXMEASURES_AUTOMATION_MIN_INTERVAL` setting).
            Creating an automation counts against the trigger rate limit.
          security:
            - ApiKeyAuth: []
          parameters:
            - in: path
              name: id
              required: true
              description: ID of the asset to create the automation on.
              schema:
                type: integer
          requestBody:
            content:
              application/json:
                schema: AutomationCreationSchema
                examples:
                  daily_forecasts:
                    summary: Daily forecasts of sensor 2092
                    description: >-
                      Runs every day at 06:00, read as minute-then-hour,
                      in the automation's own timezone.
                    value:
                      name: Day-ahead PV forecasts
                      cron: "0 6 * * *"
                      type: forecasting
                      parameters:
                        sensor: 2092
                  day_ahead_schedules:
                    summary: Schedules for the whole of the next day
                    description: >-
                      Runs every day at noon, and covers the day after the one each run was due on, read on the automation's own clock.
                    value:
                      name: Day-ahead schedules
                      cron: "0 12 * * *"
                      timezone: Europe/Amsterdam
                      type: scheduling
                      parameters:
                        start-offset: "1D,DB"
                        duration: P1D
                  forecasts_on_an_existing_source:
                    summary: Forecasts computed by an existing data source
                    description: >-
                      Reuses the forecaster and the configuration stored on data source 6,
                      and records the forecasts under that same source.
                    value:
                      name: Day-ahead PV forecasts
                      cron: "0 6 * * *"
                      type: forecasting
                      source: 6
                      parameters:
                        sensor: 2092
          responses:
            201:
              description: CREATED
            401:
              description: UNAUTHORIZED
            403:
              description: INVALID_SENDER
            422:
              description: UNPROCESSABLE_ENTITY
          tags:
            - Assets
        """
        if automation_data.get(
            "monitored"
        ) is False and not user_administers_automations(current_user, asset):
            return invalid_sender(message=MONITORING_IS_FOR_ADMINS)
        try:
            _refuse_too_frequent_automation(
                automation_data,
                automation_data.get("automation_type", "forecasting"),
            )
            automation, warnings = create_automation(
                asset, origin="API", check_permissions=True, **automation_data
            )
        except ValidationError as e:
            # The service names the part of the request each error came from,
            # so that an error in the config is not reported against the parameters.
            return unprocessable_entity(e.messages)
        except AutomationSensorsUnknown as e:
            return unprocessable_entity(str(e))
        except ValueError as e:
            return unprocessable_entity(str(e))
        upstream_warnings = get_upstream_warnings(
            automation,
            [dependency.upstream.id for dependency in automation.dependencies],
        )
        db.session.commit()
        response = automation_schema.dump(automation)
        response["recurrence-description"] = describe_cronstr(automation.cronstr)
        response["warnings"] = warnings + [
            warning["message"] for warning in upstream_warnings
        ]
        response["upstream-warnings"] = upstream_warnings
        return response, 201

    @route("/<id>/automations/<int:automation_id>", methods=["PATCH"])
    @use_kwargs(
        {
            "asset": AssetIdField(data_key="id"),
            "automation_id": fields.Int(),
        },
        location="path",
    )
    @use_args(AutomationUpdateSchema(), location="json")
    # Managing an automation is gated like running one:
    # an automation exists to write data under the asset, so the same principals that may add data there may define it.
    # The sensors it involves are checked separately, against the user's own access.
    @permission_required_for_context("manage-automations", ctx_arg_name="asset")
    @as_json
    def patch_automation(
        self, automation_data: dict, id: int, automation_id: int, asset: GenericAsset
    ):
        """
        .. :quickref: Assets; Update an automation.

        ---
        patch:
          summary: Update an automation.
          description: |
            Any subset of the fields can be sent.

            Changing the recurrence or the timezone, or reactivating the automation, resets its cursor to just before the minute of the change,
            so runs from before it are not caught up on, while a run due in that very minute still is.
            An automation's runs wait for the latest runs of the automations in `depends-on` that are due at or before their own scheduled time,
            so either side of a dependency can change its recurrence or timezone.
            The automations newly added to `depends-on`, or whose `allow-failure` was switched off, that do not deliver what this automation's runs need yet are warned about,
            under `upstream-warnings` and `warnings`, as when creating an automation.
            Flagging an automation as critical, or no longer critical, leaves its cursor as it is, as it does not change which runs are due.
            Unless you are an admin, a new cron expression may not run more often than the minimum interval for the automation's type:
            by default once every 15 minutes, once an hour for automations whose jobs go to the forecasting queue,
            and once a minute for those whose jobs go to the ingestion queue, such as automations of plugins that import data
            (a host can change this with the `FLEXMEASURES_AUTOMATION_MIN_INTERVAL` setting).

            New `parameters`, a new `data-generator` or `config`, or another `source` are validated as on creation, including the access checks on the sensors involved.
            Every run of the automation checks the access of the user it runs as (`runs-as`: its creator, at first), who stays the same,
            so the sensors involved are checked against the access of both the user making the change and that user.
            When that user may not run the edited automation, the 403 response carries `reason: run-user-inactive` (they are missing or inactive) or `reason: run-user-lacks-access` (their access falls short).
            Set `run-as-me` to have the automation run as the user making the change from then on, instead;
            the sensors are then checked against that user's access only, and the switch is written to the asset's audit log.
            Use this to take over an automation whose runs are refused, for instance because that user's account was deactivated, or they no longer have access to one of its sensors.
            Admins, the account admins of the asset's organisation and its consultants can instead hand the automation to someone else, by sending that user's ID as `run-as` (for instance, before a colleague leaves).
            The change is refused (403, with `reason: named-run-user-lacks-access` and the `refusal`) when that user could not run the automation, as every run would then be refused,
            and a user who does not exist, is inactive, or is not one you may see, is refused alike (422, under `run-as`).
            An automation set up through the CLI runs as nobody, as the CLI is trusted:
            an edit of it is checked against the access of the user making the change only, and its runs stay unchecked.
            A new `config` replaces the current one as a whole, so it has to repeat any setting to keep.
            It moves the automation to the data source storing that config, and the old data source is left as it is,
            because other automations may share it, and what was computed under it was computed with its config.
            Sending a `data-generator` without a `config`, or the other way round, keeps the one left out.
            Runs before and after such a change are kept apart, while which runs are due stays the same.
            A schedule automation's data source follows from the asset, so it accepts new `parameters` only.

            Requires permission to add data under the asset.
          security:
            - ApiKeyAuth: []
          parameters:
            - in: path
              name: id
              required: true
              description: ID of the asset.
              schema:
                type: integer
            - in: path
              name: automation-id
              required: true
              description: ID of the automation.
              schema:
                type: integer
          requestBody:
            content:
              application/json:
                schema: AutomationUpdateSchema
                examples:
                  deactivate:
                    summary: Deactivate the automation
                    value:
                      active: false
                  wait_for_another_automation:
                    summary: Wait for the runs of automation 4
                    description: >-
                      Each run waits for the latest run of automation 4 due at or before its own time, and is skipped if that one failed.
                    value:
                      depends-on:
                        - automation: 4
                  new_parameters:
                    summary: Forecast another sensor
                    value:
                      parameters:
                        sensor: 2093
                  new_config:
                    summary: Train the forecaster on more history
                    description: >-
                      Moves the automation to the data source storing this config, keeping its forecaster.
                    value:
                      config:
                        train-period: P60D
                  run_as_me:
                    summary: Take over the automation's runs
                    description: >-
                      Every run checks your access from now on, for example because the runs of the user it ran as are refused.
                    value:
                      run-as-me: true
                  run_as:
                    summary: Hand the automation's runs to someone else
                    description: >-
                      Every run checks the access of user 2 from now on. Only for admins, the account admins of the asset's organisation and its consultants.
                    value:
                      run-as: 2
                  stop-monitoring:
                    summary: Stop reporting the automation's failed runs
                    value:
                      monitored: false
          responses:
            200:
              description: PROCESSED
            401:
              description: UNAUTHORIZED
            403:
              description: INVALID_SENDER
            404:
              description: NOT_FOUND
            422:
              description: UNPROCESSABLE_ENTITY
          tags:
            - Assets
        """
        automation = db.session.get(Automation, automation_id)
        if automation is None or automation.asset_id != asset.id:
            return {
                "message": f"Asset {asset.id} has no automation with id {automation_id}."
            }, 404
        monitored = automation_data.get("monitored")
        if (
            monitored is not None
            and monitored != automation.monitored
            and not user_administers_automations(current_user, asset)
        ):
            return invalid_sender(message=MONITORING_IS_FOR_ADMINS)
        run_as = automation_data.pop("run_as", None)
        if (
            run_as is not None
            and run_as != current_user.id
            and not user_administers_automations(current_user, asset)
        ):
            return invalid_sender(message=CHOOSING_THE_RUN_USER_IS_FOR_ADMINS)
        try:
            _refuse_too_frequent_automation(automation_data, automation.type)
            if automation_data.get("active") and not automation.active:
                # Activating an automation (e.g. a copy, which starts inactive) holds its cron expression to the same rule
                _refuse_too_frequent_automation(
                    {"cronstr": automation_data.get("cronstr", automation.cronstr)},
                    automation.type,
                )
            # Only the automations it newly waits for, or no longer allows to fail, are warned about, so that editing a chained automation does not repeat the warning.
            waited_for = {
                dependency.upstream_id: dependency.allow_failure
                for dependency in automation.dependencies
            }
            update_automation(
                automation,
                origin="API",
                check_permissions=True,
                run_as_editor=automation_data.pop("run_as_me", False),
                run_as_user_id=run_as,
                **automation_data,
            )
        except AssignedRunUserLacksAccess as e:
            # The run user is set before they are checked, so the edit is undone as a whole.
            db.session.rollback()
            return {
                "message": f"The automation was not changed, as the user to run it as could not run it: {e.refusal}",
                "status": "INVALID_SENDER",
                # Not run-user-lacks-access: it is not the user the automation runs as, so taking it over is no answer.
                "reason": "named-run-user-lacks-access",
                "refusal": e.refusal,
            }, 403
        except RunUserLacksAccess as e:
            return {
                "message": e.api_message,
                "status": "INVALID_SENDER",
                # The refusal without how to take over, and a code to recognise it by, for clients with their own way to take over.
                "reason": e.reason,
                "refusal": e.refusal,
            }, 403
        except ValidationError as e:
            db.session.rollback()
            return unprocessable_entity(e.messages)
        except AutomationSensorsUnknown as e:
            return unprocessable_entity(str(e))
        except UnnameableRunUser as e:
            # Under the field, as the other refusals of `run-as` are, so a client (or the edit form) can show it next to it.
            return unprocessable_entity({"run-as": [str(e)]})
        except ValueError as e:
            return unprocessable_entity(str(e))
        upstream_warnings = get_upstream_warnings(
            automation, get_upstream_ids_to_warn_about(automation, waited_for)
        )
        db.session.commit()
        response = automation_schema.dump(automation)
        response["recurrence-description"] = describe_cronstr(automation.cronstr)
        response["warnings"] = [warning["message"] for warning in upstream_warnings]
        response["upstream-warnings"] = upstream_warnings
        return response, 200

    @route("/<id>/automations/<int:automation_id>", methods=["DELETE"])
    @use_kwargs(
        {
            "asset": AssetIdField(data_key="id"),
            "automation_id": fields.Int(),
        },
        location="path",
    )
    # Managing an automation is gated like running one:
    # an automation exists to write data under the asset, so the same principals that may add data there may define it.
    # The sensors it involves are checked separately, against the user's own access.
    @permission_required_for_context("manage-automations", ctx_arg_name="asset")
    @as_json
    def delete_automation(self, id: int, automation_id: int, asset: GenericAsset):
        """
        .. :quickref: Assets; Delete an automation.

        ---
        delete:
          summary: Delete an automation.
          description: |
            Delete the automation. Any jobs it already queued are unaffected.
            Requires permission to add data under the asset.
          security:
            - ApiKeyAuth: []
          parameters:
            - in: path
              name: id
              required: true
              description: ID of the asset.
              schema:
                type: integer
            - in: path
              name: automation-id
              required: true
              description: ID of the automation.
              schema:
                type: integer
          responses:
            204:
              description: DELETED
            401:
              description: UNAUTHORIZED
            403:
              description: INVALID_SENDER
            404:
              description: NOT_FOUND
          tags:
            - Assets
        """
        automation = db.session.get(Automation, automation_id)
        if automation is None or automation.asset_id != asset.id:
            return {
                "message": f"Asset {asset.id} has no automation with id {automation_id}."
            }, 404
        remove_automation(automation, origin="API")
        db.session.commit()
        return {}, 204

    @route("/<id>/automations/<int:automation_id>/trigger", methods=["POST"])
    @limit_triggers()
    @use_kwargs(
        {
            "asset": AssetIdField(data_key="id"),
            "automation_id": fields.Int(),
        },
        location="path",
    )
    @use_kwargs(
        {
            "with_downstream": fields.Bool(
                data_key="with-downstream",
                load_default=False,
                metadata={
                    "description": "Also run the active automations downstream of this one, which wait for it, directly or through others, each once the runs it waits for ended."
                },
            ),
            "with_upstream": fields.Bool(
                data_key="with-upstream",
                load_default=False,
                metadata={
                    "description": "First run the active automations upstream of this one, which it waits for, directly or through others, as far as you may run them."
                },
            ),
            "exclude": fields.List(
                fields.Int(),
                load_default=list,
                metadata={
                    "description": "With `with-upstream` or `with-downstream`, IDs of automations not to run, along with what can only be reached through them."
                },
            ),
        },
        location="query",
    )
    # Running an automation writes data under the asset, which is what create-children means here.
    # The sensors it writes to were checked against the same permission when the automation was created,
    # and its output scope is checked again on each run (see validate_automation_output_scope).
    @permission_required_for_context("manage-automations", ctx_arg_name="asset")
    @as_json
    def trigger_automation(
        self,
        id: int,
        automation_id: int,
        asset: GenericAsset,
        with_downstream: bool = False,
        with_upstream: bool = False,
        exclude: list[int] | None = None,
    ):
        """
        .. :quickref: Assets; Trigger a single run of an automation.

        ---
        post:
          summary: Trigger a single run of an automation.
          description: |
            Run one automation now, once, in addition to its recurring runs.
            This is useful to try out a new automation, to re-run one after fixing what made it fail,
            or to refresh its results after late input data arrived.

            The automation runs with the parameters it was created with,
            and the jobs it queues are recorded as its jobs, just like the jobs of a recurring run.
            The run itself is recorded as a run on demand, so it shows in the automation's run history,
            and counts for when the automation last succeeded (see the run plan).

            An on-demand run does not affect the automation's recurrence: its cursor stays where it was,
            so the next recurring run still happens as scheduled, and a missed run is still caught up.
            Inactive automations can be triggered, too, which is how you can try one out before activating it.

            Pass `with-upstream=true` to first run the active automations upstream of this one, which it waits for, directly or through others, and then this one,
            for instance to bring it up to date with what its results are based on.
            Pass `with-downstream=true` to also run the active automations downstream of this one, which wait for it, directly or through others,
            for instance to re-run a chain of automations once the data at its start was backfilled.
            The included automations run in chain order: each waits for the runs triggered along with it,
            and is skipped if one of those failed, unless its dependency allows for failure.
            An automation that is inactive, or that you may not run, is excluded, along with what can only be reached through it.
            Pass `exclude` to exclude automations yourself, such as one of several branches.
            See the `run-plan` endpoint for what this would come down to.
            The response lists the runs under `runs`, in chain order, and the excluded automations under `excluded`, each with the reason,
            including what does not run along with them, and leaving out those you may not read;
            its `job` is that of this automation's own run, if that started right away.
          security:
            - ApiKeyAuth: []
          parameters:
            - in: path
              name: id
              required: true
              description: ID of the asset the automation is defined on.
              schema:
                type: integer
            - in: path
              name: automation-id
              required: true
              description: ID of the automation to run.
              schema:
                type: integer
            - in: query
              name: with-upstream
              required: false
              description: First run the active automations upstream of this one, which it waits for, directly or through others. Cannot be combined with `with-downstream`.
              schema:
                type: boolean
                default: false
            - in: query
              name: with-downstream
              required: false
              description: Also run the active automations downstream of this one, which wait for it, directly or through others.
              schema:
                type: boolean
                default: false
            - in: query
              name: exclude
              required: false
              description: With `with-upstream` or `with-downstream`, IDs of automations not to run.
              schema:
                type: array
                items:
                  type: integer
          responses:
            202:
              description: PROCESSING
              content:
                application/json:
                  examples:
                    triggered:
                      summary: Automation run accepted
                      description: |
                        The automation queued its jobs, which will be picked up by a worker.
                        The `job` field holds the Universally Unique Identifier (UUID) of the job to follow,
                        and `n-jobs` says how many jobs the run queued in total.
                      value:
                        status: ACCEPTED
                        job: "364bfd06-c1fa-430b-8d25-8f5a547651fb"
                        job-url: "/api/v3_0/jobs/364bfd06-c1fa-430b-8d25-8f5a547651fb"
                        n-jobs: 2
                        message: "Request has been accepted for processing."
                    triggered-with-downstream:
                      summary: Automation run accepted, along with the automations downstream of it
                      value:
                        status: ACCEPTED
                        job: "364bfd06-c1fa-430b-8d25-8f5a547651fb"
                        job-url: "/api/v3_0/jobs/364bfd06-c1fa-430b-8d25-8f5a547651fb"
                        n-jobs: 1
                        message: "Started 1 run, and 1 run waits for it."
                        runs:
                          - automation: 7
                            run: 411
                            dispatch-state: queued
                          - automation: 8
                            run: 412
                            dispatch-state: waiting
                        excluded: []
                    triggered-with-upstream:
                      summary: Automation run accepted, after the automations upstream of it
                      value:
                        status: ACCEPTED
                        job: null
                        n-jobs: 1
                        message: "Started 1 run, and 1 run waits for it."
                        runs:
                          - automation: 7
                            run: 411
                            dispatch-state: queued
                          - automation: 8
                            run: 412
                            dispatch-state: waiting
                        excluded:
                          - automation: 5
                            reason: You may not run this automation.
            401:
              description: UNAUTHORIZED
            403:
              description: |
                INVALID_SENDER.
                When the user the automation runs as (`runs-as`) may not run it, the response carries `reason: run-user-inactive` (they are missing or inactive) or `reason: run-user-lacks-access` (their access falls short),
                and `refusal` says why, without how to take over (with `run-as-me`, see the PATCH endpoint).
            404:
              description: NOT_FOUND
            422:
              description: UNPROCESSABLE_ENTITY
          tags:
            - Assets
        """
        automation = db.session.get(Automation, automation_id)
        if automation is None or automation.asset_id != asset.id:
            return {
                "message": f"Asset {asset.id} has no automation with id {automation_id}."
            }, 404
        if with_downstream and with_upstream:
            return unprocessable_entity(
                "Use either with-upstream or with-downstream, not both."
            )
        if with_upstream or with_downstream:
            return self._trigger_automation_chain(
                asset,
                automation,
                "upstream" if with_upstream else "downstream",
                exclude or [],
            )
        if exclude:
            return unprocessable_entity(
                "Use exclude along with with-upstream or with-downstream."
            )
        try:
            # Recorded as a run on demand, so that it shows in the run history and counts for when the automation last succeeded.
            _, returns, _ = run_automation_chain(automation, None)
        except RunsRefused as e:
            db.session.rollback()
            return _runs_refused_response(e)
        except (
            NotImplementedError,
            ValueError,
            ValidationError,
            AutomationSensorsUnknown,
        ) as e:
            db.session.rollback()
            return unprocessable_entity(
                e.messages if isinstance(e, ValidationError) else str(e)
            )
        job_id = (returns or {}).get("job_id")
        if job_id is None:
            db.session.rollback()
            # An automation that says why it queued nothing did so on purpose.
            if not (returns or {}).get("message"):
                current_app.logger.error(
                    "Automation %s ran on demand, but reported no job: %r",
                    automation.id,
                    returns,
                )
            return unprocessable_entity(
                (returns or {}).get("message")
                or f"Automation {automation.id} did not queue any job."
            )
        AssetAuditLog.add_record(
            asset,
            f"Triggered a run of automation '{automation.name}' ({automation.id}).",
        )
        db.session.commit()
        response, status_code = request_accepted_for_processing(job_id)
        response["n-jobs"] = returns.get("n_jobs")
        return response, status_code

    @route("/<id>/automations/<int:automation_id>/run-plan", methods=["GET"])
    @use_kwargs(
        {
            "asset": AssetIdField(data_key="id"),
            "automation_id": fields.Int(),
        },
        location="path",
    )
    @use_kwargs(
        {
            "include": fields.Str(
                required=True,
                validate=validate.OneOf(CHAIN_INCLUDES),
                metadata={
                    "description": "Which part of the chain to include: the automations upstream of this one, which it waits for, or those downstream of it, which wait for it."
                },
            ),
            "exclude": fields.List(
                fields.Int(),
                load_default=list,
                metadata={"description": "IDs of automations not to run."},
            ),
        },
        location="query",
    )
    @permission_required_for_context("read", ctx_arg_name="asset")
    @as_json
    def get_automation_run_plan(
        self,
        id: int,
        automation_id: int,
        asset: GenericAsset,
        include: str,
        exclude: list[int] | None = None,
    ):
        """
        .. :quickref: Assets; See what running an automation along with what is upstream or downstream of it comes down to.

        ---
        get:
          summary: See what running an automation along with what is upstream or downstream of it comes down to.
          description: |
            Nothing is run.
            Runs always flow downstream; `include` says which part of the chain is included.
            The automations that will run are listed under `steps`, in chain order,
            each saying what it waits for among these steps and among the automations that will not run.
            The automations that will not run are listed under `excluded`, each with the reason,
            which of the steps wait for it, and when it last succeeded (null if it never did).
            They include what does not run along with an automation that does not run, as it can only be reached through it.
            They still run on their own schedule, just not because of this request,
            and the steps that wait for them go by the results they last produced.
            An automation you may not read is left out.
          security:
            - ApiKeyAuth: []
          parameters:
            - in: path
              name: id
              required: true
              description: ID of the asset the automation is defined on.
              schema:
                type: integer
            - in: path
              name: automation-id
              required: true
              description: ID of the automation.
              schema:
                type: integer
            - in: query
              name: include
              required: true
              description: Which part of the chain to include, upstream or downstream of this automation.
              schema:
                type: string
                enum: [upstream, downstream]
            - in: query
              name: exclude
              required: false
              description: IDs of automations not to run.
              schema:
                type: array
                items:
                  type: integer
          responses:
            200:
              description: PROCESSED
              content:
                application/json:
                  examples:
                    run-plan:
                      summary: One automation does not run
                      value:
                        steps:
                          - automation: 7
                            waits-for: [5]
                            name: Forecast
                            asset: 3
                            asset-name: Site
                        excluded:
                          - automation: 5
                            reason: You may not run this automation.
                            waited-for-by: [7]
                            name: Day-ahead prices
                            asset: 2
                            asset-name: Market
                            last-succeeded-at: null
            401:
              description: UNAUTHORIZED
            403:
              description: INVALID_SENDER
            404:
              description: NOT_FOUND
            422:
              description: UNPROCESSABLE_ENTITY
          tags:
            - Assets
        """
        automation = db.session.get(Automation, automation_id)
        if automation is None or automation.asset_id != asset.id:
            return {
                "message": f"Asset {asset.id} has no automation with id {automation_id}."
            }, 404
        return (
            plan_automation_chain(
                automation,
                include,
                exclude or [],
                may_read=_may_read_automation,
                may_run=_may_manage_automation,
            ),
            200,
        )

    def _trigger_automation_chain(
        self,
        asset: GenericAsset,
        automation: Automation,
        include: str,
        exclude: list[int],
    ) -> tuple[dict, int]:
        """Run an automation along with what is upstream or downstream of it (see `run_automation_chain`)."""
        try:
            # The automations in a chain may be on other assets, where their runs write data, too.
            # One the user may not run is excluded, rather than refusing the whole chain,
            # as another organisation may wait for this automation, which reading it is enough for.
            runs, returns, excluded = run_automation_chain(
                automation,
                include,
                exclude,
                may_run=_may_manage_automation,
                may_read=_may_read_automation,
            )
        except RunsRefused as e:
            db.session.rollback()
            return _runs_refused_response(e)
        except (
            NotImplementedError,
            ValueError,
            ValidationError,
            AutomationSensorsUnknown,
        ) as e:
            db.session.rollback()
            return unprocessable_entity(
                e.messages if isinstance(e, ValidationError) else str(e)
            )
        for run in runs:
            AssetAuditLog.add_record(
                run.automation.asset,
                (
                    f"Triggered a run of automation '{run.automation.name}' ({run.automation_id}) and of the automations {include} of it."
                    if run.automation_id == automation.id
                    else f"Triggered a run of automation '{run.automation.name}' ({run.automation_id}), {'upstream' if include == 'upstream' else 'downstream'} of automation {automation.id}."
                ),
            )
        db.session.commit()
        for run in runs:
            db.session.refresh(run)
        job_id = (returns or {}).get("job_id")
        if job_id is not None:
            response, status_code = request_accepted_for_processing(job_id)
        else:
            response, status_code = {"status": "ACCEPTED", "job": None}, 202
        n_waiting = sum(run.dispatch_state == "waiting" for run in runs)
        n_started = len(runs) - n_waiting
        response["message"] = (
            f"Started {pluralize('run', n_started, include_count=True)}"
            + (
                f", and {pluralize('run', n_waiting, include_count=True)} {'waits' if n_waiting == 1 else 'wait'}"
                f" for {'it' if n_started == 1 else 'them'}."
                if n_waiting
                else "."
            )
        )
        if returns is not None and job_id is None and returns.get("message"):
            response["message"] = f"{returns['message']} {response['message']}"
        response["n-jobs"] = sum(len(run.job_intents) for run in runs)
        response["runs"] = [
            {
                "automation": run.automation_id,
                "run": run.id,
                "dispatch-state": run.dispatch_state,
            }
            for run in runs
        ]
        response["excluded"] = [
            {"automation": step.id, "reason": reason} for step, reason in excluded
        ]
        return response, status_code

    @route("/<id>/jobs", methods=["GET"])
    @use_kwargs(
        {"asset": AssetIdField(data_key="id")},
        location="path",
    )
    @use_kwargs(AssetJobsQuerySchema, location="query")
    @permission_required_for_context("read", ctx_arg_name="asset")
    @as_json
    def get_jobs(
        self,
        id: int,
        asset: GenericAsset,
        include_child_assets: bool = True,
        page: int | None = None,
        per_page: int = 10,
        sort_by: str = "enqueued_at",
        sort_dir: str = "desc",
        queue: str | None = None,
    ):
        """
        .. :quickref: Assets; Get all background jobs related to an asset.
        ---
        get:
          summary: Get all background jobs related to an asset.
          description: |
            The response will be a list of jobs. Pass `page` and optionally `per-page` (default 10) to paginate the list, newest first. Use `sort-by=enqueued_at` or `sort-by=queue` with `sort-dir=asc` or `sort-dir=desc` to order paginated results. Paginated responses also contain `num-records` and `filtered-records`. Without `page`, the existing complete list and response format are preserved.
            Note that jobs in Redis have a limited TTL, so not all past jobs will be listed.

            By default, the jobs of the assets below it are included as well, at any depth, so that a site asset reports everything that happened below it.
            Pass `include-child-assets=false` to list only the jobs of the asset itself and of its own sensors.
            Only the assets below it which you may read are included.
            Each job names the asset it happened on, in `asset_id` and `asset_name`.
            Each job also says in `can_rerun` whether you may re-run it now with [POST /api/v3_0/jobs/<uuid>/rerun](#/Jobs/post_api_v3_0_jobs__uuid__rerun), which requires it to have failed.

            Pass `queue` to only list the jobs of one queue: `forecasting`, `scheduling`, `reporting` or `ingestion`.
            The `ingestion` queue holds sensor data uploads and, by default, the jobs of automations defined by plugins.
            On a paginated response, `num-records` still counts all jobs, and `filtered-records` counts the jobs of that queue.
          security:
            - ApiKeyAuth: []
          parameters:
            - in: path
              name: id
              required: true
              description: ID of the asset to get the jobs for.
              schema:
                type: integer
            - in: query
              name: include-child-assets
              required: false
              description: Whether to also list the jobs of the assets below it, at any depth (default true).
              schema:
                type: boolean
            - in: query
              name: page
              required: false
              description: One-based page number. Omit to return all jobs.
              schema:
                type: integer
                minimum: 1
            - in: query
              name: per-page
              required: false
              description: Jobs per page when page is provided (default 10).
              schema:
                type: integer
                minimum: 1
            - in: query
              name: sort-by
              required: false
              description: Sort paginated jobs by enqueue time or queue (default enqueued_at).
              schema:
                type: string
                enum: [enqueued_at, queue]
            - in: query
              name: sort-dir
              required: false
              description: Sort direction for paginated jobs (default desc).
              schema:
                type: string
                enum: [asc, desc]
            - in: query
              name: queue
              required: false
              description: Only list the jobs of this queue (default all queues).
              schema:
                type: string
                enum: [forecasting, scheduling, reporting]
          responses:
            200:
              description: PROCESSED
              content:
                application/json:
                  examples:
                    jobs:
                      summary: List of jobs
                      value:
                        jobs:
                          - job_id: 1
                            queue: scheduling
                            asset_or_sensor_type: asset
                            asset_id: 1
                            asset_name: my battery
                            entity: "asset: my battery (Id: 1)"
                            status: finished
                            err: null
                            enqueued_at: "2023-10-01T00:00:00"
                            created_via: API
                            metadata_hash: abc123
                            can_rerun: false
                        redis-connection-err: null
            400:
              description: INVALID_REQUEST, REQUIRED_INFO_MISSING, UNEXPECTED_PARAMS
            401:
              description: UNAUTHORIZED
            403:
              description: INVALID_SENDER
            422:
              description: UNPROCESSABLE_ENTITY
          tags:
            - Assets
        """
        redis_connection_err = None
        all_jobs_data = list()
        try:
            jobs_data = build_asset_jobs_data(
                asset,
                include_child_assets=include_child_assets,
                page=page,
                per_page=per_page,
                sort_by=sort_by,
                sort_dir=sort_dir,
                queue=queue,
            )
        except NoRedisConfigured as e:
            redis_connection_err = e.args[0]
        else:
            if page is None:
                all_jobs_data = jobs_data
            else:
                all_jobs_data, total_jobs, filtered_jobs = jobs_data

        response = {
            "jobs": all_jobs_data,
            "redis-connection-err": redis_connection_err,
        }
        if page is not None:
            if redis_connection_err is None:
                response["num-records"] = total_jobs
                response["filtered-records"] = filtered_jobs
            else:
                response["num-records"] = response["filtered-records"] = 0
        return response, 200

    @route("/<id>/reports/trigger", methods=["POST"])
    @limit_triggers()
    @use_kwargs({"asset": AssetIdField(data_key="id")}, location="path")
    @permission_required_for_context("trigger-reports", ctx_arg_name="asset")
    @as_json
    def trigger_report(self, id: int, asset: GenericAsset):
        """
        .. :quickref: Assets; Trigger a one-off reporting job for this asset.
        ---
        post:
          summary: Trigger a one-off reporting job for this asset.
          description: |
            Queue a one-off report for a worker processing the `reporting` queue.
            The caller must be able to read every input/configuration sensor and
            record data on every output sensor. Each output must belong to the
            asset in the URL or one of its descendants.
          security:
            - ApiKeyAuth: []
          parameters:
            - in: path
              name: id
              required: true
              $ref: '#/components/parameters/AssetIdPath'
          requestBody:
            content:
              application/json:
                schema: ReportTriggerSchema
          responses:
            202:
              description: ACCEPTED
              content:
                application/json:
                  schema:
                    type: object
                    required:
                      - status
                      - message
                      - job
                      - job-url
                    properties:
                      status:
                        type: string
                        enum:
                          - ACCEPTED
                      message:
                        type: string
                      job:
                        type: string
                        description: UUID of the queued reporting job.
                      job-url:
                        type: string
                        format: uri
                        description: URL to query the generic job status API.
                  example:
                    status: ACCEPTED
                    message: Request has been accepted for processing.
                    job: 364bfd06-c1fa-430b-8d25-8f5a547651fb
                    job-url: /api/v3_0/jobs/364bfd06-c1fa-430b-8d25-8f5a547651fb
            400:
              description: INVALID_REQUEST, REQUIRED_INFO_MISSING, UNEXPECTED_PARAMS
            401:
              description: UNAUTHORIZED
            403:
              description: INVALID_SENDER
            422:
              description: UNPROCESSABLE_ENTITY
          tags:
            - Assets
        """
        body = request.get_json(silent=True)
        if not body:
            return unprocessable_entity("No JSON data provided.")
        try:
            report_data = ReportTriggerSchema().load(body)
        except ValidationError as exc:
            return unprocessable_entity(exc.messages)

        try:
            reporter = get_data_generator(
                source=None,  # pre-defined app.data_generators
                model=report_data["reporter"],
                config=report_data["config"],
                save_config=True,
                data_generator_type=Reporter,
            )
        except ValidationError as exc:
            db.session.rollback()
            return unprocessable_entity({"config": exc.messages})
        if reporter is None:
            db.session.rollback()
            return unprocessable_entity(
                f"Reporter class `{report_data['reporter']}` not available."
            )

        parameters = report_data["parameters"]
        try:
            deserialized_parameters = reporter._parameters_schema.load(parameters)
            report_sensors = resolve_data_generator_sensors(
                reporter, deserialized_parameters
            )
            check_sensor_access(
                report_sensors["input_sensors"], report_sensors["output_sensors"]
            )
            for output_sensor in report_sensors["output_sensors"]:
                if not asset_is_in_subtree(asset.id, output_sensor.generic_asset_id):
                    raise ValueError(
                        f"Report output sensor {output_sensor.id} must belong to asset"
                        f" {asset.id} or one of its descendants."
                    )
            # the worker checks the user's access again, against the sensors the report then resolves
            reporter.set_job_trigger("API", user_id=current_user.id)
            result = reporter.compute(as_job=True, parameters=parameters)
        except ValidationError as exc:
            db.session.rollback()
            return unprocessable_entity({"parameters": exc.messages})
        except ValueError as exc:
            db.session.rollback()
            return unprocessable_entity(str(exc))
        except Forbidden:
            db.session.rollback()
            raise

        return request_accepted_for_processing(result["job_id"])

    @route("/<id>/schedules/trigger", methods=["POST"])
    @limit_triggers()
    @use_args(AssetTriggerSchemaV3(), location="args_and_json", as_kwargs=True)
    # Simplification of checking for create-children access on each of the flexible sensors,
    # which assumes each of the flexible sensors belongs to the given asset.
    @permission_required_for_context("trigger-schedules", ctx_arg_name="asset")
    @permission_required_for_context(
        "read",
        ctx_arg_name="flex_model",
        ctx_loader=flex_model_loader,
        pass_ctx_to_loader=True,
    )
    @permission_required_for_context(
        "read",
        ctx_arg_name="flex_context",
        ctx_loader=flex_context_loader,
        pass_ctx_to_loader=True,
    )
    # The scheduler records results on output sensors, which takes more than read access.
    @permission_required_for_context(
        "create-children",
        ctx_arg_name="flex_model",
        ctx_loader=flex_model_output_loader,
        pass_ctx_to_loader=True,
    )
    @permission_required_for_context(
        "create-children",
        ctx_arg_name="flex_context",
        ctx_loader=flex_context_output_loader,
        pass_ctx_to_loader=True,
    )
    def trigger_schedule(
        self,
        asset: GenericAsset,
        start_of_schedule: datetime,
        duration: timedelta,
        resolution: timedelta | None = None,
        belief_time: datetime | None = None,
        flex_model: dict | None = None,
        flex_context: dict | None = None,
        sequential: bool = False,
        force_new_job_creation: bool | None = False,
        **kwargs,
    ):
        """
        .. :quickref: Schedules; Trigger scheduling job for any number of devices
        ---
        post:
          summary: Trigger scheduling job for any number of devices
          description: |
            Trigger FlexMeasures to create a schedule for this asset.
            The flex-model needs to reference the power sensors of flexible devices, which must belong to the given asset,
            either directly or indirectly, by being assigned to one of the asset's (grand)children.

            In this request, you can describe:

            - the schedule's main features (when does it start, what unit should it report, prior to what time can we assume knowledge)
            - the flexibility models for the asset's relevant sensors (state and constraint variables, e.g. current state of charge of a battery, or connection capacity)
            - the flexibility context which the asset operates in (other sensors under the same EMS which are relevant, e.g. prices)

            For details on flexibility model and context, [see describing_flexibility](https://flexmeasures.readthedocs.io/stable/features/scheduling.html#describing-flexibility).
            Below, we'll also list some examples.
            The schemas we use in this endpoint documentation do not describe the full flexibility model and context (as the docs do), as these are very flexible (e.g. fixed values or sensors). The examples below illustrate how to describe a flexibility model and context.

            > **Note:** This endpoint supports scheduling an EMS with multiple flexible devices at once.
            > It can do so jointly (the default) or sequentially
            > (considering previously scheduled sensors as inflexible).
            > To use sequential scheduling, use ``sequential=true`` in the JSON body.

            If a device in the flex-model reacts (``react=true``), FlexMeasures first refreshes the near term of the forecasts of the inflexible devices in the flex-context,
            fading the level measured over the last minutes into the forecast on record (a nowcast),
            so that the schedule and its reaction rules start from the latest measurements.
            This takes place only on sensors of assets in the scheduled asset's tree (the asset, its ancestors and its descendants) that belong to the same organisation,
            and the response lists, under `forecast-refresh`, which sensors are nowcast, or why not.
            The result of the scheduling job reports per sensor, under `forecast-refresh`, whether a nowcast was recorded, or why not.
            [See refreshing forecasts before reacting](https://flexmeasures.readthedocs.io/stable/features/scheduling.html#scheduling-refresh-forecasts).

            The length of the schedule can be set explicitly through the 'duration' field.
            Otherwise, it is set by [a config setting](https://flexmeasures.readthedocs.io/stable/configuration.html#flexmeasures-planning-horizon), which defaults to 48 hours.
            If the flex-model contains targets that lie beyond the planning horizon, the length of the schedule is extended to accommodate them.
            Finally, the schedule length is limited by [a config setting](https://flexmeasures.readthedocs.io/stable/configuration.html#flexmeasures-max-planning-horizon), which defaults to 2520 steps of each sensor's resolution.
            Targets that exceed the max planning horizon are not accepted.

            The 'resolution' field governs how often setpoints are allowed to change.
            Note that the resulting schedule is still saved in the resolution of each individual sensor.

            The appropriate algorithm is chosen by FlexMeasures (based on asset type).
            It's also possible to use custom schedulers and custom flexibility models, [see plugin_customization](https://flexmeasures.readthedocs.io/stable/plugin/customisation.html#plugin-customization).

            If you have ideas for algorithms that should be part of FlexMeasures, let us know: [https://flexmeasures.io/get-in-touch/](https://flexmeasures.io/get-in-touch/)
          security:
            - ApiKeyAuth: []
          parameters:
            - in: path
              name: id
              required: true
              $ref: '#/components/parameters/AssetIdPath'

          requestBody:
              content:
                  application/json:
                    schema: AssetTriggerOpenAPISchema
                    examples:
                      storage_asset:
                        description: |
                          This message triggers a schedule for a storage asset (with power sensor 931),
                          starting at 10.00am, with the state of charge (soc) sensor being 74.
                          This also schedules a curtailable production asset (with power sensor 932),
                          whose production forecasts are recorded under sensor 760.

                          Aggregate consumption (of all devices within this EMS) should be priced by sensor 9,
                          and aggregate production should be priced by sensor 10,
                          where the aggregate power flow in the EMS is described by the sum over sensors 13, 14, 15,
                          and the two power sensors (931 and 932) of the flexible devices being optimized (referenced in the flex-model).

                          The battery consumption power capacity is limited by sensor 42 and the production capacity is constant (30 kW).
                          Finally, the site consumption capacity is limited by sensor 32.
                        value:
                          start: "2015-06-02T10:00:00+00:00"
                          flex-model:
                            - sensor: 931
                              soc-at-start: 12.1 kWh
                              state-of-charge: {sensor: 74}
                              power-capacity: 25 kW
                              consumption-capacity: {sensor: 42}
                              production-capacity: 30 kW
                              soc-minima:
                                - {start: "2015-06-02T12:00:00+00:00", end: "2015-06-02T13:00:00+00:00", value: 10 kWh}
                            - sensor: 932
                              consumption-capacity: 0 kW
                              production-capacity: {sensor: 760}
                          flex-context:
                            consumption-price: {sensor: 9}
                            production-price: {sensor: 10}
                            inflexible-consumption: [{sensor: 13}, {sensor: 14}]
                            inflexible-production: [{sensor: 15}]
                            site-power-capacity: 100 kVA
                            site-production-capacity: 80 kW
                            site-consumption-capacity: {sensor: 32}
                      heating_system:
                        description: |
                          This message triggers a schedule, starting at 10.00am, for a heating system that consists of a heat pump (with power sensor 931) and a heat buffer (with thermal state of charge sensor 74).
                          This also schedules a curtailable production asset (with power sensor 932),
                          whose production forecasts are recorded under sensor 760.

                          Aggregate consumption (of all devices within this EMS) should be priced by sensor 9,
                          and aggregate production should be priced by sensor 10,
                          where the aggregate power flow in the EMS is described by the sum over sensors 13, 14, 15,
                          and the two power sensors (931 and 932) of the flexible devices being optimized (referenced in the flex-model).

                          The heat pump's consumption power capacity is limited by sensor 42, and it cannot produce electricity (only heat).
                          It turns power to heat with a Coefficient of Performance (COP) of 4.
                          The heat buffer has a constant heat demand of 5 kW thermal, and a storage efficiency of 99.7%.
                          Finally, the site consumption capacity is limited by sensor 32.
                        value:
                          start: "2015-06-02T10:00:00+00:00"
                          flex-model:
                            - sensor: 931
                              soc-at-start: 12.1 kWh
                              state-of-charge: {sensor: 74}
                              power-capacity: 25 kW
                              consumption-capacity: {sensor: 42}
                              production-capacity: 0 kW
                              soc-usage:
                                - "5 kW"
                              charging-efficiency: "4"  # COP
                              storage-efficiency: 99.7%
                            - sensor: 932
                              consumption-capacity: 0 kW
                              production-capacity: {sensor: 760}
                          flex-context:
                            consumption-price: {sensor: 9}
                            production-price: {sensor: 10}
                            inflexible-consumption: [{sensor: 13}, {sensor: 14}]
                            inflexible-production: [{sensor: 15}]
                            site-power-capacity: 100 kVA
                            site-production-capacity: 80 kW
                            site-consumption-capacity: {sensor: 32}

          responses:
              202:
                description: ACCEPTED (Scheduling job queued for processing)
                content:
                  application/json:
                    schema:
                      type: object
                    examples:
                      successful_response:
                        description: |
                          This message indicates that the scheduling request has been accepted for processing (202 Accepted).
                          A scheduling job has been created with some Universally Unique Identifier (UUID),
                          which will be picked up by a worker.
                          The given UUID is returned in the canonical `job` field.
                          The given UUID may be used to obtain the resulting schedule for each flexible device via [/sensors/schedules/](#/Sensors/get_api_v3_0_sensors__id__schedules__uuid_).
                        value:
                          status: ACCEPTED
                          job: "364bfd06-c1fa-430b-8d25-8f5a547651fb"
                          schedule: "364bfd06-c1fa-430b-8d25-8f5a547651fb"
                          job-url: "/api/v3_0/jobs/364bfd06-c1fa-430b-8d25-8f5a547651fb"
                          message: "Request has been accepted for processing."
              400:
                description: INVALID_DATA
              401:
                description: UNAUTHORIZED
              403:
                description: INVALID_SENDER
              405:
                description: INVALID_METHOD
              422:
                description: UNPROCESSABLE_ENTITY

          tags:
              - Assets
        """
        end_of_schedule = start_of_schedule + duration

        scheduler_kwargs = dict(
            start=start_of_schedule,
            end=end_of_schedule,
            belief_time=belief_time,  # server time if no prior time was sent
            flex_model=flex_model,
            flex_context=flex_context,
        )
        if resolution is not None:
            scheduler_kwargs["resolution"] = resolution
        if sequential:
            f = create_sequential_scheduling_job
        else:
            f = create_simultaneous_scheduling_job
        try:
            nowcast_references, forecast_refresh = plan_nowcasts(
                asset, find_scheduler_class(asset), scheduler_kwargs
            )
            if nowcast_references:
                nowcast_job = queue_nowcast_job(
                    asset,
                    nowcast_references,
                    start=start_of_schedule,
                    prior=belief_time,
                )
                for entry in forecast_refresh:
                    if entry["status"] == "pending":
                        entry["job"] = nowcast_job.id
                # For a sequential schedule, this is the first device's job, so the nowcasts are made once.
                scheduler_kwargs["depends_on"] = dependency_on_nowcast_job(nowcast_job)
                # The same request made earlier may have been answered from the cache, but not with the latest measurements.
                force_new_job_creation = True
            job = f(
                asset=asset,
                enqueue=True,
                force_new_job_creation=force_new_job_creation,
                trigger={"origin": "API"},
                **scheduler_kwargs,
            )
        except ValidationError as err:
            return unprocessable_entity(err.messages)
        except ValueError as err:
            return unprocessable_entity(str(err))

        # Keep legacy `schedule` key for backward compatibility; prefer `job`.
        response, status_code = request_accepted_for_processing(
            job.id,
            legacy_key="schedule",
            status_code=200 if use_legacy_job_responses(asset) else 202,
        )
        if forecast_refresh:
            response[FORECAST_REFRESH_KEY] = forecast_refresh
        return response, status_code

    @route("/<id>/kpis", methods=["GET"])
    @use_kwargs(
        {
            "asset": AssetIdField(
                data_key="id", status_if_not_found=HTTPStatus.NOT_FOUND
            )
        },
        location="path",
    )
    @use_kwargs(
        {
            "start": AwareDateTimeField(required=True),
            "end": AwareDateTimeField(required=True),
        },
        location="query",
    )
    def get_kpis(self, id: int, asset: GenericAsset, start, end):
        """
        .. :quickref: Assets; Get daily KPIs for an asset.
        ---
        get:
          summary: Get daily KPIs for an asset.
          description: |
            Gets statistics for sensors for the given time range.
            The asset attribute `sensors_to_show_as_kpis` determines which sensors are considered.
            Read more [here](https://flexmeasures.readthedocs.io/latest/views/asset-data.html#showing-daily-kpis).

            The sensors are expected to have a daily resolution, suitable for KPIs.
            Each sensor has a preferred function to downsample the daily values to the KPI value.

            This endpoint returns a list of KPIs for the asset. The `has_missing_kpi_days`
            field indicates whether a daily KPI has no usable result for one or more calendar
            days in the requested range.
          security:
            - ApiKeyAuth: []
          parameters:
            - in: path
              name: id
              required: true
              schema:
                type: integer
            - in: query
              name: start
              schema:
                type: string
                format: date-time
              description: Start time for KPI calculation
              example: "2015-06-02T00:00:00+00:00"
            - in: query
              name: end
              schema:
                type: string
                format: date-time
              description: End time for KPI calculation
              example: "2015-06-09T00:00:00+00:00"
          responses:
            200:
              description: PROCESSED
              content:
                application/json:
                  examples:
                    kpi_response:
                      summary: KPI response
                      value:
                        has_missing_kpi_days: false
                        data:
                          - sensor: 145046
                            title: My KPI
                            unit: MW
                            downsample_value: 0
                            downsample_function: sum
                          - sensor: 141053
                            title: Raw PowerKPI
                            unit: kW
                            downsample_value: 816.67
                            downsample_function: sum
            400:
              description: INVALID_DATA
            401:
              description: UNAUTHORIZED
            403:
              description: INVALID_SENDER
            405:
              description: INVALID_METHOD
          tags:
            - Assets
        """
        check_access(asset, "read")
        asset_kpis = asset.sensors_to_show_as_kpis
        kpis = []
        expected_kpi_days = max(0, (end.date() - start.date()).days)
        has_missing_kpi_days = False
        for kpi in asset_kpis if isinstance(asset_kpis, list) else []:
            # The JSONB configuration stores sensor IDs; skip malformed saved entries.
            if (
                not isinstance(kpi, dict)
                or type(kpi.get("sensor")) is not int
                or not isinstance(kpi.get("title"), str)
                or kpi.get("function") not in (None, "sum", "min", "max", "mean")
            ):
                continue
            sensor = db.session.get(Sensor, kpi["sensor"])
            if sensor is None:
                # A deleted sensor must not break the other KPIs.
                continue
            try:
                check_access(sensor, "read")
            except (Forbidden, Unauthorized):
                # Access can change after a KPI is saved; hide this sensor's data.
                continue
            # One value per event, which is what a KPI reduces.
            # Aggregating belief rows instead would count a revision on top of the belief it revised,
            # and would count each source separately when several report the same event,
            # so that a total came out higher than anything anyone reported.
            # Where several do report an event, the value is the one from the latest source version,
            # and from the most recent belief within that.
            beliefs = sensor.search_beliefs(
                event_starts_after=start,
                event_ends_before=end,
                most_recent_beliefs_only=True,
                one_deterministic_belief_per_event=True,
            )
            # Count each event once, under the window it starts in.
            # The search also returns events that merely overlap the window, which the chart draws,
            # but a total that included them would count one event under two adjacent selections.
            event_starts = beliefs.index.get_level_values("event_start")
            beliefs = beliefs[(event_starts >= start) & (event_starts < end)]
            values = beliefs["event_value"]
            if (
                sensor.event_resolution == timedelta(days=1)
                and len(values) < expected_kpi_days
            ):
                has_missing_kpi_days = True

            downsample_function, downsample_value = get_downsample_function_and_value(
                kpi, sensor, values
            )
            kpi_dict = {
                "title": kpi["title"],
                "unit": sensor.unit,
                "sensor": sensor.id,
                "downsample_value": round(float(downsample_value), 2),
                "downsample_function": downsample_function,
            }
            kpis.append(kpi_dict)
        return dict(data=kpis, has_missing_kpi_days=has_missing_kpi_days), 200

    @route("/<id>/annotations", methods=["POST"])
    @use_kwargs({"asset": AssetIdField(data_key="id")}, location="path")
    @use_args(annotation_schema)
    @permission_required_for_context("annotate", ctx_arg_name="asset")
    def post_annotation(self, annotation: Annotation, id: int, asset: GenericAsset):
        """.. :quickref: Assets; Add an annotation to an asset.
        ---
        post:
          summary: Creates a new asset annotation.
          description: |
            This endpoint creates a new :ref:`annotation <annotations>` on an asset.

            Posting an annotation that already exists (same content, start, prior, type and source) returns it with status 200.
            With a prior, a different end changes the end of the existing annotation, if this server allows overwriting data (FLEXMEASURES_ALLOW_DATA_OVERWRITE).
            Otherwise, the request is refused with status 409.
            Without a prior, a different end creates a separate annotation.
            An annotation is one event, shared by every organisation, asset and sensor it is linked to, so its new end shows on all of them.
            Changing its end therefore needs permission to annotate each of them; otherwise, the request is refused with status 403 and nothing changes.
            To keep separate events apart, give them a distinct content, for example by including the asset name.

          security:
            - ApiKeyAuth: []
          parameters:
            - name: id
              in: path
              description: The ID of the asset to register the annotation on.
              required: true
              schema:
                type: integer
          requestBody:
            content:
              application/json:
                schema: AnnotationSchema
          responses:
            200:
              description: OK
            201:
              description: PROCESSED
            400:
              description: INVALID_REQUEST
            401:
              description: UNAUTHORIZED
            403:
              description: INVALID_SENDER
            409:
              description: CONFLICT
            422:
              description: UNPROCESSABLE_ENTITY
          tags:
            - Assets
            - Annotations
        """

        # Use get_or_create to handle duplicates gracefully
        annotation, is_new = get_or_create_annotation(annotation)
        if not is_new:
            refusal = refuse_annotation_end_change(annotation, annotated=asset)
            if refusal is not None:
                db.session.rollback()
                return refusal

        # Link annotation to asset
        if annotation not in asset.annotations:
            asset.annotations.append(annotation)

        db.session.commit()

        # Return appropriate status code
        status_code = 201 if is_new else 200
        return annotation_schema.dump(annotation), status_code

    @route("/<id>/copy", methods=["POST"])
    @use_kwargs(
        {
            "asset": AssetIdField(
                data_key="id", status_if_not_found=HTTPStatus.NOT_FOUND
            )
        },
        location="path",
    )
    @use_kwargs(CopyAssetSchema, location="query")
    @as_json
    @permission_required_for_context("read", ctx_arg_name="asset")
    def copy_assets(
        self,
        id,
        asset: GenericAsset,
        account: Account | None = None,
        parent_asset: GenericAsset | None = None,
    ):
        """
        .. :quickref: Assets; Copy an asset to a target account and/or parent.
        ---
        post:
          summary: Copy an asset to a target account and/or parent.
          description: |
            This endpoint creates a copy of an existing asset.

            The asset copy will also have copies of child assets, including sensors and flex-configuration.
            No beliefs will be copied.

            Automations on the copied assets are copied too, but start out inactive and with no run history,
            so they can be inspected and tested before they are switched on.
            An automation that cannot be copied safely is skipped, and listed under `skipped-automations` with the reason;
            the asset, its sensors and the other automations are still copied.

            The new asset can optionally be placed under a `target` account and/or `parent` asset.

            Resolution rules:

            - If both `target` and `account` are omitted, the copy remains in the same account and keeps the same parent as the original.
            - If `account` is provided and `parent` is omitted, parent defaults to `null`.
            - If `parent` is provided and `account` is omitted, account is derived from that parent.
            - If both are provided, it is possible to assign the copied asset to a different account than the parent.

          security:
            - ApiKeyAuth: []
          parameters:
            - in: path
              name: id
              description: ID of the asset to copy.
              required: true
              schema:
                type: integer
            - in: query
              schema: CopyAssetSchema
          responses:
            201:
              description: CREATED
              content:
                application/json:
                  example:
                    message: Successfully copied asset 10 to account 2. 1 automation(s) could not be copied.
                    asset: 99
                    skipped-automations:
                      - id: 7
                        name: Day-ahead PV forecasts
                        asset: 10
                        reason: It references sensor 42, which lies outside the copied assets and which the destination organisation cannot read.
            400:
              description: INVALID_REQUEST
            401:
              description: UNAUTHORIZED
            403:
              description: INVALID_SENDER
            404:
              description: NOT_FOUND
            422:
              description: UNPROCESSABLE_ENTITY
          tags:
            - Assets
        """
        _check_copy_target_access(asset, account, parent_asset)

        try:
            asset_copy = copy_asset(
                asset,
                account=account,
                parent_asset=parent_asset,
                # The copied automations run as the user who copied them,
                # so their access is checked again before each run.
                execution_user_id=current_user.id,
            )
        except ValueError as err:
            return unprocessable_entity(str(err))
        new_asset = asset_copy.asset

        account_given = "account" in request.args
        parent_given = "parent" in request.args

        if not parent_given and not account_given:
            message = f"Successfully copied asset {asset.id}."
        elif parent_given and not account_given:
            message = (
                f"Successfully copied asset {asset.id} "
                f"to parent asset {new_asset.parent_asset_id}."
            )
        elif not parent_given and account_given:
            message = (
                f"Successfully copied asset {asset.id} "
                f"to account {new_asset.account_id}."
            )
        else:
            message = (
                f"Successfully copied asset {asset.id} "
                f"to account {new_asset.account_id} "
                f"under parent {new_asset.parent_asset_id}."
            )

        if asset_copy.skipped_automations:
            message += f" {len(asset_copy.skipped_automations)} automation(s) could not be copied."

        return {
            "message": message,
            "asset": new_asset.id,
            "skipped-automations": [
                skipped.to_dict() for skipped in asset_copy.skipped_automations
            ],
        }, 201
