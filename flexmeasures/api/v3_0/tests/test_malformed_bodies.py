"""Every API endpoint which may read a request body answers a malformed one with a client error, not with a server error (500)."""

from __future__ import annotations

from datetime import timedelta
import json

from flask import Flask, url_for
from flask_security import SQLAlchemySessionUserDatastore
import pytest
from rq.job import Job
from werkzeug.routing import Rule

from flexmeasures.api.tests.utils import get_auth_token
from flexmeasures.data.models.user import Role, User
from flexmeasures.data.services import connector_pairing
from flexmeasures.utils.job_utils import work_on_rq
from flexmeasures.utils.time_utils import server_now

CONNECTOR_TOKEN = "token-of-the-test-connector"

JSON_BODIES = {
    "null": b"null",
    "an empty list": b"[]",
    "a list": b"[1]",
    "a number": b"5",
    "a text": b'"text"',
    "an empty object": b"{}",
    "broken JSON": b'{"start": ',
    "bytes that are not text": b"\xff\xfe\x00",
}

# What to send to each endpoint, as arguments for the test client.
REQUESTS: dict[str, dict] = {
    name: dict(data=body, content_type="application/json")
    for name, body in JSON_BODIES.items()
} | {
    "no body": {},
    "an empty form": dict(data={}, content_type="multipart/form-data"),
}

# An endpoint which only gives these answers did not get to its request body: not logged in, not allowed, or no such record.
NOT_REACHED = {401, 403, 404, 405, 429}


def fail_on_purpose():
    raise ValueError("This job fails on purpose.")


def rules_with_a_body(app: Flask) -> list[tuple[str, Rule]]:
    """The method and URL rule of each API endpoint which may read a request body, except those of sunset API versions.

    The ones which delete something come last, starting with the longest URLs, so that all others still find their record.
    """
    rules = [
        (method, rule)
        for rule in app.url_map.iter_rules()
        for method in rule.methods & {"POST", "PUT", "PATCH", "DELETE"}
        if rule.rule.startswith("/api/")
        and not rule.endpoint.endswith(".implementation_gone")
    ]
    return sorted(
        rules, key=lambda r: (r[0] == "DELETE", -r[1].rule.count("/"), r[1].rule, r[0])
    )


def build_url(app: Flask, rule: Rule, ids: dict[str, int | str]) -> str:
    """Fill in the ID of a test record for each argument in the URL, by the name of the collection in front of it (such as `sensors`)."""
    url = rule.rule
    segments = url.split("/")
    for collection, segment in zip(segments, segments[1:]):
        if segment.startswith("<"):
            assert collection in ids, (
                f"This test does not know what to fill in for {segment} in {rule.rule}. "
                f"Please add a test record for '{collection}' to the `ids` in this test."
            )
            url = url.replace(
                f"{collection}/{segment}", f"{collection}/{ids[collection]}"
            )
    return url


def failed_job(app: Flask, sensor_id: int) -> Job:
    """A failed forecasting job, which can be re-run."""
    queue = app.queues["forecasting"]
    job = queue.enqueue(fail_on_purpose, meta={"sensor_id": sensor_id})
    work_on_rq(queue, max_jobs=1)
    return job


def pair_connector(db, asset, user: User):
    """Register a connector which is paired already, with the same token for all it does."""
    registration, _ = connector_pairing.create_registration("Test connector", asset)
    registration.status = "paired"
    registration.user = user
    registration.access_token_hash = connector_pairing.hash_token(CONNECTOR_TOKEN)
    registration.access_token_used_at = server_now()
    registration.pending_token_hash = registration.access_token_hash
    registration.pending_token_expires_at = server_now() + timedelta(hours=1)
    db.session.commit()


def test_malformed_bodies_are_not_server_errors(
    app, db, client, setup_api_test_data, add_automations, setup_roles_users
):
    """Send each malformed body to each endpoint, as an admin.

    The endpoints come from the app itself, so a new one is covered as soon as it exists.
    If it fails on one of these bodies, the client did something wrong, but is told that the server has a problem.
    """
    sensor = setup_api_test_data["some gas sensor"]
    automation = add_automations[0]
    user = db.session.get(User, setup_roles_users["Test Prosumer User 2"])
    ids = {
        "accounts": user.account_id,
        "assets": automation.asset_id,
        "automations": automation.id,
        "jobs": failed_job(app, sensor.id).id,
        "sensors": sensor.id,
        "users": user.id,
    }
    pair_connector(db, automation.asset, user)
    # Recording a task run takes this role, also from an admin.
    datastore = SQLAlchemySessionUserDatastore(db.session, User, Role)
    datastore.add_role_to_user(
        datastore.find_user(email="test_admin_user@seita.nl"),
        datastore.create_role(name="task-runner"),
    )
    db.session.commit()
    api_token = get_auth_token(client, "test_admin_user@seita.nl", "testtest")

    failures = []
    not_reached = []
    for method, rule in rules_with_a_body(app):
        url = build_url(app, rule, ids)
        is_connector_link = rule.rule.startswith("/api/connector-link/")
        token = f"Bearer {CONNECTOR_TOKEN}" if is_connector_link else api_token
        statuses = {}
        for name, request in REQUESTS.items():
            response = client.open(
                url, method=method, headers={"Authorization": token}, **request
            )
            statuses[name] = response.status_code
            db.session.rollback()  # a request that failed halfway should not affect the next one
        print(method, rule.rule, statuses)
        failures += [
            f"{method} {rule.rule} with {name}"
            for name, status in statuses.items()
            if status == 500
        ]
        if set(statuses.values()) <= NOT_REACHED:
            not_reached.append(f"{method} {rule.rule}: {statuses}")

    assert not failures, "These requests should get a 4xx response, not a 500."
    assert not not_reached, (
        "These endpoints refused each request before reading its body, so this test says nothing about them. "
        "Please let it log in as they expect, or add a test record for them."
    )


@pytest.mark.parametrize(
    "endpoint, request_name, message",
    [
        ("SensorAPI:post", "null", {"json": {"_schema": ["Invalid input type."]}}),
        ("SensorAPI:post", "a list", {"json": {"_schema": ["Invalid input type."]}}),
        (
            "AssetAPI:trigger_schedule",
            "null",
            [
                "Send the request body as a JSON object, rather than null, with the fields start."
            ],
        ),
        (
            "AssetAPI:trigger_schedule",
            "a list",
            [
                "Send the request body as a JSON object, rather than an array, with the fields start."
            ],
        ),
        (
            "SensorAPI:trigger_forecast",
            "null",
            {
                "combined_sensor_data_description": [
                    "Send the request body as a JSON object, rather than null."
                ]
            },
        ),
        (
            "SensorAPI:upload_data",
            "an empty form",
            {
                "combined_sensor_data_upload": {
                    "uploaded-files": [
                        "Send at least one CSV or Excel file, as multipart/form-data."
                    ]
                }
            },
        ),
    ],
)
@pytest.mark.parametrize("requesting_user", ["test_admin_user@seita.nl"], indirect=True)
def test_what_to_send_instead(
    client, setup_api_test_data, requesting_user, endpoint, request_name, message
):
    """The endpoints which used to fail on a malformed body say what is wrong with it."""
    sensor = setup_api_test_data["some temperature sensor"]
    ids = {
        "SensorAPI:post": {},
        "AssetAPI:trigger_schedule": {"id": sensor.generic_asset_id},
    }.get(endpoint, {"id": sensor.id})
    response = client.post(url_for(endpoint, **ids), **REQUESTS[request_name])
    print(f"Response: {json.dumps(response.json)}")
    assert response.status_code == 422
    assert response.json["message"] == message
