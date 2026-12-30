"""An automation's status in API responses, and how changes made through the API keep it up to date."""

from datetime import timedelta

import pytest
from flask import url_for
from sqlalchemy import select

from flexmeasures import Forecaster
from flexmeasures.data.models.automations import Automation
from flexmeasures.data.models.time_series import Sensor
from flexmeasures.data.models.user import User
from flexmeasures.data.services.automation_status import refresh_automation_status
from flexmeasures.data.services.data_sources import get_data_generator


@pytest.fixture()
def automation_run_by_prosumer(
    fresh_db, setup_roles_users_fresh_db, setup_generic_assets_fresh_db
) -> Automation:
    """A forecast automation on the prosumer's battery, which runs as a plain prosumer user and reads one regressor."""
    battery = setup_generic_assets_fresh_db["test_battery"]
    output = Sensor(
        name="forecast output",
        unit="MW",
        event_resolution=timedelta(minutes=15),
        generic_asset=battery,
    )
    regressor = Sensor(
        name="forecast regressor",
        unit="MW",
        event_resolution=timedelta(minutes=15),
        generic_asset=battery,
    )
    fresh_db.session.add_all([output, regressor])
    fresh_db.session.flush()
    forecaster = get_data_generator(
        source=None,
        model="TrainPredictPipeline",
        config={"regressors": [regressor.id]},
        save_config=True,
        data_generator_type=Forecaster,
    )
    automation = Automation(
        asset=battery,
        generator=forecaster.data_source,
        type="forecasting",
        name="Battery forecasts",
        cronstr="0 6 * * *",
        parameters={"sensor": output.id},
        execution_user_id=setup_roles_users_fresh_db["Test Prosumer User"],
    )
    fresh_db.session.add(automation)
    fresh_db.session.flush()
    refresh_automation_status(automation)
    fresh_db.session.commit()
    assert automation.status == "ok"
    return automation


def listed_status(client, automation: Automation) -> dict:
    response = client.get(url_for("AssetAPI:get_automations", id=automation.asset_id))
    assert response.status_code == 200, response.json
    (listed,) = [a for a in response.json["automations"] if a["id"] == automation.id]
    return listed["status"]


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user_2@seita.nl"], indirect=True
)
def test_listing_says_the_runs_of_an_automation_can_start(
    client, fresh_db, automation_run_by_prosumer, requesting_user
):
    status = listed_status(client, automation_run_by_prosumer)
    assert status["state"] == "ok"
    assert "reason" not in status
    assert status["since"] is not None


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user_2@seita.nl"], indirect=True
)
def test_deactivating_the_run_user_refuses_the_runs(
    client, fresh_db, automation_run_by_prosumer, requesting_user
):
    run_user_id = automation_run_by_prosumer.execution_user_id
    response = client.patch(
        url_for("UserAPI:patch", id=run_user_id), json={"active": False}
    )
    assert response.status_code == 200, response.json

    status = listed_status(client, automation_run_by_prosumer)
    assert status["state"] == "runs-refused"
    assert status["reason"] == "run-user-inactive"
    assert f"(user {run_user_id})" in status["message"]

    # Reactivating them lets the runs start again.
    response = client.patch(
        url_for("UserAPI:patch", id=run_user_id), json={"active": True}
    )
    assert response.status_code == 200, response.json
    assert listed_status(client, automation_run_by_prosumer)["state"] == "ok"


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user_2@seita.nl"], indirect=True
)
def test_deleting_a_regressor_refuses_the_runs(
    client, fresh_db, automation_run_by_prosumer, requesting_user
):
    regressor = fresh_db.session.scalars(
        select(Sensor).filter_by(name="forecast regressor")
    ).one()
    response = client.delete(url_for("SensorAPI:delete", id=regressor.id))
    assert response.status_code == 204, response.json

    status = listed_status(client, automation_run_by_prosumer)
    assert status["state"] == "runs-refused"
    assert status["reason"] == "definition-invalid"


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user_2@seita.nl"], indirect=True
)
def test_deleting_the_asset_of_a_regressor_refuses_the_runs(
    client, fresh_db, automation_run_by_prosumer, requesting_user
):
    """Deleting an asset deletes its sensors along with it, which refuses the runs of an automation elsewhere that reads one."""
    from flexmeasures.data.models.generic_assets import GenericAsset

    battery = automation_run_by_prosumer.asset
    weather_station = GenericAsset(
        name="weather station",
        generic_asset_type=battery.generic_asset_type,
        owner=battery.owner,
    )
    fresh_db.session.add(weather_station)
    regressor = fresh_db.session.scalars(
        select(Sensor).filter_by(name="forecast regressor")
    ).one()
    regressor.generic_asset = weather_station
    fresh_db.session.commit()

    response = client.delete(url_for("AssetAPI:delete", id=weather_station.id))
    assert response.status_code == 204, response.json

    status = listed_status(client, automation_run_by_prosumer)
    assert status["state"] == "runs-refused"
    assert status["reason"] == "definition-invalid"


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user_2@seita.nl"], indirect=True
)
def test_deactivating_another_user_leaves_the_status_alone(
    client, fresh_db, automation_run_by_prosumer, requesting_user
):
    since = listed_status(client, automation_run_by_prosumer)["since"]
    other = fresh_db.session.scalars(
        select(User).filter_by(email="test_prosumer_user_3@seita.nl")
    ).one()
    response = client.patch(
        url_for("UserAPI:patch", id=other.id), json={"active": False}
    )
    assert response.status_code == 200, response.json
    assert listed_status(client, automation_run_by_prosumer) == {
        "state": "ok",
        "since": since,
    }
