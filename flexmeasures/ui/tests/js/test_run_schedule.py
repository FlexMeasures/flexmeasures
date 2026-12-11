"""Browser checks for manually scheduling an asset and saving explicit defaults."""

import json
from pathlib import Path

import pytest
from jinja2 import Environment, StrictUndefined


@pytest.fixture(scope="module", autouse=True)
def setup_ui_test_data():
    """The modal's browser checks do not need the UI database fixtures."""


def modal_setup():
    """Exercise the same modal markup and module that the asset page loads."""
    template = (
        Path(__file__).resolve().parents[2] / "templates/assets/run_schedule.html"
    )
    markup = (
        Environment(autoescape=True, undefined=StrictUndefined)
        .from_string(template.read_text())
        .render(asset={"id": 3}, url_for=lambda *args, **kwargs: "/assets/3/context")
    )
    return f"""
        import {{ initializeRunSchedule }} from "/js/run-schedule.js";
        document.body.insertAdjacentHTML("beforeend", {json.dumps(markup)});
        const root = document.getElementById("runScheduleModal");
        const field = role => root.querySelector(`[data-role="${{role}}"]`);
        const requests = [];
        const pending = [];
        window.fetch = (url, options = {{}}) => {{
            requests.push({{url: String(url), options}});
            return new Promise((resolve, reject) => pending.push({{resolve, reject}}));
        }};
        const tick = () => new Promise(resolve => setTimeout(resolve, 0));
        const answer = async (data, status = 200) => {{
            check("there is a request awaiting its response", pending.length > 0);
            pending.shift().resolve({{ok: status < 400, status, json: async () => data}});
            await tick();
        }};
        const notices = [];
        window.showToast = (...args) => notices.push(args);
        initializeRunSchedule(root, {{
            optionsUrl: "/api/ui/assets/3/scheduling-suggestions",
            assetApiUrl: "/api/v3_0/assets/3",
            sensorsApiUrl: "/api/v3_0/sensors",
            assetId: 3,
            newSensorUrl: "/assets/3/sensors/new",
            triggerUrl: "/api/v3_0/assets/3/schedules/trigger",
            jobsUrl: "/api/v3_0/jobs",
            configUrl: "/assets/3/context",
        }});
    """


OPTIONS = """
    const available = {
        power_sensors: [{id: 7, name: "Battery power", unit: "kW", url: "/sensors/7"}],
        consumption_price: null, power_capacity: null, power_capacity_kw: null,
        requires_soc: true, is_storage: true, soc_min: null,
        price_sensors: [{id: 12, name: "Day-ahead", unit: "EUR/MWh", url: "/sensors/12"}],
        soc_sensors: [{id: 13, name: "Battery charge", value: 4.5, unit: "kWh",
                       event_start: "2026-10-14T09:00:00+02:00", timezone: "Europe/Amsterdam", "sensor-usable": true}],
        warnings: [], can_save: true,
    };
    const open = () => root.dispatchEvent(new Event("show.bs.modal"));
    const change = role => field(role).dispatchEvent(new Event("change"));
    const submit = () => field("form").dispatchEvent(new Event("submit", {cancelable: true}));
    const chooseDefaults = () => {
        field("price").value = "12";
        change("price");
        field("capacity").value = "10";
        change("capacity");
        field("soc").value = "0";
        field("soc").dispatchEvent(new Event("input"));
    };
"""


def test_lookup_is_lazy_and_disables_dependent_controls(assert_js):
    assert_js(modal_setup() + OPTIONS + """
        eq("asset page initialization performs no lookup", requests.length, 0);
        open();
        eq("opening starts one lookup", requests.length, 1);
        check("start defaults to the ongoing hour", new Date(field("start").value).getHours() === new Date().getHours() && new Date(field("start").value).getMinutes() === 0);
        check("lookup uses kebab-case timing fields", new URL(requests[0].url).searchParams.has("start-time") && new URL(requests[0].url).searchParams.has("end-time"));
        check("price selection waits for lookup", field("price").disabled);
        check("SoC selection waits for lookup", field("soc-source").disabled);
        check("run waits for lookup", field("run").disabled);
        eq("disabled button wrapper has a hoverable explanation", field("run-tooltip").title, "Disabled; check prerequisite warnings.");
        check("disabled button wrapper can receive focus", field("run-tooltip").tabIndex === 0);
        check("loading is announced", notices.some(item => item[0].includes("Checking prerequisites")));
        await answer(available);
        eq("power sensor name links to its page", field("power").querySelector("a").getAttribute("href"), "/sensors/7");
        check("power sensor ID is visible", field("power").textContent.includes("ID: 7"));
        check("power sensor value has a label", root.querySelector('label[for="schedulePower"]').textContent.includes("Power sensor"));
        check("timing help spans both inputs", field("timezone").parentElement.classList.contains("col-12"));
        check("checked message is in an info box", field("status").classList.contains("alert-info") && !field("status").classList.contains("d-none"));
        check("price field is ready", !field("price").disabled);
        check("price choices include sensor IDs", field("price").options[1].textContent.includes("ID: 12"));
        check("missing defaults still prevent running", field("run").disabled);
        chooseDefaults();
        check("a selected price clears its warning", field("price-warning").classList.contains("d-none"));
        check("explicit defaults allow running", !field("run").disabled);
        eq("ready button has no disabled explanation", field("run-tooltip").title, "");
        eq("selected price sensor links to its page", field("selected-price").querySelector("a").getAttribute("href"), "/sensors/12");
        check("selected price sensor ID is visible", field("selected-price").textContent.includes("ID: 12"));
        check("SoC option describes an existing reading", field("soc-source").options[0].textContent.includes("existing SoC reading"));
        eq("manual SoC field prompts for a value", field("soc").placeholder, "Enter value");
        check("force checkbox keeps an associated label", root.querySelector('label[for="scheduleForce"]').classList.contains("form-check-label"));
        eq("nothing is saved just by choosing", requests.length, 1);
    """)


def test_demo_price_creation_is_explicit_and_selects_new_sensor(assert_js):
    assert_js(
        modal_setup() + OPTIONS + """
        field("start").value = "2026-10-25T01:00";
        field("duration").value = "48";
        open();
        await answer({...available, price_sensors: [], can_create_demo_prices: true});
        check("demo action appears when no prices are available", !field("demo-price-group").classList.contains("d-none"));
        eq("create choice is selected when there are no sensors", field("price").value, "__create_demo__");
        check("the create choice cannot be used as a price sensor", field("run").disabled);
        eq("dynamic daily prices are the default", field("demo-profile").value, "nl-october-day");
        eq("lookup does not create data", requests.length, 1);
        field("demo-price").click();
        check("existing demo sensors are checked first", requests[1].url.includes("/api/v3_0/sensors?"));
        await answer([]);
        eq("click creates sensor through API", requests[2].url, "/api/v3_0/sensors");
        eq("chosen profile is saved as sensor metadata", JSON.parse(JSON.parse(requests[2].options.body).attributes).demo_profile, "nl-october-day");
        check("demo action is disabled during creation", field("demo-price").disabled);
        await answer({id: 20, name: "Demo electricity price", unit: "EUR/MWh", url: "/sensors/20"}, 201);
        eq("prices are posted through sensor-data API", requests[3].url, "/api/v3_0/sensors/20/data");
        const prices = JSON.parse(requests[3].options.body).values;
        eq("both occurrences of the repeated Dutch hour get the same price", prices.slice(0, 4), [80, 75, 75, 70]);
        eq("the profile repeats by Dutch clock time the next day", prices.slice(25, 28), [80, 75, 70]);
        await answer({message: "Saved"}, 200);
        await answer({...available, price_sensors: [{id: 20, name: "Demo electricity price", unit: "EUR/MWh", url: "/sensors/20"}], can_create_demo_prices: true});
        eq("new price is selected", field("price").value, "20");
        check("demo price selection clears the missing-price warning", field("price-warning").classList.contains("d-none"));
        eq("new price links to its sensor page", field("selected-price").querySelector("a").getAttribute("href"), "/sensors/20");
        check("action hides once a price is available", field("demo-price-group").classList.contains("d-none"));
        field("retry").click();
        await answer({...available, price_sensors: [{id: 20, name: "Demo electricity price", unit: "EUR/MWh", url: "/sensors/20"}], can_create_demo_prices: true});
        check("rechecking keeps the selected demo price", field("price").value === "20");
        check("rechecking keeps its warning cleared", field("price-warning").classList.contains("d-none"));
        field("price").value = "";
        change("price");
        check("clearing the price choice restores its warning", !field("price-warning").classList.contains("d-none"));
    """,
        timezone="Europe/Amsterdam",
    )


def test_demo_price_creation_can_choose_uniform_profile(assert_js):
    assert_js(modal_setup() + OPTIONS + """
        open();
        await answer({...available, can_create_demo_prices: true});
        eq("a public sensor remains available", field("price").options[1].value, "12");
        eq("creation remains an option with a public sensor", field("price").options[2].value, "__create_demo__");
        field("price").value = "__create_demo__";
        change("price");
        check("the create choice does not enable scheduling", field("run").disabled);
        check("creation controls follow the dropdown choice", !field("demo-price-group").classList.contains("d-none"));
        field("demo-profile").value = "uniform";
        field("demo-price").click();
        await answer([]);
        eq("uniform profile is submitted", JSON.parse(JSON.parse(requests[2].options.body).attributes).demo_profile, "uniform");
        await answer({id: 21, name: "Demo electricity price (Uniform)", unit: "EUR/MWh", url: "/sensors/21"}, 201);
        eq("uniform demo values are posted", JSON.parse(requests[3].options.body).values[0], 100);
        await answer({message: "Saved"}, 200);
        await answer({...available, price_sensors: [available.price_sensors[0], {id: 21, name: "Demo electricity price (Uniform)", unit: "EUR/MWh", url: "/sensors/21"}]});
        eq("uniform price sensor is selected", field("price").value, "21");
    """)


def test_demo_price_action_reuses_matching_sensor(assert_js):
    assert_js(modal_setup() + OPTIONS + """
        open();
        await answer({...available, price_sensors: [], can_create_demo_prices: true});
        field("demo-price").click();
        await answer([{id: 25, name: "Demo electricity price (NL October Day)",
            unit: "EUR/MWh", generic_asset_id: 3,
            attributes: JSON.stringify({demo_data: true, demo_profile: "nl-october-day"})}]);
        eq("matching sensor is reused for new data", requests[2].url, "/api/v3_0/sensors/25/data");
        check("no new sensor was created", requests.filter(request => request.options.method === "POST" && request.url === "/api/v3_0/sensors").length === 0);
        await answer({message: "Saved"}, 200);
        await answer({...available, price_sensors: [{id: 25, name: "Demo electricity price (NL October Day)", unit: "EUR/MWh", url: "/sensors/25"}]});
        eq("reused sensor is selected", field("price").value, "25");
    """)


def test_period_lookup_ignores_stale_responses_and_can_retry_failure(assert_js):
    assert_js(modal_setup() + OPTIONS + """
        open();
        field("duration").value = "12";
        change("duration");
        check("old lookup is aborted", requests[0].options.signal.aborted);
        const latest = pending.pop();
        latest.resolve({ok: true, status: 200, json: async () => ({...available, price_sensors: [
            {id: 15, name: "Current prices", unit: "EUR/MWh"}
        ]})});
        await tick();
        await answer(available);
        eq("late old result cannot replace latest choices", field("price").options[1].value, "15");
        change("duration");
        await answer({message: "Price lookup unavailable"}, 503);
        check("failed lookup prevents running", field("run").disabled);
        check("failure is explained", field("status").textContent.includes("Price lookup unavailable"));
        check("retry is offered", !field("retry").classList.contains("d-none"));
        check("retry is a link in the footer", field("retry").tagName === "A" && field("retry").parentElement.classList.contains("modal-footer"));
        field("retry").click();
        await answer(available);
        chooseDefaults();
        check("retry restores a usable form", !field("run").disabled);
    """)


def test_run_payload_completion_and_explicit_persistence(assert_js):
    assert_js(
        modal_setup() + OPTIONS + """
        // Poll immediately while preserving asynchronous task ordering.
        const realTimeout = window.setTimeout;
        window.setTimeout = (callback, delay) => realTimeout(callback, delay === 3000 ? 0 : delay);
        field("start").value = "2026-10-14T10:00";
        field("duration").value = "2";
        open();
        await answer(available);
        chooseDefaults();
        field("soc-source").value = "13";
        change("soc-source");
        check("a selected reading disables manual SoC", field("soc").disabled);
        check("fresh jobs are selected by default", field("force").checked);
        submit();
        check("inputs lock during execution", field("inputs").disabled);
        const payload = JSON.parse(requests[1].options.body);
        eq("duration is elapsed time", payload.duration, "PT7200S");
        eq("browser-local time becomes UTC", payload.start, "2026-10-14T08:00:00.000Z");
        eq("new job flag is sent", payload["force-new-job-creation"], true);
        eq("price belongs to flex-context", payload["flex-context"], {"consumption-price": {sensor: 12}});
        eq("device overrides carry units, and the scheduler skips its own plan on the SoC sensor", payload["flex-model"], [
            {sensor: 7, "power-capacity": "10 kW", "soc-min": "0 kWh", "state-of-charge": {sensor: 13, "exclude-source-types": ["scheduler"]}}
        ]);
        await answer({job: "job-42"});
        await tick();
        check("save is not offered while execution is pending", field("save-group").classList.contains("d-none"));
        eq("poll uses returned job id", requests[2].url, "/api/v3_0/jobs/job-42");
        await answer({status: "STARTED", message: "Schedule is running"}, 202);
        await tick();
        check("execution progress is announced", notices.some(item => item[0].includes("Schedule is running")));
        await answer({status: "FINISHED"});
        const link = field("results").querySelector("a");
        eq("completed result links to the power sensor", new URL(link.href).pathname, "/sensors/7");
        eq("success link says See it here", link.textContent, "See it here");
        eq("result shows five hours before the schedule", new URL(link.href).searchParams.get("start_time"), "2026-10-14T03:00:00.000Z");
        eq("result shows five hours after the schedule", new URL(link.href).searchParams.get("end_time"), "2026-10-14T15:00:00.000Z");
        check("save is offered after success", !field("save-group").classList.contains("d-none"));
        eq("save button is short; the summary above it says where each choice goes", field("save").textContent, "Save as defaults");
        eq("save prompt asks once, then has one line per destination", [...field("save-summary").children].map(line => line.textContent), [
            "Save these choices as defaults for this asset?",
            "Flex-model: power capacity 10 kW, state-of-charge sensor #13, minimum state of charge 0 kWh",
            "Flex-context: consumption price sensor #12",
        ]);
        check("save prompt has no bullets", !field("save-summary").querySelector("ul, ol, li"));
        eq("success does not save automatically", requests.length, 4);
        field("save").click();
        eq("save reads current asset first", requests[4].url, "/api/v3_0/assets/3");
        await answer({flex_context: "{}", flex_model: "{}"});
        eq("save patches the asset through API", requests[5].url, "/api/v3_0/assets/3");
        const saved = JSON.parse(requests[5].options.body);
        eq("price is saved in flex-context", JSON.parse(saved.flex_context), {"consumption-price": {sensor: 12}});
        eq("device settings are saved in flex-model", JSON.parse(saved.flex_model),
            {"power-capacity": "10 kW", "soc-min": "0 kWh", "state-of-charge": {sensor: 13}});
        await answer({message: "Saved"});
        await answer({...available, consumption_price: {sensor: 12}, power_capacity: "10 kW"});
        check("saved defaults are acknowledged", notices.some(item => item[0].includes("Defaults saved")));
        check("save prompt is dismissed", field("save-group").classList.contains("d-none"));
    """,
        timezone="Europe/Amsterdam",
    )


def test_failed_job_does_not_offer_success_or_save(assert_js):
    assert_js(modal_setup() + OPTIONS + """
        open();
        await answer(available);
        chooseDefaults();
        field("soc").value = "30";
        field("soc-unit").value = "MWh";
        submit();
        eq("manual SoC preserves selected unit", JSON.parse(requests[1].options.body)["flex-model"][0]["soc-at-start"], "30 MWh");
        await answer({message: "Scheduling configuration is incomplete"}, 422);
        check("failure is visible", field("status").textContent.includes("configuration is incomplete"));
        check("failure restores inputs", !field("inputs").disabled);
        check("no success result is shown", field("results").classList.contains("d-none"));
        check("no defaults are offered for saving", field("save-group").classList.contains("d-none"));
    """)


def test_missing_soc_reading_prefills_a_changeable_assumption(assert_js):
    assert_js(modal_setup() + OPTIONS + """
        field("start").value = "2026-10-14T10:00";
        open();
        await answer({...available, soc_sensors: [], soc_max: 20});
        eq("half of known maximum is suggested", field("soc").value, "10");
        check("assumption is explained", field("soc-assumption").textContent.includes("Assumed 50%"));
        check("user can change assumption", !field("soc").disabled);
        field("soc").value = "8";
        field("soc").dispatchEvent(new Event("input"));
        field("price").value = "12";
        change("price");
        field("capacity").value = "10";
        change("capacity");
        submit();
        eq("changed assumption is sent as manual starting SoC", JSON.parse(requests[1].options.body)["flex-model"][0]["soc-at-start"], "8 kWh");
    """)


def test_stale_soc_reading_warns_and_is_sent_as_starting_value(assert_js):
    assert_js(
        modal_setup() + OPTIONS + """
        field("start").value = "2026-10-14T11:00";
        open();
        await answer({...available, soc_sensors: [{...available.soc_sensors[0], "sensor-usable": false}]});
        chooseDefaults();
        field("soc-source").value = "13";
        change("soc-source");
        const warning = field("soc-age-warning");
        check("a reading outside the scheduler window is identified", !warning.classList.contains("d-none"));
        check("warning includes the reading timestamp", warning.textContent.includes("2026-10-14T09:00:00+02:00"));
        check("reading shows the sensor timezone", field("soc-source").options[1].textContent.includes("Europe/Amsterdam"));
        submit();
        const model = JSON.parse(requests[1].options.body)["flex-model"][0];
        eq("the historical energy becomes the starting value", model["soc-at-start"], "4.5 kWh");
        eq("a historical reading does not ask the scheduler to look up that sensor", model["state-of-charge"], undefined);
    """,
        timezone="Europe/Amsterdam",
    )


def test_inherited_capacity_is_visible_and_can_be_overridden(assert_js):
    assert_js(modal_setup() + OPTIONS + """
        open();
        await answer({...available, consumption_price: 50,
            power_capacity: "17 kW", power_capacity_kw: 17,
            power_capacity_source: "inherited site-power-capacity"});
        eq("effective site limit is shown", field("capacity").value, "17");
        check("source is explained", field("capacity-source").textContent.includes("inherited site-power-capacity"));
        field("capacity").value = "5";
        change("capacity");
        field("soc").value = "5";
        field("soc").dispatchEvent(new Event("input"));
        submit();
        eq("device limit overrides site limit for run", JSON.parse(requests[1].options.body)["flex-model"][0]["power-capacity"], "5 kW");
        eq("minimum SoC is explicit", JSON.parse(requests[1].options.body)["flex-model"][0]["soc-min"], "0 kWh");
    """)


def test_missing_power_sensor_blocks_schedule_and_escapes_warnings(assert_js):
    assert_js(modal_setup() + OPTIONS + """
        open();
        await answer({...available, power_sensors: [], can_create_demo_prices: true, warnings: ["<img src=x onerror=alert(1)>"]});
        chooseDefaults();
        check("missing power sensor blocks run", field("run").disabled);
        check("asset is explicitly unsupported", field("warnings").textContent.includes("This asset has no power sensor, so it is not supported"));
        eq("add power sensor links to the asset's sensor form", field("warnings").querySelector("a").getAttribute("href"), "/assets/3/sensors/new");
        check("warnings are beside the action buttons", field("warnings").parentElement.classList.contains("modal-footer"));
        check("server-provided notes are text", field("warnings").querySelector("img") === null);
        submit();
        eq("no job is submitted", requests.length, 1);
    """)


def test_capacity_warning_tracks_temporary_value_and_recheck(assert_js):
    assert_js(modal_setup() + OPTIONS + """
        open();
        await answer({...available, consumption_price: 0, requires_soc: false});
        check("missing capacity is explained", !field("capacity-warning").classList.contains("d-none"));
        field("capacity").value = "5";
        field("capacity").dispatchEvent(new Event("input"));
        check("entered capacity clears the warning", field("capacity-warning").classList.contains("d-none"));
        check("warning box closes when capacity was the only warning", field("warnings").classList.contains("d-none"));
        field("retry").click();
        await answer({...available, consumption_price: 0, requires_soc: false});
        check("rechecking preserves the cleared warning", field("capacity-warning").classList.contains("d-none"));
        field("capacity").value = "";
        field("capacity").dispatchEvent(new Event("input"));
        check("clearing capacity restores the warning", !field("capacity-warning").classList.contains("d-none"));
    """)


def test_multiple_power_sensors_and_uncovered_configured_price_block_run(assert_js):
    assert_js(modal_setup() + OPTIONS + """
        open();
        await answer({...available, power_sensors: [available.power_sensors[0],
            {id: 8, name: "Other power", unit: "kW", url: "/sensors/8"}]});
        chooseDefaults();
        check("multiple power sensors block the action", field("run").disabled);
        check("power field explains the multiplicity", field("power").textContent.includes("More than one") && field("power").textContent.includes("see info below"));
        eq("power field links each sensor ID", [...field("power").querySelectorAll("a")].map(link => link.textContent), ["7", "8"]);
        check("warning says the asset is unsupported", field("warnings").textContent.includes("This asset has multiple power sensors, so it is not supported"));
        check("warning mentions upcoming support", field("warnings").textContent.includes("coming soon"));
        change("duration");
        await answer({...available, consumption_price: {sensor: 12}, price_available: false});
        field("capacity").value = "10";
        change("capacity");
        field("price").value = "";
        change("price");
        check("missing configured price coverage blocks the action", field("run").disabled);
        check("missing known prices are explained", field("warnings").textContent.includes("no usable prices"));
        field("price").value = "12";
        change("price");
        check("a temporary price choice unblocks the run", !field("run").disabled);
    """)


def test_partial_configured_prices_warn_and_offer_demo_for_window(assert_js):
    assert_js(
        modal_setup() + OPTIONS + """
        field("start").value = "2026-10-14T00:00";
        const configured = {...available, consumption_price: {sensor: 12},
            consumption_price_sensor: available.price_sensors[0], price_available: true,
            price_sensors: [], can_create_demo_prices: true};
        open();
        await answer(configured);
        check("fully covered prices hide the override", field("price-group").classList.contains("d-none"));
        field("duration").value = "48";
        change("duration");
        await answer({...configured, price_ends_at: "2026-10-15T00:00:00Z"});
        field("capacity").value = "10";
        change("capacity");
        field("soc").value = "5";
        field("soc").dispatchEvent(new Event("input"));
        check("run can proceed with a known partial price", !field("run").disabled);
        eq("the configured price remains selected", field("price").value, "");
        check("the price override is optional", field("price-label").textContent.includes("optional"));
        check("the demo form stays closed", field("demo-price-group").classList.contains("d-none"));
        check("fill-forward warning gives the last price time", field("configured-price-warning").textContent.includes("2026-10-15T00:00:00Z"));
        check("fill-forward warning explains the assumption", field("configured-price-warning").textContent.includes("uses the last known price through the end"));
        check("demo creation remains an option", [...field("price").options].some(option => option.value === "__create_demo__"));
        field("shorten-to-prices").click();
        eq("the action shortens the duration to the price cutoff", field("duration").value, "24");
        eq("the shorter period is rechecked", new URL(requests[2].url).searchParams.get("end-time"), "2026-10-15T00:00:00.000Z");
        await answer(configured);
        check("the warning clears once the period is covered", field("configured-price-warning").classList.contains("d-none"));
        field("duration").value = "48";
        change("duration");
        const alternate = {id: 15, name: "Alternative", unit: "EUR/MWh", url: "/sensors/15", price_ends_at: "2026-10-14T12:00:00Z"};
        await answer({...configured, price_ends_at: "2026-10-15T00:00:00Z", price_sensors: [alternate]});
        field("price").value = "15";
        change("price");
        field("shorten-to-prices").click();
        eq("an override uses its own price cutoff", field("duration").value, "12");
        eq("the selected price is rechecked", new URL(requests[4].url).searchParams.get("price-sensor"), "15");
        await answer({...configured, price_sensors: [{...alternate, price_ends_at: null}]});
        eq("the override stays selected once the period is covered", field("price").value, "15");
    """,
        timezone="UTC",
    )


def test_existing_defaults_are_preserved_and_period_edits_require_lookup(assert_js):
    assert_js(modal_setup() + OPTIONS + """
        open();
        const configured = {...available, consumption_price: 0, power_capacity: "20 kW", power_capacity_kw: 20, soc_min: "0 kWh", requires_soc: false};
        await answer(configured);
        check("configured zero price is valid", !field("run").disabled);
        eq("fixed price is displayed", field("configured-price").textContent, "0");
        check("price override is hidden", field("price-group").classList.contains("d-none"));
        check("capacity remains visible", !field("capacity-group").classList.contains("d-none"));
        field("duration").value = "48";
        field("duration").dispatchEvent(new Event("input"));
        check("editing the period invalidates previous lookup", field("run").disabled);
        change("duration");
        await answer(configured);
        submit();
        const payload = JSON.parse(requests[2].options.body);
        eq("configured price is inherited", payload["flex-context"], undefined);
        eq("configured device defaults are inherited", payload["flex-model"], [{sensor: 7}]);
        eq("a new job is the default", payload["force-new-job-creation"], true);
        await answer({message: "Validation failed"}, 422);
    """)


def test_configured_price_sensor_is_linked(assert_js):
    assert_js(modal_setup() + OPTIONS + """
        open();
        await answer({...available, consumption_price: {sensor: 12},
            consumption_price_sensor: {id: 12, name: "Inherited day-ahead", unit: "EUR/MWh", url: "/sensors/12"},
            power_capacity: "20 kW"});
        check("configured price replaces the selector", field("price-group").classList.contains("d-none"));
        check("configured price is visible", !field("configured-price-group").classList.contains("d-none"));
        eq("configured price links to its sensor", field("configured-price").querySelector("a").getAttribute("href"), "/sensors/12");
        eq("configured sensor name is shown", field("configured-price").querySelector("a").textContent, "Inherited day-ahead");
        check("configured price sensor ID is visible", field("configured-price").textContent.includes("ID: 12"));
    """)


def test_soc_selector_is_hidden_without_existing_readings(assert_js):
    assert_js(modal_setup() + OPTIONS + """
        open();
        await answer({...available, soc_sensors: []});
        check("no empty SoC chooser is shown", field("soc-source").classList.contains("d-none"));
        eq("manual value is still offered", field("soc").placeholder, "Enter value");
    """)


def test_storage_requires_a_starting_soc_but_non_storage_does_not(assert_js):
    assert_js(modal_setup() + OPTIONS + """
        open();
        await answer({...available, consumption_price: 0, power_capacity: "10 kW", power_capacity_kw: 10});
        check("storage without SoC cannot run", field("run").disabled);
        check("missing SoC is explained", field("warnings").textContent.includes("starting state of charge"));
        check("SoC warning is visible while missing", !field("soc-warning").classList.contains("d-none"));
        field("soc").value = "0";
        field("soc").dispatchEvent(new Event("input"));
        check("zero SoC is valid", !field("run").disabled);
        check("custom SoC hides its warning", field("soc-warning").classList.contains("d-none"));
        check("warning box is hidden when it has no other notes", field("warnings").classList.contains("d-none"));
        field("retry").click();
        await answer({...available, consumption_price: 0, power_capacity: "10 kW", power_capacity_kw: 10});
        check("rechecking keeps the custom SoC warning hidden", field("soc-warning").classList.contains("d-none") && field("warnings").classList.contains("d-none"));
        field("soc").value = "-1";
        field("soc").dispatchEvent(new Event("input"));
        check("negative SoC is invalid", field("run").disabled);
        check("invalid SoC restores its warning", !field("soc-warning").classList.contains("d-none"));
        field("soc").value = "";
        field("soc-source").value = "13";
        change("soc-source");
        check("choosing a reading provides SoC", !field("run").disabled);
        check("chosen reading hides its warning", field("soc-warning").classList.contains("d-none"));
        field("retry").click();
        await answer({...available, consumption_price: 0, power_capacity: "10 kW", power_capacity_kw: 10});
        eq("rechecking keeps the chosen reading", field("soc-source").value, "13");
        check("rechecking keeps its warning hidden", field("soc-warning").classList.contains("d-none"));
        field("soc-source").value = "";
        change("soc-source");
        change("duration");
        await answer({...available, consumption_price: 0, power_capacity: "10 kW", power_capacity_kw: 10, requires_soc: false, is_storage: false});
        check("non-storage asset can run without SoC", !field("run").disabled);
    """)


def test_a_single_choice_is_offered_for_saving_in_one_sentence(assert_js):
    assert_js(modal_setup() + OPTIONS + """
        const realTimeout = window.setTimeout;
        window.setTimeout = (callback, delay) => realTimeout(callback, delay === 3000 ? 0 : delay);
        open();
        await answer({...available, consumption_price: 0, power_capacity: "20 kW", power_capacity_kw: 20, soc_min: "0 kWh"});
        field("soc-source").value = "13";
        change("soc-source");
        submit();
        check("the run is ready with only the SoC reading chosen", requests.length === 2);
        await answer({job: "job-43"});
        await tick();
        await answer({status: "FINISHED"});
        check("save is offered after success", !field("save-group").classList.contains("d-none"));
        eq("one choice is one sentence, naming where it goes", [...field("save-summary").children].map(line => line.textContent), [
            "Save state-of-charge sensor #13 to this asset’s flex-model?",
        ]);
    """)


# A stand-in for Bootstrap's `.btn` rule, which the page loads from a CDN:
# it sizes every button through these custom properties.
BOOTSTRAP_BTN = """
    .btn {
        --bs-btn-padding-x: 0.75rem; --bs-btn-padding-y: 0.375rem; --bs-btn-font-size: 1rem;
        --bs-btn-line-height: 1.5; --bs-btn-border-width: 1px; --bs-btn-border-color: transparent;
        display: inline-block; padding: var(--bs-btn-padding-y) var(--bs-btn-padding-x);
        font-size: var(--bs-btn-font-size); line-height: var(--bs-btn-line-height);
        border: var(--bs-btn-border-width) solid var(--bs-btn-border-color);
    }
"""


def test_footer_buttons_look_alike(assert_js):
    """The site-wide `button[type="submit"]` rule must not make "Run schedule" bigger than "Close"."""
    css = (
        Path(__file__).resolve().parents[2] / "static/css/flexmeasures.css"
    ).read_text()
    assert_js(
        f"""
        const style = document.createElement("style");
        style.textContent = {json.dumps(BOOTSTRAP_BTN + css)};
        document.head.append(style);
        """
        + modal_setup()
        + """
        root.style.display = "block";
        const close = root.querySelector('.modal-footer [data-bs-dismiss="modal"]');
        const run = field("run");
        for (const property of ["font-size", "font-family", "font-weight", "line-height", "padding-top", "padding-right",
                                "padding-bottom", "padding-left", "border-top-width", "border-radius"]) {
            eq(`Run schedule has the same ${property} as Close`,
               getComputedStyle(run).getPropertyValue(property), getComputedStyle(close).getPropertyValue(property));
        }
        eq("Run schedule is as tall as Close", run.getBoundingClientRect().height, close.getBoundingClientRect().height);
        eq("Run schedule lines up with Close", run.getBoundingClientRect().top, close.getBoundingClientRect().top);
        """
    )
