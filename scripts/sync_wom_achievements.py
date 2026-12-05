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

Run from the wom-sync timer (scripts/sync_wom_fork.py calls `sync`), beside
the EHP rates; by hand it only writes and never commits.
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


def _names(templates) -> list:
    """Every achievement name the templates produce, in order."""
    from services.stat_derivations import achievement_name

    out = []
    for template in templates:
        if template.get("kind") == "base":
            out += [achievement_name(template["name"], 0, level) for level in template["levels"]]
        else:
            out += [achievement_name(template["name"], threshold) for threshold in template["thresholds"]]
    return out


def _problem(templates, source: str) -> str:
    """Why the parsed templates cannot be trusted, or ''."""
    if len(templates) != source.count("name: '") or len(templates) < 50:
        return (f"parsed {len(templates)} of {source.count(chr(110) + 'ame: ' + chr(39))} templates: "
                "the file has changed shape")
    for template in templates:
        steps = template.get("thresholds") or template.get("levels") or []
        if not steps or steps != sorted(steps) or any(step <= 0 for step in steps):
            return f"{template['name']}: thresholds are empty or out of order"
    names = _names(templates)
    if len(names) != len(set(names)):
        return "two achievements would share a name"
    return ""


def _current() -> list:
    try:
        with open(OUT) as handle:
            return json.load(handle).get("templates") or []
    except (OSError, ValueError):
        return []


def _commit(sha: str, lines: list) -> str:
    import subprocess

    disc = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    git, rel = ["git", "-C", disc], os.path.relpath(OUT, disc)
    subprocess.run(git + ["add", "--", rel], capture_output=True)
    message = (f"achievements: sync definitions with Wise Old Man {sha[:7]}\n\n" + "\n".join(lines[:20])
               + "\n\nConverted and checked by scripts/sync_wom_achievements.py.")
    # Pathspec commit: this tree is shared with other sessions' work.
    if subprocess.run(git + ["commit", "-m", message, "--", rel], capture_output=True).returncode != 0:
        return "definitions updated on disk; commit failed"
    branch = subprocess.run(git + ["rev-parse", "--abbrev-ref", "HEAD"],
                            capture_output=True, text=True).stdout.strip()
    push = subprocess.run(git + ["push", "origin", branch], capture_output=True, text=True)
    return f"committed + pushed to {branch}" if push.returncode == 0 else "committed locally; push failed"


def sync(apply: bool, *, commit: bool = True) -> dict:
    """Bring the definitions in step with WOM's repository. Returns
    ``{"status": "current" | "would_update" | "updated" | "error", "sha",
    "changes", "detail"}``. Never raises, and never writes templates it could
    not parse and check: on any problem the file in use stays as it is.

    Nothing needs restarting: the file is reloaded when it changes on disk
    (`services.stat_derivations.definitions`). A new achievement reaches each
    player the next time they are derived.
    """
    try:
        from scripts import sync_wom_efficiency as wom

        sha = wom.remote_head()
        source = wom.fetch(sha, PATH)
        templates = parse(source)
        problem = _problem(templates, source)
        if problem:
            return {"status": "error", "sha": sha, "changes": [], "detail": problem}
        old = _current()
        if old == templates:
            return {"status": "current", "sha": sha, "changes": [], "detail": "definitions unchanged"}
        before, after = set(_names(old)), set(_names(templates))
        changes = [f"+ {name}" for name in sorted(after - before)] + [f"- {name}" for name in sorted(before - after)]
        if not changes:
            changes = ["thresholds or wording changed with no achievement added or removed"]
        if not apply:
            return {"status": "would_update", "sha": sha, "changes": changes, "detail": ""}
        document = {"source": {"repo": f"https://github.com/{wom.REPO}", "commit": sha, "path": PATH,
                               "license": "MIT, Copyright (c) 2020 Ruben Amendoeira"},
                    "templates": templates}
        with open(OUT + ".tmp", "w") as handle:
            json.dump(document, handle, indent=1)
            handle.write("\n")
        os.replace(OUT + ".tmp", OUT)
        detail = _commit(sha, changes) if commit else "written, not committed"
        return {"status": "updated", "sha": sha, "changes": changes, "detail": detail}
    except Exception as exc:
        return {"status": "error", "sha": "", "changes": [], "detail": f"{type(exc).__name__}: {exc}"}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--write", action="store_true", help="write the file (does not commit)")
    args = parser.parse_args()

    result = sync(args.write, commit=False)
    print(f"{result['status']} {result['sha'][:7]} {result['detail']}")
    for line in result["changes"][:40]:
        print(f"  {line}")
    return 1 if result["status"] == "error" else 0


if __name__ == "__main__":
    raise SystemExit(main())
