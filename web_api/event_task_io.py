"""Event task import/export: the spreadsheet format (pure — no DB, no Quart).

Group leaders move tasks between events, or build them in Google Sheets /
Excel, as a CSV file with one task per row:

    label | type | target | amount | points | items | items_rule |
    needs_review | difficulty | advanced

The plain columns cover what most tasks need. ``advanced`` takes the task's
config as JSON for everything else (combat-achievement lists, slayer masters,
PB completion modes, …), so an export re-imports with nothing lost.

This module only turns rows into task payloads and tasks into rows. Whether a
payload is a valid task is decided by the one task validator every write uses
(routes/event_task_validation.validate_task_payload); the routes call it per
row and report its message against that row.
"""
from __future__ import annotations

import csv
import io
import json
import re
from dataclasses import dataclass, field

MAX_ROWS = 300
MAX_BYTES = 1_000_000

# Board-game tiers (db.models.events.EVENT_TASK_DIFFICULTIES), kept as a
# literal so this module stays import-free; a unit test pins the two together.
DIFFICULTIES = ("air", "water", "earth", "fire")

# Config keys the bingo/conquest designers set on the cells they create. They
# mean nothing on a task arriving by file, so they are never exported.
DESIGNER_KEYS = ("bingo_auto", "conquest_auto")

# Types a file may create. "competition" is the SOTW/BOTW race task, managed
# by the event's own settings, so it is neither exported nor imported.
IMPORT_TYPES = (
    "item_collection", "kc_target", "xp_target", "skill_target", "pb_target",
    "loot_value", "pet_collection", "ca_target", "slayer_target",
    "ehb_target", "ehp_target", "loot_sweep", "custom",
)

# Friendly names accepted in the "type" column (case and spaces ignored).
TYPE_ALIASES: dict[str, str] = {
    "item": "item_collection", "items": "item_collection", "drop": "item_collection",
    "drops": "item_collection", "item_collection": "item_collection",
    "kc": "kc_target", "kills": "kc_target", "killcount": "kc_target",
    "kill_count": "kc_target", "kc_target": "kc_target",
    "xp": "xp_target", "experience": "xp_target", "xp_target": "xp_target",
    "level": "skill_target", "skill": "skill_target", "skill_target": "skill_target",
    "pb": "pb_target", "time": "pb_target", "personal_best": "pb_target",
    "pb_target": "pb_target",
    "loot": "loot_value", "gp": "loot_value", "loot_value": "loot_value",
    "pet": "pet_collection", "pets": "pet_collection", "pet_collection": "pet_collection",
    "ca": "ca_target", "combat_achievement": "ca_target", "ca_target": "ca_target",
    "slayer": "slayer_target", "slayer_task": "slayer_target", "slayer_target": "slayer_target",
    "ehb": "ehb_target", "ehb_target": "ehb_target",
    "ehp": "ehp_target", "ehp_target": "ehp_target",
    "loot_sweep": "loot_sweep",
    "custom": "custom", "manual": "custom",
}

# The short name each type exports as (what a person would type).
EXPORT_TYPE = {
    "item_collection": "item", "kc_target": "kc", "xp_target": "xp",
    "skill_target": "level", "pb_target": "pb", "loot_value": "loot",
    "pet_collection": "pet", "ca_target": "ca", "slayer_target": "slayer",
    "ehb_target": "ehb", "ehp_target": "ehp", "loot_sweep": "loot_sweep",
    "custom": "custom",
}

# column key -> (header, accepted header aliases, guide text)
COLUMNS: list[tuple[str, tuple[str, ...], str]] = [
    ("label", ("name", "task", "task_name", "title"),
     "Required. The task's name as players see it. Must be unique in the event."),
    ("type", ("task_type",),
     "Required. What the task tracks: item, kc, xp, level, pb, loot, pet, ca, "
     "slayer, ehb, ehp or custom."),
    ("target", ("boss", "npc", "item_name", "skill", "source"),
     "The item, boss or skill. Exact in-game names. For loot, an optional boss "
     "the GP must come from."),
    ("amount", ("target_value", "goal", "count", "quantity", "qty"),
     "How many: kills, XP, GP, a level, or a time. 1,000 / 500k / 2.5m / 1b "
     "all work. PB times as mm:ss or h:mm:ss."),
    ("points", ("pts", "score"),
     "Points the task is worth. Whole number, 0 or more. Empty means 0."),
    ("items", ("any_of", "item_list"),
     "Item tasks only: several items separated by |, e.g. "
     "Staff of the dead | Zamorakian spear. Replaces target."),
    ("items_rule", ("match", "items_match"),
     "With items: any (one of them counts, the default) or all (every one is "
     "needed)."),
    ("needs_review", ("requires_confirmation", "review", "needs_approval"),
     "yes to make every completion wait for an admin to approve it. Empty means no."),
    ("difficulty", ("tier",),
     "Board-game events only: air, water, earth or fire. Leave empty otherwise."),
    ("advanced", ("config",),
     "Optional. The task's full settings as JSON, for options the columns "
     "above don't cover. Exports fill it in; you rarely need to write it."),
]
HEADERS = [key for key, _a, _h in COLUMNS]

EXAMPLES: list[dict[str, str]] = [
    {"label": "Twisted bow", "type": "item", "target": "Twisted bow", "amount": "1", "points": "10"},
    {"label": "Any Godsword hilt", "type": "item", "points": "5",
     "items": "Armadyl hilt | Bandos hilt | Saradomin hilt | Zamorak hilt", "items_rule": "any"},
    {"label": "100 Vorkath kills", "type": "kc", "target": "Vorkath", "amount": "100", "points": "4"},
    {"label": "5m Slayer XP", "type": "xp", "target": "Slayer", "amount": "5m", "points": "3"},
    {"label": "Inferno under 1 hour", "type": "pb", "target": "TzKal-Zuk", "amount": "1:00:00",
     "points": "8", "needs_review": "yes"},
    {"label": "50m GP from Zulrah", "type": "loot", "target": "Zulrah", "amount": "50m", "points": "6"},
    {"label": "Any raids pet", "type": "pet", "amount": "1", "points": "10",
     "advanced": '{"categories": ["raids"]}'},
    {"label": "Screenshot at the Grand Exchange", "type": "custom", "amount": "1", "points": "1",
     "needs_review": "yes"},
]


class RowError(ValueError):
    """A row that can't become a task payload; the message names the fix."""


@dataclass
class ParsedFile:
    rows: list[tuple[int, dict]] = field(default_factory=list)   # (line, cells)
    ignored_columns: list[str] = field(default_factory=list)


def _norm(text: str) -> str:
    return re.sub(r"[\s\-]+", "_", text.strip().lower())


_HEADER_LOOKUP = {}
for _key, _aliases, _help in COLUMNS:
    _HEADER_LOOKUP[_key] = _key
    for _alias in _aliases:
        _HEADER_LOOKUP[_alias] = _key

# Spreadsheet formula guard (CSV injection): a cell an export writes that a
# spreadsheet would run as a formula is prefixed with ' — and an import takes
# that ' off again, so the text round-trips unchanged.
_FORMULA_START = ("=", "+", "-", "@", "\t", "\r")


def _guard(cell: str) -> str:
    if cell.startswith(_FORMULA_START) and not re.fullmatch(r"-?\d+(\.\d+)?", cell):
        return "'" + cell
    return cell


def _unguard(cell: str) -> str:
    if len(cell) > 1 and cell[0] == "'" and cell[1] in "=+-@\t\r":
        return cell[1:]
    return cell


# --- reading -------------------------------------------------------------------------------------

def parse_csv(text: str) -> ParsedFile:
    """CSV text -> rows keyed by column. Commas, semicolons and tabs are all
    accepted (Excel saves ``;`` in many locales). Raises ``RowError`` for a
    file that can't be read at all; per-row problems are left to the caller."""
    if len(text.encode("utf-8", "ignore")) > MAX_BYTES:
        raise RowError(f"The file is too large. Keep it under {MAX_BYTES // 1000:,} KB.")
    text = text.lstrip("\ufeff")
    if not text.strip():
        raise RowError("The file is empty.")
    first = text.splitlines()[0]
    delimiter = max((",", ";", "\t"), key=first.count)
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    try:
        header = next(reader)
    except (csv.Error, StopIteration) as exc:
        raise RowError(f"The file couldn't be read as CSV ({exc}).") from None
    keys: list[str | None] = []
    ignored: list[str] = []
    for raw in header:
        key = _HEADER_LOOKUP.get(_norm(raw))
        if key in keys:
            raise RowError(f"The column '{raw.strip()}' appears twice.")
        keys.append(key)
        if key is None and raw.strip():
            ignored.append(raw.strip())
    for required in ("label", "type"):
        if required not in keys:
            raise RowError(
                f"The first row must be the column names, including '{required}'. "
                "Download the template to start from the right layout.")
    out = ParsedFile(ignored_columns=ignored)
    try:
        for cells in reader:
            line = reader.line_num
            if not any(c.strip() for c in cells):
                continue
            row = {}
            for key, cell in zip(keys, cells):
                if key:
                    row[key] = _unguard(cell.strip())
            out.rows.append((line, row))
            if len(out.rows) > MAX_ROWS:
                raise RowError(f"At most {MAX_ROWS} tasks per file. Split it into smaller files.")
    except csv.Error as exc:
        raise RowError(f"The file couldn't be read as CSV ({exc}).") from None
    if not out.rows:
        raise RowError("The file has column names but no tasks.")
    return out


_SUFFIX = {"k": 1_000, "m": 1_000_000, "b": 1_000_000_000}


def parse_amount(text: str, ttype: str) -> int | None:
    """'1,000' / '500k' / '2.5m' / '1b' -> int; a PB time 'm:ss' or 'h:mm:ss'
    -> seconds. Empty -> None (the validator says whether that's allowed)."""
    raw = (text or "").strip().replace(",", "").replace("_", "").replace(" ", "")
    if not raw:
        return None
    if ttype == "pb_target" and ":" in raw:
        parts = raw.split(":")
        if len(parts) > 3 or not all(re.fullmatch(r"\d+(\.\d+)?", p) for p in parts):
            raise RowError(f"'{text}' isn't a time. Use mm:ss or h:mm:ss, e.g. 18:00.")
        seconds = 0.0
        for p in parts:
            seconds = seconds * 60 + float(p)
        return int(round(seconds))
    m = re.fullmatch(r"(\d+(?:\.\d+)?)([kmb]?)", raw.lower())
    if not m:
        raise RowError(f"'{text}' isn't an amount. Use a number like 100, 500k or 2.5m.")
    value = float(m.group(1)) * _SUFFIX.get(m.group(2), 1)
    if value != int(value):
        raise RowError(f"'{text}' isn't a whole number.")
    return int(value)


def format_amount(value, ttype: str) -> str:
    if value is None:
        return ""
    value = int(value)
    if ttype == "pb_target":
        h, rem = divmod(value, 3600)
        m, s = divmod(rem, 60)
        return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"
    return str(value)


_YES = {"yes", "y", "true", "1", "x"}
_NO = {"no", "n", "false", "0", ""}


def _parse_bool(text: str, column: str) -> bool:
    v = (text or "").strip().lower()
    if v in _YES:
        return True
    if v in _NO:
        return False
    raise RowError(f"'{column}' must be yes or no, not '{text}'.")


def row_to_payload(row: dict) -> dict:
    """One row's cells -> a task create payload (as POST /events/{id}/tasks
    takes). Raises ``RowError`` for anything the columns themselves get wrong."""
    label = (row.get("label") or "").strip()
    if not label:
        raise RowError("The label is empty.")
    if len(label) > 255:
        raise RowError("The label is longer than 255 characters.")
    raw_type = (row.get("type") or "").strip()
    if not raw_type:
        raise RowError("The type is empty.")
    ttype = TYPE_ALIASES.get(_norm(raw_type))
    if ttype == "competition" or _norm(raw_type) == "competition":
        raise RowError("Competition race tasks are set up in the event's Competition settings.")
    if ttype not in IMPORT_TYPES:
        raise RowError(
            f"'{raw_type}' isn't a task type. Use item, kc, xp, level, pb, loot, pet, "
            "ca, slayer, ehb, ehp or custom.")

    points_text = (row.get("points") or "").strip().replace(",", "")
    if not points_text:
        points = 0
    elif re.fullmatch(r"\d+", points_text):
        points = int(points_text)
    else:
        raise RowError(f"Points must be a whole number, 0 or more, not '{row.get('points')}'.")

    config: dict = {}
    advanced = (row.get("advanced") or "").strip()
    if advanced:
        try:
            config = json.loads(advanced)
        except ValueError:
            raise RowError("'advanced' isn't valid JSON. Leave it empty unless you copied it from an export.") from None
        if not isinstance(config, dict):
            raise RowError("'advanced' must be a JSON object, like {\"categories\": [\"raids\"]}.")

    items_text = (row.get("items") or "").strip()
    rule = _norm(row.get("items_rule") or "") or "any"
    if items_text:
        if ttype != "item_collection":
            raise RowError("The items column only applies to item tasks.")
        names = [n.strip() for n in re.split(r"[|\n]", items_text) if n.strip()]
        if rule not in ("any", "all"):
            raise RowError(f"items_rule must be any or all, not '{row.get('items_rule')}'.")
        if config.get("items") or config.get("kind"):
            raise RowError("Give the items in the items column or in advanced, not both.")
        config = {**config, "kind": "any_of" if rule == "any" else "all_of",
                  "items": [{"item_name": n} for n in names]}
    elif (row.get("items_rule") or "").strip():
        raise RowError("items_rule only applies when the items column is filled in.")

    difficulty = (row.get("difficulty") or "").strip().lower() or None
    if difficulty is not None and difficulty not in DIFFICULTIES:
        raise RowError(f"difficulty must be air, water, earth or fire, not '{row.get('difficulty')}'.")

    payload = {
        "type": ttype,
        "label": label,
        "target": (row.get("target") or "").strip() or None,
        "target_value": parse_amount(row.get("amount") or "", ttype),
        "points": points,
        "requires_confirmation": _parse_bool(row.get("needs_review") or "", "needs_review"),
        "difficulty": difficulty,
    }
    if config:
        payload["config"] = config
    return payload


# --- writing -------------------------------------------------------------------------------------

def is_exportable(task) -> bool:
    """Authored tasks only. Not the competition race task (managed by the
    event), and not a board game's per-team copies of pool tasks, which the
    game creates as it is played (``config.board_instance``)."""
    if task.type == "competition":
        return False
    try:
        config = json.loads(task.config) if task.config else {}
    except (TypeError, ValueError):
        return True
    return not (isinstance(config, dict) and config.get("board_instance"))


def task_to_row(task) -> dict:
    """An EventTask (or anything with its attributes) -> a row of cells."""
    try:
        config = json.loads(task.config) if task.config else {}
    except (TypeError, ValueError):
        config = {}
    if not isinstance(config, dict):
        config = {}
    for key in DESIGNER_KEYS:
        config.pop(key, None)
    items, rule = "", ""
    entries = config.get("items")
    if (task.type == "item_collection" and config.get("kind") in ("any_of", "all_of")
            and set(config) == {"kind", "items"} and isinstance(entries, list) and entries
            and all(isinstance(i, dict) and set(i) == {"item_name"} for i in entries)):
        items = " | ".join(str(i["item_name"]) for i in entries)
        rule = "any" if config["kind"] == "any_of" else "all"
        config = {}
    return {
        "label": task.label or "",
        "type": EXPORT_TYPE.get(task.type, task.type),
        "target": task.target or "",
        "amount": format_amount(task.target_value, task.type),
        "points": str(int(task.points or 0)),
        "items": items,
        "items_rule": rule,
        "needs_review": "yes" if task.requires_confirmation else "",
        "difficulty": task.difficulty or "",
        "advanced": json.dumps(config, ensure_ascii=False) if config else "",
    }


def rows_to_csv(rows: list[dict]) -> str:
    """Rows -> CSV text with a UTF-8 byte-order mark, so Excel reads names
    with accents and symbols correctly."""
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerow(HEADERS)
    for row in rows:
        writer.writerow([_guard(str(row.get(h, "") or "")) for h in HEADERS])
    return "\ufeff" + buf.getvalue()


def template_csv() -> str:
    return rows_to_csv(EXAMPLES)


def format_spec() -> dict:
    """What the import screen shows: columns, types, examples, limits."""
    return {
        "columns": [
            {"key": key, "aliases": list(aliases), "help": help_text,
             "required": key in ("label", "type")}
            for key, aliases, help_text in COLUMNS
        ],
        "types": [
            {"type": t, "name": EXPORT_TYPE[t],
             "aliases": sorted(a for a, v in TYPE_ALIASES.items() if v == t and a != EXPORT_TYPE[t])}
            for t in IMPORT_TYPES
        ],
        "examples": [{h: ex.get(h, "") for h in HEADERS} for ex in EXAMPLES],
        "template_csv": template_csv(),
        "max_rows": MAX_ROWS,
        "max_bytes": MAX_BYTES,
    }
