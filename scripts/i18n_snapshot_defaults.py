"""Snapshot the template group's notification designs for the translation checker.

``./venv/bin/python -m scripts.i18n_snapshot_defaults``           dry run: prints the list and what changed
``./venv/bin/python -m scripts.i18n_snapshot_defaults --apply``   writes locales/default_texts/bot-notify.json

Groups without their own designs use the template group's (group 1)
``group_embeds`` rows, and ``db.ops.get_group_embed`` translates those with
``tr_default`` by their exact English. Those texts appear in no ``tr("…")``
call, so ``scripts/i18n_check.py`` only knows about them from this list
(via ``scripts/i18n_defaults.py``). Rerun it after staff edit the template
group's designs, then give any new text its Dutch and run the checker.

Read-only on the database. Collected: each group-1 design's title,
description and message text (``content``), and its fields' names and values.
Texts that are only placeholders, markdown and punctuation are left out: there
is nothing in them to translate.
"""
from __future__ import annotations

import json
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "locales", "default_texts", "bot-notify.json")
TEMPLATE_GROUP_ID = 1

_TOKEN = re.compile(r"\{[a-z0-9_]+\}", re.IGNORECASE)
_EMOJI = re.compile(r"<a?:\w+:\d+>|:\w+:")


def has_words(text: str) -> bool:
    """True when something translatable is left once placeholders and emoji go."""
    stripped = _EMOJI.sub("", _TOKEN.sub("", text))
    return bool(re.search(r"[A-Za-z]{2,}", stripped))


def collect() -> list[str]:
    sys.path.insert(0, ROOT)
    from db.models.base import db_session
    from db.models.embed import Field, GroupEmbed

    texts: list[str] = []
    with db_session() as s:
        embeds = (
            s.query(GroupEmbed)
            .filter(GroupEmbed.group_id == TEMPLATE_GROUP_ID)
            .order_by(GroupEmbed.embed_id)
            .all()
        )
        for embed in embeds:
            texts.extend([embed.title, embed.description, embed.content])
            fields = (
                s.query(Field)
                .filter(Field.embed_id == embed.embed_id)
                .order_by(Field.field_id)
                .all()
            )
            for field in fields:
                texts.extend([field.field_name, field.field_value])
    out: list[str] = []
    for text in texts:
        if isinstance(text, str) and text.strip() and has_words(text) and text not in out:
            out.append(text)
    return out


def main() -> int:
    apply = "--apply" in sys.argv[1:]
    texts = collect()
    try:
        with open(OUT, encoding="utf-8") as fh:
            current = json.load(fh)
    except (OSError, ValueError):
        current = []
    added = [t for t in texts if t not in current]
    removed = [t for t in current if t not in texts]
    print(f"{len(texts)} default texts on group {TEMPLATE_GROUP_ID}; "
          f"{len(added)} new, {len(removed)} gone since the last snapshot")
    for t in added:
        print("  +", json.dumps(t, ensure_ascii=False))
    for t in removed:
        print("  -", json.dumps(t, ensure_ascii=False))
    if not apply:
        print("Dry run. Pass --apply to write", os.path.relpath(OUT, ROOT))
        return 0
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, "w", encoding="utf-8") as fh:
        json.dump(texts, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    print("Wrote", os.path.relpath(OUT, ROOT))
    return 0


if __name__ == "__main__":
    sys.exit(main())
