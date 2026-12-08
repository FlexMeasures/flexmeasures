"""Browser checks for the data source picker in the automation page's creation modal."""

import json

import pytest

# The page's script is rendered by one helper, which asserts that it leaves no Jinja value behind.
# Sharing it keeps these checks from breaking whenever the page reads another value.
from test_automation_actions import automation_script


@pytest.fixture(scope="module", autouse=True)
def setup_ui_test_data():
    """The inline-script checks do not need the UI suite's database fixtures."""


def picker_script() -> str:
    """Render the page's inline JavaScript, as a user who may define automations sees it."""
    return automation_script(can_manage=True, can_run=True)


def test_source_search_asks_for_the_sources_of_the_automations_own_type(assert_js):
    """A forecast automation searches forecasters, a report automation reporters, and a schedule automation has no generator to pick.

    Sources are searched by the data generator they store, as a reporter can save under a source of another type.
    """
    assert_js(f"""
        window.$ = () => ({{ready: () => {{}}}});
        const page = new Function({json.dumps(picker_script())}
            + "\\nreturn {{ sourceSearchUrl, sourceLabel, sourceResultsHtml, sourceConfigText }};")();

        const forecastUrl = new URL(page.sourceSearchUrl("forecasting", "pipeline"), "http://x");
        eq("a forecast automation searches forecasters", forecastUrl.searchParams.get("data-generator"), "Forecaster");
        eq("a forecast automation does not narrow by source type", forecastUrl.searchParams.get("type"), null);
        eq("the search term is passed on", forecastUrl.searchParams.get("filter"), "pipeline");
        eq("every version can be picked, not just the latest", forecastUrl.searchParams.get("only_latest"), "false");

        const reportUrl = new URL(page.sourceSearchUrl("reporting", ""), "http://x");
        eq("a report automation searches reporters", reportUrl.searchParams.get("data-generator"), "Reporter");
        eq("a report automation does not narrow by source type", reportUrl.searchParams.get("type"), null);
        eq("an empty search term is left out", reportUrl.searchParams.get("filter"), null);

        const scheduleUrl = new URL(page.sourceSearchUrl("scheduling", "x"), "http://x");
        eq("a schedule automation narrows to no data generator", scheduleUrl.searchParams.get("data-generator"), null);
        eq("a schedule automation narrows to no source type", scheduleUrl.searchParams.get("type"), null);

        const pluginUrl = new URL(page.sourceSearchUrl("mock-ingestion", ""), "http://x");
        eq("a plugin automation searches the sources its generator records under", pluginUrl.searchParams.get("type"), "ingestor");
        eq("and only those of its own generator class, as other plugin types may record under the same base",
           pluginUrl.searchParams.get("model"), "MockIngestionGenerator");
        eq("a plugin automation narrows by its generator class, not by a built-in data generator", pluginUrl.searchParams.get("data-generator"), null);
        eq("a built-in type has no generator class to narrow by", forecastUrl.searchParams.get("model"), null);
    """)


def test_source_search_asks_for_no_more_sources_than_it_shows(assert_js):
    """A search on an instance with many sources is bounded by the server, rather than sent to the browser in full."""
    assert_js(f"""
        window.$ = () => ({{ready: () => {{}}}});
        const page = new Function({json.dumps(picker_script())}
            + "\\nreturn {{ sourceSearchUrl, MAX_SOURCE_RESULTS }};")();

        const url = new URL(page.sourceSearchUrl("forecasting", "pipeline"), "http://x");
        eq("the search asks for one source more than the list shows",
           url.searchParams.get("limit"), String(page.MAX_SOURCE_RESULTS + 1));
    """)


def test_search_results_name_each_source_and_cap_a_broad_search(assert_js):
    """Each result carries the id the picker reads the source by, and a long list says how much it leaves out."""
    assert_js(f"""
        window.$ = () => ({{ready: () => {{}}}});
        const page = new Function({json.dumps(picker_script())}
            + "\\nreturn {{ sourceSearchUrl, sourceLabel, sourceResultsHtml, sourceConfigText, MAX_SOURCE_RESULTS }};")();

        eq("a source is named by its description and its id",
           page.sourceLabel({{id: 6, name: "Seita", description: "Seita's TrainPredictPipeline model v1"}}),
           "Seita's TrainPredictPipeline model v1 (data source 6)");
        eq("a source without a description falls back to its name",
           page.sourceLabel({{id: 7, name: "Seita"}}), "Seita (data source 7)");

        const empty = page.sourceResultsHtml([]);
        check("an empty search says so rather than showing nothing", empty.includes("No matching data sources"), empty);

        const one = page.sourceResultsHtml([{{id: 6, name: "Seita", description: "Seita's forecaster"}}]);
        check("a result carries the id the picker reads the source by", one.includes('data-source-id="6"'), one);
        check("a result is a button, so it cannot submit the form", one.includes('type="button"'), one);

        const many = Array.from({{length: page.MAX_SOURCE_RESULTS + 3}}, (_, i) => ({{id: i + 1, name: "Seita"}}));
        const capped = page.sourceResultsHtml(many);
        eq("a broad search shows at most the cap",
           (capped.match(/automation-source-option/g) || []).length, page.MAX_SOURCE_RESULTS);
        check("and says that it leaves some out, which the count behind the limit cannot say",
              capped.includes("More data sources match"), capped);

        const hostile = page.sourceResultsHtml([{{id: 1, name: "<img src=x onerror=alert(1)>"}}]);
        check("a source name is escaped rather than rendered", !hostile.includes("<img"), hostile);
    """)


def test_the_selected_sources_configuration_is_shown_as_it_is_stored(assert_js):
    """The picker shows the config the data generator stores on the source, which is what the automation would run under."""
    assert_js(f"""
        window.$ = () => ({{ready: () => {{}}}});
        const page = new Function({json.dumps(picker_script())}
            + "\\nreturn {{ sourceConfigText }};")();

        eq("the stored config is shown as it is stored",
           page.sourceConfigText({{attributes: {{data_generator: {{config: {{model: "CustomLGBM"}}}}}}}}),
           JSON.stringify({{model: "CustomLGBM"}}, null, 4));
        const none = page.sourceConfigText({{attributes: {{}}}});
        check("a source storing no config says so", none.includes("no data generator configuration"), none);
        const bare = page.sourceConfigText({{}});
        check("and so does a source with no attributes at all", bare.includes("no data generator configuration"), bare);
    """)


def test_a_forecast_search_lists_a_sum_of_forecasts_greyed_out_saying_why(assert_js):
    """A sum of forecasts is saved under a forecaster-type source by a reporter, which a forecast automation cannot use.

    Its search lists such sources too, greyed out and saying why, so a user who sees the summed forecasts finds their source.
    """
    assert_js(f"""
        window.$ = () => ({{ready: () => {{}}}});
        const page = new Function({json.dumps(picker_script())}
            + "\\nreturn {{ misfitSourceSearchUrl, sourceResultsHtml }};")();

        const misfitUrl = new URL(page.misfitSourceSearchUrl("forecasting", "sum"), "http://x");
        eq("a forecast automation also searches forecaster-type sources", misfitUrl.searchParams.get("type"), "forecaster");
        eq("that store a reporter", misfitUrl.searchParams.get("data-generator"), "Reporter");
        eq("with the same search term", misfitUrl.searchParams.get("filter"), "sum");
        eq("a report automation has no such sources to explain", page.misfitSourceSearchUrl("reporting", ""), null);

        const summed = {{id: 6, name: "FlexMeasures", model: "AggregatorReporter"}};
        const html = page.sourceResultsHtml([{{id: 5, name: "Seita"}}], [summed], "forecasting");
        eq("the sum is listed, but not as a source to pick",
           (html.match(/automation-source-option/g) || []).length, 1);
        check("it is greyed out", html.includes("automation-source-misfit") && html.includes("disabled"), html);
        check("and says why, as the API refuses it",
              html.includes('Source 6 is not a forecaster, but a reporter (AggregatorReporter) computing forecasts from other forecasts, such as their sum.'
                            + ' To use this source, set the automation type to &quot;reporting&quot;.'), html);

        const onlyMisfits = page.sourceResultsHtml([], [summed], "forecasting");
        check("a search finding only the sum lists it rather than saying nothing matches",
              !onlyMisfits.includes("No matching data sources") && onlyMisfits.includes("Source 6"), onlyMisfits);
    """)
