"""Tests for flexmeasures/ui/static/js/draft-values-preview.js."""

import json

import pandas as pd
import pytest

# Transitions as a dry run of POST /sensors/<id>/data reports them, for 15-minute values repeated daily in Europe/Amsterdam,
# over both transitions of a pattern covering 01:00-04:00 (four slots per hour, all with a value).
SPRING_FORWARD = {
    "date": "2027-03-28",
    "kind": "spring-forward",
    "shift": "PT1H",
    "wall-clock-start": "02:00",
    "wall-clock-end": "03:00",
    "omitted": ["02:00", "02:15", "02:30", "02:45"],
    "duplicated": [],
    "shifted": [],
    "n-omitted": 4,
    "n-duplicated": 0,
    "n-shifted": 0,
}
FALL_BACK = {
    "date": "2026-10-25",
    "kind": "fall-back",
    "shift": "PT1H",
    "wall-clock-start": "02:00",
    "wall-clock-end": "03:00",
    "omitted": [],
    "duplicated": ["02:00", "02:15", "02:30", "02:45"],
    "shifted": [],
    "n-omitted": 0,
    "n-duplicated": 4,
    "n-shifted": 0,
}

# A panel step with every element wirePreviewStep looks for, an API that records its requests and answers as told,
# and a chart that records what the step asks of it.
STEP = """
import { wirePreviewStep } from "/js/draft-values-preview.js";
import { DRAFT_VALUES_RECORDED_EVENT } from "/js/draft-values.js";
document.body.insertAdjacentHTML("beforeend", `
  <div id="step">
    <div data-preview-summary></div>
    <select data-preview-repeat>
      <option value="none" selected>Do not repeat</option>
      <option value="daily">Every day</option>
      <option value="same-weekday">Every week</option>
    </select>
    <div data-preview-until-group class="d-none"><input data-preview-until type="date" /></div>
    <div data-preview-error class="d-none"></div>
    <button data-preview-run type="button" class="d-none">Try again</button>
    <div data-preview-busy class="d-none"></div>
    <div data-preview-result class="d-none">
      <div data-preview-existing-group class="d-none">
        <select data-preview-existing><option value="replace" selected>Replace</option><option value="keep">Keep</option></select>
      </div>
      <div><span data-preview-create></span></div><div><span data-preview-omitted></span></div>
      <div><span data-preview-duplicated></span></div><div><span data-preview-superseded-label></span><span data-preview-superseded></span></div>
      <div><span data-preview-alongside></span></div>
      <ul data-preview-warnings></ul>
      <button data-preview-show-all type="button"></button>
      <button data-preview-show-drafts type="button"></button>
    </div>
    <button data-preview-back type="button"></button>
    <button data-preview-discard type="button"></button>
    <button data-preview-confirm type="button"></button>
  </div>`);
const root = document.getElementById("step");
const part = (name) => root.querySelector("[data-preview-" + name + "]");
const HOUR = 3600 * 1000;
const QUARTER = HOUR / 4;
const T0 = Date.UTC(2026, 10, 2, 5, 0); // 2 November 2026, 06:00 in Amsterdam
const drafts = [0, 1, 2, 3].map((k) => ({ start: new Date(T0 + k * QUARTER), end: new Date(T0 + (k + 1) * QUARTER), value: 80 + k }));

const calls = { preview: [], fetchBeliefs: [], save: [], jobStatus: [], findOwnSource: [] };
const answers = { preview: null, fetchBeliefs: null, save: null, jobStatus: null, findOwnSource: null };
const api = {};
for (const name of Object.keys(calls)) {
  api[name] = (arg) => {
    calls[name].push(arg);
    return Promise.resolve(typeof answers[name] === "function" ? answers[name](arg) : answers[name]);
  };
}
const ok = (body, status) => ({ ok: true, status: status || 200, body: body });
// A dry run's answer: the draft values themselves, then their repeat on the next day, in one series, as the server lays them out.
const dryRun = (report) => ok({
  data: [{ start: "2026-11-02T06:00:00+01:00", duration: "P1DT1H", values: [80, 81, 82, 83].concat(new Array(92).fill(null), [80, 81, 82, 83]), unit: "kWh" }],
  report: Object.assign({ "n-values": 8, "n-omitted": 0, "n-duplicated": 0, "n-shifted": 0, "pattern-included": true, "n-transitions-checked": 0, transitions: [] }, report),
});
// The chart data over a range: the values of each data source, at the slots given, counted from the start of the draft values.
const beliefs = (bySource) => ok(Object.entries(bySource).flatMap(([sourceId, values]) =>
  values.map((value, k) => ({ event_start: T0 + k * QUARTER, event_value: value, source: { id: Number(sourceId) } }))
    .filter((b) => b.event_value !== null)));
answers.fetchBeliefs = () => beliefs({});
answers.jobStatus = ok({ status: "FINISHED" });
answers.findOwnSource = ok(null);
answers.save = ok({ status: "PROCESSED" });

const chart = { previews: [], windows: [], reloads: 0, window: { start: new Date(T0 - 2 * 24 * HOUR), end: new Date(T0 + 24 * HOUR) } };
chart.showPreview = (preview) => chart.previews.push(preview);
chart.getWindow = () => chart.window;
chart.setWindow = (range) => { chart.windows.push(range); chart.window = range; };
chart.reload = () => { chart.reloads++; };
const draftStep = { discarded: 0, discard: () => { draftStep.discarded++; }, saving: [] };
draftStep.setSaving = (on) => draftStep.saving.push(on);
const visible = [];
const confirmations = [];
let confirmAnswer = true;
const notes = [];
const target = new EventTarget();
// A test that needs the user's own data source sets window.STEP_SOURCE_ID before this runs.
const step = wirePreviewStep(root, {
  sensorId: 42, resolutionMs: QUARTER, unit: "kWh", timeZone: "Europe/Amsterdam",
  sourceId: window.STEP_SOURCE_ID ?? null,
  api: api, chart: chart, drafts: draftStep, target: target,
  setVisible: (shown, options) => visible.push(options && options.keepOpen ? "kept open" : shown),
  confirm: (message) => { confirmations.push(message); return confirmAnswer; },
  notify: (message, type, options) => notes.push(options ? [message, type, options] : [message, type]),
  formatTime: (date) => date.toISOString(),
  formatDate: (isoDate) => isoDate,
  pollMs: 1,
});
const handOver = (sensorId, handed, action) =>
  target.dispatchEvent(new CustomEvent(DRAFT_VALUES_RECORDED_EVENT, { detail: { sensorId: sensorId, drafts: handed, action: action || "preview" } }));
const choose = (repeat) => {
  part("repeat").value = repeat;
  part("repeat").dispatchEvent(new Event("change"));
};
const settle = () => new Promise((resolve) => setTimeout(resolve, 0));
const pickUntil = (date) => {
  part("until").value = date;
  part("until").dispatchEvent(new Event("change"));
};
const click = async (name) => { part(name).click(); await settle(); };
"""


def test_until_bounds_follow_the_sensor_timezone(assert_js):
    """The earliest date is the first repeat, the latest one year on, and the default one week on, all on the sensor's calendar."""
    assert_js("""
        import { untilBounds, localDate } from "/js/draft-values-preview.js";
        // 23:30 UTC on 24 October is already 25 October in Amsterdam.
        const drafts = [{ start: new Date(Date.UTC(2026, 9, 24, 23, 30)), end: new Date(Date.UTC(2026, 9, 25, 0, 0)), value: 1 }];
        eq("the local date is read in the sensor's timezone", localDate(drafts[0].start, "Europe/Amsterdam"), "2026-10-25");
        eq("daily repeats run from the next day, for a week by default, up to a year",
           untilBounds(drafts, "Europe/Amsterdam", "daily"), { min: "2026-10-26", max: "2027-10-25", default: "2026-11-01" });
        eq("repeats on the same weekday start a week later",
           untilBounds(drafts, "Europe/Amsterdam", "same-weekday"), { min: "2026-11-01", max: "2027-10-25", default: "2026-11-01" });
        eq("in UTC, the same drafts start a day earlier",
           untilBounds(drafts, "UTC", "daily").min, "2026-10-25");
        const leap = [{ start: new Date(Date.UTC(2028, 1, 29, 12)), end: new Date(Date.UTC(2028, 1, 29, 13)), value: 1 }];
        eq("a year after 29 February is 28 February, as the endpoint counts it", untilBounds(leap, "UTC", "daily").max, "2029-02-28");
        """)


def test_draft_values_become_one_pattern_with_gaps(assert_js):
    assert_js("""
        import { draftsToPattern, repeatRequestBody, PreviewError } from "/js/draft-values-preview.js";
        const HOUR = 3600 * 1000;
        const t0 = Date.UTC(2026, 10, 2, 5, 0);
        const slot = (h, value) => ({ start: new Date(t0 + h * HOUR), end: new Date(t0 + (h + 1) * HOUR), value: value });
        const pattern = draftsToPattern([slot(0, 80), slot(1, 90), slot(4, 70)], HOUR, "kWh");
        eq("the pattern holds every slot from the first draft value to the last, with null between them",
           pattern, { start: "2026-11-02T05:00:00Z", duration: "PT5H", values: [80, 90, null, null, 70], unit: "kWh" });
        eq("the request to repeat them adds the repetition to the pattern",
           repeatRequestBody(pattern, "daily", "2026-11-09"),
           { start: "2026-11-02T05:00:00Z", duration: "PT5H", values: [80, 90, null, null, 70], unit: "kWh", repeat: "daily", until: "2026-11-09" });
        let refused = null;
        try { draftsToPattern([], HOUR, "kWh"); } catch (e) { refused = e; }
        check("no draft values are refused", refused instanceof PreviewError, String(refused));
        """)


@pytest.mark.parametrize(
    "calendar, starts, duration",
    [
        (
            {"months": 1, "days": 0},
            ["2026-01-01", "2026-02-01", "2026-03-01", "2026-04-01", "2026-05-01"],
            "P4M",
        ),
        (
            {"months": 0, "days": 1},
            ["2026-10-23", "2026-10-24", "2026-10-25", "2026-10-26", "2026-10-27"],
            "P4D",
        ),
        (
            {"months": 0, "days": 1},
            ["2026-03-28", "2026-03-29", "2026-03-30", "2026-03-31", "2026-04-01"],
            "P4D",
        ),
    ],
)
def test_draft_values_of_calendar_months_and_days(
    assert_js, calendar, starts, duration
):
    """Months and days make one pattern although they do not all last equally long, and that pattern is read back as the same slots."""
    edges = [
        int(pd.Timestamp(start, tz="Europe/Amsterdam").timestamp() * 1000)
        for start in starts
    ]
    calendar = {**calendar, "timezone": "Europe/Amsterdam"}
    average = (30.436875 * calendar["months"] + calendar["days"]) * 24 * 3600 * 1000
    assert_js(
        f"""
        import {{ draftsToPattern, gridToPoints, splitOverlapsBySource, keepExisting, PreviewError }} from "/js/draft-values-preview.js";
        const [edges, calendar, average] = [{json.dumps(edges)}, {json.dumps(calendar)}, {average}];
        const duration = "{duration}";
    """
        + """
        const slot = (i, value) => ({ start: new Date(edges[i]), end: new Date(edges[i + 1]), value: value });
        const drafts = [slot(0, 10), slot(1, 11), slot(3, 13)];
        const pattern = draftsToPattern(drafts, average, "kWh", calendar);
        eq("one pattern, with null for the slot between", [Date.parse(pattern.start), pattern.duration, pattern.values], [edges[0], duration, [10, 11, null, 13]]);
        eq("it is read back as the same slots", gridToPoints(pattern, average, calendar), drafts);

        const beliefs = [1, 2, 3].map((i) => ({ event_start: edges[i], event_value: i, source: { id: 7 } }));
        const { own } = splitOverlapsBySource(drafts, beliefs, 7, average, calendar);
        eq("each existing value overlaps the draft value of its own slot only", own.map((o) => [o.existing, o.proposed]), [[1, 11], [3, 13]]);
        const aroundIt = [slot(0, 10), slot(2, 12)];
        eq("an existing value between two draft values overlaps neither, however short its slot is", splitOverlapsBySource(aroundIt, beliefs.slice(0, 1), 7, average, calendar).own, []);
        eq("existing values are kept", keepExisting(pattern, own, average, calendar).values, [10, null, null, null]);

        let refused = null;
        const shifted = { start: new Date(edges[1] + 3600000), end: new Date(edges[2]), value: 1 };
        try { draftsToPattern([drafts[0], shifted], average, "kWh", calendar); } catch (e) { refused = e; }
        check("a draft value starting halfway is refused", refused instanceof PreviewError, String(refused));
        check("with a reason that is not about clock changes", /do not start together with/.test(refused && refused.message), String(refused));
        """
    )


def test_daily_draft_values_across_a_clock_change_are_refused(assert_js):
    """Without calendar days, posted values are laid out in fixed steps, which local days around a clock change are not."""
    assert_js(
        """
        import { draftsToPattern, PreviewError } from "/js/draft-values-preview.js";
        const DAY = 24 * 3600 * 1000;
        const day = (d) => ({ start: new Date(2026, 9, d), end: new Date(2026, 9, d + 1), value: d });
        eq("days before the transition are one pattern", draftsToPattern([day(23), day(24)], DAY, "kWh").values, [23, 24]);
        let refused = null;
        try { draftsToPattern([day(24), day(25), day(26)], DAY, "kWh"); } catch (e) { refused = e; }
        check("days across the transition are refused", refused instanceof PreviewError, String(refused));
        check("with a reason that names the transition", /daylight saving time/.test(refused && refused.message), String(refused));
        """,
        timezone="Europe/Amsterdam",
    )


def test_a_dry_run_in_several_series_becomes_one_list_of_slots(assert_js):
    """A dry run starts a new series where values are not one resolution apart, such as an extra event filling half an hour."""
    assert_js("""
        import { chunksToPoints } from "/js/draft-values-preview.js";
        const HOUR = 3600 * 1000;
        const points = chunksToPoints([
          { start: "2026-04-04T14:00:00Z", duration: "PT1H", values: [1] },
          { start: "2026-04-04T14:30:00Z", duration: "PT1H", values: [1] },
          { start: "2026-04-04T15:30:00Z", duration: "PT2H", values: [2, null] },
        ], HOUR);
        eq("the slots of all series, sorted by start, without null values",
           points.map((p) => [p.start.toISOString().slice(11, 16), p.value]), [["14:00", 1], ["14:30", 1], ["15:30", 2]]);
        """)


def test_grid_to_points_leaves_out_null_values(assert_js):
    assert_js("""
        import { gridToPoints } from "/js/draft-values-preview.js";
        const QUARTER = 15 * 60 * 1000;
        const points = gridToPoints({ start: "2026-10-25T02:00:00+02:00", values: [1, null, 0, null] }, QUARTER);
        eq("only slots with a value are kept, zero included", points.map((p) => p.value), [1, 0]);
        eq("each at its place in the series", points.map((p) => p.start.toISOString()), ["2026-10-25T00:00:00.000Z", "2026-10-25T00:30:00.000Z"]);
        eq("lasting one step", points[1].end - points[1].start, QUARTER);
        """)


def test_overlaps_are_the_existing_values_under_new_ones(assert_js):
    assert_js("""
        import { findOverlaps } from "/js/draft-values-preview.js";
        const HOUR = 3600 * 1000;
        const slot = (h, value, hours) => ({ start: new Date(h * HOUR), end: new Date((h + (hours || 1)) * HOUR), value: value });
        const proposed = [slot(1, 10), slot(2, 20), slot(5, 50)];
        const existing = [slot(0, 1), slot(2, 2), slot(3, 3), slot(5, 5), slot(6, 6)];
        eq("only existing values at times that get a new value overlap",
           findOverlaps(proposed, existing).map((o) => [o.start.getTime() / HOUR, o.existing, o.proposed]), [[2, 2, 20], [5, 5, 50]]);
        eq("nothing overlaps without existing values", findOverlaps(proposed, []).length, 0);
        eq("nor without new ones", findOverlaps([], existing).length, 0);
        eq("a longer existing slot overlaps every new value it covers once",
           findOverlaps(proposed, [slot(0, 7, 3)]).map((o) => o.proposed), [10]);
        """)


def test_the_report_becomes_counts_and_warnings(assert_js):
    assert_js(f"""
        import {{ summarizePreview, transitionWarning }} from "/js/draft-values-preview.js";
        const spring = {json.dumps(SPRING_FORWARD)};
        const fall = {json.dumps(FALL_BACK)};
        const formatDate = (isoDate) => isoDate;
        const report = {{ "n-values": 1928, "n-omitted": 4, "n-duplicated": 4, "n-shifted": 0, period: "daily", "n-occurrences": 160,
                          "pattern-included": true, "n-transitions-checked": 2, transitions: [fall, spring] }};
        const summary = summarizePreview(report, 12, {{ formatDate }});
        eq("the values to create include the draft values, as the server counts them", summary.toCreate, 1928);
        eq("omitted and duplicated values come from the report", [summary.omitted, summary.duplicated], [4, 4]);
        eq("each transition gives a warning", summary.warnings, [
          "On 2026-10-25 02:00–03:00 occurs twice: those 4 values will be written to both.",
          "On 2027-03-28 the clock skips 02:00–03:00: 4 values will not be written.",
        ]);
        eq("one value is spoken of in the singular",
           transitionWarning({{ ...spring, "n-omitted": 1 }}, {{ formatDate }}), "On 2027-03-28 the clock skips 02:00–03:00: 1 value will not be written.");
        const halfHour = {{ ...spring, "wall-clock-end": "02:30", "n-omitted": 0, "n-shifted": 1 }};
        eq("a value that starts when the clock resumes is told", transitionWarning(halfHour, {{ formatDate }}),
           "On 2027-03-28 the clock skips 02:00–02:30: 1 value will start at 02:30, when the clock resumes.");
        eq("a transition that affects no value gives no warning", transitionWarning({{ ...fall, "n-duplicated": 0 }}, {{ formatDate }}), null);
        const leftOut = summarizePreview({{ ...report, "pattern-included": false, transitions: [] }}, 12,
          {{ formatDate, patternStart: new Date(Date.UTC(2026, 9, 24, 10)), timeZone: "Europe/Amsterdam" }});
        eq("draft values the repeat days leave out are named first", leftOut.warnings,
           ["Your 12 draft values fall on a Saturday, outside the repeat days. Only their repeats are saved."]);
        eq("and are not among the values to save", leftOut.patternIncluded, false);
        eq("without repeats, the draft values are all there is", summarizePreview(null, 12),
           {{ toCreate: 12, omitted: 0, duplicated: 0, patternIncluded: true, warnings: [] }});
        check("dates are shown readably by default", /2026/.test(transitionWarning(fall)) && !/2026-10-25/.test(transitionWarning(fall)), transitionWarning(fall));
        """)


def test_draft_values_too_long_to_repeat_are_explained(assert_js):
    """Repeated on some days, draft values may span one day of local time, and repeated every week, one week."""
    assert_js("""
        import { patternTooLongProblem } from "/js/draft-values-preview.js";
        const HOUR = 3600 * 1000;
        const t0 = Date.UTC(2026, 10, 1, 23, 0); // 2 November 2026, 00:00 in Amsterdam
        const span = (hours) => [{ start: new Date(t0), end: new Date(t0 + HOUR), value: 1 },
                                 { start: new Date(t0 + (hours - 1) * HOUR), end: new Date(t0 + hours * HOUR), value: 2 }];
        const formatTime = (date) => date.toISOString().slice(0, 16);
        eq("one day fits", patternTooLongProblem(span(24), "daily", "Europe/Amsterdam", { formatTime }), null);
        eq("one day and an hour does not, said in the panel's own words",
           patternTooLongProblem(span(25), "workdays", "Europe/Amsterdam", { formatTime }),
           "Your draft values span 25 hours, from 2026-11-01T23:00 until 2026-11-03T00:00. To repeat them on workdays, they can span at most one day. Remove some draft values, or choose Every week.");
        eq("a week fits every week", patternTooLongProblem(span(7 * 24), "same-weekday", "Europe/Amsterdam"), null);
        check("more than a week does not", /at most one week.*Do not repeat/.test(patternTooLongProblem(span(7 * 24 + 1), "same-weekday", "Europe/Amsterdam")), "");
        // 25 October 2026 lasts 25 hours in Amsterdam, which is still one day of local time.
        const fallBackDay = [{ start: new Date(Date.UTC(2026, 9, 24, 22)), end: new Date(Date.UTC(2026, 9, 24, 23)), value: 1 },
                             { start: new Date(Date.UTC(2026, 9, 25, 22)), end: new Date(Date.UTC(2026, 9, 25, 23)), value: 2 }];
        eq("a day is measured on the local clock", patternTooLongProblem(fallBackDay, "daily", "Europe/Amsterdam"), null);
        """)


def test_error_text_is_plain(assert_js):
    assert_js("""
        import { errorText } from "/js/draft-values-preview.js";
        const refusal = { ok: false, status: 422, body: { message: { json: { until: ["Repeat until 2027-11-02 at the latest."] } } } };
        eq("a field error names its field, without markup", errorText(refusal), "until: Repeat until 2027-11-02 at the latest.");
        eq("a plain message is kept", errorText({ ok: false, status: 422, body: { message: "The pattern spans P1DT1H." } }), "The pattern spans P1DT1H.");
        check("without a body, the status is given", /500/.test(errorText({ ok: false, status: 500, body: null })), "");
        """)


def test_the_step_opens_on_the_hand_off_of_draft_values(assert_js):
    assert_js(STEP + """
        handOver(42, []);
        eq("no draft values, no step", visible, []);
        handOver(7, drafts);
        eq("another sensor's draft values are not picked up", visible, []);
        handOver(42, drafts);
        eq("draft values open the step", visible, [true]);
        check("describing them", part("summary").textContent.startsWith("4 draft values"), part("summary").textContent);
        check("starting with no repetition, so no date", part("until").disabled && part("until-group").classList.contains("d-none"), "");
        eq("every week names the weekday", part("repeat").options[2].textContent, "Every week on Monday");
        check("nothing to confirm while previewing", part("confirm").disabled, "");
        check("which the step says", !part("busy").classList.contains("d-none"), "");
        await settle();
        check("the preview runs by itself, so the draft values can be confirmed", !part("confirm").disabled, "");
        eq("by a button that says how many will be saved", part("confirm").textContent, "Save 4 values");
        check("and the step no longer says it is busy", part("busy").classList.contains("d-none"), "");
        choose("daily");
        check("a repetition asks for a date", !part("until-group").classList.contains("d-none"), "");
        eq("proposing one a week on", part("until").value, "2026-11-09");
        eq("between its bounds", [part("until").min, part("until").max], ["2026-11-03", "2027-11-02"]);
        """)


def test_previewing_without_repetition_saves_the_draft_values(assert_js):
    assert_js(STEP + """
        handOver(42, drafts);
        await settle();
        eq("no repetition needs no preview from the server", calls.preview.length, 0);
        eq("the existing values are loaded once, over the draft values",
           calls.fetchBeliefs.map((r) => [r.start.getTime(), r.end.getTime()]), [[T0, T0 + HOUR]]);
        eq("the draft values are to be created", part("create").textContent, "4");
        check("and shown on the chart", chart.previews.length === 1 && chart.previews[0].points.length === 4, JSON.stringify(chart.previews));
        eq("and the chart zooms in to them, as they are all that will be saved",
           chart.windows.map((w) => [w.start.getTime(), w.end.getTime()]), [[T0, T0 + 4 * QUARTER]]);
        check("they can be confirmed", !part("confirm").disabled, "");
        await click("confirm");
        eq("confirming posts them", calls.save, [{ start: "2026-11-02T05:00:00Z", duration: "PT1H", values: [80, 81, 82, 83], unit: "kWh" }]);
        eq("says so", notes, [["Saved.", "success"]]);
        eq("clears the draft values", draftStep.discarded, 1);
        eq("closes the step", visible, [true, false]);
        eq("and reloads the chart", chart.reloads, 1);
        eq("the overlay is gone", chart.previews[chart.previews.length - 1], null);
        """)


def test_saving_as_they_are_skips_the_step(assert_js):
    """Save posts the draft values as they are, without showing the step; a refusal keeps them."""
    assert_js(STEP + """
        answers.save = { ok: false, status: 403, body: { message: "You cannot be authorized for this content or functionality." } };
        handOver(42, drafts, "save");
        await settle();
        eq("the step is not shown", visible, []);
        eq("nothing is previewed", [calls.preview.length, calls.fetchBeliefs.length], [0, 0]);
        eq("the draft values are posted as they are", calls.save, [{ start: "2026-11-02T05:00:00Z", duration: "PT1H", values: [80, 81, 82, 83], unit: "kWh" }]);
        check("a refusal is told", notes.length === 1 && notes[0][1] === "error" && notes[0][0].startsWith("Nothing was saved"), JSON.stringify(notes));
        eq("and keeps the draft values", draftStep.discarded, 0);
        answers.save = ok({ status: "PROCESSED" }, 202);
        handOver(42, drafts, "save");
        await settle();
        eq("saved, they are told to appear shortly", notes[1], ["Saved, values will appear shortly.", "success"]);
        eq("cleared", draftStep.discarded, 1);
        eq("and the chart reloads", chart.reloads, 1);
        eq("still without the step", visible, []);
        """)


def test_previewing_daily_repeats_and_confirming_them(assert_js):
    """The values come from a dry run, the counts and warnings from its report, and the overlaps from the existing data; saving sends the same request."""
    assert_js(STEP + f"""
        answers.preview = dryRun({{ "n-duplicated": 4, "n-transitions-checked": 1, transitions: [{json.dumps(FALL_BACK)}] }});
        // Existing values at the second draft value, and at the first repeat.
        answers.fetchBeliefs = () => {{
          const values = new Array(100).fill(null);
          values[1] = 50;
          values[96] = 60;
          return beliefs({{ 3: values }});
        }};
        answers.save = ok({{ status: "PROCESSED" }}, 202);
        handOver(42, drafts);
        choose("daily");
        pickUntil("2026-11-03");
        await settle();
        eq("each choice is previewed in turn", calls.preview.map((body) => body.until), ["2026-11-09", "2026-11-03"]);
        const body = {{ start: "2026-11-02T05:00:00Z", duration: "PT1H", values: [80, 81, 82, 83], unit: "kWh", repeat: "daily", until: "2026-11-03" }};
        eq("the pattern is sent with its repetition", calls.preview.slice(-1), [body]);
        eq("the existing values are loaded over the whole range, for the last choice only",
           calls.fetchBeliefs.map((r) => r.end - r.start), [HOUR, 25 * HOUR]);
        eq("the counts", ["create", "omitted", "duplicated", "superseded", "alongside"].map((name) => part(name).textContent), ["8", "0", "4", "0", "2"]);
        eq("of which only those that apply are shown",
           ["omitted", "duplicated", "superseded", "alongside"].map((name) => !part(name).parentElement.classList.contains("d-none")), [false, true, false, true]);
        eq("the warning", Array.from(part("warnings").children).map((li) => li.textContent),
           ["On 2026-10-25 02:00–03:00 occurs twice: those 4 values will be written to both."]);
        eq("values of other sources stay, so none are ringed as superseded", chart.previews[chart.previews.length - 1].superseded, []);
        const whole = chart.windows[chart.windows.length - 1];
        eq("the chart shows the whole range", [whole.start.getTime(), whole.end.getTime()], [T0, T0 + 25 * HOUR]);
        await click("show-drafts");
        eq("and can zoom in to the draft values", [chart.window.start.getTime(), chart.window.end.getTime()], [T0, T0 + 4 * QUARTER]);
        await click("show-all");
        eq("and out again", [chart.window.start.getTime(), chart.window.end.getTime()], [T0, T0 + 25 * HOUR]);
        await click("confirm");
        eq("confirming sends the request that was previewed, for the server to save what it previewed", calls.save, [body]);
        eq("a background save says the values come later", notes, [["Saved, values will appear shortly.", "success"]]);
        eq("and clears the draft values", draftStep.discarded, 1);
        """)


def test_new_values_update_only_the_users_own_earlier_values(assert_js):
    """Values from the user's own data source are superseded; those of other sources, such as a meter, stay alongside."""
    assert_js("window.STEP_SOURCE_ID = 9;\n" + STEP + """
        // The user saved a value at the second draft value before, and a meter has one at the second and the fourth.
        answers.fetchBeliefs = () => beliefs({ 9: [null, 50, null, null], 3: [null, 51, null, 70] });
        handOver(42, drafts);
        await settle();
        eq("the existing values are loaded once, for all sources", calls.fetchBeliefs.length, 1);
        eq("one earlier value of theirs is updated, and both values of the meter stay alongside, also where they have a value too",
           [part("superseded").textContent, part("alongside").textContent], ["1", "2"]);
        eq("said as such", part("superseded-label").textContent, "Updating your earlier values");
        eq("only their own earlier value is ringed as superseded", chart.previews[chart.previews.length - 1].superseded.map((o) => o.existing), [50]);
        check("and only about those, they may choose to keep them", !part("existing-group").classList.contains("d-none"), "");
        """)


def test_draft_values_left_out_by_the_repeat_days_can_still_be_saved(assert_js):
    """Repeated on workdays, draft values on a Saturday are not saved; the toast says so, with a way to save them too."""
    assert_js(STEP + """
        const saturday = drafts.map((d) => ({ start: new Date(d.start.getTime() - 2 * 24 * HOUR), end: new Date(d.end.getTime() - 2 * 24 * HOUR), value: d.value }));
        answers.preview = ok({
          data: [{ start: "2026-11-02T06:00:00+01:00", duration: "PT1H", values: [80, 81, 82, 83], unit: "kWh" }],
          report: { "n-values": 4, "n-omitted": 0, "n-duplicated": 0, "n-shifted": 0, "pattern-included": false, "n-transitions-checked": 0, transitions: [] },
        });
        handOver(42, saturday);
        part("repeat").insertAdjacentHTML("beforeend", '<option value="workdays">Every workday</option>');
        choose("workdays");
        await settle();
        eq("the preview says so first", part("warnings").firstChild.textContent,
           "Your 4 draft values fall on a Saturday, outside the repeat days. Only their repeats are saved.");
        eq("and counts their repeats only", part("confirm").textContent, "Save 4 values");
        await click("confirm");
        eq("saving tells it again, with a way to save them too, for longer than a plain message", notes.slice(1).map((n) => [n[1], n[2]]),
           [["info", { delay: 15000 }]]);
        check("by a link", notes[1][0].includes("They were not saved.") && notes[1][0].includes("data-draft-save-left-out"), notes[1][0]);
        check("which is dark, to stand out on the light toast", notes[1][0].includes('class="link-dark fw-bold"') && !notes[1][0].includes("link-light"), notes[1][0]);
        await step.saveLeftOut();
        eq("which posts the draft values as they are", calls.save.slice(-1),
           [{ start: "2026-10-31T05:00:00Z", duration: "PT1H", values: [80, 81, 82, 83], unit: "kWh" }]);
        await step.saveLeftOut();
        eq("once", calls.save.length, 2);
        """)


def test_draft_values_too_long_to_repeat_are_refused_in_the_panel(assert_js):
    assert_js(STEP + """
        const long = [drafts[0], { start: new Date(T0 + 24 * HOUR), end: new Date(T0 + 24 * HOUR + QUARTER), value: 1 }];
        handOver(42, long);
        choose("daily");
        await settle();
        check("the panel explains it in its own words, to the minute", part("error").textContent.startsWith("Your draft values span 24 hours and 15 minutes"), part("error").textContent);
        eq("without asking the server", calls.preview.length, 0);
        """)


def test_both_runs_of_the_repeated_hour_are_explained_before_asking(assert_js):
    """Draft values covering both runs of 02:00-03:00 on the night the clocks go back cannot be repeated by the local clock."""
    assert_js(STEP + """
        import { repeatedHourProblem } from "/js/draft-values-preview.js";
        // 01:45-03:15 local time on 25 October 2026: 01:45 (CEST), both runs of 02:00-03:00, then 03:00 (CET).
        const night = Array.from({ length: 11 }, (_, k) => {
          const start = Date.UTC(2026, 9, 24, 23, 45) + k * QUARTER;
          return { start: new Date(start), end: new Date(start + QUARTER), value: 10 };
        });
        const problem = repeatedHourProblem(night, "Europe/Amsterdam", { formatDate: (isoDate) => isoDate });
        check("the hour and the night are named", problem.startsWith("Your draft values cover 02:00–03:00 on 2026-10-25 twice"), problem);
        check("with what to do", problem.includes("or choose Do not repeat"), problem);
        eq("one run of the hour is fine", repeatedHourProblem(night.slice(0, 5), "Europe/Amsterdam"), null);
        eq("and so are other draft values", repeatedHourProblem(drafts, "Europe/Amsterdam"), null);

        handOver(42, night);
        await settle();
        check("saving them as they are is fine", !part("confirm").disabled, part("error").textContent);
        choose("daily");
        await settle();
        check("repeating them is explained in the step", part("error").textContent.startsWith("Your draft values cover 02:00–03:00"), part("error").textContent);
        eq("without asking the server", calls.preview.length, 0);
        check("nor offering to run it again", part("run").classList.contains("d-none"), "");
        check("and there is nothing to confirm", part("confirm").disabled, "");
        """)


def test_a_refused_preview_shows_inline(assert_js):
    assert_js(STEP + """
        answers.preview = { ok: false, status: 422, body: { message: "The pattern spans P1DT1H of local time, which is longer than the recurrence period of P1D." } };
        handOver(42, drafts);
        choose("daily");
        await settle();
        check("the endpoint's reason shows in the step", part("error").textContent.includes("longer than the recurrence period"), part("error").textContent);
        check("visibly", !part("error").classList.contains("d-none"), "");
        check("there is nothing to confirm", part("confirm").disabled, "");
        eq("and nothing is shown on the chart", chart.previews.filter(Boolean).length, 0);
        check("a refusal is not offered to run again, as it would be refused again", part("run").classList.contains("d-none"), "");
        answers.preview = { ok: false, status: 503, body: { message: "Service unavailable." } };
        choose("same-weekday");
        await settle();
        check("a failure that may pass can be run again", !part("run").classList.contains("d-none"), part("error").textContent);
        answers.preview = ok({ data: [{ start: "2026-11-03T06:00:00+01:00", duration: "PT1H", values: [80, 81, 82, 83], unit: "kWh" }],
                               report: { "n-values": 4, "n-omitted": 0, "n-duplicated": 0, "pattern-included": true, transitions: [] } });
        await click("run");
        check("which can succeed", !part("confirm").disabled && part("error").classList.contains("d-none"), part("error").textContent);
        check("and puts the button away", part("run").classList.contains("d-none"), "");
        """)


def test_changing_the_repetition_takes_the_preview_away(assert_js):
    assert_js(STEP + """
        let answerLate;
        answers.preview = () => new Promise((resolve) => { answerLate = resolve; });
        handOver(42, drafts);
        await settle();
        check("previewed", !part("confirm").disabled, "");
        choose("daily");
        check("a new choice cannot be confirmed before its preview is in", part("confirm").disabled, "");
        eq("and the old preview leaves the chart", chart.previews[chart.previews.length - 1], null);
        check("the result is hidden", part("result").classList.contains("d-none"), "");
        eq("the new choice is previewed by itself", calls.preview.length, 1);
        answerLate(ok({ data: [{ start: "2026-11-03T06:00:00+01:00", duration: "PT1H", values: [80, 81, 82, 83], unit: "kWh" }],
                        report: { "n-values": 4, "n-omitted": 0, "n-duplicated": 0, "pattern-included": true, transitions: [] } }));
        await settle();
        check("and can be confirmed once it is in", !part("confirm").disabled, "");
        """)


def test_a_late_answer_for_an_old_choice_is_ignored(assert_js):
    assert_js(STEP + """
        const pending = [];
        answers.preview = () => new Promise((resolve) => pending.push(resolve));
        handOver(42, drafts);
        await settle();
        choose("daily");
        choose("same-weekday");
        eq("both choices were sent", calls.preview.map((body) => body.repeat), ["daily", "same-weekday"]);
        pending[0](ok({ data: [{ start: "2026-11-03T06:00:00+01:00", values: [1] }], report: { "n-values": 1, "n-omitted": 0, "n-duplicated": 0, "pattern-included": true, transitions: [] } }));
        await settle();
        eq("the answer to the old choice is not shown", step.result, null);
        check("nor can it be confirmed", part("confirm").disabled, "");
        """)


def test_back_to_edit_keeps_the_draft_values_and_saves_nothing(assert_js):
    assert_js(STEP + """
        answers.preview = ok({ data: [{ start: "2026-11-03T06:00:00+01:00", duration: "PT1H", values: [80, 81, 82, 83], unit: "kWh" }],
                               report: { "n-values": 4, "n-omitted": 0, "n-duplicated": 0, "pattern-included": true, transitions: [] } });
        handOver(42, drafts);
        choose("daily");
        await settle();
        check("the chart zoomed out to the repeats", chart.windows.length > 0, "");
        await click("back");
        eq("the step closes, keeping the panel open to edit the draft values", visible, [true, "kept open"]);
        eq("the draft values are kept", draftStep.discarded, 0);
        eq("nothing is saved", calls.save.length, 0);
        eq("the chart goes back to the window shown before", chart.window.start.getTime(), T0 - 2 * 24 * HOUR);
        eq("without the preview", chart.previews[chart.previews.length - 1], null);
        """)


def test_discarding_asks_first_and_saves_nothing(assert_js):
    assert_js(STEP + """
        handOver(42, drafts);
        confirmAnswer = false;
        await click("discard");
        eq("discarding asks", confirmations, ["Discard 4 draft values? They have not been saved."]);
        eq("a no keeps everything", [draftStep.discarded, visible], [0, [true]]);
        confirmAnswer = true;
        await click("discard");
        eq("a yes discards the draft values", draftStep.discarded, 1);
        eq("and closes the step", visible, [true, false]);
        eq("nothing is saved", calls.save.length, 0);
        """)


def test_a_refused_save_keeps_the_draft_values(assert_js):
    assert_js(STEP + """
        answers.save = { ok: false, status: 403, body: { message: "You cannot be authorized for this content or functionality." } };
        handOver(42, drafts);
        await settle();
        await click("confirm");
        check("the refusal shows in the step", part("error").textContent.startsWith("Nothing was saved: You cannot be authorized"), part("error").textContent);
        eq("the draft values are kept", draftStep.discarded, 0);
        eq("the step stays open", visible, [true]);
        check("so the user can try again", !part("confirm").disabled, "");
        check("by confirming, not by previewing again", part("run").classList.contains("d-none"), "");
        """)


def test_existing_values_can_be_kept(assert_js):
    """Where values already exist, the user may keep them and only fill the gaps, which saves the rest and redraws the preview."""
    assert_js("window.STEP_SOURCE_ID = 9;\n" + STEP + """
        // The user's own earlier values at the second and fourth draft value.
        answers.fetchBeliefs = () => beliefs({ 9: [null, 50, null, 70] });
        handOver(42, drafts);
        await settle();
        check("the choice shows, as there are existing values", !part("existing-group").classList.contains("d-none"), "");
        eq("replacing them is the default", [part("existing").value, part("confirm").textContent], ["replace", "Save 4 values"]);
        part("existing").value = "keep";
        part("existing").dispatchEvent(new Event("change"));
        eq("keeping them saves the others only", part("confirm").textContent, "Save 2 values");
        eq("which the counts say", [part("create").textContent, part("superseded-label").textContent], ["2", "Your earlier values, kept"]);
        const shown = chart.previews[chart.previews.length - 1];
        eq("and the chart shows", [shown.points.map((p) => p.value), shown.superseded.length], [[80, 82], 0]);
        eq("without asking again", calls.fetchBeliefs.length, 1);
        await click("confirm");
        eq("only the gaps are saved", calls.save[0].values, [80, null, 82, null]);
        """)


def test_no_choice_without_existing_values(assert_js):
    assert_js(STEP + """
        handOver(42, drafts);
        await settle();
        check("the choice is not shown", part("existing-group").classList.contains("d-none"), "");
        """)


def test_saving_left_out_values_keeps_draft_values_sketched_since(assert_js):
    """Save them too empties the panel only if it still holds the draft values saved, not new ones sketched after the save."""
    assert_js(STEP + """
        const saturday = drafts.map((d) => ({ start: new Date(d.start.getTime() - 2 * 24 * HOUR), end: new Date(d.end.getTime() - 2 * 24 * HOUR), value: d.value }));
        answers.preview = ok({
          data: [{ start: "2026-11-02T06:00:00+01:00", duration: "PT1H", values: [80, 81, 82, 83], unit: "kWh" }],
          report: { "n-values": 4, "n-omitted": 0, "n-duplicated": 0, "n-shifted": 0, "pattern-included": false, "n-transitions-checked": 0, transitions: [] },
        });
        draftStep.drafts = saturday;
        handOver(42, saturday);
        part("repeat").insertAdjacentHTML("beforeend", '<option value="workdays">Every workday</option>');
        choose("workdays");
        await settle();
        await click("confirm");
        eq("saving the repeats empties the panel", draftStep.discarded, 1);
        // Within the toast's 15 seconds, the user sketches new draft values.
        draftStep.drafts = [{ start: new Date(T0 + 7 * 24 * HOUR), end: new Date(T0 + 7 * 24 * HOUR + QUARTER), value: 50 }];
        await step.saveLeftOut();
        eq("the left-out values are saved", calls.save.length, 2);
        eq("but the new draft values stay", draftStep.discarded, 1);

        // Saving as they are, the panel still holds them, so they are cleared.
        draftStep.drafts = drafts;
        handOver(42, drafts, "save");
        await settle();
        eq("draft values saved as they are are cleared", draftStep.discarded, 2);
        """)


def test_other_sources_values_are_counted_per_source(assert_js):
    """Each other source's value in a slot to save counts, also where the user has a value of their own, and also where several sources have one."""
    assert_js("window.STEP_SOURCE_ID = 9;\n" + STEP + """
        const eight = (value) => new Array(8).fill(value);
        // Meter values in 8 slots, the user's own in 4 of them.
        const draftsOf8 = eight(null).map((_, k) => ({ start: new Date(T0 + k * QUARTER), end: new Date(T0 + (k + 1) * QUARTER), value: 80 + k }));
        answers.fetchBeliefs = () => beliefs({ 3: eight(10), 9: [20, 20, 20, 20, null, null, null, null] });
        handOver(42, draftsOf8);
        await settle();
        eq("4 of their own are updated, and all 8 of the meter's stay alongside",
           [part("superseded").textContent, part("alongside").textContent], ["4", "8"]);
        // A second other source, in 2 of the slots.
        answers.fetchBeliefs = () => beliefs({ 3: eight(10), 9: [20, 20, 20, 20, null, null, null, null], 4: [null, null, null, null, null, null, 5, 5] });
        await step.preview();
        await settle();
        eq("each other source counts", part("alongside").textContent, "10");
        """)


def test_after_back_the_next_preview_keeps_the_panel_open(assert_js):
    """Back keeps the panel open until the pointer has been over it and leaves it; a Preview after that (or after Discard and new draft values) stays open."""
    assert_js("""
        import { panelStepSwitcher } from "/js/draft-values-preview.js";
        document.body.insertAdjacentHTML("beforeend", `
          <div class="sidepanel-container" id="container">
            <div id="panel"><div data-draft-controls></div><div data-preview-step class="d-none"></div></div>
          </div>`);
        const container = document.getElementById("container");
        const panel = document.getElementById("panel");
        const setVisible = panelStepSwitcher(panel);
        const pointer = (type) => container.dispatchEvent(new PointerEvent(type));
        const shows = () => [
          container.classList.contains("sidepanel-pinned"),
          panel.querySelector("[data-preview-step]").classList.contains("d-none") ? "draft step" : "preview step",
        ];

        setVisible(true);
        eq("Preview pins the panel open on the preview step", shows(), [true, "preview step"]);
        setVisible(false, { keepOpen: true });
        eq("Back keeps it open, on the draft step", shows(), [true, "draft step"]);
        pointer("pointerenter");
        setVisible(true);
        pointer("pointerleave");
        eq("the next Preview stays open, also as the pointer leaves the panel", shows(), [true, "preview step"]);

        // Back, Discard (on the draft step, which leaves the panel as it is), new draft values, Preview.
        setVisible(false, { keepOpen: true });
        pointer("pointerenter");
        setVisible(true);
        pointer("pointerleave");
        eq("so does a Preview of new draft values after Back and Discard", shows(), [true, "preview step"]);

        setVisible(false, { keepOpen: true });
        pointer("pointerenter");
        pointer("pointerleave");
        eq("after Back, the panel closes once the pointer has been over it and leaves it", shows(), [false, "draft step"]);
        setVisible(false);
        eq("closing the step unpins it", shows(), [false, "draft step"]);
        """)


def test_after_a_save_in_the_background_preview_waits_for_it(assert_js):
    """A 202 means the values are saved by a job: Preview and Save say Saving… until it is done, and then the chart loads the values just saved."""
    assert_js(STEP + """
        let jobDone = false;
        answers.save = ok({ status: "ACCEPTED", job: "job-1" }, 202);
        answers.jobStatus = () => jobDone ? ok({ status: "FINISHED" }) : ok({ status: "STARTED" }, 202);
        draftStep.drafts = drafts;
        handOver(42, drafts, "save");
        await new Promise((resolve) => setTimeout(resolve, 30));
        eq("saved, they are told to appear shortly", notes[0], ["Saved, values will appear shortly.", "success"]);
        eq("Preview and Save wait", draftStep.saving, [true]);
        check("while the job is asked about", calls.jobStatus.length > 1 && calls.jobStatus.every((job) => job === "job-1"), JSON.stringify(calls.jobStatus));
        eq("and the chart is not reloaded yet, as the values are not in", chart.reloads, 0);
        jobDone = true;
        await step.settled;
        eq("once the job is done, Preview and Save are back", draftStep.saving, [true, false]);
        eq("and the chart loads the values just saved", chart.reloads, 1);

        // A failed job is told, and Preview and Save are back too.
        answers.jobStatus = { ok: false, status: 422, body: { status: "FAILED", message: "Job job-2 failed." } };
        answers.save = ok({ status: "ACCEPTED", job: "job-2" }, 202);
        handOver(42, drafts, "save");
        await settle();
        await step.settled;
        eq("a failed job is told", notes.slice(-1), [["Saving failed: Job job-2 failed.", "error"]]);
        eq("and Preview and Save are back", draftStep.saving, [true, false, true, false]);

        // Saved directly (200), there is nothing to wait for.
        answers.save = ok({ status: "PROCESSED" });
        const asked = calls.jobStatus.length;
        handOver(42, drafts, "save");
        await settle();
        await step.settled;
        eq("a direct save asks about no job", [calls.jobStatus.length, draftStep.saving.length], [asked, 4]);
        eq("and reloads the chart at once", chart.reloads, 3);
        """)


def test_a_first_time_users_values_are_their_own_after_their_first_save(assert_js):
    """A user without a data source when the page loaded gets one with their first save: it is looked up, so the values just saved count as theirs."""
    assert_js(STEP + """
        answers.save = ok({ status: "ACCEPTED", job: "job-1" }, 202);
        answers.findOwnSource = ok(9);
        handOver(42, drafts);
        await settle();
        await click("confirm");
        await step.settled;
        eq("their data source is looked up once the save is done", [calls.findOwnSource.length, step.sourceId], [1, 9]);
        // The values just saved, under their new data source, and a meter's.
        answers.fetchBeliefs = () => beliefs({ 9: [80, 81, 82, 83], 3: [null, 10, null, null] });
        handOver(42, drafts.map((d) => ({ ...d, value: 90 })));
        await settle();
        eq("a new preview counts them as their own, and only the meter's value as another source's",
           [part("superseded").textContent, part("alongside").textContent], ["4", "1"]);
        check("so keeping them is offered", !part("existing-group").classList.contains("d-none"), "");
        handOver(42, []);
        await click("back");
        answers.save = ok({ status: "PROCESSED" });
        await step.saveAsIs(drafts);
        eq("once known, it is not looked up again", calls.findOwnSource.length, 1);
        """)
