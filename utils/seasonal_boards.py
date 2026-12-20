"""Seasonal lootboard backgrounds.

A group that turns on ``seasonal_boards`` (group config, off by default) gets
a holiday background in place of its own ``loot_board_type`` while a season
is running, and its own pick back the day the season ends. Nothing is
written to the group's config: the swap is decided at draw time, so the
PNG generator (lootboard/generator.py) and the website's live board
(web_api/routes/lootboard.py) both ask :func:`seasonal_style` and agree.

Seasons live in ``lootboard_seasons`` (web183a), edited by superadmins at
/admin/seasonal-boards (web_api/routes/lootboard_seasons.py): a board style,
the holiday's month/day, and how many days before and after it the board
shows. Windows may cross New Year. Dates are UTC.

A season's art is an ordinary ``lootboards`` row (so it also shows up in the
style picker, like Halloween). It must use the standard layout: 1074x795,
32 item slots and 12 recent-submission slots at the coordinates in
data/recent-mapping.csv, because both renderers place content at fixed
pixel positions.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Iterable, Optional, Tuple

THEME_DIR = "/store/droptracker/disc/lootboard/themes/seasonal/"
BOARD_SIZE = (1074, 795)
MAX_DAYS = 90  # either side; keeps a window well short of a year


@dataclass(frozen=True)
class Window:
    holiday: date
    start: date
    end: date


def _holiday(year: int, month: int, day: int) -> date:
    """The holiday in ``year``; 29 February falls back to the 28th."""
    try:
        return date(year, month, day)
    except ValueError:
        return date(year, month, day - 1)


def windows_around(month: int, day: int, before: int, after: int, today: date) -> Tuple[Window, ...]:
    """The season's windows for last year, this year and next year."""
    out = []
    for year in (today.year - 1, today.year, today.year + 1):
        h = _holiday(year, month, day)
        out.append(Window(h, h - timedelta(days=before), h + timedelta(days=after)))
    return tuple(out)


def current_window(season, today: date) -> Optional[Window]:
    """The window of ``season`` that contains ``today``, or None."""
    for w in windows_around(season.month, season.day, season.days_before, season.days_after, today):
        if w.start <= today <= w.end:
            return w
    return None


def next_window(season, today: date) -> Window:
    """The window running now, or else the next one to start."""
    ws = windows_around(season.month, season.day, season.days_before, season.days_after, today)
    for w in ws:
        if w.end >= today:
            return w
    return ws[-1]


def pick_season(seasons: Iterable, today: date):
    """Of the enabled seasons running on ``today``, the one whose holiday is
    nearest (lowest id on a tie), or None."""
    best = None
    best_key = None
    for s in seasons:
        if not s.enabled:
            continue
        w = current_window(s, today)
        if w is None:
            continue
        key = (abs((w.holiday - today).days), s.id)
        if best_key is None or key < best_key:
            best, best_key = s, key
    return best


def validate_window(month, day, before, after) -> Optional[str]:
    """A reason the window is invalid, or None."""
    for name, v in (("month", month), ("day", day), ("days_before", before), ("days_after", after)):
        if not isinstance(v, int) or isinstance(v, bool):
            return f"{name} must be a whole number"
    if not 1 <= month <= 12:
        return "month must be 1 to 12"
    try:
        date(2024, month, day)  # a leap year, so 29 February is allowed
    except ValueError:
        return "That day does not exist in that month"
    if not 0 <= before <= MAX_DAYS or not 0 <= after <= MAX_DAYS:
        return f"Days before and after must be 0 to {MAX_DAYS}"
    return None


def utc_today() -> date:
    return datetime.now(timezone.utc).date()


def wants_seasonal(config: dict) -> bool:
    """Whether the group opted in. The web editor stores "1"/"0"; missing
    or empty means off."""
    value = (config or {}).get("seasonal_boards")
    if value is None or value == "":
        return False
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def seasonal_style(session, config: dict, today: Optional[date] = None):
    """The ``lootboards`` row to draw instead of the group's own style, or
    None (not opted in, no season running, or the season's art is missing).
    Never raises: a failure here must not stop a board being drawn."""
    if not wants_seasonal(config):
        return None
    try:
        from db.models.lootboard import LootboardSeason, LootboardStyle

        seasons = session.query(LootboardSeason).filter(LootboardSeason.enabled.is_(True)).all()
        season = pick_season(seasons, today or utc_today())
        if season is None:
            return None
        row = session.query(LootboardStyle).filter(LootboardStyle.id == season.style_id).first()
        if row is None or not row.local_url or not os.path.exists(row.local_url):
            return None
        return row
    except Exception as e:  # noqa: BLE001 — fall back to the group's own style
        print(f"[seasonal_boards] lookup failed, using the group's own style: {e}")
        return None
