from datetime import datetime, timedelta, timezone

import pytest
from marshmallow import ValidationError
from sqlalchemy import event, text, update
from sqlalchemy.exc import IntegrityError

from flexmeasures.data.services.generic_assets import (
    asset_contains_data,
    format_json_field_change,
    patch_asset,
)
from flexmeasures.data.models.generic_assets import GenericAsset
from flexmeasures.data.models.time_series import Sensor, TimedBelief
from flexmeasures.tests.utils import QueryCounter
from timely_beliefs.sensors.func_store.knowledge_horizons import x_days_ago_at_y_oclock


class NewAssetWithSensors:
    def __init__(self, db, setup_generic_asset_types, setup_accounts, setup_data):
        self.db = db
        self.setup_generic_asset_types = setup_generic_asset_types
        self.setup_accounts = setup_accounts
        self.setup_data = setup_data
        self.test_battery = None
        self.price_sensor1 = None
        self.price_sensor2 = None
        self.relationships = list()

    def __enter__(self):
        self.test_battery = GenericAsset(
            name="test battery",
            generic_asset_type=self.setup_generic_asset_types["battery"],
            owner=None,
            attributes={"some-attribute": "some-value", "sensors_to_show": [1, 2]},
        )
        self.db.session.add(self.test_battery)
        self.db.session.flush()

        for attribute_name, sensor_name in zip(
            ("price_sensor1", "price_sensor2"), ("sensor1", "sensor2")
        ):
            sensor = Sensor(
                name=sensor_name,
                generic_asset=self.test_battery,
                event_resolution=timedelta(hours=1),
                unit="EUR/MWh",
                knowledge_horizon=(
                    x_days_ago_at_y_oclock,
                    {"x": 1, "y": 12, "z": "Europe/Paris"},
                ),
                attributes=dict(
                    daily_seasonality=True,
                    weekly_seasonality=True,
                    yearly_seasonality=True,
                ),
            )
            setattr(self, attribute_name, sensor)
            self.db.session.add(sensor)
        self.db.session.flush()

        for attribute, sensor in zip(
            ("price_sensor1", "price_sensor2"), (self.price_sensor1, self.price_sensor2)
        ):
            if self.setup_data.get(attribute):
                if (
                    self.test_battery.flex_context.get("inflexible-device-sensors")
                    is None
                ):
                    self.test_battery.flex_context["inflexible-device-sensors"] = list()
                self.test_battery.flex_context["inflexible-device-sensors"].append(
                    sensor.id
                )
                self.db.session.add(self.test_battery)
        self.db.session.commit()

        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        # Delete sensors and test_battery
        for relationship in self.relationships:
            self.db.session.delete(relationship)
        self.db.session.commit()

        self.db.session.delete(self.price_sensor1)
        self.db.session.delete(self.price_sensor2)
        self.db.session.delete(self.test_battery)
        self.db.session.commit()


def test_get_flex_context_with_provenance(
    fresh_db, setup_generic_asset_types_fresh_db, setup_accounts_fresh_db
):
    """Fields set on the asset itself win, and missing fields come from the nearest ancestor that sets them."""
    db = fresh_db
    asset_type = setup_generic_asset_types_fresh_db["battery"]
    owner = setup_accounts_fresh_db["Prosumer"]
    site = GenericAsset(
        name="provenance site",
        generic_asset_type=asset_type,
        owner=owner,
        flex_context={
            "site-power-capacity": "2 MVA",
            "consumption-price": {"sensor": 1},
        },
    )
    db.session.add(site)
    db.session.flush()
    intermediate = GenericAsset(
        name="provenance inverter",
        generic_asset_type=asset_type,
        owner=owner,
        parent_asset_id=site.id,
        flex_context={"site-power-capacity": "1 MVA"},
    )
    db.session.add(intermediate)
    db.session.flush()
    leaf = GenericAsset(
        name="provenance battery",
        generic_asset_type=asset_type,
        owner=owner,
        parent_asset_id=intermediate.id,
    )
    db.session.add(leaf)
    db.session.flush()

    provenance = leaf.get_flex_context_with_provenance()
    # The nearest ancestor defining a field wins: the intermediate's tighter capacity shadows the site's.
    assert provenance["site-power-capacity"] == dict(value="1 MVA", asset=intermediate)
    assert provenance["consumption-price"] == dict(value={"sensor": 1}, asset=site)

    # An asset's own fields take precedence over any ancestor's.
    provenance = intermediate.get_flex_context_with_provenance()
    assert provenance["site-power-capacity"] == dict(value="1 MVA", asset=intermediate)
    assert provenance["consumption-price"] == dict(value={"sensor": 1}, asset=site)

    # get_flex_context returns the same fields, with the provenance stripped.
    assert leaf.get_flex_context() == {
        "site-power-capacity": "1 MVA",
        "consumption-price": {"sensor": 1},
    }


def test_duplicate_public_root_asset_names_are_rejected(
    fresh_db, setup_generic_asset_types_fresh_db
):
    db = fresh_db
    asset_type = setup_generic_asset_types_fresh_db["battery"]
    root_assets = [
        GenericAsset(name="Shared root name", generic_asset_type=asset_type),
        GenericAsset(name="Shared root name", generic_asset_type=asset_type),
    ]

    db.session.add_all(root_assets)

    with pytest.raises(IntegrityError):
        db.session.flush()


def test_duplicate_root_asset_names_in_different_accounts_are_allowed(
    fresh_db, setup_generic_asset_types_fresh_db, setup_accounts_fresh_db
):
    db = fresh_db
    asset_type = setup_generic_asset_types_fresh_db["battery"]
    root_assets = [
        GenericAsset(
            name="Shared account root name",
            generic_asset_type=asset_type,
            owner=setup_accounts_fresh_db["Prosumer"],
        ),
        GenericAsset(
            name="Shared account root name",
            generic_asset_type=asset_type,
            owner=setup_accounts_fresh_db["Supplier"],
        ),
    ]

    db.session.add_all(root_assets)
    db.session.flush()

    assert root_assets[0].id != root_assets[1].id
    assert root_assets[0].account_id != root_assets[1].account_id
    assert root_assets[0].parent_asset_id is None
    assert root_assets[1].parent_asset_id is None


def test_duplicate_root_asset_names_in_same_account_are_rejected(
    fresh_db, setup_generic_asset_types_fresh_db, setup_accounts_fresh_db
):
    db = fresh_db
    asset_type = setup_generic_asset_types_fresh_db["battery"]
    root_assets = [
        GenericAsset(
            name="Conflicting account root name",
            generic_asset_type=asset_type,
            owner=setup_accounts_fresh_db["Prosumer"],
        ),
        GenericAsset(
            name="Conflicting account root name",
            generic_asset_type=asset_type,
            owner=setup_accounts_fresh_db["Prosumer"],
        ),
    ]

    db.session.add_all(root_assets)

    with pytest.raises(IntegrityError):
        db.session.flush()

    db.session.rollback()


def test_duplicate_sibling_asset_names_are_rejected(
    fresh_db, setup_generic_asset_types_fresh_db
):
    db = fresh_db
    asset_type = setup_generic_asset_types_fresh_db["battery"]
    parent = GenericAsset(name="Parent asset", generic_asset_type=asset_type)
    db.session.add(parent)
    db.session.flush()

    db.session.add_all(
        [
            GenericAsset(
                name="Shared child name",
                generic_asset_type=asset_type,
                parent_asset_id=parent.id,
            ),
            GenericAsset(
                name="Shared child name",
                generic_asset_type=asset_type,
                parent_asset_id=parent.id,
            ),
        ]
    )

    with pytest.raises(IntegrityError):
        db.session.flush()

    db.session.rollback()


def test_format_json_field_change_reports_nested_flex_model_changes():
    old_value = {"soc-usage": ["3500 kW", {"sensor": 7}]}
    new_value = {"soc-usage": ["3500 kW", {"sensor": 8}]}

    change = format_json_field_change("flex_model", old_value, new_value)

    assert change == "Updated flex_model:\n1. Changed soc-usage[1].sensor: 7 → 8"


def test_format_json_field_change_handles_removed_middle_plot_without_false_replace():
    old_value = [
        {
            "title": "Storages SoC",
            "plots": [
                {"sensor": 1},
                {"sensor": 2, "flex-model": "soc-max"},
                {"sensor": 2, "flex-model": "soc-min"},
            ],
        }
    ]
    new_value = [
        {
            "title": "Storages SoC",
            "plots": [
                {"sensor": 1},
                {"sensor": 2, "flex-model": "soc-min"},
            ],
        }
    ]

    change = format_json_field_change("sensors_to_show", old_value, new_value)

    assert (
        change
        == 'Updated sensors_to_show:\n1. Changed graph 1 (Storages SoC): removed plot 2: {"sensor": 2, "flex-model": "soc-max"}'
    )


def test_format_json_field_change_does_not_duplicate_added_sensor_messages():
    old_value = [
        {
            "title": "Site capacity",
            "plots": [{"sensor": 10}, {"sensor": 11}],
        }
    ]
    new_value = [
        {
            "title": "Site capacity",
            "plots": [{"sensor": 10}, {"sensor": 11}, {"sensor": 46903}],
        }
    ]

    change = format_json_field_change("sensors_to_show", old_value, new_value)

    assert (
        change
        == 'Updated sensors_to_show:\n1. Changed graph 1 (Site capacity): added plot 3: {"sensor": 46903}'
    )


def test_format_json_field_change_added_graph_with_flex_context_reference():
    old_value = []
    new_value = [
        {
            "title": "No Title",
            "plots": [{"asset": 1, "flex-context": "site-power-capacity"}],
        }
    ]

    change = format_json_field_change("sensors_to_show", old_value, new_value)

    assert (
        change
        == 'Updated sensors_to_show:\n1. Added graph 1: "No Title" (refs [asset 1, flex-context: site-power-capacity])'
    )


def test_get_flex_context_inflexible_family_shadowing(
    fresh_db, setup_generic_asset_types_fresh_db, setup_accounts_fresh_db
):
    """A nearer asset's inflexible-device definition shadows the whole field family
    of farther ancestors, so the deprecated and newer keys never mix across tree levels.
    """
    db = fresh_db
    asset_type = setup_generic_asset_types_fresh_db["battery"]
    owner = setup_accounts_fresh_db["Prosumer"]
    site = GenericAsset(
        name="family site",
        generic_asset_type=asset_type,
        owner=owner,
        flex_context={
            "inflexible-device-sensors": [1, 2],
            "site-power-capacity": "2 MVA",
        },
    )
    db.session.add(site)
    db.session.flush()
    leaf = GenericAsset(
        name="family battery",
        generic_asset_type=asset_type,
        owner=owner,
        parent_asset_id=site.id,
        flex_context={"inflexible-production": [{"sensor": 3}]},
    )
    db.session.add(leaf)
    db.session.flush()

    # The leaf's newer key shadows the site's deprecated key (same field family),
    # while unrelated fields are still inherited.
    assert leaf.get_flex_context() == {
        "inflexible-production": [{"sensor": 3}],
        "site-power-capacity": "2 MVA",
    }
    # The site itself is unaffected.
    assert site.get_flex_context()["inflexible-device-sensors"] == [1, 2]


def test_get_inflexible_device_sensors_across_keys(
    fresh_db, setup_generic_asset_types_fresh_db, setup_accounts_fresh_db
):
    """Inflexible device sensors are gathered from all three flex-context keys,
    both top-level and within nested commodities entries, walking up the asset
    tree until any of them is found."""
    db = fresh_db
    asset_type = setup_generic_asset_types_fresh_db["battery"]
    owner = setup_accounts_fresh_db["Prosumer"]
    site = GenericAsset(
        name="gathering site", generic_asset_type=asset_type, owner=owner
    )
    db.session.add(site)
    db.session.flush()
    load_sensor = Sensor(name="a load", generic_asset=site, unit="kW")
    pv_sensor = Sensor(name="a pv", generic_asset=site, unit="kW")
    boiler_sensor = Sensor(name="a boiler", generic_asset=site, unit="kW")
    db.session.add_all([load_sensor, pv_sensor, boiler_sensor])
    db.session.flush()
    site.flex_context = {
        "inflexible-consumption": [{"sensor": load_sensor.id}],
        "inflexible-production": [
            {"sensor": pv_sensor.id, "exclude-source-types": ["scheduler"]}
        ],
        "commodities": [
            {
                "commodity": "gas",
                "inflexible-consumption": [{"sensor": boiler_sensor.id}],
            }
        ],
    }
    leaf = GenericAsset(
        name="gathering battery",
        generic_asset_type=asset_type,
        owner=owner,
        parent_asset_id=site.id,
    )
    db.session.add(leaf)
    db.session.commit()

    expected_sensors = {load_sensor, pv_sensor, boiler_sensor}
    assert set(leaf.get_inflexible_device_sensors()) == expected_sensors
    assert set(site.get_inflexible_device_sensors()) == expected_sensors


def test_set_attribute_creates_missing_attribute_on_asset(
    fresh_db, setup_generic_assets_fresh_db
):
    asset = setup_generic_assets_fresh_db["test_wind_turbine"]
    assert not asset.has_attribute("timezone")

    asset.set_attribute("timezone", "Europe/Amsterdam")

    assert asset.has_attribute("timezone")
    assert asset.attributes["timezone"] == "Europe/Amsterdam"


def test_set_attribute_creates_missing_attribute_on_sensor(
    fresh_db, setup_generic_assets_fresh_db
):
    asset = setup_generic_assets_fresh_db["test_wind_turbine"]
    sensor = Sensor(name="a sensor", generic_asset=asset, unit="kW")
    fresh_db.session.add(sensor)
    fresh_db.session.flush()
    assert not sensor.has_attribute("soc_in_mwh")

    sensor.set_attribute("soc_in_mwh", 42)

    assert sensor.has_attribute("soc_in_mwh")
    assert sensor.attributes["soc_in_mwh"] == 42


def test_asset_sensors_are_listed_in_creation_order(
    fresh_db, setup_generic_asset_types_fresh_db
):
    """An asset lists its sensors by id, whatever physical row order the database returns.

    Updating the first sensor makes PostgreSQL store its new row version after the second sensor's row,
    so a plain sequential scan would return the second sensor first.
    """
    asset = GenericAsset(
        name="asset with two sensors",
        generic_asset_type=setup_generic_asset_types_fresh_db["battery"],
    )
    first = Sensor(name="power", generic_asset=asset, unit="MW")
    second = Sensor(name="consumption-capacity", generic_asset=asset, unit="MW")
    fresh_db.session.add_all([asset, first, second])
    fresh_db.session.commit()

    first.unit = "kW"
    fresh_db.session.commit()

    assert [sensor.name for sensor in asset.sensors] == [
        "power",
        "consumption-capacity",
    ]


def _asset_tree_with_a_sensor_on_the_grandchild(db, asset_types, name):
    root = GenericAsset(name=f"{name} root", generic_asset_type=asset_types["battery"])
    child = GenericAsset(
        name=f"{name} child",
        generic_asset_type=asset_types["battery"],
        parent_asset=root,
    )
    grandchild = GenericAsset(
        name=f"{name} grandchild",
        generic_asset_type=asset_types["battery"],
        parent_asset=child,
    )
    sensor = Sensor(name="power", generic_asset=grandchild, unit="MW")
    db.session.add_all([root, child, grandchild, sensor])
    db.session.flush()
    return root, sensor


def test_asset_contains_data_finds_beliefs_on_a_grandchild_sensor(
    fresh_db, setup_generic_asset_types_fresh_db, setup_sources_fresh_db
):
    """A sensor without beliefs holds no data, and a belief on a grandchild's sensor counts as data of the root."""
    root, sensor = _asset_tree_with_a_sensor_on_the_grandchild(
        fresh_db, setup_generic_asset_types_fresh_db, "contains-data"
    )
    assert not asset_contains_data(root, lock=False)

    fresh_db.session.add(
        TimedBelief(
            sensor=sensor,
            source=setup_sources_fresh_db["Seita"],
            event_start=datetime(2026, 1, 1, tzinfo=timezone.utc),
            belief_horizon=timedelta(0),
            event_value=1,
        )
    )
    fresh_db.session.flush()
    assert asset_contains_data(root, lock=False)
    assert asset_contains_data(root)


def test_asset_contains_data_names_the_sensors_it_probes(
    fresh_db, setup_generic_asset_types_fresh_db
):
    """The probe on timed_belief lists the subtree's sensor IDs, so Postgres looks each one up in the index.

    With a subquery in their place, Postgres may read the whole table's index instead,
    which on a large database takes seconds whenever the subtree holds no beliefs.
    """
    root, sensor = _asset_tree_with_a_sensor_on_the_grandchild(
        fresh_db, setup_generic_asset_types_fresh_db, "probe-shape"
    )
    statements = []

    def record_statement(conn, cursor, statement, parameters, context, executemany):
        statements.append((statement.lower(), parameters))

    event.listen(fresh_db.engine, "before_cursor_execute", record_statement)
    try:
        asset_contains_data(root, lock=False)
    finally:
        event.remove(fresh_db.engine, "before_cursor_execute", record_statement)

    [(probe, parameters)] = [s for s in statements if "from timed_belief" in s[0]]
    assert probe.count("select") == 1
    assert sensor.id in parameters.values()


def _asset_tree(db, asset_types, prefix: str) -> dict[str, GenericAsset]:
    """A tree of three levels below its root, created parents first, so that IDs ascend in the order of the names listed here."""
    asset_type = asset_types["battery"]
    parents = {"a": "root", "b": "root", "a1": "a", "a2": "a", "b1": "b", "a1x": "a1"}
    assets = {
        "root": GenericAsset(name=f"{prefix} root", generic_asset_type=asset_type)
    }
    db.session.add(assets["root"])
    db.session.flush()
    for name, parent in parents.items():
        assets[name] = GenericAsset(
            name=f"{prefix} {name}",
            generic_asset_type=asset_type,
            parent_asset_id=assets[parent].id,
        )
        db.session.add(assets[name])
        db.session.flush()
    return assets


def test_offspring_is_fetched_with_one_query(
    fresh_db, setup_generic_asset_types_fresh_db
):
    """An asset's offspring comes from one query, whatever the size of its subtree, and walking the subtree afterwards takes none.

    The list keeps its order: for each child asset (by ID) its own offspring, then the child assets themselves.
    """
    assets = _asset_tree(fresh_db, setup_generic_asset_types_fresh_db, "one-query")
    # An unrelated tree, whose assets do not belong to the offspring.
    _asset_tree(fresh_db, setup_generic_asset_types_fresh_db, "other")
    root = assets["root"]
    fresh_db.session.expire_all()
    root_id = root.id  # reloads the root itself, outside the count below

    with QueryCounter(fresh_db.session.connection()) as counter:
        offspring = root.offspring
    assert counter.count == 1
    assert offspring == [assets[name] for name in ("a1x", "a1", "a2", "b1", "a", "b")]

    with QueryCounter(fresh_db.session.connection()) as counter:
        assert root.offspring == offspring
        assert assets["a"].offspring == [assets[name] for name in ("a1x", "a1", "a2")]
        assert assets["a1x"].child_assets == []
        assert assets["a1x"].parent_asset.parent_asset.parent_asset.id == root_id
    assert counter.count == 0


def test_offspring_includes_child_assets_not_yet_flushed(
    fresh_db, setup_generic_asset_types_fresh_db
):
    """Child assets added in the session count as offspring before they are flushed, also below an asset that is not in the session itself."""
    asset_type = setup_generic_asset_types_fresh_db["battery"]
    assets = _asset_tree(fresh_db, setup_generic_asset_types_fresh_db, "pending")
    root = assets["root"]
    fresh_db.session.expire_all()
    assert len(root.offspring) == 6

    with fresh_db.session.no_autoflush:
        new_leaf = GenericAsset(
            name="pending new leaf",
            generic_asset_type=asset_type,
            parent_asset=assets["b1"],
        )
        fresh_db.session.add(new_leaf)
        # Looking up the root's child assets again makes the offspring query run again, which must leave the unflushed leaf in place.
        fresh_db.session.expire(root, ["child_assets"])
        assert root.offspring == [assets[name] for name in ("a1x", "a1", "a2")] + [
            new_leaf
        ] + [assets[name] for name in ("b1", "a", "b")]
        fresh_db.session.expunge(new_leaf)

    grandchild = GenericAsset(
        name="transient grandchild", generic_asset_type=asset_type
    )
    child = GenericAsset(
        name="transient child",
        generic_asset_type=asset_type,
        child_assets=[grandchild],
    )
    transient_root = GenericAsset(
        name="transient root", generic_asset_type=asset_type, child_assets=[child]
    )
    assert transient_root.offspring == [grandchild, child]


def test_offspring_of_an_unflushed_move(fresh_db, setup_generic_asset_types_fresh_db):
    """Without autoflush, a new parent ID counts from the flush on, just as it does for a child_assets relationship loaded by itself."""
    assets = _asset_tree(fresh_db, setup_generic_asset_types_fresh_db, "move")
    fresh_db.session.expire_all()
    with fresh_db.session.no_autoflush:
        assets["a1"].parent_asset_id = assets["b"].id
        assert assets["root"].offspring == [
            assets[name] for name in ("a1x", "a1", "a2", "b1", "a", "b")
        ]
    fresh_db.session.flush()
    fresh_db.session.expire_all()
    assert assets["root"].offspring == [
        assets[name] for name in ("a2", "a1x", "a1", "b1", "a", "b")
    ]


def test_offspring_of_a_cycle_fails_rather_than_running_forever(
    fresh_db, setup_generic_asset_types_fresh_db
):
    """Parents that form a cycle are refused nowadays, but a database may still hold one."""
    assets = _asset_tree(fresh_db, setup_generic_asset_types_fresh_db, "cycle")
    fresh_db.session.execute(
        update(GenericAsset)
        .where(GenericAsset.id == assets["root"].id)
        .values(parent_asset_id=assets["a1x"].id)
    )
    fresh_db.session.expire_all()
    fresh_db.session.execute(text("SET LOCAL statement_timeout = '10s'"))
    with pytest.raises(RecursionError):
        assets["root"].offspring
    # The second time, the whole cycle is already loaded.
    with pytest.raises(RecursionError):
        assets["root"].offspring


def test_patch_asset_refuses_a_parent_in_another_account(
    fresh_db, setup_generic_asset_types_fresh_db, setup_accounts_fresh_db
):
    """patch_asset itself checks a new parent in another account, so no caller can move an asset under another account's asset without permission."""
    db = fresh_db
    asset_type = setup_generic_asset_types_fresh_db["battery"]
    own_site, own_asset, foreign_site = (
        GenericAsset(name=name, generic_asset_type=asset_type, owner=owner)
        for name, owner in [
            ("own site", setup_accounts_fresh_db["Prosumer"]),
            ("own asset", setup_accounts_fresh_db["Prosumer"]),
            ("foreign site", setup_accounts_fresh_db["Supplier"]),
        ]
    )
    db.session.add_all([own_site, own_asset, foreign_site])
    db.session.flush()

    with pytest.raises(ValidationError, match="belongs to another organisation"):
        patch_asset(own_asset, {"parent_asset_id": foreign_site.id})
    assert own_asset.parent_asset_id is None

    patch_asset(own_asset, {"parent_asset_id": own_site.id})
    assert own_asset.parent_asset_id == own_site.id
