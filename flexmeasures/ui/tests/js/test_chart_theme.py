"""Tests for the charts in the dark theme: flexmeasures/ui/static/js/chart-theme.js."""

CHART_OPTION = """
const data = [[0, "#222"]];
const format = () => "";
const option = {
    title: [{text: "Power", textStyle: {color: "#222"}}],
    xAxis: [{type: "time", axisLabel: {color: "#222", formatter: format}, splitLine: {show: true, lineStyle: {opacity: 0.5}}}],
    legend: [{data: ["a"], textStyle: {fontSize: 16}}],
    series: [{type: "line", data: data, itemStyle: {color: "#4c78a8"}}],
};
const original = JSON.stringify(option);
"""


def test_chart_option_is_untouched_in_the_light_theme(assert_js):
    assert_js(CHART_OPTION + """
        import { themedOption, drawingColor } from "/js/chart-theme.js";
        document.documentElement.setAttribute("data-bs-theme", "light");
        check("the very same option is drawn", themedOption(option, {complete: true}) === option);
        eq("colours stay the same", drawingColor("#222"), "#222");
        """)


def test_chart_option_is_translated_to_the_dark_theme(assert_js):
    """The page shows light text on dark, while the option which images are exported from stays light."""
    assert_js(CHART_OPTION + """
        import { themedOption, drawingColor } from "/js/chart-theme.js";
        document.documentElement.setAttribute("data-bs-theme", "dark");
        const themed = themedOption(option, {complete: true});
        const text = drawingColor("#222");
        check("text gets another colour", text !== "#222");
        eq("titles", themed.title[0].textStyle.color, text);
        eq("axis labels", themed.xAxis[0].axisLabel.color, text);
        eq("legends, which rely on the default of ECharts", themed.legend[0].textStyle.color, text);
        eq("other settings are kept", themed.legend[0].textStyle.fontSize, 16);
        eq("also next to a default", themed.xAxis[0].splitLine.lineStyle.opacity, 0.5);
        check("functions are kept", themed.xAxis[0].axisLabel.formatter === format);
        eq("the data keeps its colour", themed.series[0].itemStyle.color, "#4c78a8");
        check("the data is shared, not copied", themed.series[0].data === data);
        eq("the original option stays light", JSON.stringify(option), original);
        check("components the chart lacks stay absent", !themed.visualMap);
        eq("an update only holds what it updates",
           Object.keys(themedOption({toolbox: {}})), ["toolbox"]);
        """)


def test_drawn_chart_follows_the_theme_and_keeps_its_zoom(assert_js, echarts_available):
    """Switching theme redraws the chart, without discarding the user's zoom."""
    assert_js("""
        import { renderFastChart } from "/js/fast-chart.js";
        await new Promise((resolve) => {
            const script = document.createElement("script");
            script.src = "/vendor/echarts.min.js";
            script.onload = resolve;
            document.head.appendChild(script);
        });
        const root = document.documentElement;
        root.setAttribute("data-bs-theme", "light");
        document.body.insertAdjacentHTML("beforeend", '<div id="chart" style="width: 900px; height: 400px"></div>');
        const sensor = {id: 1, name: "power", sensor_type: "power", sensor_unit: "kW", description: "power"};
        const source = {id: 1, name: "s", type: "other", description: "s"};
        const start = Date.UTC(2026, 0, 1);
        const rows = [...Array(24).keys()].map((h) => ({
            event_start: start + h * 3600e3, event_value: h, belief_horizon: 0, sensor, source, sensor_unit: "kW",
        }));
        renderFastChart("chart", rows, {isSensorPage: true, chartType: "line"});
        const chart = echarts.getInstanceByDom(document.getElementById("chart"));
        const labelColor = () => chart.getOption().xAxis[0].axisLabel.color;
        const light = labelColor();
        chart.dispatchAction({type: "dataZoom", dataZoomIndex: 0, start: 20, end: 60});

        root.setAttribute("data-bs-theme", "dark");
        document.dispatchEvent(new CustomEvent("flexmeasures:theme-changed", {detail: {theme: "dark"}}));
        check("the labels are recoloured", labelColor() !== light, labelColor());
        const zoom = chart.getOption().dataZoom[0];
        eq("the zoom is kept", [Math.round(zoom.start), Math.round(zoom.end)], [20, 60]);

        root.setAttribute("data-bs-theme", "light");
        document.dispatchEvent(new CustomEvent("flexmeasures:theme-changed", {detail: {theme: "light"}}));
        eq("and back again", labelColor(), light);
        """)
