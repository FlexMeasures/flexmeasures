"""Tests for the toasts of flexmeasures/ui/templates/includes/toasts.html, which show messages that may quote what users typed or uploaded."""

import re
from pathlib import Path

import pytest

TEMPLATE = (
    Path(__file__).resolve().parents[2] / "templates/includes/toasts.html"
).read_text()


@pytest.fixture
def toasts_page() -> str:
    """JavaScript that puts the toasts template on the page, with a stand-in for Bootstrap's toasts."""
    markup, script = re.fullmatch(
        r"(.*?)<script>(.*)</script>\s*", TEMPLATE, re.DOTALL
    ).groups()
    script = re.sub(r"\{\{.*?\}\}", "#007bff", script)
    return f"""
        window.bootstrap = {{Toast: class {{
            static getInstance() {{ return null; }}
            show() {{}}
            dispose() {{}}
        }}}};
        document.body.insertAdjacentHTML("beforeend", {markup!r});
        {script}
        const bodies = () => [...document.querySelectorAll(".toast-body")];
        const settle = () => new Promise((resolve) => setTimeout(resolve, 200));
        const markup = '<img src="x" onerror="window.scriptRan = true">';
    """


def test_toast_shows_markup_in_a_message_as_text(assert_js, toasts_page):
    """Markup in a message is not rendered, neither at first nor when the same message is shown again."""
    assert_js(toasts_page + """
        showToast("Not a time: " + markup, "error");
        eq("the message is shown as it is", bodies()[0].textContent, "Not a time: " + markup);
        eq("without elements of its own", bodies()[0].querySelectorAll("img").length, 0);

        showToast("Not a time: " + markup, "error");
        eq("a repeated message is counted", bodies().length, 1);
        eq("and still shown as it is", bodies()[0].textContent, `Not a time: ${markup} (x2)`);
        eq("still without elements of its own", bodies()[0].querySelectorAll("img").length, 0);

        await settle();
        check("no script in a message runs", window.scriptRan === undefined);
        """)


def test_toast_renders_html_on_request(assert_js, toasts_page):
    """A caller that wrote the markup itself, such as a link, can have it rendered, also when the message is repeated."""
    assert_js(toasts_page + """
        showToast('Pick <a href="/here">a new sensor</a>.', "info", {html: true});
        eq("the link is rendered", bodies()[0].querySelector("a").textContent, "a new sensor");
        showToast('Pick <a href="/here">a new sensor</a>.', "info", {html: true});
        eq("and counted when repeated", bodies()[0].textContent, "Pick a new sensor. (x2)");
        eq("with its link", bodies()[0].querySelectorAll("a").length, 1);
        """)


def test_graph_title_in_a_warning_is_shown_as_text(assert_js, toasts_page):
    """The title of a graph, which anyone who can edit the asset chooses, is not rendered for others who view the asset."""
    assert_js(
        """
        import { checkStrictYAxisRanges } from "/js/chart-data-utils.js";
        """
        + toasts_page
        + """
        checkStrictYAxisRanges(
            [{sensor: {id: 1}, event_value: 100}],
            [{title: markup, "y-axis": {min: 0, max: 10}, plots: [{sensor: 1}]}],
        );
        eq("the warning is shown", bodies().length, 1);
        await settle();
        check("no script in the title runs", window.scriptRan === undefined);
        check("the title is shown as it is", bodies()[0].textContent.includes(markup));
        """
    )
