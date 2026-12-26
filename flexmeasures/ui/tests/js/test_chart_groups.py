"""Tests for how the graphs page keeps its subplots up to date after a save in the graph editor.

This runs the function from the template includes/graphs.html that a save calls,
together with the modules that fetch the subplot structure and group the chart data by it.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

TEMPLATES = Path(__file__).resolve().parents[2] / "templates"


@pytest.fixture(scope="module")
def page_script() -> str:
    """The template's own function, among stand-ins for the parts of the page that it uses."""
    source = (TEMPLATES / "includes/graphs.html").read_text()
    refresh_function = re.search(
        r"    function refreshFastChartGroupSpec\(\) \{.*?\n    \}\n", source, re.DOTALL
    ).group()
    return """
        import { fetchChartGroups } from "/js/chart-data-fetch.js";
        import { groupData } from "/js/fast-chart.js";

        const toasts = [];
        const showToast = (message, category) => toasts.push([message, category]);
        const syncFullBeliefInfoToggle = () => {};
        const chartAttributesPath = "/api/ui/asset/1";
        let fastChartGroupSpecRefresh = Promise.resolve();
        // As the page loaded, before the save: one graph, with one sensor.
        let fastChartGroupSpec = [{title: "Battery", "sensor-ids": [5], "sensor-type": "energy", "y-axis": null}];

        // Requests are answered by the test, so that it decides on their order.
        const requests = [];
        window.fetch = (url) => new Promise((resolve) => requests.push({
            url,
            answer: (status, body) => resolve({ok: status === 200, status, json: async () => body}),
        }));
        const row = (id, name) => ({
            event_start: 0, event_value: 1, belief_horizon: 0,
            sensor: {id, name, unit: "kWh", event_resolution: 900}, source: {id: 1, name: "source"},
        });
        const shownGraphs = (rows) => groupData(rows, fastChartGroupSpec).map((group) => [group.title, group.series.length]);
        """ + refresh_function


def test_fixed_values_stay_in_their_graph_after_a_save(assert_js, page_script):
    assert_js(page_script + """
        const rows = [row(5, "state of charge"), row(-1, "soc-min"), row(-2, "soc-max")];
        eq("before the save, fixed values unknown to the page get a graph of their own", shownGraphs(rows), [["Battery", 1], ["soc-min, soc-max", 2]]);

        refreshFastChartGroupSpec();
        eq("the server is asked for the subplots", requests.map((request) => request.url), ["/api/ui/asset/1/chart_groups"]);
        requests[0].answer(200, [{title: "Battery", "sensor-ids": [-1, -2, 5], "sensor-type": "energy", "y-axis": "data"}]);
        await fastChartGroupSpecRefresh;

        eq("the fixed values are in the graph they were added to", shownGraphs(rows), [["Battery", 3]]);
        eq("its y-axis mode is taken over", fastChartGroupSpec[0]["y-axis"], "data");
        eq("nothing is reported", toasts, []);
        """)


def test_the_last_of_two_saves_decides_on_the_graphs(assert_js, page_script):
    assert_js(page_script + """
        refreshFastChartGroupSpec();
        const firstRefresh = fastChartGroupSpecRefresh;
        refreshFastChartGroupSpec();
        requests[1].answer(200, [{title: "Second save", "sensor-ids": [5]}]);
        await fastChartGroupSpecRefresh;
        requests[0].answer(200, [{title: "First save", "sensor-ids": [5]}]);
        await firstRefresh;
        eq("a late answer to the first save is ignored", fastChartGroupSpec.map((group) => group.title), ["Second save"]);
        """)


def test_a_failure_to_get_the_graphs_is_reported(assert_js, page_script):
    """The chart waits for the subplots, so a failure may not keep it from drawing the data."""
    assert_js(page_script + """
        refreshFastChartGroupSpec();
        requests[0].answer(500, {message: "Internal server error"});
        await fastChartGroupSpecRefresh;
        eq("the graphs stay as they were", fastChartGroupSpec.map((group) => group.title), ["Battery"]);
        eq("the user is told", toasts.map(([message, category]) => [message.includes("Reload the page"), category]), [[true, "error"]]);
        """)


def test_a_failure_for_the_first_of_two_saves_is_not_reported(assert_js, page_script):
    """The second save gets the subplots anew, so there is no need to reload the page."""
    assert_js(page_script + """
        refreshFastChartGroupSpec();
        const firstRefresh = fastChartGroupSpecRefresh;
        refreshFastChartGroupSpec();
        requests[0].answer(500, {message: "Internal server error"});
        await firstRefresh;
        requests[1].answer(200, [{title: "Second save", "sensor-ids": [5]}]);
        await fastChartGroupSpecRefresh;
        eq("the graphs are those of the second save", fastChartGroupSpec.map((group) => group.title), ["Second save"]);
        eq("nothing is reported", toasts, []);
        """)


def test_charts_wait_for_the_subplots_of_the_last_save():
    """Both a reload of the data and a newly selected date range draw only once the subplots match the last save."""
    source = (TEMPLATES / "includes/graphs.html").read_text()
    reload = source.split("async function reloadChartData(event)", 1)[1]
    reload = reload.split("updateFastChart();", 1)[0]
    assert reload.index("refreshFastChartGroupSpec();") < reload.index("Promise.all([")
    selection = source.split("picker.on('selected', (startDate, endDate) => {", 1)[1]
    selection = selection.split("updateFastChart();", 1)[0]
    for loading in (reload, selection):
        assert "fastChartGroupSpecRefresh,\n" in loading.split("Promise.all([", 1)[1]
