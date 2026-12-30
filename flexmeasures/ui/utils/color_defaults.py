from __future__ import annotations
from flexmeasures.data.models.user import Account

# The colour of cards in the dark theme (--fm-surface in flexmeasures.css).
DARK_SURFACE_COLOR = "#1d2329"
# The contrast of text in the primary colour, such as titles, which is about that of normal text in the dark theme (--fm-text).
# With less, dark primary colours turn into the grey we use for secondary text, so that titles look less important than the text below them.
MIN_TEXT_CONTRAST = 12


def get_color_settings(account: Account | None) -> dict:
    """
    This function returns the primary and secondary color settings for the UI.

    It also provides variations of the primary and secondary colors, such as border color, hover color, and transparent color.
    """

    primary_color: str = "#1a3443"
    secondary_color: str = "#f1a122"
    if account:
        primary_color = str(
            account.primary_color
            or (
                account.consultancy_account
                and account.consultancy_account.primary_color
            )
            or primary_color
        )
        secondary_color = str(
            account.secondary_color
            or (
                account.consultancy_account
                and account.consultancy_account.secondary_color
            )
            or secondary_color
        )

    # Compute variations
    primary_border_color = darken_color(primary_color, 7)
    primary_hover_color = darken_color(primary_color, 4)
    primary_transparent = rgba_color(primary_color, 0.2)
    secondary_hover_color = lighten_color(secondary_color, 4)
    primary_color_on_dark = lighten_until_legible(primary_color, DARK_SURFACE_COLOR)
    secondary_transparent = rgba_color(secondary_color, 0.2)

    return {
        "primary_color": primary_color,
        "primary_border_color": primary_border_color,
        "primary_hover_color": primary_hover_color,
        "primary_transparent": primary_transparent,
        "primary_color_on_dark": primary_color_on_dark,
        "secondary_color": secondary_color,
        "secondary_hover_color": secondary_hover_color,
        "secondary_transparent": secondary_transparent,
    }


def darken_color(hex_color: str, percentage: int) -> str:
    """Darkens a hex color by a given percentage towards black.

    :param hex_color:   The hex color string (e.g. "#abc" or "#aabbcc").
    :param percentage:  The percentage to darken the color (0-100).

    :returns:           The darkened hex color string.

    Examples:
        >>> darken_color("#ffffff", 0)
        '#ffffff'
        >>> darken_color("#ffffff", 100)
        '#000000'
        >>> darken_color("#123456", 50)
        '#091a2b'
        >>> darken_color("#abc", 50)
        '#555d66'
    """
    hex_color = hex_color.lstrip("#")
    hex_color = ensure_6_digit_hex(hex_color)

    r, g, b = int(hex_color[0:2], 16), int(hex_color[2:4], 16), int(hex_color[4:6], 16)
    r = int(r * (1 - percentage / 100))
    g = int(g * (1 - percentage / 100))
    b = int(b * (1 - percentage / 100))
    return f"#{r:02x}{g:02x}{b:02x}"


def lighten_color(hex_color: str, percentage: int) -> str:
    """Lightens a hex color by a given percentage towards white.

    :param hex_color:   The hex color string (e.g. "#abc" or "#aabbcc").
    :param percentage:  The percentage to lighten the color (0-100).

    :returns:           The lightened hex color string.

    Examples:
        >>> lighten_color("#000000", 0)
        '#000000'
        >>> lighten_color("#000000", 100)
        '#ffffff'
        >>> lighten_color("#123456", 50)
        '#8899aa'
        >>> lighten_color("#abc", 50)
        '#d4dde5'
    """
    hex_color = hex_color.lstrip("#")
    hex_color = ensure_6_digit_hex(hex_color)

    r, g, b = int(hex_color[0:2], 16), int(hex_color[2:4], 16), int(hex_color[4:6], 16)
    r = int(r + (255 - r) * percentage / 100)
    g = int(g + (255 - g) * percentage / 100)
    b = int(b + (255 - b) * percentage / 100)
    return f"#{r:02x}{g:02x}{b:02x}"


def relative_luminance(hex_color: str) -> float:
    """Compute the relative luminance of a hex color, as defined by WCAG 2.

    :param hex_color:   The hex color string (e.g. "#abc" or "#aabbcc").
    :returns:           The luminance, from 0 (black) to 1 (white).

    Examples:
        >>> relative_luminance("#000000")
        0.0
        >>> round(relative_luminance("#fff"), 3)
        1.0
    """
    hex_color = ensure_6_digit_hex(hex_color.lstrip("#"))
    channels = [int(hex_color[i : i + 2], 16) / 255 for i in (0, 2, 4)]
    r, g, b = [
        c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in channels
    ]
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast_ratio(hex_color: str, other_hex_color: str) -> float:
    """Compute the contrast ratio between two hex colors, as defined by WCAG 2.

    :param hex_color:       The hex color string (e.g. "#abc" or "#aabbcc").
    :param other_hex_color: The hex color string to compare it with.
    :returns:               The contrast ratio, from 1 (none) to 21 (black on white).

    Example:
        >>> round(contrast_ratio("#000000", "#ffffff"), 1)
        21.0
    """
    darker, lighter = sorted(
        [relative_luminance(hex_color), relative_luminance(other_hex_color)]
    )
    return (lighter + 0.05) / (darker + 0.05)


def lighten_until_legible(hex_color: str, background_color: str) -> str:
    """Lighten a hex color as little as needed for text in it to be legible on a dark background.

    :param hex_color:           The hex color string (e.g. "#abc" or "#aabbcc").
    :param background_color:    The hex color string of the dark background.
    :returns:                   The (possibly lightened) hex color string.

    Examples:
        >>> lighten_until_legible("#ffcc00", "#000000")
        '#ffcc00'
        >>> lighten_until_legible("#000000", "#000000")
        '#c6c6c6'
    """
    for percentage in range(0, 101, 2):
        lightened = lighten_color(hex_color, percentage)
        if contrast_ratio(lightened, background_color) >= MIN_TEXT_CONTRAST:
            return lightened
    return "#ffffff"


def rgba_color(hex_color: str, alpha: float) -> str:
    hex_color = hex_color.lstrip("#")
    hex_color = ensure_6_digit_hex(hex_color)

    r, g, b = int(hex_color[0:2], 16), int(hex_color[2:4], 16), int(hex_color[4:6], 16)
    return f"rgba({r}, {g}, {b}, {alpha})"


def ensure_6_digit_hex(hex_color: str) -> str:
    """Expand 3-digit hex to 6-digit."""
    if len(hex_color) == 3:
        hex_color = "".join([c * 2 for c in hex_color])
    return hex_color
