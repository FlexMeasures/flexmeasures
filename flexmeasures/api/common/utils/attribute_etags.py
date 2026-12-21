"""
ETags of an asset or sensor, so that a client can update it without overwriting what another client changed meanwhile.

GET on an asset or sensor sends an ETag, which changes when anything that GET returns changes.
A client that sends that ETag back in an If-Match header on PATCH gets a 412 if the asset or sensor changed since it read it,
and can then read it again and retry.
Without If-Match, PATCH works as it did.

With the query parameter ``namespace`` (e.g. ``?namespace=s2``), GET and PATCH work on one namespace of the attributes (a top-level key) instead,
with an ETag of that namespace's contents, so that clients that each keep to their own namespace do not get in each other's way.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Callable

from flask import Response, request
from flask_json import json_response
from marshmallow import ValidationError
from werkzeug.http import quote_etag, unquote_etag

from flexmeasures.api.common.responses import (
    ResponseTuple,
    precondition_failed,
    unprocessable_entity,
)
from flexmeasures.data import db


def json_etag(content: Any) -> str:
    """Return a strong ETag (quoted) of this JSON content, the same for equal content in any key order."""
    canonical = json.dumps(
        content if content is not None else {},
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return quote_etag(hashlib.sha256(canonical.encode()).hexdigest()[:32])


def etag_header(content: Any) -> dict[str, str]:
    """Return the ETag header for a response with this JSON content."""
    return {"ETag": json_etag(content)}


def if_match_is_stale(current_etag: str) -> bool:
    """Tell whether the request's If-Match header names another ETag than the current one.

    False if the request has no If-Match header, or if it matches (or is "*"), also in its weak form (W/"...").
    """
    if_match = request.if_match
    if not if_match:
        return False
    # Compare weakly: a proxy that compresses the response (nginx's gzip, for one) sends our ETag on as W/"...",
    # and clients send that back. The ETag stands for the JSON content, not the response's bytes, so its weak form names the same content.
    return not if_match.contains_weak(unquote_etag(current_etag)[0])  # "*" matches


def check_if_match(
    entity, entity_name: str, dump: Callable[[], Any]
) -> ResponseTuple | None:
    """Check the request's If-Match header against the ETag of the entity, as GET returns it.

    Returns None if the request has no If-Match header, or if it matches (or is "*"), also in its weak form (W/"...").
    Returns a 412 response if the entity changed since the client read it.
    Before comparing, the entity's row is locked until the transaction ends,
    so that two requests sending the same ETag cannot both pass.

    :param entity:      The asset or sensor.
    :param entity_name: "asset" or "sensor", for the message.
    :param dump:        Returns what GET returns for the entity, of which the ETag is made.
    """
    if not request.if_match:
        return None
    db.session.refresh(entity, with_for_update=True)
    current = json_etag(dump())
    if not if_match_is_stale(current):
        return None
    return precondition_failed(
        f"The {entity_name} changed since you read it (its ETag is now {current}). "
        "Read it again, apply your change and retry with the new ETag in If-Match."
    )


def requested_namespace() -> tuple[str | None, ResponseTuple | None]:
    """Return the request's ``namespace`` query parameter (None without it), or a 422 response if it is empty.

    The 422 names the parameter under ``query``, as a query parameter that fails validation is reported elsewhere in the API.
    """
    namespace = request.args.get("namespace")
    if namespace is not None and not namespace.strip():
        return None, (
            dict(
                result="Rejected",
                status="UNPROCESSABLE_ENTITY",
                message=dict(
                    query=dict(
                        namespace=[
                            "Must name a top-level key of the attributes, such as s2."
                        ]
                    )
                ),
            ),
            422,
        )
    return namespace, None


def namespace_response(attributes: dict | None, namespace: str) -> Response:
    """Return the contents of one namespace of these attributes, with their ETag.

    A namespace that does not exist (yet) has the contents {}, so a client can create it with If-Match.
    """
    contents = (attributes or {}).get(namespace, {})
    return json_response(
        data_=contents, add_status_=False, headers_=etag_header(contents)
    )


def patch_namespace(
    entity,
    entity_name: str,
    namespace: str,
    apply: Callable[[dict], None],
) -> Response | ResponseTuple:
    """Replace the contents of one namespace of the entity's attributes with the request's JSON body, leaving the rest untouched.

    The entity's row is locked first, so that reading the attributes, checking If-Match and writing them is one step,
    and concurrent requests to other namespaces do not undo each other's change.
    If-Match is checked (weakly) against the ETag of the namespace's contents, so a change to another namespace does not make it stale.

    :param entity:      The asset or sensor.
    :param entity_name: "asset" or "sensor", for the messages.
    :param namespace:   The top-level key of the attributes to replace.
    :param apply:       Validates the new attributes (raising a ValidationError if they are not valid), audits them and sets them on the entity.
    :returns:           The namespace's new contents with their ETag, or a 412 or 422 response.
    """
    contents = request.get_json(silent=True)
    if contents is None:
        return unprocessable_entity(
            "No JSON data provided: send the namespace's new contents."
        )
    db.session.refresh(entity, with_for_update=True)
    attributes = dict(entity.attributes or {})
    current = json_etag(attributes.get(namespace, {}))
    if if_match_is_stale(current):
        db.session.rollback()
        return precondition_failed(
            f"The {entity_name}'s attributes.{namespace} changed since you read them (their ETag is now {current}). "
            "Read them again, apply your change and retry with the new ETag in If-Match."
        )
    try:
        apply({**attributes, namespace: contents})
    except ValidationError as e:
        db.session.rollback()
        return unprocessable_entity(e.messages)
    db.session.commit()
    return namespace_response(entity.attributes, namespace)
