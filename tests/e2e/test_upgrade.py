"""An upgrade of a host that is in use. See stack.py for what runs, and for the settings needed."""

import json
import time
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

import pytest

from tests.e2e.stack import COLLEAGUE, OWNER, Stack

# In EUR/kWh, because the profit-or-loss reporter wants prices per the unit of energy that goes with the battery's kW.
PRICES = [
    0.072,
    0.065,
    0.021,
    0.049,
    0.06,
    0.071,
    0.088,
    0.098,
    0.185,
    0.12,
    0.09,
    0.078,
]
PRICES += [
    0.07,
    0.056,
    0.042,
    0.04,
    0.067,
    0.099,
    0.143,
    0.134,
    0.101,
    0.085,
    0.08,
    0.074,
]


def in_utc(timestamp: str) -> datetime:
    """Read the time of a log to the second, however the version at hand writes it: as an HTTP date, in UTC without saying so, or with an offset."""
    if timestamp.endswith("GMT"):
        return parsedate_to_datetime(timestamp)
    moment = datetime.fromisoformat(timestamp).replace(microsecond=0)
    if moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


# What is stored of each annotation, with its times in UTC, and what it is about.
ANNOTATIONS = """
    SELECT a.id, a.content, a.type,
           (a.start AT TIME ZONE 'UTC')::text, (a."end" AT TIME ZONE 'UTC')::text, (a.belief_time AT TIME ZONE 'UTC')::text,
           a.source_id, o.account_id, g.generic_asset_id, s.sensor_id
    FROM annotation a
    LEFT JOIN annotations_accounts o ON o.annotation_id = a.id
    LEFT JOIN annotations_assets g ON g.annotation_id = a.id
    LEFT JOIN annotations_sensors s ON s.annotation_id = a.id
    ORDER BY a.id, o.account_id, g.generic_asset_id, s.sensor_id
"""

# The latest release, and the last patch release of the previous minor version, each with the date to resolve its dependencies by.
# That date also applies to the release itself, so it cannot be before the day the release came out.
RELEASES = {"1.1.6": "2026-12-29", "1.2.2": "2026-12-29"}


@pytest.fixture(params=RELEASES)
def host(request, tmp_path):
    """A host that runs a released version."""
    s = Stack(tmp_path)
    s.install_release(request.param, RELEASES[request.param])
    s.empty_redis()
    try:
        s.create_database()
        s.cli("db", "upgrade")
        s.add_toy_account()
        s.serve()
        yield s
    finally:
        s.stop()
        # For a failed test, pytest shows what is printed here: the server's answer to a request does not say what went wrong in it.
        # A traceback is a few thousand characters long, and the lines of shutting down come after it.
        print(s.logs(tail=20_000))
        s.drop_database()


def test_upgrade_keeps_a_used_host_working(host):  # noqa: C901
    """A host upgrades from a release with data of its own, still has all of it, and goes on computing with it."""
    battery = host.ids["FM_TOY_BATTERY_SENSOR_ID"]
    building_asset = host.ids["FM_TOY_BUILDING_ASSET_ID"]
    battery_asset = host.ids["FM_TOY_BATTERY_ASSET_ID"]
    # The automation computes the day after the one it runs on, so the test cannot run across midnight (UTC).
    now = datetime.now(timezone.utc)
    midnight = now.replace(hour=0, minute=0, second=0) + timedelta(days=1)
    if midnight - now < timedelta(minutes=10):
        time.sleep((midnight - now).total_seconds() + 1)
    start = datetime.now(timezone.utc).replace(
        hour=0, minute=0, second=0, microsecond=0
    ) + timedelta(days=1)
    window = {"start": start.isoformat(), "duration": "P1D"}
    token = host.token(OWNER)

    def call(method, path, body=None, api="/api/v3_0"):
        status, answer = host.request(method, f"{api}{path}", token, body)
        assert status in (200, 201, 202), (method, path, status, answer)
        return answer

    def call_ui(method, path, body=None):
        return call(method, path, body, api="/api/ui")

    def add_sensor(name, unit):
        return call(
            "POST",
            "/sensors",
            {
                "name": name,
                "unit": unit,
                "event_resolution": "PT1H",
                "generic_asset_id": building_asset,
            },
        )["id"]

    def values(sensor, unit):
        return call(
            "GET",
            f"/sensors/{sensor}/data?start={start:%Y-%m-%dT%H:%M:%SZ}&duration=P1D&unit={unit}&resolution=PT1H",
        )["values"]

    def wait_for_values(what, sensor, unit):
        def complete():
            found = values(sensor, unit)
            return None not in found and len(found) == 24, found

        return host.wait_for(what, complete)

    # Use the released version: prices, a schedule, a report on what the schedule costs, and an automation of that report.
    price = add_sensor("day-ahead prices of our supplier", "EUR/kWh")
    costs = add_sensor("battery costs", "EUR")
    automated_costs = add_sensor("battery costs, by automation", "EUR")
    call(
        "POST",
        f"/sensors/{price}/data",
        {**window, "values": PRICES, "unit": "EUR/kWh"},
    )
    wait_for_values("the prices can be read back", price, "EUR/kWh")
    trigger = {
        **window,
        "flex-model": {
            "soc-at-start": "100 kWh",
            "soc-min": "100 kWh",
            "soc-max": "400 kWh",
            "power-capacity": "300 kW",
            "roundtrip-efficiency": "90%",
        },
        "flex-context": {
            "consumption-price": {"sensor": price},
            "production-price": {"sensor": price},
            "site-power-capacity": "500 kW",
        },
    }
    call("POST", f"/sensors/{battery}/schedules/trigger", trigger)
    wait_for_values("the released version computes a schedule", battery, "kW")

    reporter = "ProfitOrLossReporter"
    config = {"consumption_price_sensor": price, "loss_is_positive": True}

    def parameters(output):
        return {"input": [{"sensor": battery}], "output": [{"sensor": output}]}

    def report(output):
        """Have a report computed on what the schedule costs, and return the costs."""
        end = start + timedelta(days=1)
        period = {"start": start.isoformat(), "end": end.isoformat()}
        call(
            "POST",
            f"/assets/{building_asset}/reports/trigger",
            {
                "reporter": reporter,
                "config": config,
                "parameters": {**parameters(output), **period},
            },
        )
        return wait_for_values("the report is computed", output, "EUR")

    def write(name, content):
        (host.home / name).write_text(json.dumps(content))
        return name

    def in_database(query):
        """What is in the database, for what the app does not show as it is stored."""
        return host.sql(host.env["SQLALCHEMY_DATABASE_URI"], query)

    def sources(sensor):
        """The IDs of the data sources that the sensor's data is recorded under."""
        return in_database(
            f"SELECT DISTINCT source_id FROM timed_belief WHERE sensor_id = {sensor}"
        )

    report(costs)

    # Let the automation run by its recurrence, as only that leaves a record of the run in v1.1, and change the recurrence afterwards.
    # The API only lets admins have an automation run each minute, so add it with the CLI.
    host.cli(
        *("add", "automation", "--asset", str(building_asset)),
        *("--name", "costs of tomorrow", "--type", "reporting"),
        *("--cron", "* * * * *", "--timezone", "UTC"),
        *("--start-offset", "1D,DB", "--duration", "P1D"),
        *("--reporter", reporter, "--config", write("config.json", config)),
        *("--parameters", write("parameters.json", parameters(automated_costs))),
    )

    [automation] = call("GET", f"/assets/{building_asset}/automations")["automations"]
    automation_path = f"/assets/{building_asset}/automations/{automation['id']}"

    def run_due_automations():
        output = host.cli("jobs", "run-automations")
        return "queued 1 reporting job(s)" in output, output

    def run_succeeded():
        runs = call("GET", automation_path)["run-stats"]
        return runs["execution"].get("succeeded") == 1, runs

    host.wait_for("the automation is due", run_due_automations, timeout=90)
    host.wait_for("the run is recorded as succeeded", run_succeeded)
    call("PATCH", automation_path, {"cron": "15 2 * * *"})

    # Manage the organisation and its users, which leaves audit logs.
    # The API mails a user it adds, for which there is no server here, so add the user with the CLI.
    account = call("GET", f"/assets/{building_asset}")["account_id"]
    host.cli(
        *("add", "user", "--username", "planner", "--email", COLLEAGUE[0]),
        *("--account", str(account)),
        input=f"{COLLEAGUE[1]}\n{COLLEAGUE[1]}\n",
    )
    users = {u["email"]: u["id"] for u in call("GET", f"/users?account_id={account}")}
    owner, colleague = users[OWNER[0]], users[COLLEAGUE[0]]
    call("PATCH", f"/users/{colleague}", {"active": False})
    call("PATCH", f"/users/{colleague}", {"active": True})
    colors = {"primary_color": "#1a3443", "secondary_color": "#f1a122"}
    call("PATCH", f"/accounts/{account}", colors)

    # Annotate the organisation, an asset and a sensor.
    for hour, path, content in (
        (0, f"/accounts/{account}", "Office closed"),
        (6, f"/assets/{battery_asset}", "Battery inspection"),
        (12, f"/sensors/{battery}", "Meter replaced"),
    ):
        annotation = {
            "content": content,
            "start": (start + timedelta(hours=hour)).isoformat(),
            "end": (start + timedelta(hours=hour + 2)).isoformat(),
            "type": "warning",
        }
        call("POST", f"{path}/annotations", annotation)

    def check_graphs_get_annotations():
        """The graphs of the battery get its annotations and those of its organisation, and the graphs of its sensor get the sensor's.

        These answers are formatted for charts, so they can change without the stored annotations changing.
        """
        day = f"start={start:%Y-%m-%dT%H:%M:%SZ}&end={start + timedelta(days=1):%Y-%m-%dT%H:%M:%SZ}"
        of_asset = call("GET", f"/assets/{battery_asset}/chart_annotations?{day}")
        of_sensor = call_ui("GET", f"/sensor/{battery}/chart_annotations?{day}")
        for text, answer in (
            ("Office closed", of_asset),
            ("Battery inspection", of_asset),
            ("Meter replaced", of_sensor),
        ):
            assert text in str(answer), (text, answer)

    # Choose which failed automations to hear about, which v1.1 does not offer yet.
    # The owner hears about them by default, so only opting out is stored.
    has_monitoring = not host.release.startswith("1.1.")
    if has_monitoring:
        call("PATCH", automation_path, {"monitored": False})
        call_ui("PATCH", f"/users/{owner}/notifications", {"accounts": []})

    def log(path):
        """What happened, who did it and when."""
        answer = call("GET", f"{path}/auditlog?per_page=99")
        records = answer if isinstance(answer, list) else answer["data"]
        return sorted(
            (
                (in_utc(r["event_datetime"]), r["event"], r["active_user_id"])
                for r in records
            ),
            key=lambda record: record[:2],
        )

    def kept():
        """What the owner can read, and has to find unchanged after the upgrade."""
        details = call("GET", automation_path)
        runs = details["run-stats"]
        run = runs["latest-run"]
        organisation = call("GET", f"/accounts/{account}")
        found = {
            "prices": values(price, "EUR/kWh"),
            "schedule": values(battery, "kW"),
            "costs": values(costs, "EUR"),
            "automated costs": values(automated_costs, "EUR"),
            "graphs": [
                call("GET", f"/assets/{asset}")["sensors_to_show"]
                for asset in (building_asset, battery_asset)
            ],
            "automation": {
                key: details[key]
                for key in (
                    *("id", "name", "cron", "timezone", "active", "parameters"),
                    "revision",
                )
            },
            "cursor of the automation": in_utc(details["cursor"]),
            "number of runs": runs["total"],
            "run": {
                key: run[key]
                for key in (
                    *("id", "scheduled-at", "dispatch-state", "execution-state"),
                    *("queued-job-count", "last-error", "revision"),
                )
            },
            "users": {
                u["email"]: (u["id"], u["active"], u["flexmeasures_roles"])
                for u in call("GET", f"/users?account_id={account}")
            },
            "colors": {key: organisation[key] for key in colors},
            # The app shows annotations as formatted for charts, so read what is stored.
            "annotations": in_database(ANNOTATIONS),
            "log of the organisation": log(f"/accounts/{account}"),
            "log of the user": log(f"/users/{colleague}"),
            "log of the asset": log(f"/assets/{building_asset}"),
        }
        if has_monitoring:
            found["monitored"] = details["monitored"]
            # The app only shows the subscriptions within a page, so read what is stored.
            found["subscriptions"] = in_database(
                "SELECT user_id, account_id, subscribed FROM automation_monitoring"
            )
        return found

    before = kept()
    assert before["prices"] == PRICES
    assert None not in before["schedule"] and None not in before["costs"]
    assert before["automated costs"] == pytest.approx(before["costs"])
    assert before["automation"]["cron"] == "15 2 * * *"
    assert before["number of runs"] == 1
    for what, text in (
        ("log of the organisation", "Organisation updated"),
        ("log of the user", "Active status changed"),
        ("log of the asset", "costs of tomorrow"),
    ):
        assert text in str(before[what]), (what, before[what])
    assert [(row[1], *row[7:]) for row in before["annotations"]] == [
        ("Office closed", account, None, None),
        ("Battery inspection", None, battery_asset, None),
        ("Meter replaced", None, None, battery),
    ]
    check_graphs_get_annotations()
    if has_monitoring:
        assert before["monitored"] is False
        assert before["subscriptions"] == [(owner, account, False)]

    source = sources(costs)
    assert len(source) == 1 and sources(automated_costs) == source

    # Upgrade, as documented: stop, install the new version, migrate, start.
    host.stop()
    host.install()
    host.cli("db", "upgrade")
    host.assert_migrated()
    host.serve()

    token = host.token(OWNER)
    after = kept()
    changed = [
        f"{what}:\n  before: {before[what]}\n  after:  {after[what]}"
        for what in before
        if after[what] != before[what]
    ]
    assert not changed, "The upgrade changed\n" + "\n".join(changed)
    check_graphs_get_annotations()

    # The same report still computes the same, and is recorded under the source it already had.
    costs_after_upgrade = add_sensor("battery costs, after the upgrade", "EUR")
    assert report(costs_after_upgrade) == pytest.approx(before["costs"])
    assert sources(costs_after_upgrade) == source

    # The owner can now record forecasts too, under a data source of their own next to the one of the prices posted before the upgrade.
    forecasts = add_sensor("our own price forecasts", "EUR/kWh")
    call(
        "POST",
        f"/sensors/{forecasts}/data",
        {
            **window,
            "values": PRICES,
            "unit": "EUR/kWh",
            "source-type": "forecaster",
        },
    )
    wait_for_values("the forecasts can be read back", forecasts, "EUR/kWh")

    # Expensive hours have moved, and the new version schedules the battery around them.
    # The server would answer a repeated request with the job it already did, so ask for a new one.
    call(
        "POST",
        f"/sensors/{price}/data",
        {**window, "values": PRICES[::-1], "unit": "EUR/kWh"},
    )
    host.wait_for(
        "the new prices can be read back",
        lambda: (lambda v: (v == PRICES[::-1], v))(values(price, "EUR/kWh")),
    )
    call(
        "POST",
        f"/sensors/{battery}/schedules/trigger",
        {**trigger, "force-new-job-creation": True},
    )
    host.wait_for(
        "the new version computes a schedule",
        lambda: (lambda v: (v != before["schedule"], v))(values(battery, "kW")),
    )
    # Emptying the 300 kWh above soc-min delivers 300 * sqrt(0.9) = 284.6 kWh, in the dearest hour.
    dearest = PRICES[::-1].index(max(PRICES))
    schedule = values(battery, "kW")
    assert schedule[dearest] == pytest.approx(284.6, abs=0.1)
    # Discharging counts as positive here, and half of the losses occur on the way in, and half on the way out.
    stored = 100
    for power in schedule:
        stored -= power / 0.9**0.5 if power > 0 else power * 0.9**0.5
        assert 99.9 < stored < 400.1, schedule

    # The automation made before the upgrade computes the same as a new report does, now on the new schedule and prices.
    new_costs = add_sensor("battery costs, with the new prices", "EUR")
    expected = report(new_costs)
    assert expected != pytest.approx(before["costs"])
    call("POST", f"{automation_path}/trigger")
    host.wait_for(
        "the automation computes the new costs",
        lambda: (lambda v: (v == pytest.approx(expected), v))(
            values(automated_costs, "EUR")
        ),
    )
    assert sources(new_costs) == sources(automated_costs) == source
