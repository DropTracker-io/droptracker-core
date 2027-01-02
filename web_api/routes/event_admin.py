"""Task 18 — verification queue & manual admin actions (events-prd.md A4/B4, D3/D10).

The human layer over the completion engine. All routes require event-admin
auth (group owner/admin with the events entitlement; superadmin for global
events where group_id is NULL):

  GET   /api/v1/events/{id}/completions?status=pending|all|<status>&teamId=&taskId=
        -> EventCompletion[] (joined task label / team name / player name)
  POST  /api/v1/events/{id}/completions/{completionId}/confirm            -> { ok }
  POST  /api/v1/events/{id}/completions/confirm-bulk  { ids }  -> { ok, confirmed, skipped }
  POST  /api/v1/events/{id}/completions/{completionId}/reject  { note? }  -> { ok }
  POST  /api/v1/events/{id}/award   { task_id, team_id, quantity?, note? } -> { id }
  POST  /api/v1/events/{id}/revoke  { completion_id, note? }               -> { ok }
  POST  /api/v1/events/{id}/completions/{completionId}/restore            -> { ok, status, restored_with_kill, score_change }
  PATCH /api/v1/events/{id}/tasks/{taskId}  { label?, target?, target_value?,
                                              points?, requires_confirmation? }

Task 20 (bingo designer):
  PUT   /api/v1/events/{id}/bingo   { size, cells: [{ idx, label?, task_id? |
                                      library_item_id? | new_task?, points? }] }
        -> EventDetail.bingo   (replaces the whole board; 409 once started)
  GET   /api/v1/event-task-library?query=&type=&page=  -> EventTaskLibraryItem[]
        (session + any group admin / superadmin)

Task-library management (superadmin CP — curated/global presets shape every
clan's pickers):
  POST   /api/v1/event-task-library        { name, type, goal…, default_points?,
                                             difficulty?, visibility? } -> row
  PATCH  /api/v1/event-task-library/{id}   { partial }                  -> row
  DELETE /api/v1/event-task-library/{id}   -> { ok }   (soft: active=false)

Semantics:
- confirm/award reuse ``services.event_engine.apply_completion`` so a
  confirmed pending row (or a manual award) takes the *exact* same apply path
  as an auto completion folded by the worker.
- reject flips ``pending -> rejected`` with no side effects (note stored).
- revoke delegates to ``services.event_engine.revoke_ledger_row`` — the fold
  logic lives in the engine, never here.
- Every action writes an ``audit_log`` row with before/after JSON
  (``event.completion.confirm`` / ``.reject`` / ``event.award`` /
  ``event.revoke``).
"""
from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime

from quart import Blueprint, jsonify, request
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError

from db import (
    AuditLog,
    Event,
    EventBingoCell,
    EventBingoCompletion,
    EventCompletion,
    EventProgress,
    EventTask,
    EventTaskLibraryItem,
    EventTeam,
    EventTeamMember,
    EVENT_BOARD_SIZES,
    EVENT_COMPLETION_STATUSES,
    EVENT_TASK_TYPES,
    GroupAdmin,
    Player,
)
from utils import duplicate_pets, vestige_rings
from web_api.common import abort_problem, db_session, parse_page, private_no_store
from web_api.deps import (
    current_user_id,
    is_event_manager,
    is_superadmin,
    json_body,
    load_user,
    manageable_guild_ids,
    resolve_group_role,
)
from web_api.routes.events import (
    _assert_event_admin,
    _assert_event_not_past,
    _bump,
    _detail,
    _effective_status,
    _is_event_admin,
    _load_event_or_404,
    _ts,
    clean_task_visibility,
    participating_group_ids,
    save_task_to_library,
)

event_admin_bp = Blueprint("v1_event_admin", __name__)


def _engine():
    """Lazy import — the pytest conftest stubs ``services``, and web_api must
    stay importable under those stubs (same reason routes/events.py lazy-loads
    the admin bump)."""
    from services import event_engine

    return event_engine

# Ledger rows whose effects have been applied — the only revocable states.
APPLIED_STATUSES = ("auto", "confirmed", "manual")


def _completion_payload(c: EventCompletion, task_label=None, team_name=None,
                        player_name=None) -> dict:
    from services.event_engine import display_note

    return {
        "id": c.id,
        "event_id": c.event_id,
        "task_id": c.task_id,
        "task_label": task_label,
        "team_id": c.team_id,
        "team_name": team_name,
        "player_id": c.player_id,
        "player_name": player_name,
        "status": c.status,
        "quantity": int(c.quantity or 1),
        "source_type": c.source_type,
        "submission_guid": c.submission_guid,
        "proof_url": c.proof_url,
        "matched_target": c.matched_target,
        "note": display_note(c.note),
        "created_at": _ts(c.created_at),
    }


def _snapshot(c: EventCompletion) -> str:
    """Before/after JSON for audit rows. services/event_review.snapshot (the
    confirm/reject path) writes the same shape; keep the two in step."""
    return json.dumps({
        "status": c.status,
        "task_id": c.task_id,
        "team_id": c.team_id,
        "player_id": c.player_id,
        "quantity": int(c.quantity or 1),
        "source_type": c.source_type,
        "matched_target": c.matched_target,
        "note": c.note,
        "acted_by_user_id": c.acted_by_user_id,
    })


def _load_completion_or_404(
    s, event_id: int, completion_id: int, *, for_update: bool = False
) -> EventCompletion:
    q = s.query(EventCompletion).filter(
        EventCompletion.id == completion_id, EventCompletion.event_id == event_id
    )
    # P0-4: confirm/reject lock the row so two admins acting concurrently (or a
    # double-click) serialize — the second re-reads a non-pending status under
    # the lock and 409s instead of double-applying points/coins/auto-roll.
    if for_update:
        q = q.populate_existing().with_for_update()
    comp = q.first()
    if not comp:
        abort_problem(404, "Completion not found", f"No completion {completion_id} in this event.")
    return comp


def _clean_note(body: dict) -> str | None:
    note = body.get("note")
    if note is None:
        return None
    if not isinstance(note, str):
        abort_problem(422, "Invalid note", "'note' must be a string.")
    note = note.strip()
    if len(note) > 255:
        abort_problem(422, "Invalid note", "'note' must be at most 255 characters.")
    return note or None


# --------------------------------------------------------------------------- #
# Cross-event pending queue (Discord Activity review prompt)
# --------------------------------------------------------------------------- #
@event_admin_bp.get("/events/pending-review")
async def my_pending_reviews():
    """Pending completions awaiting the session user's confirmation, grouped
    by event, across every ACTIVE event they administer. Powers the Discord
    Activity's "awaiting review" pop-up and badges. Events the user can't
    admin are silently absent — this is a personal work queue, not an audit
    surface. Each event carries its newest pending rows (capped) plus the
    true total, so the client can show a preview without paging."""
    user_id = current_user_id()

    def _load():
        with db_session() as s:
            counts = (
                s.query(EventCompletion.event_id, func.count(EventCompletion.id))
                .join(Event, Event.id == EventCompletion.event_id)
                .filter(EventCompletion.status == "pending", Event.status == "active")
                .group_by(EventCompletion.event_id)
                .all()
            )
            if not counts:
                return []
            events = {
                ev.id: ev
                for ev in s.query(Event)
                .filter(Event.id.in_([eid for eid, _ in counts]))
                .all()
            }
            # Batch 2 (N+1 fix): _is_event_admin re-ran load_user +
            # manageable_guild_ids + a Group query for EVERY active event
            # with pendings, platform-wide, on every Activity poll. Resolve
            # the viewer context once and cache the per-group role — same
            # decisions, one pass.
            user = load_user(s, user_id)
            superadmin = is_superadmin(user)
            mgids = manageable_guild_ids(user_id) if not superadmin else set()
            role_cache: dict = {}

            def _admin_of_group(gid) -> bool:
                if gid is None:
                    return False
                if gid not in role_cache:
                    # web64a: event managers review their group's pendings too.
                    role = resolve_group_role(s, user_id, gid, mgids, user=user)
                    role_cache[gid] = (role in ("owner", "admin")
                                       or is_event_manager(s, user_id, gid))
                return role_cache[gid]

            out = []
            for event_id, count in counts:
                ev = events.get(event_id)
                if ev is None:
                    continue
                if superadmin:
                    is_admin = True
                elif ev.group_id is None:
                    # Global and staff-hosted clan-vs-clan (web119a): staff
                    # review; participating clans never do.
                    is_admin = False
                elif (getattr(ev, "mode", None) or "standard") == "clan_vs_clan":
                    is_admin = any(_admin_of_group(g)
                                   for g in participating_group_ids(s, ev))
                else:
                    is_admin = _admin_of_group(ev.group_id)
                if not is_admin:
                    continue
                rows = (
                    s.query(EventCompletion, EventTask.label, EventTeam.name,
                            Player.player_name)
                    .outerjoin(EventTask, EventTask.id == EventCompletion.task_id)
                    .outerjoin(EventTeam, EventTeam.id == EventCompletion.team_id)
                    .outerjoin(Player, Player.player_id == EventCompletion.player_id)
                    .filter(EventCompletion.event_id == event_id,
                            EventCompletion.status == "pending")
                    .order_by(EventCompletion.id.desc())
                    .limit(10)
                    .all()
                )
                out.append({
                    "event_id": event_id,
                    "event_name": ev.name,
                    "group_id": ev.group_id,
                    "pending_count": int(count),
                    "completions": [
                        _completion_payload(c, task_label, team_name, player_name)
                        for c, task_label, team_name, player_name in rows
                    ],
                })
            out.sort(key=lambda e: -e["pending_count"])
            return out

    payload = await asyncio.to_thread(_load)
    return private_no_store(jsonify(payload))


# --------------------------------------------------------------------------- #
# Ledger reads (verification queue + full ledger)
# --------------------------------------------------------------------------- #
@event_admin_bp.get("/events/<int:event_id>/completions")
async def list_completions(event_id: int):
    user_id = current_user_id()
    status = (request.args.get("status") or "all").strip().lower()
    if status not in ("all", *EVENT_COMPLETION_STATUSES):
        abort_problem(
            422,
            "Invalid status",
            f"status must be 'all' or one of {list(EVENT_COMPLETION_STATUSES)}.",
        )

    def _int_arg(name: str):
        raw = request.args.get(name)
        if raw in (None, ""):
            return None
        try:
            return int(raw)
        except (TypeError, ValueError):
            abort_problem(422, f"Invalid {name}", f"'{name}' must be an integer.")

    team_id = _int_arg("teamId")
    task_id = _int_arg("taskId")
    # Batch 2: real SQL pagination + total, opt-in via ?page= so the legacy
    # bare-list contract (capped at 500, no total — the review queue's
    # "everything is here" illusion, audit) keeps working until the UI moves.
    paged = request.args.get("page") not in (None, "")
    page, limit = parse_page(request, default_limit=50, max_limit=200)

    def _load():
        with db_session() as s:
            ev = _load_event_or_404(s, event_id)
            _assert_event_admin(s, user_id, ev)
            q = (
                s.query(EventCompletion, EventTask.label, EventTeam.name, Player.player_name)
                .outerjoin(EventTask, EventTask.id == EventCompletion.task_id)
                .outerjoin(EventTeam, EventTeam.id == EventCompletion.team_id)
                .outerjoin(Player, Player.player_id == EventCompletion.player_id)
                .filter(EventCompletion.event_id == event_id)
            )
            if status != "all":
                q = q.filter(EventCompletion.status == status)
            if team_id is not None:
                q = q.filter(EventCompletion.team_id == team_id)
            if task_id is not None:
                q = q.filter(EventCompletion.task_id == task_id)
            if paged:
                total = q.count()
                rows = (q.order_by(EventCompletion.id.desc())
                        .offset((page - 1) * limit).limit(limit).all())
                return {
                    "items": [
                        _completion_payload(c, task_label, team_name, player_name)
                        for c, task_label, team_name, player_name in rows
                    ],
                    "meta": {"page": page, "limit": limit, "total": total},
                }
            rows = q.order_by(EventCompletion.id.desc()).limit(500).all()
            return [
                _completion_payload(c, task_label, team_name, player_name)
                for c, task_label, team_name, player_name in rows
            ]

    payload = await asyncio.to_thread(_load)
    return private_no_store(jsonify(payload))


# --------------------------------------------------------------------------- #
# Confirm / reject (verification queue)
# --------------------------------------------------------------------------- #
def _publish_pending_update(s, ev, comp) -> None:
    """After a confirm/reject, push a fresh ``kind: "pending"`` SSE frame so
    the board's amber tint updates (or clears) live (web53a). Best-effort."""
    from services.event_review import publish_pending_update

    publish_pending_update(s, ev, comp)


@event_admin_bp.post("/events/<int:event_id>/completions/<int:completion_id>/confirm")
async def confirm_completion(event_id: int, completion_id: int):
    user_id = current_user_id()

    def _apply():
        # The state change lives in services/event_review.py, shared with the
        # Discord review buttons so both surfaces confirm identically.
        from services import event_review

        with db_session() as s:
            ev = _load_event_or_404(s, event_id)
            _assert_event_admin(s, user_id, ev)
            try:
                return event_review.confirm(s, ev, completion_id, user_id)
            except event_review.ReviewError as e:
                abort_problem(e.status, e.title, e.detail)

    score_change = await asyncio.to_thread(_apply)
    _bump(event_id)
    return private_no_store(jsonify({"ok": True, "score_change": score_change}))


# Cap one bulk-confirm request — a big review queue is a few hundred rows, and
# each confirm is a full apply (progress fold, points, notification), so the
# bound keeps a single request from holding the review surface for minutes.
MAX_BULK_CONFIRM = 200


@event_admin_bp.post("/events/<int:event_id>/completions/confirm-bulk")
async def confirm_completions_bulk(event_id: int):
    """Confirm several pending completions in one call.

    The frontend's "Confirm all" used to loop the single endpoint — one
    round-trip per row, stopping dead at the first error. Body
    ``{"ids": [int, ...]}``. Each row takes the same locked apply path as the
    single confirm; a row that can't be confirmed (already acted on, missing)
    is returned in ``skipped`` with a reason instead of failing the batch.
    """
    user_id = current_user_id()
    body = await json_body()
    raw = body.get("ids")
    if not isinstance(raw, list) or not raw:
        abort_problem(422, "Invalid ids", "'ids' must be a non-empty list.")
    requested: list[int] = []
    seen: set[int] = set()
    for cid in raw:
        if not isinstance(cid, int):
            abort_problem(422, "Invalid ids", "'ids' must contain only integers.")
        if cid not in seen:
            seen.add(cid)
            requested.append(cid)
    if len(requested) > MAX_BULK_CONFIRM:
        abort_problem(422, "Too many completions",
                      f"At most {MAX_BULK_CONFIRM} completions per call.")

    def _apply():
        confirmed: list[int] = []
        skipped: list[dict] = []
        with db_session() as s:
            ev = _load_event_or_404(s, event_id)
            _assert_event_admin(s, user_id, ev)
            if ev.status == "past":
                abort_problem(
                    409, "Event has ended",
                    "This event is over — pending completions can no longer "
                    "be confirmed. Reject them (or leave them) for the record.",
                )
            for cid in requested:
                try:
                    comp = (
                        s.query(EventCompletion)
                        .filter(EventCompletion.event_id == event_id,
                                EventCompletion.id == cid)
                        .populate_existing().with_for_update()
                        .first()
                    )
                    if comp is None:
                        skipped.append({"id": cid, "reason": "Not found in this event."})
                        continue
                    if comp.status != "pending":
                        skipped.append({"id": cid, "reason": f"Already '{comp.status}'."})
                        continue
                    before = _snapshot(comp)
                    comp.status = "confirmed"
                    comp.acted_by_user_id = user_id
                    _engine().apply_completion(s, comp)
                    s.add(AuditLog(
                        actor_user_id=user_id,
                        group_id=ev.group_id,
                        event_id=ev.id,
                        action="event.completion.confirm",
                        target=f"web_event_completions.{cid}",
                        before=before,
                        after=_snapshot(comp),
                    ))
                    # Commit per row: each confirm stands on its own, the
                    # FOR UPDATE lock is held for one row's apply, and a later
                    # failure can't roll back confirms already reported.
                    s.commit()
                    _publish_pending_update(s, ev, comp)
                    confirmed.append(cid)
                except Exception as e:  # noqa: BLE001 — one bad row must not kill the batch
                    s.rollback()
                    skipped.append({"id": cid, "reason": f"Failed to apply: {e}"})
        return confirmed, skipped

    confirmed, skipped = await asyncio.to_thread(_apply)
    if confirmed:
        _bump(event_id)
    return private_no_store(jsonify(
        {"ok": True, "confirmed": confirmed, "skipped": skipped}
    ))


@event_admin_bp.post("/events/<int:event_id>/completions/<int:completion_id>/reject")
async def reject_completion(event_id: int, completion_id: int):
    user_id = current_user_id()
    body = await json_body(required=False)
    note = _clean_note(body or {})

    def _apply():
        from services import event_review

        with db_session() as s:
            ev = _load_event_or_404(s, event_id)
            _assert_event_admin(s, user_id, ev)
            try:
                event_review.reject(s, ev, completion_id, user_id, note=note)
            except event_review.ReviewError as e:
                abort_problem(e.status, e.title, e.detail)

    await asyncio.to_thread(_apply)
    return private_no_store(jsonify({"ok": True}))


@event_admin_bp.post("/events/<int:event_id>/completions/<int:completion_id>/restore")
async def restore_completion(event_id: int, completion_id: int):
    """Undo a revoke: the row goes back to the status it had and is applied
    again like a confirmation (services/event_review.restore)."""
    user_id = current_user_id()

    def _apply():
        from services import event_review

        with db_session() as s:
            ev = _load_event_or_404(s, event_id)
            _assert_event_admin(s, user_id, ev)
            try:
                return event_review.restore(s, ev, completion_id, user_id)
            except event_review.ReviewError as e:
                abort_problem(e.status, e.title, e.detail)

    result = await asyncio.to_thread(_apply)
    _bump(event_id)
    return private_no_store(jsonify({"ok": True, **(result or {})}))


# --------------------------------------------------------------------------- #
# Manual award / revoke (event admins — PRD D3/D10; awards stop once the
# event has ended, revoke stays available for post-event corrections)
# --------------------------------------------------------------------------- #


def _loot_sweep_award_npc(task, matched_target: str, matched_npc):
    """The NPC a manual loot_sweep item award is stored with.

    Only an item listed in several groups of the set needs one: there the
    organizer must name a boss from one of those groups, or the award would
    land on whichever group happens to come first. Otherwise the NPC is
    optional and dropped when it isn't one of the item's bosses."""
    from services.loot_sweep import LootSweepConfig, _norm

    cfg = LootSweepConfig(task.config)
    if not cfg.is_shared(matched_target):
        return None
    key = _norm(matched_target)
    options = []
    for g in cfg.groups:
        if any(key in it.match_keys for it in g.items):
            options.extend(g.npcs)
    if matched_npc is None or _norm(matched_npc) not in {_norm(n) for n in options}:
        abort_problem(
            422, "Choose the boss",
            f"'{matched_target}' is listed under more than one boss in this set. "
            f"Pick which one it came from: {', '.join(options)}.")
    return next(n for n in options if _norm(n) == _norm(matched_npc))


@event_admin_bp.post("/events/<int:event_id>/award")
async def award_completion(event_id: int):
    """Insert a ``manual`` ledger row and apply it immediately — the escape
    hatch for pre-join credit (D10) and custom/ehp/ehb tasks.

    ``player_id`` (optional; must be on the team's roster) attributes the row
    to one player, like an automatic submission. A sotw/botw ``competition``
    task REQUIRES it — its standings fold per player, and a team-only row
    counts for nobody. There ``credit`` picks what the row adds: ``gained``
    (default — XP/kills, the ranked metric; ``matched_target`` may name the
    raced boss) or ``bonus`` (bonus points, uncapped)."""
    user_id = current_user_id()
    body = await json_body()
    task_id = body.get("task_id")
    team_id = body.get("team_id")
    if not isinstance(task_id, int):
        abort_problem(422, "Invalid task_id", "'task_id' must be an integer.")
    if not isinstance(team_id, int):
        abort_problem(422, "Invalid team_id", "'team_id' must be an integer.")
    player_id = body.get("player_id")
    if player_id is not None and (not isinstance(player_id, int)
                                  or isinstance(player_id, bool)):
        abort_problem(422, "Invalid player_id", "'player_id' must be an integer.")
    credit = body.get("credit")
    if credit is not None and credit not in ("gained", "bonus"):
        abort_problem(422, "Invalid credit", "'credit' must be 'gained' or 'bonus'.")
    quantity = body.get("quantity", 1)
    if not isinstance(quantity, int) or isinstance(quantity, bool) or quantity < 1:
        abort_problem(422, "Invalid quantity", "'quantity' must be a positive integer.")
    complete = bool(body.get("complete"))
    note = _clean_note(body)
    # Optional part selection (multi-part tasks): a specific listed item
    # (``matched_target``) or a metric path index (``path``, any_path KC/GP
    # alternatives). Without either, the award stays a generic wildcard.
    matched_target = body.get("matched_target")
    if matched_target is not None:
        if not isinstance(matched_target, str) or not matched_target.strip():
            abort_problem(422, "Invalid matched_target",
                          "'matched_target' must be a non-empty string.")
        matched_target = matched_target.strip()
        if len(matched_target) > 120:
            abort_problem(422, "Invalid matched_target",
                          "'matched_target' must be at most 120 characters.")
    # Loot Sweep: the boss the awarded item came from. Only needed when the
    # item repeats across groups of the set (Dragon 2h under Chaos Elemental
    # AND Venenatis) — the NPC picks which group's entry the award credits.
    matched_npc = body.get("matched_npc")
    if matched_npc is not None:
        if not isinstance(matched_npc, str) or not matched_npc.strip():
            abort_problem(422, "Invalid matched_npc",
                          "'matched_npc' must be a non-empty string.")
        matched_npc = matched_npc.strip()[:64]
    path_idx = body.get("path")
    if path_idx is not None and (not isinstance(path_idx, int)
                                 or isinstance(path_idx, bool) or path_idx < 0):
        abort_problem(422, "Invalid path", "'path' must be a non-negative integer.")
    if matched_target is not None and path_idx is not None:
        abort_problem(422, "Choose one part",
                      "Provide either 'matched_target' (an item) or 'path' "
                      "(a KC/GP path), not both.")
    if complete and (matched_target is not None or path_idx is not None):
        # 'complete' fills the whole task with one wildcard row; a
        # part-specific award is progress by definition (an all_of row counts
        # as ONE distinct item no matter its quantity, so combining them
        # would under-credit).
        abort_problem(422, "Choose one mode",
                      "'complete' marks the whole task done and cannot be "
                      "combined with a specific item or path — award the "
                      "part as progress instead.")

    def _apply():
        # Every enclosing name this closure rebinds must be listed here —
        # rebinding one that isn't makes it local to the whole closure, and
        # the reads above the assignment raise UnboundLocalError (every award
        # 500'd that way from 2026-09-24). ``credit`` is read-only in here.
        nonlocal quantity, note, matched_target, matched_npc, task_id
        # P0-10: manual rows have no submission_guid, so the ledger's unique
        # (task, team, guid) index can't dedupe them — an organizer's double
        # click would insert and apply two identical awards. A short one-shot
        # Redis claim absorbs the double click before any DB work.
        fresh_click = True
        try:
            from utils.redis import redis_client

            claim = (f"events:{event_id}:awardclick:{task_id}:{team_id}:"
                     f"{player_id}:{credit}:{user_id}")
            conn = getattr(redis_client, "client", None) or redis_client
            fresh_click = bool(conn.set(claim, 1, nx=True, ex=5))
        except Exception:
            pass  # Redis down → fall through; the progress lock still guards
        if not fresh_click:
            abort_problem(
                409, "Award already in flight",
                "An identical award was applied moments ago — refresh to "
                "see it. (If you really meant to award twice, wait a few "
                "seconds and try again.)")
        with db_session() as s:
            ev = _load_event_or_404(s, event_id)
            _assert_event_admin(s, user_id, ev)
            # Ended = over: a manual award would move the standings (and post
            # completion notifications) after the winner was announced.
            if ev.status == "past":
                abort_problem(
                    409, "Event has ended",
                    "This event is over — completions can no longer be awarded.",
                )
            if complete and (getattr(ev, "kind", None) or "standard") == "conquest":
                # A Conquest tile's task never completes; every multiple of
                # its target is a troop. Awarding progress is the manual path.
                abort_problem(
                    422, "Conquest tasks never complete",
                    "Award progress instead: the task's target in progress "
                    "grants the team one troop on its tile.")
            task = (
                s.query(EventTask)
                .filter(EventTask.id == task_id, EventTask.event_id == event_id)
                .first()
            )
            if not task:
                abort_problem(404, "Task not found", f"No task {task_id} in this event.")
            team = (
                s.query(EventTeam)
                .filter(EventTeam.id == team_id, EventTeam.event_id == event_id)
                .first()
            )
            if not team:
                abort_problem(404, "Team not found", f"No team {team_id} in this event.")
            # Board game: a landing clones the tile's task into a per-team
            # instance, and only that instance moves the piece. An award picked
            # against the original task lands on the team's live instance
            # instead (suggestion #200: event 125 had 155 awards on originals).
            live = _board_live_instance(s, ev, task, team_id)
            if live is not None:
                task, task_id = live, live.id
            if player_id is not None:
                # EventTeamMember's primary key is (team_id, player_id) — it
                # has no ``id`` column.
                on_team = (
                    s.query(EventTeamMember.player_id)
                    .filter(EventTeamMember.team_id == team_id,
                            EventTeamMember.player_id == player_id)
                    .first()
                )
                if on_team is None:
                    abort_problem(
                        422, "Player not on team",
                        f"Player {player_id} is not on {team.name}'s roster.")
            eng = _engine()
            if task.type == "competition":
                matched_target, note = _competition_award_fields(
                    task, player_id=player_id, credit=credit, complete=complete,
                    path_idx=path_idx, matched_target=matched_target, note=note)
            elif credit is not None:
                abort_problem(422, "Invalid credit",
                              "'credit' only applies to a Skill/Boss of the Week race.")
            elif matched_target is not None and task.type == "pet_collection":
                # Which pet it was, stored like an automatic pet row, so "each
                # pet counts once per team" can recognise a second copy.
                if not eng.pet_task_accepts(eng._task_to_dict(task), matched_target):
                    abort_problem(
                        422, "Pet not part of task",
                        f"'{matched_target}' is not one of the pets this task accepts.")
                from utils.osrs_pets import canonical_pet_name

                matched_target = canonical_pet_name(matched_target) or matched_target
            elif matched_target is not None:
                # Validate against the task's config exactly like an automatic
                # submission would match — this also converts quantity into
                # point credit for point_collection tasks (weight × qty), so
                # the ledger row folds identically to an auto row.
                part_quantity = eng.item_match_quantity(
                    eng._task_to_dict(task), matched_target, quantity)
                if part_quantity is None:
                    abort_problem(
                        422, "Item not part of task",
                        f"'{matched_target}' is not one of this task's "
                        "configured items or its target.")
                quantity = part_quantity
                if task.type == "loot_sweep":
                    matched_npc = _loot_sweep_award_npc(task, matched_target, matched_npc)
            if matched_npc is not None and (task.type != "loot_sweep"
                                            or matched_target is None):
                matched_npc = None  # only meaningful on a loot_sweep item award
            if path_idx is not None:
                config = eng.parse_task_config(task.config)
                paths = (config.get("paths") or []) if config.get("kind") == "any_path" else []
                path = paths[path_idx] if 0 <= path_idx < len(paths) else None
                if (not isinstance(path, dict)
                        or path.get("metric") not in eng.PATH_METRICS):
                    abort_problem(
                        422, "Invalid path",
                        "'path' must be the index of a KC/GP path on an "
                        "either-or task — item and points paths are credited "
                        "by item name instead.")
                # Bind the row to its path the same way engine metric rows
                # are: a note tag ('path:N'), with the admin note riding
                # alongside ('path:N | reason').
                note = eng._path_note(path_idx, note)
            if complete:
                # "Mark complete": fill whatever progress is left so this one
                # ledger row crosses the task's threshold (an award of the
                # default quantity 1 on a 50-KC task otherwise just records
                # 1/50 and completes nothing). Locked read (P0-10): a
                # concurrent award/confirm must not both see the same "left".
                # Team-aware: whole_team pb thresholds scale to the roster.
                threshold = eng.effective_threshold(s, eng._task_to_dict(task), team_id)
                current = (
                    s.query(EventProgress)
                    .filter(EventProgress.task_id == task_id,
                            EventProgress.team_id == team_id)
                    .populate_existing().with_for_update()
                    .first()
                )
                if current is not None and current.completed:
                    abort_problem(
                        409, "Already complete",
                        "This task is already complete for that team — "
                        "nothing to mark.")
                done = int(current.progress or 0) if current else 0
                # Repeatable task: "complete" means the NEXT lap — fill up to
                # the following multiple of the threshold.
                from utils import task_repeat

                cap = eng.repeat_cap(eng._event_to_dict(ev), eng._task_to_dict(task))
                laps = (task_repeat.completion_count(done, threshold, False, cap)
                        if task_repeat.is_repeatable(cap) else 0)
                quantity = max((laps + 1) * threshold - done, 1)
            from services import event_credit_receipt

            receipt_task = eng._task_to_dict(task)
            credit_before = event_credit_receipt.capture(
                s, event_id=event_id, task=receipt_task, team_id=team_id,
                player_id=player_id)
            comp = EventCompletion(
                event_id=event_id,
                task_id=task_id,
                team_id=team_id,
                player_id=player_id,
                status="manual",
                quantity=quantity,
                source_type="manual",
                # Time-bucketed guid: manual rows used to carry NULL, which
                # the ledger's unique (task, team, guid) index never collides
                # on — this is the DB-level double-click backstop behind the
                # Redis claim above (works even with Redis down).
                # The player rides in the guid so awarding two players of one
                # team back to back isn't mistaken for a double click.
                submission_guid=(f"manual:{task_id}:{team_id}:{user_id}:"
                                 f"{player_id if player_id is not None else ''}"
                                 f"{'b' if credit == 'bonus' else ''}:"
                                 f"{int(time.time()) // 5}"),
                acted_by_user_id=user_id,
                note=note,
                matched_target=matched_target,
                matched_npc=matched_npc,
            )
            # "Each one counts once per team": a named repeat would add
            # nothing, so refuse it like the review queue does.
            if (matched_target is not None
                    and (getattr(ev, "kind", None) or "standard") != "conquest"
                    and eng._once_each(receipt_task)):
                if eng.already_counted(s, receipt_task, team_id, comp):
                    abort_problem(
                        409, "Already counted",
                        f"This team already has credit for {matched_target} on this "
                        "task, and each one counts once per team.")
                comp.quantity = 1  # a stack is still one of that item
            s.add(comp)
            try:
                s.flush()
            except IntegrityError:
                s.rollback()
                abort_problem(
                    409, "Award already applied",
                    "An identical award was applied moments ago — refresh to "
                    "see it. (If you really meant to award twice, wait a few "
                    "seconds and try again.)")
            # Same shared apply path as auto/confirmed rows.
            _engine().apply_completion(s, comp)
            # Before → after for the organizer, so they can see the credit
            # landed without comparing the standings by hand.
            score_change = event_credit_receipt.finish(
                s, credit_before, event_id=event_id, task=receipt_task,
                team_id=team_id, player_id=player_id)
            s.add(AuditLog(
                actor_user_id=user_id,
                group_id=ev.group_id,
                event_id=ev.id,
                action="event.award",
                target=f"web_event_completions.{comp.id}",
                before=None,
                after=_snapshot(comp),
            ))
            s.commit()
            return comp.id, score_change

    comp_id, score_change = await asyncio.to_thread(_apply)
    _bump(event_id)
    return private_no_store(jsonify({"id": comp_id, "task_id": task_id,
                                     "score_change": score_change}))


def _board_live_instance(s, ev, task, team_id: int):
    """The team's live board instance of ``task``, or None.

    Only on board_game events, and only when ``task`` is an original (not an
    instance) and the team's current tile task was cloned from it. Anything
    else keeps the award on the task the organizer picked."""
    if (getattr(ev, "kind", None) or "standard") != "board_game":
        return None
    from db.models import EventBoardPosition

    cfg = _engine().parse_task_config(task.config)
    if cfg.get("board_instance"):
        return None
    pos = (s.query(EventBoardPosition)
           .filter(EventBoardPosition.team_id == team_id,
                   EventBoardPosition.event_id == ev.id)
           .first())
    if pos is None or not pos.current_task_id:
        return None
    inst = (s.query(EventTask)
            .filter(EventTask.id == pos.current_task_id,
                    EventTask.event_id == ev.id)
            .first())
    if inst is None:
        return None
    inst_cfg = _engine().parse_task_config(inst.config)
    if inst_cfg.get("board_instance") and inst_cfg.get("source_task_id") == task.id:
        return inst
    return None


def _competition_award_fields(task, *, player_id, credit, complete, path_idx,
                              matched_target, note):
    """Validate a manual award on a sotw/botw race task and shape its ledger
    row. Returns ``(matched_target, note)``.

    Gained credit is an ordinary untagged row (``matched_target`` = the raced
    boss it counts under, for the per-boss split). Bonus credit is tagged
    ``bonus:manual:0`` so the fold reads its quantity as points — see
    :data:`services.competition.MANUAL_RULE_ID`."""
    from services.competition import (MANUAL_RULE_ID, MANUAL_RULE_TYPE,
                                      CompetitionConfig, bonus_note,
                                      parse_bonus_note)

    if player_id is None:
        abort_problem(
            422, "Choose a player",
            "Skill/Boss of the Week standings are per player — choose which "
            "participant this award is for. A team-only award counts for no one.")
    if complete or path_idx is not None:
        abort_problem(
            422, "Not supported on a race",
            "A Skill/Boss of the Week race has no completion or paths — add "
            "XP/kills gained or bonus points instead.")
    if credit == "bonus":
        if matched_target is not None:
            abort_problem(422, "Invalid matched_target",
                          "Bonus points don't take a boss — leave it empty.")
        tag = bonus_note(MANUAL_RULE_TYPE, MANUAL_RULE_ID)
        # The note column is 255; the tag takes its share of the admin's text.
        return None, (f"{tag} | {note}"[:255] if note else tag)
    config = CompetitionConfig(task.config)
    if matched_target is not None:
        # config.npcs is already folded the way the fold keys the split.
        if (config.metric_kind != "boss"
                or " ".join(matched_target.lower().split()) not in config.npcs):
            abort_problem(422, "Invalid matched_target",
                          f"'{matched_target}' is not a boss raced in this event.")
    if note and parse_bonus_note(note) is not None:
        # An admin note that happens to read as a bonus tag would turn this
        # gained row into a bonus row at fold time.
        note = f"manual | {note}"[:255]
    return matched_target, note


@event_admin_bp.post("/events/<int:event_id>/revoke")
async def revoke_completion(event_id: int):
    user_id = current_user_id()
    body = await json_body()
    completion_id = body.get("completion_id")
    if not isinstance(completion_id, int):
        abort_problem(422, "Invalid completion_id", "'completion_id' must be an integer.")
    note = _clean_note(body)

    def _apply():
        with db_session() as s:
            ev = _load_event_or_404(s, event_id)
            _assert_event_admin(s, user_id, ev)
            comp = _load_completion_or_404(s, event_id, completion_id)
            if comp.status not in APPLIED_STATUSES:
                abort_problem(
                    409,
                    "Not revocable",
                    f"Completion {completion_id} is '{comp.status}'; only applied "
                    f"({'/'.join(APPLIED_STATUSES)}) rows can be revoked.",
                )
            before = _snapshot(comp)
            comp.status = "revoked"
            comp.acted_by_user_id = user_id
            if note:
                comp.note = note
            # Engine-owned recompute: re-folds the (task, team) rollup from
            # surviving rows, adjusts the score, unwinds bingo cells and
            # publishes the SSE correction.
            summary = _engine().revoke_ledger_row(s, comp)
            # A revoked BotW kill takes its clanmate / learner bonus rows
            # with it (they were written for that kill alone).
            cascaded, cascaded_status = [], {}
            for sibling in _engine().kill_bonus_siblings(s, comp):
                # Remembered so a restore can put each row back as it was.
                cascaded_status[str(sibling.id)] = sibling.status
                sibling.status = "revoked"
                sibling.acted_by_user_id = user_id
                _engine().revoke_ledger_row(s, sibling)
                cascaded.append(sibling.id)
            after = json.loads(_snapshot(comp))
            after["recomputed"] = summary
            if cascaded:
                after["revoked_with_kill"] = cascaded
                after["revoked_with_kill_status"] = cascaded_status
            s.add(AuditLog(
                actor_user_id=user_id,
                group_id=ev.group_id,
                event_id=ev.id,
                action="event.revoke",
                target=f"web_event_completions.{completion_id}",
                before=before,
                after=json.dumps(after),
            ))
            s.commit()

    await asyncio.to_thread(_apply)
    _bump(event_id)
    return private_no_store(jsonify({"ok": True}))


# --------------------------------------------------------------------------- #
# Per-task edits (requires_confirmation toggle etc. — PRD D3)
# --------------------------------------------------------------------------- #
@event_admin_bp.patch("/events/<int:event_id>/tasks/<int:task_id>")
async def update_task(event_id: int, task_id: int):
    user_id = current_user_id()
    body = await json_body()
    retro = body.get("retro")
    if retro is not None and retro not in ("recompute", "keep"):
        abort_problem(422, "Invalid retro", "'retro' must be 'recompute' or 'keep'.")

    def _apply():
        with db_session() as s:
            ev = _load_event_or_404(s, event_id)
            _assert_event_admin(s, user_id, ev)
            _assert_event_not_past(ev)
            task = (
                s.query(EventTask)
                .filter(EventTask.id == task_id, EventTask.event_id == event_id)
                .first()
            )
            if not task:
                abort_problem(404, "Task not found", f"No task {task_id} in this event.")
            if task.type == "competition":
                # SOTW/BOTW race task: managed by the event's Competition
                # settings — direct edits would desync it from the WOM linkage.
                abort_problem(422, "Managed task",
                              "The competition race task is managed by the "
                              "event — edit it from the Competition settings.")
            _before_task = {
                "label": task.label, "points": int(task.points or 0),
                "target": task.target, "target_value": task.target_value,
                "visibility": task.visibility,
                "config": task.config or None,
                "requires_confirmation": bool(task.requires_confirmation),
                "tab": getattr(task, "tab", None),
                "set_aside": bool(getattr(task, "set_aside", False)),
            }
            if "label" in body:
                label = (body.get("label") or "").strip()
                if not (1 <= len(label) <= 255):
                    abort_problem(422, "Invalid label", "Task label must be 1–255 characters.")
                task.label = label
            if "target" in body or "target_value" in body or "config" in body:
                # Re-validate the merged goal per task type so an edit can't
                # leave a task the engine will never match. `config` edits let
                # the task form change item lists / source NPCs in place
                # (instead of the old delete-and-recreate flow); explicit
                # `config: null` switches an item_collection back to
                # single-item semantics.
                from web_api.routes.event_task_validation import validate_task_payload

                target = body.get("target", task.target)
                if target is not None and not isinstance(target, str):
                    abort_problem(422, "Invalid target", "'target' must be a string or null.")
                config = body.get("config", task.config)
                if config is not None and not isinstance(config, (str, dict)):
                    abort_problem(422, "Invalid config", "'config' must be a JSON object, string or null.")
                normalized = validate_task_payload(s, {
                    "type": task.type,
                    "target": target,
                    "target_value": body.get("target_value", task.target_value),
                    "config": config,
                })
                if "config" in body and task.config:
                    normalized["config"] = _keep_system_markers(
                        task.config, normalized["config"])
                task.target = normalized["target"]
                task.target_value = normalized["target_value"]
                task.config = normalized["config"]
            if "points" in body:
                from web_api.routes.event_task_validation import MAX_TASK_POINTS

                points = body.get("points")
                if (not isinstance(points, int) or isinstance(points, bool)
                        or not (0 <= points <= MAX_TASK_POINTS)):
                    abort_problem(
                        422, "Invalid points",
                        f"'points' must be an integer between 0 and {MAX_TASK_POINTS:,}.",
                    )
                task.points = points
            if "requires_confirmation" in body:
                task.requires_confirmation = bool(body.get("requires_confirmation"))
            if "set_aside" in body:
                # web188a: parked in the designers' holding area; a board-game
                # difficulty tile never draws it (suggestion #284).
                if not isinstance(body.get("set_aside"), bool):
                    abort_problem(422, "Invalid set_aside", "'set_aside' must be true or false.")
                task.set_aside = body["set_aside"]
            if "tab" in body:
                # web187a: the event tab this task shows under; null = none.
                from web_api.routes.events import clean_task_tab_or_422

                task.tab = clean_task_tab_or_422(ev, body.get("tab"))
            if "difficulty" in body:
                # Board-game tier (web44a). Null clears it. Per the product
                # brief, editing here also updates the task's library copy
                # ("change it if it already exists") via the save below when
                # visibility is passed, or directly when it isn't.
                diff = body.get("difficulty")
                if diff is not None and diff not in _LIBRARY_DIFFICULTIES:
                    abort_problem(
                        422, "Invalid difficulty",
                        f"difficulty must be one of {list(_LIBRARY_DIFFICULTIES)} or null.",
                    )
                task.difficulty = diff
            # Absent key ⇒ leave the task's library copy untouched (the
            # quick-toggles PATCH single fields); when present, re-save the
            # preset with the chosen publicity.
            visibility = clean_task_visibility(body, default=None)
            if visibility is not None:
                task.visibility = save_task_to_library(s, ev, task, visibility)
            _after_task = {
                "label": task.label, "points": int(task.points or 0),
                "target": task.target, "target_value": task.target_value,
                "visibility": task.visibility,
                "config": task.config or None,
                "requires_confirmation": bool(task.requires_confirmation),
                "tab": getattr(task, "tab", None),
                "set_aside": bool(getattr(task, "set_aside", False)),
            }

            # ── Live-edit retroactivity (web68a) ─────────────────────────────
            # A scoring-affecting edit on an ACTIVE event with recorded rows
            # must say what happens to the past: "recompute" re-folds every
            # (task, team) rollup against the new goal/points (awarding AND
            # revoking); "keep" leaves recorded state alone and applies
            # forward-only. Forward-only kinds (manual types, board-game) have
            # no recomputable ledger, so no choice is demanded there.
            def _scoring_config(raw):
                # Notification-only config keys don't drive scoring — a
                # progress_notify change alone must not demand a retro choice.
                try:
                    cfg = json.loads(raw) if raw else None
                except (TypeError, ValueError):
                    return raw
                if not isinstance(cfg, dict):
                    return raw
                cfg.pop("progress_notify", None)
                cfg.pop("position", None)  # Loot Sweep display order
                return json.dumps(cfg, sort_keys=True) if cfg else None

            scoring_affecting = any(
                _before_task[k] != _after_task[k]
                for k in ("target", "target_value", "points")
            ) or _scoring_config(_before_task["config"]) != _scoring_config(_after_task["config"])
            forward_only = (
                task.type in ("custom", "ehp_target", "ehb_target")
                or (getattr(ev, "kind", None) or "standard") == "board_game"
            )
            recompute_summary = None
            if scoring_affecting and _effective_status(ev) == "active":
                has_rows = (
                    s.query(EventProgress.id)
                    .filter(EventProgress.task_id == task.id).first() is not None
                    or s.query(EventCompletion.id)
                    .filter(EventCompletion.task_id == task.id,
                            EventCompletion.status.in_(APPLIED_STATUSES))
                    .first() is not None
                )
                if retro == "recompute" and forward_only:
                    abort_problem(
                        422, "Cannot recompute",
                        "This task type has no automatic progress to recompute "
                        "— the change applies going forward only.",
                        extra={"code": "forward_only"})
                if has_rows and not forward_only and retro is None:
                    abort_problem(
                        422, "Retro choice required",
                        "This change affects recorded progress on a live event. "
                        "Pass retro='recompute' to re-score existing progress "
                        "against the new goal, or retro='keep' to leave it and "
                        "apply the change going forward.",
                        extra={"code": "retro_required"})
                if has_rows and retro == "recompute":
                    s.flush()  # the engine re-reads the task row post-edit
                    recompute_summary = _engine().recompute_task_rollups(
                        s, ev, task, old_points=_before_task["points"],
                        # Laps a repeatable task already paid are counted
                        # against the goal + repeat setting they were paid under.
                        old_task={"type": task.type,
                                  "target_value": _before_task["target_value"],
                                  "config": _before_task["config"]},
                        # A flipped "Gold rings count as vestiges" switch also
                        # takes back (or restores) the ring credits themselves.
                        rescreen_vestige_rings=(
                            vestige_rings.rings_count(_before_task["config"])
                            != vestige_rings.rings_count(_after_task["config"])),
                        # Same for "Duplicate pets count": the duplicate-pet
                        # credits themselves are taken back or restored.
                        rescreen_duplicate_pets=(
                            duplicate_pets.duplicates_count(task.type, _before_task["config"])
                            != duplicate_pets.duplicates_count(task.type, _after_task["config"])))

            from utils import task_repeat

            ev_kind = getattr(ev, "kind", None) or "standard"
            repeat_flags = None
            if (scoring_affecting and _effective_status(ev) == "active"
                    and recompute_summary is None and not forward_only
                    and task_repeat.repeat_cap(task.type, _before_task["config"],
                                               event_kind=ev_kind)
                    != task_repeat.repeat_cap(task.type, task.config,
                                              event_kind=ev_kind)):
                # "keep" leaves scores alone, but a flipped repeat setting must
                # still move the completed flags: a task just made repeatable
                # would otherwise stay shut at its first completion.
                repeat_flags = _engine().sync_repeat_flags(
                    s, ev, task, {"type": task.type,
                                  "target_value": _before_task["target_value"],
                                  "config": _before_task["config"]}) or None

            if _after_task != _before_task:
                # Record the edit — and, on a live event, the maker's retro
                # choice + per-team score deltas — so the audit log can explain
                # any task's point total (web57a/web68a).
                after_payload = dict(_after_task)
                if scoring_affecting and _effective_status(ev) == "active":
                    after_payload["retro"] = retro or (
                        "forward_only" if forward_only else "none")
                if repeat_flags:
                    after_payload["repeat_flags"] = repeat_flags
                if recompute_summary is not None:
                    after_payload["recompute"] = recompute_summary["teams"]
                    if recompute_summary.get("vestige_rings"):
                        after_payload["vestige_rings"] = recompute_summary["vestige_rings"]
                    if recompute_summary.get("duplicate_pets"):
                        after_payload["duplicate_pets"] = recompute_summary["duplicate_pets"]
                s.add(AuditLog(
                    actor_user_id=user_id, group_id=ev.group_id, event_id=event_id,
                    action="event.task.update",
                    target=f"web_event_tasks.{task.id}",
                    before=json.dumps(_before_task),
                    after=json.dumps(after_payload, default=str),
                ))
            s.commit()
            payload = {
                "id": task.id,
                "type": task.type,
                "label": task.label,
                "target": task.target or None,
                "target_value": task.target_value,
                "points": int(task.points or 0),
                "requires_confirmation": bool(task.requires_confirmation),
                "visibility": task.visibility or "public",
                "config": task.config or None,
                "set_aside": bool(getattr(task, "set_aside", False)),
            }
            if recompute_summary is not None:
                payload["recompute"] = recompute_summary
            return payload

    payload = await asyncio.to_thread(_apply)
    _bump(event_id)
    return private_no_store(jsonify(payload))


# --------------------------------------------------------------------------- #
# Bingo board designer (Task 20)
# --------------------------------------------------------------------------- #
# Marker merged into auto-created tasks' config JSON so a later board replace
# can tell designer-created tasks (safe to garbage-collect once orphaned)
# from hand-added ones.
@event_admin_bp.put("/events/<int:event_id>/loot-sweep/order")
async def reorder_loot_sweep_sets(event_id: int):
    """Set the order a Loot Sweep event's sets read in, on the board and in the
    manager. Body ``{"task_ids": [...]}``: listed sets first, any left out keep
    their relative order after them. Display only, so it is allowed on a live
    event; an ended event is a frozen record."""
    from web_api import loot_sweep_order

    user_id = current_user_id()
    body = await json_body()
    raw_ids = body.get("task_ids")
    if (not isinstance(raw_ids, list) or len(raw_ids) > 1000
            or not all(isinstance(i, int) and not isinstance(i, bool) for i in raw_ids)):
        abort_problem(422, "Invalid task_ids", "'task_ids' must be a list of task ids.")

    def _apply():
        with db_session() as s:
            ev = _load_event_or_404(s, event_id)
            _assert_event_admin(s, user_id, ev)
            _assert_event_not_past(ev)
            tasks = (s.query(EventTask)
                     .filter(EventTask.event_id == event_id, EventTask.type == "loot_sweep")
                     .all())
            known = {t.id for t in tasks}
            stray = [i for i in raw_ids if i not in known]
            if stray:
                abort_problem(422, "Unknown sets",
                              f"Not Loot Sweep sets in this event: {stray[:10]}.")
            new_order = loot_sweep_order.reorder(tasks, raw_ids)
            for i, task in enumerate(new_order):
                if loot_sweep_order.position_of(task.config) != i:
                    task.config = loot_sweep_order.with_position(task.config, i)
            s.commit()
            return [t.id for t in new_order]

    order = await asyncio.to_thread(_apply)
    _bump(event_id)
    return private_no_store(jsonify({"task_ids": order}))


_BINGO_AUTO_KEY = "bingo_auto"

# Keys services/boardgame_engine._materialize_instance stamps on a team's
# per-landing copy of a pool task. ``board_instance`` is what keeps the copy
# OUT of the draw pool (_task_pool); without it the copy becomes a second pool
# entry and doubles that task's odds. Seen live 2026-09-26 (event 81): an
# admin edit of a team's current task stripped them.
_BOARD_INSTANCE_KEYS = ("board_instance", "source_task_id", "team_id", "turn",
                        "tile_idx")


def _keep_system_markers(old_raw, new_raw):
    """Carry system-owned markers from a task's stored config onto the
    replacement config the task form sent (the form never echoes them):
    the bingo designer's auto-created marker, and a board-game instance's
    identity keys. Returns the config JSON to store."""
    try:
        old_cfg = json.loads(old_raw) if old_raw else None
    except (TypeError, ValueError):
        return new_raw
    if not isinstance(old_cfg, dict):
        return new_raw
    keys = []
    if old_cfg.get(_BINGO_AUTO_KEY):
        keys.append(_BINGO_AUTO_KEY)
    if old_cfg.get("board_instance"):
        keys.extend(k for k in _BOARD_INSTANCE_KEYS if k in old_cfg)
    # A Loot Sweep set's place on the board (web_api.loot_sweep_order).
    if "position" in old_cfg:
        keys.append("position")
    if not keys:
        return new_raw
    try:
        new_cfg = json.loads(new_raw) if new_raw else {}
    except (TypeError, ValueError):
        return new_raw
    if not isinstance(new_cfg, dict):
        return new_raw
    missing = [k for k in keys if k not in new_cfg]
    if not missing:
        return new_raw
    for k in missing:
        new_cfg[k] = old_cfg[k]
    return json.dumps(new_cfg)


def _assert_board_editable(ev) -> None:
    """409 unless the board is still editable.

    Task 21 (explicit lifecycle) hasn't landed — today create_event sets
    status='active' immediately, so "draft only" would lock every board.
    Until then the gate is "not started": draft, or never explicitly
    activated and the scheduled start (if any) is still in the future.
    Task 21's explicit activation naturally tightens this to draft-only.

    Board-game (dice) layouts keep this strict lock even with live edits
    enabled (web68a): piece positions FK the tiles, so replacing the layout
    mid-game would strand pieces. Board *settings* stay live-tunable.
    """
    if ev.status == "draft":
        return
    if ev.activated_at is None and (ev.starts_at is None or ev.starts_at > datetime.now()):
        return
    abort_problem(
        409, "Event has started",
        "The bingo board is locked once the event starts.",
    )


def _assert_bingo_board_editable(ev) -> None:
    """The bingo-board variant of :func:`_assert_board_editable` (web68a):
    the per-event ``allow_live_edits`` toggle unlocks the board while the
    event is ACTIVE. The live-replace path already reconciles cell
    completions and line/blackout bonuses (``reconcile_bingo_bonuses``), so a
    mid-event board change keeps scores honest. Past events stay locked —
    frozen records."""
    if _effective_status(ev) == "active" and bool(getattr(ev, "allow_live_edits", False)):
        return
    _assert_board_editable(ev)


def _merged_auto_config(raw) -> str:
    """Task config JSON with the designer's auto-created marker merged in."""
    config = {}
    if isinstance(raw, dict):
        config = dict(raw)
    elif raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                config = parsed
        except (TypeError, ValueError):
            config = {}
    config[_BINGO_AUTO_KEY] = True
    return json.dumps(config)


def _is_auto_created(task: EventTask) -> bool:
    try:
        return bool(json.loads(task.config or "{}").get(_BINGO_AUTO_KEY))
    except (TypeError, ValueError):
        return False


def _task_identity(type_, label, target, target_value, points,
                   requires_confirmation, config) -> tuple:
    """Content identity of a task row for board-save reuse.

    A library pick / inline new task whose every field matches an existing
    task row (the ``bingo_auto`` marker aside) binds that row instead of
    cloning it. Config comparison is key-order/whitespace-insensitive and
    label/target follow the DB's case-insensitive collation."""
    canonical_config = None
    if config:
        if isinstance(config, dict):
            parsed = dict(config)
        else:
            try:
                parsed = json.loads(config)
            except (TypeError, ValueError):
                parsed = None
        if isinstance(parsed, dict):
            parsed.pop(_BINGO_AUTO_KEY, None)
            canonical_config = json.dumps(parsed, sort_keys=True) if parsed else None
        else:
            canonical_config = str(config)
    return (
        type_,
        (label or "").strip()[:255].lower(),
        ((target or "").strip().lower() or None),
        target_value,
        int(points or 0),
        bool(requires_confirmation),
        canonical_config,
    )


def _clean_cell_points(cell: dict):
    points = cell.get("points")
    if points is None:
        return None
    if not isinstance(points, int) or isinstance(points, bool) or points < 0:
        abort_problem(422, "Invalid points", "cell 'points' must be a non-negative integer.")
    return points


def _validate_board_body(body: dict) -> tuple[int, list[dict]]:
    size = body.get("size")
    if not isinstance(size, int) or isinstance(size, bool) or size not in EVENT_BOARD_SIZES:
        abort_problem(
            422, "Invalid size",
            f"size must be one of {list(EVENT_BOARD_SIZES)} (square boards only).",
        )
    cells = body.get("cells")
    if not isinstance(cells, list) or len(cells) != size * size:
        abort_problem(
            422, "Invalid cells",
            f"cells must be a list of exactly {size * size} entries for a "
            f"{size}×{size} board.",
        )
    seen: set[int] = set()
    for cell in cells:
        if not isinstance(cell, dict):
            abort_problem(422, "Invalid cell", "Each cell must be an object.")
        idx = cell.get("idx")
        if not isinstance(idx, int) or isinstance(idx, bool) or not (0 <= idx < size * size):
            abort_problem(
                422, "Invalid cell idx",
                f"cell idx must be an integer in [0, {size * size - 1}].",
            )
        if idx in seen:
            abort_problem(422, "Duplicate cell idx", f"cell idx {idx} appears twice.")
        seen.add(idx)
        bindings = [k for k in ("task_id", "library_item_id", "new_task") if cell.get(k) is not None]
        if len(bindings) > 1:
            abort_problem(
                422, "Ambiguous cell",
                "Each cell takes exactly one of task_id, library_item_id or "
                "new_task — or none of them for a free cell.",
            )
        label = cell.get("label")
        if label is not None and (not isinstance(label, str) or len(label) > 255):
            abort_problem(422, "Invalid label", "cell label must be a string of at most 255 characters.")
        if "task_id" in bindings and not isinstance(cell["task_id"], int):
            abort_problem(422, "Invalid task_id", "cell 'task_id' must be an integer.")
        if "library_item_id" in bindings and not isinstance(cell["library_item_id"], int):
            abort_problem(422, "Invalid library_item_id", "cell 'library_item_id' must be an integer.")
        if "new_task" in bindings:
            nt = cell["new_task"]
            if not isinstance(nt, dict):
                abort_problem(422, "Invalid new_task", "cell 'new_task' must be an object.")
            if nt.get("type") not in EVENT_TASK_TYPES:
                abort_problem(
                    422, "Invalid task type",
                    f"new_task.type must be one of {list(EVENT_TASK_TYPES)}.",
                )
            if not (nt.get("label") or "").strip():
                abort_problem(422, "Invalid new_task", "new_task.label is required.")
        _clean_cell_points(cell)
    return size, cells


@event_admin_bp.put("/events/<int:event_id>/bingo")
async def put_bingo_board(event_id: int):
    """Replace the event's whole bingo board (designer save, Task 20).

    Creates tasks for library picks / inline new tasks — binding an existing
    identical task row instead of inserting a clone next to it — deletes
    auto-created tasks the new board no longer references, sets
    has_bingo/board_size, and — when the event is already live (implicit
    lifecycle) — re-marks the tiles teams had already completed and grants
    free cells to every team immediately.
    """
    user_id = current_user_id()
    body = await json_body()
    size, cells_in = _validate_board_body(body)

    def _apply():
        from web_api.routes.event_task_validation import validate_task_payload

        with db_session() as s:
            ev = _load_event_or_404(s, event_id)
            _assert_event_admin(s, user_id, ev)
            _assert_bingo_board_editable(ev)

            # Resolve library presets up front.
            lib_ids = {c["library_item_id"] for c in cells_in if c.get("library_item_id") is not None}
            presets = {}
            if lib_ids:
                presets = {
                    p.id: p
                    for p in s.query(EventTaskLibraryItem).filter(
                        EventTaskLibraryItem.id.in_(lib_ids),
                        EventTaskLibraryItem.active.is_(True),
                    ).all()
                }
                missing = lib_ids - set(presets)
                if missing:
                    abort_problem(
                        404, "Library item not found",
                        f"No active library item(s) {sorted(missing)}.",
                    )

            # Existing tasks referenced directly must belong to this event.
            ref_ids = {c["task_id"] for c in cells_in if c.get("task_id") is not None}
            event_tasks = s.query(EventTask).filter(
                EventTask.event_id == event_id).all()
            existing_tasks = {t.id: t for t in event_tasks if t.id in ref_ids}
            missing = ref_ids - set(existing_tasks)
            if missing:
                abort_problem(
                    404, "Task not found",
                    f"No task(s) {sorted(missing)} in this event.",
                )

            # Library picks / inline new tasks bind an existing identical task
            # row instead of inserting a clone — cloning left the original
            # orphaned in the task list forever (the engine only matches
            # cell-bound tasks on bingo events). Tasks referenced by task_id
            # cells stay reserved for those cells, and each row binds at most
            # one cell per save.
            reuse_pool: dict[tuple, list] = {}
            for t in event_tasks:
                if t.id in ref_ids:
                    continue
                reuse_pool.setdefault(_task_identity(
                    t.type, t.label, t.target, t.target_value,
                    t.points, t.requires_confirmation, t.config,
                ), []).append(t)
            for candidates in reuse_pool.values():
                # Hand-added originals before designer clones, oldest first,
                # so re-saving an already-polluted board binds the original
                # and lets the garbage collector below drop the clone.
                candidates.sort(key=lambda t: (_is_auto_created(t), t.id))

            def _claim_identical(identity: tuple):
                candidates = reuse_pool.get(identity)
                return candidates.pop(0) if candidates else None

            live_now = (_effective_status(ev) == "active"
                        and (ev.starts_at is None or ev.starts_at <= datetime.now()))

            # Tear down the old board. Pre-start boards have no earned
            # completions; on a live one the marks are rebuilt below from the
            # teams' progress, so only who earned each has to be carried over.
            cell_players = {}
            old_cells = s.query(EventBingoCell).filter(
                EventBingoCell.event_id == event_id).all()
            old_auto_task_ids = set()
            if old_cells:
                old_cell_ids = [c.id for c in old_cells]
                old_task_ids = {c.task_id for c in old_cells if c.task_id is not None}
                if old_task_ids:
                    for t in s.query(EventTask).filter(EventTask.id.in_(old_task_ids)).all():
                        if _is_auto_created(t):
                            old_auto_task_ids.add(t.id)
                if live_now:
                    task_by_cell = {c.id: c.task_id for c in old_cells}
                    cell_players = {
                        (task_by_cell[comp.cell_id], comp.team_id): comp.player_id
                        for comp in s.query(EventBingoCompletion)
                        .filter(EventBingoCompletion.cell_id.in_(old_cell_ids)).all()
                    }
                (s.query(EventBingoCompletion)
                 .filter(EventBingoCompletion.cell_id.in_(old_cell_ids))
                 .delete(synchronize_session=False))
                (s.query(EventBingoCell)
                 .filter(EventBingoCell.event_id == event_id)
                 .delete(synchronize_session=False))

            # Build the new board.
            new_task_ids = set()
            for cell in sorted(cells_in, key=lambda c: c["idx"]):
                task_id = None
                label = (cell.get("label") or "").strip()
                if cell.get("task_id") is not None:
                    task = existing_tasks[cell["task_id"]]
                    task_id = task.id
                    label = label or task.label
                elif cell.get("library_item_id") is not None:
                    preset = presets[cell["library_item_id"]]
                    points = _clean_cell_points(cell)
                    if points is None:
                        points = int(preset.default_points or 0)
                    task = _claim_identical(_task_identity(
                        preset.type, preset.name, preset.target,
                        preset.target_value, points, False, preset.config,
                    ))
                    if task is None:
                        task = EventTask(
                            event_id=event_id,
                            type=preset.type,
                            label=preset.name,
                            target=preset.target,
                            target_value=preset.target_value,
                            points=points,
                            requires_confirmation=False,
                            config=_merged_auto_config(preset.config),
                        )
                        s.add(task)
                        s.flush()
                    task_id = task.id
                    label = label or preset.name
                elif cell.get("new_task") is not None:
                    nt = cell["new_task"]
                    points = nt.get("points", 0)
                    if not isinstance(points, int) or isinstance(points, bool) or points < 0:
                        abort_problem(422, "Invalid points", "new_task.points must be a non-negative integer.")
                    visibility = clean_task_visibility(nt)
                    normalized = validate_task_payload(s, nt)
                    task = _claim_identical(_task_identity(
                        nt["type"], nt["label"], normalized["target"],
                        normalized["target_value"], points,
                        bool(nt.get("requires_confirmation")), normalized["config"],
                    ))
                    if task is None:
                        task = EventTask(
                            event_id=event_id,
                            type=nt["type"],
                            label=nt["label"].strip()[:255],
                            target=normalized["target"],
                            target_value=normalized["target_value"],
                            points=points,
                            requires_confirmation=bool(nt.get("requires_confirmation")),
                            visibility=visibility,
                            config=_merged_auto_config(normalized["config"]),
                        )
                        s.add(task)
                        task.visibility = save_task_to_library(s, ev, task, visibility)
                        s.flush()
                    task_id = task.id
                    label = label or task.label
                else:
                    label = label or "Free space"
                if task_id is not None:
                    new_task_ids.add(task_id)
                s.add(EventBingoCell(
                    event_id=event_id, idx=cell["idx"],
                    label=label[:255], task_id=task_id,
                ))

            # Garbage-collect designer-created tasks the board dropped —
            # but never ones that already accrued ledger rows.
            orphaned = old_auto_task_ids - new_task_ids
            for task_id in sorted(orphaned):
                has_ledger = (s.query(EventCompletion.id)
                              .filter(EventCompletion.task_id == task_id)
                              .first())
                if has_ledger:
                    continue
                (s.query(EventProgress)
                 .filter(EventProgress.task_id == task_id)
                 .delete(synchronize_session=False))
                (s.query(EventTask)
                 .filter(EventTask.id == task_id, EventTask.event_id == event_id)
                 .delete(synchronize_session=False))

            ev.has_bingo = True
            ev.board_size = size
            # Keep the game-format dimension consistent (web43a): saving a
            # bingo board makes this a bingo event unless it's already a
            # richer kind (board_game keeps its kind).
            if (getattr(ev, "kind", None) or "standard") == "standard":
                ev.kind = "bingo"
            s.flush()

            # Free cells complete for every team "at activation". With the
            # implicit lifecycle an event without a future start is already
            # live the moment its board is saved — grant right away. Task 21
            # moves this to the explicit activation action.
            if live_now:
                # Before anything evaluates bonuses: an unmarked tile reads
                # as a broken line and would take its points back (bug #296).
                _engine().restore_completed_cells(s, ev, cell_players)
                _engine().grant_free_cells(s, ev)
                # A live replace can invalidate previously-awarded bonuses
                # (or instantly satisfy new all-free lines) — re-derive them.
                _engine().reconcile_bingo_bonuses(s, ev)

            s.add(AuditLog(
                actor_user_id=user_id,
                group_id=ev.group_id,
                event_id=ev.id,
                action="event.bingo.replace",
                target=f"web_events.{event_id}.bingo",
                before=None,
                after=json.dumps({"size": size, "tasks": sorted(new_task_ids)}),
            ))
            s.commit()
            return _detail(s, ev, viewer_id=user_id)["bingo"]

    payload = await asyncio.to_thread(_apply)
    _bump(event_id)
    return private_no_store(jsonify(payload))


# --------------------------------------------------------------------------- #
# Task library (Task 20 designer picker)
# --------------------------------------------------------------------------- #
_LIBRARY_PAGE_SIZE = 50


def _admin_group_ids(s, user_id: int, manage_ids) -> set[int]:
    """Group ids the user administers: explicit web grants plus groups whose
    linked Discord guild they can manage. Drives which private library rows
    they may see."""
    from db import Group

    gids = {
        gid
        for (gid,) in s.query(GroupAdmin.group_id).filter(GroupAdmin.user_id == user_id).all()
    }
    if manage_ids:
        gids |= {
            gid
            for (gid,) in s.query(Group.group_id)
            .filter(Group.guild_id.in_([str(g) for g in manage_ids]))
            .all()
        }
    # Event managers (web64a) are deliberately not admins in resolve_group_role,
    # so every event route has to admit them explicitly — and this one didn't,
    # which 403'd the task-preset picker for exactly the role built to use it.
    from web_api.deps import event_manager_group_ids

    gids |= event_manager_group_ids(s, user_id)
    return gids


@event_admin_bp.get("/event-task-library")
async def list_task_library():
    """Task presets for the pickers: curated seeds and group-saved tasks.
    Read access for any signed-in group admin (or superadmin). Public rows
    are site-wide; private rows only show to admins of the owning group."""
    user_id = current_user_id()
    query = (request.args.get("query") or "").strip()
    type_filter = (request.args.get("type") or "").strip()
    if type_filter and type_filter not in EVENT_TASK_TYPES:
        abort_problem(
            422, "Invalid type",
            f"type must be one of {list(EVENT_TASK_TYPES)}.",
        )
    # Board-game tier filter (web44a difficulty). Board events roll their
    # tiles from per-tier task pools, so "show me the hard ones" is how a
    # board is stocked — filtering client-side over a 50-row page could not
    # answer it.
    difficulty_filter = (request.args.get("difficulty") or "").strip()
    if difficulty_filter and difficulty_filter not in _LIBRARY_DIFFICULTIES:
        abort_problem(
            422, "Invalid difficulty",
            f"difficulty must be one of {list(_LIBRARY_DIFFICULTIES)}.",
        )
    try:
        page = max(int(request.args.get("page") or 1), 1)
    except (TypeError, ValueError):
        page = 1
    # "Our clan's tasks" (suggestion #284): only rows saved by this group,
    # public or private. Admins of that group (or staff) only.
    owner_raw = (request.args.get("group_id") or "").strip()
    owner_gid = None
    if owner_raw:
        try:
            owner_gid = int(owner_raw)
        except ValueError:
            abort_problem(422, "Invalid group_id", "group_id must be an integer.")

    manage_ids = manageable_guild_ids(user_id)

    def _load():
        from sqlalchemy import or_ as sa_or

        with db_session() as s:
            user = load_user(s, user_id)
            from web_api.deps import is_developer

            superadmin = is_developer(user)  # staff view: all rows
            admin_gids: set[int] = set()
            if not superadmin:
                admin_gids = _admin_group_ids(s, user_id, manage_ids)
                # "Any group admin": an explicit web grant or MANAGE_GUILD on
                # any linked guild qualifies.
                if not admin_gids and not manage_ids:
                    abort_problem(403, "Forbidden", "Event admins only.")
            if (owner_gid is not None and not superadmin
                    and owner_gid not in admin_gids):
                abort_problem(403, "Forbidden",
                              "Only that clan's admins can list its saved tasks.")
            q = s.query(EventTaskLibraryItem).filter(
                EventTaskLibraryItem.active.is_(True))
            if not superadmin:
                visible = [EventTaskLibraryItem.visibility == "public"]
                if admin_gids:
                    visible.append(EventTaskLibraryItem.group_id.in_(sorted(admin_gids)))
                q = q.filter(sa_or(*visible))
            if owner_gid is not None:
                q = q.filter(EventTaskLibraryItem.group_id == owner_gid)
            if query:
                like = f"%{query}%"
                q = q.filter(EventTaskLibraryItem.name.like(like)
                             | EventTaskLibraryItem.description.like(like))
            if type_filter:
                q = q.filter(EventTaskLibraryItem.type == type_filter)
            if difficulty_filter:
                q = q.filter(EventTaskLibraryItem.difficulty == difficulty_filter)
            rows = (q.order_by(EventTaskLibraryItem.name.asc())
                    .offset((page - 1) * _LIBRARY_PAGE_SIZE)
                    .limit(_LIBRARY_PAGE_SIZE)
                    .all())
            # Per-tier availability, so the bulk-preload UI can show "12 easy /
            # 30 medium / …" without paging the whole library client-side. Same
            # visibility + search filters, minus the difficulty one.
            counts = dict(
                q.with_entities(EventTaskLibraryItem.difficulty,
                                func.count(EventTaskLibraryItem.id))
                .group_by(EventTaskLibraryItem.difficulty).all()
            ) if not difficulty_filter else {}
            return {
                "items": [_library_row(r) for r in rows],
                "difficulty_counts": {d: int(counts.get(d, 0))
                                      for d in _LIBRARY_DIFFICULTIES},
                "untiered": int(counts.get(None, 0)),
            }

    payload = await asyncio.to_thread(_load)
    # Back-compat: callers that predate the envelope get the bare array they
    # have always parsed; the envelope is opt-in via ?envelope=1.
    if (request.args.get("envelope") or "").strip() not in ("1", "true"):
        return private_no_store(jsonify(payload["items"]))
    return private_no_store(jsonify(payload))


def _library_row(r: EventTaskLibraryItem) -> dict:
    return {
        "id": r.id,
        "name": r.name,
        "description": r.description,
        "type": r.type,
        "target": r.target,
        "target_value": r.target_value,
        "default_points": int(r.default_points or 0),
        "difficulty": r.difficulty,
        "config": r.config,
        "source": r.source,
        "group_id": r.group_id,
        "visibility": r.visibility or "public",
    }


# --------------------------------------------------------------------------- #
# Task-library management (superadmin CP)
# --------------------------------------------------------------------------- #
# The library's read side above is shared with every group admin; writes are
# site-staff only — curated presets and globally-public rows shape every
# clan's pickers, so they're managed from /admin. Goal fields go through the
# same validate_task_payload as event tasks: a preset that saves is a preset
# that instantiates.

_LIBRARY_DIFFICULTIES = ("air", "water", "earth", "fire")


def _assert_library_admin(s, user_id: int) -> None:
    # Developers (and superadmins) manage the curated library; every
    # create/update/delete below writes an AuditLog row with the actor.
    from web_api.deps import assert_developer

    assert_developer(load_user(s, user_id))


def _clean_library_name(body: dict, *, required: bool) -> str | None:
    if "name" not in body and not required:
        return None
    name = (str(body.get("name") or "")).strip()
    if not (1 <= len(name) <= 120):
        abort_problem(422, "Invalid name", "Preset name must be 1–120 characters.")
    return name


def _clean_library_fields(body: dict) -> dict:
    """Validated non-goal fields present in ``body`` (absent = unchanged)."""
    out: dict = {}
    if "description" in body:
        description = body.get("description")
        if description is not None and not isinstance(description, str):
            abort_problem(422, "Invalid description", "description must be a string or null.")
        out["description"] = (description or "").strip()[:2000] or None
    if "default_points" in body:
        points = body.get("default_points")
        if not isinstance(points, int) or isinstance(points, bool) or points < 0:
            abort_problem(422, "Invalid default_points",
                          "'default_points' must be a non-negative integer.")
        out["default_points"] = points
    if "difficulty" in body:
        difficulty = body.get("difficulty")
        if difficulty is not None and difficulty not in _LIBRARY_DIFFICULTIES:
            abort_problem(422, "Invalid difficulty",
                          f"difficulty must be one of {list(_LIBRARY_DIFFICULTIES)} or null.")
        out["difficulty"] = difficulty
    visibility = clean_task_visibility(body, default=None)
    if visibility is not None:
        out["visibility"] = visibility
    return out


def _validated_library_goal(s, ttype: str, body: dict, row: EventTaskLibraryItem | None) -> dict:
    """Merged + revalidated target/target_value/config for a library write."""
    from web_api.routes.event_task_validation import validate_task_payload

    target = body.get("target", row.target if row else None)
    if target is not None and not isinstance(target, str):
        abort_problem(422, "Invalid target", "'target' must be a string or null.")
    config = body.get("config", row.config if row else None)
    if config is not None and not isinstance(config, (str, dict)):
        abort_problem(422, "Invalid config", "'config' must be a JSON object, string or null.")
    normalized = validate_task_payload(s, {
        "type": ttype,
        "target": target,
        "target_value": body.get("target_value", row.target_value if row else None),
        "config": config,
    })
    return normalized


def _assert_library_name_free(s, name: str, *, source: str, group_id, exclude_id=None) -> None:
    """The (name, source, group_id) unique index, surfaced as a 409 instead of
    an opaque IntegrityError."""
    group_match = (
        EventTaskLibraryItem.group_id == group_id
        if group_id is not None
        else EventTaskLibraryItem.group_id.is_(None)
    )
    q = s.query(EventTaskLibraryItem.id).filter(
        EventTaskLibraryItem.source == source,
        group_match,
        EventTaskLibraryItem.name == name,
    )
    if exclude_id is not None:
        q = q.filter(EventTaskLibraryItem.id != exclude_id)
    if q.first() is not None:
        abort_problem(409, "Name taken", f"A preset named '{name}' already exists.")


@event_admin_bp.post("/event-task-library")
async def create_task_library_item():
    """Create a curated preset (site-wide, ``source='curated'``)."""
    user_id = current_user_id()
    body = await json_body()
    name = _clean_library_name(body, required=True)
    ttype = body.get("type")
    if ttype not in EVENT_TASK_TYPES:
        abort_problem(422, "Invalid task type", f"type must be one of {list(EVENT_TASK_TYPES)}.")
    fields = _clean_library_fields(body)

    def _apply():
        with db_session() as s:
            _assert_library_admin(s, user_id)
            normalized = _validated_library_goal(s, ttype, body, None)
            _assert_library_name_free(s, name, source="curated", group_id=None)
            row = EventTaskLibraryItem(
                name=name,
                type=ttype,
                target=normalized["target"],
                target_value=normalized["target_value"],
                config=normalized["config"],
                source="curated",
                group_id=None,
                default_points=fields.get("default_points", 0),
                description=fields.get("description"),
                difficulty=fields.get("difficulty"),
                visibility=fields.get("visibility", "public"),
                active=True,
            )
            s.add(row)
            s.flush()
            s.add(AuditLog(
                actor_user_id=user_id,
                group_id=None,
                action="event.library.create",
                target=f"web_event_task_library.{row.id}",
                before=None,
                after=json.dumps(_library_row(row)),
            ))
            s.commit()
            return _library_row(row)

    payload = await asyncio.to_thread(_apply)
    return private_no_store(jsonify(payload))


@event_admin_bp.patch("/event-task-library/<int:item_id>")
async def update_task_library_item(item_id: int):
    """Edit any preset — curated seeds and group-saved rows alike (absent keys
    are left unchanged). Changing goal fields (target/target_value/config, or
    type) revalidates the whole goal."""
    user_id = current_user_id()
    body = await json_body()
    name = _clean_library_name(body, required=False)
    ttype = body.get("type")
    if ttype is not None and ttype not in EVENT_TASK_TYPES:
        abort_problem(422, "Invalid task type", f"type must be one of {list(EVENT_TASK_TYPES)}.")
    fields = _clean_library_fields(body)

    def _apply():
        with db_session() as s:
            _assert_library_admin(s, user_id)
            row = (
                s.query(EventTaskLibraryItem)
                .filter(EventTaskLibraryItem.id == item_id,
                        EventTaskLibraryItem.active.is_(True))
                .first()
            )
            if row is None:
                abort_problem(404, "Preset not found", f"No task-library item {item_id}.")
            before = _library_row(row)
            if name is not None and name != row.name:
                _assert_library_name_free(
                    s, name, source=row.source, group_id=row.group_id, exclude_id=row.id,
                )
                row.name = name
            if ttype is not None or "target" in body or "target_value" in body or "config" in body:
                new_type = ttype or row.type
                normalized = _validated_library_goal(s, new_type, body, row)
                row.type = new_type
                row.target = normalized["target"]
                row.target_value = normalized["target_value"]
                row.config = normalized["config"]
            for key, value in fields.items():
                setattr(row, key, value)
            after = _library_row(row)
            if after != before:
                s.add(AuditLog(
                    actor_user_id=user_id,
                    group_id=row.group_id,
                    action="event.library.update",
                    target=f"web_event_task_library.{row.id}",
                    before=json.dumps(before),
                    after=json.dumps(after),
                ))
            s.commit()
            return after

    payload = await asyncio.to_thread(_apply)
    return private_no_store(jsonify(payload))


@event_admin_bp.delete("/event-task-library/<int:item_id>")
async def delete_task_library_item(item_id: int):
    """Soft-delete (active=false): the preset leaves every picker, but tasks
    already copied into events are their own rows and are untouched."""
    user_id = current_user_id()

    def _apply():
        with db_session() as s:
            _assert_library_admin(s, user_id)
            row = (
                s.query(EventTaskLibraryItem)
                .filter(EventTaskLibraryItem.id == item_id,
                        EventTaskLibraryItem.active.is_(True))
                .first()
            )
            if row is None:
                abort_problem(404, "Preset not found", f"No task-library item {item_id}.")
            row.active = False
            s.add(AuditLog(
                actor_user_id=user_id,
                group_id=row.group_id,
                action="event.library.delete",
                target=f"web_event_task_library.{row.id}",
                before=json.dumps(_library_row(row)),
                after=None,
            ))
            s.commit()

    await asyncio.to_thread(_apply)
    return private_no_store(jsonify({"ok": True}))
