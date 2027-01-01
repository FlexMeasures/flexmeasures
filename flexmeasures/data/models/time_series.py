from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Type
from datetime import datetime as datetime_type, timedelta
from functools import cached_property
import json
from packaging.version import Version
from flask import current_app

import numpy as np
import pandas as pd
from sqlalchemy import event, exists, select, text as sa_text
from sqlalchemy.ext.declarative import declared_attr
from sqlalchemy.ext.mutable import MutableDict
from sqlalchemy.schema import UniqueConstraint
from sqlalchemy import inspect
from sqlalchemy.dialects.postgresql import JSONB
import timely_beliefs as tb
from timely_beliefs import NominalDuration
from timely_beliefs.beliefs.materialized_views import get_most_recent_beliefs_mview
from timely_beliefs.beliefs.probabilistic_utils import get_median_belief
import timely_beliefs.utils as tb_utils
from timely_beliefs.utils import subtract_resolution

from flexmeasures.auth.policy import AuthModelMixin, ACCOUNT_ADMIN_ROLE, CONSULTANT_ROLE
from flexmeasures.data import db
from flexmeasures.data.models.legacy_migration_utils import upgrade_value
from flexmeasures.data.models.data_sources import keep_latest_version, source_family
from flexmeasures.data.models.parsing_utils import (
    parse_source_arg,
    parse_source_arg_per_entry,
)
from flexmeasures.data.services.annotations import prepare_annotations_for_chart
from flexmeasures.data.services.timerange import get_timerange
from flexmeasures.data.queries.utils import get_source_criteria
from flexmeasures.data.services.time_series import (
    aggregate_values,
    unique_sources,
)
from flexmeasures.utils.entity_address_utils import (
    EntityAddressException,
    build_entity_address,
)
from flexmeasures.utils.time_utils import (
    truncated_integer_epochs,
    typical_length,
    with_epoch_milliseconds,
)
from flexmeasures.utils.unit_utils import (
    is_energy_unit,
    is_power_unit,
    is_energy_price_unit,
)
from flexmeasures.data.models.annotations import (
    Annotation,
    SensorAnnotationRelationship,
    to_annotation_frame,
)
from flexmeasures.data.models.charts import chart_type_to_chart_specs
from flexmeasures.data.models.data_sources import DataSource, SensorDataSource
from flexmeasures.data.models.generic_assets import GenericAsset
from flexmeasures.data.models.validation_utils import check_required_attributes
from flexmeasures.data.queries.annotations import filter_by_belief_time
from flexmeasures.data.queries.sensors import query_sensors_by_proximity
from flexmeasures.utils.coding_utils import OrderByIdMixin
from flexmeasures.utils.geo_utils import parse_lat_lng


def _resolve_event_window_aliases(
    event_starts_after: datetime_type | None,
    event_ends_before: datetime_type | None,
    events_occurring_after: datetime_type | None,
    events_occurring_before: datetime_type | None,
) -> tuple[datetime_type | None, datetime_type | None]:
    """Take ``events_occurring_after`` and ``events_occurring_before`` as clearer names for ``event_starts_after`` and ``event_ends_before``.

    Despite their names, the old parameters select events that *end* after and *start* before the given times
    (a workaround for https://github.com/FlexMeasures/flexmeasures/issues/484), so that, for instance, an hourly event
    that started at 09:00 still counts at 09:10 when asking for events after 09:00 minus an hour.
    The new names say what they do: events that occur, at least in part, after (or before) the given time.
    They have exactly the same meaning as the old ones, which keep working.

    :raises ValueError: if both names are given for the same bound
    """
    if events_occurring_after is not None:
        if event_starts_after is not None:
            raise ValueError(
                "Pass either events_occurring_after or event_starts_after, not both."
            )
        event_starts_after = events_occurring_after
    if events_occurring_before is not None:
        if event_ends_before is not None:
            raise ValueError(
                "Pass either events_occurring_before or event_ends_before, not both."
            )
        event_ends_before = events_occurring_before
    return event_starts_after, event_ends_before


class Sensor(db.Model, tb.SensorDBMixin, AuthModelMixin, OrderByIdMixin):
    """A sensor measures events."""

    attributes = db.Column(MutableDict.as_mutable(JSONB), nullable=False, default={})

    generic_asset_id = db.Column(
        db.Integer,
        db.ForeignKey("generic_asset.id", ondelete="CASCADE"),
        nullable=False,
    )
    generic_asset = db.relationship(
        "GenericAsset",
        foreign_keys=[generic_asset_id],
        backref=db.backref(
            "sensors",
            lazy=True,
            cascade="all, delete-orphan",
            passive_deletes=True,
            order_by="Sensor.id",  # creation order, so that sensors[0] does not depend on the physical row order the database returns
        ),
    )
    annotations = db.relationship(
        "Annotation",
        secondary="annotations_sensors",
        order_by="Annotation.id",
        backref=db.backref("sensors", lazy="dynamic", order_by="Sensor.id"),
    )

    def get_path(self, separator: str = ">"):
        return (
            f"{self.generic_asset.get_path(separator=separator)}{separator}{self.name}"
        )

    def __init__(
        self,
        name: str,
        generic_asset: GenericAsset | None = None,
        generic_asset_id: int | None = None,
        attributes: dict | None = None,
        **kwargs,
    ):
        assert (generic_asset is None) ^ (
            generic_asset_id is None
        ), "Either generic_asset_id or generic_asset must be set."
        tb.SensorDBMixin.__init__(self, name, **kwargs)
        tb_utils.remove_class_init_kwargs(tb.SensorDBMixin, kwargs)
        if generic_asset is not None:
            kwargs["generic_asset"] = generic_asset
        else:
            kwargs["generic_asset_id"] = generic_asset_id
        if attributes is not None:
            kwargs["attributes"] = attributes
        else:
            # Otherwise, the attributes only default to {} when flushing/committing to the db
            kwargs["attributes"] = {}
        db.Model.__init__(self, **kwargs)

        # For backwards compatibility, when setting attributes that served as flex-model fields,
        # move them to the flex_context of the sensor's asset (and don't store them as attributes)
        from flexmeasures.data.schemas.scheduling.storage import (
            DBStorageFlexModelSchema,
        )

        to_delete = []
        for attribute in self.attributes:
            for field in DBStorageFlexModelSchema().fields.values():
                if attribute == field.metadata.get("deprecated field"):
                    if self.generic_asset is None:
                        self.generic_asset = db.session.get(
                            GenericAsset, self.generic_asset_id
                        )
                    # Move the attribute to the flex_model db column
                    new_value = upgrade_value(attribute, self.attributes[attribute])
                    if field.data_key in self.generic_asset.flex_model:
                        if self.generic_asset.flex_model[field.data_key] == new_value:
                            current_app.logger.warning(
                                f"Attribute {attribute} of sensor {self.name} was moved to its asset's flex-model under the {field.data_key} field, but note that it was already set to the same value."
                            )
                        else:
                            raise ValueError(
                                f"Cannot move attribute {attribute} of sensor {self.name} to its asset's flex-model, because the {field.data_key} field is already set to something else."
                            )
                    self.generic_asset.flex_model[field.data_key] = new_value
                    # Remove the original attribute
                    current_app.logger.warning(
                        f"Attribute {attribute} of sensor {self.name} was moved to its asset's flex-model under the {field.data_key} field."
                    )
                    to_delete.append(attribute)
        for attr in to_delete:
            del self.attributes[attr]

    __table_args__ = (
        UniqueConstraint(
            "name",
            "generic_asset_id",
            name="sensor_name_generic_asset_id_key",
        ),
    )

    def __acl__(self):
        """
        We allow reading to whoever can read the asset.
        Editing is left to account admins and consultants.
        Members may delete a sensor that holds no data; deleting data is left to account admins and consultants.
        Everyone in the account and its consultant can add beliefs.
        """
        post_data_access = [
            f"account:{self.generic_asset.account_id}",
            (
                (
                    f"consultancy-of:{self.generic_asset.owner.id}",
                    f"role:{CONSULTANT_ROLE}",
                )
                if self.generic_asset.owner is not None
                else ()
            ),
        ]
        manage_sensor_access = [
            (
                f"account:{self.generic_asset.account_id}",
                f"role:{ACCOUNT_ADMIN_ROLE}",
            ),
            (
                (
                    f"consultancy-of:{self.generic_asset.owner.id}",
                    f"role:{CONSULTANT_ROLE}",
                )
                if self.generic_asset.owner is not None
                else ()
            ),
        ]
        return {
            "read": self.generic_asset.__acl__()["read"],
            "post-data": post_data_access,
            "trigger-schedules": post_data_access,
            "trigger-forecasts": post_data_access,
            "annotate": post_data_access,
            # PATCH can change units and resolution, so field editing remains limited to account admins and consultants.
            "edit-sensors": manage_sensor_access,
            "delete-data": manage_sensor_access,
            # Compatibility for callers still checking broad CRUD permissions.
            "create-children": post_data_access,
            "update": manage_sensor_access,
            "delete": manage_sensor_access,
        }

    @property
    def asset(self) -> GenericAsset:
        return self.generic_asset

    @property
    def asset_id(self) -> int:
        return self.generic_asset_id

    @property
    def entity_address(self) -> str:
        """Deprecated. Entity addresses will not be supported in future releases."""
        try:
            return build_entity_address(dict(sensor_id=self.id), "sensor")
        except EntityAddressException as eae:
            current_app.logger.warn(
                f"Problems generating entity address for sensor {self}: {eae}"
            )
            return "no entity address available"

    @property
    def location(self) -> tuple[float, float] | None:
        location = (self.get_attribute("latitude"), self.get_attribute("longitude"))
        if None not in location:
            return location

    @property
    def measures_power(self) -> bool:
        """True if this sensor's unit is measuring power"""
        return is_power_unit(self.unit)

    @property
    def measures_energy(self) -> bool:
        """True if this sensor's unit is measuring energy"""
        return is_energy_unit(self.unit)

    @property
    def measures_energy_price(self) -> bool:
        """True if this sensors' unit is measuring energy prices"""
        return is_energy_price_unit(self.unit)

    @property
    def is_strictly_non_positive(self) -> bool:
        """Return True if this sensor strictly records non-positive values."""
        return self.get_attribute("is_consumer", False) and not self.get_attribute(
            "is_producer", True
        )

    @property
    def is_strictly_non_negative(self) -> bool:
        """Return True if this sensor strictly records non-negative values."""
        return self.get_attribute("is_producer", False) and not self.get_attribute(
            "is_consumer", True
        )

    @property
    def has_data_generator(self):
        for source in self.data_sources:
            if "data_generator" in source.attributes:
                return True
        return False

    def get_attribute(self, attribute: str, default: Any = None) -> Any:
        """Looks for the attribute on the Sensor.
        If not found, looks for the attribute on the Sensor's GenericAsset.
        If not found, returns the default.
        """
        if hasattr(self, attribute):
            return getattr(self, attribute)
        if attribute in self.attributes:
            return self.attributes[attribute]
        if hasattr(self.generic_asset, attribute):
            return getattr(self.generic_asset, attribute)
        asset_value = self.generic_asset.get_attribute(attribute)
        if asset_value is not None:
            return asset_value

        return default

    def has_attribute(self, attribute: str) -> bool:
        return (
            attribute in self.attributes or attribute in self.generic_asset.attributes
        )

    def set_attribute(self, attribute: str, value):
        """Sets the attribute on the Sensor itself, creating it if it does not exist yet.

        If the GenericAsset has the same attribute, the Sensor's value takes precedence over it from then on.
        Note that :meth:`get_attribute` first looks for a Sensor property or column of that name,
        so an attribute named like one (e.g. ``name`` or ``unit``) is stored, but never read back.
        """
        self.attributes[attribute] = value

    def check_required_attributes(
        self,
        attributes: list[str | tuple[str, Type | tuple[Type, ...]]],
    ):
        """Raises if any attribute in the list of attributes is missing, or has the wrong type.

        :param attributes: List of either an attribute name or a tuple of an attribute name and its allowed type
                           (the allowed type may also be a tuple of several allowed types)
        """
        check_required_attributes(self, attributes)

    def latest_state(
        self,
        source: (
            DataSource | list[DataSource] | int | list[int] | str | list[str] | None
        ) = None,
    ) -> tb.BeliefsDataFrame:
        """Search the most recent event for this sensor, and return the most recent ex-post belief.

        :param source: search only beliefs by this source (pass the DataSource, or its name or id) or list of sources. Where a list is given, its order says which source to prefer for an event that several of them report.
        """
        return self.search_beliefs(
            horizons_at_most=timedelta(0),
            source=source,
            most_recent_beliefs_only=True,
            most_recent_events_only=True,
            one_deterministic_belief_per_event=True,
        )

    def search_annotations(
        self,
        annotation_starts_after: datetime_type | None = None,  # deprecated
        annotations_after: datetime_type | None = None,
        annotation_ends_before: datetime_type | None = None,  # deprecated
        annotations_before: datetime_type | None = None,
        beliefs_after: datetime_type | None = None,
        beliefs_before: datetime_type | None = None,
        source: (
            DataSource | list[DataSource] | int | list[int] | str | list[str] | None
        ) = None,
        include_asset_annotations: bool = False,
        include_account_annotations: bool = False,
        as_frame: bool = False,
    ) -> list[Annotation] | pd.DataFrame:
        """Return annotations assigned to this sensor, and optionally, also those assigned to the sensor's asset and the asset's account.

        :param annotations_after: only return annotations that end after this datetime (exclusive)
        :param annotations_before: only return annotations that start before this datetime (exclusive)
        :param beliefs_after: only return annotations recorded after this datetime (exclusive)
        :param beliefs_before: only return annotations recorded before this datetime (inclusive);
                               annotations without a belief time are always returned
        """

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
        query = (
            select(Annotation)
            .join(SensorAnnotationRelationship)
            .filter(
                SensorAnnotationRelationship.sensor_id == self.id,
                SensorAnnotationRelationship.annotation_id == Annotation.id,
            )
        )
        if annotations_after is not None:
            query = query.filter(
                Annotation.end > annotations_after,
            )
        if annotations_before is not None:
            query = query.filter(
                Annotation.start < annotations_before,
            )
        query = filter_by_belief_time(query, beliefs_after, beliefs_before)
        if parsed_sources:
            query = query.filter(
                Annotation.source.in_(parsed_sources),
            )
        annotations = db.session.scalars(query).all()
        if include_asset_annotations:
            annotations += self.generic_asset.search_annotations(
                annotations_after=annotations_after,
                annotations_before=annotations_before,
                beliefs_after=beliefs_after,
                beliefs_before=beliefs_before,
                source=source,
            )
        if include_account_annotations:
            annotations += self.generic_asset.owner.search_annotations(
                annotations_after=annotations_after,
                annotations_before=annotations_before,
                beliefs_after=beliefs_after,
                beliefs_before=beliefs_before,
                source=source,
            )

        return to_annotation_frame(annotations) if as_frame else annotations

    def search_beliefs(  # noqa: C901
        self,
        event_starts_after: datetime_type | None = None,
        event_ends_before: datetime_type | None = None,
        beliefs_after: datetime_type | None = None,
        beliefs_before: datetime_type | None = None,
        horizons_at_least: timedelta | None = None,
        horizons_at_most: timedelta | None = None,
        source: (
            DataSource | list[DataSource] | int | list[int] | str | list[str] | None
        ) = None,
        user_source_ids: int | list[int] | None = None,
        source_account_ids: int | list[int] | None = None,
        source_types: list[str] | None = None,
        exclude_source_types: list[str] | None = None,
        use_latest_version_per_event: bool = True,
        most_recent_beliefs_only: bool = True,
        most_recent_events_only: bool = False,
        most_recent_only: bool = False,
        one_deterministic_belief_per_event: bool = False,
        one_deterministic_belief_per_event_per_source: bool = False,
        as_json: bool = False,
        compress_json: bool = False,
        resolution: str | timedelta | None = None,
        events_occurring_after: datetime_type | None = None,
        events_occurring_before: datetime_type | None = None,
    ) -> tb.BeliefsDataFrame | str:
        """Search all beliefs about events for this sensor.

        If you don't set any filters, you get the most recent beliefs about all events.

        :param event_starts_after: only return beliefs about events that occur, at least in part, after this datetime: despite the name, the events that end after it (see https://github.com/FlexMeasures/flexmeasures/issues/484); ``events_occurring_after`` is a clearer name for it
        :param event_ends_before: only return beliefs about events that occur, at least in part, before this datetime: despite the name, the events that start before it; ``events_occurring_before`` is a clearer name for it
        :param events_occurring_after: only return beliefs about events that occur, at least in part, after this datetime; a clearer name for ``event_starts_after``, which has this same meaning (see https://github.com/FlexMeasures/flexmeasures/issues/484)
        :param events_occurring_before: only return beliefs about events that occur, at least in part, before this datetime; a clearer name for ``event_ends_before``, which has this same meaning
        :param beliefs_after: only return beliefs formed after this datetime (inclusive)
        :param beliefs_before: only return beliefs formed before this datetime (inclusive)
        :param horizons_at_least: only return beliefs with a belief horizon equal or greater than this timedelta (for example, use timedelta(0) to get ante knowledge time beliefs)
        :param horizons_at_most: only return beliefs with a belief horizon equal or less than this timedelta (for example, use timedelta(0) to get post knowledge time beliefs)
        :param source: search only beliefs by this source (pass the DataSource, or its name or id) or list of sources. Without this set and a most recent parameter used (see below), the results can be of any source. Where a list is given, its order says which source to prefer for an event that several of them report, which matters when asking for one deterministic belief per event.
        :param user_source_ids: Optional list of user source ids to query only specific user sources
        :param source_account_ids: Optional account ID (or list thereof) to query only sources linked to specific accounts
        :param source_types: Optional list of source type names to query only specific source types *
        :param exclude_source_types: Optional list of source type names to exclude specific source types *
        :param use_latest_version_per_event: only return the belief from the latest version of a source, for each event
        :param most_recent_beliefs_only: only return the most recent beliefs for each event from each source (minimum belief horizon). Defaults to True.
        :param most_recent_events_only: only return (post knowledge time) beliefs for the most recent event (maximum event start). Defaults to False.
        :param most_recent_only: only return a single belief, the most recent from the most recent event. Fastest method if you only need one. Defaults to False. Setting this to True will turn off usage of most_recent_beliefs_only and most_recent_events_only. Use with care when data uses cumulative probability (more than one belief per event_start and horizon).
        :param one_deterministic_belief_per_event: only return a single value per event (no probabilistic distribution and only 1 source). Where several sources report an event, the one to keep is chosen by version within a family of sources (sharing a name, type and model, see `source_family`), and between families by the order the sources were passed in, then by the most recent belief, then by the highest source id.
        :param one_deterministic_belief_per_event_per_source: only return a single value per event per source (no probabilistic distribution)
        :param as_json: return beliefs in JSON format (e.g. for use in charts) rather than as BeliefsDataFrame
        :param compress_json: return beliefs, sensors and sources as separate datasets to be used for lookups
        :param resolution: optionally set the resolution of data being displayed
        :returns: BeliefsDataFrame or JSON string (if as_json is True)
        """
        event_starts_after, event_ends_before = _resolve_event_window_aliases(
            event_starts_after,
            event_ends_before,
            events_occurring_after,
            events_occurring_before,
        )
        bdf = TimedBelief.search(
            sensors=self,
            event_starts_after=event_starts_after,
            event_ends_before=event_ends_before,
            beliefs_after=beliefs_after,
            beliefs_before=beliefs_before,
            horizons_at_least=horizons_at_least,
            horizons_at_most=horizons_at_most,
            source=source,
            user_source_ids=user_source_ids,
            source_account_ids=source_account_ids,
            source_types=source_types,
            exclude_source_types=exclude_source_types,
            use_latest_version_per_event=use_latest_version_per_event,
            most_recent_beliefs_only=most_recent_beliefs_only,
            most_recent_events_only=most_recent_events_only,
            most_recent_only=most_recent_only,
            one_deterministic_belief_per_event=one_deterministic_belief_per_event,
            one_deterministic_belief_per_event_per_source=one_deterministic_belief_per_event_per_source,
            resolution=resolution,
        )
        if as_json and not compress_json:
            df = bdf.reset_index()
            df["sensor"] = self
            df["sensor"] = df["sensor"].apply(lambda x: x.as_dict)
            df["source"] = df["source"].apply(lambda x: x.as_dict)
            return with_epoch_milliseconds(df).to_json(orient="records")
        elif as_json and compress_json:
            df = bdf.reset_index()

            # Build metadata dictionaries
            sensors_metadata = {}

            # Build sensor metadata
            sensor_dict = self.as_dict
            sensors_metadata[self.id] = {
                "name": sensor_dict.get("name", ""),
                "unit": sensor_dict.get("sensor_unit", self.unit),
                "event_resolution": sensor_dict.get(
                    "event_resolution",
                    typical_length(self.event_resolution).total_seconds(),
                ),
                "description": sensor_dict.get("description", ""),
                "asset_id": sensor_dict.get(
                    "asset_id", getattr(self, "generic_asset_id", None)
                ),
                "asset_description": sensor_dict.get("asset_description", ""),
                **self.calendar,
            }

            all_records, sources_metadata = compress_belief_records(df, self.id)

            # Return in the new structured format
            result = {
                "data": all_records,
                "sensors": sensors_metadata,
                "sources": sources_metadata,
            }
            return json.dumps(result)
        return bdf

    def chart(
        self,
        chart_type: str = "bar-chart",
        event_starts_after: datetime_type | None = None,
        event_ends_before: datetime_type | None = None,
        beliefs_after: datetime_type | None = None,
        beliefs_before: datetime_type | None = None,
        source: (
            DataSource | list[DataSource] | int | list[int] | str | list[str] | None
        ) = None,
        most_recent_beliefs_only: bool = True,
        include_data: bool = False,
        include_sensor_annotations: bool = False,
        include_asset_annotations: bool = False,
        include_account_annotations: bool = False,
        dataset_name: str | None = None,
        resolution: str | timedelta | None = None,
        events_occurring_after: datetime_type | None = None,
        events_occurring_before: datetime_type | None = None,
        **kwargs,
    ) -> dict:
        """Create a vega-lite chart showing sensor data.

        :param chart_type: name of a sensor chart type, as listed in the registry of sensor chart types (SENSOR_CHART_TYPES in flexmeasures.data.models.charts.chart_types), such as "bar-chart"; legacy names such as "bar_chart" are still accepted
        :param event_starts_after: only return beliefs about events that occur, at least in part, after this datetime: despite the name, the events that end after it (see https://github.com/FlexMeasures/flexmeasures/issues/484); ``events_occurring_after`` is a clearer name for it
        :param event_ends_before: only return beliefs about events that occur, at least in part, before this datetime: despite the name, the events that start before it; ``events_occurring_before`` is a clearer name for it
        :param events_occurring_after: only return beliefs about events that occur, at least in part, after this datetime; a clearer name for ``event_starts_after``, which has this same meaning (see https://github.com/FlexMeasures/flexmeasures/issues/484)
        :param events_occurring_before: only return beliefs about events that occur, at least in part, before this datetime; a clearer name for ``event_ends_before``, which has this same meaning
        :param beliefs_after: only return beliefs formed after this datetime (inclusive)
        :param beliefs_before: only return beliefs formed before this datetime (inclusive)
        :param source: search only beliefs by this source (pass the DataSource, or its name or id) or list of sources
        :param most_recent_beliefs_only: only return the most recent beliefs for each event from each source (minimum belief horizon)
        :param include_data: if True, include data in the chart, or if False, exclude data
        :param include_sensor_annotations: if True and include_data is True, include sensor annotations in the chart, or if False, exclude these
        :param include_asset_annotations: if True and include_data is True, include asset annotations in the chart, or if False, exclude them
        :param include_account_annotations: if True and include_data is True, include account annotations in the chart, or if False, exclude them
        :param dataset_name: optionally name the dataset used in the chart (the default name is sensor_<id>)
        :param resolution: optionally set the resolution of data being displayed
        :returns: JSON string defining vega-lite chart specs
        """

        event_starts_after, event_ends_before = _resolve_event_window_aliases(
            event_starts_after,
            event_ends_before,
            events_occurring_after,
            events_occurring_before,
        )

        # Set up chart specification
        if dataset_name is None:
            dataset_name = "sensor_" + str(self.id)
        self.sensor_type = self.get_attribute("sensor_type", self.name)
        if event_starts_after:
            kwargs["event_starts_after"] = event_starts_after
        if event_ends_before:
            kwargs["event_ends_before"] = event_ends_before
        chart_specs = chart_type_to_chart_specs(
            chart_type,
            sensor=self,
            dataset_name=dataset_name,
            include_annotations=include_sensor_annotations
            or include_asset_annotations
            or include_account_annotations,
            **kwargs,
        )

        if include_data:
            # Get data
            data = self.search_beliefs(
                as_json=True,
                event_starts_after=event_starts_after,
                event_ends_before=event_ends_before,
                beliefs_after=beliefs_after,
                beliefs_before=beliefs_before,
                most_recent_beliefs_only=most_recent_beliefs_only,
                source=source,
                resolution=resolution,
            )

            # Get annotations
            if include_sensor_annotations:
                annotations_df = self.search_annotations(
                    annotations_after=event_starts_after,
                    annotations_before=event_ends_before,
                    include_asset_annotations=include_asset_annotations,
                    include_account_annotations=include_account_annotations,
                    as_frame=True,
                )
            elif include_asset_annotations:
                annotations_df = self.generic_asset.search_annotations(
                    annotations_after=event_starts_after,
                    annotations_before=event_ends_before,
                    include_account_annotations=include_account_annotations,
                    as_frame=True,
                )
            elif include_account_annotations:
                annotations_df = self.generic_asset.owner.search_annotations(
                    annotations_after=event_starts_after,
                    annotations_before=event_ends_before,
                    as_frame=True,
                )
            else:
                annotations_df = to_annotation_frame([])

            # Wrap and stack annotations
            annotations_df = prepare_annotations_for_chart(annotations_df)

            # Annotations to JSON records
            annotations_df = annotations_df.reset_index()
            annotations_df["source"] = annotations_df["source"].astype(str)
            annotations_data = with_epoch_milliseconds(annotations_df).to_json(
                orient="records"
            )

            # Combine chart specs, data and annotations
            chart_specs["datasets"] = {
                dataset_name: json.loads(data),
                dataset_name + "_annotations": json.loads(annotations_data),
            }

        return chart_specs

    @property
    def timerange(self) -> dict[str, datetime_type]:
        """Time range for which sensor data exists.

        :returns: dictionary with start and end,
            for example:
                {
                    'start': datetime.datetime(2020, 12, 3, 14, 0, tzinfo=pytz.utc),
                    'end': datetime.datetime(2020, 12, 3, 14, 30, tzinfo=pytz.utc)
                }
        """
        start, end = get_timerange([self.id])
        return dict(start=start, end=end)

    def __repr__(self) -> str:
        return f"<Sensor {self.id}: {self.name}, unit: {self.unit if self.unit != '' else 'dimensionless'} res.: {self.event_resolution}>"

    def __str__(self) -> str:
        return self.name

    @cached_property
    def as_dict(self) -> dict:
        # Fixed-value sensors (negative IDs) carry a pre-built dict so we
        # never attempt a DB look-up for a row that does not exist.
        if hasattr(self, "_as_dict_override") and self._as_dict_override:
            return self._as_dict_override
        parent_asset = self.generic_asset.parent_asset
        return dict(
            asset_id=self.generic_asset.id,
            id=self.id,
            name=self.name,
            sensor_unit=self.unit,
            event_resolution=typical_length(self.event_resolution).total_seconds(),
            description=f"{self.name} ({self.generic_asset.name})",
            asset_description=f"{self.generic_asset.name}"
            + (f" ({parent_asset.name})" if parent_asset is not None else ""),
            **self.calendar,
        )

    @property
    def calendar(self) -> dict[str, dict]:
        """What a chart needs to know to find the end of each event, in case the resolution has calendar units; empty otherwise.

        The event_resolution in seconds is just an average then, as not all days, months or years last equally long.
        """
        if not isinstance(self.event_resolution, NominalDuration):
            return {}
        return dict(
            calendar=dict(
                months=self.event_resolution.months,
                days=self.event_resolution.days,
                timezone=self.timezone,
            )
        )

    def to_dict(self) -> dict:
        current_app.logger.warning(
            "Sensor().to_dict() is deprecated since v0.28.0 and should be replaced by the Sensor().as_dict property."
        )
        return self.as_dict

    @classmethod
    def find_closest(
        cls, generic_asset_type_name: str, sensor_name: str, n: int = 1, **kwargs
    ) -> "Sensor" | list["Sensor"] | None:
        """Returns the closest n sensors within a given asset type (as a list if n > 1).
        Parses latitude and longitude values stated in kwargs.

        Can be called with an object that has latitude and longitude properties, for example:

            sensor = Sensor.find_closest("weather station", "wind speed", object=generic_asset)

        Can also be called with latitude and longitude parameters, for example:

            sensor = Sensor.find_closest("weather station", "temperature", latitude=32, longitude=54)
            sensor = Sensor.find_closest("weather station", "temperature", lat=32, lng=54)

        Finally, pass in an account_id parameter if you want to query an account other than your own. This only works for admins. Public assets are always queried.
        """

        latitude, longitude = parse_lat_lng(kwargs)
        account_id_filter = kwargs["account_id"] if "account_id" in kwargs else None
        query = query_sensors_by_proximity(
            latitude=latitude,
            longitude=longitude,
            generic_asset_type_name=generic_asset_type_name,
            sensor_name=sensor_name,
            account_id=account_id_filter,
        )
        if n == 1:
            return db.session.scalars(query.limit(1)).first()
        else:
            return db.session.scalars(query.limit(n)).all()

    def make_hashable(self) -> tuple:
        """Returns a tuple with the properties subject to change
        In principle all properties (except ID) of a given sensor could be changed, but not all changes are relevant to warrant reanalysis (e.g. scheduling or forecasting).
        """

        return (self.id, self.attributes, self.generic_asset.attributes)

    def search_data_sources(
        self,
        event_starts_after: datetime_type | None = None,
        event_ends_after: datetime_type | None = None,
        event_starts_before: datetime_type | None = None,
        event_ends_before: datetime_type | None = None,
        source_types: list[str] | None = None,
        exclude_source_types: list[str] | None = None,
        check_exists: bool = False,
    ) -> list[DataSource] | bool:
        """Find the data sources that have recorded beliefs for this sensor.

        Where the answer comes from depends on whether time filters are given.
        With them, the beliefs table is consulted, so the answer is exact for that window.
        Without them, the ``sensor_data_source`` summary is read instead,
        which avoids scanning the beliefs table but is a superset:
        a source stays listed after its beliefs for this sensor are deleted.
        See :class:`~flexmeasures.data.models.data_sources.SensorDataSource`.

        :returns: list of Data Source objects, or, if check_exists, True if any such sources exist, False if none do.
        """

        has_time_filters = (
            event_starts_after is not None
            or (event_ends_after is not None and not pd.isnull(event_ends_after))
            or (event_starts_before is not None and not pd.isnull(event_starts_before))
            or event_ends_before is not None
        )

        if has_time_filters:
            # When time filters are present we must join through TimedBelief; we
            # build the belief sub-query first and then join to DataSource so that
            # the database can use the (sensor_id, event_start) index before
            # expanding to the full belief row-set.
            belief_q = select(TimedBelief.source_id).where(
                TimedBelief.sensor_id == self.id
            )

            # todo: refactor to use apply_event_timing_filters from timely-beliefs
            if event_starts_after:
                belief_q = belief_q.where(TimedBelief.event_start >= event_starts_after)

            if event_ends_after is not None and not pd.isnull(event_ends_after):
                if self.event_resolution == timedelta(0):
                    # inclusive
                    belief_q = belief_q.where(
                        TimedBelief.event_start >= event_ends_after
                    )
                else:
                    # exclusive
                    belief_q = belief_q.where(
                        TimedBelief.event_start
                        > subtract_resolution(
                            event_ends_after, self.event_resolution, self.timezone
                        )
                    )

            if event_starts_before is not None and not pd.isnull(event_starts_before):
                if self.event_resolution == timedelta(0):
                    # inclusive
                    belief_q = belief_q.where(
                        TimedBelief.event_start <= event_starts_before
                    )
                else:
                    # exclusive
                    belief_q = belief_q.where(
                        TimedBelief.event_start < event_starts_before
                    )

            if event_ends_before:
                belief_q = belief_q.where(
                    TimedBelief.event_start
                    <= subtract_resolution(
                        pd.Timestamp(event_ends_before),
                        self.event_resolution,
                        self.timezone,
                    )
                )

            q = select(DataSource).where(DataSource.id.in_(belief_q.distinct()))
        else:
            # No time filters: read the sensor_data_source summary instead of the beliefs table,
            # which turns a scan over very many rows into a lookup of a handful.
            # See SensorDataSource for the superset semantics this accepts.
            q = select(DataSource).where(
                DataSource.id.in_(
                    select(SensorDataSource.source_id).where(
                        SensorDataSource.sensor_id == self.id
                    )
                )
            )

        if source_types:
            q = q.where(DataSource.type.in_(source_types))

        if exclude_source_types:
            q = q.where(DataSource.type.not_in(exclude_source_types))

        if check_exists:
            return db.session.execute(select(exists(q))).scalar()
        # in id order, so that a caller passing them on (as preferred sources, say) does not depend on the order the database happens to return
        return db.session.scalars(q.order_by(DataSource.id)).unique().all()

    @property
    def data_sources(self) -> list[DataSource]:
        """Return all DataSource objects that have recorded beliefs for this sensor.

        Equivalent to ``search_data_sources()`` with no filters,
        which reads the ``sensor_data_source`` summary rather than the beliefs table.

        See :class:`~flexmeasures.data.models.data_sources.SensorDataSource` for the superset semantics that implies:
        a source stays listed after its beliefs for this sensor are deleted.
        """
        return self.search_data_sources()


def compress_belief_records(df: pd.DataFrame, sensor_id: int) -> tuple[list, dict]:
    """Build compact belief records and source metadata from a reset-index beliefs frame.

    Records hold reference IDs instead of full objects, and timestamps in epoch
    milliseconds for JavaScript compatibility (belief horizons in seconds).
    Missing values (e.g. an unknown belief time) leave their key out of the record.
    """
    sources_metadata: dict = {}

    # Build source metadata and the source id per row (in first-appearance order)
    source_codes, unique_sources = pd.factorize(df["source"])
    unique_source_ids: list[int | None] = []
    for source_obj in unique_sources:
        if source_obj and hasattr(source_obj, "id"):
            unique_source_ids.append(source_obj.id)
            if source_obj.id not in sources_metadata:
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
        else:
            unique_source_ids.append(None)
    src_per_row = [
        unique_source_ids[code] if code >= 0 else None for code in source_codes
    ]

    # Convert the timing columns to epoch values (vectorized)
    def to_epoch_list(column: str, np_dtype: str | None, divisor: int) -> list:
        """Integer epoch value (ns / divisor, truncated toward zero) per row,
        or None for missing values."""
        if column not in df.columns:
            return [None] * len(df)
        values = df[column]
        mask = values.notna().to_numpy()
        raw = values.to_numpy(dtype=np_dtype) if np_dtype else values.to_numpy()
        ints = truncated_integer_epochs(raw.view("int64"), divisor)
        return [int(value) if keep else None for value, keep in zip(ints, mask)]

    ts_per_row = to_epoch_list("event_start", "datetime64[ns]", 10**6)  # ms
    bt_per_row = to_epoch_list("belief_time", "datetime64[ns]", 10**6)  # ms
    bh_per_row = to_epoch_list("belief_horizon", "timedelta64[ns]", 10**9)  # s
    cp_per_row = (
        [
            None if value != value else value
            for value in df["cumulative_probability"].tolist()
        ]
        if "cumulative_probability" in df.columns
        else [None] * len(df)
    )
    val_per_row = df["event_value"].tolist()

    all_records = []
    for ts, val, src, bt, bh, cp in zip(
        ts_per_row, val_per_row, src_per_row, bt_per_row, bh_per_row, cp_per_row
    ):
        record = {
            "ts": ts,
            "sid": sensor_id,  # sensor ID reference
            "val": None if val != val else val,
        }
        if src is not None:
            record["src"] = src  # source ID reference
        if bt is not None:
            record["bt"] = bt
        if bh is not None:
            record["bh"] = bh
        if cp is not None:
            record["cp"] = cp
        all_records.append(record)
    return all_records, sources_metadata


def _first_of_each_group(order: np.ndarray, keys: tuple[np.ndarray, ...]) -> np.ndarray:
    """The positions, within `order`, of the first row of each group.

    The rows are already sorted by `order`, so a group ends wherever one of its keys changes.
    """
    is_first = np.empty(len(order), dtype=bool)
    is_first[:1] = True
    if len(order) > 1:
        changed = np.zeros(len(order) - 1, dtype=bool)
        for key in keys:
            sorted_key = key[order]
            changed |= sorted_key[1:] != sorted_key[:-1]
        is_first[1:] = changed
    return order[is_first]


def _is_deterministic(bdf: tb.BeliefsDataFrame) -> bool:
    """Whether each belief is described by a single value, i.e. whether the frame's probabilistic depth is 1.

    Beliefs that all have the same cumulative probability are told apart by the rest of their index,
    which is much faster to check than counting the values of each belief, as the lineage does.
    """
    probabilities = bdf.index.get_level_values("cumulative_probability").to_numpy()
    if (
        len(probabilities) > 0
        and (probabilities == probabilities[0]).all()
        and bdf.index.is_unique
    ):
        return True
    return bdf.lineage.probabilistic_depth == 1


def _belief_recency(bdf: tb.BeliefsDataFrame) -> np.ndarray:
    """How recently each belief was formed, as a number that grows with recency."""
    if "belief_time" in bdf.index.names:
        return bdf.index.get_level_values("belief_time").asi8
    # A shorter horizon means the belief was formed closer to the event, so later.
    return -bdf.index.get_level_values("belief_horizon").asi8


def _select_latest_version_and_belief_per_event(
    bdf: tb.BeliefsDataFrame,
    preferred_sources: Sequence[DataSource | Sequence[DataSource]] | None = None,
) -> tb.BeliefsDataFrame:
    """Keep one belief per event, choosing between the sources that reported it.

    The choice is made in two steps, because a version number orders the releases of one source,
    and says nothing about a different source.
    Sources are therefore grouped into families (see `source_family`): sharing a name, type and model,
    except that a data generator's sources form one family across the data generator types,
    and versions are only ever compared inside a family.

    Within a family, the latest version wins, then the most recent belief,
    then a source that left nothing out over one that names the members it was missing (see `DataSource.missing_members`),
    then the highest source id.
    Two sources of one family differ that way when an `AggregatorReporter` recorded a partial aggregate before the complete one,
    and a complete aggregate recorded with the same belief time as the partial one should replace it.

    Between families, the order the caller named its sources in wins, for a caller that named any,
    then the most recent belief, then the highest source id.
    One entry of `preferred_sources` is one preference, so a group of sources given together,
    as a name that matched several of them does, shares a rank rather than being ordered among itself.
    That order is how a caller says which source it prefers where two of them report one event,
    which is what `AggregatorReporter` offers through its `sources` field.

    The highest source id is a last resort, so that a tie no one else broke is answered the same way every time,
    and does not move when a source is renamed.

    Assumes deterministic beliefs (probabilistic depth 1).
    """
    if len(bdf) < 2:
        return bdf

    source_codes, unique_sources = pd.factorize(bdf.index.get_level_values("source"))

    families: dict = {}
    family_per_source = np.array(
        [
            families.setdefault(source_family(source), len(families))
            for source in unique_sources
        ]
    )
    versions = [Version(source.version or "0.0.0") for source in unique_sources]
    version_order = {
        version: rank for rank, version in enumerate(sorted(set(versions)))
    }
    version_per_source = np.array([version_order[version] for version in versions])
    id_per_source = np.array(
        [source.id if source.id is not None else -1 for source in unique_sources]
    )
    incomplete_per_source = np.array(
        [bool(getattr(source, "missing_members", None)) for source in unique_sources]
    )
    # Sources the caller did not name rank behind the ones it did, in the order it gave them.
    # An entry that named nothing this database knows still holds its place,
    # so the rank for the unnamed has to clear every entry, not merely the ones that matched.
    entries = preferred_sources or []
    positions: dict = {}
    for position, entry in enumerate(entries):
        # One source, or any sequence of them: test for the single case,
        # so that the check cannot fall behind what the annotation allows.
        group = [entry] if isinstance(entry, DataSource) else list(entry)
        for source in group:
            positions.setdefault(source.id, position)
    unnamed_rank = len(entries)
    position_per_source = np.array(
        [positions.get(source.id, unnamed_rank) for source in unique_sources]
    )

    events = bdf.index.get_level_values("event_start").asi8
    recency = _belief_recency(bdf)
    family = family_per_source[source_codes]
    version = version_per_source[source_codes]
    source_id = id_per_source[source_codes]
    incomplete = incomplete_per_source[source_codes]
    position = position_per_source[source_codes]

    # np.lexsort takes its keys least significant first.
    within_family = _first_of_each_group(
        np.lexsort((-source_id, incomplete, -recency, -version, family, events)),
        (events, family),
    )
    between_families = _first_of_each_group(
        within_family[
            np.lexsort(
                (
                    -source_id[within_family],
                    -recency[within_family],
                    position[within_family],
                    events[within_family],
                )
            )
        ],
        (events,),
    )
    mask = np.zeros(len(bdf), dtype=bool)
    mask[between_families] = True
    return bdf[mask]


class TimedBelief(db.Model, tb.TimedBeliefDBMixin):
    """A timed belief holds a precisely timed record of a belief about an event.

    It also records the source of the belief, and the sensor that the event pertains to.
    """

    @declared_attr
    def __table_args__(cls):
        """Keep timely_beliefs' indexes, but pin the primary key's column order.

        Without an explicit constraint,
        the order of the primary key's columns is whatever order SQLAlchemy happened to collect the columns in:
        attributes declared on this class come first, then the mixin's.
        That makes the key's shape an accident of which columns a subclass redeclares,
        and it is why a schema built by ``create_all()`` could disagree with a migrated one.

        The order below is deliberate, and it is not the order the columns are declared in:

        - ``sensor_id`` first, because virtually every query filters on a single sensor.
          A key that does not lead with it cannot serve those queries at all.
        - ``source_id`` second,
          so that ``(sensor_id, source_id, event_start, belief_horizon)`` is a prefix of this key.
          A separate composite index on exactly those columns is therefore redundant, and can be dropped.
        - ``cumulative_probability`` last,
          because it is very nearly a constant (0.5 for every deterministic belief),
          and so contributes no selectivity.
        - ``sensor_id`` and ``source_id`` adjacent, which is worth ~15% of the index's size:
          both are 4-byte integers,
          so keeping them together avoids the alignment padding that separating them forces into every index tuple.

        Changing this order requires a migration; see ``d4a7c1e93b52``.
        """
        return tb.TimedBeliefDBMixin.__dict__["__table_args__"].fget(cls) + (
            db.PrimaryKeyConstraint(
                "sensor_id",
                "source_id",
                "event_start",
                "belief_horizon",
                "cumulative_probability",
                name="timed_belief_pkey",
            ),
        )

    @declared_attr
    def source_id(cls):
        return db.Column(db.Integer, db.ForeignKey("data_source.id"), primary_key=True)

    sensor = db.relationship(
        "Sensor",
        backref=db.backref(
            "beliefs",
            lazy=True,
            cascade="merge",  # no save-update (i.e. don't auto-save time series data to session upon updating sensor)
        ),
    )
    source = db.relationship(
        "DataSource",
        backref=db.backref(
            "beliefs",
            lazy=True,
            cascade="merge",  # no save-update (i.e. don't auto-save time series data to session upon updating source)
        ),
    )

    def __init__(
        self,
        sensor: tb.DBSensor,
        source: tb.DBBeliefSource,
        **kwargs,
    ):
        # get a Sensor instance attached to the database session (input sensor is detached)
        # check out Issue #683 for more details
        inspection_obj = inspect(sensor, raiseerr=False)
        if (
            inspection_obj and inspection_obj.detached
        ):  # fetch Sensor only when it is detached
            sensor = db.session.get(Sensor, sensor.id)

        tb.TimedBeliefDBMixin.__init__(self, sensor, source, **kwargs)
        tb_utils.remove_class_init_kwargs(tb.TimedBeliefDBMixin, kwargs)
        db.Model.__init__(self, **kwargs)

    @classmethod
    def search(  # noqa: C901
        cls,
        sensors: Sensor | int | str | list[Sensor | int | str],
        sensor: Sensor = None,  # deprecated
        event_starts_after: datetime_type | None = None,
        event_ends_before: datetime_type | None = None,
        beliefs_after: datetime_type | None = None,
        beliefs_before: datetime_type | None = None,
        horizons_at_least: timedelta | None = None,
        horizons_at_most: timedelta | None = None,
        source: (
            DataSource | list[DataSource] | int | list[int] | str | list[str] | None
        ) = None,
        user_source_ids: int | list[int] | None = None,
        source_account_ids: int | list[int] | None = None,
        source_types: list[str] | None = None,
        exclude_source_types: list[str] | None = None,
        use_latest_version_per_event: bool = True,
        most_recent_beliefs_only: bool = True,
        most_recent_events_only: bool = False,
        most_recent_only: bool = False,
        one_deterministic_belief_per_event: bool = False,
        one_deterministic_belief_per_event_per_source: bool = False,
        resolution: str | timedelta = None,
        sum_multiple: bool = True,
        events_occurring_after: datetime_type | None = None,
        events_occurring_before: datetime_type | None = None,
    ) -> tb.BeliefsDataFrame | dict[str, tb.BeliefsDataFrame]:
        """Search all beliefs about events for the given sensors.

        If you don't set any filters, you get the most recent beliefs about all events.

        :param sensors: search only these sensors, identified by their instance or id (both unique) or name (non-unique)
        :param event_starts_after: only return beliefs about events that occur, at least in part, after this datetime: despite the name, the events that end after it (see https://github.com/FlexMeasures/flexmeasures/issues/484); ``events_occurring_after`` is a clearer name for it
        :param event_ends_before: only return beliefs about events that occur, at least in part, before this datetime: despite the name, the events that start before it; ``events_occurring_before`` is a clearer name for it
        :param events_occurring_after: only return beliefs about events that occur, at least in part, after this datetime; a clearer name for ``event_starts_after``, which has this same meaning (see https://github.com/FlexMeasures/flexmeasures/issues/484)
        :param events_occurring_before: only return beliefs about events that occur, at least in part, before this datetime; a clearer name for ``event_ends_before``, which has this same meaning
        :param beliefs_after: only return beliefs formed after this datetime (inclusive)
        :param beliefs_before: only return beliefs formed before this datetime (inclusive)
        :param horizons_at_least: only return beliefs with a belief horizon equal or greater than this timedelta (for example, use timedelta(0) to get ante knowledge time beliefs)
        :param horizons_at_most: only return beliefs with a belief horizon equal or less than this timedelta (for example, use timedelta(0) to get post knowledge time beliefs)
        :param source: search only beliefs by this source (pass the DataSource, or its name or id) or list of sources. Where a list is given, its order says which source to prefer for an event that several of them report.
        :param user_source_ids: Optional list of user source ids to query only specific user sources
        :param source_account_ids: Optional account ID (or list thereof) to query only sources linked to specific accounts
        :param source_types: Optional list of source type names to query only specific source types (*)
        :param exclude_source_types: Optional list of source type names to exclude specific source types (*)
        :param use_latest_version_per_event: only return the belief from the latest version of a source, for each event
        :param most_recent_beliefs_only: only return the most recent beliefs for each event from each source (minimum belief horizon). Defaults to True.
        :param most_recent_events_only: only return (post knowledge time) beliefs for the most recent event (maximum event start)
        :param most_recent_only: only return a single belief, the most recent from the most recent event. Fastest method if you only need one.
        :param one_deterministic_belief_per_event: only return a single value per event (no probabilistic distribution and only 1 source). Where several sources report an event, the one to keep is chosen by version within a family of sources (sharing a name, type and model, see `source_family`), and between families by the order the sources were passed in, then by the most recent belief, then by the highest source id.
        :param one_deterministic_belief_per_event_per_source: only return a single value per event per source (no probabilistic distribution)
        :param resolution: Optional timedelta or pandas freqstr used to resample the results (**)
        :param sum_multiple: if True, sum over multiple sensors; otherwise, return a dictionary with sensors as key, each holding a BeliefsDataFrame as its value

        (*) If user_source_ids is specified, the "user" source type is automatically included (and not excluded).
        Somewhat redundant, though still allowed, is to set both source_types and exclude_source_types.

        (**) Note that:
        - timely-beliefs converts string resolutions to datetime.timedelta objects (see https://github.com/SeitaBV/timely-beliefs/issues/13).
        - for sensors recording non-instantaneous data: updates both the event frequency and the event resolution
        - for sensors recording instantaneous data: updates only the event frequency (and event resolution remains 0)
        """
        event_starts_after, event_ends_before = _resolve_event_window_aliases(
            event_starts_after,
            event_ends_before,
            events_occurring_after,
            events_occurring_before,
        )
        # todo: deprecate the 'sensor' argument in favor of 'sensors' (announced v0.8.0)
        sensors = tb_utils.replace_deprecated_argument(
            "sensor",
            sensor,
            "sensors",
            sensors,
        )

        # convert to list
        sensors = [sensors] if not isinstance(sensors, list) else sensors

        # convert from sensor names to sensors
        sensor_names = [s for s in sensors if isinstance(s, str)]
        if sensor_names:
            sensors = [s for s in sensors if not isinstance(s, str)]
            sensors_from_names = db.session.scalars(
                select(Sensor).filter(Sensor.name.in_(sensor_names))
            ).all()
            sensors.extend(sensors_from_names)

        parsed_source_entries = parse_source_arg_per_entry(source)
        parsed_sources = (
            None
            if parsed_source_entries is None
            else [
                parsed_source
                for entry in parsed_source_entries
                for parsed_source in entry
            ]
        )
        source_criteria = get_source_criteria(
            cls=cls,
            user_source_ids=user_source_ids,
            source_account_ids=source_account_ids,
            source_types=source_types,
            exclude_source_types=exclude_source_types,
        )
        custom_join_targets = [] if parsed_sources else [DataSource]

        # Consolidate the two most-recent-X approaches
        if most_recent_only:
            most_recent_filters = dict(most_recent_only=most_recent_only)
        else:
            most_recent_filters = dict(
                most_recent_beliefs_only=most_recent_beliefs_only,
                most_recent_events_only=most_recent_events_only,
            )

        # timely-beliefs would otherwise look up its materialized view of most recent beliefs once per sensor.
        # It uses the view only without belief timing filters, so only look it up then.
        most_recent_beliefs_mview = (
            get_most_recent_beliefs_mview(db.session)
            if most_recent_beliefs_only
            and not most_recent_only
            and all(
                pd.isnull(f)
                for f in (
                    beliefs_after,
                    beliefs_before,
                    horizons_at_least,
                    horizons_at_most,
                )
            )
            else None
        )

        bdf_dict = {}
        # Read every sensor's beliefs in as few queries as the filters allow: one per group of sensors that share timing, rather than one per sensor.
        # Only the database reads are batched; the per-sensor post-processing below is unchanged.
        # search_session_multi returns one frame per given sensor, in the order given, each the same as what search_session returns for that sensor alone.
        raw_bdfs = cls.search_session_multi(
            session=db.session,
            sensors=sensors,
            # Workaround (1st half) for https://github.com/FlexMeasures/flexmeasures/issues/484
            event_ends_after=event_starts_after,
            event_starts_before=event_ends_before,
            beliefs_after=beliefs_after,
            beliefs_before=beliefs_before,
            horizons_at_least=horizons_at_least,
            horizons_at_most=horizons_at_most,
            source=parsed_sources,
            **most_recent_filters,
            custom_filter_criteria=source_criteria,
            custom_join_targets=custom_join_targets,
            # Look the view up once for all sensors, not once per sensor.
            use_materialized_view=most_recent_beliefs_mview is not None,
            most_recent_beliefs_mview=most_recent_beliefs_mview,
        )
        for bdf in raw_bdfs:
            if use_latest_version_per_event and not one_deterministic_belief_per_event:
                # Asking for one belief per event settles the versions itself, family by family,
                # so it does not need this pass first.
                bdf = keep_latest_version(bdf=bdf)
            if one_deterministic_belief_per_event:
                if len(unique_sources(bdf)) <= 1 and _is_deterministic(bdf):
                    # Fast track, no need to loop over beliefs
                    pass
                else:
                    if not _is_deterministic(bdf):
                        # Make the beliefs deterministic, so that one of them can be chosen.
                        bdf = bdf.for_each_belief(get_median_belief)
                    bdf = _select_latest_version_and_belief_per_event(
                        bdf, preferred_sources=parsed_source_entries
                    )
            elif one_deterministic_belief_per_event_per_source:
                if len(bdf) == 0 or _is_deterministic(bdf):
                    # Fast track, no need to loop over beliefs
                    pass
                else:
                    bdf = bdf.for_each_belief(get_median_belief)

            # NB resampling will be triggered if resolutions are not an exact match (also in case of str vs timedelta)
            if resolution is not None and resolution != bdf.event_resolution:
                bdf = bdf.resample_events(
                    resolution, keep_only_most_recent_belief=most_recent_beliefs_only
                )
                # Workaround (2nd half) for https://github.com/FlexMeasures/flexmeasures/issues/484:
                # keep the resampled slots by the same rules the query above keeps events by, skipping a bound that was not given:
                # a slot with a duration if it overlaps the window (it ends after its start and starts before its end),
                # an instant (instantaneous data stays instantaneous when resampled) if it is within the window, bounds included.
                if bdf.event_resolution == timedelta(0):
                    if event_starts_after is not None:
                        bdf = bdf[bdf.event_starts >= event_starts_after]
                    if event_ends_before is not None:
                        bdf = bdf[bdf.event_starts <= event_ends_before]
                else:
                    if event_starts_after is not None:
                        bdf = bdf[bdf.event_ends > event_starts_after]
                    if event_ends_before is not None:
                        bdf = bdf[bdf.event_starts < event_ends_before]
            bdf_dict[bdf.sensor] = bdf

        if sum_multiple:
            return aggregate_values(bdf_dict)
        else:
            return bdf_dict

    @classmethod
    def add(
        cls,
        bdf: tb.BeliefsDataFrame,
        expunge_session: bool = False,
        allow_overwrite: bool = False,
        bulk_save_objects: bool = False,
        commit_transaction: bool = False,
    ):
        """Add a BeliefsDataFrame as timed beliefs in the database.

        :param bdf: the BeliefsDataFrame to be persisted
        :param expunge_session:     if True, all non-flushed instances are removed from the session before adding beliefs.
                                    Expunging can resolve problems you might encounter with states of objects in your session.
                                    When using this option, you might want to flush newly-created objects which are not beliefs
                                    (e.g. a sensor or data source object).
        :param allow_overwrite:     if True, new objects are merged
                                    if False, objects are added to the session or bulk saved
        :param bulk_save_objects:   if True, objects are bulk saved with session.bulk_save_objects(),
                                    which is quite fast but has several caveats, see:
                                    https://docs.sqlalchemy.org/orm/persistence_techniques.html#bulk-operations-caveats
                                    if False, objects are added to the session with session.add_all()
        :param commit_transaction:  if True, the session is committed
                                    if False, you can still add other data to the session
                                    and commit it all within an atomic transaction
        """
        return cls.add_to_session(
            session=db.session,
            beliefs_data_frame=bdf,
            expunge_session=expunge_session,
            allow_overwrite=allow_overwrite,
            bulk_save_objects=bulk_save_objects,
            commit_transaction=commit_transaction,
        )

    def __repr__(self) -> str:
        """timely-beliefs representation of timed beliefs."""
        return tb.TimedBelief.__repr__(self)


# How the sensor_data_source summary is kept up to date.
#
# A database trigger does it, rather than FlexMeasures code.
# The reason is that beliefs reach timed_belief by several routes:
# save_to_db, bulk inserts, plugins, and raw SQL.
# Code added to one of those routes would only ever see the beliefs that took it,
# leaving the summary quietly incomplete for all the others.
# A trigger sits on the table itself, so it sees every insert whatever the route.
#
# The trigger runs once per INSERT *statement* rather than once per row.
# It reads that statement's new rows in one go, through what PostgreSQL calls a
# transition table (named inserted_beliefs below).
# So saving a million beliefs in one statement adds one small insert, not a million.
#
# Migration f1c8a3d75e29 imports these two constants and installs the same
# function and trigger for databases built by Alembic rather than by create_all().
# There is only one such trigger, not a history of versions to preserve,
# so the migration installs the current definition instead of a frozen copy of its own.
#
# Sharing the text does not, on its own, make a later change to it reach an existing
# database: like any other schema change, that needs a new migration,
# because a migration that has already run will not run again.
# (Migration c3e8b5f19a64 is such a one.)
#
# The function keeps the search path with which it is created (SET search_path FROM CURRENT),
# because it cannot count on the one of the session that inserts: pg_restore empties that,
# so without a search path of its own, the function would not find sensor_data_source, and no belief would be restored.
RECORD_SENSOR_DATA_SOURCES_FUNCTION = """
CREATE OR REPLACE FUNCTION record_sensor_data_sources() RETURNS trigger
LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
BEGIN
    INSERT INTO sensor_data_source (sensor_id, source_id)
    SELECT DISTINCT sensor_id, source_id FROM inserted_beliefs
    ON CONFLICT DO NOTHING;
    RETURN NULL;
END;
$$
"""

RECORD_SENSOR_DATA_SOURCES_TRIGGER = """
CREATE TRIGGER timed_belief_record_sensor_data_sources
AFTER INSERT ON timed_belief
REFERENCING NEW TABLE AS inserted_beliefs
FOR EACH STATEMENT
EXECUTE FUNCTION record_sensor_data_sources()
"""


def create_sensor_data_source_trigger(target, connection, **kwargs) -> None:
    """Install the trigger, for databases whose schema is built by create_all().

    A FlexMeasures database gets its schema in one of two ways,
    and each needs its own route to the trigger:

    - built by Alembic migrations, as in production:
      migration f1c8a3d75e29 installs it there.
    - built by ``db.create_all()``, as in the test suite and some development setups:
      this function installs it there.

    SQLAlchemy fires "after_create" whenever it has created something.
    This listens for that on the whole metadata rather than on the timed_belief table,
    so that it runs after *all* tables exist.
    Listening on timed_belief alone would be a bet on creation order,
    because the trigger's function reads sensor_data_source,
    and nothing guarantees that table gets created first.
    PostgreSQL would in fact tolerate the wrong order today,
    since a function written in its procedural language does not look up the tables it names until it first runs,
    but depending on that is fragile.

    Does nothing unless the database is PostgreSQL and both tables are present,
    so another backend, or a create_all() that made only some tables, is left alone.
    """
    if connection.dialect.name != "postgresql":
        return
    inspector = inspect(connection)
    if not inspector.has_table("timed_belief") or not inspector.has_table(
        "sensor_data_source"
    ):
        return
    connection.execute(sa_text(RECORD_SENSOR_DATA_SOURCES_FUNCTION))
    connection.execute(
        sa_text(
            "DROP TRIGGER IF EXISTS timed_belief_record_sensor_data_sources"
            " ON timed_belief"
        )
    )
    connection.execute(sa_text(RECORD_SENSOR_DATA_SOURCES_TRIGGER))


event.listen(db.metadata, "after_create", create_sensor_data_source_trigger)
