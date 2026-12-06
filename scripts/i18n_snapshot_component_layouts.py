"""List the built-in Components V2 layout texts for the translation checker.

``services/component_layout.DEFAULT_LAYOUTS`` (notification starting layouts)
and ``services/hof_layout.DEFAULT_LAYOUT`` (the Hall of Fame default) are
translated block by block with ``tr_default`` (by their exact English), so no
``tr("…")`` call names them. This writes every such text to
``locales/default_texts/bot-layouts-hof.json``, which
``scripts/i18n_defaults.py`` feeds to ``scripts/i18n_check.py``.

Rerun after changing either default:

    ./venv/bin/python -m scripts.i18n_snapshot_component_layouts          # dry run: show the diff
    ./venv/bin/python -m scripts.i18n_snapshot_component_layouts --write  # write the list

then give any new English its Dutch in ``locales/nl.json``.
"""
from __future__ import annotations

import json
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

OUT = os.path.join(ROOT, "locales", "default_texts", "bot-layouts-hof.json")

# The keys localize_default_layout translates.
_TEXT_KEYS = ("content", "title", "line", "bracket", "empty")
_TOKEN = re.compile(r"\{[a-z0-9_:]+\}", re.IGNORECASE)


def _has_words(text: str) -> bool:
    """False for texts that are only placeholders and markup ("## {quest_name}")."""
    return bool(re.search(r"[A-Za-z]{2,}", _TOKEN.sub("", text)))


def _layout_texts(layout):
    for block in (layout or {}).get("blocks") or []:
        if not isinstance(block, dict):
            continue
        for key in _TEXT_KEYS:
            value = block.get(key)
            if isinstance(value, str):
                yield value
        for button in block.get("buttons") or []:
            if isinstance(button, dict) and isinstance(button.get("label"), str):
                yield button["label"]


def collect():
    from services import component_layout, hof_layout

    texts = []
    for layout in component_layout.DEFAULT_LAYOUTS.values():
        texts.extend(_layout_texts(layout))
    texts.extend(_layout_texts(hof_layout.DEFAULT_LAYOUT))
    seen, out = set(), []
    for text in texts:
        if text.strip() and _has_words(text) and text not in seen:
            seen.add(text)
            out.append(text)
    return out


def main(argv):
    texts = collect()
    try:
        with open(OUT, encoding="utf-8") as fh:
            current = json.load(fh)
    except (OSError, ValueError):
        current = []
    added = [t for t in texts if t not in current]
    removed = [t for t in current if t not in texts]
    print(f"{len(texts)} default layout texts ({len(added)} new, {len(removed)} gone)")
    for t in added:
        print("  + " + t.replace("\n", "\\n"))
    for t in removed:
        print("  - " + t.replace("\n", "\\n"))
    if "--write" not in argv:
        print("dry run; pass --write to update " + os.path.relpath(OUT, ROOT))
        return 0
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, "w", encoding="utf-8") as fh:
        json.dump(texts, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    print("wrote " + os.path.relpath(OUT, ROOT))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
