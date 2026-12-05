"""Compare our WOM-shaped answers with Wise Old Man's own, field by field.

Read-only. One WOM call per group (``/groups/:id/bulk-hiscores``).

    ./venv/bin/python -m scripts.wom_api_parity 3678 [26830 ...]

For every member we both track, builds our ``Player`` + ``Snapshot``
(`services.wom_format`) and compares it with WOM's. Players whose raw stats
differ between the two services (one side has a newer reading) are counted and
left out: this checks the shapes and the derived numbers (levels, per-skill
EHP, per-boss EHB, ttm, tt200m, build, type), not who polled last.
"""
from __future__ import annotations

import asyncio
import collections
import sys


def _close(a, b, tolerance) -> bool:
    if isinstance(a, (int, float)) and isinstance(b, (int, float)) and not isinstance(a, bool):
        return abs(a - b) <= tolerance
    return a == b


def main(argv) -> int:
    groups = [int(a) for a in argv[1:]] or [3678]

    from sqlalchemy import text

    from db.models.base import Session
    from services import wom_format as fmt
    from utils import efficiency, stat_snapshots as store
    from utils.wiseoldman import get_group_bulk_hiscores

    async def fetch():
        rows = []
        for group in groups:
            rows += await get_group_bulk_hiscores(group) or []
        return rows

    wom_rows = asyncio.run(fetch())
    session = Session()
    try:
        session.execute(text("SET SESSION max_statement_time=30"))
        players = {int(w): {"player_id": pid, "wom_id": int(w), "player_name": name,
                            "account_type": account_type, "date_added": added}
                   for pid, w, name, account_type, added in session.execute(text(
                       "SELECT player_id, wom_id, player_name, account_type, date_added "
                       "FROM players WHERE wom_id IS NOT NULL")).fetchall()}
        matched = [r for r in wom_rows if r["player"]["id"] in players]
        readings = store.readings_now(session, [players[r["player"]["id"]]["player_id"] for r in matched])

        totals = collections.Counter()
        fields = collections.Counter()
        examples = collections.defaultdict(list)
        for row in matched:
            theirs_player, theirs = row["player"], row["data"]["data"]
            ours_row = players[theirs_player["id"]]
            reading = readings.get(ours_row["player_id"])
            if reading is None:
                totals["no reading on our side"] += 1
                continue
            score = fmt.scored(reading, efficiency)
            ours = fmt.snapshot(ours_row["wom_id"], reading, score)["data"]
            ours_player = fmt.player(ours_row, reading, score)

            def none(value):
                return max(0, value)        # -1 and 0 both mean "nothing"

            raw_same = (
                all(none(ours["skills"][s]["experience"]) == none(theirs["skills"][s]["experience"])
                    for s in theirs["skills"] if s != "overall")
                and all(none(ours["bosses"].get(b, {}).get("kills", 0)) == none(theirs["bosses"][b]["kills"])
                        for b in theirs["bosses"])
            )
            if set(ours["skills"]) != set(theirs["skills"]) or set(ours["bosses"]) != set(theirs["bosses"]) \
                    or set(ours["activities"]) != set(theirs["activities"]):
                totals["metric lists differ"] += 1
                examples["metric lists"].append((theirs_player["username"],
                                                 sorted(set(theirs["bosses"]) ^ set(ours["bosses"]))[:5],
                                                 sorted(set(theirs["activities"]) ^ set(ours["activities"]))[:5]))
            if not raw_same:
                totals["raw stats differ (one side is newer), left out"] += 1
                continue
            totals["compared"] += 1
            same_type = ours_player["type"] == theirs_player["type"] and ours_player["build"] == theirs_player["build"]

            def check(name, a, b, tolerance=0.0, needs_type=False):
                if needs_type and not same_type:
                    return
                fields[f"{name}: checked"] += 1
                if not _close(a, b, tolerance):
                    fields[f"{name}: DIFFERENT"] += 1
                    if len(examples[name]) < 4:
                        examples[name].append((theirs_player["username"], "ours", a, "wom", b))

            check("player.type", ours_player["type"], theirs_player["type"])
            check("player.build", ours_player["build"], theirs_player["build"])
            check("player.exp", ours_player["exp"], theirs_player["exp"])
            check("player.ehp", ours_player["ehp"], theirs_player["ehp"], 0.01, True)
            check("player.ehb", ours_player["ehb"], theirs_player["ehb"], 0.01, True)
            check("player.ttm", ours_player["ttm"], theirs_player["ttm"], 0.01, True)
            check("player.tt200m", ours_player["tt200m"], theirs_player["tt200m"], 0.01, True)
            for skill, item in theirs["skills"].items():
                mine = ours["skills"][skill]
                check("skill.experience", mine["experience"], item["experience"])
                check("skill.level", mine["level"], item["level"])
                check("skill.rank (within 2%)", mine["rank"], item["rank"], max(2, abs(item["rank"]) * 0.02))
                check("skill.ehp", mine["ehp"], item["ehp"], 0.001, True)
            for boss, item in theirs["bosses"].items():
                mine = ours["bosses"][boss]
                check("boss.kills", mine["kills"], item["kills"])
                check("boss.rank (within 2%)", mine["rank"], item["rank"], max(2, abs(item["rank"]) * 0.02))
                check("boss.ehb", mine["ehb"], item["ehb"], 0.001, True)
            for activity, item in theirs["activities"].items():
                mine = ours["activities"][activity]
                check("activity.score", mine["score"], item["score"])
                check("activity.rank (within 2%)", mine["rank"], item["rank"], max(2, abs(item["rank"]) * 0.02))
            check("computed.ehp", ours["computed"]["ehp"]["value"], theirs["computed"]["ehp"]["value"], 0.01, True)
            check("computed.ehb", ours["computed"]["ehb"]["value"], theirs["computed"]["ehb"]["value"], 0.01, True)

        print(f"WOM members {len(wom_rows)}, tracked by us {len(matched)}")
        for key, count in totals.most_common():
            print(f"  {count:>6}  {key}")
        print("fields:")
        names = sorted({k.split(":")[0] for k in fields})
        for name in names:
            checked, different = fields[f"{name}: checked"], fields[f"{name}: DIFFERENT"]
            print(f"  {name:<18} {checked - different:>7} of {checked:<7} equal" + (f"   ({different} differ)" if different else ""))
        for name, rows in examples.items():
            print(" ", name, rows[:4])
        return 0
    finally:
        session.close()


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
