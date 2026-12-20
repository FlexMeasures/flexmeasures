from __future__ import annotations

from collections import defaultdict
import json
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from tabulate import tabulate
from typing import Any, Type

import numpy as np
import pandas as pd
from flask import current_app
from marshmallow import ValidationError

from flexmeasures.data import db
from flexmeasures.data.models.data_sources import DataGenerator, DataSource
from flexmeasures.data.models.time_series import Sensor
from flexmeasures.data.models.generic_assets import GenericAsset as Asset
from flexmeasures.data.schemas.scheduling.config import (
    SchedulerConfigSchema,
    strip_momentary_flex_fields,
)
from flexmeasures.data.schemas.sensors import is_unset_sensor_reference
from flexmeasures.utils.coding_utils import deprecated
from .devices import INFLEXIBLE_DEVICE_KEYS
from .exceptions import WrongEntityException

SchedulerOutputType = pd.Series | list[dict[str, Any]] | None


def _json_safe(value: Any) -> Any:
    """Return `value` with anything JSON cannot hold replaced by a stable, serializable stand-in.

    A flex config usually reaches a scheduler serialized, so this changes nothing.
    A caller which deserialized it first, as ``flexmeasures add schedule`` does, hands over sensors, assets and quantities instead.

    A sensor or an asset is recorded by its id, which is what the serialized flex config names it by.
    Recording how it prints would tie the configuration to its name, so renaming a sensor would describe a different configuration,
    and two sensors sharing a name would describe the same one.
    Anything else is recorded by how it prints, so that the configuration is still described rather than lost.
    """

    def encode(obj: Any) -> Any:
        if isinstance(obj, (Sensor, Asset)):
            return obj.id
        return str(obj)

    return json.loads(json.dumps(value, default=encode))


# The fields of a serialized flex-context that stay at its top level, rather than counting for its electricity context.
# The top-level commitments stay there, too, as each of them names its own commodity.
# The deprecated price sensors do not stay there: like the other fields describing electricity, they are folded into a listed electricity context,
# which rejects them (see CommodityFlexContextSchema.forbid_deprecated_price_sensors), rather than leaving them unused at the top level.
TOP_LEVEL_FLEX_CONTEXT_KEYS = frozenset(("aggregate-power", "commitments"))


def _commodity_of(context: dict) -> str:
    return context.get("commodity", "electricity")


def _lists_electricity(flex_context: dict | list) -> bool:
    """Whether a serialized flex-context lists a commodity context for electricity."""
    if isinstance(flex_context, dict):
        flex_context = flex_context.get("commodities") or []
    return any(_commodity_of(context) == "electricity" for context in flex_context)


def _merge_contexts(context: dict, overriding_context: dict) -> dict:
    """Merge two serialized contexts for the same commodity, with the fields of the overriding context taking precedence.

    The inflexible-device keys form one field family:
    if the overriding context defines any of them, the whole family from the other context is shadowed,
    so the deprecated and newer keys never mix across sources (mixing is rejected by FlexContextSchema.check_inflexible_devices).
    """
    if any(key in overriding_context for key in INFLEXIBLE_DEVICE_KEYS):
        context = {k: v for k, v in context.items() if k not in INFLEXIBLE_DEVICE_KEYS}
    return {**context, **overriding_context}


def _split_flex_context(
    flex_context: dict | list, fold_electricity: bool
) -> tuple[dict, list[dict]]:
    """Split a serialized flex-context into its top-level fields and its commodity contexts.

    The fields at the top level of a flex-context passed as a dict describe electricity.
    When folding these into the electricity context,
    only the fields that stay at the top level (see TOP_LEVEL_FLEX_CONTEXT_KEYS) are returned as top-level fields,
    and the others make up the electricity context, together with any listed electricity context, whose own fields take precedence.

    :param flex_context:        The serialized flex-context.
    :param fold_electricity:    Whether to fold the top-level fields describing electricity into the electricity context.
    :returns:                   The top-level fields, and the commodity contexts.
    """
    if isinstance(flex_context, list):
        return {}, [dict(context) for context in flex_context]
    contexts = [dict(context) for context in flex_context.get("commodities") or []]
    top_level = {k: v for k, v in flex_context.items() if k != "commodities"}
    if not fold_electricity:
        return top_level, contexts
    electricity_fields = {
        k: v
        for k, v in top_level.items()
        if k not in TOP_LEVEL_FLEX_CONTEXT_KEYS and k != "commodity"
    }
    top_level = {k: v for k, v in top_level.items() if k in TOP_LEVEL_FLEX_CONTEXT_KEYS}
    for i, context in enumerate(contexts):
        if _commodity_of(context) == "electricity":
            contexts[i] = _merge_contexts(electricity_fields, context)
            break
    else:
        contexts.insert(0, {"commodity": "electricity", **electricity_fields})
    return top_level, contexts


def merge_flex_contexts(
    db_flex_context: dict, passed_flex_context: dict | list
) -> dict:
    """Merge a passed flex-context with the one stored on the asset (and its ancestors), with the passed fields taking precedence.

    A flex-context describing only electricity (a dict without commodity contexts) is merged field by field.
    Otherwise, the two flex-contexts are merged per commodity.
    The top-level fields of each describe electricity.
    If either flex-context lists an electricity context, or the passed one is a list, which has no top level,
    those fields are folded into the electricity context (except those in TOP_LEVEL_FLEX_CONTEXT_KEYS),
    so that it holds all fields for electricity, whichever form each flex-context came in.
    Otherwise, they stay at the top level, which then serves as the electricity context, as before.

    When folded, a top-level consumption price without a top-level production price also serves as the production price of the electricity context,
    unless that context sets its own production price.
    That way, the electricity context keeps the meaning that the top-level fields had,
    as a production price falls back to the consumption price at the top level,
    whereas a commodity context without a production price defaults to having no grid connection for production (see CommodityFlexContextSchema.fill_grid_connection_defaults).

    Commitments passed for electricity replace the stored top-level commitments, like they do in a flex-context describing only electricity.
    """
    if (
        isinstance(passed_flex_context, dict)
        and not passed_flex_context.get("commodities")
        and not db_flex_context.get("commodities")
    ):
        return _merge_contexts(db_flex_context, passed_flex_context)
    fold_electricity = (
        isinstance(passed_flex_context, list)
        or _lists_electricity(passed_flex_context)
        or _lists_electricity(db_flex_context)
    )
    db_top_level, db_contexts = _split_flex_context(db_flex_context, fold_electricity)
    passed_top_level, passed_contexts = _split_flex_context(
        passed_flex_context, fold_electricity
    )
    if any(
        "commitments" in context
        for context in passed_contexts
        if _commodity_of(context) == "electricity"
    ):
        db_top_level.pop("commitments", None)
    contexts = []
    for passed_context in passed_contexts:
        commodity = _commodity_of(passed_context)
        i = next(
            (i for i, c in enumerate(db_contexts) if _commodity_of(c) == commodity),
            None,
        )
        if i is None:
            contexts.append(passed_context)
        else:
            contexts.append(_merge_contexts(db_contexts.pop(i), passed_context))
    contexts.extend(db_contexts)
    if fold_electricity and any(
        _has_consumption_price_without_production_price(flex_context)
        for flex_context in (db_flex_context, passed_flex_context)
    ):
        for context in contexts:
            if _commodity_of(context) == "electricity":
                context.setdefault("production-price", context["consumption-price"])
                break
    return {**_merge_contexts(db_top_level, passed_top_level), "commodities": contexts}


def _has_consumption_price_without_production_price(flex_context: dict | list) -> bool:
    """Whether the top level of a serialized flex-context sets a consumption price, but no production price."""
    return (
        isinstance(flex_context, dict)
        and "consumption-price" in flex_context
        and "production-price" not in flex_context
    )


_DROP = object()


def _is_stock_field(key: str) -> bool:
    """Whether a serialized flex-model field belongs to a stock: the state-of-charge sensor or one of the soc-* fields."""
    return key == "state-of-charge" or key.startswith("soc-")


def _stored_stock_shares(
    entries: list[dict], asset_ids: list[int | None], db_flex_model: dict[int, dict]
) -> list[str]:
    """Decide, per passed flex-model entry, how much of its asset's stored stock it takes.

    An asset stores at most one stock, but a request may hold several entries for that asset.
    Handing the stored stock to each of them would have several entries define the same stock,
    so for an asset whose stored flex-model refers to a state-of-charge sensor:

    - An entry that defines its own state-of-charge takes none of the stored stock fields.
    - Of the other entries, the first that gives soc-* fields of its own (else the first) holds the stored stock: it takes all of it.
    - Another entry that gives soc-* fields of its own is a stock of its own, such as a second charging session, and takes none of it.
    - Another entry without soc-* fields of its own shares the stored stock, such as a battery's second power sensor:
      it takes the state-of-charge sensor, while the soc-* fields stay with the holder.

    :param entries:         The passed (serialized) flex-model entries.
    :param asset_ids:       The asset ID of each entry, or None if it has none.
    :param db_flex_model:   The stored (serialized) flex-models, by asset ID.
    :returns:               Per entry: "all", "sensor" or "none".
    """

    def gives_soc_fields(entry: dict) -> bool:
        return any(_is_stock_field(k) and k != "state-of-charge" for k in entry)

    shares = ["all"] * len(entries)
    for asset_id, stored in db_flex_model.items():
        stored_soc = stored.get("state-of-charge")
        if not (isinstance(stored_soc, dict) and "sensor" in stored_soc):
            # Without a stored state-of-charge sensor, each entry has a stock of its own anyway.
            continue
        indices = [i for i, a in enumerate(asset_ids) if a == asset_id]
        for i in indices:
            if "state-of-charge" in entries[i]:
                shares[i] = "none"
        candidates = [i for i in indices if "state-of-charge" not in entries[i]]
        if not candidates:
            continue
        with_soc_fields = [i for i in candidates if gives_soc_fields(entries[i])]
        holder = with_soc_fields[0] if with_soc_fields else candidates[0]
        for i in candidates:
            if i != holder:
                shares[i] = "none" if gives_soc_fields(entries[i]) else "sensor"
    return shares


def _refuse_unset_sensor_references(value: Any, config_name: str) -> None:
    """Refuse a sensor reference without a sensor in a passed flex-config.

    Only sensor deletion leaves such a reference behind, in a stored flex-config, for its owner to pick a new sensor for.

    :raises ValidationError: naming the flex-config the reference was passed in.
    """
    if is_unset_sensor_reference(value):
        raise ValidationError(
            f'A sensor reference in the {config_name} has no sensor (`"sensor": null`), which is how FlexMeasures marks a reference whose sensor was deleted.'
            " Pick a sensor for it, or replace the reference with a fixed value."
        )
    if isinstance(value, dict):
        for v in value.values():
            _refuse_unset_sensor_references(v, config_name)
    elif isinstance(value, list):
        for v in value:
            _refuse_unset_sensor_references(v, config_name)


def _resolve_unset_sensor_references(value: Any, path: str) -> Any:
    """Stand in for each sensor reference whose sensor was deleted, until its owner picks a new sensor for it.

    A reference with a default is replaced by its default, as a fixed value.
    A reference without one is dropped, so the field is treated as unset.
    Either way, a warning names the field, as the schedule no longer follows the sensor its owner picked.

    :param value:   A serialized flex-config, or a part of it.
    :param path:    Where in the flex-config the value is, for the warning.
    :returns:       The value with each such reference resolved, or `_DROP` for a reference to drop.
    """
    if is_unset_sensor_reference(value):
        if "default" in value:
            current_app.logger.warning(
                f"The sensor referenced at `{path}` was deleted, so its default ({value['default']}) is used as a fixed value until a new sensor is picked."
            )
            return value["default"]
        current_app.logger.warning(
            f"The sensor referenced at `{path}` was deleted, and the reference has no default, so it is ignored until a new sensor is picked."
        )
        return _DROP
    if isinstance(value, dict):
        resolved_dict = {}
        for k, v in value.items():
            resolved = _resolve_unset_sensor_references(v, f"{path} > {k}")
            if resolved is not _DROP:
                resolved_dict[k] = resolved
        return resolved_dict
    if isinstance(value, list):
        resolved_list = []
        for i, v in enumerate(value):
            resolved = _resolve_unset_sensor_references(v, f"{path} > {i}")
            if resolved is not _DROP:
                resolved_list.append(resolved)
        return resolved_list
    return value


class Scheduler(DataGenerator):
    """
    Superclass for all FlexMeasures Schedulers.

    A scheduler currently computes the schedule for one flexible asset.
    TODO: extend to multiple flexible assets.

    The scheduler knows the power sensor of the flexible asset.
    It also knows the basic timing parameter of the schedule (start, end, resolution),
    including the point in time when knowledge can be assumed to be available (belief_time).

    Furthermore, the scheduler needs to have knowledge about the asset's flexibility model,
    which says under what constraints the schedule may be optimized,
    and about the system's flexibility context, which says which other sensors are relevant, e.g. prices.
    These two flexibility configurations are usually fed in from outside, so the scheduler should check them.
    The deserialize_flex_config function can be used for that.

    """

    __version__ = None
    __author__ = None
    __data_generator_base__ = "scheduler"

    _config_schema = SchedulerConfigSchema()
    _save_config = True

    sensor: Sensor | None = None
    asset: Asset | None = None

    start: datetime
    end: datetime
    resolution: timedelta
    belief_time: datetime

    round_to_decimals: int

    flex_model: list[dict] | dict | None = None
    flex_context: dict | None = None
    stock_groups: dict | None = None
    #: Typed classification of the flex config (see planning.devices.DeviceInventory);
    #: derived state, (re)built when the flex config is deserialized.
    device_inventory = None

    fallback_scheduler_class: "Type[Scheduler] | None" = None
    info: dict | None = None

    config_deserialized = False  # This flag allows you to let the scheduler skip checking config, like timing, flex_model and flex_context

    # set to True if the Scheduler supports triggering on an Asset or False
    # if the Scheduler expects a Sensor
    supports_scheduling_an_asset = False

    return_multiple: bool = False

    @staticmethod
    def _build_stock_groups(flex_model: list[dict]) -> dict:
        """
        Build stock groups where devices sharing the same state-of-charge sensor are grouped together.

        Deprecated: use ``DeviceInventory.stock_groups`` (see ``planning.devices``),
        which classifies flex-model entries once and keeps stock-group keys in sync
        with the stock parameters. Note that this function's synthetic keys (for
        devices without a state-of-charge sensor) depend on the length of the passed
        list, so they only match ``stock_models`` keys built from the same list.
        """
        groups = defaultdict(list)
        soc_usage = defaultdict(list)

        for d, fm in enumerate(flex_model):
            soc = fm.get("state_of_charge")
            if soc is not None:
                if hasattr(soc, "id"):
                    soc_id = soc.id
                elif isinstance(soc, dict) and "sensor" in soc:
                    sensor = soc["sensor"]
                    soc_id = sensor.id if hasattr(sensor, "id") else sensor
                else:
                    soc_id = soc

                soc_usage[soc_id].append(d)

        for soc_id, device_list in soc_usage.items():
            groups[soc_id] = device_list

        already_grouped = {dev for group in groups.values() for dev in group}
        missing_soc_sensor_i = -len(flex_model)
        for d in range(len(flex_model)):
            if d not in already_grouped:
                groups[missing_soc_sensor_i].append(d)
                missing_soc_sensor_i += 1

        return dict(groups)

    def __init__(
        self,
        sensor: Sensor | None = None,  # deprecated
        start: datetime | None = None,
        end: datetime | None = None,
        resolution: timedelta | None = None,
        belief_time: datetime | None = None,
        asset_or_sensor: Asset | Sensor | None = None,
        round_to_decimals: int | None = 6,
        flex_model: list[dict] | dict | None = None,
        flex_context: dict | None = None,
        return_multiple: bool = False,
    ):
        """
        Initialize a new Scheduler.

        TODO: We might adapt the class design, so that a Scheduler object is initialized with configuration parameters,
        and can then be used multiple times (via compute()) to compute schedules of different kinds, e.g.
        - If we started later (put in a later start), what would the schedule be?
        - If we could change set points less often (put in a coarser resolution), what would the schedule be?
        - If we knew what was going to happen (put in a later belief_time), what would the schedule have been?
        For now, we don't see the best separation between config and state parameters (esp. within flex models).
        E.g. start and flex_model[soc_at_start] are intertwined.
        """

        if sensor is not None:
            current_app.logger.warning(
                "The `sensor` keyword argument is deprecated. Please, consider using the argument `asset_or_sensor`."
            )
            asset_or_sensor = sensor

        if self.supports_scheduling_an_asset and isinstance(asset_or_sensor, Sensor):
            raise WrongEntityException(
                f"The scheduler class {self.__class__.__name__} expects an Asset object but a Sensor was provided."
            )

        self.sensor = None
        self.asset = None

        if isinstance(asset_or_sensor, Sensor):
            self.sensor = asset_or_sensor
        elif isinstance(asset_or_sensor, Asset):
            self.asset = asset_or_sensor
        else:
            raise WrongEntityException(
                f"The scheduler class {self.__class__.__name__} expects an Asset or Sensor objects but an object of class `{asset_or_sensor.__class__.__name__}` was provided."
            )

        self.start = start
        self.end = end
        self.resolution = resolution
        self.belief_time = belief_time
        self.round_to_decimals = round_to_decimals
        # The data generator state, kept per instance rather than per class.
        self._config = None
        self._data_source = None
        self._flex_config_collected = False
        if flex_model is None:
            flex_model = {}
        self.flex_model = flex_model
        if flex_context is None:
            flex_context = {}
        self.flex_context = flex_context

        if self.info is None:
            self.info = dict(scheduler=self.__class__.__name__)

        self.return_multiple = return_multiple

    def compute_schedule(self) -> pd.Series | None:
        """
        Overwrite with the actual computation of your schedule.

        Deprecated method in v0.14. As an alternative, use Scheduler.compute().
        """
        return self.compute()

    def compute(self) -> SchedulerOutputType:
        """
        Overwrite with the actual computation of your schedule.
        """

        return None

    @classmethod
    def get_data_source_info(cls: type) -> dict:
        """
        Create and return the data source info, from which a data source lookup/creation is possible.
        See for instance get_data_source_for_job().
        """
        source_info = dict(
            model=cls.__name__, version="1", name="Unknown author"
        )  # default

        if hasattr(cls, "__version__"):
            source_info["version"] = str(cls.__version__)
        else:
            current_app.logger.warning(
                f"Scheduler {cls.__name__} loaded, but has no __version__ attribute."
            )
        if hasattr(cls, "__author__"):
            source_info["name"] = str(cls.__author__)
        else:
            current_app.logger.warning(
                f"Scheduler {cls.__name__} has no __author__ attribute."
            )
        return source_info

    def resolve_flex_config(self) -> dict:
        """The serialized flex config this scheduler computes with, which is what its data source records.

        By default, that is the flex config as it was passed in.
        A scheduler which also reads flex config from the asset tree should override this,
        so that its data source describes the configuration the scheduler actually used.

        The config is kept serialized, as the trigger message and the asset tree spell it,
        because a deserialized flex config holds sensors, quantities and time series, which do not survive a round trip.
        """
        if self.asset is not None:
            asset_id = self.asset.id
        elif self.sensor is not None:
            asset_id = self.sensor.generic_asset.id
        else:
            asset_id = None
        return {
            "asset": asset_id,
            # Take the snapshot through `_json_safe`, which yields plain JSON structures.
            # Deep-copying instead would carry sensors and assets along, detached from the session,
            # and the copy would be read long after the objects it copied had been expired by a commit.
            "flex-model": strip_momentary_flex_fields(_json_safe(self.flex_model)),
            "flex-context": strip_momentary_flex_fields(_json_safe(self.flex_context)),
        }

    def record_config(self, config: dict) -> None:
        """Record `config` on this scheduler's data source, rather than the config it resolves itself.

        A device job of a sequential schedule uses the configuration of the request it belongs to,
        so that one request records one schedule per sensor, rather than one per device's own slice of the flex-model.
        """
        self._config = config
        self._data_source = None

    @property
    def data_source(self) -> DataSource:
        """The data source describing this scheduler, its version and its configuration.

        Unlike reporters and forecasters, a scheduler names its source after the scheduler's author,
        and versions it by the scheduler's ``__version__``, so this does not defer to `DataGenerator.data_source`.
        What it does share is that the configuration is part of the source's identity:
        two schedules computed under different flex configs are recorded by different sources.
        """
        from flexmeasures.data.services.data_sources import get_or_create_source

        if self._data_source is None:
            if self._config is None:
                self._config = self.resolve_flex_config()
            source_info = self.get_data_source_info()
            self._data_source = get_or_create_source(
                source=source_info["name"],
                source_type=self.__data_generator_base__,
                model=source_info["model"],
                version=source_info["version"],
                attributes={
                    "data_generator": {
                        "config": _json_safe(self._config_schema.dump(self._config))
                    }
                },
                account=self.source_account,
            )
        return self._data_source

    @property
    def source_account(self):
        """The organisation whose asset is being scheduled, which the schedule is computed for.

        A scheduler is always handed an asset or a sensor, so it knows this without being told,
        where a reporter or a forecaster goes by the sensors it writes to.
        """
        if self._source_account is not None:
            return self._source_account
        scheduled = self.asset if self.asset is not None else self.sensor
        if scheduled is None:
            return None
        asset = scheduled if self.asset is not None else scheduled.generic_asset
        return asset.owner

    def persist_flex_model(self):
        """
        If useful, (parts of) the flex model can be persisted here,
        e.g. as asset attributes, sensor attributes or as sensor data (beliefs).
        """
        pass

    @staticmethod
    def _get_sensor_or_raise(sensor_id: int) -> Sensor:
        """Look up a sensor by ID; raise ValueError if missing (SensorIdField style)."""
        sensor = db.session.get(Sensor, sensor_id)
        if sensor is None:
            raise ValueError(f"No sensor found with ID {sensor_id}.")
        return sensor

    def collect_flex_config(self):  # noqa: C901
        """Merge the flex-config from the db (from the asset and its ancestors) with the initialization flex-config.

        Note that self.flex_context overrides db_flex_context (from the asset and its ancestors).
        Merging twice would be wrong rather than merely wasteful, so this returns early when it already ran.

        A stored sensor reference whose sensor was deleted is resolved here (see `_resolve_unset_sensor_references`),
        while a passed one is refused.
        """
        # Tolerate a subclass which does not call this class's __init__, as plugins may not.
        if getattr(self, "_flex_config_collected", False):
            return
        _refuse_unset_sensor_references(self.flex_context, "flex-context")
        _refuse_unset_sensor_references(self.flex_model, "flex-model")
        self._flex_config_collected = True
        if self.asset is not None:
            asset = self.asset
        else:
            asset = self.sensor.generic_asset

        # Merge the passed flex_context with the db_flex_context by matching commodities
        if isinstance(self.flex_context, (dict, list)):
            self.flex_context = merge_flex_contexts(
                asset.get_flex_context(), self.flex_context
            )

        # Merge the passed flex_model with the db_flex_model by matching asset IDs
        db_flex_model = asset.get_flex_model()
        amended_flex_model = []
        asset_ids = []
        flex_model = self.flex_model.copy()
        if not isinstance(self.flex_model, list):
            # To enable the matching of the passed flex_model with db_flex_models, we need to find out the asset ID
            if "asset" not in flex_model:
                if self.asset is not None:
                    flex_model["asset"] = asset.id
                else:
                    flex_model["asset"] = self.sensor.generic_asset.id
            # Listify the flex-model for the next code block, which actually does the merging with the db_flex_model
            flex_model = [flex_model]

        # Find which asset is relevant for a given device model in the flex-model from the trigger message
        for flex_model_d in flex_model:
            asset_id = flex_model_d.get("asset")
            if asset_id is None:
                sensor_id = flex_model_d.get("sensor")
                if sensor_id is not None:
                    asset_id = self._get_sensor_or_raise(sensor_id).asset_id
                else:
                    soc_sensor_ref = flex_model_d.get("state-of-charge")
                    if soc_sensor_ref is not None:
                        asset_id = self._get_sensor_or_raise(
                            soc_sensor_ref["sensor"]
                        ).asset_id
            asset_ids.append(asset_id)

        # Merge each entry with the stored flex-model of its asset, handing out a stored stock as `_stored_stock_shares` decides
        shares = _stored_stock_shares(flex_model, asset_ids, db_flex_model)
        for flex_model_d, asset_id, share in zip(flex_model, asset_ids, shares):
            if asset_id in db_flex_model:
                stored = db_flex_model[asset_id]
                if share == "sensor":
                    stored = {
                        k: v
                        for k, v in stored.items()
                        if not _is_stock_field(k) or k == "state-of-charge"
                    }
                elif share == "none":
                    stored = {k: v for k, v in stored.items() if not _is_stock_field(k)}
                flex_model_d = {**stored, **flex_model_d}
            amended_flex_model.append(flex_model_d)
        amended_db_flex_model = [
            {**v, "asset": k} for k, v in db_flex_model.items() if k not in asset_ids
        ]
        combined_flex_model = amended_db_flex_model + amended_flex_model
        # For the single-asset case, revert the flex-model listification
        if (
            len(combined_flex_model) == 1
            and "sensor" not in combined_flex_model[0]
            and self.asset is None
        ):
            # Single-asset case
            self.flex_model = combined_flex_model[0]
        else:
            # Multi-asset case
            self.flex_model = combined_flex_model

        self.flex_context = _resolve_unset_sensor_references(
            self.flex_context, "flex-context"
        )
        self.flex_model = _resolve_unset_sensor_references(
            self.flex_model, "flex-model"
        )

    def deserialize_config(self):
        """
        Check all configurations we have, throwing either ValidationErrors or ValueErrors.
        Other code can decide if/how to handle those.
        """
        # Record the configuration while it is still serialized, as the data source stores it.
        self._config = self.resolve_flex_config()
        self.deserialize_timing_config()
        self.deserialize_flex_config()
        self.config_deserialized = True

    def deserialize_timing_config(self):
        """
        Check if the timing of the schedule is valid.
        Raises ValueErrors.
        """
        if self.start > self.end:
            raise ValueError(f"Start {self.start} cannot be after end {self.end}.")
        # TODO: check if resolution times X fits into schedule length
        # TODO: check if scheduled events would start "on the clock" w.r.t. resolution (see GH#10)

    def deserialize_flex_config(self):
        """
        Check if the flex model and flex context are valid. Should be overwritten.

        Ideas:
        - Apply a schema to check validity (see in-built flex model schemas)
        - Check for inconsistencies between settings (can also happen in Marshmallow)
        - fill in missing values from the scheduler's knowledge (e.g. sensor attributes)

        Raises ValidationErrors or ValueErrors.
        """
        pass


@dataclass
class Commitment:
    """Contractual commitment specifying prices for deviating from a given position.

    Attributes:
    :name:      Name of the commitment.
    :device:    Device to which the commitment pertains. If None, the commitment pertains to the EMS.
    :index:     Pandas DatetimeIndex defining the time slots to which the commitment applies.
                The index is shared by the group, quantity, upwards_deviation_price and downwards_deviation_price Pandas Series.
    :_type:     'any' or 'each'. Any deviation is penalized via 1 group, whereas each deviation is penalized via n groups.
    :group:     Each time slot is assigned to a group. Deviations are determined for each group.
                The deviation of a group is determined by the time slot with the maximum deviation within that group.
    :quantity:  The deviation for each group is determined with respect to this quantity.
                Can be initialized with a constant value, but always returns a Pandas Series (see also the `index` parameter).
    :upwards_deviation_price:
                The deviation in the upwards direction is priced against this price. Use a positive price to set a penalty.
                Can be initialized with a constant value, but always returns a Pandas Series (see also the `index` parameter).
    :downwards_deviation_price:
                The deviation in the downwards direction is priced against this price. Use a negative price to set a penalty.
                Can be initialized with a constant value, but always returns a Pandas Series (see also the `index` parameter).
    """

    name: str
    device: pd.Series = None
    device_group: pd.Series = None
    index: pd.DatetimeIndex = field(repr=False, default=None)
    _type: str = field(repr=False, default="each")
    group: pd.Series = field(init=False)
    quantity: pd.Series = 0
    upwards_deviation_price: pd.Series = 0
    downwards_deviation_price: pd.Series = 0
    commodity: str | pd.Series | None = None
    #: Stock key of the stock the commitment pertains to (StockCommitments only).
    #: When set, the solver couples the commitment to the stock group as a whole,
    #: rather than to the device index named by ``device``.
    stock: int | None = None
    #: Who defined the commitment: "scheduler" for commitments the scheduler sets up
    #: internally, "custom" for user-given commitments (from the flex-context).
    #: Used to disambiguate cost reporting when names collide.
    provenance: str = "scheduler"

    def __post_init__(self):
        # device_group is a device→label lookup table, not a time series;
        # exclude it from automatic time-series index coercion.
        if (
            isinstance(self, FlowCommitment)
            and isinstance(self.commodity, pd.Series)
            and self.device is not None
        ):
            devices = extract_devices(self.device)
            missing = set(devices) - set(self.commodity.index)
            if missing:
                raise ValueError(f"commodity mapping missing for devices: {missing}")

        series_attributes = [
            attr
            for attr, _type in self.__annotations__.items()
            if _type == "pd.Series"
            and hasattr(self, attr)
            and attr not in ("device_group", "commodity")
        ]
        for series_attr in series_attributes:
            val = getattr(self, series_attr)

            # Convert from single-column DataFrame to Series
            if isinstance(val, pd.DataFrame):
                val = val.squeeze()
                setattr(self, series_attr, val)

            # Try to set the time series index for the commitment
            if (
                self.index is None
                and isinstance(getattr(self, series_attr), pd.Series)
                and isinstance(val.index, pd.DatetimeIndex)
            ):
                self.index = val.index

        if self.index is None:
            raise ValueError(
                "Commitment must be initialized with a pd.DatetimeIndex. Hint: use the `index` argument."
            )

        # Force type conversion of repr fields to pd.Series
        for series_attr in series_attributes:
            val = getattr(self, series_attr)
            if not isinstance(val, pd.Series):
                setattr(self, series_attr, pd.Series(val, index=self.index))

        # Fill NaN prices with zero prices
        self.upwards_deviation_price = self.upwards_deviation_price.fillna(0)
        self.downwards_deviation_price = self.downwards_deviation_price.fillna(0)

        if self._type == "any":
            # any grouping can be made here, if timeslots differ in up/down prices or qty
            up = self.upwards_deviation_price
            down = self.downwards_deviation_price
            qty = self.quantity

            # If everything is constant, keep one group
            if up.nunique() == 1 and down.nunique() == 1 and qty.nunique() == 1:
                self.group = pd.Series(0, index=self.index)
            else:
                # Group boundaries when ANY of the three series changes
                up_change = up != up.shift()
                down_change = down != down.shift()
                qty_change = qty != qty.shift()

                boundary = up_change | down_change | qty_change

                group_id = boundary.cumsum() - 1
                group_id.iloc[0] = 0

                self.group = pd.Series(group_id.to_numpy(), index=self.index)

        elif self._type == "each":
            # Each time step forms its own group
            self.group = pd.Series(list(range(len(self.index))), index=self.index)
        else:
            raise ValueError('Commitment `_type` must be "any" or "each".')

        # Name the Series as expected by our device scheduler
        self.device = self.device.rename("device")
        self.quantity = self.quantity.rename("quantity")
        self.upwards_deviation_price = self.upwards_deviation_price.rename(
            "upwards deviation price"
        )
        self.downwards_deviation_price = self.downwards_deviation_price.rename(
            "downwards deviation price"
        )
        self.group = self.group.rename("group")
        self._init_device_group()

    def _init_device_group(self):
        # Extract device universe (empty for EMS-level commitments where device was None)
        if isinstance(self.device, pd.Series):
            devices = extract_devices(self.device)
        else:
            devices = [self.device]

        devices = list(devices)

        # EMS-level commitment: no device assignments, leave device_group empty.
        if not devices:
            self.device_group = pd.Series(dtype=object, name="device_group")
            return

        # Default: one group per device (backwards compatible)
        if self.device_group is None:
            self.device_group = pd.Series(
                range(len(devices)), index=devices, name="device_group"
            )
        else:
            if not isinstance(self.device_group, pd.Series):
                self.device_group = pd.Series(
                    self.device_group, index=devices, name="device_group"
                )
            # Validate custom grouping
            missing = set(devices) - set(self.device_group.index)
            if missing:
                raise ValueError(
                    f"device_group missing assignments for devices: {missing}"
                )
            self.device_group = self.device_group.loc[devices]
            self.device_group.name = "device_group"

    def pretty_print(self):
        """
        Pretty-print a list of Commitment objects as tabulated pandas DataFrames.

        For each Commitment, a DataFrame indexed by time is created containing
        the commitment name, device values, group index, quantity, and any available
        upward or downward deviation prices. Each commitment is printed separately
        in a readable table format, making this function suitable for debugging,
        logging, and interactive inspection.
        """
        df = self.to_frame()
        df = pd.DataFrame(index=df.device.index)

        df["commitment"] = self.name
        df["device"] = self.device
        df["group"] = self.group
        df["quantity"] = self.quantity

        if hasattr(self, "upwards_deviation_price"):
            df["up_price"] = self.upwards_deviation_price

        if hasattr(self, "downwards_deviation_price"):
            df["down_price"] = self.downwards_deviation_price

        if not df.empty:
            print(tabulate(df, headers=df.columns, tablefmt="fancy_grid"))

    def to_frame(self) -> pd.DataFrame:
        """Contains all info, including the name (so the solver can identify the commitment in error messages)."""
        df = pd.concat(
            [
                self.device,
                self.quantity,
                self.upwards_deviation_price,
                self.downwards_deviation_price,
                self.group,
                pd.Series(self.__class__, index=self.index, name="class"),
                pd.Series(self.name, index=self.index, name="name"),
            ],
            axis=1,
        )
        # Map device → device_group.
        # For EMS-level commitments (device was None, now a NaN series) there are
        # no device assignments, so device_group is an empty Series and we must not
        # call map_device_to_group (it would KeyError on the NaN values).
        devices = extract_devices(self.device)
        if devices:
            df["device_group"] = map_device_to_group(self.device, self.device_group)
        else:
            df["device_group"] = (
                np.nan
            )  # EMS-level: handled by ems_flow_commitment_equalities

        # commodity
        if getattr(self, "commodity", None) is None:
            df["commodity"] = None
        elif isinstance(self.commodity, pd.Series):
            # commodity is a device→commodity mapping, like device_group
            if self.device is None:
                df["commodity"] = None
            else:
                df["commodity"] = map_device_to_group(self.device, self.commodity)
        else:
            # scalar commodity
            df["commodity"] = self.commodity

        # stock key (scalar; set on stock-scoped StockCommitments)
        df["stock"] = self.stock

        return df


class FlowCommitment(Commitment):
    """NB index contains event start, while quantity applies to average flow between event start and end."""

    pass


class StockCommitment(Commitment):
    """NB index contains event start, while quantity applies to stock at event end."""

    pass


"""
Deprecations
"""

Scheduler.compute_schedule = deprecated(Scheduler.compute, "0.14")(
    Scheduler.compute_schedule
)


def extract_devices(device):
    """
    Return a flat list of unique device identifiers from:
    - scalar device
    - Series of scalars
    - Series of iterables (e.g. [0, 1])
    """
    if device is None:
        return []

    if isinstance(device, pd.Series):
        values = device.dropna().values
    else:
        values = [device]

    devices = set()
    for v in values:
        if isinstance(v, Iterable) and not isinstance(v, (str, bytes)):
            devices.update(v)
        else:
            devices.add(v)

    return list(devices)


def map_device_to_group(device_series, device_group_map):
    """
    Map device identifiers to device_group.

    - scalar device → group label
    - iterable of devices → group label (must be identical)
    """

    def resolve(v):
        if isinstance(v, (list, tuple, set)):
            groups = {device_group_map[d] for d in v}
            if len(groups) != 1:
                raise ValueError(f"Devices {v} map to multiple device groups: {groups}")
            return groups.pop()
        else:
            return device_group_map[v]

    return device_series.apply(resolve)
