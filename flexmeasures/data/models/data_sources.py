from __future__ import annotations

from copy import deepcopy
import inspect
import json
from functools import cached_property
from typing import TYPE_CHECKING, Any, ClassVar
from sqlalchemy import select, text
from sqlalchemy.ext.mutable import MutableDict
from sqlalchemy.dialects.postgresql import JSONB

import numpy as np
import pandas as pd
import timely_beliefs as tb

from packaging.version import Version

from flexmeasures.data import db
from flask import current_app
import hashlib

from marshmallow import Schema

if TYPE_CHECKING:
    from flexmeasures.data.models.time_series import Sensor
    from flexmeasures.data.models.user import Account, User


class DataGeneratorUnavailable(NotImplementedError):
    """Raised when a data source names a data generator that is not registered here, because the plugin defining it is not installed or not enabled."""


class DataGenerator:
    __data_generator_base__: str | None = None
    _data_source: DataSource | None = None

    _config: dict = None
    _parameters: dict = None
    _job_trigger: dict | None = None
    # The organisation this data generator computes for, which its data source belongs to. See `set_source_account`.
    _source_account: Account | None = None

    _parameters_schema: Schema | None = None
    _config_schema: Schema | None = None
    _save_config: bool = True
    _save_parameters: bool = False

    def __init__(
        self,
        config: dict | None = None,
        save_config=True,
        save_parameters=False,
        **kwargs,
    ) -> None:
        """Base class for the Schedulers, Reporters and Forecasters.

        The configuration `config` stores static parameters, parameters that, if
        changed, trigger the creation of a new DataSource.  Dynamic parameters, such as
        the start date, can go into the `parameters`. See docstring of the method `DataGenerator.compute` for
        more details. Nevertheless, the parameter `save_parameters` can be set to True if some `parameters` need
        to be saved to the DB. In that case, the method `_clean_parameters` is called to remove any field that is not
        to be persisted, e.g. time parameters which are already contained in the TimedBelief.

        Create a new DataGenerator with a certain configuration. There are two alternatives
        to define the parameters:

            1.  Serialized through the keyword argument `config`.
            2.  Deserialized, passing each parameter as keyword arguments.

        The configuration is validated using the schema `_config_schema`, to be defined by the subclass.

        `config` cannot contain the key `config` at its top level, otherwise it could conflict with the constructor keyword argument `config`
        when passing the config as deserialized attributes.

        Example:

            The configuration requires two parameters for the PV and consumption sensors.

            Option 1:
                dg = DataGenerator(config = {
                    "sensor_pv" : 1,
                    "sensor_consumption" : 2
                })

            Option 2:
                sensor_pv = Sensor.query.get(1)
                sensor_consumption = Sensor.query.get(2)

                dg = DataGenerator(sensor_pv = sensor_pv,
                                sensor_consumption = sensor_consumption)


        :param config: serialized `config` parameters, defaults to None
        :param save_config: whether to save the config into the data source attributes
        :param save_parameters: whether to save the parameters into the data source attributes
        """

        self._save_config = save_config
        self._save_parameters = save_parameters

        if config is None and len(kwargs) > 0:
            self._config = kwargs
            DataGenerator.validate_deserialized(self._config, self._config_schema)
        elif config is not None:
            self._config = self._config_schema.load(config)
        elif len(kwargs) == 0:
            self._config = self._config_schema.load({})

    def set_source_account(self, account: Account | None) -> None:
        """Say which organisation this data generator computes for, so that its data source belongs to that organisation.

        Two organisations running the same data generator under the same configuration would otherwise record under one source,
        because a source is looked up by what it is rather than by who it runs for.
        Call this wherever the organisation is known, which is wherever the asset or the sensor is known.
        Leaving it unset means the source belongs to no organisation, which is what a generator the host runs for everyone looks like.
        """
        self._source_account = account

    def get_provider_account(self) -> Account | None:
        """Name the organisation that provides the data, for a data source that would otherwise belong to no organisation.

        Overwrite in your data generator if it imports data of an outside party, such as a market or weather service,
        so that a source filter on that party's organisation finds what was imported on public assets.
        The organisation that the data generator computes for goes first (see `source_account`),
        so this is only called where there is none.
        It is called while a data source is looked up or created, so it may create the account, too, but should leave committing to the caller.
        """
        return None

    def set_job_trigger(
        self,
        origin: str,
        automation_id: int | None = None,
        automation_run_id: int | None = None,
        user_id: int | None = None,
    ):
        """Record how any queued jobs got created (e.g. via the CLI, the API or an automation).

        This information is stored on the jobs themselves (as job meta data).
        A job triggered by a user (through the API) records the user's ID,
        so that the job can check that user's access again when it runs.
        """
        self._job_trigger = {"origin": origin}
        if user_id is not None:
            self._job_trigger["user_id"] = user_id
        if automation_id is not None:
            self._job_trigger["automation_id"] = automation_id
        if automation_run_id is not None:
            self._job_trigger["automation_run_id"] = automation_run_id

    @property
    def input_sensors(self) -> list:
        """The sensors that this data generator reads data from.

        Overwrite in your data generator, deriving the sensors from its config and
        parameters. Together with `output_sensors`, this describes the data flowing
        through the data generator, which is used for linking to the sensors involved
        (and, in the future, for checking access to them).
        """
        return []

    @property
    def output_sensors(self) -> list:
        """The sensors that this data generator writes data to. See `input_sensors`."""
        return []

    @staticmethod
    def _resolve_sensors(*values) -> list[Sensor]:
        """Turn (lists of) sensors, sensor references or sensor IDs into a list of unique sensors.

        A sensor reference contributes the sensor it wraps, as the source filters only narrow down
        which beliefs are read from that sensor, not which sensor is involved.
        Sensor IDs that cannot be found, and None values, are skipped.
        """
        from flexmeasures.data.models.time_series import Sensor
        from flexmeasures.data.schemas.sensors import SensorReference

        sensors: dict[int, Sensor] = {}
        for value in values:
            if value is None:
                continue
            for item in value if isinstance(value, (list, tuple, set)) else [value]:
                if isinstance(item, SensorReference):
                    sensor = item.sensor
                elif isinstance(item, Sensor):
                    sensor = item
                elif (isinstance(item, int) and not isinstance(item, bool)) or (
                    isinstance(item, str) and item.isdigit()
                ):
                    sensor = db.session.get(Sensor, int(item))
                else:
                    continue
                if sensor is not None:
                    sensors[sensor.id] = sensor
        return list(sensors.values())

    def _compute(self, **kwargs) -> list[dict[str, Any]]:
        """Overwrite with the actual computation of your data generator.

        :returns: list of dictionaries,
            for example:
                [
                    {
                        "sensor": 501,
                        "data": <a BeliefsDataFrame>,
                    },
                ]
        """
        raise NotImplementedError()

    def compute(
        self, parameters: dict | None = None, as_job: bool = False, **kwargs
    ) -> list[dict[str, Any]]:
        """The configuration `parameters` stores dynamic parameters, parameters that, if
        changed, DO NOT trigger the creation of a new DataSource. Static parameters, such as
        the topology of an energy system, can go into `config`.

        `parameters` cannot contain the key `parameters` at its top level, otherwise it could conflict with keyword argument `parameters`
        of the method compute when passing the `parameters` as deserialized attributes.

        :param parameters:  Serialized parameters, defaults to None.
        :param as_job:      If True, runs as a job.
        :param kwargs:      Deserialized parameters (can be used as an alternative to the `parameters` kwarg).
        """

        if self._parameters is None:
            self._parameters = {}

        if parameters is None:
            parameters = self._parameters_schema.dump(kwargs)

        # A field this run sets replaces the one from the previous run in either spelling,
        # so that a parameter stored in its legacy spelling does not meet this run's in the other, which the schema may refuse.
        for legacy_key, canonical_key in getattr(
            self._parameters_schema, "legacy_field_aliases", {}
        ).items():
            if legacy_key in parameters or canonical_key in parameters:
                self._parameters.pop(legacy_key, None)
                self._parameters.pop(canonical_key, None)
        self._parameters.update(parameters)

        self._parameters = self._parameters_schema.load(self._parameters)

        sig = inspect.signature(inspect.unwrap(self._compute))
        accepts_as_job = "as_job" in sig.parameters
        if accepts_as_job:
            results = self._compute(**self._parameters, as_job=as_job)
        else:
            results = self._compute(**self._parameters)

        if not as_job:
            results = self._assign_sensors_and_source(results)
        return results

    def _assign_sensors_and_source(
        self, results: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Assign sensors and the DataGenerator's source to the results."""
        for result in results:

            # Update the BeliefDataFrame's sensor to be the intended sensor
            result["data"].sensor = result["sensor"]

            # Update all data sources in the BeliefsDataFrame to the data source representing the configured reporter
            result["data"].index = result["data"].index.set_levels(
                [self.data_source] * len(result["data"]),
                level="source",
                verify_integrity=False,
            )

        return results

    @staticmethod
    def validate_deserialized(values: dict, schema: Schema):
        schema.load(schema.dump(values))

    @classmethod
    def get_data_source_info(cls: type) -> dict:
        """
        Create and return the data source info, from which a data source lookup/creation is possible.

        See for instance get_data_source_for_job().
        """
        source_info = dict(
            source=current_app.config.get("FLEXMEASURES_DEFAULT_DATASOURCE")
        )  # default

        source_info["source_type"] = cls.__data_generator_base__
        source_info["model"] = cls.__name__

        return source_info

    @property
    def source_type(self) -> str | None:
        """The type of data source this data generator saves its data under.

        It is the kind of data generator it is, unless the data it computes says otherwise (see `AggregatorReporter.source_type`).
        `get_data_source_info` answers for the class, so the source of a data generator at work takes its type from here.
        """
        return self.__data_generator_base__

    @property
    def data_source(self) -> "DataSource":
        """DataSource property derived from the `source_info`: `source_type` (scheduler, forecaster or reporter), `model` (e.g AggregatorReporter)
        and `attributes`. It looks for a data source in the database the marges the `source_info` and, in case of not finding any, it creates a new one.
        This property gets created once and it's cached for the rest of the lifetime of the DataGenerator object.
        """

        from flexmeasures.data.services.data_sources import get_or_create_source

        if self._data_source is None:
            data_source_info = self.get_data_source_info()
            data_source_info["source_type"] = self.source_type

            data_source_info["attributes"] = self.get_data_source_attributes()

            self._data_source = get_or_create_source(
                **data_source_info, account=self.source_account
            )

        return self._data_source

    @property
    def source_account(self) -> Account | None:
        """The organisation this data generator's source belongs to.

        It is whatever `set_source_account` was told, and otherwise the organisation of the sensors this generator writes to.
        Without either, such as on public assets, it is the organisation providing the data, if the generator names one (see `get_provider_account`).
        Sensors of several organisations leave the source belonging to no organisation in particular.
        """
        if self._source_account is not None:
            return self._source_account
        return self.derive_source_account(self.output_sensors)

    def derive_source_account(self, output_sensors: list[Sensor]) -> Account | None:
        """Work out which organisation this generator's source belongs to from the sensors it writes to. See `source_account`."""
        # A public asset has no organisation, and writing to one does not make a generator the host's,
        # so public outputs are passed over rather than counted as a second answer.
        accounts = {
            sensor.generic_asset.owner
            for sensor in output_sensors
            if sensor.generic_asset is not None
            and sensor.generic_asset.owner is not None
        }
        if len(accounts) == 1:
            return accounts.pop()
        if len(accounts) > 1:
            # Refusing here would fail a schedule or a report over a question of provenance, so the source is left without an organisation.
            # It is said out loud because this is the only path on which newly computed data lands on a source belonging to none.
            # Migration c5e1a7b94d20 applies the same rule to the sources that predate it.
            current_app.logger.warning(
                "%s writes to sensors of %d organisations (%s), so its data source belongs to none of them."
                " Tell it which organisation it computes for, with `set_source_account`, to record under that organisation's own source.",
                self.__class__.__name__,
                len(accounts),
                sorted(account.id for account in accounts),
            )
            return None
        return self.get_provider_account()

    def get_data_source_attributes(self) -> dict:
        """Describe this generator's source without creating a database record."""
        attributes = {"data_generator": {}}
        if self._save_config:
            attributes["data_generator"]["config"] = self._config_schema.dump(
                self._config
            )
        if self._save_parameters:
            attributes["data_generator"]["parameters"] = self._clean_parameters(
                self._parameters_schema.dump(self._parameters)
            )
        return attributes

    def _clean_parameters(self, parameters: dict) -> dict:
        """Use this function to clean up the parameters dictionary from the
        fields that are not to be persisted to the DB as data source attributes (when save_parameters=True),
        e.g. because they are already stored as TimedBelief properties, or otherwise.

        Example:

            A DataGenerator has the following parameters: ["start", "end", "field1", "field2"] and we want just "field1" and "field2"
            to be persisted.

            Parameters provided to the `compute` method (input of the method `_clean_parameters`):
                parameters = {
                    "start" : "2023-01-01T00:00:00+02:00",
                    "end" : "2023-01-02T00:00:00+02:00",
                    "field1" : 1,
                    "field2" : 2
                }

            Parameters persisted to the DB (output of the method `_clean_parameters`):
                parameters = {"field1" : 1,"field2" : 2}
        """
        _parameters = deepcopy(parameters)
        fields_to_remove = ["start", "end", "resolution", "belief_time"]

        for field in fields_to_remove:
            _parameters.pop(field, None)

        # A reporter's input dumps these in kebab-case; a plugin's own input schema may still dump them in snake_case.
        fields_to_remove_input = [
            "event-starts-after",
            "event-ends-before",
            "prior",
            "event_starts_after",
            "event_ends_before",
            "belief_time",
            "resolution",
        ]

        for _input in _parameters["input"]:
            for field in fields_to_remove_input:
                _input.pop(field, None)

        return _parameters


DEFAULT_DATASOURCE_TYPES = [
    "user",
    "scheduler",
    "forecaster",
    "reporter",
    "demo script",
    "gateway",
    "market",
]


class SensorDataSource(db.Model):
    """Records that a data source has recorded beliefs for a sensor.

    This is a summary of ``timed_belief``, not an independent fact:
    the same information could be had with ``SELECT DISTINCT sensor_id, source_id FROM timed_belief``.
    Keeping it separately matters because that query costs a scan of the beliefs table,
    which is typically the largest in the database,
    to produce a relation bounded by the number of sensors times the number of sources.
    In practice that is a few thousand rows at most.

    .. note:: This is a *superset*.
       A pair is added when beliefs are saved, and is not removed when those beliefs are deleted,
       because deciding whether a pair has become stale needs exactly the scan this table exists to avoid.
       So read a row as "this source has recorded for this sensor at some point",
       not "this source has beliefs stored for this sensor right now".
       ``Sensor.search_data_sources`` still consults ``timed_belief`` directly whenever time filters are given,
       so time-bounded questions stay exact.
    """

    __tablename__ = "sensor_data_source"

    sensor_id = db.Column(
        db.Integer,
        db.ForeignKey("sensor.id", ondelete="CASCADE"),
        primary_key=True,
    )
    source_id = db.Column(
        db.Integer,
        db.ForeignKey("data_source.id", ondelete="CASCADE"),
        primary_key=True,
    )

    def __repr__(self) -> str:
        return f"<SensorDataSource sensor={self.sensor_id} source={self.source_id}>"


# The unique index that refuses identical data sources.
DATA_SOURCE_UNIQUE_INDEX = "data_source_identity_idx"
# What identifies a data source.
# A unique constraint on these columns would treat NULLs as distinct, and so never refuse a second identical source without a user or account.
# PostgreSQL can be told otherwise, with NULLS NOT DISTINCT, but only from version 15, which FlexMeasures does not require.
# Indexing expressions that replace NULLs needs no such minimum: it makes NULLs count as equal whatever the version,
# where they also count as equal to an empty string (or to -1, or to an empty hash).
DATA_SOURCE_IDENTITY_EXPRESSIONS = (
    "name",
    "coalesce(type, '')",
    "coalesce(user_id, -1)",
    "coalesce(account_id, -1)",
    "coalesce(model, '')",
    "coalesce(version, '')",
    "coalesce(attributes_hash, '\\x'::bytea)",
)


class DataSource(db.Model, tb.BeliefSourceDBMixin):
    """Each data source is a data-providing entity."""

    __tablename__ = "data_source"
    __table_args__ = (
        db.Index(
            DATA_SOURCE_UNIQUE_INDEX,
            *(text(expression) for expression in DATA_SOURCE_IDENTITY_EXPRESSIONS),
            unique=True,
        ),
    )

    # The type of data source (e.g. user, forecaster or scheduler)
    # just a string, but preferably one of DEFAULT_DATASOURCE_TYPES
    type = db.Column(db.String(80), default="")

    # The id of the user source (can link e.g. to fm_user table).
    # No DB-level FK so that deleting a user preserves the lineage reference in this column.
    # Not unique, as a user may record data under sources of several types, such as a user source and a forecaster source.
    user_id = db.Column(db.Integer, nullable=True, index=True)
    # So `User.data_source` lists all of a user's sources, oldest first; look up the one of a given type, rather than taking the first.
    user = db.relationship(
        "User",
        primaryjoin="DataSource.user_id == User.id",
        foreign_keys="[DataSource.user_id]",
        backref=db.backref(
            "data_source", lazy=True, passive_deletes="all", order_by="DataSource.id"
        ),
        passive_deletes="all",
    )

    # The account this data source belongs to (populated from user.account for user-type sources).
    # No DB-level FK so that deleting an account preserves the lineage reference in this column.
    account_id = db.Column(db.Integer, nullable=True)
    account = db.relationship(
        "Account",
        primaryjoin="DataSource.account_id == Account.id",
        foreign_keys="[DataSource.account_id]",
        backref=db.backref(
            "data_sources", lazy=True, passive_deletes="all", order_by="DataSource.id"
        ),
        passive_deletes="all",
    )

    attributes = db.Column(MutableDict.as_mutable(JSONB), nullable=False, default={})

    attributes_hash = db.Column(db.LargeBinary(length=256))

    # The model and version of a script source
    model = db.Column(db.String(80), nullable=True)
    version = db.Column(
        db.String(17),  # length supports up to version 999.999.999dev999
        nullable=True,
    )

    @property
    def sensors(self) -> list:
        """Return all Sensor objects that this data source has recorded beliefs for.

        Reads the ``sensor_data_source`` summary rather than ``timed_belief``.
        Answering this from the beliefs table would mean scanning it in ``source_id`` order,
        which no index serves, to produce a handful of rows.

        See :class:`SensorDataSource` for the superset semantics:
        a sensor stays listed after its beliefs from this source are deleted.
        """
        from flexmeasures.data.models.time_series import Sensor

        return db.session.scalars(
            select(Sensor).where(
                Sensor.id.in_(
                    select(SensorDataSource.sensor_id).where(
                        SensorDataSource.source_id == self.id
                    )
                )
            )
        ).all()

    _data_generator: ClassVar[DataGenerator | None] = None

    def __init__(
        self,
        name: str | None = None,
        type: str | None = None,
        user: User | None = None,
        attributes: dict | None = None,
        **kwargs,
    ):
        if user is not None:
            name = user.username
            # A user's source is of type user, unless it says what kind of data the user records under it, such as forecasts.
            type = type or "user"
            self.user = user
            # Prefer the FK column directly (avoids triggering a lazy load/autoflush).
            # Fall back to the account relationship for users not yet flushed to the DB
            # (where account_id may not be set on the column yet).
            if user.account_id is not None:
                self.account_id = user.account_id
            elif user.account is not None:
                self.account_id = user.account.id
        elif user is None and type == "user":
            raise TypeError("A data source cannot have type 'user' but no user set.")
        self.type = type

        if attributes is not None:
            self.attributes = attributes
            self.attributes_hash = DataSource.hash_attributes(attributes)
        else:
            # Otherwise, the attributes only default to {} when flushing/committing to the db
            kwargs["attributes"] = {}

        tb.BeliefSourceDBMixin.__init__(self, name=name)
        db.Model.__init__(self, **kwargs)

    def forget_data_generator(self) -> None:
        """Drop the data generator set up for this data source, so that the next use sets it up again from what is stored.

        Setting it up deserializes its config, so a sensor the config names that was deleted since only shows once it is set up again.
        """
        self._data_generator = None

    @property
    def data_generator(self) -> DataGenerator:
        if self._data_generator:
            return self._data_generator

        data_generator = None

        # Say which of the three it is, as only the last of them is answered by installing something.
        if self.type not in current_app.data_generators:
            raise NotImplementedError(
                f"Data source {self.id} is of type '{self.type}', which is not a kind of data generator."
            )
        if not self.model:
            raise NotImplementedError(
                f"Data source {self.id} names no data generator to set up."
            )
        generator_class = current_app.data_generators[self.type].get(self.model)
        if generator_class is None:
            # A data generator can save under a source of another type than its own kind (see `AggregatorReporter.source_type`),
            # so it is looked for among the other kinds of data generator, too.
            generator_types = [
                generator_type
                for generator_type, generators in current_app.data_generators.items()
                if generator_type != self.type and self.model in generators
            ]
            if len(generator_types) > 1:
                raise NotImplementedError(
                    f"Data source {self.id} is of type '{self.type}', and its data generator '{self.model}' is registered as more than one other kind of data generator"
                    f" ({', '.join(sorted(generator_types))}), so which one made its data is unclear."
                )
            if generator_types:
                generator_class = current_app.data_generators[generator_types[0]][
                    self.model
                ]
        if generator_class is None:
            raise DataGeneratorUnavailable(
                f"Data generator '{self.type}/{self.model}' is unavailable. Install or enable its plugin on the server and worker."
            )

        # fetch DataGenerator details
        data_generator_details = self.attributes.get("data_generator", {})
        config = data_generator_details.get("config", {})
        parameters = data_generator_details.get("parameters", {})

        # create DataGenerator class and add the parameters
        data_generator = generator_class(config=config)
        data_generator._parameters = parameters

        # assign the current DataSource (self) as its source
        data_generator._data_source = self

        self._data_generator = data_generator

        return self._data_generator

    @property
    def missing_members(self) -> list[int]:
        """The sensors that a data generator says it had to leave out of the data recorded under this source.

        An `AggregatorReporter` records an event that some of its group's members did not report under a source naming them,
        so its data can be told apart from a complete aggregate, which names none.

            >>> DataSource("Seita", type="reporter", attributes={"data_generator": {"config": {"missing-members": [3]}}}).missing_members
            [3]
            >>> DataSource("Seita", type="reporter").missing_members
            []

        """
        config = (self.attributes or {}).get("data_generator", {}).get("config") or {}
        return list(config.get("missing-members") or [])

    @property
    def label(self):
        """Human-readable label (preferably not starting with a capital letter, so it can be used in a sentence)."""
        if self.type == "user":
            return f"data entered by user {self.user.username}"  # todo: give users a display name
        elif self.type == "forecaster":
            return f"forecast by {self.name}"  # todo: give DataSource an optional db column to persist versioned models separately to the name of the data source?
        elif self.type == "scheduler":
            return f"schedule by {self.name}"
        elif self.type == "reporter":
            return f"report by {self.name}"
        elif self.type == "crawling script":
            return f"data retrieved from {self.name}"
        elif self.type in ("demo script", "CLI script"):
            return f"demo data entered by {self.name}"
        else:
            return f"data from {self.name}"

    @property
    def description(self):
        """Extended description.

        For example:

            >>> DataSource("Seita", type="forecaster", model="naive", version="1.2").description
            "Seita's naive forecaster v1.2"
            >>> DataSource("Seita", type="scheduler", model="StorageScheduler", version="2").description
            "Seita's StorageScheduler model v2"

        """
        descr = self.name
        if self.model:
            descr += f"'s {self.model} "
            # Mention the data source type unless the model name already mentions it
            descr += (
                self.type if self.type.lower() not in self.model.lower() else "model"
            )
            if self.version:
                descr += f" v{self.version}"
        return descr

    def __repr__(self) -> str:
        return "<Data source %r (%s)>" % (self.id, self.description)

    def __str__(self) -> str:
        return self.description

    @cached_property
    def as_dict(self) -> dict:
        raw_type = self.type or ""
        if "forecast" in raw_type.lower():
            _type = "forecaster"  # e.g. 'forecaster' or 'forecasting script'
        elif "schedul" in raw_type.lower():  # e.g. 'scheduler' or 'scheduling script'
            _type = "scheduler"
        else:
            _type = "other"
        return dict(
            id=self.id,
            name=self.name,
            model=self.model or "",
            version=self.version or "",
            type=_type,
            raw_type=raw_type,
            display_type=_type if _type != "other" else raw_type or "other",
            description=self.description,
        )

    def to_dict(self) -> dict:
        current_app.logger.warning(
            "DataSource().to_dict() is deprecated since v0.28.0 and should be replaced by the DataSource().as_dict property."
        )
        return self.as_dict

    @staticmethod
    def hash_attributes(attributes: dict) -> str:
        """Hash a dict of attributes to a fixed-length byte string.

        Keys are sorted before hashing so that the result is stable regardless of
        Python insertion order.  This matters because PostgreSQL JSONB serialises
        JSON object keys in **alphabetical** order, so a round-trip through the
        database changes the key order of the Python dict.  Without ``sort_keys``
        the hash computed from the freshly-loaded dict would differ from the hash
        that was stored when the :class:`DataSource` was first created, causing
        :func:`~flexmeasures.data.services.data_sources.get_or_create_source` to
        silently create a duplicate row.
        """
        return hashlib.sha256(
            json.dumps(attributes, sort_keys=True).encode("utf-8")
        ).digest()

    def get_attribute(self, attribute: str, default: Any = None) -> Any:
        """Looks for the attribute in the DataSource's attributes column."""
        return self.attributes.get(attribute, default)

    def has_attribute(self, attribute: str) -> bool:
        return attribute in self.attributes

    def set_attribute(self, attribute: str, value):
        self.attributes[attribute] = value


#: The source types of data generators. One generator may record under several of them:
#: an `AggregatorReporter` saves each event under the type of its inputs (a forecast of forecasts is a forecast).
DATA_GENERATOR_SOURCE_TYPES = ("forecaster", "reporter", "scheduler")


def source_family(source) -> tuple:
    """Tell the family of a source, within which versions are compared and a complete aggregate replaces a partial one.

    A family shares a name, type and model, except that the type of a data generator's source does not split its family,
    since one generator records under several data generator types (see `DATA_GENERATOR_SOURCE_TYPES`).
    Otherwise an aggregate saved as a forecast and one saved as a report, by the same reporter,
    would be compared as unrelated sources: by the order a caller happened to list them in, or by their ids.

        >>> source_family(DataSource("Seita", type="forecaster", model="AggregatorReporter")) == source_family(
        ...     DataSource("Seita", type="reporter", model="AggregatorReporter"))
        True
        >>> source_family(DataSource("Seita", type="CLI script")) == source_family(DataSource("Seita", type="demo script"))
        False
    """
    if source.type in DATA_GENERATOR_SOURCE_TYPES:
        return (source.name, "data generator", source.model)
    return (source.name, source.type, source.model)


def source_priorities(sources) -> dict:
    """Rank sources by version, then complete over partial, then by id, with a higher rank meaning a more recent version.

    Sources without a version are assumed to have version 0.0.0.
    A source that names no missing members outranks one that does (see `DataSource.missing_members`),
    so a complete aggregate replaces a partial one recorded with the same belief time, as `_select_latest_version_and_belief_per_event` also has it.
    """
    priority_order = sorted(
        sources,
        key=lambda s: (
            Version(s.version or "0.0.0"),
            not getattr(s, "missing_members", None),
            s.id if s.id is not None else -1,
        ),
    )
    return {source: rank for rank, source in enumerate(priority_order)}


def attributes_variant(source) -> bytes:
    """Hash what a source's attributes say about which data it records, leaving out the members it says it missed.

    Sources sharing a name, type, model and version but recording different attributes are distinct sources,
    whose data may have to coexist, as when a scheduler records its parameters in its source's attributes.
    The members a partial aggregate names as missing are the exception (see `DataSource.missing_members`):
    such a partial aggregate is meant to be replaced by the complete one, so it should end up in the same group.
    """
    attributes = deepcopy(dict(source.attributes or {}))
    data_generator = attributes.get("data_generator")
    if isinstance(data_generator, dict):
        config = data_generator.get("config")
        if isinstance(config, dict):
            config.pop("missing-members", None)
            if not config:
                del data_generator["config"]
        if not data_generator:
            del attributes["data_generator"]
    return DataSource.hash_attributes(attributes)


def keep_latest_version(
    bdf: tb.BeliefsDataFrame,
    one_deterministic_belief_per_event: bool = False,
) -> tb.BeliefsDataFrame:
    """Filters the BeliefsDataFrame to keep the latest version of each source per event or per belief.

    Sources are grouped into families (see `source_family`) and, within a family, by their attributes, where the members
    a partial aggregate names as missing do not count towards the attributes (see `attributes_variant`); within each group, only data from
    the latest version (breaking ties in favour of a source naming no missing members, and then by highest id) is kept, per event or per belief.
    Probabilistic beliefs are kept intact.

    :param bdf: The input `BeliefsDataFrame` containing `event_start` and source information.
    :param one_deterministic_belief_per_event:
                If `True`, keep the latest version per event.
                If `False`, keep the latest version per belief.

    :returns:   A new `BeliefsDataFrame` containing only the latest version of each source per event or belief.
    """
    if bdf.empty:
        return bdf

    # Sanitize BeliefsDataFrame by removing duplicate indices
    bdf = bdf.loc[~bdf.index.duplicated(keep="first"), :]

    # Group unique sources by family and attributes
    source_codes, unique_sources = pd.factorize(bdf.index.get_level_values("source"))
    group_keys: dict = {}
    group_per_source = np.empty(len(unique_sources), dtype=np.int64)
    for i, source in enumerate(unique_sources):
        key = (*source_family(source), attributes_variant(source))
        group_per_source[i] = group_keys.setdefault(key, len(group_keys))
    if len(group_keys) == len(unique_sources):
        # Every source is the sole member of its group, so nothing can be dropped
        return bdf

    # Prioritize each unique source within its group by version, then by id
    priorities = source_priorities(unique_sources)
    priority_per_source = np.array(
        [priorities[source] for source in unique_sources], dtype=np.int64
    )

    # Keep, per event (and belief) and source group, only the rows of the
    # highest-priority source, retaining probabilistic rows and row order
    index_levels = bdf.index.names
    event_column = "event_start" if "event_start" in index_levels else "event_end"
    group_keys_per_row = [
        bdf.index.get_level_values(event_column).asi8,
        group_per_source[source_codes],
    ]
    if not one_deterministic_belief_per_event:
        belief_column = (
            "belief_time" if "belief_time" in index_levels else "belief_horizon"
        )
        group_keys_per_row.append(bdf.index.get_level_values(belief_column).asi8)
    priority_per_row = pd.Series(priority_per_source[source_codes])
    winning_priority = (
        priority_per_row.groupby(group_keys_per_row).transform("max").to_numpy()
    )
    return bdf[priority_per_row.to_numpy() == winning_priority]
