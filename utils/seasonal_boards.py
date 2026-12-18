"""Seasonal lootboard backgrounds.

A group that turns on ``seasonal_boards`` (group config, off by default) gets
a holiday background in place of its own ``loot_board_type`` while a season
is running, and its own pick back the day the season ends. Nothing is
written to the group's config: the swap is decided at draw time, so the
PNG generator (lootboard/generator.py) and the website's live board
(web_api/routes/lootboard.py) both ask :func:`seasonal_style` and agree.

A season's art is an ordinary ``lootboards`` row (so it also shows up in the
style picker, like Halloween), found here by its ``local_url``. Every
seasonal background must use the standard layout: 1074x795, 32 item slots
and 12 recent-submission slots at the coordinates in data/recent-mapping.csv,
because both renderers place content at fixed pixel positions.

To add a season: put the art under ``lootboard/themes/seasonal/``, insert
its ``lootboards`` row (alembic data migration, see web182a), render its
picker preview to ``static/assets/img/lootboards/{id}.png``, and add a
:class:`Season` below.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Optional, Tuple

THEME_DIR = "/store/droptracker/disc/lootboard/themes/seasonal/"


@dataclass(frozen=True)
class Season:
    key: str
    local_url: str
    # (month, day), both inclusive, UTC dates. A window must not wrap past
    # 31 December: split such a season into two entries instead.
    start: Tuple[int, int]
    end: Tuple[int, int]


SEASONS: Tuple[Season, ...] = (
    # Six days either side of the 25th.
    Season("christmas", THEME_DIR + "christmas.png", (12, 19), (12, 31)),
)


def active_season(today: Optional[date] = None) -> Optional[Season]:
    """The season running on ``today`` (UTC date by default), or None."""
    if today is None:
        today = datetime.now(timezone.utc).date()
    md = (today.month, today.day)
    for season in SEASONS:
        if season.start <= md <= season.end:
            return season
    return None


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
    None (not opted in, no season running, or the season's art is missing)."""
    if not wants_seasonal(config):
        return None
    season = active_season(today)
    if season is None:
        return None
    from db.models.lootboard import LootboardStyle

    row = (
        session.query(LootboardStyle)
        .filter(LootboardStyle.local_url == season.local_url)
        .order_by(LootboardStyle.id)
        .first()
    )
    if row is None or not os.path.exists(row.local_url):
        return None
    return row
