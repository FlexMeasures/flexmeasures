"""Browser checks for opening the automation page's creation form from the New automation button."""

import json

import pytest

from test_automation_actions import automation_script
from test_automation_copy import JQUERY_STUB, creation_form_html


@pytest.fixture(scope="module", autouse=True)
def setup_ui_test_data():
    """The inline-script checks do not need the UI suite's database fixtures."""


# The type tabs as the page renders them, with the Reporting tab in front.
TABS_HTML = """
    <ul class="nav nav-tabs" id="automationTypeTabs">
      <li><button class="nav-link" id="forecasting-tab" data-bs-toggle="tab"></button></li>
      <li><button class="nav-link" id="scheduling-tab" data-bs-toggle="tab"></button></li>
      <li><button class="nav-link active" id="reporting-tab" data-bs-toggle="tab"></button></li>
      <li><button class="nav-link" id="my-plugin-type-tab" data-bs-toggle="tab"></button></li>
    </ul>
"""


def page_js(functions: str) -> str:
    """Put the creation form and the type tabs on the page, and expose the named functions of the page's script."""
    script = automation_script(can_manage=True, can_run=True)
    return f"""
        const holder = document.createElement("div");
        holder.innerHTML = {json.dumps(TABS_HTML + creation_form_html())};
        document.body.appendChild(holder);
        {JQUERY_STUB}
        const page = new Function({json.dumps(script)} + "\\nreturn {{ {functions} }};")();
        const field = (id) => document.getElementById(id);
        const activate = (type) => document.querySelectorAll(".nav-link").forEach(
            tab => tab.classList.toggle("active", tab.id === `${{type}}-tab`));
    """


def test_a_new_automation_takes_the_type_of_the_tab_in_front(assert_js):
    """New automation on the Reporting tab starts a report, with a report's examples."""
    assert_js(page_js("startNewAutomation") + """
        page.startNewAutomation();
        eq("the type is the Reporting tab's", field("automationType").value, "reporting");
        eq("with a reporter as the example generator",
           field("automationGenerator").getAttribute("placeholder"), "PandasReporter");

        activate("scheduling");
        page.startNewAutomation();
        eq("on the Scheduling tab, a schedule", field("automationType").value, "scheduling");

        activate("my-plugin-type");
        page.startNewAutomation();
        eq("a plugin type's tab cannot be created from the form, so the form's default type is kept",
           field("automationType").value, "forecasting");
    """)


def test_a_draft_is_kept_until_cleared(assert_js):
    """Typing into the form makes a draft, which is shown with a way to clear it; emptying the form ends it."""
    assert_js(
        page_js(
            "startNewAutomation, setNewAutomationDraft, prefillNewAutomationForm, automationCopyValues"
        )
        + """
        page.startNewAutomation();
        check("a blank form offers nothing to clear", field("newAutomationClear").classList.contains("d-none"), "shown");

        page.setNewAutomationDraft(true);
        check("a draft can be cleared", !field("newAutomationClear").classList.contains("d-none"), "hidden");

        page.startNewAutomation();
        check("starting afresh ends the draft", field("newAutomationClear").classList.contains("d-none"), "still shown");

        // A copy is filled in by the page, not typed, so it is not a draft until something in it is changed.
        page.setNewAutomationDraft(true);
        page.prefillNewAutomationForm(page.automationCopyValues(
            {id: 7, name: "Campus forecast", type: "forecasting", "cron": "0 6 * * *", timezone: "UTC"},
            {parameters: {}, source: {id: 6}}));
        check("a copy is not a draft", field("newAutomationClear").classList.contains("d-none"), "shown");
    """
    )


# The clipped-values template as the API describes it, with two value placeholders and two sensor placeholders.
CLIPPED_VALUES = {
    "name": "clipped-values",
    "description": "Sensor values clipped to a valid range.",
    "reporter": "PandasReporter",
    "config": {
        "transformations": [
            {"method": "clip", "kwargs": {"lower": "FILL_IN", "upper": "FILL_IN"}}
        ]
    },
    "parameters": {
        "input": [{"name": "measurements", "sensor": "FILL_IN"}],
        "output": [{"name": "clipped", "sensor": "FILL_IN"}],
        "start-offset": "-1D,DB",
        "end-offset": "DB",
    },
    "placeholders": [
        {
            "section": "config",
            "location": ["transformations", 0, "kwargs", "lower"],
            "kind": "value",
            "label": "Lower",
        },
        {
            "section": "config",
            "location": ["transformations", 0, "kwargs", "upper"],
            "kind": "value",
            "label": "Upper",
        },
        {
            "section": "parameters",
            "location": ["input", 0, "sensor"],
            "kind": "sensor",
            "label": "Input sensor: measurements",
        },
        {
            "section": "parameters",
            "location": ["output", 0, "sensor"],
            "kind": "sensor",
            "label": "Output sensor: clipped",
        },
    ],
}


def test_a_template_and_its_fields_add_up_to_a_report_definition(assert_js):
    """Each field fills its placeholder, numbers stay numbers, the window can be edited but not left out, and an empty or non-numeric field is named."""
    assert_js(
        page_js(
            "startNewAutomation, showTemplateFields, filledInTemplate, reportTemplatesByName"
        )
        + f"""
        const template = {json.dumps(CLIPPED_VALUES)};
        page.reportTemplatesByName.set(template.name, template);
        page.startNewAutomation();
        const option = document.createElement("option");
        option.value = template.name;
        field("automationTemplate").appendChild(option);
        field("automationTemplate").value = template.name;
        page.showTemplateFields();

        eq("the name is taken from the template", field("automationName").value, "Clipped values");
        const other = {{...template, name: "valid-range"}};
        page.reportTemplatesByName.set(other.name, other);
        const otherOption = document.createElement("option");
        otherOption.value = other.name;
        field("automationTemplate").appendChild(otherOption);
        field("automationTemplate").value = other.name;
        page.showTemplateFields();
        eq("a name taken from a template follows the next template chosen", field("automationName").value, "Valid range");
        field("automationName").value = "My own name";
        field("automationTemplate").value = template.name;
        page.showTemplateFields();
        eq("a typed name stays", field("automationName").value, "My own name");
        field("automationName").value = "";
        page.showTemplateFields();
        eq("the window is pre-filled", field("automationTemplateStartOffset").value, "-1D,DB");
        check("the hand-written parameters are hidden", field("automationParametersField").style.display === "none", "shown");

        field("automationTemplatePlaceholder-0").value = "0";
        field("automationTemplatePlaceholder-2").dataset.sensorId = "37";
        let refusal = null;
        try {{ page.filledInTemplate(template); }} catch (error) {{ refusal = error.message; }}
        check("an empty field is refused by its label",
              refusal !== null && refusal.includes("Upper") && refusal.includes("Output sensor: clipped") && !refusal.includes("Lower"), refusal);

        const draft = page.filledInTemplate(template, {{allowUnfilled: true}});
        eq("allowing unfilled fields keeps their placeholders", draft.config.transformations[0].kwargs.upper, "FILL_IN");

        field("automationTemplatePlaceholder-1").value = "abc";
        field("automationTemplatePlaceholder-3").dataset.sensorId = "45";
        refusal = null;
        try {{ page.filledInTemplate(template); }} catch (error) {{ refusal = error.message; }}
        check("text in place of a number is refused by its label", refusal !== null && refusal.includes("number") && refusal.includes("Upper"), refusal);

        field("automationTemplatePlaceholder-1").value = "15,5";
        field("automationTemplateEndOffset").value = "";
        refusal = null;
        try {{ page.filledInTemplate(template); }} catch (error) {{ refusal = error.message; }}
        check("a cleared offset is refused by its label", refusal !== null && refusal.includes("End offset"), refusal);

        field("automationTemplateEndOffset").value = "DB,1h";
        const definition = page.filledInTemplate(template);
        eq("the bounds become numbers, reading a decimal comma as a point", definition.config.transformations[0].kwargs, {{lower: 0, upper: 15.5}});
        eq("the sensors become IDs", [definition.parameters.input[0].sensor, definition.parameters.output[0].sensor], [37, 45]);
        eq("the edited window is used", [definition.parameters["start-offset"], definition.parameters["end-offset"]], ["-1D,DB", "DB,1h"]);
        eq("the template itself is left as it was", template.parameters.input[0].sensor, "FILL_IN");
    """
    )


# The aggregate-sensors template as the API describes it, which lets inputs be added and weighed.
AGGREGATE_SENSORS = {
    "name": "aggregate-sensors",
    "description": "Aggregate several sensors.",
    "reporter": "AggregatorReporter",
    "form": {"add-inputs": "part", "input-weights": True},
    "config": {"method": "sum"},
    "parameters": {
        "input": [
            {"name": "part-1", "sensor": "FILL_IN"},
            {"name": "part-2", "sensor": "FILL_IN"},
        ],
        "output": [{"sensor": "FILL_IN"}],
        "start-offset": "-1D,DB",
        "end-offset": "DB",
    },
    "placeholders": [
        {
            "section": "parameters",
            "location": ["input", 0, "sensor"],
            "kind": "sensor",
            "label": "Input sensor: part-1",
        },
        {
            "section": "parameters",
            "location": ["input", 1, "sensor"],
            "kind": "sensor",
            "label": "Input sensor: part-2",
        },
        {
            "section": "parameters",
            "location": ["output", 0, "sensor"],
            "kind": "sensor",
            "label": "Output sensor",
        },
    ],
}


def test_inputs_can_be_added_to_a_sum_and_weighed(assert_js):
    """More sensors can be added to a sum, each before the output, and a weight of -1 subtracts one."""
    assert_js(
        page_js(
            "startNewAutomation, showTemplateFields, addTemplateInput, removeTemplateInput, filledInTemplate, selectedReportTemplate, reportTemplatesByName"
        )
        + f"""
        const loaded = {json.dumps(AGGREGATE_SENSORS)};
        page.reportTemplatesByName.set(loaded.name, loaded);
        page.startNewAutomation();
        const option = document.createElement("option");
        option.value = loaded.name;
        field("automationTemplate").appendChild(option);
        field("automationTemplate").value = loaded.name;
        page.showTemplateFields();

        const labels = () => [...document.querySelectorAll("#automationTemplateFields label")].map(label => label.textContent);
        eq("each input gets a weight", document.querySelectorAll(".template-weight").length, 2);

        page.addTemplateInput();
        page.addTemplateInput();
        eq("added inputs go before the output",
           labels(), ["Input sensor: part-1", "Input sensor: part-2", "Input sensor: part-3", "Input sensor: part-4", "Output sensor"]);
        page.removeTemplateInput();
        eq("the last added input can be removed again",
           labels(), ["Input sensor: part-1", "Input sensor: part-2", "Input sensor: part-3", "Output sensor"]);

        const template = page.selectedReportTemplate();
        // The placeholders keep their order, so the output's field is the third and the added input's the fourth.
        field("automationTemplatePlaceholder-0").dataset.sensorId = "11";
        field("automationTemplatePlaceholder-1").dataset.sensorId = "12";
        field("automationTemplatePlaceholder-2").dataset.sensorId = "20";
        field("automationTemplatePlaceholder-3").dataset.sensorId = "13";
        document.querySelector('.template-weight[data-input-name="part-3"]').value = "-1";
        const definition = page.filledInTemplate(template);

        eq("the added input is read", definition.parameters.input,
           [{{name: "part-1", sensor: 11}}, {{name: "part-2", sensor: 12}}, {{name: "part-3", sensor: 13}}]);
        eq("the output is still the output", definition.parameters.output, [{{sensor: 20}}]);
        eq("only a weight other than 1 is stored", definition.config.weights, {{"part-3": -1}});
        eq("the template as loaded is left as it was", loaded.parameters.input.length, 2);

        page.showTemplateFields();
        eq("choosing the template again starts from its own inputs", labels().length, 3);
    """
    )


# A template as the API describes it whose sensor placeholders say which sensors fit them.
SELF_CONSUMPTION = {
    "name": "self-consumption",
    "description": "Share of produced energy consumed on-site.",
    "reporter": "PandasReporter",
    "config": {},
    "parameters": {
        "input": [
            {"name": "production", "sensor": "FILL_IN"},
            {"name": "consumption", "sensor": "FILL_IN"},
        ],
        "output": [{"name": "self-consumption", "sensor": "FILL_IN"}],
        "start-offset": "-1D,DB",
        "end-offset": "DB",
    },
    "placeholders": [
        {
            "section": "parameters",
            "location": ["input", 0, "sensor"],
            "kind": "sensor",
            "label": "Input sensor: production",
            "unit": "kW",
            "same-unit": True,
        },
        {
            "section": "parameters",
            "location": ["input", 1, "sensor"],
            "kind": "sensor",
            "label": "Input sensor: consumption",
            "unit": "kW",
            "same-unit": True,
        },
        {
            "section": "parameters",
            "location": ["output", 0, "sensor"],
            "kind": "sensor",
            "label": "Output sensor: self-consumption",
            "dimension": "percentage",
        },
    ],
}


def test_sensor_searches_offer_only_sensors_in_a_fitting_unit(assert_js):
    """Each sensor search asks for the unit or dimension its field takes, and once a sensor is picked, the fields sharing its unit follow it."""
    assert_js(
        page_js(
            "startNewAutomation, showTemplateFields, addTemplateInput, sensorUnitFilter, sensorSearchUrl, sensorResultsHtml, selectedReportTemplate, reportTemplatesByName"
        )
        + f"""
        const choose = (loaded) => {{
            page.reportTemplatesByName.set(loaded.name, loaded);
            page.startNewAutomation();
            const option = document.createElement("option");
            option.value = loaded.name;
            field("automationTemplate").appendChild(option);
            field("automationTemplate").value = loaded.name;
            page.showTemplateFields();
            return page.selectedReportTemplate();
        }};
        let template = choose({json.dumps(SELF_CONSUMPTION)});
        eq("a field asks for a unit it converts to", page.sensorUnitFilter(template, 0), {{"compatible-unit": "kW"}});
        eq("or for a dimension", page.sensorUnitFilter(template, 2), {{"unit-dimension": "percentage"}});
        check("which the search sends along",
              new URL(page.sensorSearchUrl("pv", true, page.sensorUnitFilter(template, 0)), "http://x").searchParams.get("compatible-unit") === "kW",
              page.sensorSearchUrl("pv", true, page.sensorUnitFilter(template, 0)));

        field("automationTemplatePlaceholder-0").dataset.sensorUnit = "MW";
        eq("a field sharing a unit with a picked sensor asks for that very unit", page.sensorUnitFilter(template, 1), {{unit: "MW"}});
        eq("the picked field itself still asks for what it takes", page.sensorUnitFilter(template, 0), {{"compatible-unit": "kW"}});
        field("automationTemplatePlaceholder-0").dataset.sensorUnit = "";
        eq("a picked sensor without a unit is followed as dimensionless", page.sensorUnitFilter(template, 1), {{"compatible-unit": "dimensionless"}});
        check("a search that finds nothing says how it was narrowed",
              page.sensorResultsHtml([], [], {{"compatible-unit": "kW"}}).includes("in a unit like kW"), page.sensorResultsHtml([], [], {{"compatible-unit": "kW"}}));

        const aggregate = {json.dumps(AGGREGATE_SENSORS)};
        aggregate.placeholders.forEach(placeholder => {{ placeholder["compatible-units"] = true; }});
        template = choose(aggregate);
        page.addTemplateInput();
        eq("an added input takes what the other inputs take", template.placeholders[3]["compatible-units"], true);
        field("automationTemplatePlaceholder-2").dataset.sensorUnit = "kWh";
        eq("and follows a picked sensor in a unit converting to its unit", page.sensorUnitFilter(template, 3), {{"compatible-unit": "kWh"}});
    """
    )


def test_the_template_list_reads_as_words_with_a_summary_on_hover(assert_js):
    """A template is listed by its name without hyphens, with its short summary as the hover text."""
    assert_js(
        page_js("templateChoiceHtml, templateChoiceLabel, reportTemplatesByName") + f"""
        const template = {json.dumps(dict(CLIPPED_VALUES, form={"summary": "Caps a sensor's values to a range."}))};
        const list = document.createElement("ul");
        list.innerHTML = page.templateChoiceHtml(template);
        const choice = list.querySelector(".template-choice");
        eq("the name reads as words", choice.textContent, "Clipped values");
        eq("the summary shows on hover", choice.getAttribute("title"), "Caps a sensor's values to a range.");
        eq("choosing it sets the template", choice.dataset.template, "clipped-values");

        const without = {json.dumps(CLIPPED_VALUES)};
        list.innerHTML = page.templateChoiceHtml(without);
        eq("without a summary, the description shows instead",
           list.querySelector(".template-choice").getAttribute("title"), without.description);

        page.reportTemplatesByName.set(template.name, template);
        eq("the list's button names the chosen template", page.templateChoiceLabel("clipped-values"), "Clipped values");
        eq("or says that none is chosen", page.templateChoiceLabel(""), "None: write the report definition myself");
    """
    )


def test_create_refuses_same_unit_placeholders_picked_in_different_units(assert_js):
    """A same-unit group whose sensors were picked in different units is refused at Create, naming the fields and units."""
    assert_js(
        page_js(
            "startNewAutomation, showTemplateFields, filledInTemplate, reportTemplatesByName"
        )
        + f"""
        const base = {json.dumps(CLIPPED_VALUES)};
        const template = {{...base, form: {{...base.form, "same-unit": ["parameters.input[0].sensor", "parameters.output[0].sensor"]}}}};
        page.reportTemplatesByName.set(template.name, template);
        page.startNewAutomation();
        const option = document.createElement("option");
        option.value = template.name;
        field("automationTemplate").appendChild(option);
        field("automationTemplate").value = template.name;
        page.showTemplateFields();

        field("automationTemplatePlaceholder-0").value = "0";
        field("automationTemplatePlaceholder-1").value = "15";
        field("automationTemplatePlaceholder-2").dataset.sensorId = "37";
        field("automationTemplatePlaceholder-2").dataset.sensorUnit = "kW";
        field("automationTemplatePlaceholder-3").dataset.sensorId = "45";
        field("automationTemplatePlaceholder-3").dataset.sensorUnit = "kWh";
        let refusal = null;
        try {{ page.filledInTemplate(template); }} catch (error) {{ refusal = error.message; }}
        check("different units in one same-unit group are refused, naming both fields and units",
              refusal !== null && refusal.includes("Input sensor: measurements (kW)")
              && refusal.includes("Output sensor: clipped (kWh)"), refusal);

        field("automationTemplatePlaceholder-3").dataset.sensorUnit = "kW";
        let definition = null;
        try {{ definition = page.filledInTemplate(template); }} catch (error) {{ refusal = error.message; }}
        eq("one unit for the whole group passes, and the sensor id lands in the definition",
           definition && definition.parameters.input[0].sensor, 37);
    """
    )


def test_value_placeholders_are_validated_as_quantities_while_typing_and_at_create(
    assert_js,
):
    """A value placeholder accepts a plain number or a quantity like 37.5 kW; malformed text is marked live and refused at Create."""
    assert_js(
        page_js(
            "startNewAutomation, showTemplateFields, filledInTemplate, reportTemplatesByName, parseTemplateQuantity, validateTemplateValue"
        )
        + f"""
        const template = {json.dumps(CLIPPED_VALUES)};
        page.reportTemplatesByName.set(template.name, template);
        page.startNewAutomation();
        const option = document.createElement("option");
        option.value = template.name;
        field("automationTemplate").appendChild(option);
        field("automationTemplate").value = template.name;
        page.showTemplateFields();

        eq("a plain number parses as a number", page.parseTemplateQuantity("15,5"), 15.5);
        eq("a quantity keeps its unit", page.parseTemplateQuantity("37.5 kW"), "37.5 kW");
        eq("text is refused", page.parseTemplateQuantity("abc"), null);

        const upper = field("automationTemplatePlaceholder-1");
        upper.value = "abc";
        page.validateTemplateValue(upper);
        check("malformed text is marked while typing", upper.classList.contains("is-invalid"), "not marked");
        upper.value = "37.5 kW";
        page.validateTemplateValue(upper);
        check("a quantity clears the mark", !upper.classList.contains("is-invalid"), "still marked");

        field("automationTemplatePlaceholder-0").value = "0";
        field("automationTemplatePlaceholder-2").dataset.sensorId = "37";
        field("automationTemplatePlaceholder-3").dataset.sensorId = "45";
        const definition = page.filledInTemplate(template);
        eq("the quantity lands in the definition as text", definition.config.transformations[0].kwargs.upper, "37.5 kW");

        upper.value = "abc";
        let refusal = null;
        try {{ page.filledInTemplate(template); }} catch (error) {{ refusal = error.message; }}
        check("at Create, malformed text is refused by its label",
              refusal !== null && refusal.includes("Upper") && refusal.includes("quantity"), refusal);
    """
    )


def test_template_help_text_renders_under_the_field(assert_js):
    """A placeholder's help text (from the template's form.help) renders as form text under its field."""
    assert_js(
        page_js("startNewAutomation, showTemplateFields, reportTemplatesByName") + f"""
        const base = {json.dumps(CLIPPED_VALUES)};
        const template = {{...base, placeholders: base.placeholders.map(
            (p, i) => i === 0 ? {{...p, help: "Lower bound of the valid range."}} : p)}};
        page.reportTemplatesByName.set(template.name, template);
        page.startNewAutomation();
        const option = document.createElement("option");
        option.value = template.name;
        field("automationTemplate").appendChild(option);
        field("automationTemplate").value = template.name;
        page.showTemplateFields();
        eq("the help text renders under the field",
           document.querySelector('.template-placeholder[data-index="0"] .form-text')?.textContent,
           "Lower bound of the valid range.");
        check("a field without help has none",
              !document.querySelector('.template-placeholder[data-index="1"] .form-text'), "shown");
    """
    )


def test_a_draft_outlives_the_page_until_cleared_or_created(assert_js):
    """A draft is stored for the next visit to the page, with its template, picked sensors, added inputs and weights, and forgotten once the form is emptied."""
    assert_js(
        page_js(
            "startNewAutomation, showTemplateFields, addTemplateInput, setNewAutomationDraft, saveNewAutomationDraft, "
            "savedNewAutomationDraft, restoreNewAutomationDraft, filledInTemplate, selectedReportTemplate, reportTemplatesByName"
        )
        + f"""
        sessionStorage.clear();
        const loaded = {json.dumps(AGGREGATE_SENSORS)};
        page.reportTemplatesByName.set(loaded.name, loaded);
        const option = document.createElement("option");
        option.value = loaded.name;
        field("automationTemplate").appendChild(option);

        // Fill in a report from the template, with an added input weighed -1, a typed name and window, and a few other fields.
        page.startNewAutomation();
        field("automationTemplate").value = loaded.name;
        page.showTemplateFields();
        page.addTemplateInput();
        const pick = (index, id, label) => {{
            const input = field(`automationTemplatePlaceholder-${{index}}`);
            input.value = label;
            input.dataset.sensorId = id;
            input.dataset.sensorUnit = "kW";
        }};
        pick(0, "11", "PV (11)");
        pick(2, "20", "Total (20)");
        pick(3, "13", "Battery (13)");
        document.querySelector('.template-weight[data-input-name="part-3"]').value = "-1";
        field("automationName").value = "Site balance";
        field("automationTemplateEndOffset").value = "DB,1h";
        field("automationCron").value = "15 6 * * *";
        field("automationCritical").checked = true;
        page.setNewAutomationDraft(true);
        page.saveNewAutomationDraft();
        const before = page.filledInTemplate(page.selectedReportTemplate(), {{allowUnfilled: true}});

        // The page is left: what is in memory is gone, and a fresh form is all that is left of it.
        page.startNewAutomation();
        eq("a fresh form holds nothing of the draft", field("automationName").value, "");

        page.restoreNewAutomationDraft(page.savedNewAutomationDraft());
        eq("the template is chosen again", field("automationTemplate").value, loaded.name);
        eq("the typed name stays, rather than the template's", field("automationName").value, "Site balance");
        eq("the typed window stays, rather than the template's", field("automationTemplateEndOffset").value, "DB,1h");
        eq("the other fields come back", [field("automationCron").value, field("automationCritical").checked], ["15 6 * * *", true]);
        eq("a picked sensor shows its label", field("automationTemplatePlaceholder-3").value, "Battery (13)");
        eq("an unpicked sensor stays empty", field("automationTemplatePlaceholder-1").dataset.sensorId, undefined);
        eq("the report it adds up to is the same, added input and weight included",
           page.filledInTemplate(page.selectedReportTemplate(), {{allowUnfilled: true}}), before);
        check("a restored draft can be cleared", !field("newAutomationClear").classList.contains("d-none"), "hidden");

        // A template that is no longer offered is left out, while the rest of the draft still comes back.
        page.reportTemplatesByName.delete(loaded.name);
        page.restoreNewAutomationDraft(page.savedNewAutomationDraft());
        eq("without its template, the draft has no template", page.selectedReportTemplate(), null);
        eq("but keeps the rest", field("automationName").value, "Site balance");

        // Clearing the form, or creating the automation, ends the draft, which is then forgotten.
        page.startNewAutomation();
        page.saveNewAutomationDraft();
        eq("an emptied form leaves no stored draft", page.savedNewAutomationDraft(), null);
        sessionStorage.clear();
    """
    )
