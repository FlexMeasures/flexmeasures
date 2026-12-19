"""
ETags of an asset's or sensor's attributes, so that a client can update them without overwriting what another client changed meanwhile.

GET on an asset or sensor sends an ETag, which changes when its attributes change.
A client that sends that ETag back in an If-Match header on PATCH gets a 412 if the attributes changed since it read them,
and can then read them again and retry.
Without If-Match, PATCH works as it did.
"""

from __future__ import annotations

import hashlib
import json

from flask import request
from werkzeug.http import quote_etag, unquote_etag

from flexmeasures.api.common.responses import ResponseTuple, precondition_failed
from flexmeasures.data import db


def attributes_etag(attributes: dict | None) -> str:
    """Return a strong ETag (quoted) of these attributes, the same for equal attributes in any key order."""
    canonical = json.dumps(
        attributes or {}, sort_keys=True, separators=(",", ":"), default=str
    )
    return quote_etag(hashlib.sha256(canonical.encode()).hexdigest()[:32])


def etag_header(entity) -> dict[str, str]:
    """Return the ETag header of an asset or sensor, for its response."""
    return {"ETag": attributes_etag(entity.attributes)}


def check_if_match(entity, entity_name: str) -> ResponseTuple | None:
    """Check the request's If-Match header against the ETag of the entity's attributes.

    Returns None if the request has no If-Match header, or if it matches (or is "*"), also in its weak form (W/"...").
    Returns a 412 response if the attributes changed since the client read them.
    Before comparing, the entity's row is locked until the transaction ends,
    so that two requests sending the same ETag cannot both pass.
    """
    if_match = request.if_match
    if not if_match:
        return None
    db.session.refresh(entity, with_for_update=True)
    current = attributes_etag(entity.attributes)
    # Compare weakly: a proxy that compresses the response (nginx's gzip, for one) sends our ETag on as W/"...",
    # and clients send that back. The ETag stands for the attributes, not the response's bytes, so its weak form names the same attributes.
    if if_match.contains_weak(unquote_etag(current)[0]):  # also true for "*"
        return None
    return precondition_failed(
        f"The {entity_name}'s attributes changed since you read them (their ETag is now {current}). "
        "Read them again, apply your change and retry with the new ETag in If-Match."
    )
