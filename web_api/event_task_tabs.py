"""Task tabs (web187a): an event's tasks split into named, ordered tabs.

An organiser turns tabs on per event and names them: a difficulty ladder
(the preset: Easy / Medium / Hard / Elite) or anything else ("God Wars",
"Raids", "Bonus"). Each task sits in at most one tab by key; a task with no
tab, or one whose tab was removed, shows under "Other" on the event page.

Stored on the event as JSON (``web_events.task_tabs``: ``[{"key", "label"}]``)
with an on/off switch (``task_tabs_enabled``), so switching tabs off keeps
the organiser's names and every task's assignment for later. Pure helpers;
the routes call them and turn ``TabError`` into a 422.

Not the board game's ``difficulty`` (air/water/earth/fire): that one picks
which tasks a tile draws from and what it pays, and stays as it is.
"""
from __future__ import annotations

import json
import re

MAX_TABS = 12
LABEL_MAX = 40
KEY_MAX = 24
_KEY_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,22}[a-z0-9])?$")

PRESET_DIFFICULTY = (
    {"key": "easy", "label": "Easy"},
    {"key": "medium", "label": "Medium"},
    {"key": "hard", "label": "Hard"},
    {"key": "elite", "label": "Elite"},
)


class TabError(ValueError):
    """A tab list or a task's tab the organiser sent can't be stored."""


def slug(label: str) -> str:
    out = re.sub(r"[^a-z0-9]+", "-", label.lower()).strip("-")[:KEY_MAX].strip("-")
    return out or "tab"


def clean_tabs(raw) -> list[dict]:
    """Validate an organiser's tab list into ``[{"key", "label"}]``.

    A tab without a key gets one from its label (deduplicated with -2, -3…),
    so the client may send labels only; keys it does send are kept, which is
    what keeps tasks attached through a rename.
    """
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise TabError("tabs must be a list.")
    if len(raw) > MAX_TABS:
        raise TabError(f"At most {MAX_TABS} tabs.")
    out: list[dict] = []
    seen: set[str] = set()
    labels: set[str] = set()
    for i, item in enumerate(raw, start=1):
        if not isinstance(item, dict):
            raise TabError(f"Tab {i} must be an object with a label.")
        label = str(item.get("label") or "").strip()
        if not label:
            raise TabError(f"Tab {i} needs a name.")
        if len(label) > LABEL_MAX:
            raise TabError(f"Tab names are at most {LABEL_MAX} characters.")
        if label.lower() in labels:
            raise TabError(f"Two tabs are called “{label}”.")
        labels.add(label.lower())
        key = item.get("key")
        if key is not None:
            key = str(key).strip().lower()
            if not _KEY_RE.match(key):
                raise TabError(f"Tab {i} has an invalid key.")
            if key in seen:
                raise TabError(f"Tab {i} repeats the key “{key}”.")
        else:
            base = slug(label)
            key, n = base, 2
            while key in seen:
                suffix = f"-{n}"
                key = base[: KEY_MAX - len(suffix)] + suffix
                n += 1
        seen.add(key)
        out.append({"key": key, "label": label})
    return out


def stored_tabs(raw: str | None) -> list[dict]:
    """The event's saved tabs; anything unreadable reads as none."""
    if not raw:
        return []
    try:
        data = json.loads(raw)
        return clean_tabs(data)
    except (TypeError, ValueError):
        return []


def tabs_payload(ev) -> dict:
    """``task_tabs`` on the event summary: the switch and the tabs in order."""
    return {
        "enabled": bool(getattr(ev, "task_tabs_enabled", False)),
        "tabs": stored_tabs(getattr(ev, "task_tabs", None)),
    }


def clean_task_tab(ev, raw) -> str | None:
    """A task's tab key: one of the event's tabs, or None (no tab)."""
    if raw is None or raw == "":
        return None
    key = str(raw).strip().lower()
    if key not in {t["key"] for t in stored_tabs(getattr(ev, "task_tabs", None))}:
        raise TabError("That tab doesn't exist on this event. Save the tab list first.")
    return key


def removed_keys(before: list[dict], after: list[dict]) -> set[str]:
    """Keys dropped by an edit: their tasks fall back to no tab."""
    return {t["key"] for t in before} - {t["key"] for t in after}
