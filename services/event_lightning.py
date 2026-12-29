"""Lightning rounds: timed bonuses inside an event (web194a, suggestion #306).

An organiser plans a round (or starts one on the spot). While it runs,
submissions that match its scope count extra, in up to three ways:

* ``credit_multiplier``: kills, items and XP count that many times. The extra
  goes into the ledger row's own ``quantity``, so progress, shares and revokes
  need no special case.
* ``points_multiplier``: points earned are worth that many times as much.
  Conquest has no task points, so there it multiplies troops; a board game
  multiplies its coins too; a Loot Rush multiplies the loot's value.
* ``first_points``: a flat bonus for the first team to finish a task in the
  round (kinds without finishing: the first to score in it). In an individual
  SOTW/BOTW it is the first player.

What a round added to a ledger row is one ``EventLightningAward`` row. It is
written together with the ledger row, so a submission that waits for
confirmation still gets its bonus when it is approved later, and a revoke
takes back exactly what was given. Rounds that overlap don't stack: the
biggest multiplier applies.

Whether a submission is in a round is judged on its own time, like the event
window. Gains picked up from Wise Old Man are never in a round: they can cover
hours before it.

SECRECY: a round that has not started is for organisers only. Every reader
goes through :func:`visible_rounds` or an admin gate, and the live frames and
messages only ever name rounds that have started.

Imports only stdlib + utils at module level (models are lazy), so the unit
tests load it straight from the file.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Iterable, Optional

from utils.i18n import tr
from utils.npc_names import npc_match_key

MAX_ROUNDS = 100
MAX_MULTIPLIER = 10
MAX_FIRST_POINTS = 1_000_000
MAX_SCOPE = 200
MIN_LENGTH = timedelta(minutes=5)
TARGET_TYPES = ("npc", "item", "skill")
#: ``submission_guid`` of the SOTW/BOTW ledger row that carries a round's points.
BONUS_GUID_PREFIX = "lightning:"
NOTIFICATION_TYPE = "event_lightning"

_ALL = ("credit_multiplier", "points_multiplier", "first_points")


def ranking_mode_of(config) -> Optional[str]:
    """"points" or "gained" from a SOTW/BOTW race config (dict or stored JSON)."""
    if isinstance(config, str):
        try:
            config = json.loads(config)
        except ValueError:
            return None
    ranking = config.get("ranking") if isinstance(config, dict) else None
    return ranking.get("mode") if isinstance(ranking, dict) else None


def effects_for(kind: Optional[str], ranking_mode: Optional[str] = None) -> tuple:
    """Which of the three bonuses an event kind can use. A SOTW/BOTW ranked by
    gains has no points to add to; a Luck Ladder ranks real loot values (least
    GP can win), so no bonus applies to it."""
    if kind == "luck_ladder":
        return ()
    if kind == "loot_rush":
        return ("points_multiplier",)
    if kind in ("sotw", "botw") and ranking_mode != "points":
        return ("credit_multiplier",)
    return _ALL


# --------------------------------------------------------------------------- #
# Validation
# --------------------------------------------------------------------------- #
class LightningError(ValueError):
    """A plain sentence for the organiser."""


def _text(value, limit: int, label: str) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise LightningError(f"{label} must be text.")
    value = value.strip()
    if len(value) > limit:
        raise LightningError(f"{label} can be at most {limit} characters.")
    return value


def _whole(value, low: int, high: int, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise LightningError(f"{label} must be a whole number from {low:,} to {high:,}.")
    return value


def clean_scope(raw, task_ids: Iterable[int]) -> dict:
    raw = raw or {}
    if not isinstance(raw, dict):
        raise LightningError("The scope is not valid.")
    ids, targets = raw.get("task_ids") or [], raw.get("targets") or []
    if (not isinstance(ids, list) or not isinstance(targets, list)
            or len(ids) > MAX_SCOPE or len(targets) > MAX_SCOPE):
        raise LightningError(f"Choose at most {MAX_SCOPE} tasks and {MAX_SCOPE} bosses or items.")
    known, clean_ids = set(task_ids), []
    for tid in ids:
        if isinstance(tid, bool) or not isinstance(tid, int) or tid not in known:
            raise LightningError("One of the chosen tasks isn't part of this event.")
        if tid not in clean_ids:
            clean_ids.append(tid)
    clean_targets = []
    for t in targets:
        if not isinstance(t, dict) or t.get("type") not in TARGET_TYPES:
            raise LightningError("Choose bosses, items or skills from the list.")
        name = _text(t.get("name"), 100, "A name")
        ident = t.get("id")
        if not name or isinstance(ident, bool) or not (ident is None or isinstance(ident, int)):
            raise LightningError("Choose bosses, items or skills from the list.")
        entry = {"type": t["type"], "id": ident, "name": name}
        if entry not in clean_targets:
            clean_targets.append(entry)
    return {"task_ids": clean_ids, "targets": clean_targets}


def clean_round(body: dict, *, kind: str, task_ids: Iterable[int],
                ranking_mode: Optional[str] = None) -> dict:
    """The round's fields apart from its dates, validated as a whole."""
    title = _text(body.get("title"), 100, "The title")
    if not title:
        raise LightningError("Give the round a title. Players see it when it starts.")
    out = {
        "title": title,
        "description": _text(body.get("description"), 500, "The description"),
        "credit_multiplier": _whole(body.get("credit_multiplier", 1), 1, MAX_MULTIPLIER,
                                    "The kill and item multiplier"),
        "points_multiplier": _whole(body.get("points_multiplier", 1), 1, MAX_MULTIPLIER,
                                    "The points multiplier"),
        "first_points": _whole(body.get("first_points", 0), 0, MAX_FIRST_POINTS,
                               "The first-team bonus"),
        "scope": clean_scope(body.get("scope"), task_ids),
    }
    allowed = effects_for(kind, ranking_mode)
    for key, off in (("credit_multiplier", 1), ("points_multiplier", 1), ("first_points", 0)):
        if key not in allowed and out[key] != off:
            raise LightningError("This kind of event can't use that bonus.")
    if out["credit_multiplier"] == 1 and out["points_multiplier"] == 1 and not out["first_points"]:
        raise LightningError("Choose at least one bonus.")
    if kind == "loot_rush" and any(t["id"] is None or t["type"] == "skill"
                                   for t in out["scope"]["targets"]):
        raise LightningError("Choose bosses or items from the list.")
    return out


def check_dates(starts_at: datetime, ends_at: datetime, *, event_start, event_end) -> None:
    if ends_at - starts_at < MIN_LENGTH:
        raise LightningError("A round must run for at least 5 minutes.")
    if ((event_start is not None and starts_at < event_start)
            or (event_end is not None and ends_at > event_end)):
        raise LightningError("The round must fit inside the event's dates.")


# --------------------------------------------------------------------------- #
# Matching
# --------------------------------------------------------------------------- #
def scope_of(row) -> dict:
    try:
        scope = json.loads(row.scope) if row.scope else {}
    except (TypeError, ValueError):
        scope = {}
    return {"task_ids": list(scope.get("task_ids") or []),
            "targets": list(scope.get("targets") or [])}


def snapshot(row) -> dict:
    """The plain dict the matcher keeps for a round."""
    scope = scope_of(row)
    return {
        "id": row.id, "starts_at": row.starts_at, "ends_at": row.ends_at,
        "credit": max(int(row.credit_multiplier or 1), 1),
        "points": max(int(row.points_multiplier or 1), 1),
        "first": max(int(row.first_points or 0), 0),
        "task_ids": frozenset(scope["task_ids"]),
        "names": frozenset(npc_match_key(t.get("name")) for t in scope["targets"]),
        "refs": frozenset((t.get("type"), t.get("id")) for t in scope["targets"]),
    }


def load_snapshots(session, event_ids) -> dict:
    """``{event_id: [snapshot, ...]}`` for the matcher."""
    from db.models import EventLightningRound

    out: dict = {}
    for row in (session.query(EventLightningRound)
                .filter(EventLightningRound.event_id.in_(list(event_ids)))
                .order_by(EventLightningRound.starts_at).all()):
        out.setdefault(row.event_id, []).append(snapshot(row))
    return out


def matching(rounds, task_id: int, envelope: dict, names: Iterable) -> list:
    """The rounds one matched submission falls in. ``names`` are the item/boss
    the task credited; the submission's own names count as well, so "Callisto"
    covers kills and drops there whatever the task calls them."""
    data = envelope.get("data") or {}
    if not rounds or data.get("source") == "wom":
        return []
    try:
        at = datetime.fromtimestamp(int(envelope.get("ts")))
    except (TypeError, ValueError, OSError, OverflowError):
        return []
    keys = {npc_match_key(n) for n in (
        *names, data.get("npc_name"), data.get("item_name"), data.get("pet_name"),
        data.get("skill")) if n}
    return [r for r in rounds
            if r["starts_at"] <= at < r["ends_at"]
            and (not r["task_ids"] or task_id in r["task_ids"])
            and (not r["names"] or r["names"] & keys)]


def loot_multiplier(rounds, at: datetime, npc_id, item_id) -> int:
    """Loot Rush: what one drop's value is multiplied by."""
    return max((r["points"] for r in rounds or ()
                if r["starts_at"] <= at < r["ends_at"]
                and (not r["refs"] or r["refs"] & {("npc", npc_id), ("item", item_id)})),
               default=1)


# --------------------------------------------------------------------------- #
# Scoring (called by the event engine, inside its transaction)
# --------------------------------------------------------------------------- #
def link(session, rounds, event: dict, task: dict, completion, extra_credit: int = 0) -> None:
    """Record that a fresh ledger row landed in ``rounds``."""
    from db.models import EventLightningAward

    best = max(rounds, key=lambda r: r["credit"])
    for r in rounds:
        session.add(EventLightningAward(
            round_id=r["id"], event_id=event["id"], task_id=task["id"],
            team_id=completion.team_id, player_id=completion.player_id,
            completion_id=completion.id,
            extra_credit=extra_credit if r is best else 0))
    session.flush()


def _links(session, completion_id) -> list:
    from db.models import EventLightningAward, EventLightningRound

    if completion_id is None:
        return []
    return (session.query(EventLightningAward, EventLightningRound)
            .join(EventLightningRound, EventLightningRound.id == EventLightningAward.round_id)
            .filter(EventLightningAward.completion_id == completion_id)
            .order_by(EventLightningAward.id).all())


def _num(value):
    value = round(float(value or 0), 2)
    return int(value) if value == int(value) else value


def award(session, event: dict, completion, base, *, laps: int = 0, troops: bool = False,
          player_name: Optional[str] = None) -> Optional[dict]:
    """What the rounds a ledger row landed in add to the ``base`` it just
    earned (points, or troops with ``troops``). Stores it and claims open
    first-team bonuses; the CALLER writes the score. Returns None outside a
    round, else ``{"extra", "first", "total", "multiplier", "title", "rows"}``."""
    linked = _links(session, getattr(completion, "id", None))
    if not linked:
        return None
    from db.models import EventLightningRound

    best_award, best = max(linked, key=lambda pair: int(pair[1].points_multiplier or 1))
    multiplier = max(int(best.points_multiplier or 1), 1)
    extra = _num(max(base, 0) * (multiplier - 1))
    if troops:
        best_award.troops = int(extra)
    else:
        best_award.points = extra
    best_award.laps = laps
    first = 0
    for row, rnd in linked:
        if not rnd.first_points:
            continue
        # Locked: two teams can finish in the same second.
        locked = (session.query(EventLightningRound)
                  .filter(EventLightningRound.id == rnd.id)
                  .populate_existing().with_for_update().first())
        if locked is None or locked.winner_completion_id not in (None, completion.id):
            continue
        locked.winner_completion_id = completion.id
        locked.winner_team_id = completion.team_id
        locked.winner_player_id = completion.player_id
        first += int(locked.first_points)
        if event.get("kind") != "board_game":  # paid in coins, not points
            row.first_points = int(locked.first_points)
        row.laps = laps
        _announce_winner(session, event, locked, completion, player_name)
    session.flush()
    return {"extra": extra, "first": first, "total": _num((0 if troops else extra) + first),
            "multiplier": multiplier, "title": best.title, "rows": [row for row, _ in linked]}


def note_line(result: Optional[dict]) -> Optional[str]:
    """``⚡ Double Callisto: 3x points, +50 for finishing first``."""
    if not result or not (result["extra"] or result["first"]):
        return None
    parts = []
    if result["extra"]:
        parts.append(f"{result['multiplier']}x points")
    if result["first"]:
        parts.append(f"+{result['first']:,} for being first")
    return f"⚡ {result['title']}: {', '.join(parts)}"


def _clear(session, row) -> dict:
    """Zero one award; returns what it was worth."""
    from db.models import EventCompletion, EventLightningRound

    was = {"points": _num(float(row.points or 0) + int(row.first_points or 0)),
           "troops": int(row.troops or 0)}
    rnd = (session.query(EventLightningRound).filter(EventLightningRound.id == row.round_id)
           .populate_existing().with_for_update().first())
    if rnd is not None and rnd.winner_completion_id == row.completion_id:
        # The bonus is open again, for whoever finishes next.
        rnd.winner_completion_id = rnd.winner_team_id = rnd.winner_player_id = None
    if row.bonus_completion_id is not None:
        bonus = session.get(EventCompletion, row.bonus_completion_id)
        if bonus is not None:
            bonus.status = "revoked"
    row.points, row.first_points, row.laps, row.troops = 0, 0, 0, 0
    return was


def void(session, completion) -> dict:
    """Take back everything the rounds gave for one ledger row."""
    from db.models import EventLightningAward

    out = {"points": 0, "troops": 0}
    if str(getattr(completion, "submission_guid", None) or "").startswith(BONUS_GUID_PREFIX):
        # The organiser revoked the bonus row itself; the kill stands.
        for row in session.query(EventLightningAward).filter(
                EventLightningAward.bonus_completion_id == completion.id).all():
            row.points, row.first_points = 0, 0
        session.flush()
        return out
    for row, _rnd in _links(session, getattr(completion, "id", None)):
        was = _clear(session, row)
        out["points"] = _num(out["points"] + was["points"])
        out["troops"] += was["troops"]
    session.flush()
    return out


def _live(session, event_id: int, task_id: int, team_id) -> list:
    from db.models import EventLightningAward

    return (session.query(EventLightningAward)
            .filter(EventLightningAward.event_id == event_id,
                    EventLightningAward.task_id == task_id,
                    EventLightningAward.team_id == team_id)
            .order_by(EventLightningAward.id.desc()).all())


def unwind(session, event: dict, task: dict, team_id, completion=None, lost: int = 0):
    """Points to take off a team after a (task, team) lost ``lost`` completions
    (a revoke, or a goal that was raised): the revoked row's own bonus first,
    then the newest ones, until every lost completion is covered."""
    points = 0
    if completion is not None:
        own = [row for row, _r in _links(session, getattr(completion, "id", None))]
        lost -= max((int(r.laps or 0) for r in own), default=0)
        points = void(session, completion)["points"]
    if lost > 0:
        by_row: dict = {}
        for row in _live(session, event["id"], task["id"], team_id):
            if row.laps:
                by_row.setdefault(row.completion_id, []).append(row)
        for rows in by_row.values():  # newest first
            if lost <= 0:
                break
            laps = max(int(r.laps) for r in rows)
            if laps > lost:
                # One submission finished several laps; only some are gone.
                for r in rows:
                    keep = _num(float(r.points or 0) * (laps - lost) / laps)
                    points += float(r.points or 0) - keep
                    r.points, r.laps = keep, laps - lost
                lost = 0
                break
            for r in rows:
                points += _clear(session, r)["points"]
            lost -= laps
    session.flush()
    return _num(points)


def reprice(session, event: dict, task: dict, team_id, points_each: int):
    """A live edit changed what the task pays: scale the multiplier part with
    it. Returns the score change."""
    from db.models import EventLightningRound

    delta = 0.0
    for row in _live(session, event["id"], task["id"], team_id):
        if not row.laps or not row.points:
            continue
        rnd = session.get(EventLightningRound, row.round_id)
        if rnd is None:
            continue
        due = points_each * int(row.laps) * (max(int(rnd.points_multiplier or 1), 1) - 1)
        delta += due - float(row.points)
        row.points = due
    session.flush()
    return _num(delta)


def task_points(session, event_id: int, task_id: int, team_id=None) -> dict:
    """``{team_id: points}`` the rounds currently pay on one task."""
    from sqlalchemy import func

    from db.models import EventLightningAward as A

    q = (session.query(A.team_id, func.sum(A.points + A.first_points))
         .filter(A.event_id == event_id, A.task_id == task_id))
    if team_id is not None:
        q = q.filter(A.team_id == team_id)
    return {tid: _num(total) for tid, total in q.group_by(A.team_id).all()
            if tid is not None and total}


def event_points(session, event_id: int) -> dict:
    """``{team_id: points}`` across the event (Conquest re-derives its scores
    from the map, so its standings add these)."""
    from sqlalchemy import func

    from db.models import EventLightningAward as A

    return {tid: _num(total) for tid, total in
            session.query(A.team_id, func.sum(A.points + A.first_points))
            .filter(A.event_id == event_id).group_by(A.team_id).all()
            if tid is not None and total}


def competition_row(session, event: dict, task: dict, completion, result: dict):
    """The SOTW/BOTW ledger row that carries a round's points. Its standings
    are a pure fold of the ledger, so the points must be in it."""
    from db.models import EventCompletion
    from services.competition import MANUAL_RULE_ID, MANUAL_RULE_TYPE, bonus_note

    row = next((r for r in result["rows"] if r.bonus_completion_id is not None), None)
    bonus = session.get(EventCompletion, row.bonus_completion_id) if row is not None else None
    if bonus is None:
        bonus = EventCompletion(
            event_id=event["id"], task_id=task["id"], team_id=completion.team_id,
            player_id=completion.player_id, source_type="lightning",
            submission_guid=f"{BONUS_GUID_PREFIX}{completion.id}")
        session.add(bonus)
    bonus.status = "auto"
    bonus.quantity = int(result["total"])
    bonus.note = (f"{bonus_note(MANUAL_RULE_TYPE, MANUAL_RULE_ID)} | "
                  f"{note_line(result)}")[:255]
    session.flush()
    for r in result["rows"]:
        r.bonus_completion_id = bonus.id
    session.flush()
    return bonus


# --------------------------------------------------------------------------- #
# Announcements
# --------------------------------------------------------------------------- #
def _engine():
    from services import event_engine

    return event_engine


def effect_lines(data: dict, loc: str = "en") -> list:
    """The bonus in words, one line each, for Discord and in-game text."""
    kind = data.get("event_kind")
    lines = []
    credit, points = int(data.get("credit") or 1), int(data.get("points_x") or 1)
    if credit > 1:
        lines.append(tr("XP counts x{n}", loc, n=credit) if kind == "sotw"
                     else tr("Kills count x{n}", loc, n=credit) if kind == "botw"
                     else tr("Kills and items count x{n}", loc, n=credit))
    if points > 1:
        lines.append(tr("Troops count x{n}", loc, n=points) if kind == "conquest"
                     else tr("Loot is worth x{n}", loc, n=points) if kind == "loot_rush"
                     else tr("Points and coins are worth x{n}", loc, n=points) if kind == "board_game"
                     else tr("Points are worth x{n}", loc, n=points))
    if data.get("first"):
        n = f"{int(data['first']):,}"
        if kind == "board_game":
            lines.append(tr("+{n} coins for the first team to finish a task", loc, n=n))
        elif kind in ("loot_sweep", "conquest", "sotw", "botw"):
            lines.append(tr("+{n} points for the first to score", loc, n=n))
        else:
            lines.append(tr("+{n} points for the first team to finish a task", loc, n=n))
    return lines


def compose(data: dict, loc: str = "en") -> dict:
    """``{"title", "headline", "detail"}`` for an ``event_lightning`` message."""
    name = data.get("title") or ""
    if data.get("variant") == "won":
        who = data.get("team_name") or data.get("player_name") or tr("Someone", loc)
        n = f"{int(data.get('first') or 0):,}"
        text = (tr("**{who}** was first and gets +{n} coins", loc, who=who, n=n)
                if data.get("event_kind") == "board_game"
                else tr("**{who}** was first and gets +{n} points", loc, who=who, n=n))
        return {"title": tr("Lightning round bonus claimed", loc),
                "headline": f"⚡ {name}", "detail": text}
    detail = [f"**{line}**" for line in effect_lines(data, loc)]
    if data.get("description"):
        detail.insert(0, data["description"])
    if data.get("scope_line"):
        detail.append(tr("Counts for: {what}", loc, what=data["scope_line"]))
    if data.get("ends_ts"):
        detail.append(tr("Ends {when}", loc, when=f"<t:{int(data['ends_ts'])}:R>"))
    return {"title": tr("Lightning round", loc), "headline": f"⚡ {name}",
            "detail": "\n".join(detail)}


def _scope_line(session, event: dict, rnd) -> Optional[str]:
    """What the round covers, for players. Task names stay out while the
    organisers keep the task list hidden."""
    from db.models import EventTask

    scope = scope_of(rnd)
    names = [t.get("name") for t in scope["targets"] if t.get("name")]
    if scope["task_ids"] and (event.get("tasks_visibility") or "public") == "public":
        names += [label for (label,) in session.query(EventTask.label)
                  .filter(EventTask.id.in_(scope["task_ids"])).order_by(EventTask.id).all() if label]
    if not names:
        return None
    more = len(names) - 8
    return ", ".join(names[:8]) + (f" +{more}" if more > 0 else "")


def _payload(rnd, event: dict, variant: str) -> dict:
    return {"variant": variant, "round_id": rnd.id, "title": rnd.title,
            "event_kind": event.get("kind"), "credit": int(rnd.credit_multiplier or 1),
            "points_x": int(rnd.points_multiplier or 1), "first": int(rnd.first_points or 0),
            "ends_ts": int(rnd.ends_at.timestamp())}


def _announce_winner(session, event: dict, rnd, completion, player_name) -> None:
    from db.models import EventTeam

    engine = _engine()
    data = _payload(rnd, event, "won")
    individual = event.get("kind") in ("sotw", "botw") and (
        session.query(EventTeam.id).filter(EventTeam.event_id == event["id"]).count() <= 1)
    if not individual:
        team = session.query(EventTeam.name).filter(EventTeam.id == completion.team_id).first()
        data["team_name"] = team[0] if team else None
        data["team_id"] = completion.team_id
    data["player_id"], data["player_name"] = completion.player_id, player_name
    engine._enqueue_notification(session, NOTIFICATION_TYPE, event, completion.player_id, data)
    engine._publish(event["id"], {"kind": "lightning", "event_id": event["id"], "round_id": rnd.id})


def announce_started(session, event_row, now: Optional[datetime] = None) -> int:
    """Announce every round of an active event that is running and not yet
    announced: Discord, in game, and a live frame for open pages. Idempotent
    (``announced_at``, locked). The caller commits."""
    from db.models import EventLightningRound as R

    now = now or datetime.now()
    if getattr(event_row, "status", None) != "active":
        return 0
    due = (session.query(R)
           .filter(R.event_id == event_row.id, R.announced_at.is_(None),
                   R.starts_at <= now, R.ends_at > now)
           .order_by(R.starts_at).populate_existing().with_for_update().all())
    if not due:
        return 0
    from services.event_lifecycle import _representative_player_id

    engine = _engine()
    event = engine._event_to_dict(event_row)
    player_id = _representative_player_id(session, event_row.id)
    for rnd in due:
        rnd.announced_at = now
        data = _payload(rnd, event, "started")
        data["description"] = rnd.description or None
        data["scope_line"] = _scope_line(session, event, rnd)
        engine._enqueue_notification(session, NOTIFICATION_TYPE, event, player_id, data)
        engine._publish(event_row.id, {"kind": "lightning", "event_id": event_row.id,
                                       "round_id": rnd.id})
    session.flush()
    return len(due)


# --------------------------------------------------------------------------- #
# Reads
# --------------------------------------------------------------------------- #
def status_of(row, now: datetime) -> str:
    return "upcoming" if now < row.starts_at else ("active" if now < row.ends_at else "ended")


def visible_rounds(rows, now: datetime, *, organiser: bool) -> list:
    """Everything for organisers; for anyone else only what has started."""
    return [r for r in rows if organiser or status_of(r, now) != "upcoming"]


def drop_task(session, event_id: int, task_id: int) -> dict:
    """The task is being deleted: remove it from the rounds. Returns
    ``{team_id: points}`` the rounds had paid on it."""
    from db.models import EventLightningAward as A
    from db.models import EventLightningRound as R

    paid = task_points(session, event_id, task_id)
    session.query(A).filter(A.event_id == event_id, A.task_id == task_id).delete(
        synchronize_session=False)
    for row in session.query(R).filter(R.event_id == event_id).all():
        scope = scope_of(row)
        if task_id not in scope["task_ids"]:
            continue
        scope["task_ids"].remove(task_id)
        if scope["task_ids"]:
            row.scope = json.dumps(scope)
        elif row.announced_at is None:
            session.delete(row)  # an empty list would mean "every task"
        else:
            row.ends_at = min(row.ends_at, max(datetime.now(), row.starts_at))
    session.flush()
    return paid


# --------------------------------------------------------------------------- #
# Templates: rounds travel as offsets from the event's start.
# --------------------------------------------------------------------------- #
def to_template(session, event, ref_by_task_id: dict) -> list:
    from db.models import EventLightningRound as R

    if event.starts_at is None:
        return []
    out = []
    for r in session.query(R).filter(R.event_id == event.id).order_by(R.starts_at, R.id).all():
        scope = scope_of(r)
        out.append({
            "title": r.title, "description": r.description or "",
            "credit_multiplier": r.credit_multiplier, "points_multiplier": r.points_multiplier,
            "first_points": r.first_points, "targets": scope["targets"],
            "task_refs": [ref_by_task_id[t] for t in scope["task_ids"] if t in ref_by_task_id],
            "offset_s": int((r.starts_at - event.starts_at).total_seconds()),
            "length_s": int((r.ends_at - r.starts_at).total_seconds()),
        })
    return out


def from_template(session, event, specs, task_id_by_ref: dict, *, ranking_mode=None,
                  user_id=None) -> int:
    """Rebuild a template's rounds on this run's dates. Returns how many had
    to be left out (outside the dates, or all their tasks are gone)."""
    from db.models import EventLightningRound as R

    lost = 0
    for spec in (specs if isinstance(specs, list) else [])[:MAX_ROUNDS]:
        try:
            refs = spec.get("task_refs") or []
            ids = [task_id_by_ref[r] for r in refs if r in task_id_by_ref]
            if event.starts_at is None or (refs and not ids):
                raise LightningError("no dates or tasks")
            clean = clean_round(
                {**spec, "scope": {"task_ids": ids, "targets": spec.get("targets")}},
                kind=event.kind or "standard", task_ids=ids, ranking_mode=ranking_mode)
            start = event.starts_at + timedelta(seconds=int(spec.get("offset_s") or 0))
            end = start + timedelta(seconds=int(spec.get("length_s") or 0))
            check_dates(start, end, event_start=event.starts_at, event_end=event.ends_at)
        except (LightningError, AttributeError, TypeError, ValueError, OverflowError):
            lost += 1
            continue
        session.add(R(event_id=event.id, starts_at=start, ends_at=end, created_by=user_id,
                      **{**clean, "scope": json.dumps(clean["scope"])}))
    session.flush()
    return lost
