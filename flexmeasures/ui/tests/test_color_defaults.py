import re
from pathlib import Path

import pytest

from flexmeasures.ui.utils.color_defaults import (
    DARK_SURFACE_COLOR,
    MIN_TEXT_CONTRAST,
    contrast_ratio,
    darken_color,
    lighten_color,
    lighten_until_legible,
    rgba_color,
)


def test_color_utils() -> None:
    primary_color: str = "#1a3443"
    secondary_color: str = "f1a122"

    assert darken_color(primary_color, 7) == "#18303e"
    assert darken_color(primary_color, 4) == "#183140"
    assert rgba_color(primary_color, 0.2) == "rgba(26, 52, 67, 0.2)"
    assert lighten_color(secondary_color, 4) == "#f1a42a"
    assert rgba_color(secondary_color, 0.2) == "rgba(241, 161, 34, 0.2)"


@pytest.mark.parametrize("primary_color", ["#1a3443", "#000000", "#c21431", "#abc"])
def test_primary_color_is_legible_on_dark(primary_color: str) -> None:
    """Any primary colour an organisation may set can be read in the dark theme."""
    color = lighten_until_legible(primary_color, DARK_SURFACE_COLOR)
    assert contrast_ratio(color, DARK_SURFACE_COLOR) >= MIN_TEXT_CONTRAST


def test_legible_color_is_left_alone_on_dark() -> None:
    assert lighten_until_legible("#ffe9c2", DARK_SURFACE_COLOR) == "#ffe9c2"


def test_titles_stand_out_from_secondary_text_on_dark() -> None:
    """Titles (in the primary colour) are about as bright as normal text, rather than as secondary text."""
    css = Path(__file__).parents[1] / "static" / "css" / "flexmeasures.css"
    dark_theme = css.read_text().split('[data-bs-theme="dark"] {')[1].split("}")[0]
    text, muted = (
        contrast_ratio(
            re.search(rf"--fm-{name}: (#\w+);", dark_theme)[1], DARK_SURFACE_COLOR
        )
        for name in ("text", "muted")
    )
    assert MIN_TEXT_CONTRAST > 1.5 * muted
    assert MIN_TEXT_CONTRAST == pytest.approx(text, rel=0.05)


def test_dark_surface_color_matches_the_stylesheet() -> None:
    """The legibility is computed for the colour that cards really have."""
    css = Path(__file__).parents[1] / "static" / "css" / "flexmeasures.css"
    dark_theme = css.read_text().split('[data-bs-theme="dark"] {')[1].split("}")[0]
    assert re.search(r"--fm-surface: (#\w+);", dark_theme)[1] == DARK_SURFACE_COLOR
