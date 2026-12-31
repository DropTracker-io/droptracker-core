"""How a clan's in-game announcement card looks: its colour (suggestion #319).

The pop-up's colour comes from its card ``kind``, a closed set every plugin
that shows announcements (6.1.12+) already knows, so each colour in
:data:`KIND_COLORS` works without a plugin update. Any other colour travels as
``card.accent`` beside the closest kind: newer plugins draw the accent, older
ones ignore the field and draw that kind's colour.

The website mirrors this in ``apps/web/lib/announcement-style.ts`` for the
live preview; both test suites share the same example colours.

Stdlib only (the unit tests load this file directly).
"""
from __future__ import annotations

import re

#: The card kind an announcement has always used, and still does by default.
DEFAULT_KIND = "STARTED"
#: kind -> the plugin's own colour for it (``PopupPaint.accent``). DIGEST and
#: ROLL are left out: one wraps its text differently, the other is near TILE.
KIND_COLORS = {
    "STARTED": "#3d9be9",
    "COMPLETE": "#5fc86a",
    "BOARD": "#3fc9b6",
    "TILE": "#e8c547",
    "LINE": "#ff8c42",
    "BLACKOUT": "#e83f6f",
    "LEAD": "#b06af0",
    "ENDED": "#d8c9a3",
    "PROGRESS": "#a8a89e",
}

#: The card writes its headline in the accent on a near-black panel, so a
#: darker colour than this is lightened. Below every colour above.
MIN_LUMINANCE = 0.2

_HEX_RE = re.compile(r"#[0-9a-fA-F]{6}")


class StyleError(ValueError):
    """A style the sender has to fix; the message is shown to them."""


def _rgb(color: str) -> tuple:
    return tuple(int(color[i:i + 2], 16) for i in (1, 3, 5))


def _luminance(rgb) -> float:
    """WCAG relative luminance."""
    r, g, b = (v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4
               for v in (c / 255 for c in rgb))
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def readable(color: str) -> str:
    """The colour blended toward white until it reads on the card."""
    rgb = out = _rgb(color)
    step = 0
    while _luminance(out) < MIN_LUMINANCE:
        step += 1
        out = tuple(int(c + (255 - c) * step / 20 + 0.5) for c in rgb)
    return "#%02x%02x%02x" % out


def closest_kind(color: str) -> str:
    rgb = _rgb(color)
    return min(KIND_COLORS, key=lambda kind: sum(
        (a - b) ** 2 for a, b in zip(rgb, _rgb(KIND_COLORS[kind]))))


def card_colors(color) -> dict:
    """The card fields for a chosen colour: ``{"kind"}``, plus ``"accent"``
    when it is not one of the plugin's own. Nothing chosen = the default."""
    if color in (None, ""):
        return {"kind": DEFAULT_KIND}
    if not isinstance(color, str) or not _HEX_RE.fullmatch(color):
        raise StyleError("The card colour must look like #3d9be9.")
    color = color.lower()
    for kind, own in KIND_COLORS.items():
        if color == own:
            return {"kind": kind}
    color = readable(color)
    return {"kind": closest_kind(color), "accent": color}
