"""Lightning rounds on an event (web194a, suggestion #306).

  GET    /api/v1/events/{id}/lightning               -> the rounds
  POST   /api/v1/events/{id}/lightning               -> plan one, or start it now
  PATCH  /api/v1/events/{id}/lightning/{rid}         -> change it
  POST   /api/v1/events/{id}/lightning/{rid}/start   -> start a planned one now
  POST   /api/v1/events/{id}/lightning/{rid}/end     -> end a running one now
  DELETE /api/v1/events/{id}/lightning/{rid}         -> remove a planned one

The GET follows the event's own visibility. Rounds that haven't started are
sent to organisers only; everyone else learns that the event has surprise
rounds, never when, what or how many. Writes need the event admin gate and
answer with the organiser's full list. Rules: services/event_lightning.py.
"""
from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime

from quart import Blueprint, jsonify

from db import EventTask, EventTeam, Player
from db.models import AuditLog, EventLightningAward, EventLightningRound
from web_api.common import abort_problem, db_session, private_no_store
from web_api.deps import current_user_id, json_body, optional_user_id
from web_api.routes.events import (
    _assert_event_admin,
    _bump,
    _can_view_restricted,
    _deny_restricted,
    _is_event_admin,
    _is_restricted,
    _load_event_or_404,
    _tasks_visible,
    _ts,
)

event_lightning_bp = Blueprint("v1_event_lightning", __name__)


def _svc():
    from services import event_lightning

    return event_lightning


def _ranking_mode(s, ev):
    if (ev.kind or "standard") not in ("sotw", "botw"):
        return None
    row = (s.query(EventTask.config)
           .filter(EventTask.event_id == ev.id, EventTask.type == "competition").first())
    return _svc().ranking_mode_of(row[0] if row else None)


def _payload(s, ev, viewer_id, now=None) -> dict:
    svc = _svc()
    now = now or datetime.now()
    organiser = _is_event_admin(s, viewer_id, ev)
    rows = (s.query(EventLightningRound).filter(EventLightningRound.event_id == ev.id)
            .order_by(EventLightningRound.starts_at, EventLightningRound.id).all())
    shown = svc.visible_rounds(rows, now, organiser=organiser)
    tasks_visible = organiser or _tasks_visible(s, viewer_id, ev)
    scopes = {r.id: svc.scope_of(r) for r in shown}
    task_ids = {t for sc in scopes.values() for t in sc["task_ids"]}
    labels = dict(s.query(EventTask.id, EventTask.label).filter(EventTask.id.in_(task_ids)).all()) \
        if task_ids and tasks_visible else {}
    teams = dict(s.query(EventTeam.id, EventTeam.name).filter(EventTeam.event_id == ev.id).all())
    pids = {r.winner_player_id for r in shown if r.winner_player_id is not None}
    players = dict(s.query(Player.player_id, Player.player_name)
                   .filter(Player.player_id.in_(pids)).all()) if pids else {}
    paid: dict = {}
    if shown:
        for a in (s.query(EventLightningAward)
                  .filter(EventLightningAward.round_id.in_([r.id for r in shown])).all()):
            per = paid.setdefault(a.round_id, {})
            slot = per.setdefault(a.team_id, {"points": 0.0, "credit": 0, "troops": 0})
            slot["points"] += float(a.points or 0) + int(a.first_points or 0)
            slot["credit"] += int(a.extra_credit or 0)
            slot["troops"] += int(a.troops or 0)
    kind = ev.kind or "standard"
    return {
        "organiser": organiser,
        # True as soon as the event has any round, so it says nothing about
        # whether another one is still to come.
        "surprise_rounds": bool(rows),
        "effects": list(svc.effects_for(kind, _ranking_mode(s, ev))),
        "now": int(time.time()),
        "limit": svc.MAX_ROUNDS,
        "rounds": [{
            "id": r.id, "title": r.title, "description": r.description or "",
            "status": svc.status_of(r, now),
            "starts_at": _ts(r.starts_at), "ends_at": _ts(r.ends_at),
            "credit_multiplier": r.credit_multiplier, "points_multiplier": r.points_multiplier,
            "first_points": r.first_points,
            "task_ids": scopes[r.id]["task_ids"] if tasks_visible else [],
            "task_labels": [labels[t] for t in scopes[r.id]["task_ids"] if t in labels],
            "targets": scopes[r.id]["targets"],
            "winner": ({"team_id": r.winner_team_id, "team_name": teams.get(r.winner_team_id),
                        "player_name": players.get(r.winner_player_id)}
                       if r.winner_completion_id is not None else None),
            "earned": sorted(
                ({"team_id": tid, "team_name": teams.get(tid), "points": round(v["points"], 2),
                  "credit": v["credit"], "troops": v["troops"]}
                 for tid, v in paid.get(r.id, {}).items()
                 if v["points"] or v["credit"] or v["troops"]),
                key=lambda e: (-e["points"], -e["credit"], -e["troops"], e["team_id"] or 0)),
        } for r in shown],
    }


@event_lightning_bp.get("/events/<int:event_id>/lightning")
async def list_rounds(event_id: int):
    viewer_id = optional_user_id()

    def _load():
        with db_session() as s:
            ev = _load_event_or_404(s, event_id)
            if _is_restricted(ev) and not _can_view_restricted(s, viewer_id, ev):
                _deny_restricted(ev, viewer_id)
                abort_problem(404, "Event not found", f"No event {event_id}.")
            return _payload(s, ev, viewer_id)

    # Never shared: what is in it depends on who asks and on the clock.
    return private_no_store(jsonify(await asyncio.to_thread(_load)))


def _stamp(value, label: str) -> datetime:
    if isinstance(value, bool) or not isinstance(value, int):
        abort_problem(422, "Invalid date", f"Choose when the round {label}.")
    try:
        return datetime.fromtimestamp(value)
    except (ValueError, OSError, OverflowError):
        abort_problem(422, "Invalid date", f"Choose when the round {label}.")


def _clean(s, ev, body: dict) -> dict:
    svc = _svc()
    task_ids = [t for (t,) in s.query(EventTask.id).filter(EventTask.event_id == ev.id).all()]
    try:
        out = svc.clean_round(body, kind=ev.kind or "standard", task_ids=task_ids,
                              ranking_mode=_ranking_mode(s, ev))
    except svc.LightningError as exc:
        abort_problem(422, "Can't save this round", str(exc))
    out["scope"] = json.dumps(out["scope"])
    return out


def _check_dates(ev, start: datetime, end: datetime) -> None:
    svc = _svc()
    try:
        svc.check_dates(start, end, event_start=ev.starts_at, event_end=ev.ends_at)
    except svc.LightningError as exc:
        abort_problem(422, "Can't save this round", str(exc))


def _editable(ev) -> None:
    if ev.status == "past":
        abort_problem(409, "Event is over", "Rounds can't be changed after the event has ended.")


def _is_running(ev, now: datetime) -> bool:
    return ev.status == "active" and (ev.starts_at is None or ev.starts_at <= now)


def _audit(s, user_id, ev, action: str, row, before=None, after=None) -> None:
    s.add(AuditLog(actor_user_id=user_id, group_id=ev.group_id, event_id=ev.id,
                   action=f"event.lightning.{action}",
                   target=f"web_event_lightning_rounds.{row.id}",
                   before=json.dumps(before) if before else None,
                   after=json.dumps(after) if after else None))


def _facts(row) -> dict:
    return {"title": row.title, "starts_at": _ts(row.starts_at), "ends_at": _ts(row.ends_at),
            "credit_multiplier": row.credit_multiplier,
            "points_multiplier": row.points_multiplier, "first_points": row.first_points,
            "scope": _svc().scope_of(row)}


async def _write(event_id: int, round_id, change):
    """Run ``change(s, ev, row, user_id, now)`` behind the admin gate, commit,
    announce anything that is now running, and answer with the full list."""
    user_id = current_user_id()

    def _apply():
        with db_session() as s:
            ev = _load_event_or_404(s, event_id)
            _assert_event_admin(s, user_id, ev)
            _editable(ev)
            now = datetime.now().replace(microsecond=0)
            row = None
            if round_id is not None:
                row = (s.query(EventLightningRound)
                       .filter(EventLightningRound.id == round_id,
                               EventLightningRound.event_id == event_id)
                       .populate_existing().with_for_update().first())
                if row is None:
                    abort_problem(404, "Round not found", "That round no longer exists.")
            change(s, ev, row, user_id, now)
            s.flush()
            # The sweep would do this within a minute; a "start now" shouldn't
            # wait for it. Locked and stamped, so it is posted once.
            _svc().announce_started(s, ev)
            s.commit()
            return _payload(s, ev, user_id)

    out = await asyncio.to_thread(_apply)
    _bump(event_id)
    return private_no_store(jsonify(out))


@event_lightning_bp.post("/events/<int:event_id>/lightning")
async def create_round(event_id: int):
    body = await json_body()

    def change(s, ev, _row, user_id, now):
        if (s.query(EventLightningRound.id)
                .filter(EventLightningRound.event_id == ev.id).count() >= _svc().MAX_ROUNDS):
            abort_problem(409, "Too many rounds",
                          f"An event can have at most {_svc().MAX_ROUNDS} rounds.")
        fields = _clean(s, ev, body)
        if body.get("start_now") is True:
            if not _is_running(ev, now):
                abort_problem(409, "Event isn't running",
                              "You can start a round now once the event is running.")
            start = now
        else:
            start = _stamp(body.get("starts_at"), "starts")
            if start <= now:
                abort_problem(422, "Can't save this round",
                              "Choose a start time in the future, or start it now.")
        end = _stamp(body.get("ends_at"), "ends")
        _check_dates(ev, start, end)
        row = EventLightningRound(event_id=ev.id, starts_at=start, ends_at=end,
                                  created_by=user_id, **fields)
        s.add(row)
        s.flush()
        _audit(s, user_id, ev, "create", row, after=_facts(row))

    return await _write(event_id, None, change)


@event_lightning_bp.patch("/events/<int:event_id>/lightning/<int:round_id>")
async def update_round(event_id: int, round_id: int):
    body = await json_body()

    def change(s, ev, row, user_id, now):
        state = _svc().status_of(row, now)
        if state == "ended":
            abort_problem(409, "Round is over", "A finished round can't be changed.")
        before = _facts(row)
        end = _stamp(body["ends_at"], "ends") if "ends_at" in body else row.ends_at
        if state == "active":
            # Its bonuses are being paid out: only the end can still move.
            if end <= now:
                abort_problem(422, "Can't save this round", "Choose an end time in the future.")
            _check_dates(ev, row.starts_at, end)
            row.ends_at = end
        else:
            fields = _clean(s, ev, {**_facts(row), "description": row.description, **body})
            start = _stamp(body["starts_at"], "starts") if "starts_at" in body else row.starts_at
            if start <= now:
                abort_problem(422, "Can't save this round",
                              "Choose a start time in the future, or start it now.")
            _check_dates(ev, start, end)
            for key, value in fields.items():
                setattr(row, key, value)
            row.starts_at, row.ends_at = start, end
        _audit(s, user_id, ev, "update", row, before=before, after=_facts(row))

    return await _write(event_id, round_id, change)


@event_lightning_bp.post("/events/<int:event_id>/lightning/<int:round_id>/start")
async def start_round(event_id: int, round_id: int):
    def change(s, ev, row, user_id, now):
        if not _is_running(ev, now):
            abort_problem(409, "Event isn't running",
                          "You can start a round now once the event is running.")
        if _svc().status_of(row, now) != "upcoming":
            abort_problem(409, "Already started", "That round has already started.")
        before = _facts(row)
        # It keeps its planned length, but never outlives the event.
        end = now + (row.ends_at - row.starts_at)
        if ev.ends_at is not None:
            end = min(end, ev.ends_at)
        _check_dates(ev, now, end)
        row.starts_at, row.ends_at = now, end
        _audit(s, user_id, ev, "start", row, before=before, after=_facts(row))

    return await _write(event_id, round_id, change)


@event_lightning_bp.post("/events/<int:event_id>/lightning/<int:round_id>/end")
async def end_round(event_id: int, round_id: int):
    def change(s, ev, row, user_id, now):
        if _svc().status_of(row, now) != "active":
            abort_problem(409, "Not running", "That round isn't running.")
        before = _facts(row)
        row.ends_at = now
        _audit(s, user_id, ev, "end", row, before=before, after=_facts(row))
        try:
            from services.event_engine import _publish

            _publish(ev.id, {"kind": "lightning", "event_id": ev.id, "round_id": row.id})
        except Exception:
            pass  # open pages catch up on their next load

    return await _write(event_id, round_id, change)


@event_lightning_bp.delete("/events/<int:event_id>/lightning/<int:round_id>")
async def delete_round(event_id: int, round_id: int):
    def change(s, ev, row, user_id, now):
        if _svc().status_of(row, now) != "upcoming":
            abort_problem(409, "Already started",
                          "A round that has started can be ended, not removed.")
        _audit(s, user_id, ev, "delete", row, before=_facts(row))
        s.delete(row)

    return await _write(event_id, round_id, change)
