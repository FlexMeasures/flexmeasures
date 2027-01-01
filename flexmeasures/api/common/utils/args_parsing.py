from flask import jsonify
from flask import current_app
from flask import Request
from flask_json import JsonError
from webargs import ValidationError
from webargs.flaskparser import parser
from webargs.multidictproxy import MultiDictProxy
from werkzeug.datastructures import MultiDict
from werkzeug.exceptions import RequestEntityTooLarge

from flexmeasures.api.common.responses import request_too_large
from flexmeasures.data.schemas.utils import FMValidationError

"""
Utils for argument parsing (we use webargs),
including error handling.
"""


@parser.error_handler
def handle_error(error, req, schema, *, error_status_code, error_headers):
    """Replacing webargs's error parser, so we can throw custom Exceptions."""
    if isinstance(error, ValidationError):
        messages = error.messages

        # Flatten custom location wrapper
        if isinstance(messages, dict) and "args_and_json" in messages:
            messages = messages["args_and_json"]
        # Report errors in the JSON body under "json", whether or not the location loader also allows a namespace
        if isinstance(messages, dict) and "json_unless_namespace" in messages:
            messages = {"json": messages["json_unless_namespace"]}

        raise FMValidationError(message=messages)

    raise error


def validation_error_handler(error: FMValidationError):
    """Handles errors during parsing.
    Aborts the current HTTP request and responds with a 422 error.
    FMValidationError attributes "result" and "status" are packaged in the response.
    """
    status_code = 422
    response_data = dict(message=error.messages)
    if hasattr(error, "result"):
        response_data["result"] = error.result
    if hasattr(error, "status"):
        response_data["status"] = error.status
    response = jsonify(response_data)
    response.status_code = status_code
    return response


def request_entity_too_large_handler(error: RequestEntityTooLarge):
    response_data, status_code = request_too_large(error.description)
    response = jsonify(response_data)
    response.status_code = status_code
    return response


def _enforce_request_size_limit(request: Request, config_key: str):
    max_size = current_app.config.get(config_key)
    if max_size is None:
        return
    max_size = int(max_size)
    if request.content_length is None:
        # A body without a Content-Length header (chunked transfer encoding) is measured by reading it,
        # but never more than one byte past the limit.
        body = getattr(request, "_cached_data", None)
        if body is None:
            # A read may return less than asked for, so read until the stream ends or the limit is passed.
            # (If MAX_CONTENT_LENGTH is the same limit, the stream itself raises RequestEntityTooLarge once it is passed.)
            body = b""
            while len(body) <= max_size:
                chunk = request.stream.read(max_size + 1 - len(body))
                if not chunk:
                    break
                body += chunk
            # Keep what was read for parsing the body later on (Werkzeug's get_data reads this cache).
            request._cached_data = body
        elif len(body) >= max_size:
            # Read before, possibly cut off at MAX_CONTENT_LENGTH: anything left on the stream means it was too large.
            # (A stream limited by MAX_CONTENT_LENGTH raises RequestEntityTooLarge itself here.)
            body += request.stream.read(1)
        if len(body) > max_size:
            raise RequestEntityTooLarge(
                description=(
                    f"Request body exceeds the configured limit of {max_size} bytes."
                )
            )
        return
    if request.content_length > max_size:
        raise RequestEntityTooLarge(
            description=(
                f"Request body exceeds the configured limit of {max_size} bytes."
            )
        )


def _describe_expected_json_object(request: Request, schema, json_data) -> str:
    """Say what shape of request body to send instead of the JSON value that was sent, naming the required fields of the schema."""
    if json_data is None:
        sent = "null"
    else:
        sent = "an array" if isinstance(json_data, list) else "a single value"
    required_fields = [
        field.data_key or name
        for name, field in schema.fields.items()
        if field.required
        and not field.dump_only
        and name != "sensor"
        and (field.data_key or name) not in request.view_args
    ]
    message = f"Send the request body as a JSON object, rather than {sent}"
    if required_fields:
        message += f", with the fields {', '.join(required_fields)}"
    return message + "."


def load_optional_filters(request: Request) -> dict:
    """The filters in the JSON body of a request that deletes data, where a request without a body has no filters.

    Any other body is refused rather than ignored, because ignoring filters which we cannot read would delete all data.
    The same goes for query parameters in the URL, which these endpoints do not read.

    :param request:            The incoming Flask request object.
    :returns:                  The JSON object in the body, or an empty dict if there is no body.
    :raises JsonError:         When the body is not valid JSON.
    :raises FMValidationError: When the URL has query parameters, or when the body is not sent as JSON, or is not a JSON object.
    """
    if request.args:
        raise FMValidationError(
            message="Send the filters in the JSON body, rather than in the URL. Nothing was deleted."
        )
    if not request.get_data(cache=True):
        return {}
    if not request.is_json:
        raise FMValidationError(
            message="Send the filters as JSON, with the header 'Content-Type: application/json'. Nothing was deleted."
        )
    filters = request.get_json()
    if not isinstance(filters, dict):
        raise FMValidationError(
            message="Send the filters as a JSON object, or leave out the request body to delete everything. Nothing was deleted."
        )
    return filters


@parser.location_loader("args_and_json")
def load_data(request, schema):
    """
    We allow parameters to come from URL path, GET args and POST JSON,
    as validators can be attached to any of them.
    """

    # GET args (i.e. query parameters, such as https://flexmeasures.io/?id=5)
    newdata = request.args.copy()

    # View args (i.e. path parameters, such as the `/assets/<id>` endpoint)
    path_params = request.view_args
    # Avoid clashes such as visiting https://flexmeasures.io/assets/4/?id=5 on the /assets/<id> endpoint
    for key in path_params:
        if key in newdata:
            raise FMValidationError(message=f"{key} already set in the URL path")
    newdata.update(path_params)

    if request.mimetype == "application/json" and request.method == "POST":
        json_params = request.get_json()
        if not isinstance(json_params, dict):
            raise FMValidationError(
                message=_describe_expected_json_object(request, schema, json_params)
            )
        # Avoid clashes
        for key in json_params:
            if key in newdata:
                raise FMValidationError(
                    message=f"{key} already set in the URL path or query parameters"
                )
        newdata.update(json_params)
    return MultiDictProxy(newdata, schema)


@parser.location_loader("json_unless_namespace")
def load_json_unless_namespace(request: Request, schema):
    """Load the JSON body, unless the request names a namespace of the attributes (``?namespace=s2``).

    With a namespace, the body holds that namespace's new contents, which the endpoint reads itself.
    """
    if "namespace" in request.args:
        return {}
    return parser.load_json(request, schema)


@parser.location_loader("combined_sensor_data_upload")
def combined_sensor_data_upload(request: Request, schema):
    """
    Custom webargs location loader to extract data from both path and form parameters, as well as uploaded files.
    Useful for endpoints that accept a SensorDataFileSchema.

    This loader combines variables from the request URL path (`request.view_args`) and
    uploaded file data (`request.files`) into a single MultiDict, which is then passed to
    webargs for validation and deserialization.

    It also injects the fields "belief-time-measured-instantly" and "prior" from the form data into the dict.

    Note:
        If any keys are present in both `request.view_args` and `request.files`,
        the file data will overwrite the path data for those keys.

    Parameters:
        request (Request): The incoming Flask request object.
        schema: The webargs schema used to validate and deserialize the extracted data.

    Returns:
        MultiDictProxy: A proxy object wrapping the merged data from path parameters
                        and uploaded files.
    """
    _enforce_request_size_limit(request, "FLEXMEASURES_MAX_SENSOR_DATA_INGESTION_BYTES")

    data = MultiDict(request.view_args)
    data.update(request.files)
    belief_time = request.form.get("belief-time-measured-instantly")
    data.update({"belief-time-measured-instantly": belief_time})
    prior = request.form.get("prior")
    if prior:
        data.update({"prior": prior})
    unit = request.form.get("unit")
    if unit is not None:
        data.update({"unit": unit})
    return MultiDictProxy(data, schema)


@parser.location_loader("combined_sensor_data_description")
def combined_sensor_data_description(request: Request, schema):
    """
    Custom webargs location loader for endpoints that accept a SensorDataDescriptionSchema,
    but receive the sensor ID as part of the Rest-like URL.
    It extracts path parameters and sets the sensor ID on the "sensor" field.

    The other schema descriptions are found either in the JSON body or in the URL args.

    The result is a single MultiDict, which is then passed to webargs for validation and deserialization.

    Note:
        If any keys are present in both `request.view_args` (path), `request.args` (url) and `request.json`,
        the json data will overwrite all, and the args data will overwrite path values for those keys.

    Parameters:
        request (Request): The incoming Flask request object.
        schema: The SensorDataDescriptionSchema (or subclass) used to validate and deserialize the extracted data.

    Returns:
        MultiDictProxy: A proxy object wrapping the merged data from path parameters, URL
                        and/or uploaded json.
    """
    if request.method == "POST":
        _enforce_request_size_limit(
            request, "FLEXMEASURES_MAX_SENSOR_DATA_INGESTION_BYTES"
        )

    # combine data
    data = MultiDict(request.view_args)
    data.update(request.args)  # Url (GET)
    try:
        json_data = request.json
    except JsonError:
        json_data = {}  # no JSON body
    if not isinstance(json_data, dict):
        # Merging a list or a number into the MultiDict would crash, and an empty list would leave out every field silently.
        raise FMValidationError(
            message=_describe_expected_json_object(request, schema, json_data)
        )
    json_data.pop("id", None)  # for simplicity, id should only be in the path
    data.update(json_data)  # get values from JSON (POST)

    # set sensor ID in the right place
    data["sensor"] = data["id"]
    del data["id"]

    # Fix: make sure posted values are stored as one list
    # MultiDict interprets multiple values per key as competing and accessing the field only gives the first value
    if "values" in json_data:
        data["values"] = json_data["values"]

    return MultiDictProxy(data, schema)
