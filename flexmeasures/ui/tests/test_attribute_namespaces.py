"""
Tests for showing attributes kept under a namespace, such as a connector's, as a table of their own.

A key is a namespace if the FLEXMEASURES_ATTRIBUTE_NAMESPACES setting lists it and its value is a mapping.
"""

from __future__ import annotations

import html
import re

import pytest
from flask import url_for

from flexmeasures.data.services.users import find_user_by_email

NAMESPACED_ATTRIBUTES = {
    "location-note": "behind the shed",
    "market_id": 7,
    "s2": {
        "node-id": "node-123",
        "manufacturer": "Acme",
        "power-ranges": [["0 kW", "0 kW"], ["0.8 kW", "2.5 kW"]],
    },
    "openadr3": {"ven-name": "ven-1"},
}


def find_namespace_table(response_data: bytes, namespace: str) -> bytes | None:
    table = re.search(
        rb'<table[^>]*data-namespace="'
        + re.escape(namespace.encode())
        + rb'"[^>]*>[\s\S]*?</table>',
        response_data,
    )
    return table.group() if table else None


def find_flat_attributes_table(response_data: bytes) -> bytes:
    """Find the table of attributes outside any namespace: the one listing the location note."""
    tables = re.findall(rb"<table[^>]*>[\s\S]*?</table>", response_data)
    matches = [
        table
        for table in tables
        if b"location-note" in table and b"data-namespace" not in table
    ]
    assert len(matches) == 1
    return matches[0]


def assert_attributes_are_grouped_by_namespace(response_data: bytes) -> None:
    s2_table = find_namespace_table(response_data, "s2")
    openadr3_table = find_namespace_table(response_data, "openadr3")
    assert s2_table is not None
    assert openadr3_table is not None

    # Each namespace's attributes are listed in its own table, under its name.
    assert b"<h5" in response_data and b">s2</h5>" in response_data
    assert b"node-id" in s2_table and b"node-123" in s2_table
    assert b"Acme" in s2_table
    assert b"ven-name" not in s2_table
    assert b"ven-name" in openadr3_table and b"ven-1" in openadr3_table

    # A list is shown as JSON, not as a Python list.
    assert '[["0 kW", "0 kW"], ["0.8 kW", "2.5 kW"]]' in html.unescape(
        s2_table.decode()
    )
    assert b"[['0 kW'" not in s2_table

    # The other attributes stay in the first table, without the namespaced ones.
    flat_table = find_flat_attributes_table(response_data)
    assert b"behind the shed" in flat_table
    assert b"node-123" not in flat_table
    assert b"ven-1" not in flat_table


@pytest.fixture
def declared_namespaces(app, monkeypatch):
    """The host declares the namespaces its connectors write."""
    monkeypatch.setitem(
        app.config, "FLEXMEASURES_ATTRIBUTE_NAMESPACES", ["s2", "openadr3"]
    )


def render_attributes(app, attributes: dict, **kwargs) -> str:
    with app.test_request_context():
        macros = app.jinja_env.get_template("_macros.html").module
        return str(macros.render_attributes(attributes, **kwargs))


@pytest.fixture
def namespaced_asset(db, setup_assets, declared_namespaces):
    user = find_user_by_email("flexmeasures-admin@seita.nl")
    asset = user.account.generic_assets[0]
    original_attributes = asset.attributes
    asset.attributes = NAMESPACED_ATTRIBUTES
    db.session.commit()
    yield asset
    asset.attributes = original_attributes
    db.session.commit()


def test_asset_properties_page_shows_each_namespace_as_a_table(
    db, client, namespaced_asset, as_admin
):
    response = client.get(
        url_for("AssetCrudUI:properties", id=namespaced_asset.id),
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert_attributes_are_grouped_by_namespace(response.data)
    # Attributes ending in "_id" stay hidden, as before.
    assert b"market_id" not in find_flat_attributes_table(response.data)


def test_sensor_page_shows_each_namespace_as_a_table(
    db, client, namespaced_asset, as_admin
):
    sensor = namespaced_asset.sensors[0]
    original_attributes = sensor.attributes
    sensor.attributes = NAMESPACED_ATTRIBUTES
    db.session.commit()
    try:
        response = client.get(
            url_for("SensorUI:get", id=sensor.id),
            follow_redirects=True,
        )
        assert response.status_code == 200
        assert_attributes_are_grouped_by_namespace(response.data)
        # The sensor page showed attributes ending in "_id" before, and still does.
        assert b"market_id" in find_flat_attributes_table(response.data)
    finally:
        sensor.attributes = original_attributes
        db.session.commit()


def test_attributes_without_namespaces_keep_one_table(app, declared_namespaces):
    html = render_attributes(app, {"a": 1, "b": "two"})
    assert html.count("<table") == 1
    assert "data-namespace" not in html
    assert "two" in html


def test_only_namespaces_leave_out_the_empty_first_table(app, declared_namespaces):
    html = render_attributes(app, {"s2": {"node-id": "n"}})
    assert html.count("<table") == 1
    assert 'data-namespace="s2"' in html


def test_values_are_shown_as_json_people_can_read(app, declared_namespaces):
    with app.test_request_context():
        macros = app.jinja_env.get_template("_macros.html").module
        page = str(
            macros.render_attributes(
                {
                    "is_producer": True,
                    "s2": {
                        "unit": "°C",
                        "fallback": None,
                        "models": ["Müller & Söhne <XL>"],
                    },
                }
            )
        )
    text = html.unescape(page)
    # Text keeps its accents and symbols, inside a list too, and is still escaped as HTML.
    assert ">°C<" in text
    assert '["Müller & Söhne <XL>"]' in text
    assert "<XL>" not in page and "\\u00fc" not in page
    # true and null as in JSON, as people edit attributes, both at the top and in a namespace.
    assert ">true<" in text and ">null<" in text
    assert ">True<" not in text and ">None<" not in text


def test_device_protocols_are_namespaces_by_default(app):
    """Connectors for device protocols write from outside FlexMeasures, so the host need not list their namespaces itself."""
    assert app.config.get("FLEXMEASURES_ATTRIBUTE_NAMESPACES") == [
        "s2",
        "ocpp",
        "matter",
        "eebus",
        "modbus",
    ]
    page = render_attributes(app, {"a": 1, "s2": {"node-id": "n"}})
    assert page.count("<table") == 2
    assert 'data-namespace="s2"' in page
    assert ">s2</h5>" in page


def test_status_specs_stays_one_row_of_json_in_the_first_table(
    app, declared_namespaces
):
    """A core attribute holding a mapping, such as a sensor's status_specs, is not a namespace."""
    status_specs = {"staleness_search": {}, "max_staleness": "P1D"}
    page = render_attributes(
        app, {"status_specs": status_specs, "s2": {"node-id": "n"}}
    )
    assert 'data-namespace="status_specs"' not in page
    first_table = page[: page.index("data-namespace")]
    assert "status_specs" in first_table
    assert '{"staleness_search": {}, "max_staleness": "P1D"}' in html.unescape(
        first_table
    )


def test_an_undeclared_mapping_stays_one_row_of_json(app, declared_namespaces):
    """A mapping under a key that the host did not declare, such as an unknown connector's, stays in the first table."""
    page = render_attributes(app, {"myconnector": {"setting": 1}})
    assert page.count("<table") == 1
    assert "data-namespace" not in page
    assert ">myconnector<" in page
    assert '{"setting": 1}' in html.unescape(page)


def test_no_namespaces_when_the_host_lists_none(app, monkeypatch):
    """With FLEXMEASURES_ATTRIBUTE_NAMESPACES empty, every attribute shares one table, mappings included."""
    monkeypatch.setitem(app.config, "FLEXMEASURES_ATTRIBUTE_NAMESPACES", [])
    page = render_attributes(app, {"a": 1, "s2": {"node-id": "n"}})
    assert page.count("<table") == 1
    assert "data-namespace" not in page
    assert '{"node-id": "n"}' in html.unescape(page)
