"""Browser checks for editing an automation's parameters and config on the automation page."""

import json
import re

import pytest

from test_automation_actions import TEMPLATE, automation_script
from test_automation_copy import JQUERY_STUB


@pytest.fixture(scope="module", autouse=True)
def setup_ui_test_data():
    """The inline-script checks do not need the UI suite's database fixtures."""


def edit_form_html() -> str:
    """The edit form as the page renders it, so the checks run against the real fields."""
    match = re.search(
        r'(<form id="editAutomationForm">.*?</form>)', TEMPLATE.read_text(), re.DOTALL
    )
    assert match is not None
    return match.group(1)


def edit_page_js(checks: str, user_account_id: int = 1) -> str:
    """Put the edit form on the page, load the page's script, and run the given checks against both.

    The page's user belongs to the asset's organisation (account 1), unless another account is given.
    """
    script = automation_script(
        can_manage=True, can_run=True, user_account_id=user_account_id
    )
    return f"""
        // Appended rather than assigned to the body, which holds the harness's own results element.
        const holder = document.createElement("div");
        holder.innerHTML = {json.dumps(edit_form_html())};
        document.body.appendChild(holder);
        {JQUERY_STUB}
        const page = new Function({json.dumps(script)}
            + "\\nreturn {{ loadedEditDefinition, fillEditAutomationDefinition, resetEditAutomationDefinition, editedDefinition,"
            + " editRefusalText, sensorLinks, automationAjaxErrorMessage, statusBadge, runUserOptions, fillRunUserPicker }};")();
        const field = (id) => document.getElementById(id);
        {checks}
    """


def test_the_edit_form_sends_only_the_parameters_and_config_that_changed(assert_js):
    """An unchanged field is left out, so that a rename does not check stored parameters again."""
    assert_js(edit_page_js("""
        const loaded = page.loadedEditDefinition(
            {id: 7, type: "forecasting"},
            {parameters: {sensor: 2092, "start-offset": "1D,DB"},
             source: {id: 6, description: "TrainPredictPipeline", config: {"train-period": "P30D"}}});
        page.fillEditAutomationDefinition(loaded);

        eq("the parameters are filled in as stored", JSON.parse(field("editAutomationParameters").value),
           {sensor: 2092, "start-offset": "1D,DB"});
        eq("and so is the config", JSON.parse(field("editAutomationConfig").value), {"train-period": "P30D"});
        check("both can be edited once loaded",
              !field("editAutomationParameters").disabled && !field("editAutomationConfig").disabled, "still disabled");
        check("the config is shown for a forecast automation",
              !field("editAutomationConfigGroup").classList.contains("d-none"), "hidden");
        check("and says which data source it is stored on", field("editAutomationGenerator").textContent.includes("6"),
              field("editAutomationGenerator").textContent);

        eq("nothing changed, so neither is sent", page.editedDefinition(loaded), {});

        field("editAutomationParameters").value = JSON.stringify({sensor: 2093, "start-offset": "1D,DB"});
        eq("changed parameters are sent on their own", page.editedDefinition(loaded),
           {parameters: {sensor: 2093, "start-offset": "1D,DB"}});

        page.fillEditAutomationDefinition(loaded);
        field("editAutomationConfig").value = '{"train-period": "P60D"}';
        eq("a changed config is sent on its own", page.editedDefinition(loaded), {config: {"train-period": "P60D"}});

        field("editAutomationConfig").value = "{not json";
        let error = null;
        try { page.editedDefinition(loaded); } catch (e) { error = e.message; }
        check("malformed JSON is reported against its field", error !== null && error.startsWith("Data generator config"), error);
    """))


def test_the_edit_form_takes_over_the_runs_only_when_asked(assert_js):
    """Run-as-me is sent only when ticked, so that an edit keeps the user whom the automation runs as by default."""
    assert_js(edit_page_js("""
        page.resetEditAutomationDefinition();
        check("run-as-me waits for the automation to load", field("editAutomationRunAsMe").disabled, "enabled");
        const loaded = page.loadedEditDefinition(
            {id: 7, type: "forecasting"},
            {parameters: {sensor: 2092}, source: {id: 6, description: "TrainPredictPipeline", config: {}}});
        page.fillEditAutomationDefinition(loaded);
        check("and can be ticked once it has", !field("editAutomationRunAsMe").disabled, "disabled");

        eq("unticked, it is not sent", page.editedDefinition(loaded), {});
        field("editAutomationRunAsMe").checked = true;
        eq("ticked, it is sent, also without other changes", page.editedDefinition(loaded), {"run-as-me": true});
        field("editAutomationParameters").value = JSON.stringify({sensor: 2093});
        eq("and together with them", page.editedDefinition(loaded), {parameters: {sensor: 2093}, "run-as-me": true});

        page.resetEditAutomationDefinition();
        check("reopening the form unticks it", !field("editAutomationRunAsMe").checked, "still ticked");
    """))


def test_a_schedule_automation_offers_no_config_to_edit(assert_js):
    """A schedule automation's data source follows from the asset, so the form hides the config and never sends one."""
    assert_js(edit_page_js("""
        page.resetEditAutomationDefinition();
        const loaded = page.loadedEditDefinition(
            {id: 8, type: "scheduling"},
            {parameters: {duration: "PT12H"}, source: {id: 9, description: "StorageScheduler", config: {asset: 3}}});
        page.fillEditAutomationDefinition(loaded);

        eq("no config is loaded", loaded.config, null);
        check("the config field stays hidden", field("editAutomationConfigGroup").classList.contains("d-none"), "shown");
        check("the parameters can be edited", !field("editAutomationParameters").disabled, "disabled");
        field("editAutomationParameters").value = '{"duration": "PT24H"}';
        eq("only the parameters are sent", page.editedDefinition(loaded), {parameters: {duration: "PT24H"}});
    """))


def test_reopening_the_edit_form_starts_from_a_clean_slate(assert_js):
    """The form is shared between automations, so what one left in it must not be sent for the next while it loads."""
    assert_js(edit_page_js("""
        page.fillEditAutomationDefinition(page.loadedEditDefinition(
            {id: 7, type: "reporting"}, {parameters: {sensor: 1}, source: {id: 6, description: "PandasReporter", config: {}}}));
        page.resetEditAutomationDefinition();

        eq("the parameters are cleared", field("editAutomationParameters").value, "");
        eq("and the config", field("editAutomationConfig").value, "");
        check("and both are disabled until the next automation is loaded",
              field("editAutomationParameters").disabled && field("editAutomationConfig").disabled, "enabled");
        check("and the config is hidden again", field("editAutomationConfigGroup").classList.contains("d-none"), "shown");
    """))


def test_the_edit_form_says_whom_the_automation_runs_as(assert_js):
    """The form names the run user, and offers to take over only from someone else (the page's user is user 2)."""
    assert_js(edit_page_js("""
        const details = (runsAs) => ({parameters: {sensor: 1}, source: {id: 6, description: "x", config: {}}, "runs-as": runsAs});
        const shown = (runsAs) => {
            page.resetEditAutomationDefinition();
            page.fillEditAutomationDefinition(page.loadedEditDefinition({id: 7, type: "forecasting"}, details(runsAs)));
            return {
                text: field("editAutomationRunsAs").textContent,
                offered: !field("editAutomationRunAsMeGroup").classList.contains("d-none"),
            };
        };

        eq("someone else runs it, so it can be taken over", shown({id: 1, name: "toy-user"}),
           {text: "Runs as toy-user.", offered: true});
        eq("you run it already, so there is nothing to take over", shown({id: 2, name: "admin"}),
           {text: "Runs as you (admin).", offered: false});
        eq("an automation set up through the CLI runs as nobody", shown(null),
           {text: "Runs as nobody: it was set up through the CLI, so its runs check no one's access.", offered: true});
        eq("a user since deleted is named by ID", shown({id: 9, name: null}).text, "Runs as user 9, who no longer exists.");

        page.resetEditAutomationDefinition();
        eq("reopening the form forgets whom the last one ran as", field("editAutomationRunsAs").textContent, "");
        check("and offers to take over again", !field("editAutomationRunAsMeGroup").classList.contains("d-none"), "hidden");
    """))


def test_the_edit_form_words_a_refusal_for_the_run_user_its_own_way(assert_js):
    """A refusal for the run user tells API clients to send run-as-me, which the form says with its checkbox instead."""
    assert_js(edit_page_js("""
        const refused = {
            status: 403,
            responseJSON: {
                message: "You cannot change this automation, because ... Send run-as-me to have it run as you, admin (user 2), instead.",
                reason: "run-user-lacks-access",
                refusal: "You cannot change this automation, because ...",
            },
        };
        eq("the form points at its checkbox", page.editRefusalText(refused),
           "You cannot change this automation, because ... Tick Run as me and save again to take over.");
        const inactive = {
            status: 403,
            responseJSON: {
                message: "You cannot change this automation while it runs as user 9, who is missing or inactive. Send run-as-me ...",
                reason: "run-user-inactive",
                refusal: "You cannot change this automation while it runs as user 9, who is missing or inactive.",
            },
        };
        eq("so does a refusal because the run user is inactive", page.editRefusalText(inactive),
           "You cannot change this automation while it runs as user 9, who is missing or inactive. Tick Run as me and save again to take over.");
        const other = {status: 403, responseText: JSON.stringify({message: "You cannot request this."}), responseJSON: {message: "You cannot request this."}};
        eq("any other refusal is shown as the API says it", page.editRefusalText(other), "You cannot request this.");
    """))


def test_a_row_says_when_runs_are_refused_or_failing(assert_js):
    """An automation whose runs are refused or failing gets a badge saying so, with the reason on hover, while one that works gets none."""
    assert_js(edit_page_js("""
        const refused = page.statusBadge({status: {state: "runs-refused", message: "Runs as <b>x</b>, who is inactive."}});
        check("refused runs get a badge", refused.includes(">runs refused</span>"), refused);
        check("with the message escaped", refused.includes('title="Runs as &lt;b&gt;x&lt;/b&gt;, who is inactive."'), refused);
        const failing = page.statusBadge({status: {state: "runs-failing", message: "Its latest run failed on ValueError: no price."}});
        check("failing runs get their own badge", failing.includes(">runs failing</span>") && failing.includes("bg-danger"), failing);
        check("with what they failed on", failing.includes('title="Its latest run failed on ValueError: no price."'), failing);
        eq("runs that work get none", page.statusBadge({status: {state: "ok"}}), "");
        eq("nor does an automation not checked yet", page.statusBadge({status: {state: "unknown"}}), "");
    """))


def test_a_status_badge_hints_at_one_action(assert_js):
    """Below the message, the badge's hover text names the one thing the viewer can do about it, which for an inactive run user depends on whether they may edit."""
    viewer_script = automation_script(can_manage=False, can_run=False)
    assert_js(edit_page_js(f"""
        const viewer = new Function({json.dumps(viewer_script)} + "\\nreturn {{ statusBadge }};")();
        const title = (badge) => new DOMParser().parseFromString(badge, "text/html").querySelector("span").title;
        const inactive = {{status: {{state: "runs-refused", reason: "run-user-inactive", message: "Runs as user 9, who is inactive."}}}};
        eq("an editor is told to take the runs over", title(page.statusBadge(inactive)),
           "Runs as user 9, who is inactive.\\nEdit it and tick Run as me.");
        eq("anyone else is told whom to ask", title(viewer.statusBadge(inactive)),
           "Runs as user 9, who is inactive.\\nAsk your organisation admin to reactivate the user or take the runs over.");
        const hintOf = (reason, state = "runs-refused") => title(page.statusBadge({{status: {{state, reason, message: "M."}}}})).split("\\n")[1];
        eq("an invalid definition", hintOf("definition-invalid"), "Edit it to pick another sensor.");
        eq("a missing plugin", hintOf("plugin-unavailable"), "Ask your host to install the plugin.");
        eq("failing runs", hintOf("jobs-failed", "runs-failing"), "Open its panel for the error and its jobs.");
        eq("a reason without an action keeps just the message",
           title(page.statusBadge({{status: {{state: "runs-refused", reason: "run-user-lacks-access", message: "M."}}}})), "M.");
    """))


def test_sensors_you_cannot_read_are_named_by_id_only(assert_js):
    """The details list a sensor the viewer may not read by its ID, without a link to a page they cannot open."""
    assert_js(edit_page_js("""
        const links = page.sensorLinks(
            [{id: 9, name: "production", readable: true}, {id: 10, name: null, readable: false}], {id: 6});
        check("a readable sensor links to its page", links.includes('<a href="/sensors/9?source=6">production (9)</a>'), links);
        check("an unreadable one is named by ID only", links.includes("sensor 10: not readable for you"), links);
        check("and not linked", !links.includes("/sensors/10"), links);
    """))


def test_error_messages_do_not_end_in_two_periods(assert_js):
    """Callers add their own period, so one the API message ends in is dropped."""
    assert_js(edit_page_js("""
        eq("a trailing period is dropped",
           page.automationAjaxErrorMessage({responseJSON: {message: "You cannot be authorized for this content or functionality."}}),
           "You cannot be authorized for this content or functionality");
        eq("a message without one is left alone", page.automationAjaxErrorMessage({responseJSON: {message: "Gone"}}), "Gone");
    """))


def test_the_run_user_picker_offers_the_organisations_other_users(assert_js):
    """The picker lists the active users of the asset's organisation by name, leaving out you (the page's user 2) and whom it runs as already."""
    assert_js(edit_page_js("""
        const users = [
            {id: 2, username: "admin", active: true},
            {id: 5, username: "Zoe", active: true},
            {id: 1, username: "toy-user", active: true},
            {id: 4, username: "Bob", active: true},
            {id: 6, username: "Gone", active: false},
        ];
        eq("by name, without you, whom it runs as, or inactive users",
           page.runUserOptions(users, {id: 1, name: "toy-user"}),
           [{id: 4, name: "Bob"}, {id: 5, name: "Zoe"}]);
        eq("an automation running as nobody can go to anyone else",
           page.runUserOptions(users, null).map((user) => user.id), [4, 1, 5]);

        page.resetEditAutomationDefinition();
        check("the picker waits for the users to be listed",
              field("editAutomationRunAs").disabled && field("editAutomationRunAsGroup").classList.contains("d-none"), "shown");
        check("and says what it lists, and what saving checks",
              field("editAutomationRunAsNote").textContent.startsWith("Lists your organisation's users."),
              field("editAutomationRunAsNote").textContent);
        page.fillRunUserPicker(users, {id: 1, name: "toy-user"});
        eq("once listed, it keeps the run user by default, then offers the others",
           [...field("editAutomationRunAs").options].map((option) => option.value), ["", "4", "5"]);
        eq("each named with their ID", field("editAutomationRunAs").options[1].text, "Bob (user 4)");
        check("and can be used", !field("editAutomationRunAs").disabled
              && !field("editAutomationRunAsGroup").classList.contains("d-none"), "still hidden");

        page.fillRunUserPicker(users, {id: 5, name: "Zoe"});
        eq("listing again for another automation replaces the options",
           [...field("editAutomationRunAs").options].map((option) => option.value), ["", "4", "1"]);
    """))


def test_the_run_user_picker_names_the_organisation_it_lists_for_someone_from_another(
    assert_js,
):
    """A host admin or a consultant picks from the users of the asset's organisation, not their own, so the note names it."""
    assert_js(
        edit_page_js(
            """
        page.resetEditAutomationDefinition();
        check("the note names the asset's organisation",
              field("editAutomationRunAsNote").textContent.startsWith("Lists the users of Toy Account."),
              field("editAutomationRunAsNote").textContent);
    """,
            user_account_id=7,
        )
    )


def test_the_edit_form_sends_run_as_only_when_someone_is_chosen(assert_js):
    """Run-as is sent only when a user is chosen, and takes the place of run-as-me."""
    assert_js(edit_page_js("""
        page.resetEditAutomationDefinition();
        const loaded = page.loadedEditDefinition(
            {id: 7, type: "forecasting"},
            {parameters: {sensor: 2092}, source: {id: 6, description: "x", config: {}}, "runs-as": {id: 1, name: "toy-user"}});
        page.fillEditAutomationDefinition(loaded);
        page.fillRunUserPicker([{id: 4, username: "Bob", active: true}], loaded.runsAs);

        eq("nobody chosen, so it is not sent", page.editedDefinition(loaded), {});
        field("editAutomationRunAs").value = "4";
        eq("a chosen user is sent by ID", page.editedDefinition(loaded), {"run-as": 4});
        field("editAutomationParameters").value = JSON.stringify({sensor: 2093});
        eq("together with other changes", page.editedDefinition(loaded), {parameters: {sensor: 2093}, "run-as": 4});

        page.resetEditAutomationDefinition();
        eq("reopening the form forgets the choice", field("editAutomationRunAs").value, "");
        check("and hides the picker until the users are listed again",
              field("editAutomationRunAsGroup").classList.contains("d-none"), "shown");
    """))
