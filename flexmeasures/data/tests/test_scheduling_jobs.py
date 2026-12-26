from datetime import datetime, timedelta
import os
import inspect

import numpy as np
import pandas as pd
import pytz
import pytest
from rq.job import Job
from sqlalchemy import select

from flexmeasures import Sensor
from flexmeasures.data.models.planning import Scheduler
from flexmeasures.data.models.planning.exceptions import InfeasibleProblemException
from flexmeasures.data.models.planning.utils import initialize_series
from flexmeasures.data.models.data_sources import DataSource
from flexmeasures.data.models.generic_assets import GenericAsset, GenericAssetType
from flexmeasures.data.models.time_series import TimedBelief
from flexmeasures.data.tests.utils import exception_reporter
from flexmeasures.tests.utils import get_test_sensor
from flexmeasures.utils.job_utils import work_on_rq
from flexmeasures.data.services.scheduling import (
    get_data_source_for_job,
    create_scheduling_job,
    load_custom_scheduler,
    handle_scheduling_exception,
    make_schedule,
)
from flexmeasures.utils.unit_utils import ur
from flexmeasures.utils.calculations import integrate_time_series


def test_scheduling_a_battery(
    fresh_db,
    app,
    add_battery_assets_fresh_db,
    setup_fresh_test_data,
    add_market_prices_fresh_db,
    capsys,
):
    """Test one clean run of one scheduling job:
    - data source was made,
    - schedule has been made
    - the commitment costs reached the job meta stored in Redis — regression for #2418
    - success is logged once (not before compute) — regression for #2049
    """

    # Pin by name: sensors relationship has no guaranteed order
    battery = next(
        s
        for s in add_battery_assets_fresh_db["Test battery"].sensors
        if s.name == "power"
    )
    tz = pytz.timezone("Europe/Amsterdam")
    # the flex-model sets no soc-at-start, so soc at start will be 0
    # TODO: stop using attributes in conftest
    start = tz.localize(datetime(2015, 1, 2))
    end = tz.localize(datetime(2015, 1, 3))
    resolution = timedelta(minutes=15)

    assert (
        fresh_db.session.execute(
            select(DataSource).filter_by(name="FlexMeasures", type="scheduler")
        ).scalar_one_or_none()
        is None
    )  # Make sure the scheduler data source isn't there

    job = create_scheduling_job(
        asset_or_sensor=battery,
        start=start,
        end=end,
        belief_time=start,
        resolution=resolution,
        flex_model={
            "roundtrip-efficiency": "98%",
            "storage-efficiency": 0.999,
        },
    )

    print("Job: %s" % job.id)

    work_on_rq(app.queues["scheduling"], exc_handler=exception_reporter)

    # Ask the job which source it wrote with, rather than looking one up by name:
    # a scheduler's source also records the flex config it computed under,
    # so several sources can share the scheduler's name, model and version.
    scheduler_source = get_data_source_for_job(
        Job.fetch(job.id, connection=app.queues["scheduling"].connection)
    )
    assert (
        scheduler_source is not None
    )  # Make sure the scheduler data source is now there
    assert scheduler_source.name == "Seita" and scheduler_source.type == "scheduler"

    power_values = fresh_db.session.scalars(
        select(TimedBelief)
        .filter(TimedBelief.sensor_id == battery.id)
        .filter(TimedBelief.source_id == scheduler_source.id)
    ).all()
    print([v.event_value for v in power_values])
    assert len(power_values) == 96
    assert (
        sum(v.event_value for v in power_values) < -0.5
    ), "some cycling should have occurred to make a profit, resulting in overall consumption due to losses"

    # Regression #2418: the commitment costs used to be written to the job meta after the
    # job's last save_meta() call, and RQ persists a finishing job with include_meta=False,
    # so they were computed and then silently lost. Fetch a fresh Job to see only what
    # actually reached Redis, rather than the worker's in-memory job object.
    finished_job = Job.fetch(job.id, connection=app.queues["scheduling"].connection)
    assert finished_job.is_finished
    commitment_costs = finished_job.meta["scheduler_info"]["commitment_costs"]
    assert (
        commitment_costs
    ), "the scheduler reported commitment costs, so the persisted job meta must carry them"
    assert all(
        isinstance(cost, float) and np.isfinite(cost)
        for cost in commitment_costs.values()
    )
    # The same goes for what the energy left in the battery is worth.
    (stock,) = finished_job.meta["scheduler_info"]["stock-values"]
    assert stock["asset"] == battery.generic_asset.id
    assert stock["values"]
    assert (
        "commodity_costs" not in finished_job.meta["scheduler_info"]
    ), "single-commodity schedule should not emit commodity_costs"

    # Regression #2049: success message only after compute, not the pre-compute copy-paste echo.
    # Count only this job's message — the RQ worker may also process other queued jobs.
    out = capsys.readouterr().out
    assert out.count(f"Job {job.id} made schedule.") == 1, out


@pytest.mark.parametrize("process_type", ["INFLEXIBLE", "SHIFTABLE", "BREAKABLE"])
def test_scheduling_a_process(
    fresh_db,
    app,
    setup_fresh_test_data,
    add_market_prices_fresh_db,
    process_type,
):
    """A process can be scheduled through a job, as the API and ``--as-job`` do.

    Job creation runs Scheduler.collect_flex_config, which puts the asset id into
    a single-device flex-model. ProcessSchedulerFlexModelSchema used to refuse that
    key, so every process job failed (#2930). Tests that call the scheduler
    directly skip collect_flex_config, which is why none of them caught it.
    """
    asset_type = fresh_db.session.execute(
        select(GenericAssetType).filter_by(name="process")
    ).scalar_one_or_none() or GenericAssetType(name="process")
    asset = GenericAsset(name="Test process", generic_asset_type=asset_type)
    process = Sensor(
        name="power",
        generic_asset=asset,
        event_resolution=timedelta(hours=1),
        unit="kW",
    )
    fresh_db.session.add_all([asset, process])
    fresh_db.session.flush()

    epex_da = get_test_sensor(fresh_db)
    tz = pytz.timezone("Europe/Amsterdam")
    start = tz.localize(datetime(2015, 1, 2))
    end = tz.localize(datetime(2015, 1, 3))

    job = create_scheduling_job(
        asset_or_sensor=process,
        start=start,
        end=end,
        belief_time=start,
        resolution=timedelta(hours=1),
        flex_model={"duration": "PT4H", "process-type": process_type, "power": 4},
        flex_context={"consumption-price": {"sensor": epex_da.id}},
    )
    work_on_rq(app.queues["scheduling"], exc_handler=exception_reporter)

    finished_job = Job.fetch(job.id, connection=app.queues["scheduling"].connection)
    assert finished_job.is_finished, finished_job.latest_result().exc_string

    scheduler_source = get_data_source_for_job(finished_job)
    power_values = fresh_db.session.scalars(
        select(TimedBelief)
        .filter(TimedBelief.sensor_id == process.id)
        .filter(TimedBelief.source_id == scheduler_source.id)
    ).all()
    assert len(power_values) == 24
    assert sorted(abs(v.event_value) for v in power_values) == [0] * 20 + [4] * 4


@pytest.mark.parametrize(
    "start, end, belief_time",
    [
        # The clocks go back at 01:00 UTC on 25 October 2026, between the belief time and most of the events
        ("2026-10-24T12:00+02:00", "2026-10-25T12:00+01:00", "2026-10-24T12:00+02:00"),
        # The clocks go forward at 01:00 UTC on 29 March 2026
        ("2026-03-28T12:00+01:00", "2026-03-29T12:00+02:00", "2026-03-28T12:00+01:00"),
        # A belief formed in the repeated hour, the second time the clock says 02:30
        ("2026-10-25T03:00+01:00", "2026-10-25T09:00+01:00", "2026-10-25T02:30+01:00"),
    ],
)
@pytest.mark.parametrize(
    "belief_time_in_region", [True, False], ids=["same timezone", "fixed offset"]
)
def test_schedule_keeps_its_belief_time_across_a_dst_transition(
    fresh_db,
    app,
    setup_fresh_test_data,
    start,
    end,
    belief_time,
    belief_time_in_region,
):
    """Each scheduled value is recorded with the belief time the job was given, also across a DST transition.

    The process scheduler returns its schedule in the timezone of its start, here that of a region,
    as the job that falls back to another scheduler passes it (in the timezone of the sensor).
    The belief horizons used to be worked out on the wall clock then, which put the belief time an hour off
    for the events on the other side of the transition, or for all of them when the belief was formed in the repeated hour.
    """
    asset_type = fresh_db.session.execute(
        select(GenericAssetType).filter_by(name="process")
    ).scalar_one_or_none() or GenericAssetType(name="process")
    asset = GenericAsset(name="Test process", generic_asset_type=asset_type)
    process = Sensor(
        name="power",
        generic_asset=asset,
        event_resolution=timedelta(hours=1),
        unit="kW",
        timezone="Europe/Amsterdam",
    )
    fresh_db.session.add_all([asset, process])
    fresh_db.session.flush()

    belief_time = pd.Timestamp(belief_time)
    if belief_time_in_region:
        belief_time = belief_time.tz_convert(process.timezone)
    job = create_scheduling_job(
        asset_or_sensor=process,
        start=pd.Timestamp(start).tz_convert(process.timezone),
        end=pd.Timestamp(end).tz_convert(process.timezone),
        belief_time=belief_time,
        resolution=timedelta(hours=1),
        flex_model={"duration": "PT4H", "process-type": "SHIFTABLE", "power": 4},
        flex_context={"consumption-price": "100 EUR/MWh"},
    )
    work_on_rq(app.queues["scheduling"], exc_handler=exception_reporter)

    finished_job = Job.fetch(job.id, connection=app.queues["scheduling"].connection)
    assert finished_job.is_finished, finished_job.latest_result().exc_string
    power_values = fresh_db.session.scalars(
        select(TimedBelief)
        .filter(TimedBelief.sensor_id == process.id)
        .filter(TimedBelief.source_id == get_data_source_for_job(finished_job).id)
    ).all()
    assert len(power_values) == (pd.Timestamp(end) - pd.Timestamp(start)) // timedelta(
        hours=1
    )
    assert {pd.Timestamp(v.belief_time).tz_convert("UTC") for v in power_values} == {
        belief_time.tz_convert("UTC")
    }


scheduler_specs = {
    "module": None,  # use make_module_descr, see below
    "class": "DummyScheduler",
}


def make_module_descr(is_path):
    if is_path:
        path_to_here = os.path.dirname(__file__)
        return os.path.join(path_to_here, "dummy_scheduler.py")
    else:
        return "flexmeasures.data.tests.dummy_scheduler"


@pytest.mark.parametrize("is_path", [False, True])
def test_loading_custom_scheduler(is_path: bool):
    """
    Simply check if loading a custom scheduler works.
    """
    scheduler_specs["module"] = make_module_descr(is_path)
    custom_scheduler = load_custom_scheduler(scheduler_specs)
    assert custom_scheduler.__name__ == "DummyScheduler"
    assert "Just a dummy scheduler" in custom_scheduler.compute.__doc__

    data_source_info = custom_scheduler.get_data_source_info()
    assert data_source_info["name"] == "Test Organization"
    assert data_source_info["version"] == "3"
    assert data_source_info["model"] == "DummyScheduler"


def test_assigning_custom_scheduler(
    fresh_db, app, add_battery_assets_fresh_db, monkeypatch
):
    """
    Test if the custom scheduler is picked up when we assign it to a Sensor by its registered name,
    and that its dummy values are saved.
    """
    from flexmeasures.data.tests.dummy_scheduler import DummyScheduler

    monkeypatch.setitem(
        app.data_generators["scheduler"], "DummyScheduler", DummyScheduler
    )
    battery = add_battery_assets_fresh_db["Test battery"].sensors[0]
    battery.attributes["custom-scheduler"] = "DummyScheduler"

    tz = pytz.timezone("Europe/Amsterdam")
    start = tz.localize(datetime(2015, 1, 2))
    end = tz.localize(datetime(2015, 1, 3))
    resolution = timedelta(minutes=15)

    job = create_scheduling_job(
        asset_or_sensor=battery,
        start=start,
        end=end,
        belief_time=start,
        resolution=resolution,
    )
    print("Job: %s" % job.id)

    work_on_rq(app.queues["scheduling"], exc_handler=exception_reporter)

    # make sure we saved the data source for later lookup
    redis_connection = app.queues["scheduling"].connection
    finished_job = Job.fetch(job.id, connection=redis_connection)
    assert finished_job.meta["data_source_info"]["model"] == scheduler_specs["class"]

    scheduler_source = fresh_db.session.execute(
        select(DataSource).filter_by(
            type="scheduler",
            **finished_job.meta["data_source_info"],
        )
    ).scalar_one_or_none()
    assert (
        scheduler_source is not None
    )  # Make sure the scheduler data source is now there

    power_values = fresh_db.session.scalars(
        select(TimedBelief)
        .filter(TimedBelief.sensor_id == battery.id)
        .filter(TimedBelief.source_id == scheduler_source.id)
    ).all()
    assert len(power_values) == 96
    # test for negative value as we schedule consumption
    capacity = battery.get_attribute(
        "capacity_in_mw",
        ur.Quantity(battery.get_attribute("site-power-capacity")).to("MW").magnitude,
    )
    assert all([v.event_value == -1 * capacity for v in power_values])


def create_test_scheduler(name, compute_fails=False, fallback_class=None):
    def compute(self):
        """
        This function can be set to fail by using compute_fails=True
        """

        if compute_fails:
            raise InfeasibleProblemException()

        capacity = self.sensor.get_attribute(
            "capacity_in_mw",
            ur.Quantity(self.sensor.get_attribute("site-power-capacity"))
            .to("MW")
            .magnitude,
        )
        return initialize_series(  # simply creates a Pandas Series repeating one value
            data=capacity,
            start=self.start,
            end=self.end,
            resolution=self.resolution,
        )

    def deserialize_config(self):
        """Do not care about any config sent in."""
        self.config_deserialized = True

    return type(
        name,
        (Scheduler,),
        {
            "__author__": "Seita",
            "__version__": "1",
            "compute": compute,
            "deserialize_config": deserialize_config,
            "fallback_scheduler_class": fallback_class,
        },
    )


SuccessfulScheduler = create_test_scheduler("SuccessfulScheduler", compute_fails=False)
FailingScheduler2 = create_test_scheduler(
    "FailingScheduler2", compute_fails=True, fallback_class=SuccessfulScheduler
)
FailingScheduler1 = create_test_scheduler(
    "FailingScheduler1", compute_fails=True, fallback_class=FailingScheduler2
)


def test_fallback_chain(
    fresh_db,
    app,
    add_battery_assets_fresh_db,
):
    """
    Check that the chaining fallback schedules works.

        FailingScheduler1 -> FailingScheduler2 -> SuccessfulScheduler
    """
    app.config["FLEXMEASURES_FALLBACK_REDIRECT"] = True

    battery = add_battery_assets_fresh_db["Test battery"].sensors[0]
    fresh_db.session.flush()

    tz = pytz.timezone("Europe/Amsterdam")
    start = tz.localize(datetime(2015, 1, 2))
    end = tz.localize(datetime(2015, 1, 3))
    resolution = timedelta(minutes=15)

    scheduler_class = FailingScheduler1

    scheduler_specs = {
        "class": scheduler_class.__name__,
        "module": inspect.getmodule(scheduler_class).__name__,
    }

    job = create_scheduling_job(
        asset_or_sensor=battery,
        start=start,
        end=end,
        belief_time=start,
        resolution=resolution,
        scheduler_specs=scheduler_specs,
    )

    for scheduler_class in ["FailingScheduler1", "FailingScheduler2"]:
        assert len(app.queues["scheduling"]) == 1
        job = app.queues["scheduling"].jobs[0]
        work_on_rq(
            app.queues["scheduling"],
            exc_handler=exception_reporter,
            max_jobs=1,
        )
        job.refresh()
        assert job.kwargs["scheduler_specs"]["class"] == scheduler_class
        assert job.is_failed
        assert job.meta["exception"]["type"] == InfeasibleProblemException.__name__

    success_job = app.queues["scheduling"].jobs[0]
    # check that success
    work_on_rq(
        app.queues["scheduling"],
        exc_handler=exception_reporter,
        max_jobs=1,
    )
    success_job.refresh()
    assert success_job.is_finished
    assert success_job.kwargs["scheduler_specs"]["class"] == "SuccessfulScheduler"

    assert len(app.queues["scheduling"]) == 0
    app.config["FLEXMEASURES_FALLBACK_REDIRECT"] = False


@pytest.mark.parametrize(
    "charging_eff, discharging_eff, storage_eff, expected_avg_power",
    [
        ("100%", "100%", "100%", 0.009),
        ("95%", "100%", "100%", 0.009 / 0.95),
        ("95%", "100%", "95%", 0.009 / 0.95),
        ("125%", "100%", "95%", 0.009 / 1.25),
    ],
)
def test_save_state_of_charge(
    fresh_db,
    app,
    smart_building,
    charging_eff,
    discharging_eff,
    storage_eff,
    expected_avg_power,
):
    """
    Test saving state of charge of a Heat Buffer with a constant SOC net usage of 9 kW (10kW usage and 1kW gain)
    """

    assets, sensors, soc_sensors = smart_building

    assert len(soc_sensors["Test Heat Buffer"].search_beliefs()) == 0

    queue = app.queues["scheduling"]
    start = pd.Timestamp("2015-01-03").tz_localize("Europe/Amsterdam")
    end = pd.Timestamp("2015-01-04").tz_localize("Europe/Amsterdam")

    scheduler_specs = {
        "module": "flexmeasures.data.models.planning.storage",
        "class": "StorageScheduler",
    }

    flex_model = {
        "power-capacity": "10kW",
        "soc-at-start": "0kWh",
        "soc-unit": "kWh",
        "soc-min": 0.0,
        "soc-max": "100kWh",
        "soc-usage": ["10kW"],
        "soc-gain": ["1kW"],
        "state-of-charge": {"sensor": soc_sensors["Test Heat Buffer"].id},
        "prefer-charging-sooner": True,
        "storage-efficiency": storage_eff,
        "charging-efficiency": charging_eff,
        "discharging-efficiency": discharging_eff,
    }

    flex_context = {
        "consumption-price": "100 EUR/MWh",
        "production-price": "0 EUR/MWh",
        "site-production-capacity": "1MW",
        "site-consumption-capacity": "1MW",
    }

    create_scheduling_job(
        asset_or_sensor=sensors["Test Heat Buffer"],
        scheduler_specs=scheduler_specs,
        flex_model=flex_model,
        flex_context=flex_context,
        enqueue=True,
        start=start,
        end=end,
        round_to_decimals=12,
        resolution=timedelta(minutes=15),
    )

    # Work on jobs
    work_on_rq(queue, handle_scheduling_exception)

    # Check that the SOC data is saved
    soc_schedule = (
        soc_sensors["Test Heat Buffer"]
        .search_beliefs(resolution=timedelta(0))
        .reset_index()
    )
    power_schedule = sensors["Test Heat Buffer"].search_beliefs().reset_index()

    power_schedule = pd.Series(
        power_schedule.event_value.tolist(),
        index=pd.DatetimeIndex(power_schedule.event_start.tolist(), freq="15min"),
    )

    assert np.isclose(
        -power_schedule.mean(), expected_avg_power
    )  # charge to cover for the net usage (in average)

    soc_schedule_from_power = integrate_time_series(
        -power_schedule,
        0.0,
        decimal_precision=16,
        stock_delta=-0.009 * 0.25,
        up_efficiency=ur.Quantity(charging_eff).to("dimensionless").magnitude,
        down_efficiency=ur.Quantity(discharging_eff).to("dimensionless").magnitude,
        storage_efficiency=ur.Quantity(storage_eff).to("dimensionless").magnitude,
    )

    assert all(
        np.isclose(soc_schedule.event_value.values, soc_schedule_from_power.values)
    )


def test_schedule_result_lists_per_output_what_was_computed_and_saved(
    fresh_db, app, smart_building
):
    """A schedule's result lists, per output sensor, the beliefs computed and those recorded, and num-beliefs totals those computed.

    A heat buffer with a state-of-charge sensor records on two sensors: its power and its state of charge.
    A dry run records none of what it computes, a first run records all of it,
    and a rerun computes the same schedule, which is already on record, so it records none of it.
    num-beliefs is the total of the beliefs computed, on each of these runs.
    """
    assets, sensors, soc_sensors = smart_building
    power_sensor = sensors["Test Heat Buffer"]
    soc_sensor = soc_sensors["Test Heat Buffer"]
    kwargs = dict(
        asset_or_sensor={"id": power_sensor.id, "class": "Sensor"},
        start=pd.Timestamp("2015-01-03").tz_localize("Europe/Amsterdam"),
        end=pd.Timestamp("2015-01-04").tz_localize("Europe/Amsterdam"),
        belief_time=pd.Timestamp("2015-01-02").tz_localize("Europe/Amsterdam"),
        resolution=timedelta(minutes=15),
        scheduler_specs={
            "module": "flexmeasures.data.models.planning.storage",
            "class": "StorageScheduler",
        },
        flex_model={
            "power-capacity": "10kW",
            "soc-at-start": "0kWh",
            "soc-unit": "kWh",
            "soc-min": 0.0,
            "soc-max": "100kWh",
            "soc-usage": ["10kW"],
            "soc-gain": ["1kW"],
            "state-of-charge": {"sensor": soc_sensor.id},
        },
        flex_context={
            "consumption-price": "100 EUR/MWh",
            "production-price": "0 EUR/MWh",
            "site-production-capacity": "1MW",
            "site-consumption-capacity": "1MW",
        },
    )

    dry_run = make_schedule(dry_run=True, **kwargs)
    first = make_schedule(**kwargs)
    rerun = make_schedule(**kwargs)

    def counts(result: dict) -> dict:
        return {
            output["sensor"]: (
                output["num-computed-beliefs"],
                output["num-recorded-beliefs"],
            )
            for output in result["outputs"]
        }

    computed = {sensor: n for sensor, (n, _) in counts(first).items()}
    assert set(computed) == {power_sensor.id, soc_sensor.id}
    assert all(n > 0 for n in computed.values())
    assert counts(dry_run) == {sensor: (n, 0) for sensor, n in computed.items()}
    assert counts(first) == {sensor: (n, n) for sensor, n in computed.items()}
    assert counts(rerun) == {sensor: (n, 0) for sensor, n in computed.items()}
    total = sum(computed.values())
    assert [dry_run["num-beliefs"], first["num-beliefs"], rerun["num-beliefs"]] == [
        total,
        total,
        total,
    ]


def test_save_state_of_charge_percent_sensor(
    fresh_db,
    app,
    smart_building,
):
    """
    Test saving state of charge to a sensor with '%' unit.

    Setup:
    - 50% storage efficiency per 15-minute step
    - soc-at-start = soc-max (starting full; cannot charge since already at max capacity)
    - soc-minima at t+60min = 8% forcing charging in the last interval before that

    Expected idle-decay pattern (no power flow in first 3 intervals):
    - t+ 0min: 100 kWh = 100%
    - t+15min:  50 kWh =  50%
    - t+30min:  25 kWh =  25%
    - t+45min:  12.5 kWh = 12.5%
    - t+60min:   8 kWh =   8%  (soc-minima forces ~9.7 kW of charging in [t+45, t+60])
    """
    assets, sensors, _soc_sensors = smart_building

    # Create an additional SOC sensor with '%' unit attached to the Test Heat Buffer asset
    soc_sensor_pct = Sensor(
        "state of charge percent",
        unit="%",
        event_resolution=timedelta(hours=0),
        generic_asset=assets["Test Heat Buffer"],
        timezone="Europe/Amsterdam",
    )
    fresh_db.session.add(soc_sensor_pct)
    fresh_db.session.flush()

    assert len(soc_sensor_pct.search_beliefs()) == 0

    queue = app.queues["scheduling"]
    start = pd.Timestamp("2015-01-03").tz_localize("Europe/Amsterdam")
    end = pd.Timestamp("2015-01-04").tz_localize("Europe/Amsterdam")

    soc_max_kwh = 100

    scheduler_specs = {
        "module": "flexmeasures.data.models.planning.storage",
        "class": "StorageScheduler",
    }

    flex_model = {
        "power-capacity": "10kW",
        "soc-at-start": f"{soc_max_kwh}kWh",  # starting full → first steps are idle
        "soc-min": 0.0,
        "soc-max": f"{soc_max_kwh}kWh",
        "storage-efficiency": "50%",
        "charging-efficiency": "100%",
        "discharging-efficiency": "100%",
        "prefer-charging-sooner": False,
        "state-of-charge": {"sensor": soc_sensor_pct.id},
        # At t+60min, the SOC must be ≥ 8 kWh (= 8%), forcing charging in [t+45, t+60]
        "soc-minima": [{"datetime": "2015-01-03T01:00+01:00", "value": "8 kWh"}],
    }

    flex_context = {
        "consumption-price": "100 EUR/MWh",
        "production-price": "0 EUR/MWh",
        "site-production-capacity": "1MW",
        "site-consumption-capacity": "1MW",
    }

    create_scheduling_job(
        asset_or_sensor=sensors["Test Heat Buffer"],
        scheduler_specs=scheduler_specs,
        flex_model=flex_model,
        flex_context=flex_context,
        enqueue=True,
        start=start,
        end=end,
        round_to_decimals=12,
        resolution=timedelta(minutes=15),
    )

    # Work on jobs
    work_on_rq(queue, handle_scheduling_exception)

    # Retrieve the SOC schedule from the %-unit sensor.
    # No resolution argument needed: the sensor has event_resolution=timedelta(0)
    # (instantaneous), so beliefs are already stored as point-in-time events.
    soc_data = soc_sensor_pct.search_beliefs().reset_index()
    assert len(soc_data) > 0

    # All values must be valid percentages
    assert soc_data["event_value"].between(0, 100).all()

    soc_values = soc_data["event_value"].values

    # Verify the idle-decay pattern: starting full, 50% storage efficiency
    # (soc-at-start = soc-max means charging is not possible until the SOC decays)
    storage_eff = 0.5
    for i in range(4):
        expected_pct = 100.0 * (storage_eff**i)  # 100, 50, 25, 12.5
        assert np.isclose(
            soc_values[i], expected_pct, rtol=1e-9
        ), f"Expected SOC at step {i} = {expected_pct}%, got {soc_values[i]:.6f}%"

    # At t+60min (index 4), the soc-minima forces charging → SOC ≈ 8%
    assert np.isclose(
        soc_values[4], 8.0, rtol=1e-4
    ), f"Expected SOC at t+60min ≈ 8%, got {soc_values[4]:.6f}%"


def test_save_state_of_charge_percent_sensor_with_zero_soc_max_fails(
    fresh_db,
    app,
    smart_building,
):
    """Test that the SOC schedule is silently skipped (no crash) when soc-max is zero,
    because the '%' conversion requires a non-zero capacity."""
    assets, sensors, _soc_sensors = smart_building

    soc_sensor_pct = Sensor(
        "state of charge percent",
        unit="%",
        event_resolution=timedelta(hours=0),
        generic_asset=assets["Test Heat Buffer"],
        timezone="Europe/Amsterdam",
    )
    fresh_db.session.add(soc_sensor_pct)
    fresh_db.session.flush()

    assert len(soc_sensor_pct.search_beliefs()) == 0

    queue = app.queues["scheduling"]
    start = pd.Timestamp("2015-01-03").tz_localize("Europe/Amsterdam")
    end = pd.Timestamp("2015-01-04").tz_localize("Europe/Amsterdam")

    scheduler_specs = {
        "module": "flexmeasures.data.models.planning.storage",
        "class": "StorageScheduler",
    }

    job = create_scheduling_job(
        asset_or_sensor=sensors["Test Heat Buffer"],
        scheduler_specs=scheduler_specs,
        flex_model={
            "power-capacity": "10kW",
            "soc-at-start": "0kWh",
            "soc-min": 0.0,
            "soc-max": "0kWh",
            "state-of-charge": {"sensor": soc_sensor_pct.id},
            "prefer-charging-sooner": True,
            "storage-efficiency": "100%",
            "charging-efficiency": "100%",
            "discharging-efficiency": "100%",
        },
        flex_context={
            "consumption-price": "100 EUR/MWh",
            "production-price": "0 EUR/MWh",
            "site-production-capacity": "1MW",
            "site-consumption-capacity": "1MW",
        },
        enqueue=True,
        start=start,
        end=end,
        round_to_decimals=12,
        resolution=timedelta(minutes=15),
    )

    work_on_rq(queue, handle_scheduling_exception)

    # With soc-max = 0, the job should fail and the SOC schedule should not be saved
    assert job.is_failed
    assert len(soc_sensor_pct.search_beliefs()) == 0


def test_scheduling_unit_conversion(
    fresh_db,
    app,
    add_battery_kWh_assets_fresh_db,
    setup_fresh_test_data,
    add_market_prices_fresh_db,
):
    """Test scheduling of a battery consumption sensor and an inflexible device with MWh units, ensuring correct data creation and unit handling."""

    battery_asset = add_battery_kWh_assets_fresh_db["Test battery"]
    battery_consumption_sensor = battery_asset.sensors[0]
    battery_inflexible_sensor = battery_asset.sensors[1]

    tz = pytz.timezone("Europe/Amsterdam")
    start = tz.localize(datetime(2015, 1, 2))
    end = tz.localize(datetime(2015, 1, 3))
    resolution = timedelta(minutes=15)

    # Verify the scheduler DataSource does not exist yet
    assert (
        fresh_db.session.execute(
            select(DataSource).filter_by(name="FlexMeasures", type="scheduler")
        ).scalar_one_or_none()
        is None
    )

    job = create_scheduling_job(
        asset_or_sensor=battery_consumption_sensor,
        start=start,
        end=end,
        belief_time=start,
        resolution=resolution,
        flex_model={
            "roundtrip-efficiency": "98%",
            "storage-efficiency": 0.999,
        },
        flex_context={"inflexible-device-sensors": [battery_inflexible_sensor.id]},
    )

    print("Job: %s" % job.id)

    work_on_rq(app.queues["scheduling"], exc_handler=exception_reporter)

    # Verify the scheduler DataSource was created during job execution
    scheduler_source = fresh_db.session.execute(
        select(DataSource).filter_by(name="Seita", type="scheduler")
    ).scalar_one_or_none()
    assert scheduler_source is not None

    power_values = fresh_db.session.scalars(
        select(TimedBelief)
        .filter(TimedBelief.sensor_id == battery_consumption_sensor.id)
        .filter(TimedBelief.source_id == scheduler_source.id)
    ).all()

    # Check power limits: max charging should be equal capacity * resolution
    max_allowed = 2 * 0.25  # 2 MW * 0.25h = 0.5 MWh
    assert (
        max(v.event_value for v in power_values) == max_allowed
    ), "Expected charging (positive values) at max rate"

    # Same for discharging
    assert (
        min(v.event_value for v in power_values) == -max_allowed
    ), "Expected discharging (negative values at max rate"


def test_scheduling_device_with_nested_output_sensor_only(
    fresh_db,
    app,
    smart_building,
):
    """A device declaring its power sensor only via a nested consumption output
    reference (plus a state-of-charge sensor) must schedule and save successfully.

    Regression test: since PR #2321, such a device's power sensor intentionally
    resolves to its consumption output sensor (so the device is not misclassified
    as a stock-only entry). That sensor then appeared BOTH as a
    ``storage_schedule`` output AND as a ``consumption_schedule`` output. Saving
    both in the same scheduling-job transaction violated the ``timed_belief``
    primary key (UniqueViolation), deterministically failing the whole job.
    Only the ``consumption_schedule`` output should be emitted for that sensor.
    """
    from flexmeasures.data.models.planning.storage import StorageScheduler

    assets, sensors, soc_sensors = smart_building
    queue = app.queues["scheduling"]
    start = pd.Timestamp("2015-01-03").tz_localize("Europe/Amsterdam")
    end = pd.Timestamp("2015-01-04").tz_localize("Europe/Amsterdam")
    resolution = timedelta(minutes=15)

    # The device's only power sensor reference is this nested consumption output sensor
    consumption_sensor = Sensor(
        name="consumption output",
        unit="MW",
        event_resolution=resolution,
        generic_asset=assets["Test Battery"],
        timezone="Europe/Amsterdam",
    )
    fresh_db.session.add(consumption_sensor)
    fresh_db.session.flush()

    flex_model = [
        {
            # This entry has no top-level power sensor; its power sensor resolves
            # to the nested consumption output sensor (see _resolve_power_sensor).
            "consumption": {"sensor": consumption_sensor.id},
            "state-of-charge": {"sensor": soc_sensors["Test Battery"].id},
            "soc-at-start": "0.2 MWh",
            "soc-min": "0 MWh",
            "soc-max": "1 MWh",
            "power-capacity": "1 MW",
        },
        {
            # A second device with a regular power sensor, so the flex-model
            # stays a multi-device list throughout (like the field setup in
            # which this bug was observed).
            "sensor": sensors["Test EV"].id,
            "soc-at-start": "0 MWh",
            "soc-min": "0 MWh",
            "soc-max": "1 MWh",
            "power-capacity": "1 MW",
        },
    ]
    flex_context = {
        "consumption-price": "100 EUR/MWh",
        "production-price": "50 EUR/MWh",
        "site-power-capacity": "2 MW",
    }

    # Each output sensor appears at most once across the scheduler's outputs
    scheduler: Scheduler = StorageScheduler(
        assets["Test Site"],
        start,
        end,
        resolution,
        flex_model=flex_model,
        flex_context=flex_context,
        return_multiple=True,
    )
    results = scheduler.compute()
    sensor_ids = [
        result["sensor"].id for result in results if result.get("sensor") is not None
    ]
    assert len(sensor_ids) == len(set(sensor_ids)), "no sensor should appear twice"
    names_for_consumption_sensor = [
        result["name"]
        for result in results
        if result.get("sensor") is not None
        and result["sensor"].id == consumption_sensor.id
    ]
    # The consumption/production output path defines the sign conventions for
    # output sensors, so that entry (not "storage_schedule") should be kept.
    assert names_for_consumption_sensor == ["consumption_schedule"]

    # The job saves successfully (this used to fail on a timed_belief UniqueViolation)
    job = create_scheduling_job(
        asset_or_sensor=assets["Test Site"],
        start=start,
        end=end,
        belief_time=start,
        resolution=resolution,
        flex_model=flex_model,
        flex_context=flex_context,
        enqueue=True,
    )
    work_on_rq(queue, exc_handler=exception_reporter)
    job.refresh()
    assert job.get_status() == "finished", job.meta.get("exception")

    # The sensor got exactly one series of timed_belief rows (96 quarter-hours)
    beliefs = fresh_db.session.scalars(
        select(TimedBelief).filter(TimedBelief.sensor_id == consumption_sensor.id)
    ).all()
    assert len(beliefs) == 96
    assert len({belief.event_start for belief in beliefs}) == 96
