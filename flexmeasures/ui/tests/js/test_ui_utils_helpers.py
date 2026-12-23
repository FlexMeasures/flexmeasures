"""Tests for the helpers in flexmeasures/ui/static/js/ui-utils.js that need no page around them."""

from datetime import timedelta
import json

import pytest

from flexmeasures.data.schemas.times import DurationField, DurationValidationError

CAPTURE_TOASTS = """
const toasts = [];
window.showToast = (message, type) => toasts.push({message, type});
"""


def test_retry_after_error_shows_local_retry_time(assert_js):
    assert_js("""
        import { errorWithRetryAfter } from "/js/ui-utils.js";
        const now = Date.now;
        Date.now = () => Date.UTC(2026, 9, 20, 12, 0);
        const expected = new Date(Date.UTC(2026, 9, 20, 12, 5)).toLocaleString();
        eq("delta seconds", errorWithRetryAfter("Rate limited.", "300"),
           `Rate limited. Try again at ${expected}.`);
        eq("HTTP date", errorWithRetryAfter("Rate limited.", "Tue, 20 Oct 2026 12:05:00 GMT"),
           `Rate limited. Try again at ${expected}.`);
        eq("missing header", errorWithRetryAfter("Rate limited.", null), "Rate limited.");
        eq("invalid header", errorWithRetryAfter("Rate limited.", "unknown"), "Rate limited.");
        Date.now = now;
        """)


def test_move_array_item(assert_js):
    assert_js("""
        import { moveArrayItem } from "/js/ui-utils.js";
        const items = ["a", "b", "c"];
        eq("moving up swaps with the item before", moveArrayItem(items, 1, "up"), ["b", "a", "c"]);
        eq("moving down swaps with the item after", moveArrayItem(items, 1, "down"), ["a", "c", "b"]);
        eq("the first item cannot move up", moveArrayItem(items, 0, "up"), items);
        eq("the last item cannot move down", moveArrayItem(items, 2, "down"), items);
        eq("the original is untouched", items, ["a", "b", "c"]);
        check("a new array is returned", moveArrayItem(items, 0, "up") !== items);
        """)


def test_flatten_error_payload(assert_js):
    assert_js("""
        import { flattenErrorPayload } from "/js/ui-utils.js";
        eq("a plain message stays as it is", flattenErrorPayload("Not found"), ["Not found"]);
        eq("nothing gives nothing", flattenErrorPayload(null), []);
        eq("nested fields are named by their path",
           flattenErrorPayload({flex_context: {"site-power-capacity": ["Not a valid quantity."]}}),
           ["\\n <b>flex_context.site-power-capacity</b>: Not a valid quantity."]);
        eq("each message in a list is kept",
           flattenErrorPayload({name: ["Too short.", "Not unique."]}).length, 2);
        """)


def test_extract_api_error_message(assert_js):
    """Marshmallow errors arrive under message.json, other errors under message or error."""
    assert_js("""
        import { extractApiErrorMessage } from "/js/ui-utils.js";
        eq("validation errors are preferred",
           extractApiErrorMessage({message: {json: {name: ["Missing data for required field."]}}, status: 422}),
           "<b>name</b>: Missing data for required field.");
        eq("then a message", extractApiErrorMessage({message: "Asset not found", status: 404}), "Asset not found");
        eq("then an error", extractApiErrorMessage({error: "Forbidden"}), "Forbidden");
        eq("several messages are joined",
           extractApiErrorMessage({message: {json: {a: ["x"], b: ["y"]}}}), "<b>a</b>: x; <b>b</b>: y");
        eq("without a body, the fallback is used", extractApiErrorMessage(null, "Bad Gateway"), "Bad Gateway");
        eq("without either, something is still said", extractApiErrorMessage(undefined), "Unknown error");
        eq("an empty body falls back too", extractApiErrorMessage({}, "Bad Request"), "Bad Request");
        """)


def test_reactive_state(assert_js):
    assert_js("""
        import { createReactiveState } from "/js/ui-utils.js";
        const rendered = [];
        const [get, set] = createReactiveState(1, (value) => rendered.push(value));
        eq("the initial value is rendered right away", rendered, [1]);
        set(2);
        eq("setting a value renders it", [get(), rendered], [2, [1, 2]]);
        set((previous) => previous * 10);
        eq("a function is applied to the current value", get(), 20);
        const [getQuiet, setQuiet] = createReactiveState("a");
        setQuiet("b");
        eq("a render function is optional", getQuiet(), "b");
        """)


def test_api_error_text(assert_js):
    """Unlike extractApiErrorMessage, this gives no markup, so that it can be escaped as a whole."""
    assert_js("""
        import { apiErrorText } from "/js/ui-utils.js";
        eq("a refused field is named, without markup",
           apiErrorText({message: {json: {event_resolution: ["FlexMeasures only support multiples of 1 minute."]}}}),
           "event_resolution: FlexMeasures only support multiples of 1 minute.");
        eq("several fields fit on one line",
           apiErrorText({message: {json: {name: ["Too long."], unit: ["Unknown."]}}}), "name: Too long.; unit: Unknown.");
        eq("a message about the whole request stays as it is", apiErrorText({message: "Not allowed."}), "Not allowed.");
        eq("without a JSON answer, the fallback is used", apiErrorText(null, "Bad Gateway"), "Bad Gateway");
        """)


FIXED_DURATIONS = [
    "PT0M",
    "PT15M",
    "PT24H",
    "PT36H",
    "PT1.5H",
    "PT1,5H",
    "PT1H30M",
    "PT60S",
    "P1D",
    "P7D",
    "P1W",
    "P1W2D",
    "P1DT12H",
]
OTHER_TEXTS = [
    "P1M",
    "P1Y",
    "P1Y2M",
    "-PT1H",
    "-P1D",
    "P",
    "PT",
    "P1DT",
    "P0001-00-00T00:00:00",
    "pt15m",
    "15",
    "1 day",
    "",
]


def test_is_fixed_duration(assert_js):
    """The New sensor form lets fixed durations through to the API, and refuses the rest itself."""
    assert_js(f"""
        import {{ isFixedDuration }} from "/js/ui-utils.js";
        for (const text of {json.dumps(FIXED_DURATIONS)}) eq(`${{text}} is a fixed duration`, isFixedDuration(text), true);
        for (const text of {json.dumps(OTHER_TEXTS)}) eq(`"${{text}}" is not`, isFixedDuration(text), false);
        eq("seconds are left to the API to refuse", isFixedDuration("PT30S"), true);
        """)


@pytest.mark.parametrize("text", FIXED_DURATIONS)
def test_api_accepts_the_fixed_durations(text):
    """What the form lets through has a fixed, non-negative length for the API, too."""
    duration = DurationField().deserialize(text)
    assert isinstance(duration, timedelta)
    assert duration >= timedelta(0)


def test_api_refuses_seconds():
    with pytest.raises(DurationValidationError, match="multiples of 1 minute"):
        DurationField().deserialize("PT30S")


def test_convert_html_to_element(assert_js):
    assert_js("""
        import { convertHtmlToElement } from "/js/ui-utils.js";
        const element = convertHtmlToElement("  <div class='card'><b>hi</b></div>  ");
        eq("surrounding whitespace does not become the element", element.tagName, "DIV");
        eq("the markup is kept", element.querySelector("b").textContent, "hi");
        """)


def test_python_repr_to_json(assert_js):
    """Jinja renders a dict as its Python representation, which the page has to read back."""
    assert_js("""
        import { pythonReprToJSON } from "/js/ui-utils.js";
        const read = (repr) => JSON.parse(pythonReprToJSON(repr));
        eq("the constants are translated",
           read("{'a': None, 'b': True, 'c': False, 'd': 1.5}"), {a: null, b: true, c: false, d: 1.5});
        eq("constants inside strings are left alone",
           read("{'note': 'None of this is True'}"), {note: "None of this is True"});
        eq("an apostrophe survives, as Python writes it", read(`{'name': "Bob's contract"}`), {name: "Bob's contract"});
        eq("both kinds of quote survive", read(`{'name': 'Bob\\\\'s "big" contract'}`), {name: `Bob's "big" contract`});
        eq("escapes are read", read("{'a': 'line\\\\nbreak', 'b': '\\\\\\\\', 'c': 'caf\\\\xe9'}"), {a: "line\\nbreak", b: "\\\\", c: "café"});
        eq("nesting is kept", read("{'commitments': [{'name': 'x', 'baseline': {'sensor': 3}}]}"),
           {commitments: [{name: "x", baseline: {sensor: 3}}]});
        """)


def test_process_resource_raw_json(assert_js):
    assert_js("""
        import { processResourceRawJSON } from "/js/ui-utils.js";
        const schema = {"soc-min": null, "soc-max": null};
        const [values, extra] = processResourceRawJSON(schema, "{'soc-min': '10 kWh', 'foo': 'bar'}", true);
        eq("the stored values are returned", values, {"soc-min": "10 kWh", foo: "bar"});
        eq("fields the schema does not know are reported", extra, {foo: "bar"});
        eq("the schema takes the stored values", schema, {"soc-min": "10 kWh", "soc-max": null, foo: "bar"});

        const [fromObject] = processResourceRawJSON({}, {"site-power-capacity": "1 MW"}, true);
        eq("stored values may also be passed as an object", fromObject, {"site-power-capacity": "1 MW"});

        const [quoted] = processResourceRawJSON({}, `{'commitments': [{'name': "Bob's"}], 'note': 'Nonetheless'}`, true);
        eq("values are not mangled", quoted, {commitments: [{name: "Bob's"}], note: "Nonetheless"});
        """)


def test_resources_are_fetched_once_and_then_cached(assert_js):
    assert_js("""
        import { getAsset, getSensor, getAccount } from "/js/ui-utils.js";
        localStorage.clear();
        const requests = [];
        window.fetch = async (url) => { requests.push(url); return {ok: true, json: async () => ({id: requests.length, url})}; };

        const first = await getSensor(5);
        const again = await getSensor(5);
        eq("a sensor is fetched from the API", requests.length, 1);
        check("at its endpoint", requests[0].endsWith("/api/v3_0/sensors/5"), requests[0]);
        eq("and then answered from the cache", again, first);

        await getAccount(2);
        await getAccount(2);
        eq("so is an account", requests.length, 2);

        await getAsset(3);
        await getAsset(3);
        eq("and an asset", requests.length, 3);
        await getAsset(3, false);
        eq("unless the cache is explicitly bypassed", requests.length, 4);
        localStorage.clear();
        """)


def test_poll_job_status_until_finished(assert_js):
    assert_js(CAPTURE_TOASTS + """
        import { pollJobStatus } from "/js/ui-utils.js";
        const answers = [{status: "queued"}, {status: "STARTED", message: "Ingesting"}, {status: "finished"}];
        const requests = [];
        window.fetch = async (url) => {
            requests.push(url);
            return {ok: true, json: async () => answers[Math.min(requests.length - 1, answers.length - 1)]};
        };
        const done = new Promise((resolve) => pollJobStatus("a b", {intervalMs: 5, onFinished: resolve}));
        const finished = await done;
        eq("the job's own endpoint is polled, with its id encoded",
           requests[0].endsWith("/api/v3_0/jobs/a%20b"), true);
        eq("polling stops when the job is done", finished.status, "finished");
        eq("the viewer is kept informed", toasts.map((t) => t.message), ["Processing…", "Ingesting", "Job completed successfully."]);
        const polled = requests.length;
        await new Promise((resolve) => setTimeout(resolve, 30));
        eq("and nothing is polled afterwards", requests.length, polled);
        """)


def test_poll_job_status_reports_failure(assert_js):
    assert_js(CAPTURE_TOASTS + """
        import { pollJobStatus } from "/js/ui-utils.js";
        window.fetch = async () => ({ok: true, json: async () => ({status: "FAILED", message: "Bad data in row 3"})});
        const failed = await new Promise((resolve) => pollJobStatus("x", {intervalMs: 5, onFailed: resolve}));
        eq("the failure is passed on", failed.message, "Bad data in row 3");
        eq("and shown", toasts.at(-1), {message: "Bad data in row 3", type: "error"});

        // The job status endpoint answers a failed job with 422, and the job's status in the body
        window.fetch = async () => ({ok: false, status: 422, statusText: "UNPROCESSABLE ENTITY", json: async () => ({status: "FAILED", message: "Bad data in row 4"})});
        const failedWith422 = await new Promise((resolve) => pollJobStatus("x", {intervalMs: 5, onFailed: resolve}));
        eq("a failure answered with 422 is passed on", failedWith422 && failedWith422.message, "Bad data in row 4");
        eq("and shown too", toasts.at(-1), {message: "Bad data in row 4", type: "error"});

        // A job that is gone is answered with 404 and a status that is not a job's, which must end the polling rather than keep it going
        window.fetch = async () => ({ok: false, status: 404, statusText: "NOT FOUND", json: async () => ({status: "ERROR", message: "Job x not found."})});
        const gone = await Promise.race([
            new Promise((resolve) => pollJobStatus("x", {intervalMs: 5, onFailed: resolve})),
            new Promise((resolve) => setTimeout(() => resolve("still polling"), 200)),
        ]);
        eq("a job that is gone counts as a failure without a job", gone, null);
        check("and says why", toasts.at(-1).message.includes("HTTP 404") && toasts.at(-1).message.includes("Job x not found."), toasts.at(-1).message);

        window.fetch = async () => ({ok: false, status: 502, statusText: "Bad Gateway"});
        const unreachable = await new Promise((resolve) => pollJobStatus("x", {intervalMs: 5, onFailed: resolve}));
        eq("an unreachable endpoint counts as a failure without a job", unreachable, null);
        check("and says so", toasts.at(-1).message.includes("HTTP 502"), toasts.at(-1).message);
        """)


def test_poll_job_status_reports_once_when_answers_are_slow(assert_js):
    assert_js(CAPTURE_TOASTS + """
        import { pollJobStatus } from "/js/ui-utils.js";
        let requests = 0;
        // Each answer takes longer than the polling interval
        window.fetch = async () => {
            requests++;
            await new Promise((resolve) => setTimeout(resolve, 40));
            return {ok: true, json: async () => ({status: "FINISHED"})};
        };
        let finishedCalls = 0;
        pollJobStatus("x", {intervalMs: 5, onFinished: () => finishedCalls++});
        await new Promise((resolve) => setTimeout(resolve, 150));
        eq("a slow endpoint is asked once at a time", requests, 1);
        eq("so the job's end is reported once", finishedCalls, 1);
        eq("and shown once", toasts.filter((t) => t.type === "success").length, 1);
        """)


def test_poll_job_status_can_be_stopped(assert_js):
    assert_js(CAPTURE_TOASTS + """
        import { pollJobStatus } from "/js/ui-utils.js";
        let polls = 0;
        window.fetch = async () => { polls++; return {ok: true, json: async () => ({status: "QUEUED"})}; };
        const controller = new AbortController();
        const stop = pollJobStatus("x", {intervalMs: 5, signal: controller.signal});
        await new Promise((resolve) => setTimeout(resolve, 30));
        controller.abort();
        const atAbort = polls;
        await new Promise((resolve) => setTimeout(resolve, 30));
        eq("aborting the signal stops polling", polls, atAbort);
        check("after having polled more than once", atAbort > 1, String(atAbort));
        eq("a stop function is returned too", typeof stop, "function");
        """)


def test_escape_html(assert_js):
    assert_js("""
        import { escapeHtml, unitHtml } from "/js/ui-utils.js";
        eq("markup becomes text", escapeHtml(`<img src=x onerror="alert('hi')"> & more`),
           "&lt;img src=x onerror=&quot;alert(&#39;hi&#39;)&quot;&gt; &amp; more");
        eq("nothing becomes the empty string", [escapeHtml(null), escapeHtml(undefined)], ["", ""]);
        eq("numbers are written as they are", escapeHtml(4.5), "4.5");

        const holder = document.createElement("div");
        holder.innerHTML = `<b title="${escapeHtml('" onmouseover="x')}">${escapeHtml("<i>name</i>")}</b>`;
        eq("an escaped value stays inside its attribute", holder.firstChild.getAttributeNames(), ["title"]);
        eq("and inside its element", holder.firstChild.children.length, 0);

        eq("a unit is escaped", unitHtml("<b>kW</b>"), "&lt;b&gt;kW&lt;/b&gt;");
        check("an empty unit is explained", unitHtml("").includes(">dimensionless</span>"), unitHtml(""));
        """)


def test_process_resource_raw_json_reads_json_too(assert_js):
    """The API sends a flex-context or flex-model as a JSON string, which the asset graph page passes on."""
    assert_js("""
        import { processResourceRawJSON } from "/js/ui-utils.js";
        const [values] = processResourceRawJSON({}, JSON.stringify({"prefer-charging-sooner": true, "soc-min": null, name: "Bob's"}), true);
        eq("JSON is read as it is", values, {"prefer-charging-sooner": true, "soc-min": null, name: "Bob's"});
        """)


def test_rendered_sensors_show_names_as_text(assert_js):
    assert_js("""
        import { renderSensor } from "/js/ui-utils.js";
        localStorage.clear();
        const hostile = "<img src=x onerror=window.__ran=1>";
        window.fetch = async (url) => ({ok: true, json: async () =>
            url.includes("/sensors/") ? {id: 1, name: hostile, unit: "", generic_asset_id: 2}
            : url.includes("/assets/") ? {id: 2, name: hostile, account_id: 3}
            : {id: 3, name: hostile}});
        const holder = document.createElement("div");
        holder.innerHTML = await renderSensor(1);
        eq("no element is made from a name", holder.querySelectorAll("img").length, 0);
        check("the names are shown as they were typed", holder.textContent.includes(hostile), holder.textContent);
        check("a dimensionless sensor says so", holder.textContent.includes("dimensionless"), holder.textContent);
        localStorage.clear();
        """)


STUB_CHECKBOX = CAPTURE_TOASTS + """
import { setDefaultAssetView } from "/js/ui-utils.js";

function stubFetch(response) {
    const calls = [];
    window.fetch = (url, options) => {
        calls.push({url, options});
        return Promise.resolve(response);
    };
    return calls;
}

const checkbox = document.createElement("input");
checkbox.type = "checkbox";
"""


def test_a_stored_default_view_leaves_the_checkbox_alone(assert_js):
    assert_js(STUB_CHECKBOX + """
        const calls = stubFetch(new Response("{}", {status: 200, headers: {"content-type": "application/json"}}));
        checkbox.checked = true;
        await setDefaultAssetView(checkbox, "Automations");

        eq("the view the user is on is what gets sent", JSON.parse(calls[0].options.body)["default-asset-view"], "Automations");
        check("the checkbox keeps the tick the click gave it", checkbox.checked === true);
        eq("nothing is reported to the user", toasts.length, 0);
        """)


def test_a_refused_default_view_is_reported_and_unticked(assert_js):
    assert_js(STUB_CHECKBOX + """
        // The shape webargs actually returns for a value the schema refuses.
        stubFetch(new Response(
            JSON.stringify({message: {json: {"default-asset-view": ["Must be one of: Context, Graphs."]}}}),
            {status: 422, statusText: "UNPROCESSABLE ENTITY", headers: {"content-type": "application/json"}},
        ));
        checkbox.checked = true;
        await setDefaultAssetView(checkbox, "Nonsense");

        check("the checkbox goes back to what the server still has", checkbox.checked === false);
        eq("the refusal is reported once", toasts.length, 1);
        eq("the toast is an error", toasts[0].type, "error");
        check(
            "the server's own reason reaches the user",
            toasts[0].message.includes("Must be one of: Context, Graphs."),
            toasts[0].message,
        );

        // This module must report a retry time even when flexmeasures.js was not loaded.
        toasts.length = 0;
        stubFetch(new Response(JSON.stringify({message: "Rate limited."}), {
            status: 429, headers: {"content-type": "application/json", "Retry-After": "300"},
        }));
        checkbox.checked = true;
        await setDefaultAssetView(checkbox, "Context");
        check("rate-limit reason and retry time reach the user",
              toasts.length === 1 && toasts[0].message.includes("Rate limited.")
              && toasts[0].message.includes("Try again at"), toasts);
        """)


def test_a_network_failure_is_reported_too(assert_js):
    assert_js(STUB_CHECKBOX + """
        window.fetch = () => Promise.reject(new Error("Failed to fetch"));
        checkbox.checked = false;
        await setDefaultAssetView(checkbox, "Context");

        check("the checkbox goes back to ticked", checkbox.checked === true);
        eq("the failure is reported", toasts.length, 1);
        eq("the toast is an error", toasts[0].type, "error");
        """)


def test_a_resource_which_is_gone_is_not_handed_out_or_remembered(assert_js):
    """A sensor a config still refers to can be gone, and a lookup of it says so rather than raising."""
    assert_js("""
        import { getSensor, getAsset } from "/js/ui-utils.js";
        localStorage.clear();
        let answer = {ok: false, status: 404, json: async () => ({message: "Sensor not found"})};
        const requests = [];
        window.fetch = async (url) => { requests.push(url); return answer; };

        eq("a sensor which is gone is answered with null", await getSensor(404), null);
        eq("and so is its asset", await getAsset(404), null);
        eq("nothing about it is remembered", localStorage.getItem("sensor_404"), null);

        eq("so a later lookup asks again", requests.length, 2);
        answer = {ok: true, json: async () => ({id: 404, name: "Back", unit: "MW"})};
        eq("and sees the sensor once it is there", (await getSensor(404))["name"], "Back");
        eq("which is asked for once", requests.length, 3);
        await getSensor(404);
        eq("and then remembered", requests.length, 3);

        window.fetch = async () => { throw new Error("Failed to fetch"); };
        eq("an API we cannot reach is as good as a resource which is gone", await getSensor(7), null);
        localStorage.clear();
        """)


def test_a_remembered_error_payload_is_not_taken_for_a_resource(assert_js):
    """Earlier versions remembered whatever the API answered, including the error body for a deleted sensor."""
    assert_js("""
        import { getSensor } from "/js/ui-utils.js";
        localStorage.clear();
        localStorage.setItem("sensor_404", JSON.stringify({message: "Sensor not found"}));
        let asked = 0;
        window.fetch = async () => { asked += 1; return {ok: true, json: async () => ({id: 404, name: "Still here"})}; };

        eq("such a payload is not handed out as a sensor", (await getSensor(404))["name"], "Still here");
        eq("the API is asked instead", asked, 1);
        localStorage.clear();
        """)


def test_an_asset_which_is_gone_has_no_account_to_name(assert_js):
    """Every place that names a sensor names its asset's account, for an asset which may not be there."""
    assert_js("""
        import { getAccountOfAsset } from "/js/ui-utils.js";
        localStorage.clear();
        let asked = 0;
        window.fetch = async () => { asked += 1; return {ok: true, json: async () => ({id: 3, name: "Acme"})}; };

        eq("an asset which is gone names no account", await getAccountOfAsset(null), null);
        eq("and is not asked about", asked, 0);
        eq("an asset that is there names its own", (await getAccountOfAsset({id: 2, account_id: 3}))["name"], "Acme");
        eq("a public asset names none", await getAccountOfAsset({id: 4, account_id: null}), null);
        eq("without asking the API about it", asked, 1);
        localStorage.clear();
        """)


def test_a_rendered_sensor_which_is_gone_names_the_reference(assert_js):
    """The flex-config dialogues render sensor references, and one of those can be dangling."""
    assert_js("""
        import { renderSensor, missingSensorLabel } from "/js/ui-utils.js";
        localStorage.clear();
        window.fetch = async () => ({ok: false, status: 404, json: async () => ({message: "Sensor not found"})});

        const holder = document.createElement("div");
        holder.innerHTML = await renderSensor(536);
        check("the reference is named", holder.textContent.includes("536"), holder.textContent);
        check("and said to be gone", holder.textContent.includes(missingSensorLabel(536, true)), holder.textContent);

        window.fetch = async () => ({ok: false, status: 500, json: async () => ({message: "Internal error"})});
        holder.innerHTML = await renderSensor(537);
        check("a sensor the API failed on is said to be unloaded", holder.textContent.includes(missingSensorLabel(537, false)), holder.textContent);
        check("rather than deleted", !holder.textContent.includes("deleted"), holder.textContent);
        localStorage.clear();
        """)


def test_a_lookup_tells_a_resource_which_is_gone_apart_from_one_it_could_not_load(
    assert_js,
):
    """Only a 404 means a resource is gone; a server error or network failure only means we could not tell."""
    assert_js("""
        import { lookUpSensor, lookUpAsset } from "/js/ui-utils.js";
        localStorage.clear();
        let answer;
        window.fetch = async () => {
            if (answer instanceof Error) { throw answer; }
            return answer;
        };

        answer = {ok: false, status: 404, json: async () => ({message: "No sensor found with ID 404."})};
        eq("a 404 says the sensor is gone", await lookUpSensor(404), {resource: null, gone: true});
        eq("and the asset", await lookUpAsset(404), {resource: null, gone: true});

        answer = {ok: false, status: 500, json: async () => ({message: "Internal error"})};
        eq("a server error does not", await lookUpSensor(500), {resource: null, gone: false});

        answer = {ok: false, status: 403, json: async () => ({message: "Not yours"})};
        eq("nor does a sensor we may not read", await lookUpSensor(403), {resource: null, gone: false});

        answer = new Error("Failed to fetch");
        eq("nor a network failure", await lookUpSensor(7), {resource: null, gone: false});

        // A remembered copy of a sensor deleted since stands in for it, until the API is asked again.
        localStorage.setItem("sensor_8", JSON.stringify({id: 8, name: "Old"}));
        answer = {ok: false, status: 404, json: async () => ({message: "No sensor found with ID 8."})};
        eq("a remembered copy answers from the cache", (await lookUpSensor(8)).resource["name"], "Old");
        eq("until the API is asked, and says the sensor is gone", await lookUpSensor(8, false), {resource: null, gone: true});
        eq("after which the copy is forgotten", localStorage.getItem("sensor_8"), null);

        // A failure which says nothing about the sensor keeps what we remember.
        localStorage.setItem("sensor_9", JSON.stringify({id: 9, name: "Kept"}));
        answer = {ok: false, status: 500, json: async () => ({message: "Internal error"})};
        await lookUpSensor(9, false);
        check("a server error forgets nothing", localStorage.getItem("sensor_9") !== null, "");
        localStorage.clear();
        """)


def test_a_rendered_sensor_survives_an_asset_which_is_gone(assert_js):
    """A sensor's asset is answered for separately, and that lookup can come back empty too."""
    assert_js("""
        import { renderSensor } from "/js/ui-utils.js";
        localStorage.clear();
        window.fetch = async (url) => url.includes("/sensors/")
            ? {ok: true, json: async () => ({id: 1, name: "Power", unit: "MW", generic_asset_id: 2})}
            : {ok: false, status: 404, json: async () => ({message: "not found"})};

        const holder = document.createElement("div");
        holder.innerHTML = await renderSensor(1);
        check("the sensor is still rendered", holder.textContent.includes("Power"), holder.textContent);
        check("with an unknown asset", holder.textContent.includes("unknown"), holder.textContent);
        localStorage.clear();
        """)


def test_only_sensors_which_are_gone_are_counted(assert_js):
    """A dialogue's banner counts the sensors the API says are gone, not the ones it failed to load."""
    assert_js("""
        import { countSensorsGone } from "/js/ui-utils.js";
        localStorage.clear();
        window.fetch = async (url) => {
            if (url.endsWith("/404") || url.endsWith("/405")) {
                return {ok: false, status: 404, json: async () => ({message: "not found"})};
            }
            if (url.endsWith("/500")) {
                return {ok: false, status: 500, json: async () => ({message: "Internal error"})};
            }
            return {ok: true, json: async () => ({id: 1, name: "Power", unit: "MW"})};
        };

        eq("sensors which are gone are counted", await countSensorsGone([404, 405]), 2);
        eq("ones that are there are not", await countSensorsGone([1, 404]), 1);
        eq("nor ones the API failed on", await countSensorsGone([500, 404]), 1);
        eq("no sensors, nothing to count", await countSensorsGone([]), 0);
        localStorage.clear();
        """)


def test_the_unavailable_references_warning(assert_js):
    """Each dialogue warns about its dangling references in the same words."""
    assert_js("""
        import { unavailableReferencesWarning } from "/js/ui-utils.js";

        eq("nothing to warn about, no warning", unavailableReferencesWarning(0), null);

        const one = unavailableReferencesWarning(1);
        eq("one reference is warned about in the singular", one.textContent,
           "1 saved reference is not available anymore, as the asset or sensor it points at has been deleted. You can remove or update it.");
        eq("as an alert", one.getAttribute("role"), "alert");

        const some = unavailableReferencesWarning(3, "sensor", "sensors");
        eq("several in the plural, naming what they point at", some.textContent,
           "3 saved references are not available anymore, as the sensors they point at have been deleted. You can remove or update them.");
        """)


def test_the_deleted_sensor_references_warning(assert_js):
    """A flex-config dialogue warns that it cannot save while fields lack their deleted sensor."""
    assert_js("""
        import { deletedSensorReferencesWarning } from "/js/ui-utils.js";

        eq("nothing to warn about, no warning", deletedSensorReferencesWarning(0), null);
        eq("one field is warned about in the singular", deletedSensorReferencesWarning(1).textContent,
           "1 field refers to a sensor that has been deleted. Changes can only be saved once it has a new sensor or a fixed value, or is removed.");
        eq("several in the plural", deletedSensorReferencesWarning(2).textContent,
           "2 fields refer to a sensor that has been deleted. Changes can only be saved once each of them has a new sensor or a fixed value, or is removed.");
        eq("as an alert", deletedSensorReferencesWarning(1).getAttribute("role"), "alert");
        """)


STUB_NOTIFICATIONS = CAPTURE_TOASTS + """
import { initNotificationSubscriptions } from "/js/ui-utils.js";

const modal = document.createElement("div");
modal.className = "modal";
const form = document.createElement("form");
form.className = "js-notifications-form";
form.dataset.userId = "7";
modal.appendChild(form);
document.body.appendChild(modal);

function addBox(value, checked, disabled) {
    const box = document.createElement("input");
    box.type = "checkbox";
    box.name = "account_id";
    box.value = value;
    box.checked = checked;
    box.disabled = disabled;
    form.appendChild(box);
    return box;
}

let modalHidden = false;
window.bootstrap = { Modal: { getOrCreateInstance: () => ({ hide: () => { modalHidden = true; } }) } };

function stubFetch(response) {
    const calls = [];
    window.fetch = (url, options) => {
        calls.push({url, options});
        return Promise.resolve(response);
    };
    return calls;
}

async function flush() {
    for (let i = 0; i < 10; i++) await new Promise((resolve) => setTimeout(resolve, 0));
}

initNotificationSubscriptions();
"""


def test_saving_subscriptions_sends_only_the_ticked_enabled_boxes(assert_js):
    assert_js(STUB_NOTIFICATIONS + """
        addBox("1", true, false);
        const stale = addBox("2", true, true); // ticked, but takes no effect, so not submitted
        const unticked = addBox("3", false, false);
        const calls = stubFetch(new Response(JSON.stringify([
            {"account": 1, "subscribed": true, "effective": true},
            {"account": 2, "subscribed": true, "effective": false},
            {"account": 3, "subscribed": true, "effective": true},
        ]), {status: 200, headers: {"content-type": "application/json"}}));
        form.dispatchEvent(new Event("submit", {cancelable: true}));
        await flush();

        eq("one call is made", calls.length, 1);
        check("the call goes to the user's notifications endpoint", calls[0].url.endsWith("/api/ui/users/7/notifications"), calls[0].url);
        eq("as a PATCH", calls[0].options.method, "PATCH");
        eq("only the ticked, enabled boxes are sent", JSON.parse(calls[0].options.body), {"accounts": [1]});
        check("the modal closes once the save is confirmed", modalHidden === true);
        eq("a success toast is shown", toasts, [{message: "Subscriptions saved.", type: "success"}]);
        check("the stale tick stays ticked and disabled, as the server answered", stale.checked === true && stale.disabled === true);
        check("the newly subscribed box is ticked, as the server answered", unticked.checked === true);
        """)


def test_a_refused_save_is_reported_and_the_dialogue_stays_as_it_was(assert_js):
    assert_js(STUB_NOTIFICATIONS + """
        const box = addBox("1", true, false);
        const calls = stubFetch(new Response(
            JSON.stringify({message: "User 7 may not monitor account(s) [3]."}),
            {status: 422, statusText: "UNPROCESSABLE ENTITY", headers: {"content-type": "application/json"}},
        ));
        form.dispatchEvent(new Event("submit", {cancelable: true}));
        await flush();

        eq("the save was attempted", calls.length, 1);
        check("the modal stays open, so the ticks can be fixed", modalHidden === false);
        eq("one error toast is shown", toasts.length, 1);
        eq("the toast is an error", toasts[0].type, "error");
        check("the server's own reason reaches the user", toasts[0].message.includes("may not monitor account(s) [3]"), toasts[0].message);
        check("the tick is left in place", box.checked === true);
        """)
