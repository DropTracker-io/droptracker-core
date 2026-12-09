"""Add each quest's quest-point reward to ``data/quests.json`` (ticket #574).

The Data API's ``quest_points`` used to come only from quest-completion
notifications, so a player who had never finished a quest with the plugin
running got a full quest list and a null. With a point value on every quest the
server can sum the finished ones itself (``utils/quests.quest_points_from_states``).

**Source:** the OSRS Wiki's ``Quests/Free-to-play`` and ``Quests/Members``
pages, rendered. Their quest tables are generated from each quest's own
``{{Quest rewards|qp=}}``, so they are the wiki's per-quest values in one
place. Rows are matched to our quest ids by name (case and punctuation folded).
The Recipe for Disaster parts are named differently on each side, so they go
through ``SUBQUEST_ALIASES``.

**Checks before anything is written**, because a scheduled run writes unattended:

* the scraped tables must sum to the wiki's own published total
  (``{{Globals|quest points}}``), so a half-rendered table never lands;
* at least ``MIN_QUESTS`` rows must parse.

A quest the wiki lists that our file does not know (RuneLite's enum lags a
release by a few days) and a quest of ours the wiki does not list are reported,
not fatal: the first is picked up once ``scripts.sync_quest_names`` adds the id,
the second keeps no ``points`` and the sum treats it as unknown.

Miniquests award no quest points and are written as 0. Recipe for Disaster
itself carries its whole 10 and each part its 1; the sum counts the parts only
while RFD is unfinished (see ``utils/quests``).

Dry-run by default; ``--write`` saves the file. Runs weekly from
``droptracker-quest-reference.timer`` (after ``sync_quest_names``)::

    ./venv/bin/python -m scripts.sync_quest_points
    ./venv/bin/python -m scripts.sync_quest_points --write
"""
from __future__ import annotations

import argparse
import html
import json
import os
import re
import sys
import urllib.parse
import urllib.request

OUT_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "data", "quests.json")
API = "https://oldschool.runescape.wiki/api.php"
PAGES = ("Quests/Free-to-play", "Quests/Members")
MIN_QUESTS = 150

#: Our subquest name (RuneLite's) -> the wiki's row name for the same part.
SUBQUEST_ALIASES = {
    "Recipe for Disaster - Another Cook's Quest": "Recipe for Disaster/Another Cook's Quest",
    "Recipe for Disaster - Mountain Dwarf": "Recipe for Disaster/Freeing the Mountain Dwarf",
    "Recipe for Disaster - Wartface & Bentnoze": "Recipe for Disaster/Freeing the Goblin generals",
    "Recipe for Disaster - Pirate Pete": "Recipe for Disaster/Freeing Pirate Pete",
    "Recipe for Disaster - Lumbridge Guide": "Recipe for Disaster/Freeing the Lumbridge Guide",
    "Recipe for Disaster - Evil Dave": "Recipe for Disaster/Freeing Evil Dave",
    "Recipe for Disaster - Skrach Uglogwee": "Recipe for Disaster/Freeing Skrach Uglogwee",
    "Recipe for Disaster - Sir Amik Varze": "Recipe for Disaster/Freeing Sir Amik Varze",
    "Recipe for Disaster - King Awowogei": "Recipe for Disaster/Freeing King Awowogei",
    "Recipe for Disaster - Culinaromancer": "Recipe for Disaster/Defeating the Culinaromancer",
}

_ROW_RE = re.compile(r'<tr data-rowid="([^"]*)"[^>]*>(.*?)</tr>', re.S)
_CELL_RE = re.compile(r"<td[^>]*>(.*?)</td>", re.S)
#: Column of the quest-point value: #, Name, Difficulty, Length, QP, ...
_QP_COLUMN = 4


def name_key(name: str) -> str:
    """Case, punctuation and ``&``/``and`` folded, so "Wanted!" meets "Wanted"."""
    return re.sub(r"[^a-z0-9]", "", name.lower().replace("&", "and"))


def _get(params: dict, user_agent: str) -> dict:
    url = API + "?" + urllib.parse.urlencode({"format": "json", "formatversion": 2, **params})
    req = urllib.request.Request(url, headers={"User-Agent": user_agent})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.load(resp)


def parse_table(rendered: str) -> dict:
    """``{wiki page name: quest points}`` from one rendered quest-list page."""
    out = {}
    for row_id, body in _ROW_RE.findall(rendered):
        cells = [html.unescape(re.sub(r"<[^>]+>", "", c)).strip() for c in _CELL_RE.findall(body)]
        if len(cells) <= _QP_COLUMN:
            continue
        match = re.match(r"\d+", cells[_QP_COLUMN].replace(",", ""))
        if match:
            out[html.unescape(row_id)] = int(match.group(0))
    return out


def fetch(user_agent: str) -> tuple:
    """(``{wiki name: qp}``, the wiki's published total or None)."""
    points = {}
    for page in PAGES:
        points.update(parse_table(_get({"action": "parse", "page": page, "prop": "text"},
                                       user_agent)["parse"]["text"]))
    expanded = _get({"action": "expandtemplates", "text": "{{Globals|quest points}}",
                     "prop": "wikitext"}, user_agent)
    raw = str(expanded.get("expandtemplates", {}).get("wikitext", "")).replace(",", "")
    total = int(raw) if raw.strip().isdigit() else None
    return points, total


def apply_points(current: dict, wiki: dict) -> tuple:
    """Our quest file with ``points`` set from ``wiki``; plus what did not match.

    Returns ``(quests, unmatched_ours, unmatched_wiki)``. Pure, for tests.
    """
    by_key = {name_key(name): name for name in wiki}
    miniquests = {int(i) for i in current.get("miniquests", [])}
    used = set()
    quests, unmatched = [], []
    for quest in current.get("quests", []):
        entry = {"id": int(quest["id"]), "name": quest["name"]}
        wiki_name = SUBQUEST_ALIASES.get(quest["name"]) or by_key.get(name_key(quest["name"]))
        if wiki_name in wiki:
            entry["points"] = wiki[wiki_name]
            used.add(wiki_name)
        elif entry["id"] in miniquests:
            entry["points"] = 0
        else:
            unmatched.append(entry)
        quests.append(entry)
    return quests, unmatched, sorted(set(wiki) - used)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--write", action="store_true", help="save data/quests.json")
    args = parser.parse_args(argv)

    from utils.wiki_ua import USER_AGENT

    wiki, published = fetch(USER_AGENT)
    # Parts of a quest ("Recipe for Disaster/...") are inside their parent's total.
    table_total = sum(qp for name, qp in wiki.items() if "/" not in name)
    print(f"{len(wiki)} wiki rows, {table_total} quest points in the tables, "
          f"the wiki's published total is {published}.")
    if len(wiki) < MIN_QUESTS:
        print(f"Only {len(wiki)} rows parsed; the page layout changed. Not writing.")
        return 1
    if published is None or table_total != published:
        print("The tables do not add up to the wiki's total; a table is incomplete. Not writing.")
        return 1

    with open(OUT_PATH, encoding="utf-8") as fh:
        current = json.load(fh)
    quests, unmatched, wiki_only = apply_points(current, wiki)

    before = {int(q["id"]): q.get("points") for q in current.get("quests", [])}
    changed = [q for q in quests if before.get(q["id"]) != q.get("points")]
    for quest in changed:
        print(f"  ~ {quest['id']}  {quest['name']}: {before.get(quest['id'])} -> {quest.get('points')}")
    for quest in unmatched:
        print(f"  ? {quest['id']}  {quest['name']}: not on the wiki's quest lists, no points")
    for name in wiki_only:
        print(f"  + {name} ({wiki[name]} QP): on the wiki, not in our file yet "
              "(scripts.sync_quest_names adds it once RuneLite's enum has it)")

    summed = sum(q.get("points") or 0 for q in quests
                 if int(q["id"]) not in {int(i) for i in current.get("subquests", [])})
    print(f"{len(changed)} changed, {len(unmatched)} without points; "
          f"our quests sum to {summed} of {published}.")

    if not args.write:
        print("Dry run. --write saves data/quests.json.")
        return 0
    if not changed:
        print("Nothing to write.")
        return 0
    current["quests"] = quests
    current["total_quest_points"] = published
    tmp = OUT_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(current, fh, indent=1, ensure_ascii=False)
        fh.write("\n")
    os.replace(tmp, OUT_PATH)
    print(f"Wrote {OUT_PATH}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
