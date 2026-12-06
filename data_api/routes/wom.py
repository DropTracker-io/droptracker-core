"""``/wom/v2/...`` — our stat history in Wise Old Man's API shape.

A clan's existing WOM tooling can point its base URL here and keep working:
the paths, query parameters and JSON are WOM's (docs.wiseoldman.net), the
numbers are ours (``player_stat_snapshots``: the official hiscores for every
tracked player, the plugin live for those who run it).

Owner's decisions (2026-12-05): player ids are WOM's; the competitions
endpoints are not offered (we have our own events); nothing here writes.

What differs from WOM, by design or necessity:
* Only players and clans we track exist here. Anyone else is 404, never
  relayed to WOM.
* Any key reads any tracked player or clan, hidden or not (owner, 2026-12-06).
  Unlike the rest of this service, nothing here is DropTracker's own data: it
  is the official hiscores, which anyone can read and which Wise Old Man
  serves for the same players. "Hidden" hides a player's drops and profile on
  DropTracker; it was never able to hide their hiscores. A key is still
  required, for limits and metering.
* Group ids are WOM group ids (a clan with no linked WOM group has none).
* ``ehp``/``ehb`` ranks, country and patron are WOM's own data: -1, null,
  false. History starts at our first reading of the player.

Errors use WOM's body, ``{"message": "..."}``.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Optional

from quart import Blueprint, g, request
from sqlalchemy import text

from data_api import scope
from data_api.serving import _json, serve_fixed

wom_bp = Blueprint("wom", __name__)

MAX_LIMIT = 50
DEFAULT_LIMIT = 20


# --------------------------------------------------------------------------- #
# Small pieces
# --------------------------------------------------------------------------- #

def _message(text_: str, status: int):
    return _json({"message": text_}, status)


async def _served(endpoint: str, cost: int, build, missing: str, source: str = "droptracker"):
    """`serve_fixed`, with its error bodies turned into WOM's ``message``.
    ``source`` names where the numbers came from (``wiseoldman`` only for
    the narrow fallback, services/wom_fallback.py)."""
    response = await serve_fixed(endpoint, cost, build, cache_seconds=30)
    if response.status_code >= 400:
        try:
            body = json.loads(await response.get_data(as_text=True))
        except (TypeError, ValueError):
            body = {}
        detail = missing if response.status_code == 404 else (body.get("detail") or body.get("error") or "Error.")
        response.set_data(json.dumps({"message": detail}))
    for ours, theirs in (("X-RateLimit-Limit", "RateLimit-Limit"),
                         ("X-RateLimit-Remaining", "RateLimit-Remaining")):
        if ours in response.headers:
            response.headers[theirs] = response.headers[ours]
    if "X-RateLimit-Reset" in response.headers:
        # Ours is a clock time; WOM's is the number of seconds left.
        try:
            left = int(response.headers["X-RateLimit-Reset"]) - int(datetime.utcnow().timestamp())
            response.headers["RateLimit-Reset"] = str(max(0, left))
        except ValueError:
            pass
    response.headers["X-Data-Source"] = source
    return response


def _parse_date(raw: Optional[str]) -> Optional[datetime]:
    if not raw:
        return None
    value = raw.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = (parsed - parsed.utcoffset()).replace(tzinfo=None)
    return parsed


def _window(required: bool = True):
    """``(start, end, error)`` from ``period`` or ``startDate``+``endDate``,
    as WOM takes them."""
    from services import wom_format as fmt

    period = request.args.get("period")
    start_raw, end_raw = request.args.get("startDate"), request.args.get("endDate")
    now = datetime.utcnow().replace(microsecond=0)
    if period:
        seconds = fmt.PERIODS.get(period)
        if seconds is None:
            return None, None, _message(
                f"Invalid enum value for 'period'. Expected {' | '.join(fmt.PERIODS)}", 400)
        return now - timedelta(seconds=seconds), now, None
    if start_raw or end_raw:
        start, end = _parse_date(start_raw), _parse_date(end_raw)
        if start is None or end is None:
            return None, None, _message("Invalid date range. Both 'startDate' and 'endDate' must be valid dates.", 400)
        if start >= end:
            return None, None, _message("Invalid date range. 'startDate' must be before 'endDate'.", 400)
        return start, end, None
    if required:
        return None, None, _message("Invalid period and start/end dates.", 400)
    return None, None, None


def _paging():
    try:
        limit = int(request.args.get("limit", DEFAULT_LIMIT))
        offset = int(request.args.get("offset", 0))
    except ValueError:
        return None, None, _message("Parameters 'limit' and 'offset' must be integers.", 400)
    if limit < 1 or offset < 0:
        return None, None, _message("Parameter 'limit' must be > 0 and 'offset' must be >= 0.", 400)
    if limit > MAX_LIMIT:
        return None, None, _message(f"The maximum results limit is {MAX_LIMIT}", 400)
    return limit, offset, None


_PLAYER_COLUMNS = "player_id, wom_id, player_name, account_type, date_added"


def _player_row(row) -> dict:
    return {"player_id": int(row[0]), "wom_id": int(row[1]) if row[1] is not None else None,
            "player_name": row[2], "account_type": row[3], "date_added": row[4]}


def _find_player(session, key: dict, *, username: Optional[str] = None,
                 wom_id: Optional[int] = None) -> Optional[dict]:
    """A tracked player, or None. Every key may read every tracked player
    here (see the module docstring); ``key`` is kept for the call sites."""
    from utils.rsn import normalize_player_display_equivalence

    row = None
    if wom_id is not None:
        row = session.execute(text(
            f"SELECT {_PLAYER_COLUMNS} FROM players WHERE wom_id = :w LIMIT 1").bindparams(w=wom_id)).first()
    elif username:
        name = username.strip()
        row = session.execute(text(
            f"SELECT {_PLAYER_COLUMNS} FROM players WHERE player_name = :n ORDER BY player_id LIMIT 1"
        ).bindparams(n=name)).first()
        folded = normalize_player_display_equivalence(name)
        if row is None and folded:
            row = session.execute(text(
                f"SELECT {_PLAYER_COLUMNS} FROM players WHERE player_name_norm = :f ORDER BY player_id LIMIT 1"
            ).bindparams(f=folded)).first()
    if row is None:
        return None
    return _player_row(row) if row[1] is not None else None


def _group_members(session, key: dict, wom_group_id: int):
    """``(group_row, [player rows])`` for a WOM group id, or None. Every key
    may read every clan, and every member is listed, as on Wise Old Man."""
    row = session.execute(text(
        "SELECT group_id, group_name, wom_id, date_added, date_updated, description "
        "FROM `groups` WHERE wom_id = :w ORDER BY group_id LIMIT 1").bindparams(w=wom_group_id)).first()
    if row is None or int(row[0]) == scope.GLOBAL_GROUP_ID:
        return None
    members = session.execute(text(f"""
        SELECT p.player_id, p.wom_id, p.player_name, p.account_type, p.date_added
        FROM user_group_association a
        JOIN players p ON p.player_id = a.player_id
        WHERE a.group_id = :gid AND p.wom_id IS NOT NULL
        GROUP BY p.player_id, p.wom_id, p.player_name, p.account_type, p.date_added
        ORDER BY p.player_id
    """).bindparams(gid=int(row[0]))).fetchall()
    return row, [_player_row(member) for member in members]


#: Scores shared between this service's workers and across restarts.
SCORE_TTL_SECONDS = 7 * 86400


def _score_many(readings: list) -> list:
    """`wom_format.scored` for many readings, as cheaply as possible.

    Scoring one reading runs the EHP algorithm (about 5 ms); a 300-member
    clan cold was 2 to 5 seconds per request. A score depends only on the
    stats, the account type and the rate tables, so it is kept three ways:
    in this process, in Redis for the other worker and the next restart, and
    worked out only when neither has it. Redis being away costs time, never
    an answer.
    """
    import hashlib
    import os

    from services import wom_format as fmt
    from utils import efficiency

    keys = [fmt.score_key(reading, efficiency) for reading in readings]
    results = [fmt.cached_score(key[0]) for key in keys]
    missing = [i for i, result in enumerate(results) if result is None]
    if not missing:
        return results

    conn, names = None, {}
    try:
        from utils.redis import RedisClient

        conn = RedisClient().client
        version = int(os.path.getmtime(efficiency.RATES_PATH))
        for i in missing:
            digest = hashlib.sha1(repr((version,) + keys[i][0][1:]).encode()).hexdigest()
            names[i] = f"wom:score:{digest}"
        for i, raw in zip(missing, conn.mget([names[i] for i in missing])):
            if raw:
                results[i] = fmt.remember_score(keys[i][0], json.loads(raw))
    except Exception:
        conn = None

    fresh = {}
    for i in missing:
        if results[i] is None:
            key, bosses, skills, kills = keys[i]
            results[i] = fmt.remember_score(key, fmt._score(readings[i], efficiency, bosses, skills, kills))
            fresh[i] = results[i]
    if conn is not None and fresh:
        try:
            pipe = conn.pipeline()
            for i, result in fresh.items():
                pipe.set(names[i], json.dumps(result), ex=SCORE_TTL_SECONDS)
            pipe.execute()
        except Exception:
            pass
    return results


def _scored_players(session, players):
    """``[(row, reading, score)]`` for many players at once."""
    from utils import stat_snapshots as store

    readings = store.readings_now(session, [p["player_id"] for p in players])
    have = [(row, readings[row["player_id"]]) for row in players if readings.get(row["player_id"])]
    scores = _score_many([reading for _row, reading in have])
    by_player = {row["player_id"]: (reading, score) for (row, reading), score in zip(have, scores)}
    return [(row,) + by_player.get(row["player_id"], (None, None)) for row in players]




# --------------------------------------------------------------------------- #
# Players
# --------------------------------------------------------------------------- #

def _details(session, key, **who):
    from services import wom_format as fmt
    from utils import efficiency, stat_snapshots as store

    row = _find_player(session, key, **who)
    if row is None:
        return None
    reading = store.reading_at(session, row["player_id"], datetime.utcnow())
    return fmt.player_details(row, reading, fmt.scored(reading, efficiency) if reading else None)


async def _details_or_fallback(key, **who):
    """A tracked player's details: ours, or Wise Old Man's own where we have
    never managed a reading of them (not on the hiscores under the name we
    hold, usually). ``(body, source)``."""
    import asyncio

    from data_api.core import SessionLocal

    def load():
        session = SessionLocal()
        try:
            return _details(session, key, **who)
        finally:
            session.close()

    body = await asyncio.to_thread(load)
    if body is not None and body.get("latestSnapshot") is None:
        from services import wom_fallback

        theirs = await wom_fallback.player("details", body["username"])
        if isinstance(theirs, dict) and theirs.get("id") == body["id"]:
            return theirs, "wiseoldman"
    return body, "droptracker"


@wom_bp.route("/players/<username>", methods=["GET"])
async def player_details(username: str):
    body, source = await _details_or_fallback(g.api_key, username=username)
    return await _served("wom.player", 1, lambda _session: body, "Player not found.", source)


#: One player may be re-read this often, and one key may ask this many
#: times a minute. Each is a request to the official hiscores.
UPDATE_COOLDOWN_SECONDS = 60
UPDATES_PER_KEY_PER_MINUTE = 30


@wom_bp.route("/players/<username>", methods=["POST"])
async def update_player(username: str):
    """WOM's "update player": read them from the official hiscores now and
    answer with their details. Only for a player we already track."""
    import asyncio
    import time

    from data_api.core import SessionLocal

    key = g.api_key

    def find():
        session = SessionLocal()
        try:
            return _find_player(session, key, username=username)
        finally:
            session.close()

    row = await asyncio.to_thread(find)
    if row is None:
        return _message("Player not found. Only players DropTracker already tracks can be updated here.", 404)
    try:
        from utils.redis import RedisClient

        conn = RedisClient().client
        minute = f"wom:updates:{key['key_id']}:{int(time.time() // 60)}"
        if int(conn.incr(minute)) > UPDATES_PER_KEY_PER_MINUTE:
            conn.expire(minute, 120)
            return _message("Too many player updates from this key. Try again in a minute.", 429)
        conn.expire(minute, 120)
        if not conn.set(f"wom:update:{row['player_id']}", "1", nx=True, ex=UPDATE_COOLDOWN_SECONDS):
            return _message(f"Error: {row['player_name']} has been updated recently.", 429)
    except Exception:
        conn = None
    outcome = "error"
    try:
        from services import hiscores_poller

        outcome = await hiscores_poller.refresh_now(row["player_id"], row["player_name"], row["account_type"])
    except Exception:
        outcome = "error"
    if outcome in ("error", "blocked"):
        return _message("Failed to load hiscores: the OSRS hiscores did not answer. Try again shortly.", 500)
    if outcome == "not_found":
        return _message(f"Failed to load hiscores for {row['player_name']}.", 400)
    body, source = await _details_or_fallback(key, username=username)
    return await _served("wom.player.update", 5, lambda _session: body, "Player not found.", source)


@wom_bp.route("/players/id/<int:wom_id>", methods=["GET"])
async def player_details_by_id(wom_id: int):
    body, source = await _details_or_fallback(g.api_key, wom_id=wom_id)
    return await _served("wom.player", 1, lambda _session: body, "Player not found.", source)


@wom_bp.route("/players/<username>/gained", methods=["GET"])
async def player_gained(username: str):
    start, end, error = _window()
    if error is not None:
        return error
    key = g.api_key

    def build(session):
        from services import wom_format as fmt
        from utils import efficiency, stat_snapshots as store

        row = _find_player(session, key, username=username)
        if row is None:
            return None
        readings = store.readings_between(session, row["player_id"], start, end)
        first = readings[0] if readings else None
        last = readings[-1] if readings else None
        return fmt.gains(start, end, first, last, efficiency)

    return await _served("wom.player.gained", 2, build, "Player not found.")


@wom_bp.route("/players/<username>/snapshots", methods=["GET"])
async def player_snapshots(username: str):
    start, end, error = _window()
    if error is not None:
        return error
    limit, offset, error = _paging()
    if error is not None:
        return error
    key = g.api_key

    def build(session):
        from services import wom_format as fmt
        from utils import efficiency, stat_snapshots as store

        row = _find_player(session, key, username=username)
        if row is None:
            return None
        readings = store.readings_between(session, row["player_id"], start, end)
        page = list(reversed(readings))[offset:offset + limit]      # newest first, as WOM
        return [fmt.snapshot(row["wom_id"], r, fmt.scored(r, efficiency)) for r in page]

    return await _served("wom.player.snapshots", 3, build, "Player not found.")


@wom_bp.route("/players/<username>/snapshots/timeline", methods=["GET"])
async def player_timeline(username: str):
    from services import wom_format as fmt
    from utils import efficiency

    metric = request.args.get("metric") or ""
    kind = fmt.metric_kind(metric, efficiency.tables()["bosses"])
    if kind is None:
        return _message("Invalid enum value for 'metric'.", 400)
    start, end, error = _window()
    if error is not None:
        return error
    key = g.api_key

    def build(session):
        from utils import stat_snapshots as store

        row = _find_player(session, key, username=username)
        if row is None:
            return None
        points = []
        for reading in reversed(store.readings_between(session, row["player_id"], start, end)):
            data = fmt.snapshot(row["wom_id"], reading, fmt.scored(reading, efficiency))["data"]
            item = fmt.metric_value(data, metric, kind)
            value = fmt.flat_value(data, metric, kind)
            if points and points[-1]["value"] == value:
                continue            # WOM lists a point per snapshot; ours repeat far more often
            points.append({"value": value, "rank": item["rank"], "date": fmt.iso(reading["taken_at"])})
        return points

    return await _served("wom.player.timeline", 3, build, "Player not found.")


# --------------------------------------------------------------------------- #
# Groups
# --------------------------------------------------------------------------- #

@wom_bp.route("/groups/<int:group_id>", methods=["GET"])
async def group_details(group_id: int):
    key = g.api_key

    def build(session):
        from services import wom_format as fmt
        from utils import clan_ranks

        found = _group_members(session, key, group_id)
        if found is None:
            return None
        group, players = found
        memberships = []
        for row, reading, score in _scored_players(session, players):
            role = None
            try:
                role = clan_ranks.rank_for_player(group_id, row["player_name"]) or None
            except Exception:
                role = None
            memberships.append({
                "playerId": row["wom_id"], "groupId": group_id, "role": role or "member",
                # We do not record when a member joined; the clan's own dates stand in.
                "createdAt": fmt.iso(group[3]), "updatedAt": fmt.iso(group[4]),
                "player": fmt.player(row, reading, score),
            })
        return {
            "id": group_id, "name": group[1], "clanChat": None, "description": group[5],
            "homeworld": None, "verified": False, "patron": False, "profileImage": None,
            "bannerImage": None, "score": 0, "createdAt": fmt.iso(group[3]), "updatedAt": fmt.iso(group[4]),
            "memberCount": len(memberships), "memberships": memberships, "socialLinks": None,
        }

    return await _served("wom.group", 5, build, "Group not found.")


@wom_bp.route("/groups/<int:group_id>/bulk-hiscores", methods=["GET"])
async def group_bulk_hiscores(group_id: int):
    key = g.api_key

    def build(session):
        from services import wom_format as fmt

        found = _group_members(session, key, group_id)
        if found is None:
            return None
        return [
            {"player": fmt.player(row, reading, score), "data": fmt.snapshot(row["wom_id"], reading, score)}
            for row, reading, score in _scored_players(session, found[1]) if reading is not None
        ]

    return await _served("wom.group.bulk_hiscores", 10, build, "Group not found.")


@wom_bp.route("/groups/<int:group_id>/hiscores", methods=["GET"])
async def group_hiscores(group_id: int):
    from services import wom_format as fmt
    from utils import efficiency

    metric = request.args.get("metric") or ""
    kind = fmt.metric_kind(metric, efficiency.tables()["bosses"])
    if kind is None:
        return _message("Invalid enum value for 'metric'.", 400)
    key = g.api_key

    def build(session):
        found = _group_members(session, key, group_id)
        if found is None:
            return None
        entries = []
        for row, reading, score in _scored_players(session, found[1]):
            if reading is None:
                continue
            data = fmt.snapshot(row["wom_id"], reading, score)["data"]
            entries.append((fmt.flat_value(data, metric, kind),
                            {"player": fmt.player(row, reading, score), "data": fmt.metric_value(data, metric, kind)}))
        entries.sort(key=lambda pair: pair[0], reverse=True)
        return [entry for _value, entry in entries]

    return await _served("wom.group.hiscores", 8, build, "Group not found.")


def _group_window(session, key, group_id, start, end):
    """``[(row, reading_now, score_now, first, last, last_score)]`` for the
    members with a reading inside the window: ``first`` is their reading at
    its start, ``last`` at its end. Nothing here scores ``first``."""
    from services import wom_format as fmt
    from utils import efficiency, stat_snapshots as store

    found = _group_members(session, key, group_id)
    if found is None:
        return None
    scored = _scored_players(session, found[1])
    recent = [row["player_id"] for row, reading, _score in scored
              if reading is not None and reading["taken_at"] >= start]
    firsts = store.first_readings_in_window(session, recent, start, end)
    ends_now = end >= datetime.utcnow() - timedelta(minutes=5)
    out = []
    for row, reading, score in scored:
        first = firsts.get(row["player_id"])
        if first is None:
            continue                # no reading inside the window: no gains to report
        last, last_score = reading, score
        if not ends_now:
            # A window that ended in the past: the member's reading as it
            # stood then, not today's.
            last = store.reading_at(session, row["player_id"], end)
            if last is None:
                continue
            last_score = None
        out.append([row, reading, score, first, last, last_score])
    unscored = [entry for entry in out if entry[5] is None]
    for entry, last_score in zip(unscored, _score_many([entry[4] for entry in unscored])):
        entry[5] = last_score
    return out


@wom_bp.route("/groups/<int:group_id>/gained", methods=["GET"])
async def group_gained(group_id: int):
    from services import wom_format as fmt
    from utils import efficiency

    metric = request.args.get("metric") or ""
    kind = fmt.metric_kind(metric, efficiency.tables()["bosses"])
    if kind is None:
        return _message("Invalid enum value for 'metric'.", 400)
    start, end, error = _window()
    if error is not None:
        return error
    key = g.api_key

    def build(session):
        rows = _group_window(session, key, group_id, start, end)
        if rows is None:
            return None
        if kind == "computed":
            # EHP and EHB only exist once a reading is scored.
            first_scores = _score_many([entry[3] for entry in rows])
        else:
            first_scores = [None] * len(rows)
        entries = []
        for (row, reading, score, first, last, last_score), first_score in zip(rows, first_scores):
            if kind == "computed":
                begin, finish = first_score[metric], last_score[metric]
            else:
                # A skill, boss or activity is in the reading as it stands:
                # no scoring needed, which is most of what this used to cost.
                begin, finish = fmt.raw_value(first, metric, kind), fmt.raw_value(last, metric, kind)
            entries.append({"player": fmt.player(row, reading, score),
                            "startDate": fmt.iso(first["taken_at"]), "endDate": fmt.iso(last["taken_at"]),
                            "data": {"gained": fmt.gained_between(begin, finish), "start": begin, "end": finish}})
        entries.sort(key=lambda entry: entry["data"]["gained"], reverse=True)
        return entries

    return await _served("wom.group.gained", 15, build, "Group not found.")


@wom_bp.route("/groups/<int:group_id>/bulk-gained", methods=["GET"])
async def group_bulk_gained(group_id: int):
    from services import wom_format as fmt
    from utils import efficiency

    start, end, error = _window()
    if error is not None:
        return error
    key = g.api_key

    def build(session):
        rows = _group_window(session, key, group_id, start, end)
        if rows is None:
            return None
        bosses = list(efficiency.tables()["bosses"])
        first_scores = _score_many([entry[3] for entry in rows])
        return [
            {"player": fmt.player(row, reading, score), "startDate": fmt.iso(first["taken_at"]),
             "endDate": fmt.iso(last["taken_at"]),
             "data": fmt.bulk_gained_metrics(fmt.snapshot(row["wom_id"], first, first_score)["data"],
                                             fmt.snapshot(row["wom_id"], last, last_score)["data"], bosses)}
            for (row, reading, score, first, last, last_score), first_score in zip(rows, first_scores)
        ]

    return await _served("wom.group.bulk_gained", 20, build, "Group not found.")


# --------------------------------------------------------------------------- #
# Efficiency
# --------------------------------------------------------------------------- #

@wom_bp.route("/efficiency/rates", methods=["GET"])
async def efficiency_rates():
    from utils import efficiency

    kind, metric = request.args.get("type") or "", request.args.get("metric") or ""
    doc = efficiency.tables()
    if metric not in ("ehp", "ehb"):
        return _message("Invalid enum value for 'metric'. Expected ehp | ehb", 400)
    if kind not in doc["ehp"]:
        return _message("Invalid enum value for 'type'.", 400)
    body = doc["ehp"][kind] if metric == "ehp" else (doc["ehb"].get(kind) or [])
    return await _served("wom.efficiency.rates", 1, lambda _session: body, "Not found.")
