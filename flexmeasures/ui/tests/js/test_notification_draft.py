"""Tests for flexmeasures/ui/static/js/notification-draft.js, which keeps the draft of a notification in the browser."""

FORM = """
import { initNotificationDraft, forgetNotificationDraft } from "/js/notification-draft.js";
localStorage.clear();

function newForm(title = "", body = "") {
    const form = document.createElement("form");
    form.innerHTML = `<input name="title"><select name="type_id"><option value="1">A</option><option value="2">B</option></select>
        <textarea name="body"></textarea><button type="submit">Send</button>`;
    form.elements["title"].value = title;
    form.elements["body"].value = body;
    initNotificationDraft(form);
    return form;
}
const values = (form) => ["title", "type_id", "body"].map((name) => form.elements[name].value);
function type(form, name, value) {
    form.elements[name].value = value;
    form.elements[name].dispatchEvent(new Event("input", {bubbles: true}));
}
"""


def test_the_draft_is_restored_until_it_is_forgotten(assert_js):
    assert_js(FORM + """
        const form = newForm();
        eq("without a draft, the form stays blank", values(form), ["", "1", ""]);
        type(form, "title", "Downtime");
        type(form, "type_id", "2");
        type(form, "body", "On Sunday");
        eq("a new form carries on with the draft", values(newForm()), ["Downtime", "2", "On Sunday"]);
        eq("a form that came back filled in is left as it is", values(newForm("Other", "Text")), ["Other", "1", "Text"]);
        forgetNotificationDraft();
        eq("once forgotten, the form is blank again", values(newForm()), ["", "1", ""]);
        """)


def test_an_unusable_draft_is_ignored(assert_js):
    assert_js(FORM + """
        localStorage.setItem("fm-notification-draft", "{not json");
        eq("a draft that cannot be read is ignored", values(newForm()), ["", "1", ""]);
        localStorage.setItem("fm-notification-draft", JSON.stringify({title: "T", type_id: "9", body: "B"}));
        eq("a type that no longer exists is left out", values(newForm()), ["T", "1", "B"]);
        """)


def test_the_notification_is_sent_once(assert_js):
    assert_js(FORM + """
        const form = newForm("T", "B");
        const button = form.querySelector("button");
        form.dispatchEvent(new Event("submit", {cancelable: true}));
        check("the button is disabled while sending", button.disabled === true);
        window.dispatchEvent(new Event("pageshow"));
        check("it works again after going back to the page", button.disabled === false);
        """)
