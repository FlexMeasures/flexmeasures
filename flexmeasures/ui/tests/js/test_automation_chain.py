"""Browser checks for the chain of automations drawn in an automation's details."""

import json

import pytest

# The page's script is rendered by one helper, which asserts that it leaves no Jinja value behind.
from test_automation_actions import automation_script


@pytest.fixture(scope="module", autouse=True)
def setup_ui_test_data():
    """The inline-script checks do not need the UI suite's database fixtures."""


def test_the_chain_of_an_automation_is_drawn_from_first_to_last(assert_js):
    script = automation_script(can_manage=True, can_run=True)
    assert_js(f"""
        // Keep the page's ready callback from trying to fetch data; exercise its helpers directly.
        window.$ = () => ({{ready: () => {{}}}});
        const page = new Function({json.dumps(script)} + "\\nreturn {{ chainGraph, automationsById, hasListedDependents }};")();
        // Automation 5 is not listed here, 7 and 5 are waited for by 8, 8 by 9 (also when it fails), and 10 stands apart.
        for (const automation of [
            {{id: 7, name: "Pull meter data", "depends-on": []}},
            {{id: 8, name: "Net report", "depends-on": [{{automation: 7, "allow-failure": false}}, {{automation: 5, "allow-failure": false}}]}},
            {{id: 9, name: "Forecast the net consumption of the community", "depends-on": [{{automation: 8, "allow-failure": true}}]}},
            {{id: 10, name: "Unrelated", "depends-on": []}},
        ]) {{
            page.automationsById.set(automation.id, {{
                type: "forecasting", asset: 3, "asset-name": "site", "recurrence-description": "Every hour", timezone: "UTC", active: true, ...automation,
            }});
        }}
        const svg = new DOMParser().parseFromString(page.chainGraph(8), "text/html").querySelector("svg");
        const nodes = [...svg.querySelectorAll(".chain-node")];
        const x = (id) => Number(svg.querySelector(`.chain-node[data-automation-id="${{id}}"] rect`).getAttribute("x"));
        eq("the chain holds what this one waits for and what waits for it, and nothing else",
           nodes.map((node) => Number(node.dataset.automationId)).sort(), [5, 7, 8, 9]);
        eq("the automations waited for come first", [x(5) === x(7), x(7) < x(8), x(8) < x(9)], [true, true, true]);
        eq("this automation stands out", svg.querySelector(".chain-node-current").dataset.automationId, "8");
        eq("an automation not listed here says so", svg.querySelector('.chain-node[data-automation-id="5"] title').textContent, "5 (not listed here)");
        eq("one arrow per dependency, dashed where failure is allowed",
           [...svg.querySelectorAll(".chain-arrow")].map((arrow) => arrow.hasAttribute("stroke-dasharray")).sort(), [false, false, true]);
        check("a long name is cut short, and kept whole in its tooltip",
              svg.querySelector('.chain-node[data-automation-id="9"] text').textContent.endsWith("…")
              && svg.querySelector('.chain-node[data-automation-id="9"] title').textContent.includes("community"));
        check("an automation outside any chain says so", page.chainGraph(10).includes("No automation listed here"));
        eq("only an automation that another listed one waits for offers to run with downstream",
           [7, 8, 9, 10].map((id) => page.hasListedDependents({{id}})), [true, true, false, false]);
    """)


def test_a_chain_tells_more_on_hover_and_links_to_its_automations(assert_js):
    script = automation_script(can_manage=True, can_run=True)
    assert_js(f"""
        // Keep the page's ready callback from trying to fetch data; exercise its helpers directly.
        window.$ = () => ({{ready: () => {{}}}});
        const opened = [];
        const opener = {{getOrCreateInstance: (element) => ({{show: () => opened.push(element.id)}})}};
        window.bootstrap = {{Tab: opener, Modal: opener}};
        const page = new Function({json.dumps(script)} + "\\nreturn {{ chainGraph, automationsById, openLinkedAutomation }};")();
        for (const automation of [
            {{id: 7, type: "mock-ingestion", name: "Pull <meter> data", asset: 3, "asset-name": "site", "recurrence-description": "Every hour", timezone: "UTC", active: true, "depends-on": []}},
            {{id: 8, type: "forecasting", name: "Forecast", asset: 12, "asset-name": "battery", "recurrence-description": "Every day", timezone: "Europe/Amsterdam", active: false,
              "depends-on": [{{automation: 7, "allow-failure": true}}, {{automation: 5, "allow-failure": false}},
                             {{automation: 4, "allow-failure": false, name: "Public prices", asset: 2, "asset-name": "NL zone"}}]}},
        ]) {{
            page.automationsById.set(automation.id, automation);
        }}
        const doc = new DOMParser().parseFromString(page.chainGraph(7), "text/html");
        const node = (id) => doc.querySelector(`.chain-node[data-automation-id="${{id}}"]`);
        eq("hovering tells the type, the asset and its ID, the recurrence and whether it is active",
           node(8).querySelector("title").textContent.split("\\n"),
           ["8: Forecast", "Forecasts", "On battery (asset 12)", "Every day, Europe/Amsterdam", "Inactive"]);
        eq("another automation links to its own asset, with its details open",
           node(8).querySelector("a").getAttribute("href"), "/assets/12/automations?automation=8");
        eq("the one being read links nowhere", node(7).querySelector("a"), null);
        eq("one that may not be read has nowhere to link to", node(5).querySelector("a"), null);
        eq("one that may not be read stays a bare ID", node(5).querySelector("title").textContent, "5 (not listed here)");
        eq("one that may be read, but is not listed here, links to its own asset",
           node(4).querySelector("a").getAttribute("href"), "/assets/2/automations?automation=4");
        eq("hovering tells as much as is known about one that is not listed here",
           node(4).querySelector("title").textContent.split("\\n"), ["4: Public prices", "On NL zone (asset 2)", "Not listed here"]);
        check("its box names it", node(4).querySelector("text").textContent.includes("Public prices"));
        eq("hovering over an arrow says what a failure does",
           [...doc.querySelectorAll(".chain-arrow")].map((arrow) => arrow.parentNode.querySelector("title").textContent),
           ["Forecast runs even if Pull <meter> data fails", "Forecast is skipped if Automation 5 fails", "Forecast is skipped if Public prices fails"]);
        check("what the arrows mean is spelled out", doc.body.textContent.includes("unless that arrow is dashed"));

        document.body.insertAdjacentHTML("beforeend", '<button id="mock-ingestion-tab"></button><div id="AutomationInfoModal-7"></div>');
        page.openLinkedAutomation(7);
        eq("the tab of its type comes first, as a panel in a hidden tab does not open", opened, ["mock-ingestion-tab", "AutomationInfoModal-7"]);
    """)


def test_the_scope_decides_what_the_waits_for_list_and_the_chain_go_by(assert_js):
    script = automation_script(can_manage=True, can_run=True)
    assert_js(f"""
        // Keep the page's ready callback from trying to fetch data; exercise its helpers directly.
        window.$ = () => ({{ready: () => {{}}}});
        const page = new Function({json.dumps(script)} + `
            \\nreturn {{ fillDependsOnPicker, chainGraph, automationsById, scopedAutomations, setScope: (scope) => {{ automationScope = scope; }}, showAll: (all) => {{ chainShowsAll = all; }} }};`)();
        document.body.insertAdjacentHTML("beforeend", '<div id="picker"></div>');
        const details = {{type: "forecasting", "asset-name": "site", cron: "0 * * * *", timezone: "UTC", "recurrence-description": "Every hour", active: true}};
        // 7 is on this asset (3), 8 on a sub-asset waiting for 7, and 20 on a public asset, which 7 waits for.
        for (const automation of [
            {{...details, id: 7, name: "Pull", asset: 3, "depends-on": [{{automation: 20, "allow-failure": false}}]}},
            {{...details, id: 8, name: "Forecast", asset: 4, "depends-on": [{{automation: 7, "allow-failure": false}}]}},
        ]) {{
            page.automationsById.set(automation.id, automation);
        }}
        const prices = {{...details, id: 20, name: "Public prices", asset: 1, "asset-name": "NL", "depends-on": []}};
        page.scopedAutomations.set("public", [prices]);
        page.scopedAutomations.set("all", [...page.automationsById.values(), prices]);
        const offered = () => [...document.querySelectorAll("#picker input")].map((box) => Number(box.value));
        const drawn = (id) => [...new DOMParser().parseFromString(page.chainGraph(id), "text/html").querySelectorAll(".chain-node")]
            .map((node) => Number(node.dataset.automationId)).sort((a, b) => a - b);

        page.fillDependsOnPicker("#picker");
        eq("by default, the list holds what is on this page", offered(), [7, 8]);
        page.setScope("asset");
        page.fillDependsOnPicker("#picker");
        eq("it can narrow down to this asset", offered(), [7]);
        page.setScope("public");
        page.fillDependsOnPicker("#picker");
        eq("it can show public automations", offered(), [20]);
        page.setScope("all");
        page.fillDependsOnPicker("#picker", 7);
        eq("it can show everything, except the automation being edited", offered(), [8, 20]);
        page.setScope("public");
        page.fillDependsOnPicker("#picker", null, [{{automation: 8}}]);
        eq("what it already waits for stays on offer", offered(), [20, 8]);
        check("and keeps its name", document.querySelector("#picker").textContent.includes("8: Forecast"));

        page.setScope("all");
        eq("a chain follows every automation in scope", drawn(8), [7, 8, 20]);
        const title = new DOMParser().parseFromString(page.chainGraph(8), "text/html").querySelector('.chain-node[data-automation-id="20"] title');
        check("with all there is to tell about one beyond this page", title.textContent.includes("Every hour"));
        page.setScope("public");
        eq("and stops where the scope ends, at what is waited for", drawn(8), [7, 8]);

        page.setScope("listed");
        page.automationsById.set(10, {{...details, id: 10, name: "Unrelated", asset: 3, "depends-on": []}});
        eq("by default, an unrelated automation stays out", drawn(8), [7, 8, 20]);
        page.showAll(true);
        eq("showing all brings it in", drawn(8), [7, 8, 10, 20]);
        check("also for an automation outside any chain", !page.chainGraph(10).includes("No automation listed here"));
        page.showAll(false);
        check("which otherwise says so", page.chainGraph(10).includes("No automation listed here"));
    """)


def test_a_validation_error_reads_as_a_sentence(assert_js):
    script = automation_script(can_manage=True, can_run=True)
    assert_js(f"""
        // Keep the page's ready callback from trying to fetch data; exercise its helpers directly.
        window.$ = () => ({{ready: () => {{}}}});
        const page = new Function({json.dumps(script)} + "\\nreturn {{ automationAjaxErrorMessage, apiError }};")();
        const loop = "Automation 3 would end up waiting for itself.";
        const body = {{message: {{json: {{"depends-on": [loop]}}}}}};
        eq("the loop error says just that", page.apiError({{responseText: JSON.stringify(body)}}, "fallback"), loop);
        eq("the same goes for the other way of reporting one", page.automationAjaxErrorMessage({{responseJSON: body}}), loop);
        eq("another field is named", page.apiError({{responseText: JSON.stringify({{message: {{cron: ["Not a valid cron string."]}}}})}}, "fallback"),
           "cron: Not a valid cron string.");
        eq("a plain message stays as it is", page.apiError({{responseText: JSON.stringify({{message: "Nope"}})}}, "fallback"), "Nope");
    """)


def test_a_run_says_what_it_set_off(assert_js):
    script = automation_script(can_manage=True, can_run=True)
    assert_js(f"""
        // Keep the page's ready callback from trying to fetch data; exercise its helpers directly.
        window.$ = () => ({{ready: () => {{}}}});
        const page = new Function({json.dumps(script)} + "\\nreturn {{ runMessage }};")();
        eq("a run with jobs counts them", page.runMessage(7, {{"n-jobs": 2}}), "Queued 2 jobs for automation 7.");
        eq("one job is one job", page.runMessage(7, {{"n-jobs": 1}}), "Queued 1 job for automation 7.");
        eq("a run without a count still says so", page.runMessage(7, {{}}), "Queued the jobs for automation 7.");
        eq("nothing to queue is no zero count", page.runMessage(7, {{"n-jobs": 0}}), "Automation 7 had nothing to queue.");
        eq("running a chain says what became of the rest",
           page.runMessage(7, {{runs: [], message: "Started 1 run, and 1 run waits for it.", excluded: [{{automation: 5, reason: "It is inactive."}}]}}),
           "Started 1 run, and 1 run waits for it. Automation 5 does not run.");
        eq("several that do not run are counted as such",
           page.runMessage(7, {{runs: [], message: "Started 1 run.", excluded: [{{automation: 5}}, {{automation: 6}}]}}),
           "Started 1 run. Automations 5, 6 do not run.");
    """)


def test_deleting_an_automation_tells_what_waits_for_it(assert_js):
    script = automation_script(can_manage=True, can_run=True)
    assert_js(f"""
        // Keep the page's ready callback from trying to fetch data; exercise its helpers directly.
        window.$ = () => ({{ready: () => {{}}}});
        const page = new Function({json.dumps(script)} + "\\nreturn {{ deleteQuestion }};")();
        eq("nothing waiting, nothing to tell", page.deleteQuestion("Pull", []), "Delete automation 'Pull'?");
        eq("details out of reach, nothing to tell", page.deleteQuestion("Pull", null), "Delete automation 'Pull'?");
        const question = page.deleteQuestion("Pull", [{{automation: 8, name: "Forecast"}}, {{automation: 5}}]);
        check("what waits for it is named", question.includes("- 8: Forecast"));
        check("one that may not be read is a bare ID", question.includes("- Automation 5"));
        check("and it says what comes of them", question.includes("will run without it from now on"));
    """)


def test_a_run_plan_shows_what_runs_and_lets_a_branch_be_excluded(assert_js):
    script = automation_script(can_manage=True, can_run=True)
    assert_js(f"""
        // Keep the page's ready callback from trying to fetch data; exercise its helpers directly.
        window.$ = () => ({{ready: () => {{}}}});
        const page = new Function({json.dumps(script)} + "\\nreturn {{ runPlanSelection, runPlanStructure, runPlanBranches, runPlanHtml, runPlanQuery, runPlanLookupQuery, runPlanWarnings, AutomationRow, automationsById }};")();
        // 9 waits for 4 and 7, and 7 waits for 2 and 5, of which 5 is one the user may not run.
        const plan = {{automationId: 9, include: "upstream", exclude: new Set(), steps: [
            {{automation: 2, "waits-for": [], name: "Tariffs", "asset-name": "site"}},
            {{automation: 4, "waits-for": [], name: "Meters", "asset-name": "site"}},
            {{automation: 7, "waits-for": [2, 5], name: "Prices", "asset-name": "site"}},
            {{automation: 9, "waits-for": [4, 7], name: "<b>Forecast</b>", "asset-name": "site"}},
        ], excluded: [{{automation: 5, reason: "You may not run this automation.", name: "Public prices", "waited-for-by": [7]}}]}};
        eq("what runs is what the server says runs", page.runPlanSelection(plan), [2, 4, 7, 9]);
        eq("the IDs show the order, with what can run side by side next to each other", page.runPlanStructure(plan), "2, 4 → 7 → 9");
        eq("only automations that come together can be chosen between, not one that cannot run", [...page.runPlanBranches(plan)].sort(), [4, 7]);
        const doc = new DOMParser().parseFromString(page.runPlanHtml(plan), "text/html");
        const row = (id) => doc.querySelector(`li[data-automation-id="${{id}}"]`);
        check("what will not run says why", row(5).textContent.includes("Won't run. You may not run this automation."));
        check("and which step waits for it", row(5).textContent.includes("Prices waits for it"));
        check("a step names what it waits for that does not run, too", row(7).textContent.includes("Waits for 2, 5"));
        check("it has no box to tick", row(5).querySelector("input") === null);
        check("a branch has a ticked box", row(7).querySelector("input").checked);
        check("this automation is pointed out", row(9).textContent.includes("This automation"));
        eq("a name stays text", row(9).querySelector("b"), null);
        check("there is nothing to warn about while it is not known what an excluded one last did", !doc.body.textContent.includes("will likely fail"));
        eq("nothing is excluded by default", page.runPlanQuery(plan), "with-upstream=true");
        eq("and the plan is asked for the same way", page.runPlanLookupQuery(plan), "include=upstream");

        // The server answers again for 7 left out, which takes along 2.
        const without7 = {{...plan, exclude: new Set([7]), steps: [
            {{automation: 4, "waits-for": [], name: "Meters"}},
            {{automation: 9, "waits-for": [4, 7], name: "Forecast"}},
        ], excluded: [
            {{automation: 7, reason: "You left it out.", name: "Prices", "waited-for-by": [9]}},
            {{automation: 2, reason: "Only runs for Prices, which you left out.", name: "Tariffs", "waited-for-by": []}},
        ]}};
        eq("what was left out can be ticked again, along with what it came together with", [...page.runPlanBranches(without7)].sort(), [4, 7]);
        eq("the IDs follow", page.runPlanStructure(without7), "4 → 9");
        eq("and so does the request", page.runPlanQuery(without7), "with-upstream=true&exclude=7");
        eq("and so does the plan's", page.runPlanLookupQuery(without7), "include=upstream&exclude=7");
        const unticked = new DOMParser().parseFromString(page.runPlanHtml(without7), "text/html");
        check("its box stays there to tick again", !unticked.querySelector('li[data-automation-id="7"] input').checked);
        check("it says why it won't run", unticked.querySelector('li[data-automation-id="7"]').textContent.includes("You left it out."));
        check("what it takes along says so", unticked.querySelector('li[data-automation-id="2"]').textContent.includes("Only runs for Prices, which you left out."));

        // Of those that won't run, one never succeeded and one did.
        const stale = {{...without7, excluded: [
            {{automation: 7, reason: "You left it out.", name: "Prices", "waited-for-by": [9], "last-succeeded-at": null}},
            {{automation: 4, reason: "It is inactive.", name: "Meters", "waited-for-by": [9], "last-succeeded-at": "2026-08-05T01:00:00+00:00"}},
        ], steps: [{{automation: 9, "waits-for": [], name: "Forecast"}}]}};
        const staleDoc = new DOMParser().parseFromString(page.runPlanHtml(stale), "text/html");
        eq("one that never succeeded is warned about, naming what will likely fail", page.runPlanWarnings(stale),
           ["Prices has never run successfully, so Forecast will likely fail."]);
        check("and its row says so", staleDoc.querySelector('li[data-automation-id="7"]').textContent.includes("Never ran successfully"));
        check("one that did says when", staleDoc.querySelector('li[data-automation-id="4"]').textContent.includes("Last succeeded"));

        // 2 is waited for by 7 and 8, which branch off.
        const down = {{automationId: 2, include: "downstream", exclude: new Set(), excluded: [], steps: [
            {{automation: 2, "waits-for": [], name: "Tariffs"}},
            {{automation: 7, "waits-for": [2], name: "Prices"}},
            {{automation: 8, "waits-for": [2], name: "Costs"}},
        ]}};
        eq("downstream shows the same way", page.runPlanStructure(down), "2 → 7, 8");
        eq("and its branches can be chosen between", [...page.runPlanBranches(down)].sort(), [7, 8]);
        eq("and its request says so", page.runPlanQuery(down), "with-downstream=true");
        const held = {{...down, excluded: [{{automation: 9, reason: "You may not run this automation."}}]}};
        check("a downstream automation one may not run is excluded, and the rest still runs",
              page.runPlanHtml(held).includes("Won't run. You may not run this automation.") && !page.runPlanHtml(held).includes("cannot be run"));

        const row8 = page.AutomationRow({{id: 8, name: "Forecast", type: "forecasting", active: true, "depends-on": [{{automation: 4}}]}});
        const row4 = page.AutomationRow({{id: 4, name: "Meters", type: "forecasting", active: true, "depends-on": []}});
        check("an automation that waits for another offers to run up to it", row8.actions.includes("Run up to here"));
        check("one that waits for nothing does not", !row4.actions.includes("Run up to here"));
    """)


def test_the_waits_for_picker_ticks_what_an_automation_waits_for(assert_js):
    script = automation_script(can_manage=True, can_run=True)
    assert_js(f"""
        // Keep the page's ready callback from trying to fetch data; exercise its helpers directly.
        window.$ = () => ({{ready: () => {{}}}});
        const page = new Function({json.dumps(script)} + "\\nreturn {{ fillDependsOnPicker, dependsOnValues, automationsById }};")();
        document.body.insertAdjacentHTML("beforeend", '<div id="picker"></div><input type="checkbox" id="allowFailure">');
        for (const automation of [
            {{id: 7, name: "Pull meter data", "asset-name": "site", cron: "0 * * * *", timezone: "UTC"}},
            {{id: 8, name: "<b>Net report</b>", "asset-name": "site", cron: "*/15 * * * *", timezone: "UTC"}},
            {{id: 9, name: "Forecast", "asset-name": "battery", cron: "0 6 * * *", timezone: "UTC"}},
        ]) {{
            page.automationsById.set(automation.id, automation);
        }}
        page.fillDependsOnPicker("#picker", 9, [{{automation: 7, "allow-failure": false}}, {{automation: 5, "allow-failure": false}}]);
        const rows = [...document.querySelectorAll("#picker label")];
        const boxes = () => [...document.querySelectorAll("#picker input")];
        eq("every other automation is offered, and one on another page is kept", boxes().map((box) => box.value), ["7", "8", "5"]);
        eq("what it waits for is ticked", boxes().map((box) => box.checked), [true, false, true]);
        check("a row names the asset and the recurrence", rows[1].textContent.includes("site, */15 * * * *, UTC"));
        eq("a name stays text", rows[1].querySelector("b"), null);
        page.automationsById.clear();
        page.fillDependsOnPicker("#picker");
        check("an empty list says so", document.querySelector("#picker").textContent.includes("No automations to wait for"));
        eq("and there is nothing to tick", page.dependsOnValues("#picker", "#allowFailure"), []);
        for (const id of [7, 8, 9]) {{
            page.automationsById.set(id, {{id, name: "Automation", "asset-name": "site", cron: "0 * * * *", timezone: "UTC"}});
        }}
        page.fillDependsOnPicker("#picker", 9, [{{automation: 7, "allow-failure": false}}, {{automation: 5, "allow-failure": false}}]);
        document.querySelectorAll("#picker label")[1].click();
        eq("a click anywhere on a row ticks its box, and is sent along",
           page.dependsOnValues("#picker", "#allowFailure").map((dependency) => dependency.automation), [7, 8, 5]);
    """)


@pytest.mark.parametrize(
    "has_children, include_children, expected",
    [
        (
            True,
            True,
            [
                "This asset and the assets below it",
                "This asset only",
                "Automations on public assets",
                "Every automation you can see",
            ],
        ),
        (
            True,
            False,
            [
                "This asset only",
                "Automations on public assets",
                "Every automation you can see",
            ],
        ),
        (
            False,
            True,
            [
                "This asset only",
                "Automations on public assets",
                "Every automation you can see",
            ],
        ),
    ],
)
def test_the_scopes_to_pick_from_are_named_by_what_they_hold(
    assert_js, has_children, include_children, expected
):
    """Only with the assets below it listed is there more on the page than this asset, so only then are both offered."""
    script = automation_script(
        can_manage=True,
        can_run=True,
        has_children=has_children,
        include_children=include_children,
    )
    assert_js(f"""
        // Keep the page's ready callback from trying to fetch data; exercise its helpers directly.
        window.$ = () => ({{ready: () => {{}}}});
        const page = new Function({json.dumps(script)} + "\\nreturn {{ automationScopeOptions }};")();
        const select = document.createElement("select");
        select.innerHTML = page.automationScopeOptions();
        eq("the scopes offered", [...select.options].map((option) => option.textContent), {json.dumps(expected)});
    """)


def test_a_mixed_allow_failure_box_says_what_it_stands_for(assert_js):
    script = automation_script(can_manage=True, can_run=True)
    assert_js(f"""
        // Keep the page's ready callback from trying to fetch data; exercise its helpers directly.
        window.$ = () => ({{ready: () => {{}}}});
        const page = new Function({json.dumps(script)} + "\\nreturn {{ showAllowFailure, automationsById }};")();
        document.body.insertAdjacentHTML("beforeend", '<input type="checkbox" id="box"><div class="d-none" id="boxMixed"></div>');
        page.automationsById.set(7, {{id: 7, name: "Solar forecast"}});
        page.showAllowFailure("#box", [{{automation: 7, "allow-failure": true}}, {{automation: 5, "allow-failure": false}}]);
        eq("where they differ, a line says how",
           document.querySelector("#boxMixed").textContent,
           "Differs per automation it waits for (Solar forecast: yes; Automation 5: no). Ticking or unticking sets all of them.");
        check("and shows", !document.querySelector("#boxMixed").classList.contains("d-none"));
        page.showAllowFailure("#box", [{{automation: 7, "allow-failure": true}}]);
        check("where they do not, it goes", document.querySelector("#boxMixed").classList.contains("d-none"));
    """)


def test_saving_a_dependency_warns_and_offers_to_run_up_to_here(assert_js):
    script = automation_script(can_manage=True, can_run=True)
    assert_js(f"""
        // Keep the page's ready callback from trying to fetch data; exercise its helpers directly.
        window.$ = () => ({{ready: () => {{}}}});
        const page = new Function({json.dumps(script)} + "\\nreturn {{ upstreamWarningsHtml }};")();
        const doc = (html) => new DOMParser().parseFromString(html, "text/html");
        const neverRan = {{automation: 4, problem: "never-succeeded", message: "Pull <prices> (automation 4) has not run yet."}};
        const inactive = {{automation: 5, problem: "inactive", message: "Pull meter data (automation 5) is inactive."}};
        const saved = {{id: 9, name: "Battery <schedule>"}};
        const warned = doc(page.upstreamWarningsHtml(saved, [neverRan, inactive]));
        eq("it first names the saved automation, as the alert sits above the listing, and then each upstream automation's message, as text",
           [...warned.querySelectorAll("p")].map((p) => p.textContent),
           ["Battery <schedule> (automation 9) was saved, but:", neverRan.message, inactive.message]);
        const button = warned.querySelector("button.run-automation");
        eq("it offers to run the chain up to the saved automation, by name, through the run plan",
           [button.textContent, button.dataset.automationId, button.dataset.include], ["Run up to Battery <schedule>", "9", "upstream"]);
        eq("an inactive upstream automation alone would not run along, so nothing is offered",
           doc(page.upstreamWarningsHtml(saved, [inactive])).querySelector("button"), null);
        const refused = {{automation: 6, problem: "runs-refused", message: "The runs of Pull weather (automation 6) are refused."}};
        eq("nor for an upstream automation whose runs are refused, which would be refused again",
           doc(page.upstreamWarningsHtml(saved, [refused, inactive])).querySelector("button"), null);
    """)


def test_saving_with_warnings_shows_the_tab_listing_the_saved_automation(assert_js):
    """The alert is about the saved automation, so the tab that lists it comes to the front, once the listing holds it."""
    script = automation_script(can_manage=True, can_run=True)
    assert_js(f"""
        document.body.insertAdjacentHTML("beforeend", `
            <div id="automationTypeTabs"><button id="forecasting-tab" data-bs-toggle="tab" class="active"></button><button id="scheduling-tab" data-bs-toggle="tab"></button></div>
            <div class="d-none" id="upstreamWarnings"><div id="upstreamWarningsBody"></div></div>
            <div id="newAutomationModal"></div>`);
        const shown = [];
        window.bootstrap = {{
            Tab: {{getOrCreateInstance: (element) => ({{show: () => shown.push(element.id)}})}},
            Modal: {{getOrCreateInstance: () => ({{hide: () => {{}}}})}},
        }};
        const listed = [];
        window.$ = (selector) => ({{
            ready: () => {{}},
            html(html) {{ document.querySelector(selector).innerHTML = html; return this; }},
            removeClass(name) {{ document.querySelector(selector).classList.remove(name); return this; }},
        }});
        window.$.ajax = (options) => {{
            listed.push(shown.length);
            options.success({{automations: [{{id: 9, type: "scheduling", name: "Battery schedule"}}]}});
            options.complete();
        }};
        const page = new Function({json.dumps(script)}
            + "\\nrenderAutomationsTables = () => {{}}; markAutomationsRefreshed = () => {{}}; clearAutomationsError = () => {{}};"
            + "\\nreturn {{ afterAutomationSaved, setLoadInFlight: (inFlight) => {{ loadInFlight = inFlight; }} }};")();

        // A refresh that started before the save does not list the saved automation yet, so its tab waits for the next one.
        page.setLoadInFlight(true);
        page.afterAutomationSaved("newAutomationModal", {{
            id: 9, type: "scheduling", name: "Battery schedule",
            "upstream-warnings": [{{automation: 4, problem: "never-succeeded", message: "Pull prices (automation 4) has not run yet."}}],
        }});
        check("the alert shows at once", !document.getElementById("upstreamWarnings").classList.contains("d-none"));
        eq("but no tab moves before the listing holds the saved automation", shown, []);
        page.setLoadInFlight(false);
        await new Promise((resolve) => setTimeout(resolve, 400));
        eq("the refresh after the save lists it, and then brings its tab to the front", [listed, shown], [[0], ["scheduling-tab"]]);
    """)
