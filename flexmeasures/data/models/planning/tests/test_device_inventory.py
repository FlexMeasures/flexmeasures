"""Unit tests for the DeviceInventory: classification of flex-model entries and
canonical device enumeration. These tests run without a database; sensors are
unpersisted model instances with manually assigned ids.
"""

from datetime import timedelta

import pytest
from marshmallow import ValidationError

from flexmeasures.data.models.time_series import Sensor
from flexmeasures.data.models.planning.devices import (
    DeviceInventory,
    DeviceRole,
    _resolve_coupling_coefficient,
)
from flexmeasures.utils.unit_utils import ur


def make_sensor(sensor_id: int, unit: str = "kW") -> Sensor:
    sensor = Sensor(
        name=f"sensor {sensor_id}",
        generic_asset_id=1,
        unit=unit,
        event_resolution=timedelta(hours=1) if unit == "kW" else timedelta(0),
    )
    sensor.id = sensor_id
    return sensor


@pytest.mark.parametrize("stock_only_position", [0, 1, 2])
def test_stock_only_entry_position_does_not_shift_devices(stock_only_position):
    """Devices keep their properties and order regardless of where a stock-only entry sits."""
    soc = make_sensor(100, unit="kWh")
    power_a = make_sensor(1)
    power_b = make_sensor(2)

    stock_only_entry = {
        "state_of_charge": soc,
        "soc_at_start": 0.0,
        "soc_max": 0.1,
    }
    device_entries = [
        {"sensor": power_a, "state_of_charge": soc, "power_capacity_in_mw": 0.001},
        {"sensor": power_b, "power_capacity_in_mw": 0.009},
    ]
    flex_model = device_entries.copy()
    flex_model.insert(stock_only_position, stock_only_entry)

    inventory = DeviceInventory.from_flex_config(flex_model)

    assert [entry.role for entry in inventory.entries] == [
        DeviceRole.STOCK_ONLY if fm is stock_only_entry else DeviceRole.DEVICE
        for fm in flex_model
    ]
    # Device indices and properties are independent of the stock-only entry's position.
    assert inventory.num_flexible == 2
    assert inventory.power_sensors == [power_a, power_b]
    assert inventory.device_flex_models == device_entries
    assert [device.index for device in inventory.devices] == [0, 1]
    # Device A shares the stock described by the stock-only entry.
    assert inventory.stock_groups[soc.id] == [0]
    assert inventory.stock_params(soc.id) is stock_only_entry


def test_stock_keys_shared_between_params_and_groups():
    """Every stock group must be able to look up its SoC parameters, also for devices
    without a state-of-charge sensor and in the presence of stock-only entries."""
    soc = make_sensor(100, unit="kWh")
    power_a = make_sensor(1)
    power_c = make_sensor(3)

    device_c_entry = {
        "sensor": power_c,
        "soc_at_start": 0.0,
        "soc_max": 0.1,
    }
    inventory = DeviceInventory.from_flex_config(
        [
            {"state_of_charge": soc, "soc_at_start": 0.0},
            {"sensor": power_a, "state_of_charge": soc},
            device_c_entry,  # no state-of-charge sensor, own SoC parameters
        ]
    )

    for stock_key, devices in inventory.stock_groups.items():
        assert inventory.stock_params(stock_key) is not None, (
            f"Stock group {stock_key} (devices {devices}) cannot find its SoC "
            "parameters; its key is missing from stock_entries."
        )
    device_c = inventory.devices[1]
    assert device_c.power_sensor is power_c
    assert inventory.stock_params(device_c.stock_key) is device_c_entry


def test_single_sensor_mode():
    """A dict flex-model describes one device, whose power sensor is the scheduler's target."""
    power = make_sensor(1)
    flex_model = {"soc_at_start": 0.0, "soc_max": 0.1}

    inventory = DeviceInventory.from_flex_config(flex_model, sensor=power)

    assert inventory.is_single_sensor_mode
    assert inventory.num_flexible == 1
    device = inventory.devices[0]
    assert device.role == DeviceRole.DEVICE
    assert device.power_sensor is power
    assert device.index == 0
    # The single device has no state-of-charge sensor, so it keeps its own SoC
    # parameters under its synthetic stock key.
    assert inventory.stock_groups == {device.stock_key: [0]}
    assert inventory.stock_params(device.stock_key) is flex_model


def test_single_sensor_mode_with_state_of_charge_sensor():
    power = make_sensor(1)
    soc = make_sensor(100, unit="kWh")
    flex_model = {"state_of_charge": soc, "soc_at_start": 0.0}

    inventory = DeviceInventory.from_flex_config(flex_model, sensor=power)

    device = inventory.devices[0]
    assert device.role == DeviceRole.DEVICE
    assert device.stock_key == soc.id
    assert inventory.stock_params(soc.id) is flex_model


def test_nested_output_reference_resolves_power_sensor():
    """An entry referencing its power sensor only via a nested consumption/production
    output reference is a schedulable device, not a stock-only entry."""
    soc = make_sensor(100, unit="kWh")
    output = make_sensor(5)

    inventory = DeviceInventory.from_flex_config(
        [
            {
                "state_of_charge": soc,
                "consumption": {"sensor": output},
                "soc_at_start": 0.0,
            },
        ]
    )

    assert inventory.num_flexible == 1
    device = inventory.devices[0]
    assert device.role == DeviceRole.DEVICE
    assert device.power_sensor is output
    assert device.consumption_sensor is output
    assert device.stock_key == soc.id


@pytest.mark.parametrize("ignored_position", [0, 1, 2])
def test_entry_that_records_nothing_is_ignored(ignored_position):
    """An entry with only settings, such as a power capacity stored on an asset, is not a device, wherever it is listed."""
    fake_asset = object()
    settings_only = {"asset": fake_asset, "power_capacity_in_mw": 0.001}
    device_entries = [{"sensor": make_sensor(1)}, {"sensor": make_sensor(2)}]
    flex_model = device_entries.copy()
    flex_model.insert(ignored_position, settings_only)

    inventory = DeviceInventory.from_flex_config(flex_model)

    assert inventory.device_flex_models == device_entries
    assert [device.index for device in inventory.devices] == [0, 1]
    (ignored,) = inventory.ignored_entries
    assert ignored.role == DeviceRole.IGNORED
    assert ignored.index is None
    assert ignored.asset is fake_asset


@pytest.mark.parametrize("phase_has_output", [False, True])
@pytest.mark.parametrize("phase_has_device", [False, True])
def test_group_of_ignored_entries_is_ignored(phase_has_output, phase_has_device):
    """A group is ignored if all its members are, at any depth and in any order, but not if it still has a device."""
    connection, phase, hub = 11, 12, 13  # asset IDs
    phase_entry = {"asset": phase, "group": {"asset": connection}}
    if phase_has_output:
        phase_entry["consumption"] = {"sensor": make_sensor(3)}
    device_entry = {"sensor": make_sensor(1)}
    if phase_has_device:
        device_entry["group"] = {"asset": phase}

    inventory = DeviceInventory.from_flex_config(
        [
            {"asset": connection},
            phase_entry,
            {"asset": hub, "group": {"asset": phase}},
            device_entry,
        ]
    )

    assert inventory.device_flex_models == [device_entry]
    ignored_assets = [entry.asset for entry in inventory.ignored_entries]
    if phase_has_device:
        assert ignored_assets == [hub]
        assert inventory.group_to_devices == {("asset", 11): [0], ("asset", 12): [0]}
    else:
        assert ignored_assets == [connection, phase, hub]
        assert inventory.group_to_devices == {}
        assert inventory.referenced_group_keys == set()


def test_converter_port_without_sensor_is_a_device():
    """A converter port that records nothing is still a device, as the converter's other ports depend on it."""
    inventory = DeviceInventory.from_flex_config(
        [
            {"sensor": make_sensor(1), "coupling": "chp"},
            {"asset": object(), "commodity": "gas", "coupling": "chp"},
        ]
    )

    assert inventory.num_flexible == 2
    assert inventory.ignored_entries == []


def test_commodity_enumeration_includes_inflexible_tail():
    """Inflexible devices follow the flexible devices: top-level (electricity) sensors
    first, then each commodity context's own sensors, in context order."""
    inventory = DeviceInventory.from_flex_config(
        [
            {"sensor": make_sensor(1), "commodity": "electricity"},
            {"sensor": make_sensor(2), "commodity": "gas"},
            {"sensor": make_sensor(3)},  # defaults to electricity
        ],
        flex_context={
            "inflexible_device_sensors": [make_sensor(11), make_sensor(12)],
            "commodity_contexts": [
                {"commodity": "gas", "inflexible_device_sensors": [make_sensor(13)]},
            ],
        },
    )

    assert inventory.commodity_to_devices["electricity"] == [0, 2, 3, 4]
    assert inventory.commodity_to_devices["gas"] == [1, 5]
    assert inventory.num_scheduled == 6
    assert [device.sensor_id for device in inventory.inflexible_devices] == [11, 12, 13]
    assert inventory.by_index(5).commodity == "gas"


def test_electricity_group_exists_even_without_electricity_devices():
    """The electricity commodity group is always present (inflexible devices are
    electricity by default), even when empty."""
    inventory = DeviceInventory.from_flex_config(
        [{"sensor": make_sensor(1), "commodity": "gas"}]
    )
    assert inventory.commodity_to_devices == {"gas": [0], "electricity": []}


def test_by_sensor_id():
    power_a = make_sensor(1)
    power_b = make_sensor(2)
    inventory = DeviceInventory.from_flex_config(
        [
            {"sensor": power_a},
            {"sensor": power_b},
            {"sensor": power_b},  # two devices may share a power sensor
        ]
    )
    assert [device.index for device in inventory.by_sensor_id(1)] == [0]
    assert [device.index for device in inventory.by_sensor_id(2)] == [1, 2]
    assert inventory.by_sensor_id(3) == []


def test_scheduled_devices_by_sensor_id_includes_inflexible():
    """scheduled_devices_by_sensor_id returns flexible *and* inflexible devices,
    whereas by_sensor_id returns flexible devices only."""
    battery = make_sensor(1)
    load = make_sensor(12)
    inventory = DeviceInventory.from_flex_config(
        [
            {"sensor": battery},
            {"asset": object(), "inflexible_consumption": load},
        ]
    )
    # by_sensor_id is flexible-only, so the inflexible load's sensor matches nothing.
    assert inventory.by_sensor_id(12) == []
    # scheduled_devices_by_sensor_id includes the inflexible device (index 1).
    assert [d.index for d in inventory.scheduled_devices_by_sensor_id(12)] == [1]
    assert [d.index for d in inventory.scheduled_devices_by_sensor_id(1)] == [0]


def test_state_of_charge_as_time_series_forms_own_stock():
    """A state of charge given as a value or time series (rather than a sensor
    reference) cannot link devices into a shared stock: the device keeps its own
    (synthetic) stock, with its own SoC parameters."""
    power = make_sensor(1)
    flex_model = {
        "state_of_charge": [{"start": "2015-01-01T00:00+01", "value": "3.1 MWh"}],
        "soc_at_start": 3.1,
    }

    inventory = DeviceInventory.from_flex_config(flex_model, sensor=power)

    device = inventory.devices[0]
    assert device.role == DeviceRole.DEVICE
    assert device.stock_key < 0  # synthetic
    assert inventory.stock_params(device.stock_key) is flex_model


def test_conflicting_stock_params_raise():
    """When multiple entries carry SoC parameters for the same stock, we fail fast
    rather than letting one entry silently win."""
    soc = make_sensor(100, unit="kWh")
    stock_only_entry = {"state_of_charge": soc, "soc_at_start": 0.0}
    device_with_params = {
        "sensor": make_sensor(1),
        "state_of_charge": soc,
        "soc_at_start": 1.0,
    }

    with pytest.raises(ValidationError, match="single entry"):
        DeviceInventory.from_flex_config([stock_only_entry, device_with_params])

    # A device entry without SoC parameters does not conflict.
    device_without_params = {"sensor": make_sensor(2), "state_of_charge": soc}
    inventory = DeviceInventory.from_flex_config(
        [stock_only_entry, device_without_params]
    )
    assert inventory.stock_params(soc.id) is stock_only_entry


def test_group_entry_classification():
    """An entry whose own sensor is referenced by another entry's "group" field is
    classified as a group entry (not as a device), and the group's member devices
    resolve to their canonical device indices."""
    power_a = make_sensor(1)
    power_b = make_sensor(2)
    group_sensor = make_sensor(10)

    group_entry = {"sensor": group_sensor, "power_capacity_in_mw": 0.001}
    inventory = DeviceInventory.from_flex_config(
        [
            {"sensor": power_a, "group": {"sensor": group_sensor}},
            {"sensor": power_b, "group": {"sensor": group_sensor}},
            group_entry,
        ]
    )

    assert [entry.role for entry in inventory.entries] == [
        DeviceRole.DEVICE,
        DeviceRole.DEVICE,
        DeviceRole.GROUP,
    ]
    # The group entry is not a schedulable device, so it gets no device index.
    assert inventory.num_flexible == 2
    assert inventory.power_sensors == [power_a, power_b]
    assert inventory.group_entries == {("sensor", group_sensor.id): group_entry}
    assert inventory.group_to_devices == {("sensor", group_sensor.id): [0, 1]}


def test_nested_group_resolves_to_leaf_devices():
    """Group membership is resolved transitively: a group entry belonging to another
    group contributes its member devices to the outer group."""
    power_a = make_sensor(1)
    inner_group_sensor = make_sensor(10)
    outer_group_sensor = make_sensor(20)

    inventory = DeviceInventory.from_flex_config(
        [
            {"sensor": power_a, "group": {"sensor": inner_group_sensor}},
            {
                "sensor": inner_group_sensor,
                "power_capacity_in_mw": 0.001,
                "group": {"sensor": outer_group_sensor},
            },
            {"sensor": outer_group_sensor, "power_capacity_in_mw": 0.002},
        ]
    )

    assert inventory.num_flexible == 1
    assert inventory.group_to_devices == {
        ("sensor", inner_group_sensor.id): [0],
        ("sensor", outer_group_sensor.id): [0],
    }


def test_cyclic_group_reference_raises():
    group_a_sensor = make_sensor(10)
    group_b_sensor = make_sensor(20)

    inventory = DeviceInventory.from_flex_config(
        [
            {"sensor": make_sensor(1), "group": {"sensor": group_a_sensor}},
            {"sensor": group_a_sensor, "group": {"sensor": group_b_sensor}},
            {"sensor": group_b_sensor, "group": {"sensor": group_a_sensor}},
        ]
    )

    with pytest.raises(ValueError, match="Cyclic"):
        inventory.group_to_devices


def test_group_field_rejected_in_single_sensor_mode():
    power = make_sensor(1)
    group_sensor = make_sensor(10)

    with pytest.raises(ValueError, match="multi-device"):
        DeviceInventory.from_flex_config(
            {"soc_at_start": 0.0, "group": {"sensor": group_sensor}},
            sensor=power,
        )


def test_stock_constraint_device():
    """The first member of a stock group applies the stock's SoC constraints."""
    soc = make_sensor(100, unit="kWh")
    power_a = make_sensor(1)
    power_b = make_sensor(2)
    power_c = make_sensor(3)

    inventory = DeviceInventory.from_flex_config(
        [
            {"state_of_charge": soc, "soc_at_start": 0.0},  # stock-only entry
            {"sensor": power_a, "state_of_charge": soc},
            {"sensor": power_b, "state_of_charge": soc},
            {"sensor": power_c},  # own (synthetic) stock
        ]
    )

    assert inventory.stock_constraint_device(soc.id) == 0
    device_c = inventory.devices[2]
    assert inventory.stock_constraint_device(device_c.stock_key) == 2
    assert inventory.stock_constraint_device(999) is None


@pytest.mark.parametrize(
    "capacities, expected_sign",
    [
        # Smart default: only a consumption-capacity -> input -> positive.
        ({"consumption_capacity": ur.Quantity("5 kW")}, 1),
        # Smart default: only a production-capacity -> output -> negative.
        ({"production_capacity": ur.Quantity("5 kW")}, -1),
        # Explicit zero (back-compat): input device.
        (
            {
                "consumption_capacity": ur.Quantity("5 kW"),
                "production_capacity": ur.Quantity("0 kW"),
            },
            1,
        ),
        # Explicit zero (back-compat): output device.
        (
            {
                "consumption_capacity": ur.Quantity("0 kW"),
                "production_capacity": ur.Quantity("5 kW"),
            },
            -1,
        ),
        # Only a fixed zero on the opposite side (legacy): production blocked -> input.
        ({"production_capacity": ur.Quantity("0 kW")}, 1),
        # Only a fixed zero on the opposite side (legacy): consumption blocked -> output.
        ({"consumption_capacity": ur.Quantity("0 kW")}, -1),
    ],
)
def test_resolve_coupling_coefficient_direction(capacities, expected_sign):
    """The coupling coefficient's sign follows which directional capacity flows;
    the unspecified direction defaults to zero (no explicit zero required)."""
    coefficient = _resolve_coupling_coefficient(
        {"coupling_coefficient": 0.5, **capacities}
    )
    assert coefficient == expected_sign * 0.5


def test_inflexible_field_enumeration_and_signs():
    """Inflexible devices are enumerated per field in canonical order, carrying the
    sign convention of the field they were listed under (None = defer to attribute)."""
    from flexmeasures.data.schemas.sensors import SensorReference

    battery = make_sensor(1)
    legacy = make_sensor(11)
    load = make_sensor(12)
    pv = make_sensor(13)
    pv_reference = SensorReference(sensor=pv, source_types=["forecaster"])

    inventory = DeviceInventory.from_flex_config(
        [{"sensor": battery}],
        {
            "inflexible_device_sensors": [legacy],
            "inflexible_consumption": [load],
            "inflexible_production": [pv_reference],
        },
    )
    assert [device.sensor_id for device in inventory.inflexible_devices] == [11, 12, 13]
    assert [device.index for device in inventory.inflexible_devices] == [1, 2, 3]
    assert [
        device.consumption_is_positive for device in inventory.inflexible_devices
    ] == [
        None,
        True,
        False,
    ]
    assert [device.sensor_reference for device in inventory.inflexible_devices] == [
        None,
        None,
        pv_reference,
    ]
    # The underlying sensor is always set as the power sensor
    assert inventory.inflexible_sensors == [legacy, load, pv]


def test_flex_model_inflexible_device_classified():
    """A flex-model entry declaring a single inflexible-consumption/production reference
    is classified as an inflexible device (not a schedulable one), in the inflexible
    tail after the flexible devices."""
    battery = make_sensor(1)
    load = make_sensor(12)
    solar = make_sensor(13)

    inventory = DeviceInventory.from_flex_config(
        [
            {"sensor": battery},
            {"asset": object(), "inflexible_consumption": load},
            {"asset": object(), "inflexible_production": solar},
        ]
    )

    assert [entry.role for entry in inventory.entries] == [
        DeviceRole.DEVICE,
        DeviceRole.INFLEXIBLE,
        DeviceRole.INFLEXIBLE,
    ]
    assert inventory.num_flexible == 1
    assert inventory.num_scheduled == 3
    # Inflexible devices follow the flexible battery (index 0), at indices 1, 2.
    assert [d.index for d in inventory.inflexible_devices] == [1, 2]
    assert [d.sensor_id for d in inventory.inflexible_devices] == [12, 13]
    # The sign convention comes from the field the device was declared under.
    assert [d.consumption_is_positive for d in inventory.inflexible_devices] == [
        True,
        False,
    ]


def test_flex_model_inflexible_device_group_membership():
    """A flex-model inflexible entry joins a group through the normal ``group`` field,
    exactly like a flexible member, so its fixed load counts towards the group."""
    battery = make_sensor(1)
    load = make_sensor(12)
    group_sensor = make_sensor(10)
    group_entry = {"sensor": group_sensor, "power_capacity_in_mw": 0.001}

    inventory = DeviceInventory.from_flex_config(
        [
            {"sensor": battery, "group": {"sensor": group_sensor}},
            {
                "asset": object(),
                "inflexible_consumption": load,
                "group": {"sensor": group_sensor},
            },
            group_entry,
        ]
    )

    assert inventory.num_flexible == 1
    assert inventory.group_entries == {("sensor", group_sensor.id): group_entry}
    # The group contains both the flexible battery (0) and the inflexible load (1).
    assert inventory.group_to_devices == {("sensor", group_sensor.id): [0, 1]}
    assert inventory.by_index(1).group_shares == {("sensor", group_sensor.id): 1}


def test_flex_model_inflexible_device_asset_group():
    """The group may be referenced by asset, mirroring the asset-tree way of defining
    groups (PR #2277)."""

    class _FakeAsset:
        def __init__(self, asset_id: int):
            self.id = asset_id

    battery = make_sensor(1)
    load = make_sensor(12)
    inverter = _FakeAsset(30)
    group_entry = {"asset": inverter, "power_capacity_in_mw": 0.001}

    inventory = DeviceInventory.from_flex_config(
        [
            {"sensor": battery, "group": {"asset": inverter}},
            {
                "asset": object(),
                "inflexible_production": load,
                "group": {"asset": inverter},
            },
            group_entry,
        ]
    )

    assert inventory.group_to_devices == {("asset", inverter.id): [0, 1]}


def test_flex_model_inflexible_precedes_flat_context_inflexible():
    """Canonical order: flex-model inflexible devices come before the flat-list
    inflexible devices from the flex-context."""
    inventory = DeviceInventory.from_flex_config(
        [
            {"sensor": make_sensor(1)},
            {"asset": object(), "inflexible_consumption": make_sensor(12)},
        ],
        flex_context={"inflexible_consumption": [make_sensor(20)]},
    )
    # index 0 = flexible; 1 = flex-model inflexible; 2 = flat-context inflexible.
    assert [d.sensor_id for d in inventory.inflexible_devices] == [12, 20]
    assert [d.index for d in inventory.inflexible_devices] == [1, 2]


def test_flex_model_inflexible_device_commodity():
    """A flex-model inflexible device may set a commodity (defaulting to electricity);
    it then joins that commodity's device group, so its fixed power nets under that
    commodity's grid connection rather than the electricity one."""
    battery = make_sensor(1)  # electricity (device 0)
    gas_load = make_sensor(12)

    inventory = DeviceInventory.from_flex_config(
        [
            {"sensor": battery},
            {"asset": object(), "inflexible_production": gas_load, "commodity": "gas"},
        ]
    )

    device = inventory.inflexible_devices[0]
    assert device.commodity == "gas"
    assert device.consumption_is_positive is False
    # The gas inflexible device joins the gas group, not the electricity one.
    assert inventory.commodity_to_devices["gas"] == [device.index]
    assert device.index not in inventory.commodity_to_devices["electricity"]


def test_flex_model_inflexible_source_filtered_reference():
    """A flex-model inflexible entry given as a source-filtered SensorReference keeps the
    reference on FlexDevice.sensor_reference, so its source filters reach the solver's
    power lookup (not just the flat flex-context list)."""
    from flexmeasures.data.schemas.sensors import SensorReference

    battery = make_sensor(1)
    load = make_sensor(12)
    reference = SensorReference(sensor=load, source_types=["forecaster"])

    inventory = DeviceInventory.from_flex_config(
        [
            {"sensor": battery},
            {"asset": object(), "inflexible_consumption": reference},
        ]
    )

    device = inventory.inflexible_devices[0]
    assert device.power_sensor is load
    assert device.sensor_reference is reference
    assert device.consumption_is_positive is True


def test_flex_model_inflexible_rejected_in_single_sensor_mode():
    """Inflexible-device fields need a multi-device flex-model; a single-sensor dict that
    declares one is rejected, rather than silently scheduled as a normal device."""
    with pytest.raises(ValueError, match="multi-device"):
        DeviceInventory.from_flex_config(
            {"inflexible_consumption": make_sensor(12)},
            sensor=make_sensor(1),
        )


def test_flat_context_inflexible_device_has_no_group():
    """A flat-list inflexible device from the flex-context has no flex-model entry, so
    it never belongs to a group."""
    inventory = DeviceInventory.from_flex_config(
        [{"sensor": make_sensor(1)}],
        {"inflexible_consumption": [make_sensor(12)]},
    )
    assert inventory.group_to_devices == {}
    assert inventory.inflexible_devices[0].group_shares == {}


def test_top_level_inflexible_devices_skipped_when_electricity_commodity_is_listed():
    """GH-2848: when an electricity commodity context exists, top-level inflexible devices are not enumerated.

    They describe the same electricity fields as the listed context; counting both duplicates load.
    """
    load_a = make_sensor(911)
    load_b = make_sensor(913)
    inventory = DeviceInventory.from_flex_config(
        [{"sensor": make_sensor(1)}],
        {
            "inflexible_device_sensors": [load_a, load_b],
            "commodity_contexts": [
                {
                    "commodity": "electricity",
                    "inflexible_device_sensors": [load_a, load_b],
                },
                {"commodity": "gas"},
            ],
        },
    )
    assert [device.sensor_id for device in inventory.inflexible_devices] == [911, 913]


def test_inflexible_fields_per_commodity():
    """The new fields are also read from each commodity context, after the top-level ones."""
    battery = make_sensor(1)
    solar = make_sensor(11)
    boiler = make_sensor(12)

    inventory = DeviceInventory.from_flex_config(
        [{"sensor": battery}],
        {
            "inflexible_production": [solar],
            "commodity_contexts": [
                {"commodity": "gas", "inflexible_consumption": [boiler]}
            ],
        },
    )
    assert [device.sensor_id for device in inventory.inflexible_devices] == [11, 12]
    assert [device.commodity for device in inventory.inflexible_devices] == [
        "electricity",
        "gas",
    ]
    assert [
        device.consumption_is_positive for device in inventory.inflexible_devices
    ] == [
        False,
        True,
    ]
