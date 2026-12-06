"""Bot translation checker: ``./venv/bin/python -m scripts.i18n_check``.

Finds every translatable string in the bot code (``tr("…", loc)``,
``tr_plural(n, "…", "…", loc)``, ``ldesc("…")``, ``msg("…")``) and checks it
against ``locales/nl.json`` (see utils/i18n.py):

  missing     used in code, no Dutch yet (renders in English)
  mismatched  a translation whose {placeholders} differ from the English
              (always an error: it would drop a value), or an ldesc()
              translation over Discord's 100-character limit
  unused      dictionary entries no code uses (``--prune`` removes them)

Also counts the entries of ``locales/_incoming/<job>.json`` (one file per
parallel worker) as present; ``--merge`` folds them into ``locales/nl.json``.

Flags: --missing (JSON of missing strings with where they are used),
--merge, --prune, --sort, --strict (missing is an error), --verbose.

Default templates translated with ``tr_default`` are looked up at run time by
their exact text, so they can't be found by scanning calls. They're listed in
``scripts/i18n_defaults.py``, which this checker imports to count them as used.
"""
from __future__ import annotations

import ast
import json
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCAN = ["commands", "services", "bots", "utils", "data", "db", "lootboard", "web_api", "workers"]
SKIP_PARTS = {"venv", "__pycache__", "tests", "alembic", ".claude"}
DICT = os.path.join(ROOT, "locales", "nl.json")
INCOMING = os.path.join(ROOT, "locales", "_incoming")
PLACEHOLDER = re.compile(r"\{(\w+)\}")

args = set(a.split("=")[0] for a in sys.argv[1:])


def _lit(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return None
    # implicit concatenation is already folded by the parser into one Constant
    return None


def scan():
    uses = []  # (key, file, line, kind)
    dynamic = []
    for top in SCAN:
        base = os.path.join(ROOT, top)
        for dirpath, dirnames, files in os.walk(base):
            dirnames[:] = [d for d in dirnames if d not in SKIP_PARTS]
            for name in files:
                if not name.endswith(".py"):
                    continue
                path = os.path.join(dirpath, name)
                rel = os.path.relpath(path, ROOT)
                if rel == os.path.join("utils", "i18n.py"):
                    continue
                with open(path, encoding="utf-8") as fh:
                    src = fh.read()
                if not re.search(r"\b(tr|tr_plural|ldesc|msg)\(", src):
                    continue
                try:
                    tree = ast.parse(src)
                except SyntaxError as exc:
                    print(f"SYNTAX {rel}: {exc}")
                    continue
                for node in ast.walk(tree):
                    if not isinstance(node, ast.Call):
                        continue
                    fn = node.func
                    fname = fn.id if isinstance(fn, ast.Name) else fn.attr if isinstance(fn, ast.Attribute) else None
                    if fname in ("tr", "ldesc", "msg") and node.args:
                        k = _lit(node.args[0])
                        if k is not None:
                            uses.append((k, rel, node.lineno, fname))
                        else:
                            dynamic.append(f"{rel}:{node.lineno} {fname}(…)")
                    elif fname == "tr_plural" and len(node.args) >= 3:
                        one, other = _lit(node.args[1]), _lit(node.args[2])
                        if one is not None and other is not None:
                            uses.append((f"{one}|{other}", rel, node.lineno, fname))
    try:
        sys.path.insert(0, ROOT)
        from scripts.i18n_defaults import DEFAULT_TEXTS  # type: ignore

        for k in DEFAULT_TEXTS():
            uses.append((k, "scripts/i18n_defaults.py", 0, "default"))
    except ImportError:
        pass
    return uses, dynamic


def load(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        return {}


def write(path, d):
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(dict(sorted(d.items(), key=lambda kv: kv[0].lower())), fh, ensure_ascii=False, indent=2)
        fh.write("\n")


def main():
    nl = load(DICT)
    incoming = []
    if os.path.isdir(INCOMING):
        for name in sorted(os.listdir(INCOMING)):
            if name.endswith(".json"):
                incoming.append((os.path.join(INCOMING, name), load(os.path.join(INCOMING, name))))

    if "--merge" in args:
        for path, d in incoming:
            for en, du in d.items():
                if not du:
                    continue
                if nl.get(en) and nl[en] != du:
                    print(f"CONFLICT {en!r} keeps {nl[en]!r}, not {du!r} ({os.path.basename(path)})")
                    continue
                nl[en] = du
            os.remove(path)
        write(DICT, nl)
        incoming = []

    merged = dict(nl)
    for _, d in incoming:
        for en, du in d.items():
            if du and not merged.get(en):
                merged[en] = du

    uses, dynamic = scan()
    used = {u[0] for u in uses}
    ldesc_keys = {u[0] for u in uses if u[3] == "ldesc"}
    missing = [u for u in uses if not merged.get(u[0])]

    mismatched = []
    for en, du in merged.items():
        if not du:
            continue
        if sorted(set(PLACEHOLDER.findall(en))) != sorted(set(PLACEHOLDER.findall(du))):
            mismatched.append(f"placeholders: {en!r} → {du!r}")
        if ("|" in en) != ("|" in du):
            mismatched.append(f"plural form: {en!r} → {du!r}")
        if en in ldesc_keys and len(du) > 100:
            mismatched.append(f"over 100 chars for a command description: {du!r}")

    unused = [k for k in nl if k not in used]

    if "--prune" in args:
        write(DICT, {k: v for k, v in nl.items() if k in used})
    elif "--sort" in args:
        write(DICT, nl)

    if "--missing" in args:
        out = {}
        for k, f, line, _ in missing:
            out.setdefault(k, []).append(f"{f}:{line}")
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    print(f"strings in code: {len(used)}  missing Dutch: {len({m[0] for m in missing})}  unused entries: {len(unused)}  mismatched: {len(mismatched)}")
    for m in mismatched:
        print("MISMATCH", m)
    if "--verbose" in args:
        for k in unused:
            print("unused  ", repr(k))
        for d in dynamic:
            print("dynamic ", d)
        for k, f, line, _ in missing:
            print(f"missing  {f}:{line}  {k!r}")
    if mismatched or ("--strict" in args and missing):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
