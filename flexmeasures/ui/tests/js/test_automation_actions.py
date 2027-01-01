"""Browser checks for the automation page's inline action controls."""

import json
import re
from datetime import timedelta
from pathlib import Path

import pytest
from humanize import naturaldelta
from jinja2 import Environment, StrictUndefined

TEMPLATE = (
    Path(__file__).resolve().parents[2] / "templates/assets/asset_automations.html"
)

# The installed plugin types, as the view hands them to the page: one type, recorded under the generator base its plugin declares.
PLUGIN_AUTOMATION_TYPES = [
    {
        "type_id": "mock-ingestion",
        "display_name": "Mock ingestion",
        "source_type": "ingestor",
        "config_example": '{"sensor": "...", "input-sensor": "..."}',
        "parameters_example": '{"value": 42.0}',
        "source_model": "MockIngestionGenerator",
    }
]


@pytest.fixture(scope="module", autouse=True)
def setup_ui_test_data():
    """The inline-script checks do not need the UI suite's database fixtures."""


def automation_script(
    can_manage: bool,
    can_run: bool,
    has_children: bool = False,
    include_children: bool = True,
    can_change_monitoring: bool = True,
    can_assign_run_user: bool = True,
    user_account_id: int = 1,
) -> str:
    """Render inline JavaScript with representative registered automation types."""
    template = TEMPLATE.read_text()
    match = re.search(r'<script type="module">(.*?)</script>', template, re.DOTALL)
    assert match is not None
    # These tests execute the script with new Function, which cannot parse imports.
    # Remove the import after checking it exists; tests needing the helper pass it in.
    source, import_count = re.subn(
        r"^\s*import\s+\{\s*errorWithRetryAfter\s*\}\s+from\s+[^;]+;",
        "",
        match.group(1),
        count=1,
    )
    assert import_count == 1
    environment = Environment(autoescape=True, undefined=StrictUndefined)
    # The page reads a configured value through a filter the app registers, so both are supplied here.
    environment.filters["naturalized_timedelta"] = naturaldelta
    script = environment.from_string(source).render(
        asset={
            "id": 3,
            "account_id": 1,
            "owner": {"name": "Toy Account"},
            "child_assets": [object()] if has_children else [],
        },
        include_child_assets=include_children,
        user_can_manage_automations=can_manage,
        user_can_create_children=can_run,
        user_can_change_monitoring=can_change_monitoring,
        user_can_assign_run_user=can_assign_run_user,
        automation_types={
            "forecasting": "Forecasts",
            "scheduling": "Schedules",
            "mock-ingestion": "Mock ingestion",
        },
        always_shown_automation_types=["forecasting", "scheduling"],
        plugin_automation_types=PLUGIN_AUTOMATION_TYPES,
        automation_types_retrying_jobs=["forecasting", "scheduling", "reporting"],
        automation_types_retrying_dispatch=[
            "forecasting",
            "scheduling",
            "reporting",
            "mock-ingestion",
        ],
        config={"FLEXMEASURES_JOB_TTL": timedelta(days=7)},
        current_user={"id": 2, "account_id": user_account_id},
    )
    # An unrendered value would reach the browser as a syntax error, which reads as every check failing at once.
    assert (
        "{{" not in script
    ), "this helper does not render every Jinja value the page's script uses"
    assert '"mock-ingestion"' in script
    assert "Object.keys(automationTypes)" in script
    return script


def test_automation_actions_are_grouped_and_permission_gated(assert_js):
    style_match = re.search(r"<style>(.*?)</style>", TEMPLATE.read_text(), re.DOTALL)
    assert style_match is not None
    manager_script = automation_script(can_manage=True, can_run=True)
    runner_script = automation_script(can_manage=False, can_run=True)
    viewer_script = automation_script(can_manage=False, can_run=False)
    assert_js(f"""
        import {{ errorWithRetryAfter }} from "/js/ui-utils.js";
        // Keep the page's ready callback from trying to fetch data; exercise its row builder directly.
        const style = document.createElement("style");
        style.textContent = {json.dumps(style_match.group(1))};
        document.head.appendChild(style);
        window.$ = () => ({{ready: () => {{}}}});
        const manager = new Function("errorWithRetryAfter", {json.dumps(manager_script)}
            + "\\nreturn {{ AutomationRow, automationAjaxErrorMessage }};")(errorWithRetryAfter);
        const rateLimited = manager.automationAjaxErrorMessage({{
            status: 429, responseJSON: {{message: "Rate limited."}}, getResponseHeader: () => "300",
        }});
        check("rate limits show the retry time", rateLimited.includes("Rate limited.")
              && rateLimited.includes("Try again at"), rateLimited);
        const runner = new Function({json.dumps(runner_script)} + "\\nreturn {{ AutomationRow }};")();
        const viewer = new Function({json.dumps(viewer_script)} + "\\nreturn {{ AutomationRow }};")();
        const automation = {{
            id: 7, name: "Campus forecast", type: "forecasting", active: true,
            created_at: null, cronstr: "0 6 * * *", timezone: "Europe/Amsterdam",
            recurrence_description: "At 06:00", next_run: "2026-09-15T04:00:00+00:00",
        }};
        const row = manager.AutomationRow(automation);
        check("one menu holds all five controls", ["run-automation", "automation-edit", "automation-copy", "automation-toggle", "automation-delete"]
              .every(name => row.actions.includes(name)), row.actions);
        check("run now is no longer mixed with info", !row.info.includes("run-automation"), row.info);
        check("info stays its own button", row.info.includes("automation-info"), row.info);
        const holder = document.createElement("div");
        holder.innerHTML = row.actions;
        document.body.appendChild(holder);
        const toggle = holder.querySelector(".automation-actions .dropdown-toggle");
        check("the row offers a single Actions toggle", toggle !== null
              && holder.querySelectorAll(".automation-actions > .btn").length === 1, row.actions);
        check("the five actions sit in its menu as items",
              holder.querySelectorAll(".automation-actions .dropdown-menu .dropdown-item").length === 5,
              row.actions);
        const inactive = manager.AutomationRow({{...automation, active: false, next_run: null}});
        check("inactive action says Activate", inactive.actions.includes("Activate") && !inactive.actions.includes("Deactivate"), inactive.actions);
        const runnerRow = runner.AutomationRow(automation);
        check("a viewer who may only run gets just that item",
              runnerRow.actions.includes("run-automation") && !runnerRow.actions.includes("automation-delete"),
              runnerRow.actions);
        const readonly = viewer.AutomationRow(automation);
        check("read-only view has no action items", !readonly.actions.includes("dropdown-item"), readonly.actions);
        """)


def test_action_menu_is_legible_over_the_theme(assert_js):
    """The theme paints .dropdown-menu dark but only recolours <a> links, so button items need their own rule."""
    style_match = re.search(r"<style>(.*?)</style>", TEMPLATE.read_text(), re.DOTALL)
    assert style_match is not None
    manager_script = automation_script(can_manage=True, can_run=True)
    assert_js(f"""
        // Reproduce the site rule that paints every dropdown menu in the navigation colours.
        const theme = document.createElement("style");
        theme.textContent = `:root {{ --nav-default-color: #fff; --nav-hover-color: #fff;
            --nav-default-background-color: #1a3443; --nav-hover-background-color: #33576b;
            --white: #fff; --delete-color: #c21431; }}
          .dropdown-menu {{ color: var(--nav-default-color); background-color: var(--nav-default-background-color); }}`;
        document.head.appendChild(theme);
        const style = document.createElement("style");
        style.textContent = {json.dumps(style_match.group(1))};
        document.head.appendChild(style);
        window.$ = () => ({{ready: () => {{}}}});
        const manager = new Function({json.dumps(manager_script)} + "\\nreturn {{ AutomationRow }};")();
        const holder = document.createElement("div");
        holder.innerHTML = manager.AutomationRow({{
            id: 7, name: "Campus forecast", type: "forecasting", active: true,
            created_at: null, cronstr: "0 6 * * *", timezone: "Europe/Amsterdam",
            recurrence_description: "At 06:00", next_run: "2026-09-15T04:00:00+00:00",
        }}).actions;
        document.body.appendChild(holder);
        const menu = holder.querySelector(".dropdown-menu");
        const parse = value => (value.match(/\\d+/g) || []).slice(0, 3).map(Number);
        const luminance = ([r, g, b]) => {{
            const channel = c => {{ c /= 255; return c <= 0.03928 ? c / 12.92 : Math.pow((c + 0.055) / 1.055, 2.4); }};
            return 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b);
        }};
        const bg = parse(getComputedStyle(menu).backgroundColor);
        const items = [...menu.querySelectorAll(".dropdown-item")];
        const contrasts = items.map(item => {{
            const fg = parse(getComputedStyle(item).color);
            const [hi, lo] = [luminance(fg), luminance(bg)].sort((a, b) => b - a);
            return {{label: item.innerText.trim(), ratio: (hi + 0.05) / (lo + 0.05)}};
        }});
        check("every menu item is legible on the themed menu (AA, 4.5:1)",
              contrasts.every(c => c.ratio >= 4.5),
              contrasts.map(c => `${{c.label}} ${{c.ratio.toFixed(1)}}:1`).join(", "));
        """)


def test_a_name_with_an_apostrophe_survives_the_delete_confirmation(assert_js):
    """The name shown in the delete prompt is the one the automation carries.

    The row builder escapes the name into a data attribute, and the browser decodes
    character references while parsing, so reading the attribute back gives the original.
    """
    manager_script = automation_script(can_manage=True, can_run=True)
    assert_js(f"""
        window.$ = () => ({{ready: () => {{}}}});
        const manager = new Function({json.dumps(manager_script)} + "\\nreturn {{ AutomationRow }};")();
        const name = "Ronan's <b>day-ahead</b> & \\"nightly\\" forecast";
        const row = manager.AutomationRow({{
            id: 7, name, type: "forecasting", active: true,
            created_at: null, cronstr: "0 6 * * *", timezone: "Europe/Amsterdam",
            recurrence_description: "At 06:00", next_run: null,
        }});
        const holder = document.createElement("div");
        holder.innerHTML = row.actions;
        document.body.appendChild(holder);
        const del = holder.querySelector(".automation-delete");
        check("the delete control carries the name unescaped once read back",
              del.dataset.name === name, JSON.stringify(del.dataset.name));
        check("no character reference leaks into the name",
              !del.dataset.name.includes("&#") && !del.dataset.name.includes("&amp;"),
              JSON.stringify(del.dataset.name));
        check("the markup itself is escaped, so the name cannot inject elements",
              holder.querySelector("b") === null, row.actions);
        """)


# The page's row builder calls the shared time helper, which lives in a classic script
# rather than a module, so it is loaded here the way the page itself loads it.
LOAD_TIME_HELPERS = """
    // The real page loads jQuery and the charting libraries first, and the helper file
    // reaches for all three as it runs. A chainable no-op stands in for whatever it touches.
    const noop = new Proxy(function () {}, {get: () => noop, apply: () => noop});
    window.$ = noop;
    window.jQuery = noop;
    window.vega = noop;
    window.d3 = noop;
    await new Promise((resolve, reject) => {
        const tag = document.createElement("script");
        tag.src = "/js/flexmeasures.js";
        tag.onload = resolve;
        tag.onerror = () => reject(new Error("could not load flexmeasures.js"));
        document.head.appendChild(tag);
    });
    check("the shared time helper is loaded", typeof getHumanFriendlyDeltaOrTimeStr === "function");
"""


def test_the_next_run_reads_as_a_delta_with_the_clock_time_on_hover(assert_js):
    """Review of #2294: say "in 6 minutes" rather than a date, and keep the precise time on hover."""
    manager_script = automation_script(can_manage=True, can_run=True)
    assert_js(f"""
        {LOAD_TIME_HELPERS}
        const manager = new Function({json.dumps(manager_script)} + "\\nreturn {{ AutomationRow }};")();
        // Half a minute past six, so that the helper's rounding down still lands on six.
        const soon = new Date(Date.now() + 6.5 * 60 * 1000).toISOString();
        const automation = {{
            id: 7, name: "Campus forecast", type: "forecasting", active: true, asset: 3,
            "created-at": null, cron: "0 6 * * *", timezone: "Europe/Amsterdam",
            "recurrence-description": "At 06:00", "next-run": soon,
        }};
        const cell = manager.AutomationRow(automation)["next-run"].display;
        const holder = document.createElement("div");
        holder.innerHTML = cell;
        const span = holder.querySelector("span");
        check("a run six minutes off is said to be in six minutes",
              span.textContent.trim() === "in 6 minutes", span.textContent);
        check("the precise time waits on hover", /\\d{{2}} \\w+ \\d{{4}}, \\d{{2}}:\\d{{2}}/.test(span.title), span.title);
        check("the hover names the clock the time is read on",
              span.title.startsWith("Europe/Amsterdam:"), span.title);
        check("the hover also carries the recurrence", span.title.includes("0 6 * * *"), span.title);

        // Beyond a week there is no useful delta left, so the cell falls back to the schedule's own clock.
        const distant = new Date(Date.now() + 40 * 24 * 3600 * 1000).toISOString();
        const far = manager.AutomationRow({{...automation, "next-run": distant}})["next-run"].display;
        const farSpan = Object.assign(document.createElement("div"), {{innerHTML: far}}).querySelector("span");
        check("a distant run is dated rather than described",
              /\\d{{2}} \\w+ \\d{{4}}/.test(farSpan.textContent), farSpan.textContent);
        check("and it is dated on the automation's clock, not the viewer's",
              farSpan.textContent.trim() === farSpan.title.replace("Europe/Amsterdam: ", "").replace(" (0 6 * * *)", ""),
              `${{farSpan.textContent}} vs ${{farSpan.title}}`);

        // Sorting still runs on the moment itself, not on the words shown.
        const order = manager.AutomationRow(automation)["next-run"].order;
        check("the column still sorts on the moment", order === new Date(soon).getTime(), String(order));
        """)


def test_created_at_is_read_on_the_automations_own_clock(assert_js):
    manager_script = automation_script(can_manage=True, can_run=True)
    assert_js(f"""
        {LOAD_TIME_HELPERS}
        const manager = new Function({json.dumps(manager_script)} + "\\nreturn {{ AutomationRow }};")();
        // A moment that falls on a different date in Auckland than it does in UTC.
        const created = "2026-07-11T22:00:00+00:00";
        const cell = manager.AutomationRow({{
            id: 7, name: "Campus forecast", type: "forecasting", active: true, asset: 3,
            "created-at": created, cron: "0 6 * * *", timezone: "Pacific/Auckland",
            "recurrence-description": "At 06:00", "next-run": null,
        }})["created-at"].display;
        const span = Object.assign(document.createElement("div"), {{innerHTML: cell}}).querySelector("span");
        check("the hover names the automation's timezone",
              span.title.startsWith("Pacific/Auckland:"), span.title);
        check("the hover reads the moment on that clock, a day later than in UTC",
              span.title.includes("12 Jul 2026") && span.title.includes("10:00"), span.title);
        check("the raw stored timestamp is no longer what hovering shows",
              !span.title.includes("T22:00:00"), span.title);
        """)


def test_the_asset_column_appears_only_when_the_listing_spans_several_assets(assert_js):
    """An asset's own listing needs no Asset column; one that reaches below it does."""
    spanning = automation_script(
        can_manage=True, can_run=True, has_children=True, include_children=True
    )
    narrowed = automation_script(
        can_manage=True, can_run=True, has_children=True, include_children=False
    )
    childless = automation_script(
        can_manage=True, can_run=True, has_children=False, include_children=True
    )
    assert_js(f"""
        {LOAD_TIME_HELPERS}
        const automation = {{
            id: 7, name: "Campus forecast", type: "forecasting", active: true, asset: 4,
            "asset-name": "Rooftop PV", "created-at": null, cron: "0 6 * * *",
            timezone: "Europe/Amsterdam", "recurrence-description": "At 06:00", "next-run": null,
        }};
        const rowOf = (script) => new Function(script + "\\nreturn {{ AutomationRow }};")().AutomationRow(automation);
        const spanning = rowOf({json.dumps(spanning)});
        check("the row names the asset the automation is defined on",
              spanning["asset-name"].includes("Rooftop PV"), spanning["asset-name"]);
        check("and links to that asset's own automations page",
              spanning["asset-name"].includes('href="/assets/4/automations"'), spanning["asset-name"]);
        """)
    # The column set itself is decided in makeAutomationsTable, which reads the same two flags.
    for label, script, expected in [
        ("spanning", spanning, True),
        ("narrowed", narrowed, False),
        ("childless", childless, False),
    ]:
        shows_column = (
            'assetHasChildren && includeChildAssets ? [{ data: "asset-name", title: "Asset" }]'
            in script
        )
        assert shows_column, "the column is still chosen by those two flags"
        wants = ("let includeChildAssets = true" in script) and (
            "const assetHasChildren = true" in script
        )
        assert (
            wants is expected
        ), f"{label} should{'' if expected else ' not'} span several assets"


def test_the_listing_shows_each_automations_id_first(assert_js):
    """As the listings of assets, organisations and sensors do, the first column holds the ID, while the table still opens on the most recently created."""
    scripts = {
        "spanning": automation_script(
            can_manage=True, can_run=True, has_children=True, include_children=True
        ),
        "childless": automation_script(can_manage=False, can_run=False),
    }
    for label, script in scripts.items():
        assert_js(f"""
            // Capture the options the page hands DataTables, instead of drawing the table.
            let options = null;
            window.$ = () => ({{ready: () => {{}}, DataTable: (given) => {{ options = given; }}}});
            window.$.fn = {{dataTable: {{isDataTable: () => false}}}};
            const page = new Function({json.dumps(script)} + "\\nreturn {{ makeAutomationsTable }};")();
            page.makeAutomationsTable("forecasting", []);
            eq("{label}: the first column is the ID", options.columns[0].data, "id");
            eq("{label}: titled as on the other listings", options.columns[0].title, "ID");
            check("{label}: and it can be sorted on", options.columns[0].orderable !== false, options.columns[0]);
            eq("{label}: the table still opens on Created At, newest first",
               [options.columns[options.order[0][0]].data, options.order[0][1]], ["created-at", "desc"]);
            """)


def automation_tabs_html(
    shown_at_first: tuple[str, ...] = ("forecasting", "scheduling"),
    counts_at_first: dict[str, int] | None = None,
) -> str:
    """The type tabs as the page renders them, for a server with one plugin type."""
    match = re.search(
        r'(<ul class="nav nav-tabs" id="automationTypeTabs" role="tablist">.*?</ul>)',
        TEMPLATE.read_text(),
        re.DOTALL,
    )
    assert match is not None
    environment = Environment(autoescape=True, undefined=StrictUndefined)
    return environment.from_string(match.group(1)).render(
        automation_types={
            "forecasting": "Forecasts",
            "scheduling": "Schedules",
            "mock-ingestion": "Mock ingestion",
        },
        automation_types_shown_at_first=set(shown_at_first),
        automation_counts_at_first=counts_at_first or {},
        automation_type_open_at_first="forecasting",
    )


def test_a_plugin_types_tab_shows_only_while_the_listing_holds_one(assert_js):
    """A server's plugin types do not each put a tab on every asset, only on those whose listing has one of them."""
    assert_js(f"""
        document.body.insertAdjacentHTML("beforeend", {json.dumps(automation_tabs_html())});
        const shownTabs = [];
        window.bootstrap = {{ Tab: {{ getOrCreateInstance: (el) => ({{ show: () => {{
            document.querySelectorAll('button[data-bs-toggle="tab"]').forEach(b => b.classList.remove("active"));
            el.classList.add("active");
            shownTabs.push(el.id);
        }} }}) }} }};
        window.$ = () => ({{ready: () => {{}}}});
        const page = new Function({json.dumps(automation_script(can_manage=True, can_run=True))}
            + "\\nreturn {{ showTabsInUse, list: (automations) => {{ lastListedAutomations = automations; }}, setFilter: (value) => {{ monitoringFilter = value; }} }};")();
        const hidden = (typeId) => document.getElementById(`${{typeId}}-tab`).closest(".nav-item").classList.contains("d-none");
        // Bootstrap's arrow keys, Home and End skip disabled tabs, not hidden ones, so a hidden tab must be disabled as well.
        const disabled = (typeId) => document.getElementById(`${{typeId}}-tab`).disabled;

        check("the page arrives with the plugin tab hidden", hidden("mock-ingestion"), "");
        check("and disabled, so the arrow keys pass it by", disabled("mock-ingestion"), "");
        check("and the built-in tabs shown", !hidden("forecasting") && !hidden("scheduling"), "");

        page.list([{{id: 1, type: "forecasting"}}]);
        page.showTabsInUse();
        check("a listing without the plugin type keeps its tab hidden", hidden("mock-ingestion"), "");
        check("while an empty built-in tab stays", !hidden("scheduling"), "");

        page.list([{{id: 2, type: "mock-ingestion", monitored: true}}]);
        page.setFilter("unmonitored");
        page.showTabsInUse();
        check("a listing holding the plugin type shows its tab, whatever the monitoring filter", !hidden("mock-ingestion"), "");
        check("and makes it reachable by keyboard again", !disabled("mock-ingestion"), "");

        document.getElementById("forecasting-tab").classList.remove("active");
        document.getElementById("mock-ingestion-tab").classList.add("active");
        page.list([]);
        page.showTabsInUse();
        check("the tab hides again once the listing no longer holds the type", hidden("mock-ingestion"), "");
        check("and is disabled again", disabled("mock-ingestion"), "");
        eq("the first tab still shown comes to the front", shownTabs, ["forecasting-tab"]);
    """)


def test_a_plugin_types_tab_the_first_listing_holds_arrives_shown(assert_js):
    """The view tells which plugin tabs the first listing holds, so they are there from the start rather than popping in."""
    tabs = automation_tabs_html(
        shown_at_first=("forecasting", "scheduling", "mock-ingestion")
    )
    assert_js(f"""
        document.body.insertAdjacentHTML("beforeend", {json.dumps(tabs)});
        const tab = document.getElementById("mock-ingestion-tab");
        check("the plugin tab arrives shown", !tab.closest(".nav-item").classList.contains("d-none"), "");
        check("and enabled", !tab.disabled, "");
    """)


def test_each_tab_counts_the_automations_its_table_lists(assert_js):
    """A tab says how many automations it lists, so what an asset has shows without opening each tab."""
    assert_js(f"""
        document.body.insertAdjacentHTML("beforeend", {json.dumps(automation_tabs_html())});
        window.$ = () => ({{ready: () => {{}}}});
        const page = new Function({json.dumps(automation_script(can_manage=True, can_run=True))}
            + "\\nreturn {{ showTabCounts, list: (automations) => {{ lastListedAutomations = automations; }}, setFilter: (value) => {{ monitoringFilter = value; }} }};")();
        const label = (typeId) => document.getElementById(`${{typeId}}-tab`).textContent.trim();

        eq("an empty asset arrives with zero counts", label("scheduling"), "Schedules (0)");

        page.list([
            {{id: 1, type: "forecasting", monitored: true}},
            {{id: 2, type: "forecasting", monitored: false}},
            {{id: 3, type: "mock-ingestion", monitored: true}},
        ]);
        page.showTabCounts();
        eq("each tab counts its own type", label("forecasting"), "Forecasts (2)");
        eq("a plugin tab is counted too", label("mock-ingestion"), "Mock ingestion (1)");
        eq("a type without automations says zero", label("scheduling"), "Schedules (0)");

        page.setFilter("monitored");
        page.showTabCounts();
        eq("the count follows the monitoring filter, as the table does", label("forecasting"), "Forecasts (1)");
    """)


def test_a_tab_arrives_with_the_count_of_the_first_listing():
    """The view counts the first listing, so the numbers are there from the start rather than popping in."""
    tabs = automation_tabs_html(
        shown_at_first=("forecasting", "scheduling", "mock-ingestion"),
        counts_at_first={"forecasting": 2, "mock-ingestion": 1},
    )
    assert 'Forecasts <span class="automation-count">(2)</span>' in tabs
    assert 'Schedules <span class="automation-count">(0)</span>' in tabs
    assert 'Mock ingestion <span class="automation-count">(1)</span>' in tabs
