"""Copy Wise Old Man's achievement definitions into data/efficiency/achievements.json.

Dry-run by default; ``--write`` saves. Idempotent.

    ./venv/bin/python -m scripts.sync_wom_achievements            # show what would change
    ./venv/bin/python -m scripts.sync_wom_achievements --write

The WOM-shaped API (data_api/routes/wom.py) serves achievements under WOM's
own names and thresholds, so they are read from WOM's source the same way the
EHP rates are (scripts/sync_wom_efficiency.py): one template per metric, each
with a list of thresholds. The one template that is not a plain "metric has
reached N" (Base N Stats: every skill at a level) is marked ``kind: base`` and
handled in services/stat_derivations.py.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys

PATH = "server/src/api/modules/achievements/achievement.templates.ts"
OUT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                   "data", "efficiency", "achievements.json")
_BLOCK = re.compile(
    r"\{\s*name: '([^']+)',\s*metric: Metric\.(\w+),\s*(?:measure: '(\w+)',\s*)?thresholds: \[([^\]]*)\]")
_BASE_LEVEL = re.compile(r"getExpForLevel\((\d+)\)")


def parse(source: str) -> list:
    templates = []
    for name, metric, measure, raw in _BLOCK.findall(source):
        entry = {"name": name, "metric": metric.lower()}
        if measure:
            entry["measure"] = measure
        levels = _BASE_LEVEL.findall(raw)
        if levels:
            entry["kind"], entry["levels"] = "base", [int(level) for level in levels]
        else:
            entry["thresholds"] = [int(part.replace("_", "")) for part in raw.split(",") if part.strip()]
        templates.append(entry)
    return templates


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args()

    from scripts import sync_wom_efficiency as wom

    sha = wom.remote_head()
    source = wom.fetch(sha, PATH)
    templates = parse(source)
    if len(templates) != source.count("name: '") or len(templates) < 50:
        print(f"Parsed {len(templates)} of {source.count(chr(110) + 'ame: ' + chr(39))} templates: "
              "WOM's file has changed shape. Nothing written.", file=sys.stderr)
        return 1
    document = {"source": {"repo": f"https://github.com/{wom.REPO}", "commit": sha, "path": PATH,
                           "license": "MIT, Copyright (c) 2020 Ruben Amendoeira"},
                "templates": templates}
    try:
        with open(OUT) as handle:
            current = json.load(handle).get("templates")
    except (OSError, ValueError):
        current = None
    count = sum(len(t.get("thresholds") or t.get("levels")) for t in templates)
    if current == templates:
        print(f"No changes: {len(templates)} templates, {count} achievements.")
        return 0
    print(("Wrote" if args.write else "Would write") + f" {len(templates)} templates, {count} achievements.")
    if args.write:
        with open(OUT, "w") as handle:
            json.dump(document, handle, indent=1)
            handle.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
