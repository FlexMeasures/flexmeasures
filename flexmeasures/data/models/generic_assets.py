from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Literal
import json

from flask import current_app
from flask_security import current_user
import pandas as pd
from sqlalchemy import select, and_
from sqlalchemy.orm import object_session
from sqlalchemy.orm.attributes import set_committed_value
from sqlalchemy.ext.hybrid import hybrid_method
from sqlalchemy.sql.expression import func
from sqlalchemy.ext.mutable import MutableDict, MutableList
from sqlalchemy.dialects.postgresql import JSONB
from timely_beliefs import BeliefsDataFrame, utils as tb_utils

from flexmeasures.data import db
from flexmeasures.data.models.legacy_migration_utils import upgrade_value
from flexmeasures.data.models.annotations import Annotation, to_annotation_frame
from flexmeasures.data.models.charts.chart_types import get_asset_chart_type
from flexmeasures.data.models.data_sources import DataSource
from flexmeasures.data.models.parsing_utils import parse_source_arg
from flexmeasures.data.models.user import User
from flexmeasures.data.queries.annotations import query_asset_annotations
from flexmeasures.data.services.timerange import get_timerange
from flexmeasures.auth.policy import (
    AuthModelMixin,
    EVERY_LOGGED_IN_USER,
    ACCOUNT_ADMIN_ROLE,
    CONSULTANT_ROLE,
)
from flexmeasures.utils import geo_utils
from flexmeasures.utils.time_utils import (
    determine_minimum_resampling_resolution,
    truncated_integer_epochs,
    typical_length,
    with_epoch_milliseconds,
)
from flexmeasures.utils.unit_utils import find_smallest_common_unit

# Each fixed-value origin gets its own unique negative source ID so that
# chart specs that key on source ID can distinguish between them.
# Negative IDs are chosen so they never clash with real DataSource IDs (always > 0).
_FLEX_SOURCE_IDS: dict[str, int] = {
    "flex-model": -1,
    "flex-context": -2,
    "flex-config": -3,  # fallback when origin is unspecified
}


def _fixed_value_source_dict(
    flex_source: Literal["flex-model", "flex-context", "flex-config"],
) -> dict:
    """Build the source metadata dict for a fixed-value sensor record.

    :param flex_source: The config origin: ``"flex-model"``, ``"flex-context"``,
                        or ``"flex-config"`` (unknown/fallback).  The value is
                        stored as ``sensor.attributes["flex_source"]`` when the
                        synthetic sensor is created.
    :returns: A dict compatible with the ``source`` field of chart data records.
    """
    return dict(
        id=_FLEX_SOURCE_IDS[flex_source],
        name=flex_source,
        model="",
        version="",
        type="other",
        raw_type=flex_source,
        display_type=flex_source,
        description=f"Configured in the asset's {flex_source}",
    )


def _fixed_value_timestamps_ms(
    event_starts_after: datetime,
    event_ends_before: datetime,
    resolution: timedelta | None,
) -> list[int]:
    """Return a list of epoch-millisecond timestamps for fixed-value records.

    When *resolution* is positive the timestamps are evenly spaced; when it is
    zero or None (instantaneous sensor / no real sensors in window) only the
    boundary points are returned so that the chart can draw a horizontal line
    without unnecessary repetition.
    """
    start_ms = int(event_starts_after.timestamp() * 1000)
    end_ms = int(event_ends_before.timestamp() * 1000)

    if resolution is not None and resolution > timedelta(0):
        step_ms = int(typical_length(resolution).total_seconds() * 1000)
        timestamps_ms = list(range(start_ms, end_ms + 1, step_ms))
        if not timestamps_ms or timestamps_ms[-1] != end_ms:
            timestamps_ms.append(end_ms)
    else:
        timestamps_ms = [start_ms, end_ms]

    return timestamps_ms


def _generate_fixed_value_records(
    sensor: "Sensor",  # noqa F821
    event_starts_after: datetime,
    event_ends_before: datetime,
    resolution: timedelta | None,
) -> list[dict]:
    """Build chart data records for a fixed-value sensor.

    Returns a list of records in the same format as
    ``GenericAsset.search_beliefs(as_json=True, compress_json=False)``, so they
    can be merged directly into the chart dataset without a separate Vega-Lite
    layer.

    :param sensor:             A fixed-value sensor (id < 0).
    :param event_starts_after: Start of the chart window.
    :param event_ends_before:  End of the chart window.
    :param resolution:         Timestamp spacing; two-point fallback when zero or None.
    """
    # graph_value is always stored as a float by _create_fixed_value_sensors;
    # the 0.0 default here is a safety fallback for unexpected missing attributes.
    constant_value = float((sensor.attributes or {}).get("graph_value", 0.0))
    flex_source = (sensor.attributes or {}).get("flex_source", "flex-config")

    timestamps_ms = _fixed_value_timestamps_ms(
        event_starts_after, event_ends_before, resolution
    )
    belief_time_ms = int(event_starts_after.timestamp() * 1000)
    sensor_meta = sensor.as_dict  # uses _as_dict_override for fixed-value sensors
    source_dict = _fixed_value_source_dict(flex_source)

    return [
        {
            "event_start": ts_ms,
            "event_value": constant_value,
            "belief_time": belief_time_ms,
            "sensor": sensor_meta,
            "source": source_dict,
            "sensor_unit": sensor.unit,
            "scale_factor": 1.0,
            "belief_horizon": 0,
        }
        for ts_ms in timestamps_ms
    ]


def _generate_fixed_value_records_compressed(
    sensor: "Sensor",  # noqa F821
    event_starts_after: datetime,
    event_ends_before: datetime,
    resolution: timedelta | None,
    source_id: int = -1,
) -> list[dict]:
    """Build compressed chart data records for a fixed-value sensor.

    Uses the compact key names (``ts``, ``sid``, ``val``, ``sf``, ``src``,
    ``bh``) that match the ``compress_json=True`` output of
    ``search_beliefs``.  This is the format the UI always requests via
    ``GET …/chart_data?compress_json=true``.

    :param sensor:             A fixed-value sensor (id < 0).
    :param event_starts_after: Start of the chart window.
    :param event_ends_before:  End of the chart window.
    :param resolution:         Timestamp spacing; two-point fallback when zero or None.
    :param source_id:          Source ID to embed in each record.
    """
    # graph_value is always stored as a float by _create_fixed_value_sensors;
    # the 0.0 default here is a safety fallback for unexpected missing attributes.
    constant_value = float((sensor.attributes or {}).get("graph_value", 0.0))

    timestamps_ms = _fixed_value_timestamps_ms(
        event_starts_after, event_ends_before, resolution
    )
    belief_time_ms = int(event_starts_after.timestamp() * 1000)

    return [
        {
            "ts": ts_ms,
            "sid": sensor.id,
            "val": constant_value,
            "bt": belief_time_ms,
            "sf": 1.0,
            "src": source_id,
            "bh": 0,
        }
        for ts_ms in timestamps_ms
    ]


class GenericAssetType(db.Model):
    """An asset type defines what type an asset belongs to.

    Examples of asset types: WeatherStation, Market, CP, EVSE, WindTurbine, SolarPanel, Building.
    """

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(80), default="", unique=True)
    description = db.Column(db.String(80), nullable=True, unique=False)

    def __repr__(self):
        return "<GenericAssetType %s: %r>" % (self.id, self.name)


class GenericAsset(db.Model, AuthModelMixin):
    """An asset is something that has economic value.

    Examples of tangible assets: a house, a ship, a weather station.
    Examples of intangible assets: a market, a country, a copyright.
    """

    __table_args__ = (
        db.CheckConstraint(
            "parent_asset_id != id", name="generic_asset_self_reference_ck"
        ),
        db.Index(
            "generic_asset_name_parent_asset_id_key",
            "name",
            "parent_asset_id",
            unique=True,
            postgresql_where=db.text("parent_asset_id IS NOT NULL"),
            sqlite_where=db.text("parent_asset_id IS NOT NULL"),
        ),
        db.Index(
            "generic_asset_root_account_id_name_key",
            "account_id",
            "name",
            unique=True,
            postgresql_where=db.text(
                "parent_asset_id IS NULL AND account_id IS NOT NULL"
            ),
            sqlite_where=db.text("parent_asset_id IS NULL AND account_id IS NOT NULL"),
        ),
        db.Index(
            "generic_asset_public_root_name_key",
            "name",
            unique=True,
            postgresql_where=db.text("parent_asset_id IS NULL AND account_id IS NULL"),
            sqlite_where=db.text("parent_asset_id IS NULL AND account_id IS NULL"),
        ),
        db.UniqueConstraint(
            "account_id",
            "external_id",
            name="generic_asset_account_id_external_id_key",
        ),
    )

    # No relationship
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(80), default="")
    description = db.Column(db.Text, nullable=True)
    latitude = db.Column(db.Float, nullable=True)
    longitude = db.Column(db.Float, nullable=True)
    attributes = db.Column(MutableDict.as_mutable(JSONB), nullable=False, default={})
    secrets = db.Column(MutableDict.as_mutable(JSONB), nullable=False, default={})
    # NULL means no graphs were chosen, so graphs are suggested (see validate_sensors_to_show); [] means no graphs.
    # none_as_null stores None as SQL NULL, rather than as the JSON value null, which an IS NULL query would miss.
    sensors_to_show = db.Column(
        MutableList.as_mutable(JSONB(none_as_null=True)), nullable=True, default=None
    )
    flex_context = db.Column(MutableDict.as_mutable(JSONB), nullable=False, default={})
    flex_model = db.Column(MutableDict.as_mutable(JSONB), nullable=False, default={})
    sensors_to_show_as_kpis = db.Column(
        MutableList.as_mutable(JSONB), nullable=False, default=[]
    )
    account_id = db.Column(
        db.Integer, db.ForeignKey("account.id", ondelete="CASCADE"), nullable=True
    )  # if null, asset is public
    owner = db.relationship(
        "Account",
        backref=db.backref(
            "generic_assets",
            foreign_keys=[account_id],
            lazy=True,
            cascade="all, delete-orphan",
            passive_deletes=True,
            order_by="GenericAsset.id",
        ),
    )

    # One-to-many (or many-to-one?) relationships
    parent_asset_id = db.Column(
        db.Integer, db.ForeignKey("generic_asset.id", ondelete="CASCADE"), nullable=True
    )
    generic_asset_type_id = db.Column(
        db.Integer, db.ForeignKey("generic_asset_type.id"), nullable=False
    )

    child_assets = db.relationship(
        "GenericAsset",
        cascade="all",
        order_by="GenericAsset.id",
        backref=db.backref("parent_asset", remote_side="GenericAsset.id"),
    )

    generic_asset_type = db.relationship(
        "GenericAssetType",
        foreign_keys=[generic_asset_type_id],
        backref=db.backref("generic_assets", lazy=True, order_by="GenericAsset.id"),
    )

    # not a FK, but representation of this asset in an external system (e.g. IoT solution)
    external_id = db.Column(db.String(80), default=None)

    # Many-to-many relationships
    annotations = db.relationship(
        "Annotation",
        secondary="annotations_assets",
        order_by="Annotation.id",
        backref=db.backref("assets", lazy="dynamic", order_by="GenericAsset.id"),
    )

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        # Otherwise, the attributes only default to {} when flushing/committing to the db
        if self.flex_model is None:
            self.flex_model = {}
        if self.attributes is None:
            self.attributes = {}
        if self.secrets is None:
            self.secrets = {}

        # For backwards compatibility, when setting attributes that served as flex-model fields,
        # move them to the flex_context (and don't store them as attributes)
        from flexmeasures.data.schemas.scheduling.storage import (
            DBStorageFlexModelSchema,
        )

        to_delete = []
        for attribute in self.attributes:
            for field in DBStorageFlexModelSchema().fields.values():
                if attribute == field.metadata.get("deprecated field"):
                    # Move the attribute to the flex_model db column
                    if field.data_key in self.flex_model:
                        raise ValueError(
                            f"Cannot move attribute {attribute} of asset {self.name} to its flex-model, because the {field.data_key} field is already set."
                        )
                    self.flex_model[field.data_key] = upgrade_value(
                        attribute, self.attributes[attribute]
                    )
                    # Remove the original attribute
                    current_app.logger.warning(
                        f"Attribute {attribute} of asset {self.name} was moved to its flex-model under the {field.data_key} field."
                    )
                    to_delete.append(attribute)
        for attr in to_delete:
            del self.attributes[attr]

    def __acl__(self):
        """
        All logged-in users can read if the asset is public.
        For non-public assets, we allow reading to whoever can read the account.
        Creating and editing child assets, sensors and data is allowed for every user in the account or consultants.
        Members may delete an asset only if it holds no data;
        deleting an asset that holds data requires account-admin or consultant rights, which the endpoint checks.
        Managing the connectors of an asset (pairing and unpairing devices) requires those rights, too.
        """
        operate_access = [
            f"account:{self.account_id}",
            (
                (
                    f"consultancy-of:{self.owner.id}",
                    f"role:{CONSULTANT_ROLE}",
                )
                if self.owner is not None
                else ()
            ),
        ]
        read_access = (
            self.owner.__acl__()["read"]
            if self.account_id is not None
            else EVERY_LOGGED_IN_USER
        )
        account_admin_access = [
            (f"account:{self.account_id}", f"role:{ACCOUNT_ADMIN_ROLE}"),
            (
                (
                    f"consultancy-of:{self.owner.id}",
                    f"role:{CONSULTANT_ROLE}",
                )
                if self.owner is not None
                else ()
            ),
        ]
        return {
            "read": read_access,
            "edit-assets": operate_access,
            "edit-flex-config": operate_access,
            # On an asset, members may create sensors and delete sensors without data.
            "edit-sensors": operate_access,
            "annotate": operate_access,
            "manage-automations": operate_access,
            "manage-connectors": account_admin_access,
            "trigger-schedules": operate_access,
            "trigger-reports": operate_access,
            "delete-data": account_admin_access,
            # Compatibility for callers still checking broad CRUD permissions.
            "create-children": operate_access,
            "update": operate_access,
            "delete": account_admin_access,
        }

    def __repr__(self):
        return "<GenericAsset %s: %r (%s)>" % (
            self.id,
            self.name,
            self.generic_asset_type.name,
        )

    def validate_sensors_to_show(
        self,
        suggest_default_sensors: bool = True,
    ) -> list[dict[str, str | None | "Sensor" | list["Sensor"]]]:  # noqa: F821
        """
        Validate and transform the 'sensors_to_show' attribute into the latest format for use in graph-making code.

        This function ensures that the 'sensors_to_show' attribute:
        1. Follows the latest format, even if the data in the database uses an older format.
        2. Contains only sensors that the user has access to (based on the current asset, account, or public availability).

        Steps:
        - The function deserializes the 'sensors_to_show' data from the database, ensuring that older formats are parsed correctly.
        - It checks if each sensor is accessible by the user and filters out any unauthorized sensors.
        - The sensor structure is rebuilt according to the latest format, which allows for grouping sensors and adding optional titles, all into a single 'plots' array.

        Details on format:
        - The 'sensors_to_show' attribute is defined as a list of sensor IDs or nested lists of sensor IDs (to indicate grouping).
        - Titles may be associated with rows of sensors. If no title is provided, `{"title": None}` will be assigned.
        - Nested lists of sensors indicate that they should be shown together (e.g., layered in the same chart).

        Example inputs:
        1. Simple list of sensors, where sensors 42 and 44 are grouped:
            sensors_to_show = [40, 35, 41, [42, 44], 43, 45]

        2. List with titles and sensor groupings:
            sensors_to_show = [
                {"title": "Title 1", "plots": [{"sensor": 40}]},
                {"title": "Title 2", "plots": [{"sensors": [41, 42]}]},
                [43, 44], 45, 46
            ]

        Parameters:
        - suggest_default_sensors: If True, the function will suggest default sensors if 'sensors_to_show' is not set (None).
        - If False, the function will return an empty list if 'sensors_to_show' is not set.
        An empty list (no graphs) is never replaced by suggestions.

        Returned structure:
        - The function returns a list of dictionaries, with each dictionary containing either a 'sensor' (for individual sensors) or 'sensors' (for groups of sensors), and an optional 'title'.
        - Example output:
            [
                {"title": "Title 1", "sensor": <Sensor object for sensor 40>},
                {"title": "Title 2", "sensors": [<Sensor object for sensor 41>, <Sensor object for sensor 42>]},
                {"title": None, "sensors": [<Sensor object for sensor 43>, <Sensor object for sensor 44>]},
                {"title": None, "sensor": <Sensor object for sensor 45>},
                {"title": None, "sensor": <Sensor object for sensor 46>}
            ]

        If the 'sensors_to_show' attribute is not set (None), the function defaults to showing two of the asset's sensors, grouped together if they share the same unit, or separately if not (see suggested_sensors_to_show).
        If the suggest_default_sensors flag is set to False, the function will not suggest default sensors and will return an empty list if 'sensors_to_show' is not set.
        If 'sensors_to_show' is an empty list, no graphs were chosen on purpose, so the function returns an empty list.

        Note:
        Unauthorized sensors are filtered out, and a warning is logged. Only sensors the user has permission to access are included in the final result.
        """
        # If not set, use defaults (show first 2 sensors)
        if self.sensors_to_show is None:
            if suggest_default_sensors:
                return self._suggest_default_sensors_to_show()
            return []

        sensor_ids_to_show = self.sensors_to_show
        # Import the schema for validation
        from flexmeasures.data.schemas.generic_assets import (
            SensorsToShowSchema,
            extract_sensors_from_flex_config,
        )

        sensors_to_show_schema = SensorsToShowSchema(
            allow_missing_asset_flex_field=True
        )

        # Deserialize the sensor_ids_to_show using SensorsToShowSchema
        standardized_sensors_to_show = sensors_to_show_schema.deserialize(
            sensor_ids_to_show
        )

        sensor_id_allowlist = SensorsToShowSchema.flatten(standardized_sensors_to_show)

        accessible_sensor_map = self._get_accessible_sensor_map(sensor_id_allowlist)

        # Build list of sensor objects that are accessible
        sensors_to_show = []
        missed_sensor_ids = []

        from flexmeasures.data.models.time_series import Sensor

        # Sequential counter for fixed-value sensor IDs (-1, -2, -3, …)
        # Negative IDs are guaranteed not to clash with real DB sensor IDs.
        # A list is used (rather than a plain int) so that _create_fixed_value_sensors
        # can increment it in-place across iterations without needing a return value.
        fixed_value_id_counter = [0]

        for entry in standardized_sensors_to_show:
            title = entry.get("title")
            sensors_for_entry: list[int] = []
            asset_refs: list[dict] = []
            plots = entry.get("plots", [])

            for plot in plots:
                self._process_plot_entry(
                    plot,
                    sensors_for_entry,
                    asset_refs,
                    extract_sensors_from_flex_config,
                    Sensor,
                )

            accessible_sensors: list[Sensor] = []

            if asset_refs:
                self._create_fixed_value_sensors(
                    asset_refs, accessible_sensors, Sensor, fixed_value_id_counter
                )

            for sid in sensors_for_entry:
                if sid in accessible_sensor_map:
                    accessible_sensors.append(accessible_sensor_map[sid])

            inaccessible = [
                sid for sid in sensors_for_entry if sid not in accessible_sensor_map
            ]

            missed_sensor_ids.extend(inaccessible)

            if accessible_sensors:
                new_entry = {
                    "title": title,
                    "plots": [{"sensors": accessible_sensors}],
                }
                if "y-axis" in entry:
                    new_entry["y-axis"] = entry["y-axis"]
                sensors_to_show.append(new_entry)

        if missed_sensor_ids:
            current_app.logger.warning(
                f"Cannot include sensor(s) {missed_sensor_ids} in sensors_to_show on asset {self}, as it is not accessible to user {current_user}."
            )

        return sensors_to_show

    def _suggested_sensor_groups(self) -> list[list["Sensor"]]:  # noqa: F821
        """The sensors suggested for the graphs of an asset without sensors_to_show, one list per graph.

        These are the asset's first two sensors: shown together if they share a unit (e.g. they can share the same y-axis), or separately if not.
        """
        sensors = self.sensors[:2]
        if len(sensors) == 2 and sensors[0].unit == sensors[1].unit:
            return [sensors]
        return [[sensor] for sensor in sensors]

    def suggested_sensors_to_show(self) -> list[dict]:
        """The graphs suggested for an asset without sensors_to_show, in the form it is stored in (with sensor IDs).

        The UI's graph editor starts from these, so that saving them keeps what was shown.
        """
        return [
            {"title": None, "plots": [{"sensors": [sensor.id for sensor in group]}]}
            for group in self._suggested_sensor_groups()
        ]

    def _suggest_default_sensors_to_show(self) -> list[dict]:
        """The suggested graphs, in the form validate_sensors_to_show returns (with Sensor objects), so the chart draws them."""
        return [
            {"title": None, "plots": [{"sensors": group}]}
            for group in self._suggested_sensor_groups()
        ]

    def _get_accessible_sensor_map(self, sensor_id_allowlist: list[int]) -> dict:
        """Helper to fetch and map accessible sensors."""
        from flexmeasures.data.services.sensors import get_sensors

        # Only allow showing sensors from assets owned by the user's organization,
        # except in play mode, where any sensor may be shown
        accounts = [self.owner] if self.owner is not None else None
        if current_app.config.get("FLEXMEASURES_MODE") == "play":
            from flexmeasures.data.models.user import Account

            accounts = db.session.scalars(select(Account)).all()

        return {
            sensor.id: sensor
            for sensor in get_sensors(
                account=accounts,
                include_public_assets=True,
                sensor_id_allowlist=sensor_id_allowlist,
            )
        }

    def _may_show_flex_config_of_asset(self, asset_id) -> bool:
        """Whether a plot may show flex-config values of the given asset: one in this asset's account, or a public one."""
        if current_app.config.get("FLEXMEASURES_MODE") == "play":
            return True
        try:
            referenced_asset = db.session.get(GenericAsset, int(asset_id))
        except (TypeError, ValueError):
            return True  # not an asset id; left to the schema to refuse
        if referenced_asset is None:
            return True  # nothing to show; left to the schema to report
        return referenced_asset.account_id is None or (
            referenced_asset.account_id == self.account_id
        )

    def _process_plot_entry(
        self, plot, sensors_list, asset_refs_list, extract_utils, SensorClass
    ):
        """Helper to extract sensors and asset refs from a single plot configuration."""
        from marshmallow import ValidationError

        if "sensor" in plot:
            sensors_list.append(plot["sensor"])
        if "sensors" in plot:
            sensors_list.extend(plot["sensors"])
        if "asset" in plot:
            if not self._may_show_flex_config_of_asset(plot.get("asset")):
                # Like sensors (see _get_accessible_sensor_map), flex-config values may only come from
                # assets of this asset's own account, or public ones; others would leak another account's values
                current_app.logger.warning(
                    f"Cannot include the flex-config of asset {plot.get('asset')} in sensors_to_show on asset {self.id}, as it belongs to another account."
                )
                return
            try:
                extracted_sensors, refs = extract_utils(plot)
            except ValidationError as err:
                # Keep chart rendering resilient when a previously saved flex reference
                # is no longer configured on the referenced asset.
                current_app.logger.warning(
                    "Skipping invalid asset plot reference %s on asset %s: %s",
                    plot,
                    self.id,
                    err,
                )
                return
            for sensor_id in extracted_sensors:
                sensor = db.session.get(SensorClass, sensor_id)
                if sensor is None:
                    continue
                flex_config_key = plot.get("flex-context") or plot.get("flex-model")
                sensor.name = f"{sensor.name} ({flex_config_key})"
            sensors_list.extend(extracted_sensors)
            asset_refs_list.extend(refs)

    def _create_fixed_value_sensors(
        self, asset_refs, accessible_sensors, SensorClass, id_counter: list[int]
    ):
        """Create fixed-value sensor objects for flex-context / flex-model references.

        Each reference to a fixed quantity (e.g. ``"soc-min": "20 kWh"`` in
        ``flex_model``) becomes a synthetic Sensor-like object. These objects
        receive sequential negative IDs (``-1``, ``-2``, …) in the order they
        appear in ``sensors_to_show``, so they never clash with real sensor IDs
        (which are always positive) and are deterministic across requests.
        """
        for ref in asset_refs:
            id_counter[0] += 1
            parent_asset = db.session.get(GenericAsset, ref["id"])
            sensor_name = f"{ref['field']} ({parent_asset.name})"

            # Convert the magnitude to a float. split_into_magnitude_and_unit
            # returns None for a dimensionless magnitude of 1, so map None → 1.0
            # (not 0.0, because the unit-stripped value really is 1 in that case).
            raw_value = ref["value"]
            graph_value = float(raw_value) if raw_value is not None else 1.0

            # Record whether the value originated from flex-model or flex-context
            # so it can be surfaced in chart source metadata.
            plot = ref.get("plot", {})
            if "flex-model" in plot:
                flex_source = "flex-model"
            elif "flex-context" in plot:
                flex_source = "flex-context"
            else:
                flex_source = "flex-config"

            fixed_value_sensor = SensorClass(
                name=sensor_name,
                unit=ref["unit"],
                generic_asset=parent_asset,
                attributes={"graph_value": graph_value, "flex_source": flex_source},
            )
            fixed_value_sensor.id = -id_counter[0]

            # Build the as_dict payload up front so as_dict never hits the DB
            # for a sensor that has no backing row.
            fixed_value_sensor._as_dict_override = dict(
                id=fixed_value_sensor.id,
                name=sensor_name,
                sensor_unit=ref["unit"],
                event_resolution=typical_length(
                    fixed_value_sensor.event_resolution
                ).total_seconds(),
                description=sensor_name,
                asset_id=parent_asset.id,
                asset_description=parent_asset.name,
            )

            accessible_sensors.append(fixed_value_sensor)

    @property
    def asset_type(self) -> GenericAssetType:
        """This property prepares for dropping the "generic" prefix later"""
        return self.generic_asset_type

    def get_path(self, separator: str = ">") -> str:
        if self.parent_asset is not None:
            return f"{self.parent_asset.get_path(separator=separator)}{separator}{self.name}"
        elif self.owner is None:
            return f"PUBLIC{separator}{self.name}"
        else:
            return f"{self.owner.get_path(separator=separator)}{separator}{self.name}"

    def _subtree_is_loaded(self) -> bool:
        """Whether the child assets of this asset and of all its offspring are loaded already, which this looks up without any query."""
        return "child_assets" in self.__dict__ and all(
            child._subtree_is_loaded() for child in self.child_assets
        )

    def _load_subtree(self) -> None:
        """Load the child assets of this asset and of all its offspring with one recursive query.

        Leaves are included (they get an empty list of child assets), so walking the subtree afterwards takes no further queries.
        Does nothing when the whole subtree is already loaded, or when this asset is not in a session (then its child assets are whatever was assigned to it).
        """
        session = object_session(self)
        if session is None or self.id is None or self._subtree_is_loaded():
            return

        subtree = (
            select(GenericAsset.id)
            .where(GenericAsset.parent_asset_id == self.id)
            .cte(recursive=True)
        )
        # Not union_all, with which the query would never end if the assets' parents form a cycle.
        subtree = subtree.union(
            select(GenericAsset.id).where(GenericAsset.parent_asset_id == subtree.c.id)
        )
        # The parent ID is selected separately, as the asset itself may hold a new parent ID that is not flushed yet.
        rows = session.execute(
            select(GenericAsset, GenericAsset.parent_asset_id)
            .where(GenericAsset.id.in_(select(subtree.c.id)))
            .order_by(GenericAsset.id)
        ).all()
        children_by_parent_id: dict[int, list[GenericAsset]] = {}
        for descendant, parent_id in rows:
            children_by_parent_id.setdefault(parent_id, []).append(descendant)
        for asset in [self, *(descendant for descendant, _ in rows)]:
            # Leave collections alone that are already loaded: they may hold changes that are not flushed yet.
            if "child_assets" not in asset.__dict__:
                set_committed_value(
                    asset, "child_assets", children_by_parent_id.get(asset.id, [])
                )

    @property
    def offspring(self) -> list[GenericAsset]:
        """Returns a flattened list of all offspring: for each child asset its own offspring, then the child assets themselves.

        The whole subtree is fetched with one query, rather than one query per asset in it.
        """
        self._load_subtree()
        return self._collect_offspring()

    def _collect_offspring(self) -> list[GenericAsset]:
        offspring = []

        for child in self.child_assets:
            offspring.extend(child._collect_offspring())

        return offspring + self.child_assets

    @property
    def location(self) -> tuple[float, float] | None:
        location = (self.latitude, self.longitude)
        if None not in location:
            return location

    @hybrid_method
    def great_circle_distance(self, **kwargs):
        """Query great circle distance (in km).

        Can be called with an object that has latitude and longitude properties, for example:

            great_circle_distance(object=asset)

        Can also be called with latitude and longitude parameters, for example:

            great_circle_distance(latitude=32, longitude=54)
            great_circle_distance(lat=32, lng=54)

        """
        other_location = geo_utils.parse_lat_lng(kwargs)
        if None in other_location:
            return None
        return geo_utils.earth_distance(self.location, other_location)

    @great_circle_distance.expression
    def great_circle_distance(self, **kwargs):
        """Query great circle distance (unclear if in km or in miles).

        Can be called with an object that has latitude and longitude properties, for example:

            great_circle_distance(object=asset)

        Can also be called with latitude and longitude parameters, for example:

            great_circle_distance(latitude=32, longitude=54)
            great_circle_distance(lat=32, lng=54)

        Requires the following Postgres extensions: earthdistance and cube.
        """
        other_location = geo_utils.parse_lat_lng(kwargs)
        if None in other_location:
            return None
        return func.earth_distance(
            func.ll_to_earth(self.latitude, self.longitude),
            func.ll_to_earth(*other_location),
        )

    def get_attribute(self, attribute: str, default: Any = None):
        if attribute in self.attributes:
            return self.attributes[attribute]
        if self.flex_model and attribute in self.flex_model:
            return self.flex_model[attribute]
        flex_context = self.get_flex_context()
        if attribute in flex_context:
            return flex_context[attribute]
        return default

    def has_attribute(self, attribute: str) -> bool:
        return attribute in self.attributes

    def set_attribute(self, attribute: str, value):
        """Sets the attribute on the GenericAsset, creating it if it does not exist yet."""
        self.attributes[attribute] = value

    def get_flex_context_with_provenance(self) -> dict[str, dict]:
        """Reconstitutes the asset's serialized flex-context, tracking each field's origin in the asset tree.

        Flex-context fields of ancestors that are nearer have priority.
        We return once we collect all flex-context fields or reach the top asset.
        A sensor reference whose sensor was deleted, and which has no default, does not define its field,
        so the field is taken from a farther ancestor, if any, until a new sensor is picked for it.

        :returns: Dictionary mapping each flex-context field name to a dictionary with
                  the field's ``value`` and the ``asset`` (self or the nearest ancestor) that defines it.
        """
        from flexmeasures.data.schemas.scheduling import DBFlexContextSchema
        from flexmeasures.data.schemas.sensors import is_unset_sensor_reference
        from flexmeasures.data.models.planning.devices import INFLEXIBLE_DEVICE_KEYS

        def defines_field(value) -> bool:
            return not (is_unset_sensor_reference(value) and "default" not in value)

        flex_context_field_names = set(DBFlexContextSchema.mapped_schema_keys.values())
        flex_context = {
            field: dict(value=value, asset=self)
            for field, value in (self.flex_context or {}).items()
            if defines_field(value)
        }
        parent_asset = self.parent_asset
        while set(flex_context.keys()) != flex_context_field_names and parent_asset:
            # The inflexible-device keys form one field family: once any of them is
            # defined by a nearer asset, farther ancestors' definitions of the whole
            # family are shadowed, so the deprecated and newer keys never mix across
            # tree levels (mixing is rejected by FlexContextSchema.check_inflexible_devices).
            inflexible_family_defined = any(
                key in flex_context for key in INFLEXIBLE_DEVICE_KEYS
            )
            # An ancestor's flex_context may still be None (e.g. a pending asset
            # created without one, before its column default is applied on flush).
            for field, value in (parent_asset.flex_context or {}).items():
                if field in flex_context or not defines_field(value):
                    continue
                if field in INFLEXIBLE_DEVICE_KEYS and inflexible_family_defined:
                    continue
                flex_context[field] = dict(value=value, asset=parent_asset)
            parent_asset = parent_asset.parent_asset
        return flex_context

    def get_flex_context(self) -> dict:
        """Reconstitutes the asset's serialized flex-context by gathering flex-contexts upwards in the asset tree.

        Flex-context fields of ancestors that are nearer have priority.
        We return once we collect all flex-context fields or reach the top asset.
        """
        return {
            field: entry["value"]
            for field, entry in self.get_flex_context_with_provenance().items()
        }

    def get_flex_model(self) -> dict[int, dict]:
        """Reconstitutes the asset's serialized flex-model by gathering flex-models downwards in the asset tree.

        Recursive function returning a multi-asset flex-model.

        :returns: dictionary with asset IDs as keys and serialized flex-model dicts as values.
        """
        flex_model = {}
        if self.flex_model:
            flex_model[self.id] = dict(asset=self.id, **self.flex_model)
        for child in self.child_assets:
            flex_model = {**flex_model, **child.get_flex_model()}
        return flex_model

    def get_consumption_price_sensor(self):
        """Searches for consumption_price_sensor upwards on the asset tree"""

        from flexmeasures.data.models.time_series import Sensor

        flex_context = self.get_flex_context()
        sensor_id = flex_context.get("consumption-price-sensor")

        if sensor_id is None:
            consumption_price_data = flex_context.get("consumption-price")
            if consumption_price_data:
                sensor_id = consumption_price_data.get("sensor")
        if sensor_id:
            return Sensor.query.get(sensor_id) or None

        if self.parent_asset:
            return self.parent_asset.get_consumption_price_sensor()
        return None

    def get_production_price_sensor(self):
        """Searches for production_price_sensor upwards on the asset tree"""

        from flexmeasures.data.models.time_series import Sensor

        flex_context = self.get_flex_context()
        sensor_id = flex_context.get("production-price-sensor")

        if sensor_id is None:
            production_price_data = flex_context.get("production-price")
            if production_price_data:
                sensor_id = production_price_data.get("sensor")
        if sensor_id:
            return Sensor.query.get(sensor_id) or None
        if self.parent_asset:
            return self.parent_asset.get_production_price_sensor()
        return None

    def get_inflexible_device_sensors(self):
        """
        Searches for inflexible device sensors upwards on the asset tree, across the
        deprecated ``inflexible-device-sensors`` key (bare sensor IDs) and the
        ``inflexible-consumption``/``inflexible-production`` keys (sensor references),
        both top-level and within each nested ``commodities`` entry.
        This search will stop once any sensors are found (will not aggregate towards the top of the tree)
        """

        from flexmeasures.data.models.time_series import Sensor
        from flexmeasures.data.models.planning.devices import INFLEXIBLE_DEVICE_KEYS

        flex_context = self.get_flex_context()
        contexts = [flex_context] + list(flex_context.get("commodities") or [])
        # Need to load inflexible device sensors manually as generic_asset does not get to SQLAlchemy session context.
        sensor_ids = list(
            dict.fromkeys(  # dedupe, preserving order
                entry["sensor"] if isinstance(entry, dict) else entry
                for context in contexts
                for key in INFLEXIBLE_DEVICE_KEYS
                for entry in (context.get(key) or [])
            )
        )
        if sensor_ids:
            sensors = Sensor.query.filter(Sensor.id.in_(sensor_ids)).all()
            return sensors or []
        if self.parent_asset:
            return self.parent_asset.get_inflexible_device_sensors()
        return []

    @property
    def has_power_sensors(self) -> bool:
        """True if at least one power sensor is attached"""
        return any([s.measures_power for s in self.sensors])

    @property
    def has_energy_sensors(self) -> bool:
        """True if at least one energy sensor is attached"""
        return any([s.measures_energy for s in self.sensors])

    def add_annotations(
        self,
        df: pd.DataFrame,
        annotation_type: str,
        commit_transaction: bool = False,
    ):
        """Add a data frame describing annotations to the database, and assign the annotations to this asset."""
        annotations = Annotation.add(df, annotation_type=annotation_type)
        self.annotations += annotations
        db.session.add(self)
        if commit_transaction:
            db.session.commit()

    def search_annotations(
        self,
        annotations_after: datetime | None = None,
        annotations_before: datetime | None = None,
        beliefs_after: datetime | None = None,
        beliefs_before: datetime | None = None,
        source: (
            DataSource | list[DataSource] | int | list[int] | str | list[str] | None
        ) = None,
        annotation_type: str = None,
        include_account_annotations: bool = False,
        as_frame: bool = False,
    ) -> list[Annotation] | pd.DataFrame:
        """Return annotations assigned to this asset, and optionally, also those assigned to the asset's account.

        The returned annotations do not include any annotations on public accounts.

        :param annotations_after: only return annotations that end after this datetime (exclusive)
        :param annotations_before: only return annotations that start before this datetime (exclusive)
        :param beliefs_after: only return annotations recorded after this datetime (exclusive)
        :param beliefs_before: only return annotations recorded before this datetime (inclusive);
                               annotations without a belief time are always returned
        """
        parsed_sources = parse_source_arg(source)
        annotations = db.session.scalars(
            query_asset_annotations(
                asset_id=self.id,
                annotations_after=annotations_after,
                annotations_before=annotations_before,
                beliefs_after=beliefs_after,
                beliefs_before=beliefs_before,
                sources=parsed_sources,
                annotation_type=annotation_type,
            )
        ).all()
        if include_account_annotations and self.owner is not None:
            annotations += self.owner.search_annotations(
                annotations_after=annotations_after,
                annotations_before=annotations_before,
                beliefs_after=beliefs_after,
                beliefs_before=beliefs_before,
                source=source,
            )

        return to_annotation_frame(annotations) if as_frame else annotations

    def count_annotations(
        self,
        annotation_starts_after: datetime | None = None,  # deprecated
        annotations_after: datetime | None = None,
        annotation_ends_before: datetime | None = None,  # deprecated
        annotations_before: datetime | None = None,
        source: (
            DataSource | list[DataSource] | int | list[int] | str | list[str] | None
        ) = None,
        annotation_type: str = None,
    ) -> int:
        """Count the number of annotations assigned to this asset."""

        # todo: deprecate the 'annotation_starts_after' argument in favor of 'annotations_after' (announced v0.11.0)
        annotations_after = tb_utils.replace_deprecated_argument(
            "annotation_starts_after",
            annotation_starts_after,
            "annotations_after",
            annotations_after,
            required_argument=False,
        )

        # todo: deprecate the 'annotation_ends_before' argument in favor of 'annotations_before' (announced v0.11.0)
        annotations_before = tb_utils.replace_deprecated_argument(
            "annotation_ends_before",
            annotation_ends_before,
            "annotations_before",
            annotations_before,
            required_argument=False,
        )

        parsed_sources = parse_source_arg(source)
        query = query_asset_annotations(
            asset_id=self.id,
            annotations_after=annotations_after,
            annotations_before=annotations_before,
            sources=parsed_sources,
            annotation_type=annotation_type,
        )
        return db.session.scalar(select(func.count()).select_from(query.subquery()))

    def chart_sensors(
        self, chart_type: str | None = None
    ) -> list["Sensor"]:  # noqa F821
        """The sensors in this asset's sensors_to_show whose data the given chart type draws.

        These come from the chart type's layout in the registry of asset chart types (see flexmeasures.data.models.charts.chart_types),
        so what chart data loads is what the chart draws.
        For instance, the default chart leaves the graph of charging-session timestamps to the Charge Points chart,
        and the Charge Points chart draws only those timestamps and its two companion graphs.
        Without a chart type, all sensors are returned.

        :param chart_type: name of the chart type (e.g. "default" or "charge-point-sessions"), or None.
        :returns: a unique list of sensors, in the order of the chart type's layout (without a chart type, of sensors_to_show).
        :raises UnknownAssetChartType: if no asset chart type goes by the given name.
        """
        from flexmeasures.data.schemas.generic_assets import SensorsToShowSchema

        sensors_to_show = self.validate_sensors_to_show()
        if chart_type is None:
            return SensorsToShowSchema.flatten(sensors_to_show)
        return get_asset_chart_type(chart_type).sensors(sensors_to_show)

    def chart(
        self,
        chart_type: str = "default",
        event_starts_after: datetime | None = None,
        event_ends_before: datetime | None = None,
        beliefs_after: datetime | None = None,
        beliefs_before: datetime | None = None,
        combine_legend: bool = True,
        source: (
            DataSource | list[DataSource] | int | list[int] | str | list[str] | None
        ) = None,
        include_data: bool = False,
        include_asset_annotations: bool = False,
        include_account_annotations: bool = False,
        dataset_name: str | None = None,
        resolution: str | timedelta | None = None,
        events_occurring_after: datetime | None = None,
        events_occurring_before: datetime | None = None,
        **kwargs,
    ) -> dict:
        """Create a vega-lite chart showing sensor data.

        :param chart_type: name of the chart type, as listed in the registry of asset chart types (ASSET_CHART_TYPES in flexmeasures.data.models.charts.chart_types);
                           the legacy names "chart_for_multiple_sensors" and "chart_for_chargepoint_sessions" are still accepted.
        :param event_starts_after: only return beliefs about events that occur, at least in part, after this datetime: despite the name, the events that end after it (see https://github.com/FlexMeasures/flexmeasures/issues/484); ``events_occurring_after`` is a clearer name for it
        :param event_ends_before: only return beliefs about events that occur, at least in part, before this datetime: despite the name, the events that start before it; ``events_occurring_before`` is a clearer name for it
        :param events_occurring_after: only return beliefs about events that occur, at least in part, after this datetime; a clearer name for ``event_starts_after``, which has this same meaning (see https://github.com/FlexMeasures/flexmeasures/issues/484)
        :param events_occurring_before: only return beliefs about events that occur, at least in part, before this datetime; a clearer name for ``event_ends_before``, which has this same meaning
        :param beliefs_after: only return beliefs formed after this datetime (inclusive)
        :param beliefs_before: only return beliefs formed before this datetime (inclusive)
        :param combine_legend: show a combined legend of all plots below the chart
        :param source: search only beliefs by this source (pass the DataSource, or its name or id) or list of sources
        :param include_data: if True, include data in the chart, or if False, exclude data
        :param include_asset_annotations: if True, add annotation layers (showing annotations on this asset) to each subchart
        :param include_account_annotations: if True, the annotation layers also show annotations on the asset's account
        :param dataset_name: optionally name the dataset used in the chart (the default name is sensor_<id>)
        :param resolution: optionally set the resolution of data being displayed
        :returns: JSON string defining vega-lite chart specs
        :raises UnknownAssetChartType: if no asset chart type goes by the given name
        """
        from flexmeasures.data.schemas.generic_assets import SensorsToShowSchema
        from flexmeasures.data.models.time_series import (
            _resolve_event_window_aliases,
        )

        event_starts_after, event_ends_before = _resolve_event_window_aliases(
            event_starts_after,
            event_ends_before,
            events_occurring_after,
            events_occurring_before,
        )
        processed_sensors_to_show = self.validate_sensors_to_show()
        sensors = SensorsToShowSchema.flatten(processed_sensors_to_show)

        for sensor in sensors:
            sensor.sensor_type = sensor.get_attribute("sensor_type", sensor.name)

        # Set up chart specification
        if dataset_name is None:
            dataset_name = "asset_" + str(self.id)
        if event_starts_after:
            kwargs["event_starts_after"] = event_starts_after
        if event_ends_before:
            kwargs["event_ends_before"] = event_ends_before
        registered_chart_type = get_asset_chart_type(chart_type)
        chart_specs = registered_chart_type.chart_specs(
            sensors_to_show=processed_sensors_to_show,
            dataset_name=dataset_name,
            combine_legend=combine_legend,
            include_annotations=include_asset_annotations
            or include_account_annotations,
            **kwargs,
        )

        if include_data:
            # Get the data of the sensors the chart draws, as chart_data does for this chart type
            data = self.chart_data_json(
                sensors=registered_chart_type.sensors(processed_sensors_to_show),
                event_starts_after=event_starts_after,
                event_ends_before=event_ends_before,
                beliefs_after=beliefs_after,
                beliefs_before=beliefs_before,
                source=source,
                resolution=resolution,
            )
            # Combine chart specs and data
            chart_specs["datasets"] = {
                dataset_name: json.loads(data),
            }

        return chart_specs

    def chart_data_json(
        self,
        sensors: list["Sensor"] | None = None,  # noqa F821
        event_starts_after: datetime | None = None,
        event_ends_before: datetime | None = None,
        **kwargs,
    ) -> str:
        """Return chart data as a JSON string, including synthetic records for fixed-value sensors.

        Fixed-value sensors (negative IDs, derived from flex_model / flex_context
        scalar fields) are not stored in the database. Their constant values are
        instead generated here and merged into the same dataset so the chart can
        render them in the same layer as real sensor data, without any special
        Vega-Lite layer gymnastics.

        This method is the single place where both the ``chart()`` method (when
        ``include_data=True``) and the ``GET …/chart_data`` API endpoint should
        obtain chart data.

        :param sensors:            Sensors to include; defaults to ``validate_sensors_to_show()``.
        :param event_starts_after: Start of the chart window.
        :param event_ends_before:  End of the chart window.
        :param kwargs:             Passed through to ``search_beliefs``.
        :returns:                  JSON string of chart data records.
        """
        from flexmeasures.data.schemas.generic_assets import SensorsToShowSchema

        if sensors is None:
            sensors = SensorsToShowSchema.flatten(self.validate_sensors_to_show())

        real_sensors = [
            s for s in sensors if getattr(s, "id", None) is None or s.id >= 0
        ]
        fixed_value_sensors = [
            s for s in sensors if getattr(s, "id", None) is not None and s.id < 0
        ]

        data = self.search_beliefs(
            sensors=real_sensors,
            as_json=True,
            event_starts_after=event_starts_after,
            event_ends_before=event_ends_before,
            **kwargs,
        )

        if fixed_value_sensors and event_starts_after and event_ends_before:
            # Derive the finest resolution from real sensors. Returns timedelta(0)
            # when there are no real sensors with a positive resolution, which
            # _fixed_value_timestamps_ms treats as "two boundary points only".
            resolution: timedelta | None = determine_minimum_resampling_resolution(
                [
                    s.event_resolution
                    for s in real_sensors
                    if hasattr(s, "event_resolution")
                    and s.event_resolution > timedelta(0)
                ]
            )
            parsed = json.loads(data)

            if isinstance(parsed, dict):
                # compress_json=True path: {"data": [...], "sensors": {...}, "sources": {...}}
                # The UI always uses this path (compress_json=true in the fetch URL).
                records_list = parsed.get("data", [])
                sensors_meta = parsed.get("sensors", {})
                sources_meta = parsed.get("sources", {})

                for sensor in fixed_value_sensors:
                    # Each flex_source (flex-model, flex-context, flex-config) has
                    # its own unique negative ID so chart specs can distinguish them.
                    flex_source = (sensor.attributes or {}).get(
                        "flex_source", "flex-config"
                    )
                    source_id = _FLEX_SOURCE_IDS.get(flex_source, -3)
                    records_list.extend(
                        _generate_fixed_value_records_compressed(
                            sensor,
                            event_starts_after,
                            event_ends_before,
                            resolution,
                            source_id=source_id,
                        )
                    )
                    # Add sensor metadata keyed by sensor id (as string, matching
                    # the compress_json format used for real sensors).
                    as_dict = getattr(sensor, "_as_dict_override", {}) or {}
                    sensors_meta[str(sensor.id)] = {
                        "name": as_dict.get("name", sensor.name),
                        "unit": as_dict.get("sensor_unit", sensor.unit),
                        # Fixed-value sensors are instantaneous (0), so the chart
                        # renders their row with linear interpolation like Vega-Lite.
                        "event_resolution": as_dict.get(
                            "event_resolution",
                            typical_length(sensor.event_resolution).total_seconds(),
                        ),
                        "description": as_dict.get("description", sensor.name),
                        "asset_id": as_dict.get("asset_id"),
                        "asset_description": as_dict.get("asset_description", ""),
                    }
                    # Register source metadata once per unique flex_source.
                    if str(source_id) not in sources_meta:
                        sources_meta[str(source_id)] = _fixed_value_source_dict(
                            flex_source
                        )

                parsed["data"] = records_list
                parsed["sensors"] = sensors_meta
                parsed["sources"] = sources_meta
                return json.dumps(parsed)
            else:
                # compress_json=False path: plain list of records
                for sensor in fixed_value_sensors:
                    parsed.extend(
                        _generate_fixed_value_records(
                            sensor, event_starts_after, event_ends_before, resolution
                        )
                    )
                return json.dumps(parsed)

        return data

    def search_beliefs(  # noqa C901
        self,
        sensors: list["Sensor"] | None = None,  # noqa F821
        event_starts_after: datetime | None = None,
        event_ends_before: datetime | None = None,
        beliefs_after: datetime | None = None,
        beliefs_before: datetime | None = None,
        horizons_at_least: timedelta | None = None,
        horizons_at_most: timedelta | None = None,
        source: (
            DataSource | list[DataSource] | int | list[int] | str | list[str] | None
        ) = None,
        source_account_ids: int | list[int] | None = None,
        use_latest_version_per_event: bool = True,
        most_recent_beliefs_only: bool = True,
        most_recent_events_only: bool = False,
        as_json: bool = False,
        compress_json: bool = False,
        resolution: timedelta | None = None,
        events_occurring_after: datetime | None = None,
        events_occurring_before: datetime | None = None,
    ) -> BeliefsDataFrame | str:
        """Search all beliefs about events for all sensors of this asset

        If you don't set any filters, you get the most recent beliefs about all events.

        :param sensors: only return beliefs about events registered by these sensors
        :param event_starts_after: only return beliefs about events that occur, at least in part, after this datetime: despite the name, the events that end after it (see https://github.com/FlexMeasures/flexmeasures/issues/484); ``events_occurring_after`` is a clearer name for it
        :param event_ends_before: only return beliefs about events that occur, at least in part, before this datetime: despite the name, the events that start before it; ``events_occurring_before`` is a clearer name for it
        :param events_occurring_after: only return beliefs about events that occur, at least in part, after this datetime; a clearer name for ``event_starts_after``, which has this same meaning (see https://github.com/FlexMeasures/flexmeasures/issues/484)
        :param events_occurring_before: only return beliefs about events that occur, at least in part, before this datetime; a clearer name for ``event_ends_before``, which has this same meaning
        :param beliefs_after: only return beliefs formed after this datetime (inclusive)
        :param beliefs_before: only return beliefs formed before this datetime (inclusive)
        :param horizons_at_least: only return beliefs with a belief horizon equal or greater than this timedelta (for example, use timedelta(0) to get ante knowledge time beliefs)
        :param horizons_at_most: only return beliefs with a belief horizon equal or less than this timedelta (for example, use timedelta(0) to get post knowledge time beliefs)
        :param source: search only beliefs by this source (pass the DataSource, or its name or id) or list of sources
        :param source_account_ids: Optional account ID (or list thereof) to query only sources linked to specific accounts
        :param use_latest_version_per_event: only return the belief from the latest version of a source, for each event
        :param most_recent_events_only: only return (post knowledge time) beliefs for the most recent event (maximum event start)
        :param as_json: return beliefs in JSON format (e.g. for use in charts) rather than as BeliefsDataFrame
        :param compress_json: return beliefs, sensors and sources as separate datasets to be used for lookups
        :param resolution: optionally set the resolution of data being displayed
        :returns: dictionary of BeliefsDataFrames or JSON string (if as_json is True)
        """
        from flexmeasures.data.models.time_series import (
            TimedBelief,
            _resolve_event_window_aliases,
        )

        event_starts_after, event_ends_before = _resolve_event_window_aliases(
            event_starts_after,
            event_ends_before,
            events_occurring_after,
            events_occurring_before,
        )

        if sensors is None:
            sensors = self.sensors

        _, factors = find_smallest_common_unit(
            list(set([sensor.unit for sensor in sensors]))
        )

        # One search call for all sensors, so source criteria are parsed only once
        bdf_dict = (
            TimedBelief.search(
                sensors=list(sensors),
                event_starts_after=event_starts_after,
                event_ends_before=event_ends_before,
                beliefs_after=beliefs_after,
                beliefs_before=beliefs_before,
                horizons_at_least=horizons_at_least,
                horizons_at_most=horizons_at_most,
                source=source,
                source_account_ids=source_account_ids,
                use_latest_version_per_event=use_latest_version_per_event,
                most_recent_beliefs_only=most_recent_beliefs_only,
                most_recent_events_only=most_recent_events_only,
                one_deterministic_belief_per_event_per_source=True,
                resolution=resolution,
                sum_multiple=False,
            )
            if sensors
            else {}
        )
        if as_json and not compress_json:
            from flexmeasures.data.services.time_series import simplify_index

            if sensors:
                if resolution is not None:
                    minimum_resampling_resolution = resolution
                else:
                    minimum_resampling_resolution = (
                        determine_minimum_resampling_resolution(
                            [bdf.event_resolution for bdf in bdf_dict.values()]
                        )
                    )
                dfs = []
                for sensor, bdf in bdf_dict.items():
                    if bdf.event_resolution > timedelta(0):
                        bdf = bdf.resample_events(minimum_resampling_resolution)
                    bdf["belief_horizon"] = bdf.belief_horizons.to_numpy()
                    df = simplify_index(
                        bdf,
                        index_levels_to_columns=(
                            ["source"]
                            if most_recent_beliefs_only
                            else ["belief_time", "source"]
                        ),
                    )

                    # Convert event values recording seconds to datetimes
                    # todo: invalid assumption for sensors measuring durations
                    if sensor.unit == "s":
                        time_mask = df["event_value"].notna()
                        time_values = df.loc[time_mask, "event_value"]
                        df["event_value"] = df["event_value"].astype(
                            f"datetime64[ns, {self.timezone}]"
                        )
                        df.loc[time_mask, "event_value"] = (
                            pd.to_datetime(time_values, unit="s", origin="unix")
                            .dt.tz_localize("UTC")
                            .dt.tz_convert(self.timezone)
                        )

                    df["sensor"] = sensor  # or some JSONifiable representation
                    df["sensor_unit"] = sensor.unit
                    df["scale_factor"] = factors[sensor.unit]
                    dfs.append(df.reset_index())
                df = pd.concat(dfs)
            else:
                df = simplify_index(
                    BeliefsDataFrame(),
                    index_levels_to_columns=(
                        ["source"]
                        if most_recent_beliefs_only
                        else ["belief_time", "source"]
                    ),
                )
                df["sensor"] = {}  # ensure the same columns as a non-empty frame
            df = df.reset_index()

            # Map all sensors and sources to their dictionary representations
            df["sensor"] = df["sensor"].map(
                {sensor: sensor.as_dict for sensor in df["sensor"].unique()}
            )
            df["source"] = df["source"].map(
                {source: source.as_dict for source in df["source"].unique()}
            )

            return with_epoch_milliseconds(df).to_json(orient="records")
        elif as_json and compress_json:
            from flexmeasures.data.services.time_series import simplify_index

            if sensors:
                if resolution is not None:
                    minimum_resampling_resolution = resolution
                else:
                    minimum_resampling_resolution = (
                        determine_minimum_resampling_resolution(
                            [bdf.event_resolution for bdf in bdf_dict.values()]
                        )
                    )

                sensors_metadata = {}
                sources_metadata = {}
                all_source_objs = set()

                # Collect all unique sources first
                for sensor, bdf in bdf_dict.items():
                    if not bdf.empty and "source" in bdf.index.names:
                        all_source_objs.update(
                            bdf.index.get_level_values("source").unique()
                        )

                # Build source metadata once
                for source_obj in all_source_objs:
                    if hasattr(source_obj, "id"):
                        source_dict = source_obj.as_dict
                        sources_metadata[source_obj.id] = {
                            "name": source_dict.get("name", ""),
                            "model": source_dict.get("model", ""),
                            "version": source_dict.get("version", ""),
                            "type": source_dict.get("type", "other"),
                            "raw_type": source_dict.get("raw_type", ""),
                            "display_type": source_dict.get(
                                "display_type", source_dict.get("type", "other")
                            ),
                            "description": source_dict.get("description", ""),
                        }

                all_records = []

                for sensor, bdf in bdf_dict.items():
                    if bdf.empty:
                        continue

                    # Build metadata lookup table for this sensor
                    sensor_dict = sensor.as_dict
                    sensors_metadata[sensor.id] = {
                        "name": sensor_dict.get("name", ""),
                        "unit": sensor_dict.get("unit", sensor.unit),
                        "event_resolution": sensor_dict.get(
                            "event_resolution",
                            typical_length(sensor.event_resolution).total_seconds(),
                        ),
                        "description": sensor_dict.get("description", ""),
                        "asset_id": sensor_dict.get(
                            "asset_id", getattr(sensor, "generic_asset_id", None)
                        ),
                        "asset_description": sensor_dict.get("asset_description", ""),
                        **sensor.calendar,
                    }

                    if bdf.event_resolution > timedelta(0):
                        bdf = bdf.resample_events(minimum_resampling_resolution)
                    bdf["belief_horizon"] = bdf.belief_horizons.to_numpy()
                    df = simplify_index(
                        bdf,
                        index_levels_to_columns=(
                            ["source"]
                            if most_recent_beliefs_only
                            else ["belief_time", "source"]
                        ),
                    ).reset_index()

                    # VECTORIZED PROCESSING instead of for loops for speed
                    # Convert timestamps to milliseconds vectorized,
                    # from nanoseconds, which pandas 3 no longer uses by default.
                    event_start_ms = (
                        df["event_start"].dt.as_unit("ns").astype("int64") // 1_000_000
                    ).astype(int)

                    # Create base records using DataFrame operations
                    base_records = {
                        "ts": event_start_ms.tolist(),
                        "sid": [sensor.id] * len(df),
                        "val": df["event_value"].tolist(),
                        "sf": [factors.get(sensor.unit, 1.0)] * len(df),
                    }

                    # Add source IDs if available
                    if "source" in df.columns:
                        source_codes, unique_sources = pd.factorize(df["source"])
                        unique_source_ids = [
                            source_obj.id if hasattr(source_obj, "id") else None
                            for source_obj in unique_sources
                        ]
                        base_records["src"] = [
                            unique_source_ids[code] if code >= 0 else None
                            for code in source_codes
                        ]

                    # Add belief horizons if available (in milliseconds)
                    if "belief_horizon" in df.columns:
                        bh_values = df["belief_horizon"]
                        bh_mask = bh_values.notna().to_numpy()
                        bh_ms = truncated_integer_epochs(
                            bh_values.to_numpy(dtype="timedelta64[ns]").view("int64"),
                            1_000_000,
                        )
                        base_records["bh"] = [
                            int(value) if keep else None
                            for value, keep in zip(bh_ms, bh_mask)
                        ]

                    # Add belief times if needed (in milliseconds)
                    if not most_recent_beliefs_only and "belief_time" in df.columns:
                        bt_values = df["belief_time"]
                        bt_mask = bt_values.notna().to_numpy()
                        bt_ms = truncated_integer_epochs(
                            bt_values.to_numpy(dtype="datetime64[ns]").view("int64"),
                            1_000_000,
                        )
                        base_records["bt"] = [
                            int(value) if keep else None
                            for value, keep in zip(bt_ms, bt_mask)
                        ]

                    # Convert to list of dictionaries
                    record_keys = list(base_records)
                    for row_values in zip(*base_records.values()):
                        all_records.append(dict(zip(record_keys, row_values)))

                return json.dumps(
                    {
                        "data": all_records,
                        "sensors": sensors_metadata,
                        "sources": sources_metadata,
                    }
                )
            else:
                return json.dumps({"data": [], "sensors": {}, "sources": {}})

        return bdf_dict

    @property
    def timezone(
        self,
    ) -> str:
        """Timezone relevant to the asset.

        If a timezone is not given as an attribute of the asset, it is taken from one of its sensors.
        """
        if self.has_attribute("timezone"):
            return self.get_attribute("timezone")
        if self.sensors:
            return self.sensors[0].timezone
        return "UTC"

    @property
    def timerange(self) -> dict[str, datetime]:
        """Time range for which sensor data exists.

        :returns: dictionary with start and end,
            for example:
                {
                    'start': datetime.datetime(2020, 12, 3, 14, 0, tzinfo=pytz.utc),
                    'end': datetime.datetime(2020, 12, 3, 14, 30, tzinfo=pytz.utc)
                }
        """
        return self.get_timerange(self.sensors)

    @property
    def timerange_of_sensors_to_show(self) -> dict[str, datetime]:
        """Time range for which sensor data exists, for sensors to show.

        :returns: dictionary with start and end,
            for example:
                {
                    'start': datetime.datetime(2020, 12, 3, 14, 0, tzinfo=pytz.utc),
                    'end': datetime.datetime(2020, 12, 3, 14, 30, tzinfo=pytz.utc)
                }
        """
        return self.get_timerange(self.validate_sensors_to_show())

    @classmethod
    def get_timerange(cls, sensors: list["Sensor"]) -> dict[str, datetime]:  # noqa F821
        """Time range for which sensor data exists.

        :param sensors: sensors to check
        :returns: dictionary with start and end,
            for example:
                {
                    'start': datetime.datetime(2020, 12, 3, 14, 0, tzinfo=pytz.utc),
                    'end': datetime.datetime(2020, 12, 3, 14, 30, tzinfo=pytz.utc)
                }
        """
        from flexmeasures.data.schemas.generic_assets import SensorsToShowSchema

        sensor_ids = [s.id for s in SensorsToShowSchema.flatten(sensors)]
        start, end = get_timerange(sensor_ids)
        return dict(start=start, end=end)

    def set_inflexible_sensors(self, inflexible_sensor_ids: list[int]) -> None:
        """Set inflexible sensors for this asset.

        :param inflexible_sensor_ids: list of sensor ids
        """
        from flexmeasures.data.models.time_series import Sensor

        # -1 choice corresponds to "--Select sensor id--" which means no sensor is selected
        # and all linked sensors should be unlinked
        if len(inflexible_sensor_ids) == 1 and inflexible_sensor_ids[0] == -1:
            self.inflexible_device_sensors = []
        else:
            self.inflexible_device_sensors = Sensor.query.filter(
                Sensor.id.in_(inflexible_sensor_ids)
            ).all()
        db.session.add(self)

    def find_site_asset(self) -> GenericAsset | None:
        """Find the site asset for this asset, if it exists.

        The site asset is the highest ancestor asset without a parent.
        """
        if self.parent_asset is None:
            return self
        return self.parent_asset.find_site_asset()


def create_generic_asset(generic_asset_type: str, **kwargs) -> GenericAsset:
    """Create a GenericAsset and assigns it an id.

    :param generic_asset_type: "asset", "market" or "weather_sensor"
    :param kwargs:              should have values for keys "name", and:
                                - "asset_type_name" or "asset_type" when generic_asset_type is "asset"
                                - "market_type_name" or "market_type" when generic_asset_type is "market"
                                - "weather_sensor_type_name" or "weather_sensor_type" when generic_asset_type is "weather_sensor"
                                - alternatively, "sensor_type" is also fine
    :returns:                   the created GenericAsset
    """
    asset_type_name = kwargs.pop(f"{generic_asset_type}_type_name", None)
    if asset_type_name is None:
        if f"{generic_asset_type}_type" in kwargs:
            asset_type_name = kwargs.pop(f"{generic_asset_type}_type").name
        else:
            asset_type_name = kwargs.pop("sensor_type").name
    generic_asset_type = db.session.execute(
        select(GenericAssetType).filter_by(name=asset_type_name)
    ).scalar_one_or_none()
    if generic_asset_type is None:
        raise ValueError(f"Cannot find GenericAssetType {asset_type_name} in database.")

    new_generic_asset = GenericAsset(
        name=kwargs["name"],
        generic_asset_type_id=generic_asset_type.id,
        attributes=kwargs["attributes"] if "attributes" in kwargs else {},
    )
    for arg in ("latitude", "longitude", "account_id"):
        if arg in kwargs:
            setattr(new_generic_asset, arg, kwargs[arg])
    db.session.add(new_generic_asset)
    db.session.flush()  # generates the pkey for new_generic_asset

    return new_generic_asset


def assets_share_location(assets: list[GenericAsset]) -> bool:
    """
    Return True if all assets in this list are located on the same spot.
    TODO: In the future, we might soften this to compare if assets are in the same "housing" or "site".
    """
    if not assets:
        return True
    return all([a.location == assets[0].location for a in assets])


def get_bounding_box_of_assets(
    user: User | None,
) -> tuple[tuple[float, float], tuple[float, float]]:
    """
    Compute the bounding box covering all assets of the user's account,
    correctly handling antimeridian crossings.
    """
    if user is None:
        user = current_user

    # ORM query to fetch all lat/lng values
    stmt = select(GenericAsset.latitude, GenericAsset.longitude).where(
        and_(
            GenericAsset.account_id == user.account_id,
            GenericAsset.latitude.isnot(None),
            GenericAsset.longitude.isnot(None),
        )
    )

    results = db.session.execute(stmt).all()
    if not results:
        return current_app.config["FLEXMEASURES_DEFAULT_BOUNDING_BOX"]

    def normalize_lng(lng: float) -> float:
        """Wrap longitude to [-180, 180)"""
        return ((lng + 180) % 360) - 180

    lats = [row.latitude for row in results]
    lngs = [normalize_lng(row.longitude) for row in results]

    min_lat, max_lat = min(lats), max(lats)

    sorted_lngs = sorted(lngs)
    normal_span = sorted_lngs[-1] - sorted_lngs[0]
    wrap_span = (sorted_lngs[0] + 360) - sorted_lngs[-1]

    if wrap_span < normal_span:
        # Wrapping eastward is shorter
        min_lng, max_lng = sorted_lngs[-1], sorted_lngs[0] + 360
    else:
        min_lng, max_lng = sorted_lngs[0], sorted_lngs[-1]

    return (
        (min_lat, normalize_lng(min_lng)),
        (max_lat, normalize_lng(max_lng)),
    )
