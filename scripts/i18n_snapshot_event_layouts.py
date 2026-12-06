"""List the default event-layout texts for the translation checker.

Event posts render through ``services/event_message_layouts``: the code
constant ``DEFAULT_LAYOUTS`` and the template group's (group 1) stored rows in
``web_event_message_layouts`` (event_id 0) are translated block by block with
``tr_default`` (by their exact English, see ``localize_layout``), so no
``tr("…")`` call names them. This writes every such text (text/section
content, standings titles, button labels) to
``locales/default_texts/bot-events.json``, which ``scripts/i18n_defaults.py``
feeds to ``scripts/i18n_check.py``. The database is only read (one SELECT).

Rerun after changing DEFAULT_LAYOUTS or after staff edit the template group's
event layouts:

    ./venv/bin/python -m scripts.i18n_snapshot_event_layouts          # dry run: show the diff
    ./venv/bin/python -m scripts.i18n_snapshot_event_layouts --write  # write the list
    ./venv/bin/python -m scripts.i18n_snapshot_event_layouts --no-db  # code defaults only

then give any new English its Dutch (keep each line's {tokens} on the same
line: a line whose token doesn't resolve is dropped at render time).
"""
from __future__ import annotations

import json
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

OUT = os.path.join(ROOT, "locales", "default_texts", "bot-events.json")
_TOKEN = re.compile(r"\{[a-z0-9_]+\}", re.IGNORECASE)


def _has_words(text: str) -> bool:
    """False for texts that are only placeholders and markup ("## {conquest_headline}")."""
    return bool(re.search(r"[A-Za-z]{2,}", _TOKEN.sub("", text)))


def layout_texts(layout) -> list:
    out = []
    for block in (layout or {}).get("blocks") or []:
        if not isinstance(block, dict):
            continue
        for key in ("content", "title"):
            if isinstance(block.get(key), str):
                out.append(block[key])
        for btn in block.get("buttons") or []:
            if isinstance(btn, dict) and isinstance(btn.get("label"), str):
                out.append(btn["label"])
    return out


def collect(use_db: bool = True) -> list:
    from services.event_message_layouts import DEFAULT_LAYOUTS, TEMPLATE_GROUP_ID

    texts = []
    for layout in DEFAULT_LAYOUTS.values():
        texts.extend(layout_texts(layout))
    if use_db:
        from sqlalchemy import text

        from db.models.base import db_session

        with db_session() as s:
            rows = s.execute(
                text("SELECT layout FROM web_event_message_layouts "
                     "WHERE group_id = :g AND (event_id = 0 OR event_id IS NULL)"),
                {"g": TEMPLATE_GROUP_ID},
            ).fetchall()
        for (raw,) in rows:
            try:
                texts.extend(layout_texts(json.loads(raw)))
            except (ValueError, TypeError):
                continue
    seen, out = set(), []
    for t in texts:
        if t and t.strip() and _has_words(t) and t not in seen:
            seen.add(t)
            out.append(t)
    return out


def main(argv) -> int:
    texts = collect(use_db="--no-db" not in argv)
    try:
        with open(OUT, encoding="utf-8") as fh:
            old = json.load(fh)
    except (OSError, ValueError):
        old = []
    added = [t for t in texts if t not in old]
    removed = [t for t in old if t not in texts]
    for t in added:
        print("+", json.dumps(t, ensure_ascii=False))
    for t in removed:
        print("-", json.dumps(t, ensure_ascii=False))
    print(f"{len(texts)} texts ({len(added)} new, {len(removed)} gone)")
    if "--write" in argv:
        os.makedirs(os.path.dirname(OUT), exist_ok=True)
        with open(OUT, "w", encoding="utf-8") as fh:
            json.dump(texts, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        print("wrote", os.path.relpath(OUT, ROOT))
    else:
        print("dry run; pass --write to save")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
