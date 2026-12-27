"""Tests for the boxes around flashed messages, in flexmeasures/ui/static/css/flexmeasures.css."""

import json
from pathlib import Path

import pytest

CSS = (Path(__file__).resolve().parents[2] / "static/css/flexmeasures.css").read_text()


@pytest.mark.parametrize(
    "category, background",
    [
        # Flask's own category, used by the connector pages and by Flask-Security (e.g. after "Forgot password").
        ("info fs-error-msg", "rgb(207, 244, 252)"),
        # Flask-Security's category for "You must sign in to view this resource.", shown like our own "danger".
        ("error fs-error-msg", "rgb(248, 215, 218)"),
        ("danger fs-error-msg", "rgb(248, 215, 218)"),
    ],
)
def test_flashed_message_gets_a_box(assert_js, category, background):
    """A flashed message of each category shows in a coloured box, as base.html renders it (through security/_messages.html)."""
    assert_js(f"""
        const style = document.createElement("style");
        style.textContent = {json.dumps(CSS)};
        document.head.append(style);
        document.body.insertAdjacentHTML(
            "beforeend",
            `<ul class="flashes"><li class={json.dumps(category)}>A message</li></ul>`,
        );
        const message = getComputedStyle(document.querySelector(".flashes li"));
        eq("background", message.backgroundColor, {json.dumps(background)});
        eq("padding", message.paddingTop, "16px");
        """)
