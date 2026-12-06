"""List the group-settings registry texts for the translation checker.

``services/group_onboarding_panel.py`` (the Discord config panels) shows the
labels, help texts and multiselect option labels of
``web_api/config_registry.GROUP_CONFIG_FIELDS``, the ``CONFIG_CATEGORIES``
labels and the ``db/group_features.FEATURES`` titles and blurbs through
``tr(field["label"], loc)`` etc., so no ``tr("…")`` literal names them. This
writes every such text to ``locales/default_texts/registry.json``, which
``scripts/i18n_defaults.py`` feeds to ``scripts/i18n_check.py``.

Plain ``select`` options are bare stored values ("all", "en") shown as they
are, so they are not listed. The website keeps Dutch for the same English in
``web/apps/web/locales/nl/groups.json``.

Rerun after changing either registry:

    ./venv/bin/python -m scripts.i18n_snapshot_registry          # dry run: show the diff
    ./venv/bin/python -m scripts.i18n_snapshot_registry --write  # write the list

then give any new English its Dutch in ``locales/nl.json``.
"""
from __future__ import annotations

import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

OUT = os.path.join(ROOT, "locales", "default_texts", "registry.json")


def collect():
    from db import group_features
    from web_api import config_registry

    texts = []
    for cat in config_registry.CONFIG_CATEGORIES:
        texts.append(cat.get("label"))
    for field in config_registry.GROUP_CONFIG_FIELDS:
        texts.append(field.get("label"))
        texts.append(field.get("help"))
        for opt in field.get("options") or []:
            if isinstance(opt, dict):  # multiselect: {"value", "label"}
                texts.append(opt.get("label"))
    for feature in group_features.FEATURES:
        texts.append(feature.get("title"))
        texts.append(feature.get("blurb"))
    seen, out = set(), []
    for text in texts:
        if isinstance(text, str) and text.strip() and text not in seen:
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
    print(f"{len(texts)} registry texts ({len(added)} new, {len(removed)} gone)")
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
