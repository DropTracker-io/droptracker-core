"""A clan's own edit of its Wrapped: which pages, in what order, its own
words, entries it would rather not show, and the soundtrack.

The story itself (services/wrapped_group.py) is computed and stored as
usual, with spares behind each list and ``available`` naming every page the
clan has data for. A design is a small overlay on it, applied by the website
when it draws the story (web ``lib/wrapped-design.ts``), so the designer's
preview is instant and saving never recomputes anything. The capture page
the renderers screenshot reads the same overlay, so the video matches.

Stored one per clan per year in ``recap_snapshots`` (scope ``gw_design``):
no table of its own.

Page ids: a slide kind (``"moments"``), an event page (``"event:2"``) or a
custom page (``"custom:1"``). The intro always opens and the summary always
closes; neither can be hidden or moved.

List entry keys (``exclude``) must match the website's ``entryKey``:

    moments, grind       "{player_id}:{item_id}"
    biggest_drops, pets  "{item_id}"
    members              "{player_id}"
    top_npcs             "{npc_id}"
    clan_log             "{item_id}"   (the rarest-slots list)
"""
from __future__ import annotations

import re
from datetime import datetime
from typing import Optional

from services import wrapped_music

SCOPE = "gw_design"
DESIGN_VERSION = 1

FIXED_FIRST = "intro"
FIXED_LAST = "summary"
CUSTOM_MAX = 3
EXCLUDE_MAX = 40          # per list
LISTS = ("moments", "grind", "biggest_drops", "pets", "members", "top_npcs", "clan_log")
# Pages whose kicker/note a clan may rewrite: all of them except the two ends.
TEXT_LIMITS = {"kicker": 40, "note": 160}
CUSTOM_LIMITS = {"title": 60, "body": 400, "highlight": 30}

_ID = re.compile(r"^(?:[a-z_]{2,20}|event:\d{1,2}|custom:[1-9])$")
_KEY = re.compile(r"^-?\d{1,12}(?::-?\d{1,12})?$")
_CTRL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def clean_text(value, limit: int) -> str:
    """Plain text: no control characters, runs of spaces folded, trimmed and
    cut to ``limit``. Line breaks survive (a custom page's body may use them)."""
    if not isinstance(value, str):
        return ""
    value = _CTRL.sub("", value.replace("\r\n", "\n"))
    value = re.sub(r"[ \t]+", " ", value)
    value = re.sub(r"\n{3,}", "\n\n", value)
    return value.strip()[:limit]


def page_ids(slides: list[dict]) -> list[str]:
    out = []
    for s in slides or []:
        kind = s.get("kind")
        if kind == "event":
            out.append(f"event:{int(s.get('index') or 0)}")
        elif kind:
            out.append(str(kind))
    return out


def normalize(raw, available: Optional[list[str]] = None) -> dict:
    """A design from untrusted input, always valid. ``available`` (the
    story's page ids) drops pages the clan has no data for; custom pages are
    always allowed."""
    raw = raw if isinstance(raw, dict) else {}
    allowed = set(available) if available is not None else None

    custom = {}
    raw_custom = raw.get("custom") if isinstance(raw.get("custom"), dict) else {}
    for cid, page in raw_custom.items():
        if not (isinstance(cid, str) and cid.startswith("custom:") and _ID.match(cid)):
            continue
        if int(cid.split(":")[1]) > CUSTOM_MAX or not isinstance(page, dict):
            continue
        entry = {k: clean_text(page.get(k), n) for k, n in CUSTOM_LIMITS.items()}
        if entry["title"] or entry["body"] or entry["highlight"]:
            custom[cid] = entry

    def known(pid: str) -> bool:
        if not isinstance(pid, str) or not _ID.match(pid) or pid in (FIXED_FIRST, FIXED_LAST):
            return False
        if pid.startswith("custom:"):
            return pid in custom
        return allowed is None or pid in allowed

    order, seen = [], set()
    for pid in raw.get("order") or []:
        if known(pid) and pid not in seen:
            order.append(pid)
            seen.add(pid)
    for cid in custom:                       # a custom page is never lost by omission
        if cid not in seen:
            order.append(cid)
            seen.add(cid)
    hidden = sorted({p for p in (raw.get("hidden") or []) if isinstance(p, str) and p in seen})

    text = {}
    raw_text = raw.get("text") if isinstance(raw.get("text"), dict) else {}
    for pid, t in raw_text.items():
        if not isinstance(t, dict) or not (known(pid) and not pid.startswith("custom:")):
            continue
        entry = {k: clean_text(t.get(k), n) for k, n in TEXT_LIMITS.items()}
        entry = {k: v for k, v in entry.items() if v}
        if entry:
            text[pid] = entry

    exclude = {}
    raw_ex = raw.get("exclude") if isinstance(raw.get("exclude"), dict) else {}
    for name in LISTS:
        keys = []
        for k in raw_ex.get(name) or []:
            k = str(k)
            if _KEY.match(k) and k not in keys:
                keys.append(k)
        if keys:
            exclude[name] = keys[:EXCLUDE_MAX]

    music = raw.get("music")
    music = music if (music == wrapped_music.NO_MUSIC or music in wrapped_music.SLUGS) else None

    return {"version": DESIGN_VERSION, "order": order, "hidden": hidden, "text": text,
            "custom": custom, "exclude": exclude, "music": music}


def load(session, group_id: int, year: int) -> Optional[dict]:
    from services import recap

    stored = recap.load_snapshot(session, SCOPE, group_id, str(year))
    if not stored:
        return None
    meta = {k: stored.get(k) for k in ("updated_at", "updated_by")}
    return {**normalize(stored), **meta}


def save(session, group_id: int, year: int, design: dict, user_id: Optional[int],
         available: Optional[list[str]] = None) -> dict:
    from services import recap

    clean = normalize(design, available)
    stored = {**clean, "updated_at": datetime.utcnow().isoformat(timespec="seconds"),
              "updated_by": user_id}
    recap.save_snapshot(session, SCOPE, group_id, str(year), stored)
    return stored


def music_slug(design: Optional[dict]) -> Optional[str]:
    """The track a clan's video plays: its pick, else the default; None for
    no music."""
    return wrapped_music.resolve((design or {}).get("music"))
