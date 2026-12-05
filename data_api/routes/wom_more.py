"""The rest of ``/wom/v2``: search, records, achievements, names, group
statistics / activity / CSV, and the leaderboards.

Same blueprint and rules as ``data_api/routes/wom.py`` (read that first).
These read what ``services/stat_derivations.py`` works out in the background:
``player_records``, ``player_achievements``, ``player_name_changes``,
``group_activity`` and the Redis gains sets.

A leaderboard is "everyone we track" for a global key and "the players this
key may read" for any other, so a clan key sees its own members ranked and
nothing about anyone else.
"""
from __future__ import annotations

import csv
import io
import json
from datetime import datetime
from typing import List, Optional

from quart import g, request
from sqlalchemy import bindparam, text

from data_api import scope
from data_api.routes.wom import (
    _PLAYER_COLUMNS, _find_player, _group_members, _message, _paging, _player_row,
    _scored_players, _served, wom_bp,
)

LEADERBOARD_SIZE = 20
UNKNOWN_DATE = "1970-01-01T00:00:00.000Z"


# --------------------------------------------------------------------------- #
# Shared
# --------------------------------------------------------------------------- #

def _metric_param(required: bool = True):
    """``(metric, kind, error)`` from ``?metric=``."""
    from services import wom_format as fmt
    from utils import efficiency

    metric = request.args.get("metric") or ""
    if not metric and not required:
        return None, None, None
    kind = fmt.metric_kind(metric, efficiency.tables()["bosses"])
    if kind is None:
        return None, None, _message("Invalid enum value for 'metric'.", 400)
    return metric, kind, None


def _period_param(required: bool = True):
    from services.stat_derivations import PERIODS

    period = request.args.get("period") or ""
    if not period and not required:
        return None, None
    if period == "five_min":
        return period, None                 # WOM has it; we do not derive it, so it is always empty
    if period not in PERIODS:
        return None, _message("Invalid enum value for 'period'. Expected five_min | day | week | month | year", 400)
    return period, None


def _readable_ids(session, key: dict) -> Optional[set]:
    """The players a non-global key may read, or None for "everyone"."""
    if key.get("scope") == "global":
        return None
    if key["owner_type"] == "group":
        rows = session.execute(text(
            "SELECT player_id FROM user_group_association WHERE group_id = :g AND player_id IS NOT NULL"
        ).bindparams(g=key["group_id"])).fetchall()
    else:
        rows = session.execute(text(
            "SELECT player_id FROM players WHERE user_id = :u").bindparams(u=key["owner_user_id"])).fetchall()
    return {int(r[0]) for r in rows}


def _players_by_ids(session, player_ids: List[int]) -> dict:
    """``{player_id: (row, reading, score)}`` for visible players with a WOM id."""
    ids = [int(p) for p in dict.fromkeys(player_ids)]
    visible = scope.visible_player_ids(session, ids)
    if not visible:
        return {}
    rows = session.execute(text(
        f"SELECT {_PLAYER_COLUMNS} FROM players WHERE player_id IN :ids AND wom_id IS NOT NULL"
    ).bindparams(bindparam("ids", expanding=True)), {"ids": visible}).fetchall()
    players = [_player_row(row) for row in rows]
    return {row["player_id"]: (row, reading, score) for row, reading, score in _scored_players(session, players)}


def _player_json(entry) -> dict:
    from services import wom_format as fmt

    row, reading, score = entry
    return fmt.player(row, reading, score)


def _type_filters():
    return request.args.get("playerType") or None, request.args.get("playerBuild") or None


def _passes(player: dict, player_type: Optional[str], build: Optional[str]) -> bool:
    return (player_type is None or player["type"] == player_type) and (build is None or player["build"] == build)


def _achievement_json(wom_id, name, metric, measure, threshold, achieved_at, accuracy) -> dict:
    from services import wom_format as fmt

    return {"playerId": wom_id, "name": name, "metric": metric, "measure": measure,
            "threshold": int(threshold), "createdAt": fmt.iso(achieved_at) if achieved_at else UNKNOWN_DATE,
            "accuracy": int(accuracy) if accuracy is not None and achieved_at else -1, "legacy": False}


def _record_json(wom_id, period, metric, value, updated_at) -> dict:
    from services import wom_format as fmt

    whole = metric not in ("ehp", "ehb")
    return {"id": -1, "playerId": wom_id, "period": period, "metric": metric,
            "value": int(value) if whole else value, "updatedAt": fmt.iso(updated_at)}


def _name_change_json(row, wom_id) -> dict:
    from services import wom_format as fmt

    change_id, old, new, created = row
    stamp = fmt.iso(created)
    return {"id": int(change_id), "playerId": wom_id, "oldName": old, "newName": new, "status": "approved",
            "reviewContext": None, "resolvedAt": stamp, "updatedAt": stamp, "createdAt": stamp}


# --------------------------------------------------------------------------- #
# Players
# --------------------------------------------------------------------------- #

@wom_bp.route("/players/search", methods=["GET"])
async def player_search():
    username = (request.args.get("username") or "").strip()
    if not username:
        return _message("Parameter 'username' is undefined.", 400)
    limit, offset, error = _paging()
    if error is not None:
        return error
    key = g.api_key

    def build(session):
        readable = _readable_ids(session, key)
        rows = session.execute(text(
            "SELECT player_id FROM players WHERE player_name LIKE :prefix AND wom_id IS NOT NULL "
            "ORDER BY player_name LIMIT 400").bindparams(prefix=username.replace("%", "").replace("_", r"\_") + "%")
        ).fetchall()
        ids = [int(r[0]) for r in rows if readable is None or int(r[0]) in readable]
        ids = scope.visible_player_ids(session, ids)[offset:offset + limit]
        found = _players_by_ids(session, ids)
        return [_player_json(found[pid]) for pid in ids if pid in found]

    return await _served("wom.player.search", 2, build, "Not found.")


@wom_bp.route("/players/<username>/records", methods=["GET"])
async def player_records(username: str):
    period, error = _period_param(required=False)
    if error is not None:
        return error
    metric, _kind, error = _metric_param(required=False)
    if error is not None:
        return error
    key = g.api_key

    def build(session):
        row = _find_player(session, key, username=username)
        if row is None:
            return None
        rows = session.execute(text(
            "SELECT period, metric, value, updated_at FROM player_records WHERE player_id = :p "
            "ORDER BY period, value DESC").bindparams(p=row["player_id"])).fetchall()
        return [_record_json(row["wom_id"], *r) for r in rows
                if (period is None or r[0] == period) and (metric is None or r[1] == metric)]

    return await _served("wom.player.records", 1, build, "Player not found.")


@wom_bp.route("/players/<username>/achievements", methods=["GET"])
async def player_achievements(username: str):
    key = g.api_key

    def build(session):
        row = _find_player(session, key, username=username)
        if row is None:
            return None
        rows = session.execute(text(
            "SELECT name, metric, measure, threshold, achieved_at, accuracy FROM player_achievements "
            "WHERE player_id = :p ORDER BY achieved_at IS NULL, achieved_at DESC, name"
        ).bindparams(p=row["player_id"])).fetchall()
        return [_achievement_json(row["wom_id"], *r) for r in rows]

    return await _served("wom.player.achievements", 1, build, "Player not found.")


@wom_bp.route("/players/<username>/achievements/progress", methods=["GET"])
async def player_achievement_progress(username: str):
    key = g.api_key

    def build(session):
        from services import stat_derivations as derive, wom_format as fmt
        from utils import efficiency, stat_snapshots as store

        row = _find_player(session, key, username=username)
        if row is None:
            return None
        reading = store.reading_at(session, row["player_id"], datetime.utcnow())
        held = {r[0]: (r[1], r[2]) for r in session.execute(text(
            "SELECT name, achieved_at, accuracy FROM player_achievements WHERE player_id = :p"
        ).bindparams(p=row["player_id"])).fetchall()}
        values, skills = {}, {}
        if reading is not None:
            score = fmt.scored(reading, efficiency)
            values, skills = derive.flat_values(reading, score), score["skills"]
        out, previous = [], {}
        for definition in derive.definitions():
            current = max(0, derive.achievement_value(definition, values, skills))
            threshold = definition["threshold"]
            # Progress within this step starts where the step before it ended.
            family = (definition["metric"], definition["measure"])
            floor = previous.get(family, 0)
            previous[family] = threshold
            achieved = held.get(definition["name"])
            entry = _achievement_json(row["wom_id"], definition["name"], definition["metric"],
                                      definition["measure"], threshold,
                                      achieved[0] if achieved else None, achieved[1] if achieved else None)
            if achieved is None:
                entry["createdAt"], entry["accuracy"] = None, None
            entry["currentValue"] = int(current) if definition["metric"] not in ("ehp", "ehb") else current
            entry["absoluteProgress"] = round(min(1.0, current / threshold), 4) if threshold else 1.0
            span = threshold - floor
            entry["relativeProgress"] = round(min(1.0, max(0.0, (current - floor) / span)), 4) if span > 0 else 1.0
            out.append(entry)
        return out

    return await _served("wom.player.achievements.progress", 2, build, "Player not found.")


@wom_bp.route("/players/<username>/names", methods=["GET"])
async def player_names(username: str):
    import asyncio

    from data_api.core import SessionLocal

    key = g.api_key

    def load():
        session = SessionLocal()
        try:
            row = _find_player(session, key, username=username)
            if row is None:
                return None, None
            rows = session.execute(text(
                "SELECT id, old_name, new_name, created_at FROM player_name_changes WHERE player_id = :p "
                "ORDER BY created_at DESC").bindparams(p=row["player_id"])).fetchall()
            return row, [_name_change_json(r, row["wom_id"]) for r in rows]
        finally:
            session.close()

    row, ours = await asyncio.to_thread(load)
    body, source = ours, "droptracker"
    if row is not None:
        # We only began recording renames on 2026-12-05; Wise Old Man has kept
        # them for years. Its history for a tracked player, ours on top.
        from services import wom_fallback

        theirs = await wom_fallback.player("names", row["player_name"])
        if isinstance(theirs, list) and theirs:
            known = {(item.get("oldName"), item.get("newName")) for item in theirs}
            body = [item for item in ours if (item["oldName"], item["newName"]) not in known] + theirs
            source = "wiseoldman"
    return await _served("wom.player.names", 1, lambda _session: body, "Player not found.", source)


@wom_bp.route("/groups/<int:group_id>/update-all", methods=["POST"])
async def group_update_all(group_id: int):
    """WOM's "update all": bring the clan's members the poller has not read
    in the last hour to the front of its queue. No verification code: the key
    already says whose clan it is."""
    key = g.api_key

    def build(session):
        from services import hiscores_poller
        from utils.redis import RedisClient

        found = _member_ids(session, key, group_id)
        if found is None:
            return None
        conn = RedisClient().client
        if not conn.set(f"wom:update-all:{group_id}", "1", nx=True, ex=600):
            return {"message": "This group was updated in the last 10 minutes. Its members are already queued."}
        moved = hiscores_poller.bring_forward(conn, [row["player_id"] for row in found[1]])
        return {"message": f"{moved} outdated (updated > 1h ago) players are being updated. "
                           "This can take up to a few minutes."}

    return await _served("wom.group.update_all", 10, build, "Group not found.")


def _group_json(group_id_wom, name, description, created, updated, members) -> dict:
    from services import wom_format as fmt

    return {"id": int(group_id_wom), "name": name, "clanChat": None, "description": description,
            "homeworld": None, "verified": False, "patron": False, "profileImage": None, "bannerImage": None,
            "score": 0, "createdAt": fmt.iso(created), "updatedAt": fmt.iso(updated), "memberCount": int(members)}


_GROUP_SELECT = """
    SELECT g.group_id, g.wom_id, g.group_name, g.description, g.date_added, g.date_updated,
           (SELECT COUNT(*) FROM user_group_association a WHERE a.group_id = g.group_id AND a.player_id IS NOT NULL)
    FROM `groups` g
"""


@wom_bp.route("/players/<username>/groups", methods=["GET"])
async def player_groups(username: str):
    limit, offset, error = _paging()
    if error is not None:
        return error
    key = g.api_key

    def build(session):
        from services import wom_format as fmt
        from utils import clan_ranks

        row = _find_player(session, key, username=username)
        if row is None:
            return None
        groups = session.execute(text(
            _GROUP_SELECT + " JOIN user_group_association m ON m.group_id = g.group_id "
            "WHERE m.player_id = :p AND g.wom_id IS NOT NULL AND g.group_id <> 2 ORDER BY g.group_id"
        ).bindparams(p=row["player_id"])).fetchall()
        out = []
        for group in groups:
            if not scope.key_may_read_group(key, int(group[0])):
                continue
            try:
                role = clan_ranks.rank_for_player(int(group[1]), row["player_name"]) or "member"
            except Exception:
                role = "member"
            out.append({"playerId": row["wom_id"], "groupId": int(group[1]), "role": role,
                        "createdAt": fmt.iso(group[4]), "updatedAt": fmt.iso(group[5]),
                        "group": _group_json(*group[1:])})
        return out[offset:offset + limit]

    return await _served("wom.player.groups", 1, build, "Player not found.")


# --------------------------------------------------------------------------- #
# Groups
# --------------------------------------------------------------------------- #

@wom_bp.route("/groups", methods=["GET"])
async def group_search():
    name = (request.args.get("name") or "").strip()
    limit, offset, error = _paging()
    if error is not None:
        return error
    key = g.api_key

    def build(session):
        rows = session.execute(text(
            _GROUP_SELECT + " WHERE g.wom_id IS NOT NULL AND g.group_id <> 2 AND g.group_name LIKE :name "
            "ORDER BY g.group_name LIMIT 500").bindparams(name="%" + name.replace("%", "") + "%")).fetchall()
        allowed = [row for row in rows if scope.key_may_read_group(key, int(row[0]))]
        return [_group_json(*row[1:]) for row in allowed[offset:offset + limit]]

    return await _served("wom.group.search", 1, build, "Not found.")


def _member_ids(session, key, group_id):
    found = _group_members(session, key, group_id)
    if found is None:
        return None
    return found[0], found[1]


@wom_bp.route("/groups/<int:group_id>/statistics", methods=["GET"])
async def group_statistics(group_id: int):
    key = g.api_key

    def build(session):
        from services import wom_format as fmt

        found = _member_ids(session, key, group_id)
        if found is None:
            return None
        scored = [(row, reading, score) for row, reading, score in _scored_players(session, found[1]) if reading]
        if not scored:
            return None
        snapshots = [(row, reading, score, fmt.snapshot(row["wom_id"], reading, score)["data"])
                     for row, reading, score in scored]
        count = len(snapshots)
        average = {"skills": {}, "bosses": {}, "activities": {}, "computed": {}}
        leaders = {"skills": {}, "bosses": {}, "activities": {}, "computed": {}}
        fields = {"skills": ("experience", "level", "rank", "ehp"), "bosses": ("kills", "rank", "ehb"),
                  "activities": ("score", "rank"), "computed": ("value", "rank")}
        main = {"skills": "experience", "bosses": "kills", "activities": "score", "computed": "value"}
        for section, names in fields.items():
            for metric in snapshots[0][3][section]:
                item = {"metric": metric}
                for field in names:
                    known = [data[section][metric][field] for _r, _rd, _s, data in snapshots
                             if data[section][metric][field] > -1]
                    value = sum(known) / len(known) if known else -1
                    item[field] = value if field in ("ehp", "ehb", "value") else int(round(value))
                average[section][metric] = item
                best = max(snapshots, key=lambda entry: entry[3][section][metric][main[section]])
                top = dict(best[3][section][metric])
                top["player"] = fmt.player(best[0], best[1], best[2]) if top[main[section]] > 0 else None
                leaders[section][metric] = top
        maxed_200m = sum(1 for _r, _rd, score, _d in snapshots
                         for xp in score["skills"].values() if xp >= 200_000_000)
        return {
            "maxedCombatCount": sum(1 for _r, _rd, score, _d in snapshots if score["combat_level"] >= 126),
            "maxedTotalCount": sum(1 for _r, _rd, score, _d in snapshots
                                   if score["total_level"] >= 99 * (len(fmt.SKILLS) - 1)),
            "maxed200msCount": maxed_200m,
            "averageStats": {"id": -1, "playerId": -1, "createdAt": None, "importedAt": None, "data": average},
            "metricLeaders": leaders,
            "memberCount": count,
        }

    return await _served("wom.group.statistics", 10, build, "Group not found.")


@wom_bp.route("/groups/<int:group_id>/achievements", methods=["GET"])
async def group_achievements(group_id: int):
    limit, offset, error = _paging()
    if error is not None:
        return error
    key = g.api_key

    def build(session):
        found = _member_ids(session, key, group_id)
        if found is None:
            return None
        ids = [row["player_id"] for row in found[1]]
        if not ids:
            return []
        rows = session.execute(text(
            "SELECT player_id, name, metric, measure, threshold, achieved_at, accuracy FROM player_achievements "
            "WHERE player_id IN :ids AND achieved_at IS NOT NULL ORDER BY achieved_at DESC LIMIT :n OFFSET :o"
        ).bindparams(bindparam("ids", expanding=True)), {"ids": ids, "n": limit, "o": offset}).fetchall()
        players = _players_by_ids(session, [int(r[0]) for r in rows])
        out = []
        for r in rows:
            entry = players.get(int(r[0]))
            if entry is None:
                continue
            item = _achievement_json(entry[0]["wom_id"], *r[1:])
            item["player"] = _player_json(entry)
            out.append(item)
        return out

    return await _served("wom.group.achievements", 3, build, "Group not found.")


@wom_bp.route("/groups/<int:group_id>/records", methods=["GET"])
async def group_records(group_id: int):
    period, error = _period_param()
    if error is not None:
        return error
    metric, _kind, error = _metric_param()
    if error is not None:
        return error
    limit, offset, error = _paging()
    if error is not None:
        return error
    key = g.api_key

    def build(session):
        found = _member_ids(session, key, group_id)
        if found is None:
            return None
        ids = [row["player_id"] for row in found[1]]
        if not ids or period == "five_min":
            return []
        rows = session.execute(text(
            "SELECT player_id, period, metric, value, updated_at FROM player_records "
            "WHERE period = :period AND metric = :metric AND player_id IN :ids "
            "ORDER BY value DESC LIMIT :n OFFSET :o"
        ).bindparams(bindparam("ids", expanding=True)),
            {"period": period, "metric": metric, "ids": ids, "n": limit, "o": offset}).fetchall()
        players = _players_by_ids(session, [int(r[0]) for r in rows])
        out = []
        for r in rows:
            entry = players.get(int(r[0]))
            if entry is not None:
                item = _record_json(entry[0]["wom_id"], *r[1:])
                item["player"] = _player_json(entry)
                out.append(item)
        return out

    return await _served("wom.group.records", 3, build, "Group not found.")


@wom_bp.route("/groups/<int:group_id>/name-changes", methods=["GET"])
async def group_name_changes(group_id: int):
    limit, offset, error = _paging()
    if error is not None:
        return error
    key = g.api_key

    def build(session):
        found = _member_ids(session, key, group_id)
        if found is None:
            return None
        wom_ids = {row["player_id"]: row["wom_id"] for row in found[1]}
        if not wom_ids:
            return []
        rows = session.execute(text(
            "SELECT id, old_name, new_name, created_at, player_id FROM player_name_changes "
            "WHERE player_id IN :ids ORDER BY created_at DESC LIMIT :n OFFSET :o"
        ).bindparams(bindparam("ids", expanding=True)), {"ids": list(wom_ids), "n": limit, "o": offset}).fetchall()
        return [_name_change_json(r[:4], wom_ids[int(r[4])]) for r in rows]

    return await _served("wom.group.name_changes", 2, build, "Group not found.")


@wom_bp.route("/groups/<int:group_id>/activity", methods=["GET"])
async def group_activity(group_id: int):
    limit, offset, error = _paging()
    if error is not None:
        return error
    key = g.api_key

    def build(session):
        from services import wom_format as fmt

        found = _member_ids(session, key, group_id)
        if found is None:
            return None
        rows = session.execute(text(
            "SELECT player_id, type, role, created_at FROM group_activity WHERE group_id = :g "
            "ORDER BY created_at DESC, id DESC LIMIT :n OFFSET :o"
        ).bindparams(g=int(found[0][0]), n=limit, o=offset)).fetchall()
        players = _players_by_ids(session, [int(r[0]) for r in rows])
        out = []
        for player_id, kind, role, created in rows:
            entry = players.get(int(player_id))
            if entry is None:
                continue                    # hidden, or no longer a player we can name
            out.append({"groupId": group_id, "playerId": entry[0]["wom_id"], "type": kind, "role": role,
                        "createdAt": fmt.iso(created), "player": _player_json(entry)})
        return out

    return await _served("wom.group.activity", 2, build, "Group not found.")


@wom_bp.route("/groups/<int:group_id>/csv", methods=["GET"])
async def group_csv(group_id: int):
    key = g.api_key

    def build(session):
        from utils import clan_ranks

        found = _member_ids(session, key, group_id)
        if found is None:
            return None
        out = io.StringIO()
        writer = csv.writer(out)
        writer.writerow(["Player", "Role", "Experience", "Last progressed", "Last updated", "Joined at (Client Sync)"])
        for row, reading, score in _scored_players(session, found[1]):
            try:
                role = clan_ranks.rank_for_player(group_id, row["player_name"]) or "member"
            except Exception:
                role = "member"
            when = reading["taken_at"].strftime("%m/%d/%Y %H:%M:%S") if reading else ""
            writer.writerow([row["player_name"], role, score["exp"] if score else 0, when, when, ""])
        return {"csv": out.getvalue()}

    response = await _served("wom.group.csv", 5, build, "Group not found.")
    if response.status_code == 200:
        body = json.loads(await response.get_data(as_text=True))
        response.set_data(body["csv"])
        response.headers["Content-Type"] = "text/csv; charset=utf-8"
    return response


# --------------------------------------------------------------------------- #
# Leaderboards
# --------------------------------------------------------------------------- #

def _ranked(session, key, candidates: List[tuple], player_type, build, limit: int, offset: int = 0) -> List[tuple]:
    """``[(entry, value)]``: the best of ``candidates`` (``(player_id,
    value)``, best first) that this key may read and that pass the filters."""
    readable = _readable_ids(session, key)
    allowed = [(pid, value) for pid, value in candidates if readable is None or pid in readable]
    out = []
    for start in range(0, len(allowed), 200):
        chunk = allowed[start:start + 200]
        players = _players_by_ids(session, [pid for pid, _value in chunk])
        for pid, value in chunk:
            entry = players.get(pid)
            if entry is not None and _passes(_player_json(entry), player_type, build):
                out.append((entry, value))
        if len(out) >= offset + limit:
            break
    return out[offset:offset + limit]


@wom_bp.route("/records/leaderboard", methods=["GET"])
async def records_leaderboard():
    period, error = _period_param()
    if error is not None:
        return error
    metric, _kind, error = _metric_param()
    if error is not None:
        return error
    player_type, build = _type_filters()
    key = g.api_key

    def builder(session):
        if period == "five_min":
            return []
        rows = session.execute(text(
            "SELECT player_id, value, updated_at FROM player_records WHERE period = :period AND metric = :metric "
            "ORDER BY value DESC LIMIT 2000").bindparams(period=period, metric=metric)).fetchall()
        when = {int(r[0]): r[2] for r in rows}
        ranked = _ranked(session, key, [(int(r[0]), r[1]) for r in rows], player_type, build, LEADERBOARD_SIZE)
        out = []
        for entry, value in ranked:
            item = _record_json(entry[0]["wom_id"], period, metric, value, when[entry[0]["player_id"]])
            item["player"] = _player_json(entry)
            out.append(item)
        return out

    return await _served("wom.records.leaderboard", 5, builder, "Not found.")


@wom_bp.route("/deltas/leaderboard", methods=["GET"])
async def deltas_leaderboard():
    period, error = _period_param()
    if error is not None:
        return error
    metric, _kind, error = _metric_param()
    if error is not None:
        return error
    player_type, build = _type_filters()
    key = g.api_key

    def builder(session):
        from services import stat_derivations as derive, wom_format as fmt
        from utils.redis import RedisClient

        if period == "five_min":
            return []
        conn = RedisClient().client
        top = conn.zrevrange(derive.delta_zset(period, metric), 0, 1999, withscores=True)
        candidates = [(int(member), score) for member, score in top if score > 0]
        seen = {int(member): stamp for member, stamp in conn.zrange(derive.delta_seen(period), 0, -1, withscores=True)} \
            if candidates else {}
        out = []
        for entry, value in _ranked(session, key, candidates, player_type, build, LEADERBOARD_SIZE):
            derived = seen.get(entry[0]["player_id"])
            end = datetime.utcfromtimestamp(derived) if derived else datetime.utcnow()
            start = datetime.utcfromtimestamp(end.timestamp() - derive.PERIOD_SECONDS[period])
            out.append({"playerId": entry[0]["wom_id"],
                        "gained": int(value) if metric not in ("ehp", "ehb") else value,
                        "startDate": fmt.iso(start), "endDate": fmt.iso(end), "player": _player_json(entry)})
        return out

    return await _served("wom.deltas.leaderboard", 5, builder, "Not found.")


@wom_bp.route("/efficiency/leaderboard", methods=["GET"])
async def efficiency_leaderboard():
    from services.stat_derivations import EFFICIENCY_ZSETS

    metric = (request.args.get("metric") or "").replace(" ", "+")
    if metric not in EFFICIENCY_ZSETS:
        return _message("Invalid enum value for 'metric'. Expected ehp | ehb | ehp+ehb", 400)
    limit, offset, error = _paging()
    if error is not None:
        return error
    player_type, build = _type_filters()
    key = g.api_key

    def builder(session):
        from utils.redis import RedisClient

        top = RedisClient().client.zrevrange(EFFICIENCY_ZSETS[metric], 0, max(2000, offset + limit * 20) - 1,
                                             withscores=True)
        ranked = _ranked(session, key, [(int(member), score) for member, score in top],
                         player_type, build, limit, offset)
        return [_player_json(entry) for entry, _value in ranked]

    return await _served("wom.efficiency.leaderboard", 5, builder, "Not found.")


@wom_bp.route("/names", methods=["GET"])
async def name_changes():
    username = (request.args.get("username") or "").strip()
    limit, offset, error = _paging()
    if error is not None:
        return error
    key = g.api_key

    def build(session):
        readable = _readable_ids(session, key)
        rows = session.execute(text(
            "SELECT c.id, c.old_name, c.new_name, c.created_at, c.player_id, p.wom_id FROM player_name_changes c "
            "JOIN players p ON p.player_id = c.player_id "
            "WHERE p.wom_id IS NOT NULL AND (c.old_name LIKE :name OR c.new_name LIKE :name) "
            "ORDER BY c.created_at DESC LIMIT 1000").bindparams(name=username.replace("%", "") + "%")).fetchall()
        allowed = [r for r in rows if readable is None or int(r[4]) in readable]
        visible = set(scope.visible_player_ids(session, [int(r[4]) for r in allowed]))
        allowed = [r for r in allowed if int(r[4]) in visible]
        return [_name_change_json(r[:4], int(r[5])) for r in allowed[offset:offset + limit]]

    return await _served("wom.names", 2, build, "Not found.")
