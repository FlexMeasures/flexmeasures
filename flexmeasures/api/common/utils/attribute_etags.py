"""
ETags of an asset or sensor, so that a client can update it without overwriting what another client changed meanwhile.

GET on an asset or sensor sends an ETag, which changes when anything that GET returns changes.
A client that sends that ETag back in an If-Match header on PATCH gets a 412 if the asset or sensor changed since it read it,
and can then read it again and retry.
Without If-Match, PATCH works as it did.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Callable

from flask import request
from werkzeug.http import quote_etag, unquote_etag

from flexmeasures.api.common.responses import ResponseTuple, precondition_failed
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
