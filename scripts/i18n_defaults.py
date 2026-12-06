"""Default template texts that are translated by exact text at run time.

``tr_default(text, loc)`` looks a whole default template up by its English
(for example a template group's stored embed description), so no ``tr("…")``
call names it and the checker can't find it by scanning. Each list in
``locales/default_texts/<source>.json`` names such texts, so the checker
counts them as used and reports them when they have no Dutch.

Regenerate a source after staff change the template group's designs; its
generator says how (e.g. ``scripts/i18n_snapshot_defaults.py``).
"""
import json
import os

_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "locales", "default_texts")


def DEFAULT_TEXTS():
    out = []
    if not os.path.isdir(_DIR):
        return out
    for name in sorted(os.listdir(_DIR)):
        if name.endswith(".json"):
            with open(os.path.join(_DIR, name), encoding="utf-8") as fh:
                out.extend(t for t in json.load(fh) if isinstance(t, str) and t.strip())
    return out
