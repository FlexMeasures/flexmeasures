"""
FlexMeasures API v3
"""

from pathlib import Path
from typing import Any, Type
import inspect
import re

from flask import Flask, Response, url_for
import json

from apispec import APISpec
from apispec_oneofschema import MarshmallowPlugin
from apispec_webframeworks.flask import FlaskPlugin
from flask_swagger_ui import get_swaggerui_blueprint
from marshmallow import Schema, fields

from packaging.version import Version

from flexmeasures import __version__ as fm_version
from flexmeasures.auth.policy import CONSULTANCY_ACCOUNT_ROLE
from flexmeasures.api.v3_0.sensors import (
    SensorAPI,
    forecasting_trigger_schema_openAPI,
)
from flexmeasures.api.v3_0.accounts import AccountAPI
from flexmeasures.api.v3_0.users import UserAPI
from flexmeasures.api.v3_0.assets import (
    AssetAPI,
    AssetTriggerSchema,
    AssetTypesAPI,
    CopyAssetSchema,
)
from flexmeasures.api.v3_0.health import HealthAPI
from flexmeasures.api.v3_0.jobs import JobAPI
from flexmeasures.api.v3_0.public import ServicesAPI
from flexmeasures.api.v3_0.deprecated import SensorEntityAddressAPI
from flexmeasures.api.v3_0.sources import SourceAPI
from flexmeasures.api.v3_0.report_templates import ReportTemplateAPI
from flexmeasures.api.v3_0.assets import (
    flex_context_schema_openAPI,
    AssetAPIQuerySchema,
)
from flexmeasures.data.schemas.annotations import AnnotationSchema
from flexmeasures.data.schemas.automations import (
    AutomationCreationSchema,
    AutomationUpdateSchema,
)
from flexmeasures.data.schemas.generic_assets import GenericAssetSchema as AssetSchema
from flexmeasures.data.schemas.reporting import ReportTriggerSchema
from flexmeasures.data.schemas.scheduling.groups import GroupMembershipSchema
from flexmeasures.data.schemas.sensors import QuantitySchema, TimeSeriesSchema
from flexmeasures.data.schemas.account import (
    AccountSchema,
    AccountCreateSchema,
    AccountPatchSchema,
)
from flexmeasures.api.v3_0.accounts import AccountAPIQuerySchema
from flexmeasures.api.v3_0.users import UserAPIQuerySchema, AuthRequestSchema
from flexmeasures.api.common.rate_limiting import (
    EXEMPT_PATH_PREFIXES,
    TRIGGER_LIMITED_VIEWS,
)
from flexmeasures.utils.doc_utils import rst_to_openapi

UI_SUPPORT_PACKAGE = "flexmeasures.api.ui"

OPENAPI_DOCSTRING_REPLACEMENTS = {
    "{{CONSULTANCY_ACCOUNT_ROLE}}": CONSULTANCY_ACCOUNT_ROLE,
}

DEFAULT_RATE_LIMIT_DESCRIPTION = (
    "TOO_MANY_REQUESTS - You called the API more often than your rate limit allows."
    " Wait for as long as the Retry-After header says, then try again."
)
TRIGGER_RATE_LIMIT_DESCRIPTION = (
    "TOO_MANY_REQUESTS - You called the API, or triggered computation, more often than your"
    " rate limits allow. Triggering endpoints share a stricter limit than the rest of the API."
    " Wait for as long as the Retry-After header says, then try again."
)


def register_at(app: Flask):
    """This can be used to register this blueprint together with other api-related things"""

    v3_0_api_prefix = "/api/v3_0"

    SensorAPI.register(app, route_prefix=v3_0_api_prefix)
    AccountAPI.register(app, route_prefix=v3_0_api_prefix)
    UserAPI.register(app, route_prefix=v3_0_api_prefix)
    AssetAPI.register(app, route_prefix=v3_0_api_prefix)
    AssetTypesAPI.register(app, route_prefix=v3_0_api_prefix)
    HealthAPI.register(app, route_prefix=v3_0_api_prefix)
    JobAPI.register(app, route_prefix=v3_0_api_prefix)
    ServicesAPI.register(app)
    SensorEntityAddressAPI.register(app, route_prefix=v3_0_api_prefix)
    SourceAPI.register(app, route_prefix=v3_0_api_prefix)
    ReportTemplateAPI.register(app, route_prefix=v3_0_api_prefix)

    register_swagger_ui(app)


def collapse_schema_to_field(
    spec: APISpec,
    schema_cls: Type[Schema],
    field_name: str,
) -> dict[str, Any]:
    """
    Replace the OpenAPI component named after `schema_cls` with the
    OpenAPI schema generated for `field_name` inside that schema.
    """
    # 1. Find the Marshmallow plugin
    try:
        ma_plugin = next(p for p in spec.plugins if isinstance(p, MarshmallowPlugin))
    except StopIteration:
        raise RuntimeError("No MarshmallowPlugin found in spec.")

    # 2. Get the field from the schema class
    field = schema_cls._declared_fields[field_name]

    # 3. Convert it to an OpenAPI schema object
    field_schema = ma_plugin.converter.field2property(field)

    # 4. Replace the component schema
    component_name = schema_cls.__name__.replace("Schema", "")
    spec.components.schemas[component_name] = field_schema

    return field_schema


def flask_rule_to_openapi_path(rule: str) -> str:
    """Turn a Flask rule like "/api/v3_0/assets/<id>/automations/<int:automation_id>" into its OpenAPI path.

    Path parameters are spelled in kebab-case, like the rest of the API, as in "/api/v3_0/assets/{id}/automations/{automation-id}".
    Flask cannot name a route variable that way, so the rule keeps the underscore, which never reaches the wire.
    """
    return re.sub(
        r"<(?:[^:<>]+:)?([^<>]+)>",
        lambda match: "{" + match.group(1).replace("_", "-") + "}",
        rule,
    )


def kebab_case_path_parameters(spec_dict: dict):
    """Spell the path parameters in the paths of the OpenAPI specs in kebab-case (see `flask_rule_to_openapi_path`)."""
    spec_dict["paths"] = {
        re.sub(
            r"{([^{}]+)}",
            lambda match: "{" + match.group(1).replace("_", "-") + "}",
            path,
        ): operations
        for path, operations in spec_dict.get("paths", {}).items()
    }


def trigger_limited_operations_of(rule, view) -> set[tuple]:
    """The (OpenAPI path, method) pairs of this rule, if its view is under the trigger limit."""
    if view.__qualname__ not in TRIGGER_LIMITED_VIEWS:
        return set()
    openapi_path = flask_rule_to_openapi_path(rule.rule)
    return {
        (openapi_path, method.lower())
        for method in rule.methods or ()
        if method not in ("HEAD", "OPTIONS")
    }


def document_rate_limits(spec_dict: dict, trigger_limited_operations: set[tuple]):
    """Document the 429 response on every endpoint the rate limiter guards.

    Rate limiting is applied by the limiter rather than by the views themselves
    (see ``flexmeasures.api.common.rate_limiting``), so no view docstring declares this
    response. We add it here, so that the published contract keeps matching what the
    limiter does, without every docstring having to remember to say so.
    """
    for path, operations in spec_dict.get("paths", {}).items():
        if not path.startswith("/api/") or path.startswith(EXEMPT_PATH_PREFIXES):
            continue
        for method, operation in operations.items():
            if method.lower() not in ("get", "post", "patch", "put", "delete"):
                continue  # e.g. a shared "parameters" list
            description = (
                TRIGGER_RATE_LIMIT_DESCRIPTION
                if (path, method.lower()) in trigger_limited_operations
                else DEFAULT_RATE_LIMIT_DESCRIPTION
            )
            operation.setdefault("responses", {}).setdefault(
                "429", {"description": description}
            )


def openapi_specs_path() -> Path:
    """
    Return where the OpenAPI specs live: the UI's static folder, from which they are served.

    This is an absolute path inside the installed package,
    so the specs land in the right place whatever the working directory is,
    also when FlexMeasures is installed non-editable (as in our Docker image).
    """
    from flexmeasures.ui import flexmeasures_ui

    return Path(flexmeasures_ui.static_folder) / "openapi-specs.json"


def create_openapi_specs(app: Flask):
    """
    Create OpenAPI specs for the API and save them to a JSON file in the static folder.
    This function should be called when generating docs (and needs extra dependencies).
    """
    # Only keep major, minor and patch: a naive dot-split mistakes a pre-release suffix
    # glued onto the patch number (e.g. "1.1.0rc2") for part of the version itself.
    parsed_version = Version(fm_version)
    version = f"{parsed_version.major}.{parsed_version.minor}.{parsed_version.micro}"
    platform_name = app.config.get("FLEXMEASURES_PLATFORM_NAME", "FlexMeasures")
    token_header_name = app.config.get("SECURITY_TOKEN_AUTHENTICATION_HEADER")

    api_intro = (
        f"Welcome to the {platform_name} API."
        "<br/>"
        'This is a platform for smart energy scheduling (a "Cloud EMS"). '
        "<br/><br/>"
        "To use the API, you need to be authenticated."
        "<br/>"
        "If you are currently logged in to the platform, you can try out all endpoints on this page right away!"
        "<br/>"
        'You can alternatively add a token via the "Authorize" button on the right. You can find an API access token on <a href="/logged-in-user">your user page</a> - or ask the host.'
    )
    if app.config.get("FLEXMEASURES_SIGNUP_PAGE", None):
        api_intro += f'<br/>No account yet? <a href="{app.config.get("FLEXMEASURES_SIGNUP_PAGE")}">Sign up here</a>.<br/>'
    api_intro += (
        "<br/>"
        f"If you write code against these API endpoints, then include an `{token_header_name}` header in your requests with the API token. "
        'If you use Python, check out the <a href="https://github.com/FlexMeasures/flexmeasures-client" target="_blank">Python client</a>.'
    )

    spec = APISpec(
        title="FlexMeasures",
        version=version,
        info=dict(
            description=api_intro,
            contact={
                "name": f"{platform_name} Support",
                "url": app.config.get("FLEXMEASURES_SUPPORT_PAGE"),
            },
            termsOfService=app.config.get("FLEXMEASURES_TOS_PAGE"),
        ),
        openapi_version=app.config["OPENAPI_VERSION"],
        externalDocs=dict(
            description=f"{platform_name} runs on the open source FlexMeasures technology. Read the docs here.",
            url="https://flexmeasures.readthedocs.io",
        ),
        plugins=[FlaskPlugin(), MarshmallowPlugin()],
    )
    api_key_scheme = {
        "type": "apiKey",
        "in": "header",
        "name": token_header_name,
    }  # TODO: should we stop making this a configurable parameter, as the client cannot read this setting? Or configure the client accordingly?
    spec.components.security_scheme("ApiKeyAuth", api_key_scheme)

    # Explicitly register OpenAPI-compatible schemas
    schemas = [
        ("FlexContextOpenAPISchema", flex_context_schema_openAPI),
        ("forecasting_trigger_schema_openAPI", forecasting_trigger_schema_openAPI),
        ("UserAPIQuerySchema", UserAPIQuerySchema),
        ("AssetAPIQuerySchema", AssetAPIQuerySchema),
        ("AssetSchema", AssetSchema),
        ("GroupMembership", GroupMembershipSchema),
        ("AnnotationSchema", AnnotationSchema),
        ("AutomationCreationSchema", AutomationCreationSchema),
        ("AutomationUpdateSchema", AutomationUpdateSchema),
        ("ReportTriggerSchema", ReportTriggerSchema),
        ("CopyAssetSchema", CopyAssetSchema),
        ("AccountSchema", AccountSchema(partial=True)),
        ("AccountCreateSchema", AccountCreateSchema()),
        ("AccountPatchSchema", AccountPatchSchema()),
        ("AccountAPIQuerySchema", AccountAPIQuerySchema),
        ("AuthRequestSchema", AuthRequestSchema),
    ]

    for name, schema in schemas:
        spec.components.schema(name, schema=schema)

    # Register ID fields used in paths
    field = AssetTriggerSchema._declared_fields["asset"]
    register_path_id_field(spec, param_name="AssetIdPath", field=field)

    last_exception = None
    trigger_limited_operations: set[tuple] = set()
    with app.test_request_context():
        documented_endpoints_counter = 0

        for rule in app.url_map.iter_rules():
            endpoint_name = rule.endpoint
            if endpoint_name not in app.view_functions:
                continue

            view_function = app.view_functions[endpoint_name]

            # Make sure rst docstring suits OpenAPI
            target = view_function
            if inspect.ismethod(view_function):
                target = view_function.__func__
            if target.__doc__:
                target.__doc__ = rst_to_openapi(target.__doc__)
                for placeholder, value in OPENAPI_DOCSTRING_REPLACEMENTS.items():
                    target.__doc__ = target.__doc__.replace(placeholder, value)

            trigger_limited_operations.update(
                trigger_limited_operations_of(rule, target)
            )

            # Document all API endpoints under /api or root /,
            # except the endpoints supporting the UI, which are not part of the official API (see flexmeasures.api.ui).
            if (
                rule.rule.startswith("/api/") or rule.rule == "/"
            ) and not view_function.__module__.startswith(UI_SUPPORT_PACKAGE):
                try:
                    spec.path(view=view_function)
                    documented_endpoints_counter += 1
                except Exception as e:
                    print(f"❌ Failed to document {rule.rule}: {e}")
                    last_exception = e

    # Collapse Quantity and TimeSeries schemas to fields
    collapse_schema_to_field(spec, QuantitySchema, "quantity")
    collapse_schema_to_field(spec, TimeSeriesSchema, "timeseries")

    # An operation mode must declare at least one of its two ranges
    # (checked by OperationModeSchema.check_ranges); express that in the
    # published contract, which apispec cannot derive from the validator.
    if "OperationMode" in spec.components.schemas:
        spec.components.schemas["OperationMode"]["anyOf"] = [
            {"required": ["consumption-range"]},
            {"required": ["production-range"]},
        ]

    output_path = openapi_specs_path()
    output_path.parent.mkdir(parents=True, exist_ok=True)

    spec_dict = spec.to_dict()
    kebab_case_path_parameters(spec_dict)
    document_rate_limits(spec_dict, trigger_limited_operations)

    with open(output_path, "w") as f:
        json.dump(spec_dict, f, indent=2)

    print(f"✅ Documented {documented_endpoints_counter} endpoints to {output_path}")
    if last_exception:
        # Reraise last exception
        raise last_exception


def register_swagger_ui(app: Flask):
    """
    Register the Swagger UI blueprint to view the OpenAPI specs.
    """
    SWAGGER_URL = "/api/v3_0/docs"  # URL for exposing Swagger UI (without trailing '/')
    API_URL = "/ui/static/openapi-specs.json"

    # Call factory function to create our blueprint
    swaggerui_blueprint = get_swaggerui_blueprint(
        SWAGGER_URL,  # Swagger UI static files will be mapped to '{SWAGGER_URL}/dist/'
        API_URL,
        config={
            "app_name": "FlexMeasures",
            "layout": "BaseLayout",
        },  # Swagger UI config overrides
    )

    swaggerui_blueprint.after_request(add_theme_to_swagger_ui)
    app.register_blueprint(swaggerui_blueprint)


def add_theme_to_swagger_ui(response: Response) -> Response:
    """Let the Swagger UI page follow the light or dark theme that the user chose in the UI.

    The page comes from the flask-swagger-ui package, whose template has no place for extra scripts,
    so they are added to the page's head.

    :param response:    The response of the Swagger UI blueprint: its page, or one of its static files.
    :returns:           The response, with the theme scripts added if it is the page.
    """
    # Static files are passed through as they are streamed, and so is the package's oauth2-redirect.html.
    if response.mimetype != "text/html" or response.direct_passthrough:
        return response
    scripts = "".join(
        f'<script src="{url_for("flexmeasures_ui.static", filename=filename)}?v={fm_version}"></script>\n'
        for filename in ("js/theme.js", "js/swagger-theme.js")
    )
    # The page's own stylesheet gives the body a light background, also in Swagger UI's dark mode.
    style = "<style>html.dark-mode body { background: inherit; }</style>\n"
    response.set_data(
        response.get_data(as_text=True).replace(
            "</head>", scripts + style + "</head>", 1
        )
    )
    return response


def register_path_id_field(
    spec: APISpec,
    param_name: str,
    field: fields.Field,
    location: str = "path",
    required: bool = True,
):
    """Register the field as an OpenAPI parameter"""
    spec.components.parameter(
        param_name,
        location=location,
        component={
            "name": field.data_key or field.name,
            "required": required,
            "description": field.metadata.get("description"),
            "schema": {"type": "integer"},
        },
    )
