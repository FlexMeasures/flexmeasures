"""Tests for flexmeasures/ui/static/js/fast-chart.js."""

import json

import pandas as pd
import pytest

from flexmeasures.data.models.charts.chart_types import CHARGE_POINT_CHART_NAMES


def test_visible_time_range_tracks_mouse_zoom(assert_js):
    """The visible time range follows mouse zoom and resets to the full domain."""
    assert_js("""
        import { visibleTimeRangeFromOption } from "/js/fast-chart.js";
        const option = {
            xAxis: [{type: "time", min: 0, max: 1000000}],
            dataZoom: [{start: 20, end: 30}],
        };
        const zoomed = visibleTimeRangeFromOption(option);
        eq("zoom start follows the mouse selection", zoomed.start.getTime(), 200000);
        eq("zoom end follows the mouse selection", zoomed.end.getTime(), 300000);

        option.dataZoom[0] = {start: 0, end: 100};
        const full = visibleTimeRangeFromOption(option);
        eq("unzoomed start is the date picker start", full.start.getTime(), 0);
        eq("unzoomed end is the date picker end", full.end.getTime(), 1000000);

        option.xAxis[0].type = "category";
        eq("a non-time chart falls back to the date picker", visibleTimeRangeFromOption(option), null);
    """)


# A chart as fast-chart.js lays one out: a 1200x400 canvas with one subplot and,
# beside it, a paginated legend of 13 sensors (the case reported in issue #2513).
SIDE_LEGEND_CHART = """
    const chart = (entries) => {
        const labels = [];
        for (let i = 0; i < entries; i++) {
            labels.push("consumption tariff (Supplier " + i + ", low voltage)");
        }
        return {
            grid: [{top: 66, height: 150, left: 70, right: 260}],
            legend: [{
                data: labels,
                type: "scroll",
                orient: "vertical",
                right: 8,
                top: 66,
                height: 150,
                textStyle: {fontSize: 16, width: 190, overflow: "truncate"},
            }],
            series: [{type: "line", data: []}],
            toolbox: [{feature: {}}],
        };
    };
    const plotRight = (exported) => exported.width - exported.option.grid[0].right;
"""


def test_export_legend_clears_the_plot(assert_js):
    """Every legend entry shows in an export, to the right of the plot (issue #2513)."""
    assert_js(SIDE_LEGEND_CHART + """
        import { buildExportOption } from "/js/fast-chart.js";
        const exported = buildExportOption(chart(13), 1200, 400);
        const legend = exported.option.legend[0];
        eq("the paginated legend becomes a plain one, so no entry is hidden", legend.type, "plain");
        check("the legend starts to the right of the plot", legend.left >= plotRight(exported),
              `legend at ${legend.left}, plot ends at ${plotRight(exported)}`);
        check("the canvas grows to make room for the legend", exported.width > 1200,
              `width ${exported.width}`);
        eq("the plot keeps its width", plotRight(exported) - exported.option.grid[0].left, 1200 - 260 - 70);
        eq("the exported chart keeps its height", exported.height, 400);
        """)


def test_export_legend_uses_the_full_band_beside_its_subplot(assert_js):
    """One subplot means the legend may run past the plot's height, into a single column."""
    assert_js(SIDE_LEGEND_CHART + """
        import { buildExportOption } from "/js/fast-chart.js";
        const exported = buildExportOption(chart(13), 1200, 400);
        const legend = exported.option.legend[0];
        eq("the legend starts level with its subplot", legend.top, 66);
        check("the legend may use the height below the plot too", legend.height > 150,
              `height ${legend.height}`);
        check("13 entries fit in one column", legend.height >= 13 * 25, `height ${legend.height}`);
        """)


def test_export_legend_shows_names_in_full(assert_js):
    """An image has no hover to reveal a truncated name, so the export shows them all."""
    assert_js(SIDE_LEGEND_CHART + """
        import { buildExportOption } from "/js/fast-chart.js";
        const exported = buildExportOption(chart(13), 1200, 400);
        eq("labels are no longer truncated", exported.option.legend[0].textStyle.overflow, "none");

        // ... except for a name so long that showing it would blow up the image.
        const long = chart(2);
        long.legend[0].data = ["x".repeat(400), "short"];
        const wide = buildExportOption(long, 1200, 400);
        eq("a very long name stays truncated", wide.option.legend[0].textStyle.overflow, "truncate");
        check("the exported image stays a sane width", wide.width < 1200 + 500,
              `width ${wide.width}`);
        """)


def test_export_leaves_a_legend_below_the_plots_alone(assert_js):
    """With legends below (the "keep legends below graphs" setting), the chart already fits them."""
    assert_js("""
        import { buildExportOption } from "/js/fast-chart.js";
        const option = {
            grid: [{top: 66, height: 150, left: 70, right: 30}],
            legend: [{data: ["a", "b"], type: "plain", orient: "vertical", left: 70, top: 300}],
            series: [{type: "line", data: []}],
        };
        const exported = buildExportOption(option, 1200, 500);
        eq("the canvas is not widened", exported.width, 1200);
        eq("the legend stays where it is", exported.option.legend[0].left, 70);
        eq("the plot keeps its margins", exported.option.grid[0].right, 30);
        """)


def test_export_hides_the_toolbox(assert_js):
    """The zoom/pan/save buttons are chrome, not part of the picture."""
    assert_js(SIDE_LEGEND_CHART + """
        import { buildExportOption } from "/js/fast-chart.js";
        const exported = buildExportOption(chart(3), 1200, 400);
        eq("the toolbox is hidden", exported.option.toolbox.show, false);
        eq("the background is opaque, so the image is not transparent",
           exported.option.backgroundColor, "#fff");
        eq("progressive rendering is off, so every series is drawn in one pass",
           exported.option.series[0].progressive, 0);
        """)


def test_belief_tooltip_compacts_and_expands_without_new_data(assert_js):
    """Compact belief tooltips keep essentials; the switch reveals provenance."""
    assert_js("""
        import { singlePointTooltip } from "/js/fast-chart.js";

        const meta = {
            sensorDescription: "Grid power (ID: 7)",
            sensorType: "power",
            unit: "kW",
            source: {
                id: 3,
                name: "Weather model",
                display_type: "forecaster",
                model: "LinearRegression",
                version: "2.0",
            },
        };
        const value = [Date.parse("2026-09-21T10:00:00Z"), 12.5, 3600000];
        const rowCount = (html) => (html.match(/<tr>/g) || []).length;

        const sensorCompact = singlePointTooltip(meta, value, {
            showSensor: false,
            fullBeliefInfo: false,
        });
        eq("sensor compact mode has value and time", rowCount(sensorCompact), 2);
        check("compact mode includes the exact value", sensorCompact.includes("12.5 kW"));
        check("compact mode includes time", sensorCompact.includes("Time and date"));
        check("sensor compact mode omits the redundant sensor", !sensorCompact.includes("Sensor"));
        check("compact mode omits provenance", !sensorCompact.includes("Horizon"));

        const assetCompact = singlePointTooltip(meta, value, {
            showSensor: true,
            fullBeliefInfo: false,
        });
        eq("asset compact mode adds the sensor", rowCount(assetCompact), 3);
        check("asset compact mode identifies the sensor", assetCompact.includes("Grid power (ID: 7)"));

        const assetFull = singlePointTooltip(meta, value, {
            showSensor: true,
            fullBeliefInfo: true,
        });
        eq("full asset mode restores all eight fields", rowCount(assetFull), 8);
        ["Horizon", "Source", "Type", "Model", "Version"].forEach((field) => {
            check(`full mode includes ${field}`, assetFull.includes(field));
        });

        const sensorFull = singlePointTooltip(meta, value, {
            showSensor: false,
            fullBeliefInfo: true,
        });
        eq("full sensor mode has seven fields", rowCount(sensorFull), 7);
        check("sensor identity stays omitted on its own page", !sensorFull.includes("Sensor"));
        """)


def test_charge_point_sessions_keep_their_own_tooltip(assert_js):
    """The belief preference does not break purpose-built session tooltips."""
    assert_js("""
        const originalMatchMedia = window.matchMedia;
        window.matchMedia = () => ({matches: true});
        const { buildChargePointSessionsOption } = await import("/js/fast-chart.js?sessions-touch");
        window.matchMedia = originalMatchMedia;

        const container = document.createElement("div");
        container.id = "sessions-chart";
        document.body.appendChild(container);
        const eventStart = Date.parse("2026-09-21T10:00:00Z");
        const sensor = (name) => ({
            id: name === "arrival" ? 1 : 2,
            name,
            unit: "s",
            asset_id: 4,
            asset_description: "Charger 4",
        });
        const option = buildChargePointSessionsOption("sessions-chart", [
            {sensor: sensor("arrival"), event_start: eventStart, event_value: eventStart},
            {sensor: sensor("departure"), event_start: eventStart, event_value: eventStart + 3600000},
        ], {groupSpec: [], datasetName: "sessions", isSensorPage: false, chargePointChart: CHARGE_POINT_CHART_NAMES});

        check("the session chart renders", option.series.length >= 2);
        const session = option.series.find((series) => series.tooltip && series.tooltip.formatter);
        const tooltip = session.tooltip.formatter({dataIndex: 0});
        check("session start stays visible", tooltip.includes("Arrival"));
        check("session end stays visible", tooltip.includes("Departure"));
        check("session asset stays visible", tooltip.includes("Charger 4"));
        """.replace("CHARGE_POINT_CHART_NAMES", json.dumps(CHARGE_POINT_CHART_NAMES)))


# Loads the vendored ECharts library into a JS test page, as the app does before fast-chart.js renders.
LOAD_ECHARTS = """
        await new Promise((resolve, reject) => {
            const script = document.createElement("script");
            script.src = "/vendor/echarts.min.js";
            script.onload = resolve;
            script.onerror = () => reject(new Error("could not load ECharts"));
            document.head.appendChild(script);
        });
"""


def test_hovering_anywhere_over_a_session_shows_its_tooltip(
    assert_js, echarts_available
):
    """Hovering anywhere over a session, on any of its layers or just beside them, shows one tooltip for the whole session.

    A line series answers hover only through its symbols, and those are spaced in time,
    so this drives the real ECharts library with real mouse events, including after zooming in.
    """
    assert_js(LOAD_ECHARTS + """
        const { renderFastChart } = await import("/js/fast-chart.js?sessions-hover");

        const container = document.createElement("div");
        container.id = "sessions-hover";
        container.style.cssText = "width: 1000px; height: 500px;";
        document.body.appendChild(container);
        const start = Date.parse("2026-09-21T10:00:00Z");
        const hour = 3600000;
        const sensor = (name, id) => ({id, name, unit: "s", asset_id: 4, asset_description: "Charger 4"});
        const rows = [
            ["arrival", 0], ["departure", 5], ["plug in", 0.5], ["plug out", 4.5], ["start charging", 1], ["stop charging", 4],
        ].map(([name, offset], i) => ({sensor: sensor(name, i + 1), event_start: start, event_value: start + offset * hour}));
        renderFastChart("sessions-hover", rows, {
            groupSpec: [], datasetName: "sessions", isSensorPage: false,
            chartType: "charge-point-sessions", chargePointChart: {sessionsTitle: "Sessions"},
        });
        const chart = echarts.getInstanceByDom(container);

        const hoverAt = async (hours, pixelsBelow) => {
            const [x, y] = chart.convertToPixel({xAxisIndex: 0, yAxisIndex: 0}, [start + hours * hour, 0]);
            const rect = container.getBoundingClientRect();
            const init = {clientX: rect.left + x, clientY: rect.top + y + pixelsBelow, bubbles: true};
            const target = container.querySelector("canvas");
            target.dispatchEvent(new MouseEvent("mousemove", init));
            target.dispatchEvent(new MouseEvent("mousemove", {...init, clientX: init.clientX + 1}));
            await new Promise((resolve) => setTimeout(resolve, 300));
            const shown = [...container.querySelectorAll("div")].filter((el) => el.style.display === "block");
            const text = shown.map((el) => el.textContent).join(" ");
            chart.dispatchAction({type: "hideTip"});
            await new Promise((resolve) => setTimeout(resolve, 200));
            return text;
        };
        const lists = (label, text) => {
            for (const name of ["Arrival", "Plug-in", "Start charging", "Stop charging", "Plug-out", "Departure", "Charger 4"]) {
                check(label + ": lists " + name, text.includes(name), text);
            }
        };

        lists("on the charging bar", await hoverAt(2.5, 0));
        lists("on the arrival bar, outside the charging bar", await hoverAt(4.8, 0));
        lists("beside the bars", await hoverAt(2.5, 6));
        check("well off the session, no tooltip", (await hoverAt(2.5, 60)) === "");

        // Zoomed in, a long session spans many times the chart's width.
        chart.dispatchAction({type: "dataZoom", dataZoomIndex: 0, startValue: start + 2.4 * hour, endValue: start + 2.6 * hour});
        await new Promise((resolve) => setTimeout(resolve, 300));
        lists("zoomed in", await hoverAt(2.5, 0));
    """)


def test_zooming_keeps_sessions_and_rescales_the_companion_subplots(
    assert_js, echarts_available
):
    """Zooming into the middle of a session keeps it, and zooming still rescales the companion subplots' y-axes.

    Dropping nothing on zoom keeps the sessions but leaves a companion subplot's axis fitted to data that is no longer shown,
    so its line lies flat along the bottom; the zoom has to filter, while still keeping a segment whose two ends are both out of view.
    """
    assert_js(LOAD_ECHARTS + """
        const { renderFastChart } = await import("/js/fast-chart.js?sessions-zoom");

        const container = document.createElement("div");
        container.id = "sessions-zoom";
        container.style.cssText = "width: 1000px; height: 700px;";
        document.body.appendChild(container);
        const start = Date.parse("2026-09-21T10:00:00Z");
        const hour = 3600000;
        const sessionSensor = (name, id) => ({id, name, unit: "s", asset_id: 4, asset_description: "Charger 4"});
        const power = {id: 99, name: "charge points power", unit: "kW", asset_id: 1};
        const rows = [
            ["arrival", 0], ["departure", 10],
        ].map(([name, offset], i) => ({sensor: sessionSensor(name, i + 1), event_start: start, event_value: start + offset * hour}));
        // 1000 kW in the first half of the day, about 30 kW in the second half.
        for (let i = 0; i < 24; i++) {
            rows.push({sensor: power, source: {id: 1, name: "s"}, event_start: start + i * hour, event_value: i < 12 ? 1000 : 30 + (i % 5), belief_horizon: 0});
        }
        const names = {sessionsTitle: "Sessions", companionTitles: ["Power flow by type"], powerFlowTitle: "Power flow by type", powerSensorName: "charge points power"};
        renderFastChart("sessions-zoom", rows, {
            groupSpec: [{title: "Power flow by type", "sensor-ids": [99]}], datasetName: "sessions", isSensorPage: false,
            chartType: "charge-point-sessions", chargePointChart: names,
        });
        const chart = echarts.getInstanceByDom(container);
        const zoomTo = async (fromHour, toHour) => {
            chart.dispatchAction({type: "dataZoom", dataZoomIndex: 0, startValue: start + fromHour * hour, endValue: start + toHour * hour});
            await new Promise((resolve) => setTimeout(resolve, 300));
        };
        // Two ends, and the point that separates the session from the next one.
        const sessionPoints = () => {
            const counts = [];
            chart.getModel().eachSeries((series) => {
                if (series.subType === "line" && series.get("name") === "Charger 4") counts.push(series.getData().count());
            });
            return counts;
        };
        const powerAxisMax = () => chart.getModel().getComponent("yAxis", 1).axis.scale.getExtent()[1];

        await zoomTo(4, 5);
        check("zoomed into the middle of the session, it is still drawn", sessionPoints().length > 0 && sessionPoints().every((n) => n === 3), JSON.stringify(sessionPoints()));
        await zoomTo(14, 22);
        check("zoomed into the low second half, the power axis rescales to it", powerAxisMax() < 100, "axis max " + powerAxisMax());

        // Highlighting an asset from the legend thickens its sessions and dims the others.
        const visibleLine = chart.getOption().series.find((series) => series.type === "line" && series.name === "Charger 4");
        eq("a session line takes part in highlighting", visibleLine.emphasis.focus, "series");
    """)


def test_many_sessions_share_a_few_series_and_stay_apart(assert_js, echarts_available):
    """However many sessions a charger has, the chart draws them with a few series, as ECharts slows down with each series.

    The sessions sharing a series are still separate: no line joins one to the next, also when zoomed in,
    and hovering each of them shows its own tooltip.
    """
    assert_js(
        LOAD_ECHARTS + """
        const { renderFastChart } = await import("/js/fast-chart.js?sessions-many");

        const container = document.createElement("div");
        container.id = "sessions-many";
        container.style.cssText = "width: 1000px; height: 500px;";
        document.body.appendChild(container);
        const start = Date.parse("2026-09-21T10:00:00Z");
        const hour = 3600000;
        const count = 50;
        const rows = [];
        // A 6-hour session every 10 hours.
        for (let i = 0; i < count; i++) {
            for (const [id, name, offset] of [[1, "arrival", 0], [2, "departure", 6]]) {
                const sensor = {id, name, unit: "s", asset_id: 4, asset_description: "Charger 4"};
                rows.push({sensor, event_start: start + i * 10 * hour, event_value: start + (i * 10 + offset) * hour});
            }
        }
        renderFastChart("sessions-many", rows, {
            groupSpec: [], datasetName: "sessions", isSensorPage: false,
            chartType: "charge-point-sessions", chargePointChart: {sessionsTitle: "Sessions"},
        });
        const chart = echarts.getInstanceByDom(container);
        eq("one series for the lines and one for the hover areas", chart.getOption().series.length, 2);

        // The stretches of line drawn, as the runs of points that are laid out on the canvas.
        const stretches = () => {
            const points = chart.getModel().getSeriesByIndex(0).getData().getLayout("points");
            const lengths = [];
            let length = 0;
            for (let i = 0; i < points.length; i += 2) {
                if (isNaN(points[i]) || isNaN(points[i + 1])) { lengths.push(length); length = 0; }
                else { length += 1; }
            }
            if (length > 0) lengths.push(length);
            return lengths;
        };
        eq("each session is a line of its own", stretches(), new Array(count).fill(2));

        chart.dispatchAction({type: "dataZoom", dataZoomIndex: 0, startValue: start + 102 * hour, endValue: start + 124 * hour});
        await new Promise((resolve) => setTimeout(resolve, 300));
        eq("zoomed in, the three sessions in view are still apart", stretches(), [2, 2, 2]);

        const tooltipAt = async (time) => {
            const [x, y] = chart.convertToPixel({xAxisIndex: 0, yAxisIndex: 0}, [time, 0]);
            const rect = container.getBoundingClientRect();
            const canvas = container.querySelector("canvas");
            for (const dx of [0, 1]) {
                canvas.dispatchEvent(new MouseEvent("mousemove", {clientX: rect.left + x + dx, clientY: rect.top + y, bubbles: true}));
            }
            await new Promise((resolve) => setTimeout(resolve, 400));
            const tooltip = [...container.children].find((el) => el.tagName === "DIV" && el.innerText.includes("Arrival"));
            return tooltip && getComputedStyle(tooltip).visibility !== "hidden" && getComputedStyle(tooltip).opacity !== "0" ? tooltip.innerText : "";
        };
        const first = await tooltipAt(start + 105 * hour);
        const second = await tooltipAt(start + 113 * hour);
        // Of the 11th session (from hour 100) and the 12th (from hour 110).
        check("a session's tooltip shows its own arrival", first.includes("14:00"), first);
        check("the next session shows another tooltip", second !== "" && second !== first, second);
    """,
        timezone="UTC",
    )


def test_hovering_a_session_highlights_no_other_charger(assert_js, echarts_available):
    """Hovering a session, or between two sessions, highlights no other charger, while the ruler still highlights the power point below it.

    The ruler highlights the point nearest in time on every linked subplot,
    and in the sessions subplot that is often a point of another charger's session.
    """
    assert_js(LOAD_ECHARTS + """
        const { renderFastChart } = await import("/js/fast-chart.js?sessions-emphasis");

        const container = document.createElement("div");
        container.id = "sessions-emphasis";
        container.style.cssText = "width: 1000px; height: 700px;";
        document.body.appendChild(container);
        const start = Date.parse("2026-09-21T10:00:00Z");
        const hour = 3600000;
        const rows = [];
        let id = 1;
        // Charger 5's session starts an hour later, so its points are the nearest in time while hovering Charger 4's.
        for (const [asset, description, delay] of [[4, "Charger 4", 0], [5, "Charger 5", 1]]) {
            for (const [name, offset] of [["arrival", 0], ["departure", 5], ["plug in", 0.5], ["plug out", 4.5], ["start charging", 1], ["stop charging", 4]]) {
                const sensor = {id: id++, name, unit: "s", asset_id: asset, asset_description: description};
                rows.push({sensor, event_start: start, event_value: start + (offset + delay) * hour});
            }
        }
        const power = {id: 99, name: "charge points power", unit: "kW", asset_id: 1};
        for (let i = 0; i < 24; i++) {
            rows.push({sensor: power, source: {id: 1, name: "s"}, event_start: start + i * hour / 2, event_value: 50 + i, belief_horizon: 0});
        }
        const names = {sessionsTitle: "Sessions", companionTitles: ["Power flow by type"], powerFlowTitle: "Power flow by type", powerSensorName: "charge points power"};
        renderFastChart("sessions-emphasis", rows, {
            groupSpec: [{title: "Power flow by type", "sensor-ids": [99]}], datasetName: "sessions", isSensorPage: false,
            chartType: "charge-point-sessions", chargePointChart: names,
        });
        const chart = echarts.getInstanceByDom(container);
        const series = chart.getOption().series;
        const highlighted = new Set();
        chart.on("highlight", (event) => {
            for (const item of event.batch || [event]) {
                if (item.seriesIndex != null) highlighted.add(series[item.seriesIndex].name);
            }
        });

        const [x, y] = chart.convertToPixel({xAxisIndex: 0, yAxisIndex: 0}, [start + 2.5 * hour, 0]);
        const rect = container.getBoundingClientRect();
        const canvas = container.querySelector("canvas");
        for (const dx of [0, 1]) {
            canvas.dispatchEvent(new MouseEvent("mousemove", {clientX: rect.left + x + dx, clientY: rect.top + y, bubbles: true}));
        }
        await new Promise((resolve) => setTimeout(resolve, 400));

        const highlightedNames = [...highlighted].join(", ");
        check("hovering Charger 4's session leaves Charger 5's alone", !highlighted.has("Charger 5"), highlightedNames);
        check("the ruler still highlights the power point below", highlighted.has("charge points power"), highlightedNames);

        // Halfway between the rows of the two chargers, where there is no session.
        highlighted.clear();
        const nextY = chart.convertToPixel({xAxisIndex: 0, yAxisIndex: 0}, [start + 2.5 * hour, 1])[1];
        for (const dx of [2, 3]) {
            canvas.dispatchEvent(new MouseEvent("mousemove", {clientX: rect.left + x + dx, clientY: rect.top + (y + nextY) / 2, bubbles: true}));
        }
        await new Promise((resolve) => setTimeout(resolve, 400));
        check("between two sessions, neither is highlighted", ![...highlighted].some((name) => name.startsWith("Charger")), [...highlighted].join(", "));
    """)


def test_a_tooltip_describes_only_the_subplot_under_the_pointer(
    assert_js, echarts_available
):
    """The ruler is linked across subplots, but a tooltip never shows another subplot's point.

    ECharts reports the points of every linked subplot at the ruler's time,
    so with the pointer in the sessions subplot the power subplot's point arrives at the formatter too.
    """
    assert_js(LOAD_ECHARTS + """
        const { renderFastChart } = await import("/js/fast-chart.js?subplot-tooltip");

        const container = document.createElement("div");
        container.id = "subplot-tooltip";
        container.style.cssText = "width: 1000px; height: 700px;";
        document.body.appendChild(container);
        const start = Date.parse("2026-09-21T10:00:00Z");
        const hour = 3600000;
        const sessionSensor = (name, id) => ({id, name, unit: "s", asset_id: 4, asset_description: "Charger 4"});
        const power = {id: 99, name: "charge points power", unit: "kW", asset_id: 1};
        const rows = [
            ["arrival", 0], ["departure", 5],
        ].map(([name, offset], i) => ({sensor: sessionSensor(name, i + 1), event_start: start, event_value: start + offset * hour}));
        for (let i = 0; i < 12; i++) {
            rows.push({sensor: power, source: {id: 1, name: "s"}, event_start: start + i * hour / 2, event_value: 50 + i, belief_horizon: 0});
        }
        const names = {sessionsTitle: "Sessions", companionTitles: ["Power flow by type"], powerFlowTitle: "Power flow by type", powerSensorName: "charge points power"};
        renderFastChart("subplot-tooltip", rows, {
            groupSpec: [{title: "Power flow by type", "sensor-ids": [99]}], datasetName: "sessions", isSensorPage: false,
            chartType: "charge-point-sessions", chargePointChart: names,
        });
        const chart = echarts.getInstanceByDom(container);
        const formatter = chart.getOption().tooltip[0].formatter;
        const powerIndex = chart.getOption().series.findIndex((series) => series.xAxisIndex === 1);
        check("the power subplot has a series", powerIndex >= 0);
        const powerPoint = [{seriesIndex: powerIndex, dataIndex: 3, value: [start + 1.5 * hour, 53], axisValue: start + 1.5 * hour}];

        const movePointerTo = async (axisIndex, y) => {
            const [x, py] = chart.convertToPixel({xAxisIndex: axisIndex, yAxisIndex: axisIndex}, [start + 1.5 * hour, y]);
            const rect = container.getBoundingClientRect();
            const canvas = container.querySelector("canvas");
            for (const dx of [0, 1]) {
                canvas.dispatchEvent(new MouseEvent("mousemove", {clientX: rect.left + x + dx, clientY: rect.top + py, bubbles: true}));
            }
            await new Promise((resolve) => setTimeout(resolve, 100));
        };

        await movePointerTo(0, 0);
        eq("with the pointer in the sessions subplot, the power point stays out", formatter(powerPoint), "");
        await movePointerTo(1, 53);
        check("with the pointer in the power subplot, its point is described", formatter(powerPoint).includes("charge points power"), formatter(powerPoint));
    """)


def test_annotation_hover_survives_canvas_exit_and_pin(assert_js):
    """Pinned text stays stable while hovered text occupies a separate row."""
    assert_js("""
        import { normalizeAnnotations, wireAnnotationHover } from "/js/fast-chart.js";

        const canvasHandlers = {};
        const chartHandlers = {};
        const patches = [];
        const container = document.createElement("div");
        const canvas = document.createElement("canvas");
        const tooltip = document.createElement("div");
        container.appendChild(canvas);
        container.appendChild(tooltip);
        document.body.appendChild(container);
        container.getBoundingClientRect = () => ({left: 20, top: 30});
        canvas.getBoundingClientRect = () => ({left: 35, top: 50});
        const move = (target, x) => target.dispatchEvent(
            new MouseEvent("mousemove", {bubbles: true, clientX: x + 35, clientY: 60})
        );
        const zr = {
            on: (name, handler) => { canvasHandlers[name] = handler; },
            off: (name) => { delete canvasHandlers[name]; },
        };
        const chart = {
            getZr: () => zr,
            getDom: () => container,
            containPixel: (_grid, [x, y]) => x >= 0 && x < 200 && y >= 0 && y < 100,
            convertFromPixel: (_axis, x) => x,
            convertToPixel: (_axis, x) => x,
            setOption: (patch) => patches.push(patch),
            on: (name, handler) => { chartHandlers[name] = handler; },
            off: (name) => { delete chartHandlers[name]; },
        };
        const instance = {
            chart,
            replayTime: null,
            _annotCtx: {
                annotations: normalizeAnnotations([
                    {
                        start: 0,
                        end: 10,
                        belief_time: 5,
                        content: ["Pinned", "note"],
                        source: "Test source",
                        type: "label",
                    },
                    {start: 10, end: 20, content: "Hovered note", type: "label"},
                    {start: 150, end: 170, content: "Far note", type: "label"},
                ]),
                grids: [{
                    seriesIndex: 0,
                    toleranceMs: 1,
                    labelTop: 100,
                    labelLeft: 0,
                    labelRight: 200,
                }],
            },
        };
        const shown = (label) => label.style.display === "inline-block";

        wireAnnotationHover(instance);
        const pinLabel = container.querySelector('[data-annotation-label="pin"]');
        const hoverLabel = container.querySelector('[data-annotation-label="hover"]');
        move(canvas, 5);
        check("hover shows the annotation", shown(hoverLabel));
        eq("multiline content stays in one stable row", hoverLabel.textContent, "Pinned · note");
        check("the full multiline content remains available",
              hoverLabel.title.startsWith("Pinned\\nnote\\n"), hoverLabel.title);
        check("the annotation context is available on label hover",
              hoverLabel.title.includes("Source: Test source") &&
              hoverLabel.title.includes("Belief time: ") &&
              hoverLabel.title.includes("Start: ") &&
              hoverLabel.title.includes("End: "), hoverLabel.title);
        eq("the label accounts for the padded canvas origin", hoverLabel.style.left, "15px");
        eq("the label accounts for the canvas's vertical offset", hoverLabel.style.top, "120px");
        check("canvas annotation labels stay disabled",
              !patches.at(-1).series[0].markArea.data[0][0].label.show);
        const patchCount = patches.length;
        move(canvas, 6);
        eq("movement within one annotation does not redraw it", patches.length, patchCount);
        move(tooltip, 6);
        check("moving across the HTML tooltip keeps the annotation", shown(hoverLabel));

        container.dispatchEvent(new MouseEvent("mouseleave"));
        check("leaving the chart clears an unpinned annotation", !shown(hoverLabel));

        canvasHandlers.click({offsetX: 5, offsetY: 10});
        container.dispatchEvent(new MouseEvent("mouseleave"));
        check("the annotation stays visible after a click and pointer exit", shown(pinLabel));
        eq("the pin has the clicked content", pinLabel.textContent, "Pinned · note");
        const pinnedPosition = pinLabel.style.cssText;

        move(canvas, 15);
        check("the pin remains visible while another annotation is hovered", shown(pinLabel));
        eq("hover does not rewrite or move the pinned label", pinLabel.style.cssText, pinnedPosition);
        eq("the second annotation is also visible", hoverLabel.textContent, "Hovered note");
        check("the two labels occupy separate rows", pinLabel.style.top !== hoverLabel.style.top,
              `${pinLabel.style.top} and ${hoverLabel.style.top}`);

        move(canvas, 155);
        eq("labels that do not overlap share one row", hoverLabel.style.top, pinLabel.style.top);
        chartHandlers.datazoom();
        eq("zoom keeps the pin in its stable row", pinLabel.style.cssText, pinnedPosition);

        canvasHandlers.click({offsetX: 250, offsetY: 150});
        check("clicking outside releases the pin", !shown(pinLabel));

        wireAnnotationHover(instance);
        check("rewiring removes the old label nodes", !pinLabel.isConnected && !hoverLabel.isConnected);
        eq("rewiring creates exactly one stable pair", container.querySelectorAll(
            "[data-annotation-label]"
        ).length, 2);
        """)


def test_bar_interval_of_a_daily_sensor_with_one_data_point(assert_js):
    """A bar stands for one event resolution, also when the series holds a single point (issue #2454).

    ECharts would otherwise derive the width from the spacing between points, of which a single point has none.
    """
    assert_js("""
        import { barIntervalMs } from "/js/fast-chart.js";
        const daily = {eventResolutionSec: 86400, eventStarts: [Date.UTC(2030, 0, 15)]};
        eq("one point of a daily sensor still spans a day", barIntervalMs(daily), 86400000);
        const quarterly = {eventResolutionSec: 900, eventStarts: [Date.UTC(2030, 0, 15)]};
        eq("one point of a 15-minute sensor spans 15 minutes", barIntervalMs(quarterly), 900000);
        """)


def test_bar_interval_falls_back_to_the_event_spacing(assert_js):
    """Instantaneous sensors and legacy data without a resolution fall back to the spacing between events."""
    assert_js("""
        import { barIntervalMs } from "/js/fast-chart.js";
        const day = 24 * 3600 * 1000;
        const starts = [Date.UTC(2030, 0, 14), Date.UTC(2030, 0, 15), Date.UTC(2030, 0, 16)];
        eq("an instantaneous sensor falls back to the spacing", barIntervalMs({eventResolutionSec: 0, eventStarts: starts}), day);
        eq("legacy data without a resolution falls back too", barIntervalMs({eventResolutionSec: null, eventStarts: starts}), day);
        eq("a single point without a resolution falls back to an hour", barIntervalMs({eventResolutionSec: 0, eventStarts: [0]}), 3600000);
        """)


def test_bar_width_covers_exactly_one_interval(assert_js):
    """The width is picked so that the bar covers one interval on the axis ECharts ends up drawing.

    ECharts widens a bar chart's axis by the width of its widest bar, so the width has to account for that widening.
    """
    assert_js("""
        import { barWidthPx } from "/js/fast-chart.js";
        const day = 24 * 3600 * 1000;
        // The sensor page from issue #2454: a daily sensor shown over three days, in a 900 px wide grid.
        const width = barWidthPx(day, 3 * day, 900);
        eq("a day of a three-day window is a quarter of the widened axis", width, 225);
        // ECharts widens the 3-day axis by that bar width, to 4 days, on which 225 px is exactly one day.
        eq("the bar then covers exactly one day", (width * 4 * day) / 900, day);
        // The other extreme, dense data: two days hold 192 fifteen-minute bars, and the widened axis holds one more.
        // So a bar is 900 / 193 = 4.66 px.
        eq("a 15-minute bar of a two-day window is a sliver", +barWidthPx(900000, 2 * day, 900).toFixed(2), 4.66);
        """)


def test_bar_width_stays_within_bounds(assert_js):
    """Degenerate inputs yield no width at all, and a bar never shrinks away or exceeds the grid."""
    assert_js("""
        import { barWidthPx } from "/js/fast-chart.js";
        const day = 24 * 3600 * 1000;
        eq("an unknown interval yields no width", barWidthPx(0, 3 * day, 900), null);
        eq("an empty window yields no width", barWidthPx(day, 0, 900), null);
        eq("a collapsed grid yields no width", barWidthPx(day, 3 * day, 0), null);
        check("a bar much narrower than a pixel still shows", barWidthPx(60000, 365 * day, 900) === 1);
        check("a bar wider than the window stays inside the grid", barWidthPx(day, 60000, 900) < 900);
        """)


def test_a_bar_reports_the_event_it_covers(assert_js):
    """A bar is drawn over the resolution following its event start, and its tooltip reports that start.

    The bar is plotted half a resolution late to get there, so the lookup takes that offset back out.
    Without that, a bar whose neighbour sits closer than half a resolution — irregularly spaced data, such as a sensor whose resolution changed — would report its neighbour's event.
    """
    assert_js("""
        import { nearestRealPoint } from "/js/fast-chart.js";
        const day = 24 * 3600 * 1000;
        const midnight = Date.UTC(2030, 0, 15);
        const six = midnight + 6 * 3600 * 1000;
        // The event values are a plain 1 and 2, because this lookup is about time alone:
        // every check below reads the event start ([0]) of the point that comes back, and never its value.
        const meta = {points: [[midnight, 1, 0], [six, 2, 0]], xOffsetMs: day / 2};
        eq("the first bar reports its own event", nearestRealPoint(meta, [midnight + day / 2, 1])[0], midnight);
        eq("the second bar reports its own event", nearestRealPoint(meta, [six + day / 2, 2])[0], six);
        const line = {points: [[midnight, 1, 0]]};
        eq("a series drawn on its event starts is looked up as it is", nearestRealPoint(line, [midnight, 1])[0], midnight);
        """)


def test_only_events_reaching_past_the_window_draw_bars_over_their_events(assert_js):
    """Bars are drawn over their events only when an event reaches past the window, which ECharts bars cannot show."""
    assert_js("""
        import { barsReachPastWindow, withSegmentEnds } from "/js/fast-chart.js";
        const hour = 3600000;
        const day = 24 * hour;
        const start = Date.UTC(2026, 11, 28);
        const shownWindow = {start, end: start + 7 * day};
        const hourly = [[start, 1], [start + 7 * day - hour, 2]];
        eq("hourly events inside the window fit", barsReachPastWindow(hourly, hour, shownWindow), false);
        eq("a yearly event starting before the window does not", barsReachPastWindow([[Date.UTC(2026, 0, 1), 1]], 366 * day, shownWindow), true);
        eq("nor does the last daily event of a window cut short", barsReachPastWindow([[start + 6.5 * day, 1]], day, shownWindow), true);
        eq("without a window, bars are drawn as before", barsReachPastWindow([[0, 1]], 366 * day, undefined), false);
        eq("each point carries the x of the next and of the previous, and the last and first their own",
           withSegmentEnds([[1, 10, 0], [2, 20], [5, 30, 0]]), [[1, 10, 0, 2, 1], [2, 20, null, 5, 1], [5, 30, 0, 5, 2]]);
        """)


# A sensor with yearly events, one starting before the window, viewed over a window crossing into the next event.
YEARLY_EVENTS = """
        const day = 24 * 3600000;
        const first = Date.parse("2026-01-01T00:00:00Z");
        const second = Date.parse("2027-01-01T00:00:00Z");
        const shownWindow = {start: Date.parse("2026-12-28T00:00:00Z"), end: Date.parse("2027-01-04T00:00:00Z")};
        const rows = [[first, 10], [second, 20]].map(([t, value]) => ({
            event_start: t, event_value: value, belief_horizon: 0, belief_time: t,
            sensor: {id: 1, name: "Tariff", unit: "EUR/MWh", event_resolution: 366 * 86400},
            source: {id: 1, name: "Supplier", type: "other"},
        }));
        const render = (id, chartType) => {
            const container = document.createElement("div");
            container.id = id;
            container.style.cssText = "width: 1000px; height: 500px;";
            document.body.appendChild(container);
            renderFastChart(id, rows, {chartType, groupSpec: [], isSensorPage: true, datasetName: "tariff", timeWindow: shownWindow});
            return echarts.getInstanceByDom(container);
        };
        const zoomTo = async (chart, from, until) => {
            chart.dispatchAction({type: "dataZoom", dataZoomIndex: 0, startValue: from, endValue: until});
            await new Promise((resolve) => setTimeout(resolve, 300));
        };
        // The event starts left in the data series once the zoom has filtered it.
        const shownStarts = (chart, offsetMs) => {
            const data = chart.getModel().getSeriesByIndex(0).getData();
            const starts = [];
            for (let i = 0; i < data.count(); i++) starts.push(new Date(data.get(data.mapDimension("x"), i) - offsetMs).toISOString().slice(0, 10));
            return starts;
        };
        const xPixel = (chart, t) => chart.convertToPixel({xAxisIndex: 0}, t);
"""


def test_yearly_bars_crossing_the_window_are_both_drawn(assert_js, echarts_available):
    """Each yearly bar shows over the part of its event inside the window, also once zoomed into the middle of one.

    An ECharts bar is centred on its x value, so the zoom dropped both bars, whose middles lie months outside the window,
    and the axis was widened by a bar's width, to a year.
    """
    assert_js(
        LOAD_ECHARTS
        + """
        const { renderFastChart } = await import("/js/fast-chart.js?yearly-bars");
    """
        + YEARLY_EVENTS
        + """
        const chart = render("yearly-bars", "bar-chart");
        const xExtent = chart.getModel().getComponent("xAxis", 0).axis.scale.getExtent();
        eq("the axis spans the window, not a year", xExtent, [shownWindow.start, shownWindow.end]);
        const half = 183 * day;
        eq("both events are drawn", shownStarts(chart, half), ["2026-01-01", "2027-01-01"]);
        const data = chart.getModel().getSeriesByIndex(0).getData();
        const bar = (i) => {
            const el = data.getItemGraphicEl(i);
            return el ? [Math.round(el.shape.x), Math.round(el.shape.x + el.shape.width)] : null;
        };
        // 366 days from the start of 2026 is the 2nd of January 2027.
        const [left, right, firstEnd, newYear] = [shownWindow.start, shownWindow.end, first + 366 * day, second].map((t) => Math.round(xPixel(chart, t)));
        eq("the first bar runs from the window's start to the end of its event", bar(0), [left, firstEnd]);
        eq("the second bar runs from the new year to the window's end", bar(1), [newYear, right]);

        await zoomTo(chart, Date.parse("2026-12-29T00:00:00Z"), Date.parse("2026-12-30T00:00:00Z"));
        eq("zoomed into the middle of the first event, it is still drawn", shownStarts(chart, half), ["2026-01-01"]);
        """
    )


@pytest.mark.parametrize(
    "calendar, starts",
    [
        ({"months": 1, "days": 0}, ["2026-01-01", "2026-02-01", "2026-03-01"]),
        ({"months": 0, "days": 1}, ["2026-03-28", "2026-03-29", "2026-03-30"]),
    ],
)
def test_bars_of_calendar_months_and_days_touch(
    assert_js, echarts_available, calendar, starts
):
    """Each bar runs until the next one starts, without a gap or an overlap, although not all months and days last equally long."""
    midnights = pd.DatetimeIndex(starts).tz_localize("Europe/Amsterdam")
    end = midnights[-1] + pd.DateOffset(**calendar)
    rows = [
        {
            "event_start": int(start.timestamp() * 1000),
            "event_value": 10 + i,
            "belief_horizon": 0,
            "sensor": {
                "id": 1,
                "name": "Energy",
                "unit": "kWh",
                "event_resolution": 2629746 if calendar["months"] else 86400,
                "calendar": {**calendar, "timezone": "Europe/Amsterdam"},
            },
            "source": {"id": 1, "name": "Meter", "type": "other"},
        }
        for i, start in enumerate(midnights)
    ]
    assert_js(
        LOAD_ECHARTS
        + f"""
        const rows = {json.dumps(rows)};
        const end = {int(end.timestamp() * 1000)};
    """
        + """
        const { renderFastChart } = await import("/js/fast-chart.js?calendar-bars");
        const container = document.createElement("div");
        container.id = "calendar-bars";
        container.style.cssText = "width: 1000px; height: 500px;";
        document.body.appendChild(container);
        const timeWindow = {start: rows[0].event_start, end: end};
        renderFastChart("calendar-bars", rows, {chartType: "bar-chart", groupSpec: [], isSensorPage: true, datasetName: "energy", timeWindow});
        const chart = echarts.getInstanceByDom(container);
        const data = chart.getModel().getSeriesByIndex(0).getData();
        const at = (t) => chart.convertToPixel({xAxisIndex: 0}, t).toFixed(1);
        const edges = [...rows.map((row) => row.event_start), end];
        rows.forEach((row, i) => {
            const shape = data.getItemGraphicEl(i).shape;
            eq(`bar ${i} runs from the start of its event until the next one starts`,
               [shape.x.toFixed(1), (shape.x + shape.width).toFixed(1)], [at(edges[i]), at(edges[i + 1])]);
        });
        """
    )


def test_a_step_line_keeps_an_event_starting_before_the_window(
    assert_js, echarts_available
):
    """A step line starts at the window's edge with the event running across it, also once zoomed into the middle of that event.

    The zoom dropped the point the line starts from, whenever that point lies before the view,
    so the line only began at the next event.
    """
    assert_js(
        LOAD_ECHARTS
        + """
        const { renderFastChart } = await import("/js/fast-chart.js?yearly-line");
    """
        + YEARLY_EVENTS
        + """
        const chart = render("yearly-line", "line");
        check("the line starts from the first event", shownStarts(chart, 0).includes("2026-01-01"), JSON.stringify(shownStarts(chart, 0)));
        await zoomTo(chart, Date.parse("2026-12-29T00:00:00Z"), Date.parse("2026-12-30T00:00:00Z"));
        check("zoomed into the middle of the first event, the line still crosses the view",
              shownStarts(chart, 0).includes("2026-01-01"), JSON.stringify(shownStarts(chart, 0)));
        // ECharts draws a line only between points it keeps, so the point ending that stretch must stay too.
        const kept = chart.getModel().getSeriesByIndex(0).getData();
        const xs = [...Array(kept.count()).keys()].map((i) => kept.get(kept.mapDimension("x"), i));
        check("and it is drawn from the left edge to the right edge",
              xs.length >= 2 && Math.min(...xs) <= Date.parse("2026-12-29T00:00:00Z") && Math.max(...xs) >= Date.parse("2026-12-30T00:00:00Z"),
              JSON.stringify(xs.map((x) => new Date(x).toISOString())));
        """
    )


def test_selected_range_from_brush_areas(assert_js):
    """A range drawn with the select tool is read from the brush, in either drawing direction."""
    assert_js("""
        import { selectedRangeFromBrushAreas } from "/js/fast-chart.js";
        const range = selectedRangeFromBrushAreas([{brushType: "lineX", coordRange: [300000, 100000]}]);
        eq("the start is the earlier edge", range.start.getTime(), 100000);
        eq("the end is the later edge", range.end.getTime(), 300000);
        eq("a removed brush selects nothing", selectedRangeFromBrushAreas([]), null);
        eq("no areas select nothing", selectedRangeFromBrushAreas(undefined), null);
        """)


def test_hovered_and_pinned_annotations_take_the_highlight_colour(assert_js):
    """As in the Vega-Lite charts, a pinned annotation takes the secondary colour and a hovered one its hover shade."""
    assert_js("""
        import { annotationColor } from "/js/fast-chart.js";
        const root = document.documentElement.style;
        root.setProperty("--gray", "#bbb");
        root.setProperty("--secondary-color", "#f1a122");
        root.setProperty("--secondary-hover-color", "#f5bd63");
        const label = {type: "label"};
        const alert = {type: "alert"};
        eq("a resting label is grey", annotationColor(label, null), "#bbb");
        eq("a resting alert keeps its warning hue", annotationColor(alert, null), "#d9822b");
        eq("a hovered label takes the hover shade", annotationColor(label, "hovered"), "#f5bd63");
        eq("a pinned label takes the secondary colour", annotationColor(label, "pinned"), "#f1a122");
        eq("a pinned alert takes the secondary colour, too", annotationColor(alert, "pinned"), "#f1a122");
        """)


def test_shift_click_pins_several_annotations(assert_js):
    """Shift-click keeps earlier pins, as in the Vega-Lite charts, and a plain click pins only the clicked annotation."""
    assert_js("""
        import { normalizeAnnotations, wireAnnotationHover } from "/js/fast-chart.js";

        const canvasHandlers = {};
        const patches = [];
        const container = document.createElement("div");
        const canvas = document.createElement("canvas");
        container.appendChild(canvas);
        document.body.appendChild(container);
        container.getBoundingClientRect = () => ({left: 0, top: 0});
        canvas.getBoundingClientRect = () => ({left: 0, top: 0});
        const zr = {
            on: (name, handler) => { canvasHandlers[name] = handler; },
            off: (name) => { delete canvasHandlers[name]; },
        };
        const chart = {
            getZr: () => zr,
            getDom: () => container,
            containPixel: (_grid, [x, y]) => x >= 0 && x < 200 && y >= 0 && y < 100,
            convertFromPixel: (_axis, x) => x,
            convertToPixel: (_axis, x) => x,
            setOption: (patch) => patches.push(patch),
            on: () => {},
            off: () => {},
        };
        const instance = {
            chart,
            replayTime: null,
            _annotCtx: {
                annotations: normalizeAnnotations([
                    {start: 0, end: 10, content: "First", type: "label"},
                    {start: 100, end: 120, content: "Second", type: "label"},
                    {start: 150, end: 170, content: "Third", type: "label"},
                ]),
                grids: [{seriesIndex: 0, toleranceMs: 1, labelTop: 100, labelLeft: 0, labelRight: 200}],
            },
        };
        const click = (x, shiftKey) => canvasHandlers.click({offsetX: x, offsetY: 10, event: {shiftKey}});
        const pinnedTexts = () => [...container.querySelectorAll('[data-annotation-label="pin"]')]
            .filter((label) => label.style.display === "inline-block")
            .map((label) => label.textContent);
        const pinnedOpacities = () => patches.at(-1).series[0].markArea.data.map((band) => band[0].itemStyle.opacity);

        wireAnnotationHover(instance);
        click(5, false);
        click(110, true);
        eq("shift-click keeps the earlier pin", pinnedTexts(), ["First", "Second"]);
        eq("pinned text is near-black, legible on white",
           container.querySelector('[data-annotation-label="pin"]').style.color, "rgb(51, 51, 51)");
        eq("both pinned bands are highlighted", pinnedOpacities(), [0.65, 0.65, 0.2]);

        click(5, true);
        eq("shift-clicking a pinned annotation releases only that one", pinnedTexts(), ["Second"]);

        click(5, true);
        click(160, false);
        eq("a plain click pins only the clicked annotation", pinnedTexts(), ["Third"]);

        click(250, true);
        eq("shift-clicking outside any annotation keeps the pins", pinnedTexts(), ["Third"]);
        click(250, false);
        eq("a plain click outside releases all pins", pinnedTexts(), []);
        """)


def test_draft_values_overlay_a_level_line_per_slot(assert_js):
    """Neighbouring slots join with a step, and a gap between slots breaks the line."""
    assert_js("""
        import { buildDraftValuesSeries } from "/js/fast-chart.js";
        const HOUR = 3600 * 1000;
        const draft = (h, value) => ({ start: new Date(h * HOUR), end: new Date((h + 1) * HOUR), value });
        const series = buildDraftValuesSeries([draft(0, 1), draft(1, 2), draft(3, 4)], 0);
        eq("each slot is drawn from its start to its end, with a break before the gap", series.data, [
            [0, 1], [HOUR, 1],
            [HOUR, 2], [2 * HOUR, 2],
            [3 * HOUR, null],
            [3 * HOUR, 4], [4 * HOUR, 4],
        ]);
        eq("draft values have their own legend entry", series.name, "Draft values");
        eq("and a dashed line", series.lineStyle.type, "dashed");
        eq("a gap is not bridged", series.connectNulls, false);
        """)


def test_draft_value_tooltip_reads_the_slot_under_the_pointer(assert_js):
    assert_js("""
        import { draftValueAt } from "/js/fast-chart.js";
        const HOUR = 3600 * 1000;
        const drafts = [
            { start: new Date(0), end: new Date(HOUR), value: 1 },
            { start: new Date(HOUR), end: new Date(2 * HOUR), value: 2 },
        ];
        eq("inside a slot, that slot's value", draftValueAt(drafts, HOUR / 2).value, 1);
        eq("where two slots meet, the later slot's value", draftValueAt(drafts, HOUR).value, 2);
        eq("at the end of the last slot, its value", draftValueAt(drafts, 2 * HOUR).value, 2);
        eq("outside the draft values, none", draftValueAt(drafts, 3 * HOUR), null);
        """)


def test_a_preview_overlays_the_values_to_save_and_rings_what_they_supersede(assert_js):
    assert_js("""
        import { buildPreviewValuesSeries, buildSupersededValuesSeries } from "/js/fast-chart.js";
        const HOUR = 3600 * 1000;
        const slot = (h, value) => ({ start: new Date(h * HOUR), end: new Date((h + 1) * HOUR), value });
        const values = buildPreviewValuesSeries([slot(0, 1), slot(24, 1)], 0);
        eq("the values to save are drawn like draft values, broken between repeats", values.data, [
            [0, 1], [HOUR, 1], [24 * HOUR, null], [24 * HOUR, 1], [25 * HOUR, 1],
        ]);
        eq("as a solid line, with their own legend entry", [values.name, values.lineStyle.type], ["Values to save", undefined]);
        const superseded = buildSupersededValuesSeries([{ start: new Date(0), end: new Date(HOUR), existing: 5, proposed: 1 }], 0);
        eq("a superseded value is ringed at its existing value, in the middle of its slot", superseded.data, [[HOUR / 2, 5]]);
        eq("with its own legend entry", superseded.name, "Superseded values");
        eq("as a ring", superseded.symbol, "emptyCircle");
        """)


def test_the_hover_marker_goes_to_the_draft_point_nearest_the_pointer(assert_js):
    """The index is that of the point in the draft values series, counting the null that breaks the line at a gap."""
    assert_js("""
        import { buildDraftValuesSeries, draftPointIndex } from "/js/fast-chart.js";
        const HOUR = 3600 * 1000;
        const draft = (h, value) => ({ start: new Date(h * HOUR), end: new Date((h + 1) * HOUR), value });
        const drafts = [draft(0, 1), draft(1, 2), draft(3, 4)];
        const data = buildDraftValuesSeries(drafts, 0).data;
        const pointAt = (k, time) => data[draftPointIndex(drafts, drafts[k], time)];
        eq("in the first half of a slot, its start", pointAt(0, HOUR * 0.2), [0, 1]);
        eq("in the second half, its end", pointAt(0, HOUR * 0.8), [HOUR, 1]);
        eq("a later slot is counted past the earlier ones", pointAt(1, HOUR * 1.8), [2 * HOUR, 2]);
        eq("and past the null that breaks the line at a gap", pointAt(2, HOUR * 3.2), [3 * HOUR, 4]);
        eq("also at its end", pointAt(2, HOUR * 3.9), [4 * HOUR, 4]);
        """)


def test_one_hover_marker_shows_while_moving_along_the_draft_values(
    assert_js, echarts_available
):
    """Moving the pointer along the dashed draft values line moves its hover marker, rather than leaving a trail of markers until the pointer leaves the chart.

    The draft values line has no symbols of its own, so ECharts adds one for each highlighted point, which only a downplay of that point removes.
    """
    assert_js(LOAD_ECHARTS + """
        const { renderFastChart } = await import("/js/fast-chart.js?draft-hover-trail");
        const container = document.createElement("div");
        container.id = "draft-hover-trail";
        container.style.cssText = "width: 1000px; height: 500px;";
        document.body.appendChild(container);
        const start = Date.parse("2026-01-01T00:00:00Z");
        const hour = 3600000;
        const rows = [0, 1, 2, 3, 4, 5, 6, 7].map((i) => ({
            event_start: start + i * hour, event_value: 10, belief_horizon: 0,
            sensor: {id: 1, name: "Power", unit: "kW", event_resolution: hour},
            source: {id: 1, name: "Meter"},
        }));
        const draftValues = [1, 2, 3, 4, 5, 6].map((h) => ({start: new Date(start + h * hour), end: new Date(start + (h + 1) * hour), value: 50}));
        renderFastChart(container.id, rows, {
            chartType: "line", groupSpec: [{title: "One", "sensor-ids": [1]}], timeWindow: {start, end: start + 8 * hour}, draftValues,
            chargePointChart: CHARGE_POINT_CHART_NAMES,
        });
        const chart = echarts.getInstanceByDom(container);
        const draftIndex = chart.getOption().series.findIndex((s) => s.name === "Draft values");
        check("the chart draws the draft values", draftIndex >= 0, draftIndex);
        const markers = () => {
            const data = chart.getModel().getSeriesByIndex(draftIndex).getData();
            let n = 0;
            for (let i = 0; i < data.count(); i++) if (data.getItemGraphicEl(i)) n++;
            return n;
        };
        const target = container.querySelector("canvas");
        const rect = container.getBoundingClientRect();
        const moveTo = async (hours) => {
            const [x, y] = chart.convertToPixel({xAxisIndex: 0, yAxisIndex: 0}, [start + hours * hour, 50]);
            target.dispatchEvent(new MouseEvent("mousemove", {clientX: rect.left + x, clientY: rect.top + y, bubbles: true}));
            await new Promise((resolve) => setTimeout(resolve, 150));
        };
        await moveTo(1.2);
        eq("hovering a draft value shows its marker", markers(), 1);
        for (const hours of [1.8, 2.2, 3.2, 4.8, 5.2]) await moveTo(hours);
        eq("moving along the line keeps one marker", markers(), 1);
    """.replace("CHARGE_POINT_CHART_NAMES", json.dumps(CHARGE_POINT_CHART_NAMES)))


def test_drawing_room_reaches_an_empty_plot(assert_js):
    """The room to draw in stretches the y-axis, also on a plot without any values yet, where ECharts ignores function-valued bounds."""
    assert_js("""
        import { fitYAxisToDraw } from "/js/fast-chart.js";
        const empty = { yAxis: [{ type: "value" }], series: [{ yAxisIndex: 0, data: [] }] };
        fitYAxisToDraw(empty, 50, null);
        eq("an empty plot gets fixed bounds from 0 up to the highest value", [empty.yAxis[0].min, empty.yAxis[0].max], [0, 50]);
        const negative = { yAxis: [{ type: "value" }], series: [] };
        fitYAxisToDraw(negative, null, -20);
        eq("and from the lowest value up to 0", [negative.yAxis[0].min, negative.yAxis[0].max], [-20, 0]);
        const both = { yAxis: [{ type: "value" }], series: [] };
        fitYAxisToDraw(both, 30, -10);
        eq("or between both", [both.yAxis[0].min, both.yAxis[0].max], [-10, 30]);
        const swapped = { yAxis: [{ type: "value" }], series: [] };
        fitYAxisToDraw(swapped, -10, 30);
        eq("a lowest value above the highest is read the other way round", [swapped.yAxis[0].min, swapped.yAxis[0].max], [-10, 30]);
        """)


def test_drawing_room_stretches_a_plot_with_values(assert_js):
    """With values, the axis follows them where they reach further, and the room to draw in where they do not."""
    assert_js("""
        import { fitYAxisToDraw } from "/js/fast-chart.js";
        const withData = () => ({ yAxis: [{ type: "value" }], series: [{ yAxisIndex: 0, data: [[0, 70]] }] });
        const up = withData();
        fitYAxisToDraw(up, 50, null);
        eq("the values reach higher", up.yAxis[0].max({ min: 5, max: 70 }), 70);
        eq("they do not", up.yAxis[0].max({ min: 5, max: 10 }), 50);
        eq("the bottom is left to the axis", up.yAxis[0].min, undefined);
        const down = withData();
        fitYAxisToDraw(down, null, -40);
        eq("the room reaches lower", down.yAxis[0].min({ min: 5, max: 70 }), -40);
        eq("the values reach lower", down.yAxis[0].min({ min: -90, max: 70 }), -90);
        const zero = withData();
        fitYAxisToDraw(zero, null, 10);
        eq("an axis that includes zero keeps it", zero.yAxis[0].min({ min: 20, max: 70 }), 0);
        const fitted = { yAxis: [{ type: "value", scale: true }], series: [{ yAxisIndex: 0, data: [[0, 70]] }] };
        fitYAxisToDraw(fitted, null, 10);
        eq("one fitted to the data need not", fitted.yAxis[0].min({ min: 20, max: 70 }), 10);
        const floor = { yAxis: [{ type: "value", min: (v) => Math.min(v.min, -5) }], series: [{ yAxisIndex: 0, data: [[0, 70]] }] };
        fitYAxisToDraw(floor, null, -2);
        eq("its own bound still applies", floor.yAxis[0].min({ min: 20, max: 70 }), -5);
        """)


def test_image_exports_show_the_replay_ruler(assert_js):
    """On screen, the ruler is drawn outside the chart option, so the export has to add it back."""
    assert_js("""
        import { buildExportOption } from "/js/fast-chart.js";
        const option = {
            grid: [{top: 50, height: 100, right: 300}, {top: 250, height: 100, right: 300}, {top: 450, height: 100, right: 300}],
            xAxis: [{type: "time", gridIndex: 0}, {type: "time", gridIndex: 1}, {type: "category", gridIndex: 2}],
            yAxis: [{gridIndex: 0}, {gridIndex: 1}, {gridIndex: 2}],
            series: [{type: "line", xAxisIndex: 0, yAxisIndex: 0, data: [[0, 1]]}],
        };
        const rulers = (exported) => exported.option.series.filter((s) => s.markLine);
        eq("no ruler outside a replay", rulers(buildExportOption(option, 1200, 600)).length, 0);
        const exported = buildExportOption(option, 1200, 600, 1234);
        eq("one ruler per time-axis subplot", rulers(exported).map((s) => [s.xAxisIndex, s.yAxisIndex]), [[0, 0], [1, 1]]);
        check("at the replay time", rulers(exported).every((s) => s.markLine.data[0].xAxis === 1234));
        check("above the data", rulers(exported).every((s) => s.markLine.z > 2 && s.data.length === 0));
        eq("the data series are kept", exported.option.series.length, 3);
        """)


def test_replay_ruler_moves_by_itself(assert_js, echarts_available):
    """The replay ruler moves at the replay's rate by itself, without re-rendering the chart.

    It is an animated overlay, which the browser keeps moving while the chart redraws its data.
    It is drawn in every time-axis subplot, above the data,
    and has to survive re-renders (also without visible data) and follow zooming.
    """
    assert_js(LOAD_ECHARTS + """
        const { renderFastChart, setFastChartReplayTime, disposeFastChart } = await import("/js/fast-chart.js?replay-ruler");
        const container = document.createElement("div");
        container.id = "replay-chart";
        container.style.cssText = "width: 800px; height: 600px;";
        document.body.appendChild(container);
        const start = Date.parse("2026-01-01T00:00:00Z");
        const hour = 3600000;
        const row = (sensor, offset) => ({
            event_start: start + offset * hour, event_value: 5, belief_horizon: 0,
            sensor: {id: sensor, name: "Power " + sensor, unit: "kW", event_resolution: 0},
            source: {id: 1, name: "Meter"},
        });
        const rows = [row(1, 1), row(1, 2), row(2, 1), row(2, 2)];
        const rulers = () => [...container.querySelectorAll(".replay-ruler > div > div")];
        // Where a rule's middle is, in chart pixels, as currently drawn (also mid-animation)
        const rulerX = (rule) => rule.parentElement.offsetLeft + new DOMMatrix(getComputedStyle(rule).transform).m41 + rule.offsetWidth / 2;
        const near = (a, b) => Math.abs(a - b) < 0.5;

        for (const chartType of ["line", "bar_chart"]) {
            const opts = {
                chartType,
                groupSpec: [{title: "One", "sensor-ids": [1]}, {title: "Two", "sensor-ids": [2]}],
                timeWindow: {start, end: start + 24 * hour},
                chargePointChart: CHARGE_POINT_CHART_NAMES,
            };
            renderFastChart(container.id, rows, opts);
            const chart = echarts.getInstanceByDom(container);
            let setOptionCalls = 0;
            const setOption = chart.setOption.bind(chart);
            chart.setOption = (...args) => { setOptionCalls++; return setOption(...args); };

            eq(`${chartType}: no ruler before replaying`, rulers().length, 0);
            const time = start + 6 * hour;
            setFastChartReplayTime(container.id, time);
            eq(`${chartType}: one ruler per subplot`, rulers().length, 2);
            check("at the replay time", rulers().every((rule, i) => near(rulerX(rule), chart.convertToPixel({xAxisIndex: i}, time))),
                  rulers().map(rulerX));
            const holder = container.querySelector(".replay-ruler");
            check("above the data", [...holder.parentElement.querySelectorAll("canvas")].every((canvas) =>
                canvas.parentElement === holder.parentElement && getComputedStyle(canvas).zIndex === "auto")
                && getComputedStyle(holder).zIndex === "1");
            check("standing still while paused", rulers().every((rule) => rule.getAnimations().length === 0));

            // Played at 1000 ms of belief time per ms, from a moment ago
            const now = performance.now() - 50;
            setFastChartReplayTime(container.id, time, {rate: 1000, end: time + 4 * hour, now});
            eq("setting the replay time leaves the chart option alone", setOptionCalls, 0);
            const animations = rulers().map((rule) => rule.getAnimations()[0]);
            check("while playing, each ruler moves by itself", animations.every((a) => a && a.effect.getTiming().easing === "linear"));
            check("starting right away, rather than at the next frame, which comes late while the chart is busy",
                  animations.every((a) => !a.pending && a.startTime !== null));
            // Show where the ruler is 1.8 s after the replay time was read
            animations.forEach((a) => { a.pause(); a.currentTime = now + 1800 - a.startTime; });
            check("at the replay's rate, from when the replay time was read", rulers().every((rule, i) =>
                near(rulerX(rule), chart.convertToPixel({xAxisIndex: i}, time + 1800 * 1000))), rulers().map(rulerX));
            animations.forEach((a) => { a.currentTime = 1e9; });
            check("until the end", rulers().every((rule, i) =>
                near(rulerX(rule), chart.convertToPixel({xAxisIndex: i}, time + 4 * hour))), rulers().map(rulerX));

            // Rewound at 1000 ms of belief time per ms, back to the start
            setFastChartReplayTime(container.id, time, {rate: -1000, end: start, now});
            const rewinding = rulers().map((rule) => rule.getAnimations()[0]);
            rewinding.forEach((a) => { a.pause(); a.currentTime = now + 1800 - a.startTime; });
            check("while rewinding, each ruler moves back by itself, at the replay's rate", rulers().every((rule, i) =>
                near(rulerX(rule), chart.convertToPixel({xAxisIndex: i}, time - 1800 * 1000))), rulers().map(rulerX));
            rewinding.forEach((a) => { a.currentTime = 1e9; });
            check("until the start", rulers().every((rule, i) =>
                near(rulerX(rule), chart.convertToPixel({xAxisIndex: i}, start))), rulers().map(rulerX));
            setFastChartReplayTime(container.id, time + hour);

            renderFastChart(container.id, [], opts);
            eq("a re-render without visible data keeps the ruler, once per subplot", rulers().length, 2);
            renderFastChart(container.id, rows, opts);
            eq("so does one with data", rulers().length, 2);

            chart.dispatchAction({type: "dataZoom", startValue: start + 5 * hour, endValue: start + 9 * hour});
            check("zooming moves the ruler along", near(rulerX(rulers()[0]), chart.convertToPixel({xAxisIndex: 0}, time + hour)),
                  [rulerX(rulers()[0]), chart.convertToPixel({xAxisIndex: 0}, time + hour)]);
            setFastChartReplayTime(container.id, start + 12 * hour);
            const outside = rulers()[0];
            check("a ruler outside the zoomed range is clipped by its subplot",
                  getComputedStyle(outside.parentElement).overflow === "hidden" && rulerX(outside) > outside.parentElement.offsetWidth);

            setFastChartReplayTime(container.id, null);
            eq("stopping replay clears the ruler", container.querySelectorAll(".replay-ruler").length, 0);
            disposeFastChart(container.id);
        }
        container.remove();
        """.replace("CHARGE_POINT_CHART_NAMES", json.dumps(CHARGE_POINT_CHART_NAMES)))


def test_the_charge_point_sessions_chart_type_draws_the_sessions(assert_js):
    """The asset page asks for the Charge Points chart by its public name (issue #2795)."""
    assert_js("""
        import { renderFastChart, disposeFastChart } from "/js/fast-chart.js";
        const container = document.createElement("div");
        container.id = "charge-point-sessions-chart";
        container.style.width = "800px";
        document.body.appendChild(container);
        let option;
        const zr = {on() {}, off() {}};
        window.echarts = {init: () => ({
            isDisposed: () => false, resize() {}, dispose() {},
            setOption(value, opts) { if (opts?.notMerge) option = value; },
            getOption: () => option,
            getDom: () => container, getZr: () => zr,
            getModel: () => ({getSeriesByIndex: () => null}),
            on() {}, off() {}, dispatchAction() {},
        })};
        const eventStart = Date.parse("2026-09-21T10:00:00Z");
        const sensor = (name) => ({
            id: name === "arrival" ? 1 : 2,
            name,
            unit: "s",
            asset_id: 4,
            asset_description: "Charger 4",
        });
        const rows = [
            {sensor: sensor("arrival"), event_start: eventStart, event_value: eventStart},
            {sensor: sensor("departure"), event_start: eventStart, event_value: eventStart + 3600000},
        ];
        renderFastChart(container.id, rows, {
            chartType: "charge-point-sessions", groupSpec: [], datasetName: "asset_4", isSensorPage: false,
            chargePointChart: CHARGE_POINT_CHART_NAMES,
        });
        const titles = [].concat(option.title || []).map((title) => title.text);
        check("the sessions are drawn", titles.includes("Charge Point sessions"), JSON.stringify(titles));
        disposeFastChart(container.id);
        container.remove();
        """.replace("CHARGE_POINT_CHART_NAMES", json.dumps(CHARGE_POINT_CHART_NAMES)))


def test_the_fast_chart_draws_the_built_in_chart_types_only(assert_js):
    """The fast chart knows the built-in chart types, by their public and legacy names, and not those registered by plugins (issue #2795)."""
    assert_js("""
        import { fastChartDrawsChartType, publicChartTypeName } from "/js/fast-chart.js";
        for (const chartType of [
            "line", "default", "charge-point-sessions",
            "bar-chart", "histogram", "daily-heatmap", "weekly-heatmap",
            "bar_chart", "daily_heatmap", "weekly_heatmap",
        ]) {
            check(`the fast chart draws ${chartType}`, fastChartDrawsChartType(chartType));
        }
        for (const chartType of ["test-plugin-sensor-chart", "heatmap", "constructor", "chart_for_multiple_sensors", ""]) {
            check(`the fast chart leaves ${chartType} to Vega-Lite`, !fastChartDrawsChartType(chartType));
        }
        eq("a legacy name maps to its public name", publicChartTypeName("daily_heatmap"), "daily-heatmap");
        eq("a public name stays as it is", publicChartTypeName("histogram"), "histogram");
        eq("an unknown name stays as it is", publicChartTypeName("constructor"), "constructor");
        """)


def test_the_sensor_chart_types_are_drawn_by_their_public_and_legacy_names(assert_js):
    """The sensor page asks for the chart types by their public names; the legacy names still draw the same charts."""
    assert_js("""
        import { renderFastChart, disposeFastChart } from "/js/fast-chart.js";
        const container = document.createElement("div");
        container.id = "sensor-chart-types";
        container.style.width = "800px";
        document.body.appendChild(container);
        let option;
        const zr = {on() {}, off() {}};
        window.echarts = {init: () => ({
            isDisposed: () => false, resize() {}, dispose() {},
            setOption(value, opts) { if (opts?.notMerge) option = value; },
            getOption: () => option,
            getDom: () => container, getZr: () => zr,
            getModel: () => ({getSeriesByIndex: () => null}),
            on() {}, off() {}, dispatchAction() {},
        })};
        const start = Date.parse("2026-01-05T00:00:00Z");
        const rows = [...Array(48).keys()].map((hour) => ({
            event_start: start + hour * 3600000, event_value: hour % 7, belief_horizon: 0,
            sensor: {id: 1, name: "Power", unit: "kW", event_resolution: 3600},
            source: {id: 1, name: "Meter", type: "other"},
        }));
        const draw = (chartType) => {
            option = undefined;
            renderFastChart(container.id, rows, {
                chartType, isSensorPage: true,
                groupSpec: [{title: "Power", "sensor-ids": [1]}],
                timeWindow: {start, end: start + 2 * 86400000},
            });
            return JSON.stringify(option);
        };
        const seriesTypes = () => [...new Set([].concat(option.series || []).map((s) => s.type))];
        draw("bar-chart");
        check("bar-chart draws bars", seriesTypes().includes("bar"), JSON.stringify(seriesTypes()));
        draw("daily-heatmap");
        check("daily-heatmap draws a heatmap", seriesTypes().includes("heatmap"), JSON.stringify(seriesTypes()));
        draw("weekly-heatmap");
        check("weekly-heatmap draws a heatmap", seriesTypes().includes("heatmap"), JSON.stringify(seriesTypes()));
        check("the daily and weekly heatmaps differ", draw("daily-heatmap") !== draw("weekly-heatmap"));
        draw("histogram");
        check("histogram draws binned bars", seriesTypes().includes("bar") && !seriesTypes().includes("line"), JSON.stringify(seriesTypes()));
        for (const [legacy, publicName] of [["bar_chart", "bar-chart"], ["daily_heatmap", "daily-heatmap"], ["weekly_heatmap", "weekly-heatmap"]]) {
            eq(`${legacy} draws the same chart as ${publicName}`, draw(legacy), draw(publicName));
        }
        disposeFastChart(container.id);
        container.remove();
        """)


def test_histogram_tells_apart_a_users_measurements_and_forecasts(assert_js):
    """A user's sources share the user's name, so the histogram labels them by type, rather than counting them together."""
    assert_js("""
        import { renderFastChart, disposeFastChart } from "/js/fast-chart.js";
        const container = document.createElement("div");
        container.id = "histogram-sources";
        container.style.width = "800px";
        document.body.appendChild(container);
        let option;
        const zr = {on() {}, off() {}};
        window.echarts = {init: () => ({
            isDisposed: () => false, resize() {}, dispose() {},
            setOption(value, opts) { if (opts?.notMerge) option = value; },
            getOption: () => option,
            getDom: () => container, getZr: () => zr,
            getModel: () => ({getSeriesByIndex: () => null}),
            on() {}, off() {}, dispatchAction() {},
        })};
        const start = Date.parse("2026-01-05T00:00:00Z");
        const row = (source) => (hour) => ({
            event_start: start + hour * 3600000, event_value: hour % 7, belief_horizon: 0,
            sensor: {id: 1, name: "Power", unit: "kW", event_resolution: 3600},
            source,
        });
        const counts = (rows) => {
            option = undefined;
            renderFastChart(container.id, rows, {
                chartType: "histogram", isSensorPage: true,
                groupSpec: [{title: "Power", sensorIds: [1]}],
                timeWindow: {start, end: start + 2 * 86400000},
            });
            return option.series.map((s) => [s.name, s.data.reduce((a, b) => a + b, 0)]);
        };
        const measured = [...Array(24).keys()].map(row({id: 1, name: "client", type: "other", display_type: "user"}));
        const forecast = [...Array(48).keys()].map(row({id: 2, name: "client", type: "forecaster", display_type: "forecaster"}));
        eq("each source has its own bars", counts([...measured, ...forecast]), [["client (user)", 24], ["client (forecaster)", 48]]);
        eq("a single source goes by its name", counts(measured), [["client", 24]]);
        disposeFastChart(container.id);
        container.remove();
        """)


def test_fixed_value_sensor_does_not_force_linear_interpolation(assert_js):
    """Fixed-value sensors (negative sensor id, event_resolution=0) must not force a row to linear interpolation (#2253)."""
    assert_js("""
        import { groupData, isGroupInstantaneous } from "/js/fast-chart.js";

        const t0 = 1700000000000;
        const step = 15 * 60 * 1000;
        const makeRow = (ts, val, id, name, res) => ({
            event_start: ts,
            event_value: val,
            sensor: {id, name, unit: "kWh", event_resolution: res},
            source: {id: id < 0 ? -1 : 1, name: id < 0 ? "flex-model" : "meter", type: "other"},
        });

        // 1. Real 15-min interval sensor (id=1, res=900) + fixed-value sensor (id=-1, res=0) -> step-after.
        const mixedIntervalAndFixed = groupData(
            [
                makeRow(t0, 10, 1, "energy", 900),
                makeRow(t0 + step, 12, 1, "energy", 900),
                makeRow(t0, 20, -1, "soc-min", 0),
                makeRow(t0 + step, 20, -1, "soc-min", 0),
            ],
            [{title: "Mixed interval", "sensor-ids": [1, -1]}],
        );

        // 2. Real instantaneous sensor (id=2, res=0) + fixed-value sensor (id=-1, res=0) -> linear.
        const mixedInstantAndFixed = groupData(
            [
                makeRow(t0, 50, 2, "state of charge", 0),
                makeRow(t0 + step, 55, 2, "state of charge", 0),
                makeRow(t0, 20, -1, "soc-min", 0),
                makeRow(t0 + step, 20, -1, "soc-min", 0),
            ],
            [{title: "Mixed instantaneous", "sensor-ids": [2, -1]}],
        );

        // 3. Only fixed-value sensors (id=-1, id=-2, res=0) -> step-after.
        const onlyFixed = groupData(
            [
                makeRow(t0, 20, -1, "soc-min", 0),
                makeRow(t0 + step, 20, -1, "soc-min", 0),
                makeRow(t0, 80, -2, "soc-max", 0),
                makeRow(t0 + step, 80, -2, "soc-max", 0),
            ],
            [{title: "Bounds only", "sensor-ids": [-1, -2]}],
        );

        eq("sensor ids are preserved on grouped series", mixedIntervalAndFixed[0].series.map((s) => s.sensorId), [1, -1]);
        eq("interval sensor + fixed-value sensor stays step-after", isGroupInstantaneous(mixedIntervalAndFixed[0]), false);
        eq("instantaneous sensor + fixed-value sensor stays linear", isGroupInstantaneous(mixedInstantAndFixed[0]), true);
        eq("a row with only fixed-value sensors uses step-after", isGroupInstantaneous(onlyFixed[0]), false);
        """)


def test_charge_point_companion_titles_match_whatever_the_case_of_their_first_letter(
    assert_js,
):
    """Like the Vega-Lite chart, the fast chart capitalizes a graph title before matching it."""
    assert_js("""
        import { isChargePointCompanionTitle } from "/js/fast-chart.js";
        const names = CHARGE_POINT_CHART_NAMES;
        for (const title of ["Prices", "prices", "Power flow by type", "power flow by type"]) {
            eq(`"${title}" is a companion graph`, isChargePointCompanionTitle(title, names), true);
        }
        for (const title of ["Weather", "Charge Point sessions", "PRICES", "", null, undefined]) {
            eq(`"${title}" is not a companion graph`, isChargePointCompanionTitle(title, names), false);
        }
        """.replace("CHARGE_POINT_CHART_NAMES", json.dumps(CHARGE_POINT_CHART_NAMES)))


def test_a_preview_takes_the_place_of_the_draft_values(assert_js):
    """The values to save include the draft values, so during a preview the draft values are not drawn, and the legend names them once."""
    assert_js("""
        import { showsDraftValues } from "/js/fast-chart.js";
        const drafts = [{ start: new Date(0), end: new Date(3600 * 1000), value: 1 }];
        eq("draft values are drawn", showsDraftValues({ draftValues: drafts }), true);
        eq("but not during a preview", showsDraftValues({ draftValues: drafts, previewValues: { points: drafts, superseded: [] } }), false);
        eq("nor without any", showsDraftValues({ draftValues: [] }), false);
        """)


def test_the_charge_point_chart_names_passed_in_drive_the_sessions_chart(assert_js):
    """The fast chart takes its titles and power sensor from the names it is handed, not from copies of its own."""
    assert_js("""
        import { renderFastChart, disposeFastChart } from "/js/fast-chart.js";
        const names = {
            sessionsTitle: "Renamed sessions",
            companionTitles: ["Renamed prices", "Renamed flows"],
            powerFlowTitle: "Renamed flows",
            powerSensorName: "renamed power",
        };
        const container = document.createElement("div");
        container.id = "renamed-sessions-chart";
        container.style.width = "800px";
        document.body.appendChild(container);
        let option;
        const zr = {on() {}, off() {}};
        window.echarts = {init: () => ({
            isDisposed: () => false, resize() {}, dispose() {},
            setOption(value, opts) { if (opts?.notMerge) option = value; },
            getOption: () => option,
            getDom: () => container, getZr: () => zr,
            getModel: () => ({getSeriesByIndex: () => null}),
            on() {}, off() {}, dispatchAction() {},
        })};
        const eventStart = Date.parse("2026-09-21T10:00:00Z");
        const charger = {asset_id: 4, asset_description: "Charger 4"};
        const reading = (id, name, unit, value) => ({
            sensor: {id, name, unit, ...charger}, source: {id: 1}, event_start: eventStart, event_value: value,
        });
        const rows = [
            {sensor: {id: 1, name: "arrival", unit: "s", ...charger}, event_start: eventStart, event_value: eventStart},
            {sensor: {id: 2, name: "departure", unit: "s", ...charger}, event_start: eventStart, event_value: eventStart + 3600000},
            reading(10, "tariff", "EUR/MWh", 50),
            reading(11, "renamed power", "kW", 3),
            reading(12, "charge points power", "kW", 4),
            reading(13, "price", "EUR/MWh", 60),
        ];
        renderFastChart(container.id, rows, {
            chartType: "charge-point-sessions",
            groupSpec: [
                {title: "Renamed prices", "sensor-ids": [10]},
                {title: "Renamed flows", "sensor-ids": [11, 12]},
                {title: "Prices", "sensor-ids": [13]},
            ],
            datasetName: "asset_4", isSensorPage: false, chargePointChart: names,
        });
        const titles = [].concat(option.title || []).map((title) => title.text);
        eq("the graphs are titled by the names passed in", JSON.stringify(titles),
           JSON.stringify(["Renamed sessions", "Renamed prices", "Renamed flows"]));
        const seriesNames = option.series.map((series) => series.name);
        check("the power flows show the power sensor named", seriesNames.some((name) => String(name).includes("renamed power")),
              JSON.stringify(seriesNames));
        check("and no other power sensor", !seriesNames.some((name) => String(name).includes("charge points power")),
              JSON.stringify(seriesNames));
        disposeFastChart(container.id);
        container.remove();
        """)


@pytest.mark.parametrize("chart_type", ["line", "charge-point-sessions"])
def test_an_asset_chart_without_the_charge_point_chart_names_fails_loudly(
    assert_js, chart_type
):
    """Without the names, the fast chart cannot tell the asset's graphs apart, and should say so rather than draw the wrong graphs."""
    assert_js("""
        import { renderFastChart, disposeFastChart } from "/js/fast-chart.js";
        const container = document.createElement("div");
        container.id = "nameless-chart";
        container.style.width = "800px";
        document.body.appendChild(container);
        let option;
        const zr = {on() {}, off() {}};
        window.echarts = {init: () => ({
            isDisposed: () => false, resize() {}, dispose() {},
            setOption(value, opts) { if (opts?.notMerge) option = value; },
            getOption: () => option,
            getDom: () => container, getZr: () => zr,
            getModel: () => ({getSeriesByIndex: () => null}),
            on() {}, off() {}, dispatchAction() {},
        })};
        const eventStart = Date.parse("2026-09-21T10:00:00Z");
        const rows = [{
            sensor: {id: 1, name: "arrival", unit: "s", asset_id: 4, asset_description: "Charger 4"},
            event_start: eventStart, event_value: eventStart,
        }];
        let error = null;
        try {
            renderFastChart(container.id, rows, {chartType: "CHART_TYPE", groupSpec: [], datasetName: "asset_4", isSensorPage: false});
        } catch (e) {
            error = e;
        }
        check("the chart refuses to render", error !== null);
        check("and names what is missing", String(error).includes("chargePointChart"), String(error));
        disposeFastChart(container.id);
        container.remove();
        """.replace("CHART_TYPE", chart_type))


def test_a_re_render_takes_one_pass_where_it_can(assert_js, echarts_available):
    """A re-render settles its gridlines, rounded corners and button colours in the render itself,
    rather than in extra passes over the rendered chart, each about as costly as the render,
    as long as that ends up as the extra passes would.
    """
    assert_js(LOAD_ECHARTS + """
        const { renderFastChart } = await import("/js/fast-chart.js?one-pass");
        const container = document.createElement("div");
        container.id = "one-pass-chart";
        container.style.cssText = "width: 800px; height: 600px;";
        document.body.appendChild(container);
        const start = Date.parse("2026-01-01T00:00:00Z");
        const hour = 3600000;
        const rows = (values) => values.map((value, i) => ({
            event_start: start + i * hour, event_value: value, belief_horizon: 0,
            sensor: {id: 1, name: "Power", unit: "kW", event_resolution: hour},
            source: {id: 1, name: "Meter"},
        }));
        const opts = {chartType: "line", groupSpec: [{title: "One", "sensor-ids": [1]}], timeWindow: {start, end: start + 48 * hour}, chargePointChart: CHARGE_POINT_CHART_NAMES};
        renderFastChart(container.id, rows([0, 5, 10, 5, 0, 5, 10]), opts);
        const chart = echarts.getInstanceByDom(container);
        let passes = 0;
        const setOption = chart.setOption.bind(chart);
        chart.setOption = (...args) => { passes++; return setOption(...args); };
        const drawn = () => {
            const option = chart.getOption();
            const feature = option.toolbox[0].feature;
            return {
                corners: option.series[0].data, gridlines: option.xAxis[0].maxInterval,
                zoomButton: feature.myZoom.iconStyle.borderColor, panButton: feature.myPan.iconStyle.borderColor,
                marquee: feature.dataZoom.iconStatus && feature.dataZoom.iconStatus.zoom,
            };
        };
        // What the extra passes make of the chart as it is drawn: zooming out to the full range runs them all.
        const afterExtraPasses = () => {
            chart.dispatchAction({type: "dataZoom", start: 0, end: 100});
            chart.getOption().toolbox[0].feature[drawn().zoomButton === "#4e91fc" ? "myZoom" : "myPan"].onclick();
            return drawn();
        };

        passes = 0;
        renderFastChart(container.id, rows([10, 0, 5, 10, 5, 0, 5]), opts);
        eq("data within the same axes is drawn in one pass", passes, 1);
        const once = drawn();
        eq("with 12-hourly gridlines on a 2-day axis", once.gridlines, 12 * hour);
        eq("the Zoom button lit, and its marquee on", [once.zoomButton, once.panButton, once.marquee], ["#4e91fc", "#666", "emphasis"]);
        eq("as the extra passes would have drawn it", afterExtraPasses(), once);

        passes = 0;
        renderFastChart(container.id, rows([0, 50, 100, 50, 0, 50, 100]), opts);
        eq("data on another scale takes a second pass, for the rounded corners", passes, 2);
        eq("which then are as the extra passes would have drawn them", afterExtraPasses().corners, drawn().corners);

        chart.getOption().toolbox[0].feature.myPan.onclick();
        renderFastChart(container.id, rows([0, 50, 100, 50, 0, 50, 100]), opts);
        const panning = drawn();
        eq("in Pan mode, a re-render lights the Pan button", [panning.zoomButton, panning.panButton], ["#666", "#4e91fc"]);
        check("with the marquee off", panning.marquee !== "emphasis", panning.marquee);
        """.replace("CHARGE_POINT_CHART_NAMES", json.dumps(CHARGE_POINT_CHART_NAMES)))


def test_heatmap_axis_title_does_not_overlap_the_labels(assert_js, echarts_available):
    """The axis title stands above the heatmap, clear of the plot and of the time labels below it."""
    assert_js("""
        import { renderFastChart } from "/js/fast-chart.js";
        await new Promise((resolve) => {
            const script = document.createElement("script");
            script.src = "/vendor/echarts.min.js";
            script.onload = resolve;
            document.head.appendChild(script);
        });
        const start = Date.parse("2026-01-05T00:00:00Z");
        const rows = [...Array(48).keys()].map((hour) => ({
            event_start: start + hour * 3600000, event_value: hour % 7, belief_horizon: 0,
            sensor: {id: 1, name: "Power", unit: "kW", event_resolution: 3600},
            source: {id: 1, name: "Meter", type: "other"},
        }));
        for (const chartType of ["daily-heatmap", "weekly-heatmap"]) {
            const container = document.createElement("div");
            container.id = chartType;
            container.style.width = "900px";
            document.body.appendChild(container);
            renderFastChart(chartType, rows, {
                chartType, isSensorPage: true, groupSpec: [{title: "Power", sensorType: "power", sensorIds: [1]}],
            });
            const chart = echarts.getInstanceByDom(container);
            const title = chart.getOption().yAxis[0].name;
            const drawn = chart.getZr().storage.getDisplayList(true).find((el) => el.style.text === title);
            check(`${chartType}: the title is drawn`, !!drawn, title);
            if (!drawn) continue;
            const box = drawn.getBoundingRect().clone();
            if (drawn.transform) box.applyTransform(drawn.transform);
            const plotTop = chart.getOption().grid[0].top;
            check(`${chartType}: the title is above the plot`, box.y + box.height <= plotTop, `bottom ${box.y + box.height}, plot ${plotTop}`);
            check(`${chartType}: the title is within the chart`, box.y >= 0 && box.x >= 0, `x ${box.x}, y ${box.y}`);
        }
        """)
