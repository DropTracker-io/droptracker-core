"""Task 14 — events system (+ Task 16 team membership & formation modes).

Public reads:
  GET /api/v1/events?groupId=&status=active|past   -> EventSummary[]
  GET /api/v1/events/{id}                            -> EventDetail

Player-facing (session required; Task 16, PRD D4/D10):
  POST /api/v1/events/{id}/join   { player_id, team_id?, join_code? } -> { team_id }
  POST /api/v1/events/{id}/leave  { player_id }                        -> { ok }

Admin writes (session + group admin of events.group_id, or superadmin for
global events where group_id is NULL):
  POST   /api/v1/events                    { EventInput }     -> { id }  (status: draft)
  PATCH  /api/v1/events/{id}                { partial }        -> EventDetail
  POST   /api/v1/events/{id}/activate                          -> EventDetail  (Task 21)
  POST   /api/v1/events/{id}/end                               -> EventDetail  (Task 21)
  POST   /api/v1/events/{id}/tasks          { EventTaskInput } -> { id }
  DELETE /api/v1/events/{id}/tasks/{taskId}                    -> { ok }
  GET    /api/v1/events/meta/items?q=       -> [{ id, name, tracked }]  (task-form autocomplete)
  GET    /api/v1/events/meta/npcs?q=        -> [{ id, name }]
  GET    /api/v1/events/meta/resolve?kind=item|npc&names=a|b -> [{ id, name }]
  GET    /api/v1/events/meta/item-sources?items=a|b -> [{ item_name, item_id, total, npcs:[{npc_id,name,icon_url,rarity,tracked,...}] }]
  GET    /api/v1/events/{id}/players        -> event-wide player contribution leaderboard
  GET    /api/v1/events/{id}/players/{playerId} -> one player's items/tasks/activity
  GET    /api/v1/events/{id}/teams          -> standings rollup (items/GP/contributors per team)
  GET    /api/v1/events/{id}/teams/{teamId}/contributions -> paginated submission log (w/ proof)
  POST   /api/v1/events/{id}/teams          { EventTeamInput } -> { id }
  POST   /api/v1/events/{id}/teams/{teamId}/members   { player_id } -> { ok }
  POST   /api/v1/events/{id}/teams/{teamId}/members/bulk { names } -> { added, skipped }
  DELETE /api/v1/events/{id}/teams/{teamId}/members/{playerId}      -> { ok }

Scores are computed by the submission pipeline (backend-owned), never trusted
from the client; this API only reads computed scores and exposes admin CRUD.

Task 18's verification queue / manual award / revoke / per-task PATCH routes
live in ``web_api/routes/event_admin.py`` (same auth helpers, shared engine).
"""
from __future__ import annotations

import asyncio
import json
import math
import re
from datetime import datetime
from types import SimpleNamespace

from quart import Blueprint, jsonify, request
from sqlalchemy import case, func
from sqlalchemy import or_ as sa_or
from sqlalchemy.exc import IntegrityError

from utils.event_window import hidden_before_start

from db import (
    AuditLog,
    Event,
    EventBingoCell,
    EventBingoCompletion,
    EventCompletion,
    EventGroup,
    EventLeaderVote,
    EventPlayerPoints,
    EventProgress,
    EventGuest,
    EventSignup,
    EventSignupMessage,
    EventTask,
    EventTeam,
    EventTeamMember,
    COMPETITION_EVENT_KINDS,
    EventCompetition,
    EVENT_DISCORD_POLICIES,
    EVENT_FORMATION_MODES,
    EVENT_KINDS,
    EVENT_SELF_SIGNUP_MODES,
    EVENT_MODES,
    EVENT_PING_KEYS,
    EVENT_SUBMISSION_POLICIES,
    EVENT_TASK_DIFFICULTIES,
    EVENT_TASK_TYPES,
    EVENT_TEAM_ROLES,
    EVENT_TASK_VISIBILITIES,
    EVENT_VISIBILITIES,
    EventTaskLibraryItem,
    Group,
    GroupAdmin,
    Player,
    user_group_association,
)
from utils.format import (normalize_player_display_equivalence, pick_player_by_rsn,
                          rsn_contains)
from web_api.common import (abort_problem, db_session, hidden_player_ids, money,
                            parse_page, player_month_totals, private_no_store,
                            score_num, with_cache_headers)
from web_api.event_loot import loot_gp_by_player
from web_api import event_task_tabs
from web_api.event_scope import (capacity_problem, clan_roster_locked, is_staff_hosted,
                                 roster_limits, validate_roster_limits)
from web_api.event_players import (
    count_contributions,
    is_metric_task,
    norm_item_name,
    rank_players,
    task_contributions,
    top_items,
)
from web_api.task_tiles import (MAX_TILE_ICONS, build_tile, spec_names,
                                tile_spec)
from web_api.deps import (
    assert_group_permission,
    assert_event_editor,
    assert_group_admin,
    assert_group_entitlement,
    assert_superadmin,
    current_user_id,
    is_event_manager,
    is_superadmin,
    json_body,
    load_user,
    manageable_guild_ids,
    optional_user_id,
    render_token_authorized,
    resolve_group_role,
)

events_bp = Blueprint("v1_events", __name__)

# Group-config key for the standing "Open DropTracker" card's channel.
# Mirrored (not imported) so the unit-test harness, which stubs the whole
# ``services`` package, can exercise this module.
ACTIVITY_LAUNCH_CHANNEL_KEY = "activity_launch_channel"  # == services.activity_launch_core.CHANNEL_KEY


def _ts(dt) -> int | None:
    return int(dt.timestamp()) if dt else None


def _repeat_fields(task, ev, progress_row) -> dict:
    """``completions`` (laps finished) for a repeatable task's progress row —
    utils.task_repeat. Empty for ordinary tasks, so their payload is unchanged."""
    if task is None:
        return {}
    from utils import task_repeat

    kind = getattr(ev, "kind", None) or "standard"
    if not task_repeat.is_repeatable(
            task_repeat.repeat_cap(task.get("type"), task.get("config"), event_kind=kind)):
        return {}
    if progress_row is None:
        return {"completions": 0}
    return {"completions": task_repeat.rollup_completions(
        task.get("type"), task.get("target_value"), task.get("config"), kind,
        progress_row.progress, bool(progress_row.completed))}


def _dt(unix) -> datetime | None:
    if unix is None:
        return None
    try:
        return datetime.fromtimestamp(int(unix))
    except (ValueError, TypeError, OSError):
        return None


def _discord_event_lead(value):
    """Minutes before the start the Discord event is created; None = default.
    Bounds: services/event_scheduled_events (a test keeps them in step)."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or not 5 <= value <= 10080:
        abort_problem(422, "Invalid Discord event time",
                      "The Discord event can be created from 5 minutes to 7 days before the start.")
    return value


def _parse_ping_config(raw) -> str | None:
    """Validate a ``{ping_key: [role ids]}`` object (EVENT_PING_KEYS) and
    return it as the JSON string stored in ``web_events.ping_config`` (None
    when nothing is configured). Role ids travel as strings — JS numbers lose
    precision past 2^53 (same rule as the channel snowflakes)."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        abort_problem(422, "Invalid pings", "'pings' must be an object of ping key -> role id list.")
    out: dict[str, list[str]] = {}
    for key, role_ids in raw.items():
        if key not in EVENT_PING_KEYS:
            abort_problem(
                422, "Invalid ping key",
                f"'{key}' is not one of {list(EVENT_PING_KEYS)}.",
            )
        if role_ids in (None, []):
            continue  # unset this key
        if not isinstance(role_ids, list) or len(role_ids) > 10:
            abort_problem(
                422, "Invalid ping roles",
                f"'pings.{key}' must be a list of at most 10 role ids.",
            )
        clean = []
        for rid in role_ids:
            if isinstance(rid, int) and not isinstance(rid, bool):
                rid = str(rid)
            if not isinstance(rid, str) or not rid.strip().isdigit() or len(rid.strip()) > 32:
                abort_problem(
                    422, "Invalid ping roles",
                    f"'pings.{key}' entries must be Discord role snowflake id strings.",
                )
            clean.append(rid.strip())
        if clean:
            out[key] = clean
    return json.dumps(out) if out else None


def _apply_schedule(s, ev: Event, raw, *, kind: str | None = None) -> None:
    """Validate a client 'schedule' object and rewrite the event's scoring
    windows (web82a). ``None``/``{}`` clears the schedule (continuous event).
    Maps every :class:`ScheduleError` onto a 422 pointing at the wizard's
    schedule step."""
    from services.event_schedule import ScheduleError, apply_schedule, validate_config

    effective_kind = kind or (getattr(ev, "kind", None) or "standard")
    try:
        config = validate_config(raw)
        if config and effective_kind == "board_game":
            # Board-game clocks (turn cooldowns, auto-stall, shop restock) are
            # wall-clock and keep ticking while scoring is closed, so a paused
            # window would penalise teams for not playing. Blocked until those
            # clocks learn to pause.
            raise ScheduleError(
                "Board-game events can't use a recurring schedule yet — their "
                "turn timers keep running between scoring windows.")
        if config and effective_kind == "conquest":
            # Hold-time scoring accrues on the wall clock: tiles would keep
            # paying between windows while nobody can take them back.
            raise ScheduleError(
                "Conquest events can't use a recurring schedule yet: held tiles "
                "would keep scoring between windows.")
        apply_schedule(s, ev, config)
    except ScheduleError as exc:
        abort_problem(422, "Invalid schedule", exc.detail,
                      extra={"code": "invalid_schedule", "target": "dates"})


def _schedule_state(s, ev: Event) -> dict | None:
    """The event's schedule as the frontend consumes it: the stored rule, a
    human summary, the materialized windows, and which one is open now.
    ``None`` for a continuous event."""
    raw = getattr(ev, "schedule_config", None)
    if not raw:
        return None
    from services.event_schedule import (
        current_window,
        describe,
        load_windows,
        next_window,
        parse_config,
    )

    now = datetime.now()
    windows = load_windows(s, ev.id)
    cur = current_window(windows, now)
    nxt = next_window(windows, now)
    return {
        "rule": (parse_config(raw) or {}).get("rule"),
        "tz": "UTC",
        "summary": describe(raw),
        "window_count": len(windows),
        "windows": [{"starts_at": _ts(a), "ends_at": _ts(b)} for a, b in windows],
        "scoring_open": cur is not None,
        "current_window": ({"starts_at": _ts(cur[0]), "ends_at": _ts(cur[1])}
                           if cur else None),
        "next_window": ({"starts_at": _ts(nxt[0]), "ends_at": _ts(nxt[1])}
                        if nxt else None),
    }


def _event_pings(ev: Event) -> dict:
    """Parsed ``ping_config`` ({ping_key: [role ids]}), {} when unset/corrupt."""
    raw = getattr(ev, "ping_config", None)
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except (ValueError, TypeError):
        return {}


def _effective_status(ev: Event) -> str:
    """Explicit status, with one derivation: an active event past its
    scheduled end reads as 'past' even before the scheduler sweep (Task 21)
    flips the row."""
    if ev.status in ("draft", "past"):
        return ev.status
    if ev.ends_at and ev.ends_at < datetime.now():
        return "past"
    return "active"


def _assert_event_not_past(ev: Event) -> None:
    """Structural edits (tasks, teams) are allowed while draft or active but
    blocked once past — an ended event is a frozen record (web68a; mirrors
    ``_assert_roster_open`` for rosters). Mid-event edits stay first-class:
    they propagate to the live matcher via ``_bump`` and, for scoring-affecting
    task changes, carry an explicit ``retro`` choice."""
    if _effective_status(ev) == "past":
        abort_problem(409, "Event has ended",
                      "This event is over — its tasks and teams can no longer be changed.",
                      extra={"code": "event_past"})


# web169a (suggestion #261). Mirrors services.event_partial_points.DISPLAY_MODES
# (services is a stub package in the unit suite, so it is not imported here).
_PARTIAL_DISPLAY_MODES = ("folded", "separate")


def _partial_display(raw) -> str:
    return raw if raw in _PARTIAL_DISPLAY_MODES else "folded"


def _projected_partial(s, ev, team_ids=None) -> dict:
    """``{team_id: points}`` a running event would pay in partial points if it
    ended now. Fails soft to ``{}``: standings must render regardless."""
    if not getattr(ev, "partial_points", False):
        return {}
    try:
        from services.event_partial_points import projected_partial

        return projected_partial(s, ev, team_ids=team_ids) or {}
    except Exception:
        import logging

        logging.getLogger(__name__).exception(
            "projected partial points failed for event %s", getattr(ev, "id", None))
        return {}


def _partial_fields(score, projected: int, display: str) -> dict:
    """A team row's score fields: ``score`` is what standings show and rank by
    (banked + projected when folded), ``score_banked`` what the team has
    actually been paid, ``partial_projected`` the projection on its own."""
    banked = score_num(score)
    if not projected:
        return {"score": banked}
    shown = banked
    if display == "folded":
        total = round(float(score or 0) + projected, 2)
        shown = int(total) if total == int(total) else total
    return {"score": shown, "score_banked": banked, "partial_projected": int(projected)}


def _rank_with_partial(teams: list, projected: dict, display: str) -> list:
    """``teams`` (already score-desc, id-asc) re-ranked on the shown score when
    projected partial points are folded in; unchanged otherwise."""
    if display != "folded" or not projected:
        return teams
    return sorted(teams, key=lambda t: (-(float(t.score or 0) + projected.get(t.id, 0)), t.id))


def _summary(ev: Event) -> dict:
    return {
        "id": ev.id,
        "group_id": ev.group_id,
        "name": ev.name,
        "description": ev.description or None,
        "banner_url": getattr(ev, "banner_url", None) or None,
        "status": _effective_status(ev),
        "visibility": getattr(ev, "visibility", None) or "public",
        "hide_until_start": bool(getattr(ev, "hide_until_start", False)),
        "starts_at": _ts(ev.starts_at),
        "ends_at": _ts(ev.ends_at),
        "has_bingo": bool(ev.has_bingo),
        "mode": getattr(ev, "mode", None) or "standard",
        "kind": getattr(ev, "kind", None) or "standard",
        "formation_mode": ev.formation_mode or "admin_assign",
        "requires_confirmation": bool(ev.requires_confirmation),
        "submission_policy": ev.submission_policy or "all",
        "board_size": int(ev.board_size or 5),
        "bonus_line_points": int(ev.bonus_line_points or 0),
        "bonus_blackout_points": int(ev.bonus_blackout_points or 0),
        "leadership": _leadership(ev),
        "per_group_discord": bool(getattr(ev, "per_group_discord", False)),
        "allow_live_edits": bool(getattr(ev, "allow_live_edits", False)),
        # EHE display gate (web74a) — the value itself, so the manager form can
        # render the current setting. The per-player figures are omitted
        # entirely when it's "admins" and the viewer isn't one.
        "effort_visibility": getattr(ev, "effort_visibility", None) or "public",
        # Board/task display gate (web112a) — the setting itself, for the
        # manager form. What it hides is omitted from the detail payload when
        # it's "admins" and the viewer isn't one (see `tasks_hidden` there).
        "tasks_visibility": getattr(ev, "tasks_visibility", None) or "public",
        # Sign-up window (web70a): the toggle, plus the derived answers the
        # join panel and the sign-up post both read — sign-ups close when the
        # event starts unless allow_late_signups is on.
        "allow_late_signups": bool(getattr(ev, "allow_late_signups", False)),
        # web152a: roster follows the clan; clan-chat team tags in the plugin.
        "roster_clan_sync": bool(getattr(ev, "roster_clan_sync", False)),
        "team_chat_tags": getattr(ev, "team_chat_tags", True) is not False,
        # web156a: unfinished "points from a list" tasks pay their share at the end.
        "partial_points": bool(getattr(ev, "partial_points", False)),
        # web169a (suggestion #261): live standings add the projected partial
        # points to the score ("folded") or show them beside it ("separate").
        "partial_points_display": _partial_display(getattr(ev, "partial_points_display", None)),
        # web187a: tasks split into named tabs on the event page.
        "task_tabs": event_task_tabs.tabs_payload(ev),
        "signups_open": _signups_open(ev),
        "signups_close_at": _ts(_signup_close_at(ev)),
        # Recurring schedule (web82a) — the cheap, query-free half: whether
        # the event scores in windows and the one-line summary. The full
        # window list + open/next state rides on the detail payload
        # (_schedule_state), which costs a query per event.
        "has_schedule": bool(getattr(ev, "schedule_config", None)),
        "schedule_summary": _schedule_summary(ev),
        # Staff-hosted clan-vs-clan (web119a): staff run the event, each clan
        # fields one team of clan_roster_min..clan_roster_max players.
        "staff_hosted": is_staff_hosted(ev),
        "clan_roster_min": getattr(ev, "clan_roster_min", None),
        "clan_roster_max": getattr(ev, "clan_roster_max", None),
        "clan_roster_locked_at_start": bool(
            getattr(ev, "clan_roster_locked_at_start", True)),
        "activated_at": _ts(ev.activated_at),
        "ended_at": _ts(ev.ended_at),
    }


def _schedule_summary(ev: Event) -> str | None:
    raw = getattr(ev, "schedule_config", None)
    if not raw:
        return None
    try:
        from services.event_schedule import describe

        return describe(raw)
    except Exception:
        return None


def _signups_open(ev: Event) -> bool:
    from services.event_signup import signups_closed

    return not hidden_before_start(ev) and signups_closed(ev) is None


def _signup_close_at(ev: Event):
    from services.event_signup import signup_close_at

    return signup_close_at(ev)


def _assert_signups_open(ev: Event) -> None:
    """Self sign-up gate (web70a) — the roster may still be open to admins."""
    from services.event_signup import signups_closed

    reason = signups_closed(ev)
    if reason:
        abort_problem(409, "Sign-ups closed", reason, extra={"code": "signups_closed"})


def _leadership(ev: Event) -> dict:
    """Effective team-leadership config for one event (web48a)."""
    from web_api.event_leadership import effective_leadership

    return effective_leadership(getattr(ev, "leadership_config", None))


def participating_group_ids(s, ev) -> set[int]:
    """Groups whose members/admins the event concerns — the single pivot every
    authorization/eligibility check routes through. Standard/global: the one
    owning group (empty set for global). clan_vs_clan: the *accepted*
    participants (host is seeded accepted at create time), so standard events
    never read ``web_event_groups``."""
    if getattr(ev, "mode", "standard") == "clan_vs_clan":
        rows = (
            s.query(EventGroup.group_id)
            .filter(EventGroup.event_id == ev.id, EventGroup.status == "accepted")
            .all()
        )
        return {gid for (gid,) in rows}
    return {ev.group_id} if ev.group_id else set()


def _is_event_admin(s, viewer_id, ev: Event) -> bool:
    """Whether ``viewer_id`` administers ``ev`` (group owner/admin, or
    superadmin — the only admins of global events). clan_vs_clan: owner/admin
    of any accepted participating clan."""
    if viewer_id is None:
        return False
    user = load_user(s, viewer_id)
    if is_superadmin(user):
        return True
    if is_staff_hosted(ev):
        # web119a: staff own a staff-hosted event outright. Participating
        # clans manage only their own side (_clan_manager_group_ids).
        return False
    if (getattr(ev, "mode", None) or "standard") == "clan_vs_clan":
        mgids = manageable_guild_ids(viewer_id)
        return any(
            resolve_group_role(s, viewer_id, gid, mgids, user=user) in ("owner", "admin")
            or is_event_manager(s, viewer_id, gid)
            for gid in participating_group_ids(s, ev)
        )
    if not ev.group_id:
        return False
    role = resolve_group_role(s, viewer_id, ev.group_id, manageable_guild_ids(viewer_id), user=user)
    # web64a: group event managers administer the group's events too.
    return role in ("owner", "admin") or is_event_manager(s, viewer_id, ev.group_id)


def _clan_manager_group_ids(s, viewer_id, ev: Event) -> set[int]:
    """Accepted participating clans ``viewer_id`` may act for on a
    clan_vs_clan event: owner/admin of the clan, or its event manager.
    Superadmins act for every participant. Empty for other modes."""
    if viewer_id is None or (getattr(ev, "mode", None) or "standard") != "clan_vs_clan":
        return set()
    participants = participating_group_ids(s, ev)
    user = load_user(s, viewer_id)
    if is_superadmin(user):
        return participants
    mgids = manageable_guild_ids(viewer_id)
    return {
        gid for gid in participants
        if resolve_group_role(s, viewer_id, gid, mgids, user=user) in ("owner", "admin")
        or is_event_manager(s, viewer_id, gid)
    }


def _assert_clan_manager(s, user_id, ev: Event, group_id, *, roster: bool = False) -> bool:
    """Gate for a clan's OWN side of an event (web119a). Returns True when the
    caller is acting as event staff/admin, False when as the clan's manager.

    Outside staff-hosted events this is exactly ``_assert_event_admin`` —
    nothing changes for group-hosted events. On a staff-hosted event,
    superadmins pass, and otherwise the caller must manage ``group_id``, an
    accepted participant. ``roster=True`` also applies the start-of-event
    roster lock to clan managers (staff are never locked out)."""
    if not is_staff_hosted(ev):
        _assert_event_admin(s, user_id, ev)
        return True
    if is_superadmin(load_user(s, user_id)):
        return True
    if group_id is None or int(group_id) not in _clan_manager_group_ids(s, user_id, ev):
        abort_problem(403, "Not your clan",
                      "You can only manage the clan you lead in this event.",
                      extra={"code": "not_clan_manager"})
    if roster and clan_roster_locked(ev, _effective_status(ev)):
        abort_problem(409, "Roster locked",
                      "Rosters are locked now that the event has started. "
                      "Contact DropTracker staff if a change is needed.",
                      extra={"code": "clan_roster_locked"})
    return False


def _assert_team_manager(s, user_id, ev: Event, team, *, roster: bool = True) -> bool:
    """``_assert_clan_manager`` for the clan a team represents."""
    return _assert_clan_manager(s, user_id, ev, getattr(team, "group_id", None),
                                roster=roster)


def _manages_team(s, user_id, ev: Event, team) -> bool:
    """Non-raising: event admin, or (staff-hosted) a manager of the clan the
    team represents. No roster-lock check — for leadership and team details."""
    if _is_event_admin(s, user_id, ev):
        return True
    gid = getattr(team, "group_id", None)
    return bool(is_staff_hosted(ev) and gid is not None
                and int(gid) in _clan_manager_group_ids(s, user_id, ev))


def _signup_clan_id(s, ev: Event, player_id: int):
    """The clan a signed-up (or placed) player belongs to on this event: the
    sign-up's clan, else the clan of the team they're on. None if neither."""
    row = (s.query(EventSignup.group_id)
           .filter(EventSignup.event_id == ev.id, EventSignup.player_id == player_id)
           .first())
    if row and row[0] is not None:
        return row[0]
    row = (s.query(EventTeam.group_id)
           .join(EventTeamMember, EventTeamMember.team_id == EventTeam.id)
           .filter(EventTeam.event_id == ev.id, EventTeamMember.player_id == player_id)
           .first())
    return row[0] if row else None


def _team_member_count(s, team_id: int) -> int:
    return (s.query(func.count(EventTeamMember.player_id))
            .filter(EventTeamMember.team_id == team_id).scalar() or 0)


def _assert_roster_capacity(s, ev: Event, team_id: int, player_ids, *,
                            override: bool = False) -> None:
    """Refuse to take a staff-hosted clan's roster past ``clan_roster_max``.
    Players already on this team don't count as additions (a no-op or a
    re-add), and a move from another team only counts against THIS one.
    ``override`` (staff only — the caller checks) skips the limit."""
    if override or not is_staff_hosted(ev):
        return
    pids = {int(p) for p in player_ids}
    if not pids:
        return
    already = {
        pid for (pid,) in s.query(EventTeamMember.player_id)
        .filter(EventTeamMember.team_id == team_id,
                EventTeamMember.player_id.in_(pids)).all()
    }
    problem = capacity_problem(ev, _team_member_count(s, team_id), len(pids - already))
    if problem:
        _, hi = roster_limits(ev)
        abort_problem(409, "Roster full", problem,
                      extra={"code": "roster_full", "max": hi})


def _member_group_ids(s, viewer_id) -> set[int]:
    """Group ids the viewer belongs to: membership rows
    (user_group_association) plus explicit web admin grants (group_admins) —
    the same union the /me groups list reports.

    A membership row may name only the PLAYER (user_id NULL: the clan roster
    sync writes accounts, and a later RSN claim doesn't backfill the user).
    Those count for the viewer through the accounts they own, or a clan's own
    members are refused its private events (bug #262: 330 of Frontier PvM's
    439 rows, 2 of a bingo's 28 players)."""
    if viewer_id is None:
        return set()
    from sqlalchemy import select

    own_players = select(Player.player_id).where(Player.user_id == viewer_id)
    gids = {
        gid
        for (gid,) in s.query(user_group_association.c.group_id)
        .filter(sa_or(user_group_association.c.user_id == viewer_id,
                    user_group_association.c.player_id.in_(own_players)))
        .all()
        if gid is not None
    }
    gids |= {
        gid
        for (gid,) in s.query(GroupAdmin.group_id)
        .filter(GroupAdmin.user_id == viewer_id)
        .all()
    }
    return gids


def _is_restricted(ev: Event) -> bool:
    """Ordinary public drafts still open by link. Sealed drafts are admin-only."""
    return hidden_before_start(ev) or getattr(ev, "visibility", None) == "private"


def _reveal_setting(body):
    value = body.get("hide_until_start", False)
    if not isinstance(value, bool):
        abort_problem(422, "Invalid visibility", "hide_until_start must be a boolean.")
    return value


def _is_unlisted(ev: Event) -> bool:
    """Whether ``ev`` is kept off the PUBLIC events list. Two reasons, one
    answer: it's private (hidden outright), or it's a draft that hasn't
    started — listing every unstarted event would bury the live ones. Unlisted
    is weaker than restricted: a public draft still serves its own page to
    anyone holding the link. Event admins and participating-group members see
    both kinds in their listing regardless."""
    return _effective_status(ev) == "draft" or _is_restricted(ev)


def _can_view_restricted(s, viewer_id, ev: Event) -> bool:
    """Only admins before a requested reveal, then the ordinary clan audience."""
    if _is_event_admin(s, viewer_id, ev):
        return True
    if viewer_id is None or hidden_before_start(ev):
        return False
    return bool(participating_group_ids(s, ev) & _member_group_ids(s, viewer_id))


def _deny_restricted(ev: Event, viewer_id) -> None:
    """Let callers return 404 for unrevealed events, even to signed-in users."""
    if viewer_id is None or hidden_before_start(ev):
        return
    abort_problem(
        403,
        "Event restricted",
        "This event is private and only visible to participants.",
        extra={"code": "event_private"},
    )


def _resolve_icon_ids(s, item_names: set, npc_names: set) -> tuple[dict, dict]:
    """Bulk-resolve normalized item/NPC names to game ids (two queries)."""
    from db import ItemList, NpcList

    item_ids: dict[str, int] = {}
    if item_names:
        # Stack/noted variants share a name — one id per name (min, like the
        # designer's autocomplete). MySQL's ci collation makes IN() match the
        # normalized lowercase keys.
        for item_id, name in (
            s.query(func.min(ItemList.item_id), ItemList.item_name)
            .filter(ItemList.item_name.in_(item_names), ItemList.noted.is_(False))
            .group_by(ItemList.item_name)
            .all()
        ):
            item_ids[" ".join(name.strip().lower().split())] = item_id
        from utils.event_item_names import icon_ids as _event_icon_ids

        item_ids.update(_event_icon_ids(item_names))
    npc_ids: dict[str, int] = {}
    if npc_names:
        for npc_id, name in (
            s.query(func.min(NpcList.npc_id), NpcList.npc_name)
            .filter(NpcList.npc_name.in_(npc_names))
            .group_by(NpcList.npc_name)
            .all()
        ):
            npc_ids[" ".join(name.strip().lower().split())] = npc_id
    return item_ids, npc_ids


def _attach_task_tiles(s, tasks: list[dict], cap: int | None = MAX_TILE_ICONS) -> None:
    """Attach a ``tile`` block (badge + value + resolved icon refs) to each
    serialized task dict. Names across all tasks resolve in two bulk queries
    (items, npcs); unknown names keep ``id: None``. See web_api/task_tiles.py.

    ``cap`` bounds the drawn icons per tile (board-art budget). Single-task
    detail reads pass ``None`` so every requirement is named — a 39-pet task
    must not lose 27 of its pets to the collage limit."""
    specs = [tile_spec(t) for t in tasks]
    item_names: set[str] = set()
    npc_names: set[str] = set()
    for spec in specs:
        items, npcs = spec_names(spec)
        item_names |= items
        npc_names |= npcs

    item_ids, npc_ids = _resolve_icon_ids(s, item_names, npc_names)

    for task, spec in zip(tasks, specs):
        task["tile"] = build_tile(spec, item_ids, npc_ids, cap=cap)


def _detail(s, ev: Event, viewer_id: int | None = None) -> dict:
    base = _summary(ev)
    # Recurring schedule (web82a): the window list + whether scoring is open
    # right now. None for continuous events, so every existing consumer is
    # untouched.
    base["schedule"] = _schedule_state(s, ev)

    # Resolved once: it decides `can_manage` at the bottom and, on an event
    # whose organisers keep the tasks to themselves (web112a), whether this
    # viewer gets them at all.
    is_admin = _is_event_admin(s, viewer_id, ev)
    show_tasks = is_admin or not _tasks_kept_to_admins(ev)
    # Hidden => the tasks, bingo cells and per-task progress below are never
    # computed, so they cannot leak through a stray key; the flag lets the
    # client say why the board is missing rather than show an empty one.
    base["tasks_hidden"] = not show_tasks

    tasks = [
        {
            "id": t.id,
            "type": t.type,
            "label": t.label,
            "target": t.target or None,
            "target_value": t.target_value,
            "points": int(t.points or 0),
            "requires_confirmation": bool(t.requires_confirmation),
            "visibility": t.visibility or "public",
            "difficulty": getattr(t, "difficulty", None),
            # web187a: the event tab this task shows under (null = "Other").
            "tab": getattr(t, "tab", None),
            # web188a: parked in the designers' holding area (not drawn).
            "set_aside": bool(getattr(t, "set_aside", False)),
            # Raw JSON config (item lists, source NPCs) so participants can
            # see exactly which items/NPCs count toward a task.
            "config": t.config or None,
            # SOTW/BOTW race task: managed by the event's Competition
            # settings — task UIs render it read-only/hidden.
            "managed": t.type == "competition",
        }
        for t in (s.query(EventTask).filter(EventTask.event_id == ev.id).all()
                  if show_tasks else [])
    ]
    _attach_task_tiles(s, tasks)

    # SOTW/BOTW: the competition block (config + WOM linkage + participation)
    # so the wizard/manager can resume without a second request. Standings
    # live on GET /events/{id}/competition.
    if (getattr(ev, "kind", None) or "standard") in COMPETITION_EVENT_KINDS:
        from services.competition import CompetitionConfig
        from services.competition_setup import (competition_row,
                                                competition_task,
                                                competition_team,
                                                participation_mode)

        comp_task = competition_task(s, ev.id)
        comp_cfg = CompetitionConfig(comp_task.config if comp_task is not None else None)
        block = _serialize_competition_config(s, comp_cfg, competition_row(s, ev.id))
        if not comp_cfg.is_team_race:
            # Who competes, for an individual race. A team race forms its
            # teams with the event's ordinary formation mode instead.
            block["participation"] = participation_mode(competition_team(s, ev.id))
        block["configured"] = comp_cfg.valid
        base["competition"] = block

    # Id order is load-bearing: the site gives a colorless team the palette
    # entry for its position in this list, and Discord (team channel circle,
    # role color) and the plugin pick the same entry by id ordinal
    # (services.event_team_discord.team_icon_index).
    teams_rows = (s.query(EventTeam).filter(EventTeam.event_id == ev.id)
                  .order_by(EventTeam.id.asc()).all())
    team_names = {tm.id: tm.name for tm in teams_rows}
    team_ids = [tm.id for tm in teams_rows]
    show_effort = _effort_visible(s, viewer_id, ev)
    members_by_team: dict[int, list[dict]] = {}
    member_rows = []
    if team_ids:
        member_rows = (
            s.query(EventTeamMember, Player.player_name)
            .join(Player, Player.player_id == EventTeamMember.player_id)
            .filter(EventTeamMember.team_id.in_(team_ids))
            .order_by(EventTeamMember.joined_at.asc())
            .all()
        )
        # EHE per member — the compact scalar only, not the per-boss breakdown:
        # a clan-vs-clan roster is 400+ members per team and the detail read is
        # already the page's heaviest payload. The full breakdown lives on the
        # team and player endpoints.
        from web_api.event_effort import effort_by_player

        # Hidden (effort_visibility='admins', non-admin viewer) => the figures
        # are never computed, so they cannot leak through a stray key.
        effort = (effort_by_player(s, ev.id, [m.player_id for m, _ in member_rows])
                  if show_effort else {})
        # Guests (web160a): players a manager added from outside the clans.
        guests = {pid for (pid,) in
                  s.query(EventGuest.player_id).filter(EventGuest.event_id == ev.id).all()
                  } if member_rows else set()
        for m, player_name in member_rows:
            members_by_team.setdefault(m.team_id, []).append({
                "player_id": m.player_id,
                # Player rows can carry a null name (e.g. bulk-added accounts
                # before WOM resolves an RSN); fall back to a stable display
                # string so the contract's `player_name: string` never breaks
                # the event/admin pages on a null.
                "player_name": player_name or f"Player {m.player_id}",
                "joined_at": _ts(m.joined_at),
                "role": getattr(m, "role", None),
                **({"guest": True} if m.player_id in guests else {}),
                **({
                    "effort_ehb": (effort.get(m.player_id) or {}).get("ehb_hours", 0.0),
                    # Portion priced with derived (non-WOM) rates — >0 means the
                    # scalar should read as an estimate ("~12h").
                    "effort_ehb_estimated": (effort.get(m.player_id) or {})
                        .get("ehb_estimated_hours", 0.0),
                } if show_effort else {}),
            })
    # Effective in-game chat tags (web103a): what the plugin will actually
    # print, derived here for teams that never set one so the site and the
    # game agree on what "RR" means. Assigned over every team at once because
    # collisions are broken within the event.
    from services.event_teams import assign_short_tags

    chat_tags = assign_short_tags(sorted(teams_rows, key=lambda t: t.id))
    projected = _projected_partial(s, ev, team_ids)  # web169a, suggestion #261
    partial_display = _partial_display(getattr(ev, "partial_points_display", None))
    teams = []
    for tm in teams_rows:
        members = members_by_team.get(tm.id, [])
        teams.append({
            **({
                "ehb_hours": round(
                    sum(m.get("effort_ehb") or 0.0 for m in members), 2),
                "ehb_estimated_hours": round(
                    sum(m.get("effort_ehb_estimated") or 0.0 for m in members), 2),
            } if show_effort else {}),
            "id": tm.id,
            "name": tm.name,
            **_partial_fields(tm.score, projected.get(tm.id, 0), partial_display),
            "group_id": getattr(tm, "group_id", None),  # clan bound (clan_vs_clan)
            "color": getattr(tm, "color", None),  # admin accent; null = palette default
            # In-game clan-chat badge (web103a): the admin's override (null =
            # not set) and the tag that will actually print.
            "short_tag": getattr(tm, "short_tag", None),
            "chat_tag": chat_tags.get(tm.id),
            # Board game (web44a): coin wallet + game piece.
            "coins": int(getattr(tm, "coins", 0) or 0),
            "piece_item_id": getattr(tm, "piece_item_id", None),
            "member_count": len(members),
            "members": members,
        })

    # Prize pot (web52a): the headline figure + per-team paid totals, folded
    # into the detail read so the standings banner updates live on the existing
    # event-detail SSE refresh (no second fetch). The full contributor list is
    # the on-demand GET /events/{id}/pot. Function-local import mirrors
    # ``_leadership`` (the unit-test conftest stubs services; this stays in
    # web_api). Short-circuits cheaply when the pot is disabled.
    from services.event_prizes import pot_summary

    pot = pot_summary(s, ev, team_count=len(teams_rows))
    for t in teams:
        t["pot_total"] = money(pot["per_team"].get(t["id"], 0))
    base["prize_pot"] = {
        "enabled": pot["enabled"],
        "total": money(pot["total"]),
        "advertise": pot["advertise"],
        "distribution": pot["distribution"],
        "top_n": pot["top_n"],
        "count_in_bank": pot["count_in_bank"],
        "default_buyin": pot["default_buyin"],
    }

    # Viewer block (Task 16): which of the signed-in user's players are on
    # this event, and on which team.
    viewer = None
    if viewer_id is not None:
        my_player_ids = {
            pid for (pid,) in s.query(Player.player_id).filter(Player.user_id == viewer_id).all()
        }
        on_event = [
            (m.player_id, m.team_id) for m, _ in member_rows if m.player_id in my_player_ids
        ]
        # Sign-up-pool opt-ins that aren't (yet) on a team. Only signup_pool
        # events have signup rows, so other modes issue no extra query.
        signed_up_pids = []
        if my_player_ids and (ev.formation_mode or "") == "signup_pool":
            signed_up_pids = [
                pid for (pid,) in
                s.query(EventSignup.player_id)
                .filter(EventSignup.event_id == ev.id,
                        EventSignup.player_id.in_(my_player_ids))
                .all()
            ]
        my_roles = [
            getattr(m, "role", None) for m, _ in member_rows
            if m.player_id in my_player_ids and getattr(m, "role", None)
        ]
        viewer = {
            "player_ids_on_event": [pid for pid, _ in on_event],
            "team_id": on_event[0][1] if on_event else None,
            "signed_up_player_ids": signed_up_pids,
            # Leadership role any of the viewer's players holds on their team
            # (web48a) — the client-side gate for board roll/shop buttons.
            "team_role": my_roles[0] if my_roles else None,
            # web119a: clans the viewer runs their side of this staff-hosted
            # event for (roster, leaders, Discord). Empty elsewhere.
            "managed_clan_ids": (sorted(_clan_manager_group_ids(s, viewer_id, ev))
                                 if is_staff_hosted(ev) else []),
        }

    bingo = None
    if ev.has_bingo and show_tasks:
        cells = (
            s.query(EventBingoCell)
            .filter(EventBingoCell.event_id == ev.id)
            .order_by(EventBingoCell.idx.asc())
            .all()
        )
        cell_ids = [c.id for c in cells]
        completions_by_cell: dict[int, list[str]] = {}
        detail_by_cell: dict[int, list[dict]] = {}
        if cell_ids:
            comps = (
                s.query(EventBingoCompletion)
                .filter(EventBingoCompletion.cell_id.in_(cell_ids))
                .all()
            )
            player_names = {}
            pids = [c.player_id for c in comps if c.player_id]
            if pids:
                for pid, name in (
                    s.query(Player.player_id, Player.player_name)
                    .filter(Player.player_id.in_(pids)).all()
                ):
                    player_names[pid] = name
            # (task, team) -> completed_at from the progress rollup, so the
            # board popover can say *when* a cell was completed.
            completed_at = {
                (p.task_id, p.team_id): _ts(p.completed_at)
                for p in s.query(EventProgress)
                .filter(EventProgress.event_id == ev.id, EventProgress.completed.is_(True))
                .all()
            }
            task_by_cell = {c.id: c.task_id for c in cells}
            for comp in comps:
                label = None
                if comp.team_id:
                    label = team_names.get(comp.team_id)
                elif comp.player_id:
                    label = player_names.get(comp.player_id)
                if label:
                    completions_by_cell.setdefault(comp.cell_id, []).append(label)
                detail_by_cell.setdefault(comp.cell_id, []).append({
                    "team_id": comp.team_id,
                    "team_name": team_names.get(comp.team_id),
                    "player_id": comp.player_id,
                    "player_name": player_names.get(comp.player_id),
                    "completed_at": completed_at.get(
                        (task_by_cell.get(comp.cell_id), comp.team_id)),
                })
        size = int(round(math.sqrt(len(cells)))) if cells else 0
        bingo = {
            "size": size,
            "cells": [
                {
                    "index": c.idx,
                    "label": c.label,
                    "task_id": c.task_id,
                    "completed_by": completions_by_cell.get(c.id, []),
                    "completions": detail_by_cell.get(c.id, []),
                }
                for c in cells
            ],
        }

    # Per-team per-task rollups: lets the public page render 35/50-style
    # progress bars instead of only final team scores. Each row carries its
    # team-aware ``target`` (whole_team pb tasks scale to the roster; the
    # client's pure threshold mirror can't know that).
    # A progress row names its task, so a hidden board has none of these
    # either — the team scores on the standings are the participant's view.
    progress_rows = (s.query(EventProgress).filter(EventProgress.event_id == ev.id).all()
                     if show_tasks else [])
    tasks_by_id_for_repeat = {t["id"]: t for t in tasks}
    row_targets: dict = {}
    try:
        from services.event_engine import effective_threshold

        task_by_id = {t["id"]: t for t in tasks}
        for p in progress_rows:
            t = task_by_id.get(p.task_id)
            if t is not None:
                row_targets[(p.task_id, p.team_id)] = effective_threshold(
                    s, {"type": t.get("type"), "target_value": t.get("target_value"),
                        "config": t.get("config")}, p.team_id)
    except ImportError:  # unit-test stubs
        pass
    base["progress"] = [
        {
            "task_id": p.task_id,
            "team_id": p.team_id,
            "progress": int(p.progress or 0),
            "completed": bool(p.completed),
            "completed_at": _ts(p.completed_at),
            **({"target": row_targets[(p.task_id, p.team_id)]}
               if (p.task_id, p.team_id) in row_targets else {}),
            **_repeat_fields(tasks_by_id_for_repeat.get(p.task_id), ev, p),
        }
        for p in progress_rows
    ]

    # Pending-review overlay (web53a): which (task, team) pairs hold pending
    # ledger rows, and whether confirming them would finish the task — the
    # board tints those tiles amber ("done, awaiting review") and marks
    # partial pends. Zero extra work when nothing is pending.
    pending_pairs = (
        s.query(EventCompletion.task_id, EventCompletion.team_id)
        .filter(EventCompletion.event_id == ev.id,
                EventCompletion.status == "pending")
        .distinct()
        .all()
    ) if show_tasks else []
    if pending_pairs:
        try:
            from services.event_engine import pending_projection
        except ImportError:  # unit-test stubs
            pending_pairs = []
        task_dicts = {}
        for t in tasks:
            config = t.get("config")
            if isinstance(config, str):
                try:
                    config = json.loads(config)
                except (ValueError, TypeError):
                    config = None
            task_dicts[t["id"]] = {
                "id": t["id"], "type": t.get("type"),
                "target_value": t["target_value"], "config": config,
            }
        overlay: dict[tuple[int, int], dict] = {}
        for task_id, pteam_id in pending_pairs or ():
            td = task_dicts.get(task_id)
            if td is None or pteam_id is None:
                continue
            proj = pending_projection(s, td, pteam_id)
            if proj:
                overlay[(task_id, pteam_id)] = proj

        seen_progress = set()
        for entry in base["progress"]:
            seen_progress.add((entry["task_id"], entry["team_id"]))
            proj = overlay.get((entry["task_id"], entry["team_id"]))
            if proj and not entry["completed"]:
                entry["pending"] = proj["pending_count"]
                entry["pending_complete"] = proj["pending_complete"]
        for (task_id, pteam_id), proj in overlay.items():
            if (task_id, pteam_id) in seen_progress:
                continue
            # Pending rows with no rollup row yet (nothing confirmed): still
            # surface them so a fully-pending tile can tint.
            base["progress"].append({
                "task_id": task_id,
                "team_id": pteam_id,
                "progress": proj["applied"],
                "completed": False,
                "completed_at": None,
                "pending": proj["pending_count"],
                "pending_complete": proj["pending_complete"],
            })
        if bingo:
            for cell in bingo["cells"]:
                done_teams = {
                    c.get("team_id") for c in cell.get("completions") or []
                }
                pending_teams, partial = [], []
                for (task_id, pteam_id), proj in overlay.items():
                    if task_id != cell.get("task_id") or pteam_id in done_teams:
                        continue
                    if proj["pending_complete"]:
                        pending_teams.append(pteam_id)
                    else:
                        partial.append(pteam_id)
                if pending_teams:
                    cell["pending_teams"] = sorted(pending_teams)
                if partial:
                    cell["pending_partial_teams"] = sorted(partial)

    base["tasks"] = tasks
    base["teams"] = teams
    base["bingo"] = bingo
    base["viewer"] = viewer
    # Never the code itself on public reads — only whether one is required.
    base["join_requires_code"] = bool(ev.join_code)
    # Explicit admin signal for clients (the Activity's review affordances key
    # off it) — join_code/discord_guild_id presence is not a reliable proxy.
    base["can_manage"] = is_admin
    if base["can_manage"]:
        base["join_code"] = ev.join_code
        base["discord_guild_id"] = ev.discord_guild_id
    return base


# --------------------------------------------------------------------------- #
# Public reads
# --------------------------------------------------------------------------- #
@events_bp.get("/events")
async def list_events():
    group_id = request.args.get("groupId")
    status = request.args.get("status")
    try:
        group_id = int(group_id) if group_id else None
    except (ValueError, TypeError):
        group_id = None
    # Discord-guild scoping for the embedded Activity: it only knows the guild
    # it was launched in, not our group ids. Digits-only guard since snowflakes
    # arrive as strings. groupId wins when both are supplied.
    guild_id = (request.args.get("guildId") or "").strip()
    guild_id = guild_id if guild_id.isdigit() else None
    # "My events" scoping for the Activity's guild-less launches (DM launches
    # via Activity Links): events of every group the session user belongs to.
    mine = (request.args.get("mine") or "").strip().lower() in ("1", "true")

    viewer_id = optional_user_id()

    def _load():
        with db_session() as s:
            q = s.query(Event)
            if group_id is None and mine:
                if viewer_id is None:
                    return []  # anonymous "mine" is empty, never the global list
                # Memberships (user or owned account) + web admin grants.
                my_gids = _member_group_ids(s, viewer_id)
                # Include clan-vs-clan events my groups accepted as opponents,
                # matching the per-group listing below.
                participant_event_ids = s.query(EventGroup.event_id).filter(
                    EventGroup.group_id.in_(my_gids),
                    EventGroup.status == "accepted",
                )
                q = q.filter(
                    sa_or(
                        Event.group_id.in_(my_gids),
                        Event.id.in_(participant_event_ids),
                    )
                )
            elif group_id is None and guild_id is not None:
                # Events owned by any group linked to this guild, plus events
                # explicitly pointed at it (admins can re-target discord_guild_id).
                guild_group_ids = s.query(Group.group_id).filter(Group.guild_id == guild_id)
                q = q.filter(sa_or(Event.group_id.in_(guild_group_ids),
                                   Event.discord_guild_id == guild_id))
            if group_id is not None:
                # A group's list also includes clan-vs-clan events it has
                # ACCEPTED as an opponent (its own web_event_groups rows).
                # Standard events never have participant rows, so their
                # listing is byte-for-byte unchanged.
                participant_event_ids = (
                    s.query(EventGroup.event_id)
                    .filter(EventGroup.group_id == group_id,
                            EventGroup.status == "accepted")
                )
                q = q.filter(sa_or(Event.group_id == group_id,
                                   Event.id.in_(participant_event_ids)))
            events = q.order_by(Event.id.desc()).all()

            # Determine which groups the viewer can admin (to see drafts).
            # Superadmins see every draft, including global ones (Task 21).
            admin_groups = set()
            viewer_is_superadmin = False
            if viewer_id is not None:
                user = load_user(s, viewer_id)
                viewer_is_superadmin = is_superadmin(user)
                manage_ids = manageable_guild_ids(viewer_id)
                if not viewer_is_superadmin:
                    for ev in events:
                        if ev.group_id and ev.group_id not in admin_groups:
                            role = resolve_group_role(s, viewer_id, ev.group_id, manage_ids, user=user)
                            # web64a: event managers see their group's drafts too.
                            if (role in ("owner", "admin")
                                    or is_event_manager(s, viewer_id, ev.group_id)):
                                admin_groups.add(ev.group_id)

            # Members of a participating group see its drafts too — the
            # pre-publication landing page (one cheap set for the whole list).
            member_groups = _member_group_ids(s, viewer_id)

            out = []
            for ev in events:
                if hidden_before_start(ev) and not _is_event_admin(s, viewer_id, ev):
                    continue
                eff = _effective_status(ev)
                # Unlisted = draft (not started yet) OR private: both stay out
                # of an outsider's listing, and both stay in the listing of
                # admins + participating-group members. A public draft is still
                # readable at its own URL — this only keeps the list to events
                # that are actually live (web74a).
                if _is_unlisted(ev) and not viewer_is_superadmin and (
                        not ev.group_id or ev.group_id not in admin_groups):
                    if not (member_groups & participating_group_ids(s, ev)):
                        # clan-vs-clan unlisted events are also listed for
                        # admins of any accepted participant (mode check first:
                        # standard events take the fast `continue` with no extra
                        # queries; guild-derived admins aren't in member_groups).
                        if not ((getattr(ev, "mode", None) or "standard") == "clan_vs_clan"
                                and viewer_id is not None
                                and _is_event_admin(s, viewer_id, ev)):
                            continue  # hidden from outsiders
                if status and eff != status:
                    continue
                out.append(_summary(ev))
            _add_list_context(s, out)
            return out

    events = await asyncio.to_thread(_load)
    if viewer_id is not None:
        # Signed-in lists can include drafts the viewer administers or
        # belongs to — viewer-specific, never shared-cacheable.
        return private_no_store(jsonify(events))
    return with_cache_headers(jsonify(events), max_age=30)


def _add_list_context(s, rows: list) -> None:
    """List-card context for GET /events: the owning group's name and each
    event's team and player counts. Two grouped queries for the whole list,
    so the staff overview (/admin/events) can say "Realists · 4 teams, 38
    players" instead of "Group #7" without a request per row."""
    if not rows:
        return
    ids = [r["id"] for r in rows]
    gids = {r["group_id"] for r in rows if r.get("group_id")}
    names = dict(s.query(Group.group_id, Group.group_name)
                 .filter(Group.group_id.in_(gids)).all()) if gids else {}
    teams = dict(s.query(EventTeam.event_id, func.count(EventTeam.id))
                 .filter(EventTeam.event_id.in_(ids))
                 .group_by(EventTeam.event_id).all())
    players = dict(s.query(EventTeamMember.event_id, func.count(EventTeamMember.player_id))
                   .filter(EventTeamMember.event_id.in_(ids))
                   .group_by(EventTeamMember.event_id).all())
    for r in rows:
        r["group_name"] = names.get(r.get("group_id"))
        r["team_count"] = int(teams.get(r["id"]) or 0)
        r["player_count"] = int(players.get(r["id"]) or 0)


@events_bp.get("/events/launch-intent")
async def event_launch_intent():
    """Claim (and clear) the current user's pending Activity deep-link target —
    set by the bot when they clicked an "Open in Discord" launch button on an
    event message. One-shot: returns the target once, then it's gone.
    ``{"event_id": null, "view": null}`` when nothing is pending (app opens to
    its home hub). ``view`` names an in-app screen beyond the event page —
    ``"review"`` (a "Review in app" button) opens the event's pending-
    completions queue.

    Keyed by the user's Discord id, so a session only ever claims its own
    intent."""
    user_id = current_user_id()

    def _claim():
        from services.activity_launch_core import LAUNCH_VIEWS, intent_key
        from utils.redis import redis_client

        with db_session() as s:
            user = load_user(s, user_id)
            discord_id = getattr(user, "discord_id", None) if user else None
        if not discord_id:
            return None, None
        key = intent_key(discord_id)
        raw = redis_client.get(key)
        if raw is None:
            return None, None
        redis_client.delete(key)  # one-shot claim
        value = raw.decode() if isinstance(raw, (bytes, bytearray)) else str(raw)
        # Wire format "<event_id>" or "<event_id>:<view>" (activity_launch_core).
        event_id, _, view = value.partition(":")
        if not event_id.isdigit():
            return None, None
        return int(event_id), (view if view in LAUNCH_VIEWS else None)

    event_id, view = await asyncio.to_thread(_claim)
    return private_no_store(jsonify({"event_id": event_id, "view": view}))


@events_bp.get("/events/by-channel/<channel_id>")
async def event_by_channel(channel_id: str):
    """Resolve a Discord channel to the event whose board/notifications live
    there — the Activity's anonymous deep-link fallback: a launch button opens
    the app in its channel, and ``sdk.channelId`` tells us which. Picks the
    event nearest to now in time (running > starting soonest > most recently
    ended), so an ended event's "Final standings" button still lands right and
    a draft queued for next month never hijacks the event a channel is
    currently running. ``{"event_id": null}`` when no event maps to the
    channel — or when the channel hosts a group's standing "Open DropTracker" card
    (``activity_launch_channel``): launches from there mean "open the app",
    not "open this channel's event", so the fallback must not fire."""
    channel_id = (channel_id or "").strip()
    if not channel_id.isdigit():
        return with_cache_headers(jsonify({"event_id": None}), max_age=30)

    def _load():
        from db.models import EventChannel, GroupConfiguration
        from services.activity_launch_core import pick_channel_event

        with db_session() as s:
            is_launcher_channel = (
                s.query(GroupConfiguration.group_id)
                .filter(
                    GroupConfiguration.config_key == ACTIVITY_LAUNCH_CHANNEL_KEY,
                    GroupConfiguration.config_value == channel_id,
                )
                .first()
            )
            if is_launcher_channel:
                return None
            rows = (
                s.query(Event.id, Event.status, Event.starts_at,
                        Event.ends_at, Event.ended_at)
                .join(EventChannel, EventChannel.event_id == Event.id)
                .filter(EventChannel.channel_id == channel_id)
                .all()
            )
            return pick_channel_event(
                [{"id": r[0], "status": r[1], "starts_at": r[2],
                  # A premature manual end moves the real finish line.
                  "ends_at": r[4] or r[3]} for r in rows],
                now=datetime.now(),
            )

    event_id = await asyncio.to_thread(_load)
    return with_cache_headers(jsonify({"event_id": event_id}), max_age=30)


@events_bp.get("/events/<int:event_id>")
async def get_event(event_id: int):
    viewer_id = optional_user_id()
    # Internal board-image render bypass: the chrome-less /board-image page reads
    # any event (incl. private/draft) with the shared token so the Discord
    # screenshot never regresses vs. the old direct-DB path.
    render_bypass = render_token_authorized()

    def _load():
        with db_session() as s:
            ev = s.query(Event).filter(Event.id == event_id).first()
            if not ev:
                return None
            if _is_restricted(ev) and not render_bypass:
                # Private events: event admins + members of participating
                # groups only. Signed-in outsiders get a reasoned 403,
                # anonymous viewers the anonymized 404. Public drafts are NOT
                # restricted — the direct link opens for anyone (web74a).
                if not _can_view_restricted(s, viewer_id, ev):
                    _deny_restricted(ev, viewer_id)
                    return None
            return _detail(s, ev, viewer_id=viewer_id)

    payload = await asyncio.to_thread(_load)
    if payload is None:
        abort_problem(404, "Event not found", f"No event {event_id}.")
    if viewer_id is not None:
        # Viewer-specific payload (viewer block, possibly join_code) — never
        # shared-cacheable.
        return private_no_store(jsonify(payload))
    return with_cache_headers(jsonify(payload), max_age=30)


# Ledger statuses that actually counted toward progress/score (pending and
# rejected/revoked rows are excluded from public team activity).
_APPLIED_STATUSES = ("auto", "confirmed", "manual")

_TEAM_ITEMS_LIMIT = 60        # full item gallery on the team-detail page
_MEMBER_ITEM_PREVIEW = 12     # item strip inside one roster row's breakdown
_MEMBER_TASK_PREVIEW = 12     # per-task rows inside one roster row's breakdown
_TEAMS_ITEM_PREVIEW = 8       # per-team item strip on the Teams tab rollup
_TEAMS_TOP_CONTRIBUTORS = 3   # contributor chips per team on the Teams tab


def _team_lootboard(ev, team) -> dict | None:
    """The team's event lootboard image for the team page. Fails open to None
    — the board is a bonus panel, never worth a 500."""
    try:
        from lootboard.team_boards import team_board_info

        return team_board_info(ev, team)
    except Exception:
        return None


@events_bp.get("/events/<int:event_id>/teams/<int:team_id>")
async def get_event_team(event_id: int, team_id: int):
    """Public team detail: standings context, roster with per-member
    contribution counts, per-task progress, and the recent applied-ledger
    activity feed (no admin notes or proof URLs).

    ``activity`` stays the raw, proof-free feed it has always been — the
    readable submission log with screenshots is its own paginated endpoint,
    :func:`get_event_team_contributions`, so this payload doesn't grow a
    per-row image URL that most callers never render."""
    viewer_id = optional_user_id()

    def _load():
        with db_session() as s:
            ev = s.query(Event).filter(Event.id == event_id).first()
            if not ev:
                return None
            if _is_restricted(ev) and not _can_view_restricted(s, viewer_id, ev):
                _deny_restricted(ev, viewer_id)
                return None
            all_teams = (
                s.query(EventTeam)
                .filter(EventTeam.event_id == event_id)
                .order_by(EventTeam.score.desc(), EventTeam.id.asc())
                .all()
            )
            team = next((tm for tm in all_teams if tm.id == team_id), None)
            if team is None:
                return None
            # web169a (suggestion #261): projected partial points; folded,
            # they count toward the rank too.
            projected = _projected_partial(s, ev)
            partial_display = _partial_display(getattr(ev, "partial_points_display", None))
            all_teams = _rank_with_partial(all_teams, projected, partial_display)
            rank = all_teams.index(team) + 1

            member_rows = (
                s.query(EventTeamMember, Player.player_name)
                .join(Player, Player.player_id == EventTeamMember.player_id)
                .filter(EventTeamMember.team_id == team_id)
                .order_by(EventTeamMember.joined_at.asc())
                .all()
            )

            applied = (
                s.query(EventCompletion)
                .filter(
                    EventCompletion.event_id == event_id,
                    EventCompletion.team_id == team_id,
                    EventCompletion.status.in_(_APPLIED_STATUSES),
                )
                .order_by(EventCompletion.id.desc())
                .all()
            )
            # Task rows are needed before the roster rollup so a member's
            # contribution count can respect the task's type (metric tasks
            # collapse their update spam — see web_api/event_players).
            task_rows = s.query(EventTask).filter(EventTask.event_id == event_id).all()
            task_labels = {t.id: t.label for t in task_rows}
            task_types = {t.id: t.type for t in task_rows}

            # Per-member contribution rollup from the applied ledger: rows per
            # task (folded into contributions below), total quantity, the
            # newest row, and the items they personally pulled.
            contrib: dict[int, dict] = {}
            for c in applied:
                if c.player_id is None:
                    continue
                row = contrib.setdefault(
                    c.player_id,
                    {"rows_by_task": {}, "quantity": 0, "last": None, "items": {}},
                )
                t = row["rows_by_task"].setdefault(c.task_id, [0, 0])  # [rows, quantity]
                t[0] += 1
                t[1] += int(c.quantity or 1)
                row["quantity"] += int(c.quantity or 1)
                # `applied` is newest-first, so the first row wins.
                if row["last"] is None:
                    row["last"] = c
                if c.matched_target:
                    a = row["items"].setdefault(c.matched_target, [0, 0])
                    a[0] += int(c.quantity or 1)
                    a[1] += 1

            # Everything the team pulled to earn points, aggregated by item —
            # icons via the same resolution the task tiles use. One id lookup
            # covers both the team gallery and the per-member strips.
            team_item_agg: dict[str, list] = {}   # name -> [quantity, drops]
            for c in applied:
                if not c.matched_target:
                    continue
                a = team_item_agg.setdefault(c.matched_target, [0, 0])
                a[0] += int(c.quantity or 1)
                a[1] += 1
            team_item_ids = _resolve_item_ids(s, set(team_item_agg))
            team_items = sorted(
                ({"name": mt, "item_id": team_item_ids.get(norm_item_name(mt)),
                  "quantity": q, "drops": d}
                 for mt, (q, d) in team_item_agg.items()),
                key=lambda r: (-r["quantity"], -r["drops"], r["name"].lower()),
            )[:_TEAM_ITEMS_LIMIT]

            def _last_contribution(c) -> dict | None:
                """The member's newest applied ledger row, shaped for the
                roster's "what they did last" line."""
                from services.event_engine import display_note

                if c is None:
                    return None
                return {
                    "task_id": c.task_id,
                    "task_label": task_labels.get(c.task_id) if show_tasks else None,
                    "task_type": task_types.get(c.task_id),
                    "quantity": int(c.quantity or 1),
                    "source_type": c.source_type,
                    "matched_target": c.matched_target,
                    "note": display_note(c.note),
                    "created_at": _ts(c.created_at),
                }

            # Contribution points: each completed task's points split across
            # its contributors by net share (web_event_player_points, floats).
            ppoints = {
                pid: float(total or 0)
                for pid, total in (
                    s.query(EventPlayerPoints.player_id,
                            func.sum(EventPlayerPoints.points))
                    .filter(EventPlayerPoints.event_id == event_id,
                            EventPlayerPoints.team_id == team_id)
                    .group_by(EventPlayerPoints.player_id)
                    .all()
                )
            }

            # Event-window loot GP for the roster (all sources) — the team
            # figure is the roster sum; both fail open to zeros.
            roster_pids = [m.player_id for m, _ in member_rows]
            loot_gp = loot_gp_by_player(s, ev, roster_pids)
            # Bingo EHB: effort at the event's relevant bosses, credited or
            # not. Fails open to {} — members simply render without it.
            from web_api.event_effort import effort_by_player

            show_effort = _effort_visible(s, viewer_id, ev)
            effort = (effort_by_player(s, event_id, roster_pids)
                      if show_effort else {})
            # Board/task visibility (web112a): a hidden board withholds every
            # task name on this page — the task list, each member's per-task
            # split, and the labels on the activity feed. Counts and points
            # stay, so the roster still reads as a scoreboard.
            show_tasks = _tasks_visible(s, viewer_id, ev)
            members = []
            for m, player_name in member_rows:
                agg = contrib.get(m.player_id) or {}
                rows_by_task = agg.get("rows_by_task") or {}
                members.append({
                    "player_id": m.player_id,
                    "player_name": player_name or f"Player {m.player_id}",
                    "joined_at": _ts(m.joined_at),
                    "role": getattr(m, "role", None),
                    "completions": count_contributions(
                        {tid: n for tid, (n, _q) in rows_by_task.items()}, task_types
                    ),
                    "quantity": int(agg.get("quantity", 0)),
                    "tasks_contributed": len(rows_by_task),
                    "points": round(ppoints.get(m.player_id, 0.0), 2),
                    "loot_gp": money(loot_gp.get(m.player_id, 0)),
                    "effort": effort.get(m.player_id),
                    "last_contribution": _last_contribution(agg.get("last")),
                    "items": top_items(
                        [{"name": mt, "quantity": q, "drops": d}
                         for mt, (q, d) in (agg.get("items") or {}).items()],
                        team_item_ids,
                        _MEMBER_ITEM_PREVIEW,
                    ),
                    # Per-task split of what they did, richest first — backs the
                    # roster's expandable contribution breakdown. Withheld
                    # whole when the tasks are: every row names one.
                    "tasks": sorted(
                        ({"task_id": tid,
                          "task_label": task_labels.get(tid),
                          "task_type": task_types.get(tid),
                          "contributions": task_contributions(task_types.get(tid), n),
                          "quantity": qty}
                         for tid, (n, qty) in rows_by_task.items()),
                        key=lambda r: (-r["contributions"], -r["quantity"],
                                       (r["task_label"] or "").lower()),
                    )[:_MEMBER_TASK_PREVIEW] if show_tasks else [],
                })

            # Leadership context for the roster UI: the viewer's own player on
            # THIS team (if any), their role, and their live election vote.
            viewer_block = None
            if viewer_id is not None:
                my_pids = [
                    pid for (pid,) in
                    s.query(Player.player_id).filter(Player.user_id == viewer_id).all()
                ]
                mine = next((m for m, _ in member_rows if m.player_id in my_pids), None)
                if mine is not None:
                    my_vote = (
                        s.query(EventLeaderVote.candidate_player_id)
                        .filter(EventLeaderVote.event_id == event_id,
                                EventLeaderVote.voter_player_id == mine.player_id)
                        .first()
                    )
                    viewer_block = {
                        "player_id": mine.player_id,
                        "role": getattr(mine, "role", None),
                        "vote": my_vote[0] if my_vote else None,
                        "is_admin": _is_event_admin(s, viewer_id, ev),
                    }
                else:
                    viewer_block = {
                        "player_id": None, "role": None, "vote": None,
                        "is_admin": _is_event_admin(s, viewer_id, ev),
                    }

            prog_by_task = {
                p.task_id: p
                for p in s.query(EventProgress).filter(
                    EventProgress.event_id == event_id,
                    EventProgress.team_id == team_id,
                ).all()
            }
            tasks = []
            for t in (task_rows if show_tasks else []):
                p = prog_by_task.get(t.id)
                tasks.append({
                    "id": t.id,
                    "type": t.type,
                    "label": t.label,
                    "target": t.target or None,
                    "target_value": t.target_value,
                    "points": int(t.points or 0),
                    "requires_confirmation": bool(t.requires_confirmation),
                    "config": t.config or None,
                    "progress": int(p.progress or 0) if p else 0,
                    "completed": bool(p.completed) if p else False,
                    "completed_at": _ts(p.completed_at) if p else None,
                    **_repeat_fields({"type": t.type, "target_value": t.target_value,
                                      "config": t.config}, ev, p),
                })
            _attach_task_tiles(s, tasks)

            player_names = {m.player_id: name for (m, name) in member_rows}
            missing_pids = {
                c.player_id for c in applied[:50]
                if c.player_id and c.player_id not in player_names
            }
            if missing_pids:  # contributors who since left the roster
                for pid, name in (
                    s.query(Player.player_id, Player.player_name)
                    .filter(Player.player_id.in_(missing_pids)).all()
                ):
                    player_names[pid] = name
            from services.event_engine import display_note as _dnote

            activity = [
                {
                    "id": c.id,
                    "task_id": c.task_id,
                    "task_label": task_labels.get(c.task_id) if show_tasks else None,
                    "player_id": c.player_id,
                    "player_name": player_names.get(c.player_id),
                    "quantity": int(c.quantity or 1),
                    "source_type": c.source_type,
                    "matched_target": c.matched_target,
                    "note": _dnote(c.note),
                    "created_at": _ts(c.created_at),
                }
                for c in applied[:50]
            ]

            return {
                "event": _summary(ev),
                "team": {
                    "id": team.id,
                    "name": team.name,
                    **_partial_fields(team.score, projected.get(team.id, 0), partial_display),
                    "group_id": getattr(team, "group_id", None),
                    "color": getattr(team, "color", None),
                    "rank": rank,
                    "team_count": len(all_teams),
                    "member_count": len(members),
                    "coins": int(getattr(team, "coins", 0) or 0),
                    "loot_gp": money(sum(loot_gp.values())),
                    # The team's generated event lootboard PNG (t63), when
                    # one has been rendered. None = not public / not yet drawn.
                    "lootboard": _team_lootboard(ev, team),
                    **({
                        "ehb_hours": round(
                            sum(float((e or {}).get("ehb_hours") or 0.0)
                                for e in effort.values()), 2),
                        "ehb_estimated_hours": round(
                            sum(float((e or {}).get("ehb_estimated_hours") or 0.0)
                                for e in effort.values()), 2),
                    } if show_effort else {}),
                },
                "members": members,
                "items": team_items,
                "tasks": tasks,
                "tasks_hidden": not show_tasks,
                "activity": activity,
                "viewer": viewer_block,
            }

    payload = await asyncio.to_thread(_load)
    if payload is None:
        abort_problem(404, "Team not found", f"No team {team_id} in event {event_id}.")
    if viewer_id is not None:
        return private_no_store(jsonify(payload))
    return with_cache_headers(jsonify(payload), max_age=15)


# --- Team contribution log (t62) ---------------------------------------------

# The points fold is cumulative per (team, task), so a row can only be priced
# by reading this team's ledger from the start of the event — but the BUILT log
# is capped so neither the cached blob nor the response grows without bound on
# a runaway ledger. Older-than-cap entries stay reachable through the
# event-wide completion history (which paginates the same rows).
_TEAM_LOG_MAX_ENTRIES = 500
_TEAM_LOG_PAGE = 25


def _fold_team_log(rows: list) -> tuple[list, int]:
    """Fold one team's projected ledger entries into the submission log.

    ``rows`` is ``[(fold_key, entry), ...]`` oldest-first, where ``fold_key``
    is the row's ``(real player_id, task_id)`` — real, not the masked display
    id, so two hidden players can never merge into one run.

    A row that scored, an organizer/bonus award, anything carrying a note, and
    every discrete acquisition (item / pet / PB) keeps its own line. Only the
    progress ticks a METRIC task mints per kill or drop roll up, into ONE entry
    per key with ``collapsed`` set, ``quantity`` summed, ``created_at`` the
    newest tick and ``collapsed_since`` the oldest — and with the item name and
    proof dropped, because a run spans many drops and no single one names it.

    Returns ``(entries newest-first, raw ticks folded away)``."""
    entries: list = []
    folds: dict = {}
    folded = 0
    for key, e in rows:
        if (_is_completion_entry(e) or e.get("note")
                or not is_metric_task(e.get("task_type"))):
            entries.append(e)
            continue
        folded += 1
        prev = folds.get(key)
        if prev is None:
            e["collapsed"] = 1
            e["collapsed_since"] = e["created_at"]
            e["matched_target"] = None
            e["item_id"] = None
            e["proof_url"] = None
            folds[key] = e
            entries.append(e)
            continue
        prev["collapsed"] += 1
        prev["quantity"] += e["quantity"]
        prev["created_at"] = e["created_at"]
        prev["completion_id"] = e["completion_id"]
    # A rolled-up line sorts by its LATEST tick, so the log is sorted rather
    # than simply reversed out of the oldest-first append order.
    entries.sort(key=lambda e: (e["created_at"] or 0, e["completion_id"]), reverse=True)
    return entries, folded


@events_bp.get("/events/<int:event_id>/teams/<int:team_id>/contributions")
async def get_event_team_contributions(event_id: int, team_id: int):
    """One team's submission log — who contributed what, when, and the
    screenshot that backs it.

    Visibility is deliberately the SAME rule as the event-wide completion
    history (:func:`get_completion_history`), so the platform can't disagree
    with itself about one ledger row: applied rows (``auto``/``confirmed``/
    ``manual``) are visible to anyone who can view the event, a hidden player
    reads as "Hidden player" to non-admins, and event admins additionally see
    real RSNs (and task names on a tasks-kept-to-admins event). ``proof_url`` rides along because that history already
    publishes it for these exact rows (as do loot-sweep receipts and prize-pot
    buy-ins) — a submission log without the screenshot is the very thing this
    replaces. Admin-only material still stays out: ``note`` is only ever the
    organizer's manual-award reason, laundered through ``display_note``.

    Noise reduction is the point. An item / pet / PB row is a discrete
    acquisition and gets its own line; the progress ticks a METRIC task mints
    per drop or kill (xp/kc/skill/loot GP — :func:`is_metric_task`) fold into
    ONE rolled-up line per (player, task) carrying ``collapsed`` and the summed
    ``quantity`` instead of 400 separate lines. Rows that actually scored, and
    manual/bonus awards, always stand alone.

    ``page``/``limit`` paginate the built log, newest-first;
    ``meta.folded_updates`` reports how many raw ticks the fold swallowed and
    ``meta.truncated`` marks a ledger longer than the cap."""
    from db import Player

    viewer_id = optional_user_id()
    page, limit = parse_page(request, default_limit=_TEAM_LOG_PAGE, max_limit=50)

    def _load():
        from services.event_engine import display_note

        with db_session() as s:
            ev = s.query(Event).filter(Event.id == event_id).first()
            if not ev:
                return None
            if _is_restricted(ev) and not _can_view_restricted(s, viewer_id, ev):
                _deny_restricted(ev, viewer_id)
                return None
            team = (
                s.query(EventTeam)
                .filter(EventTeam.id == team_id, EventTeam.event_id == event_id)
                .first()
            )
            if team is None:
                return None
            is_admin = _is_event_admin(s, viewer_id, ev)
            # Board/task visibility (web112a): the log keeps its rows — what
            # the team put on the board is theirs to read — but drops the
            # task names when the board is hidden from this viewer.
            hide_labels = not is_admin and _tasks_kept_to_admins(ev)

            task_rows = s.query(EventTask).filter(EventTask.event_id == event_id).all()
            tasks = {t.id: t for t in task_rows}
            # Every task counts, for every viewer who got past the event gate
            # above. EventTask.visibility is task-LIBRARY sharing (may other
            # clans reuse it?), not an audience — filtering on it emptied the
            # log for non-admins wherever tasks were library-private, which is
            # every board-game landing copy (2026-09-27, event 81).
            visible_task_ids = set(tasks)
            base = {
                "event_id": event_id,
                "team_id": team_id,
                "team_name": team.name,
                "is_admin": bool(is_admin),
            }
            empty = {**base, "entries": [],
                     "meta": {"page": page, "limit": limit, "total": 0,
                              "folded_updates": 0, "truncated": False}}
            if not visible_task_ids:
                return empty

            # Cache the BUILT log per (team, ledger version, viewer class) the
            # way the completion history does: a team page is polled by every
            # member at once, and paging must not re-fold the ledger. Version
            # is this team's newest row id, so another team scoring can't bust
            # it. A revoke mints no id, so it can linger for the TTL.
            built = None
            cache_key = None
            try:
                from utils.redis import redis_client as _rc

                version = (
                    s.query(func.max(EventCompletion.id))
                    .filter(EventCompletion.event_id == event_id,
                            EventCompletion.team_id == team_id)
                    .scalar() or 0
                )
                # v2 = entries carry ``completed``; v3 = no task-library
                # filter (a v2 public blob is missing library-private rows).
                cache_key = (f"events:{event_id}:teamlog:v3:{team_id}:"
                             f"{'admin' if is_admin else 'pub'}:{version}")
                cached = _rc.client.get(cache_key)
                if cached:
                    built = json.loads(cached)
            except Exception:
                cache_key = None

            if built is None:
                rows = (
                    s.query(EventCompletion)
                    .filter(EventCompletion.event_id == event_id,
                            EventCompletion.team_id == team_id,
                            EventCompletion.status.in_(_APPLIED_STATUSES),
                            EventCompletion.task_id.in_(visible_task_ids))
                    .order_by(EventCompletion.created_at.asc(),
                              EventCompletion.id.asc())
                    .all()
                )
                if not rows:
                    return empty

                # Exact despite the team filter: both folds (threshold crossing
                # and loot_sweep receipt decay) are keyed by (task, team) and
                # never read across teams, so these rows price identically to
                # the event-wide history's.
                points_by_row, completed_rows = _history_fold(tasks, rows)

                pids = {r.player_id for r in rows if r.player_id}
                pnames: dict = {}
                phidden: set = set()
                if pids:
                    for pid, name, hidden in (
                        s.query(Player.player_id, Player.player_name, Player.hidden)
                        .filter(Player.player_id.in_(pids)).all()
                    ):
                        pnames[pid] = name
                        if hidden:
                            phidden.add(pid)
                hidden_global = hidden_player_ids()
                item_ids = _resolve_item_ids(s, {r.matched_target for r in rows})

                def _entry(r) -> dict:
                    masked = bool(r.player_id
                                  and (r.player_id in phidden
                                       or r.player_id in hidden_global)
                                  and not is_admin)
                    task = tasks.get(r.task_id)
                    return {
                        "completion_id": r.id,
                        "task_id": r.task_id,
                        "task_label": task.label if (task and not hide_labels) else None,
                        "task_type": task.type if task else None,
                        "player_id": None if masked else r.player_id,
                        "player_name": ("Hidden player" if masked
                                        else pnames.get(r.player_id)),
                        "hidden": masked,
                        "matched_target": r.matched_target,
                        "item_id": (item_ids.get(norm_item_name(r.matched_target))
                                    if r.matched_target else None),
                        "quantity": int(r.quantity or 1),
                        "points": score_num(points_by_row.get(r.id, 0.0)),
                        "completed": r.id in completed_rows,
                        "source_type": r.source_type,
                        "note": display_note(r.note),
                        "proof_url": r.proof_url,
                        "created_at": _ts(r.created_at),
                    }

                entries, folded_updates = _fold_team_log(
                    [((r.player_id, r.task_id), _entry(r)) for r in rows]
                )
                built = {"entries": entries[:_TEAM_LOG_MAX_ENTRIES],
                         "folded_updates": folded_updates,
                         "truncated": len(entries) > _TEAM_LOG_MAX_ENTRIES}
                if cache_key is not None:
                    try:
                        from utils.redis import redis_client as _rc

                        _rc.client.set(cache_key, json.dumps(built), ex=30)
                    except Exception:
                        pass

            rows_out = built["entries"]
            start = (page - 1) * limit
            return {**base, "entries": rows_out[start:start + limit],
                    "meta": {"page": page, "limit": limit, "total": len(rows_out),
                             "folded_updates": built["folded_updates"],
                             "truncated": built["truncated"]}}

    payload = await asyncio.to_thread(_load)
    if payload is None:
        abort_problem(404, "Team not found", f"No team {team_id} in event {event_id}.")
    if viewer_id is not None:
        return private_no_store(jsonify(payload))
    return with_cache_headers(jsonify(payload), max_age=15)


# --- Teams rollup (Teams tab) ------------------------------------------------


@events_bp.get("/events/<int:event_id>/teams")
async def get_event_teams(event_id: int):
    """Public standings rollup for the Teams tab: every team with rank/score,
    tasks-done, prize-pot share, event-window loot GP (roster total), the top
    items its members pulled to earn points, and its top contributors. One
    self-sufficient payload so the tab needs no side fetches; kind-agnostic
    (board-game coins/pieces ride along when present)."""
    viewer_id = optional_user_id()

    def _load():
        with db_session() as s:
            ev = s.query(Event).filter(Event.id == event_id).first()
            if not ev:
                return None
            if _is_restricted(ev) and not _can_view_restricted(s, viewer_id, ev):
                _deny_restricted(ev, viewer_id)
                return None

            all_teams = (
                s.query(EventTeam)
                .filter(EventTeam.event_id == event_id)
                .order_by(EventTeam.score.desc(), EventTeam.id.asc())
                .all()
            )
            task_count = (
                s.query(func.count(EventTask.id))
                .filter(EventTask.event_id == event_id).scalar() or 0
            )

            # Roster: pids per team (for GP sums + member counts).
            roster_by_team: dict[int, list[int]] = {}
            for pid, tid in (
                s.query(EventTeamMember.player_id, EventTeamMember.team_id)
                .filter(EventTeamMember.event_id == event_id)
                .all()
            ):
                roster_by_team.setdefault(tid, []).append(pid)
            all_pids = {p for pids in roster_by_team.values() for p in pids}
            loot_gp = loot_gp_by_player(s, ev, all_pids)
            # Team EHE = the roster's summed effort, same shape as loot_gp.
            from web_api.event_effort import effort_by_player

            show_effort = _effort_visible(s, viewer_id, ev)
            effort = (effort_by_player(s, event_id, all_pids)
                      if show_effort else {})
            ehb_by_player = {
                pid: float(e.get("ehb_hours") or 0.0) for pid, e in effort.items()
            }
            ehb_est_by_player = {
                pid: float(e.get("ehb_estimated_hours") or 0.0)
                for pid, e in effort.items()
            }

            # Tasks completed per team.
            done_by_team = {
                tid: int(done or 0)
                for tid, done in (
                    s.query(EventProgress.team_id, func.count(EventProgress.id))
                    .filter(EventProgress.event_id == event_id,
                            EventProgress.completed.is_(True))
                    .group_by(EventProgress.team_id)
                    .all()
                )
            }
            # A repeatable task below its cap is never "completed", but one
            # with a lap behind it is done as far as this count goes.
            from utils import task_repeat

            ev_kind = getattr(ev, "kind", None) or "standard"
            repeat_tasks = {
                t.id: t for t in s.query(EventTask).filter(EventTask.event_id == event_id).all()
                if task_repeat.is_repeatable(
                    task_repeat.repeat_cap(t.type, t.config, event_kind=ev_kind))
            } if task_repeat.event_allows(ev_kind) else {}
            if repeat_tasks:
                for p in (s.query(EventProgress)
                          .filter(EventProgress.task_id.in_(list(repeat_tasks)),
                                  EventProgress.completed.is_(False)).all()):
                    t = repeat_tasks[p.task_id]
                    if task_repeat.rollup_completions(
                            t.type, t.target_value, t.config, ev_kind,
                            p.progress, False):
                        done_by_team[p.team_id] = done_by_team.get(p.team_id, 0) + 1

            # Items each team pulled to earn points (applied ledger, bucketed).
            items_by_team: dict[int, list] = {}
            distinct_names: set[str] = set()
            for tid, mt, qty, drops in (
                s.query(EventCompletion.team_id, EventCompletion.matched_target,
                        func.sum(EventCompletion.quantity),
                        func.count(EventCompletion.id))
                .filter(EventCompletion.event_id == event_id,
                        EventCompletion.status.in_(_APPLIED_STATUSES),
                        EventCompletion.team_id.isnot(None),
                        EventCompletion.matched_target.isnot(None))
                .group_by(EventCompletion.team_id, EventCompletion.matched_target)
                .all()
            ):
                distinct_names.add(mt)
                items_by_team.setdefault(tid, []).append(
                    {"name": mt, "quantity": int(qty or 0), "drops": int(drops or 0)})
            item_ids = _resolve_item_ids(s, distinct_names)

            # Top contributors per team (split points), names resolved once.
            points_rows = (
                s.query(EventPlayerPoints.team_id, EventPlayerPoints.player_id,
                        func.sum(EventPlayerPoints.points))
                .filter(EventPlayerPoints.event_id == event_id,
                        EventPlayerPoints.team_id.isnot(None))
                .group_by(EventPlayerPoints.team_id, EventPlayerPoints.player_id)
                .all()
            )
            points_by_team: dict[int, list] = {}
            for tid, pid, pts in points_rows:
                points_by_team.setdefault(tid, []).append((pid, float(pts or 0)))
            contributor_pids = {pid for _, pid, _ in points_rows}
            names = {
                pid: name
                for pid, name in (
                    s.query(Player.player_id, Player.player_name)
                    .filter(Player.player_id.in_(contributor_pids)).all()
                )
            } if contributor_pids else {}
            hidden = (set() if _is_event_admin(s, viewer_id, ev)
                      else hidden_player_ids())

            pot = None
            try:
                from services.event_prizes import pot_summary

                pot = pot_summary(s, ev, team_count=len(all_teams))
            except Exception:
                pot = None

            # web169a (suggestion #261): projected partial points; folded,
            # they count toward the rank too.
            projected = _projected_partial(s, ev)
            partial_display = _partial_display(getattr(ev, "partial_points_display", None))
            teams = []
            for rank, tm in enumerate(
                    _rank_with_partial(all_teams, projected, partial_display), start=1):
                pids = roster_by_team.get(tm.id, [])
                top_contribs = sorted(points_by_team.get(tm.id, []),
                                      key=lambda r: -r[1])[:_TEAMS_TOP_CONTRIBUTORS]
                teams.append({
                    "id": tm.id,
                    "name": tm.name,
                    **_partial_fields(tm.score, projected.get(tm.id, 0), partial_display),
                    "rank": rank,
                    "group_id": getattr(tm, "group_id", None),
                    "color": getattr(tm, "color", None),
                    "coins": int(getattr(tm, "coins", 0) or 0),
                    "piece_item_id": getattr(tm, "piece_item_id", None),
                    "member_count": len(pids),
                    "tasks_done": done_by_team.get(tm.id, 0),
                    "loot_gp": money(sum(loot_gp.get(p, 0) for p in pids)),
                    **({
                        "ehb_hours": round(
                            sum(ehb_by_player.get(p, 0.0) for p in pids), 2),
                        "ehb_estimated_hours": round(
                            sum(ehb_est_by_player.get(p, 0.0) for p in pids), 2),
                    } if show_effort else {}),
                    "pot_total": money((pot or {}).get("per_team", {}).get(tm.id, 0)),
                    "items": top_items(items_by_team.get(tm.id, []), item_ids,
                                       _TEAMS_ITEM_PREVIEW),
                    "top_contributors": [
                        {
                            "player_id": None if pid in hidden else pid,
                            "player_name": ("Hidden player" if pid in hidden
                                            else names.get(pid) or f"Player {pid}"),
                            "points": round(pts, 2),
                        }
                        for pid, pts in top_contribs
                    ],
                })

            return {
                "event": _summary(ev),
                "teams": teams,
                "totals": {
                    "teams": len(teams),
                    "players": len(all_pids),
                    "tasks": int(task_count),
                    "loot_gp": money(sum(loot_gp.values())),
                    **({
                        "ehb_hours": round(sum(ehb_by_player.values()), 2),
                        "ehb_estimated_hours": round(
                            sum(ehb_est_by_player.values()), 2),
                    } if show_effort else {}),
                },
            }

    payload = await asyncio.to_thread(_load)
    if payload is None:
        abort_problem(404, "Event not found", f"No event {event_id}.")
    if viewer_id is not None:
        return private_no_store(jsonify(payload))
    return with_cache_headers(jsonify(payload), max_age=15)


# --- Event-wide player contribution (Players tab) ---------------------------

_PLAYERS_LIMIT = 500          # cap the leaderboard payload (sorted, top kept)
_PLAYERS_ITEM_PREVIEW = 8     # top contributed items shown per row in the list


def _resolve_item_ids(s, names) -> dict[str, int]:
    """``{normalized item name -> min item_id}`` for a set of item names — the
    same stack/noted-collapsing resolution _attach_task_tiles uses, so a
    contributed item's icon (``/img/itemdb/{id}.png``) matches the task tiles.
    Unknown names are simply absent (the web then renders no icon)."""
    names = {n for n in names if n}
    out: dict[str, int] = {}
    if not names:
        return out
    from db import ItemList
    for item_id, name in (
        s.query(func.min(ItemList.item_id), ItemList.item_name)
        .filter(ItemList.item_name.in_(names), ItemList.noted.is_(False))
        .group_by(ItemList.item_name)
        .all()
    ):
        out[norm_item_name(name)] = int(item_id)
    from utils.event_item_names import icon_ids as _event_icon_ids

    out.update(_event_icon_ids(names))
    return out


def event_players_payload(s, ev, viewer_id):
    """The /events/{id}/players body past the visibility gate, shared with the
    plugin's event window (api/routes/plugin_events.py)."""
    event_id = ev.id

    task_count = (
        s.query(func.count(EventTask.id))
        .filter(EventTask.event_id == event_id).scalar() or 0
    )
    participants = (
        s.query(func.count(EventTeamMember.player_id))
        .filter(EventTeamMember.event_id == event_id).scalar() or 0
    )

    # Applied-ledger rollup per player (completions / quantity / tasks).
    # Grouped per (player, task) with the task's type so a metric task's
    # stream of progress rows folds into ONE contribution.
    contrib: dict[int, dict] = {}
    for pid, tid, ttype, comps, qty in (
        s.query(EventCompletion.player_id,
                EventCompletion.task_id,
                EventTask.type,
                func.count(EventCompletion.id),
                func.sum(EventCompletion.quantity))
        .join(EventTask, EventTask.id == EventCompletion.task_id)
        .filter(EventCompletion.event_id == event_id,
                EventCompletion.status.in_(_APPLIED_STATUSES),
                EventCompletion.player_id.isnot(None))
        .group_by(EventCompletion.player_id, EventCompletion.task_id,
                  EventTask.type)
        .all()
    ):
        row = contrib.setdefault(
            pid, {"completions": 0, "quantity": 0, "tasks": 0})
        row["completions"] += task_contributions(ttype, comps or 0)
        row["quantity"] += int(qty or 0)
        row["tasks"] += 1

    # Split points across teams (each task's points split by share).
    points = {
        pid: float(total or 0)
        for pid, total in (
            s.query(EventPlayerPoints.player_id,
                    func.sum(EventPlayerPoints.points))
            .filter(EventPlayerPoints.event_id == event_id)
            .group_by(EventPlayerPoints.player_id)
            .all()
        )
    }

    # Team membership (name/color/role) for the WHOLE roster — rostered
    # players with zero contributions still get a row (their
    # event-window loot GP is meaningful even before they score).
    membership: dict[int, dict] = {}
    for pid, tid, tname, tcolor, role in (
        s.query(EventTeamMember.player_id, EventTeamMember.team_id,
                EventTeam.name, EventTeam.color, EventTeamMember.role)
        .join(EventTeam, EventTeam.id == EventTeamMember.team_id)
        .filter(EventTeamMember.event_id == event_id)
        .all()
    ):
        membership[pid] = {"team_id": tid, "team_name": tname,
                           "team_color": tcolor, "role": role}

    pids = set(contrib) | set(points) | set(membership)
    # Total loot GP over the event window (all sources, not just
    # task-credited drops) — decorative, fails open to zeros.
    loot_gp = loot_gp_by_player(s, ev, pids)
    totals = {
        "contributors": len(set(contrib) | set(points)),
        "participants": int(participants),
        "completions": sum(c["completions"] for c in contrib.values()),
        "points": round(sum(points.values()), 2),
        "tasks": int(task_count),
        "loot_gp": money(sum(loot_gp.values())),
    }
    if not pids:
        return {"event": _summary(ev), "players": [], "totals": totals}

    names = {
        pid: name
        for pid, name in (
            s.query(Player.player_id, Player.player_name)
            .filter(Player.player_id.in_(pids)).all()
        )
    }

    # Top contributed items per player (one grouped query, bucketed).
    by_pid: dict[int, list] = {}
    distinct_names: set[str] = set()
    for pid, mt, qty, drops in (
        s.query(EventCompletion.player_id, EventCompletion.matched_target,
                func.sum(EventCompletion.quantity),
                func.count(EventCompletion.id))
        .filter(EventCompletion.event_id == event_id,
                EventCompletion.status.in_(_APPLIED_STATUSES),
                EventCompletion.player_id.isnot(None),
                EventCompletion.matched_target.isnot(None))
        .group_by(EventCompletion.player_id, EventCompletion.matched_target)
        .all()
    ):
        distinct_names.add(mt)
        by_pid.setdefault(pid, []).append(
            {"name": mt, "quantity": int(qty or 0), "drops": int(drops or 0)})
    item_ids = _resolve_item_ids(s, distinct_names)
    items_by_pid = {
        pid: top_items(lst, item_ids, _PLAYERS_ITEM_PREVIEW)
        for pid, lst in by_pid.items()
    }

    # Bingo EHB per player — the effort that credited nothing.
    from web_api.event_effort import effort_by_player

    show_effort = _effort_visible(s, viewer_id, ev)
    effort = (effort_by_player(s, event_id, pids, boss_limit=5)
              if show_effort else {})

    players = rank_players(
        contrib, points, membership, names, items_by_pid,
        loot_gp=loot_gp)[:_PLAYERS_LIMIT]
    for row in players:
        row["effort"] = effort.get(row["player_id"])
    # Honor the privacy opt-out: a player who hid themselves (or whose
    # linked user did) is shown as "Hidden player" with no id/link to a
    # non-admin viewer — same masking the completion-history read uses.
    if not _is_event_admin(s, viewer_id, ev):
        hidden = hidden_player_ids()
        for row in players:
            if row["player_id"] in hidden:
                row["player_name"] = "Hidden player"
                row["player_id"] = None
    for row in players:  # raw int -> Money envelope at the boundary
        row["loot_gp"] = money(row["loot_gp"])
    if show_effort:
        totals["ehb_hours"] = round(
            sum(float(e.get("ehb_hours") or 0) for e in effort.values()), 2)
        totals["ehb_estimated_hours"] = round(
            sum(float(e.get("ehb_estimated_hours") or 0)
                for e in effort.values()), 2)
    return {"event": _summary(ev), "players": players, "totals": totals}


@events_bp.get("/events/<int:event_id>/players")
async def get_event_players(event_id: int):
    """Public event-wide player contribution leaderboard: every player with at
    least one applied completion (or split points), aggregated ACROSS teams —
    split points, completions/quantity, distinct tasks contributed, their team,
    and the items they pulled (with icon ids). Mirrors the team endpoint's
    restricted-event gating + caching."""
    viewer_id = optional_user_id()

    def _load():
        with db_session() as s:
            ev = s.query(Event).filter(Event.id == event_id).first()
            if not ev:
                return None
            if _is_restricted(ev) and not _can_view_restricted(s, viewer_id, ev):
                _deny_restricted(ev, viewer_id)
                return None
            return event_players_payload(s, ev, viewer_id)

    payload = await asyncio.to_thread(_load)
    if payload is None:
        abort_problem(404, "Event not found", f"No event {event_id}.")
    if viewer_id is not None:
        return private_no_store(jsonify(payload))
    return with_cache_headers(jsonify(payload), max_age=15)


#: How EHE may be displayed. "public" = the team/player surfaces show it;
#: "admins" = only the event managers' effort report does.
EFFORT_VISIBILITY_VALUES = ("public", "admins")


def _effort_visibility_value(raw) -> str:
    """Coerce a submitted visibility to a known value, defaulting to public.
    Deliberately forgiving rather than a 422: an unrecognised value here should
    fall back to today's behaviour, not fail an otherwise valid event save."""
    value = str(raw or "").strip().lower()
    return value if value in EFFORT_VISIBILITY_VALUES else "public"


def _effort_visible(s, viewer_id, ev) -> bool:
    """Whether EHE may be shown on this event's PUBLIC surfaces.

    ``effort_visibility='admins'`` keeps the per-player figure inside the
    managers' effort report: a public "who did the least" column is a social
    problem some clans would rather not have. Effort is still recorded either
    way, and event admins always see it — so flipping the toggle later reveals
    the full history rather than starting from nothing.
    """
    if (getattr(ev, "effort_visibility", None) or "public") != "admins":
        return True
    return _is_event_admin(s, viewer_id, ev)


#: Per-event board/task visibility (web112a). "public" shows the task list,
#: bingo cells, board-game tiles and board images to everyone who can see the
#: event; "admins" keeps them to event admins and event managers, so an event
#: can be played blind or its board held back until the reveal. Scoring,
#: standings and completion notifications carry on regardless.
TASKS_VISIBILITY_VALUES = ("public", "admins")


def _tasks_visibility_value(raw) -> str:
    """Coerce a submitted value to a known one, defaulting to public — the
    same forgiveness as :func:`_effort_visibility_value`, for the same reason:
    a stray value must not fail an otherwise valid event save."""
    value = str(raw or "").strip().lower()
    return value if value in TASKS_VISIBILITY_VALUES else "public"


def _tasks_kept_to_admins(ev) -> bool:
    """The setting alone, viewer-free: does this event hide its tasks?
    Pre-migration rows and legacy objects read as public."""
    return (getattr(ev, "tasks_visibility", None) or "public") == "admins"


def _tasks_visible(s, viewer_id, ev) -> bool:
    """Whether this viewer may see the event's tasks and board.

    Public events never pay for the role lookup; on a hidden one only an event
    admin (group owner/admin, event manager, superadmin) gets through. The
    detail read resolves the admin check once and folds this in itself; every
    other task-bearing read calls this."""
    if not _tasks_kept_to_admins(ev):
        return True
    return _is_event_admin(s, viewer_id, ev)


def _deny_hidden_tasks() -> None:
    """403 for a task-scoped read on an event whose tasks are hidden from the
    viewer. Reasoned (a `code`) so the site can explain rather than 404: the
    event itself is not a secret, only what it asks for."""
    abort_problem(
        403, "Tasks hidden",
        "This event's tasks and board are only visible to its organisers.",
        extra={"code": "event_tasks_hidden"},
    )


def _player_effort(s, event_id: int, player_id: int, *, boss_limit: int = 20):
    """One player's EHE breakdown, or None when they have no tracked effort."""
    from web_api.event_effort import effort_by_player

    return effort_by_player(s, event_id, [player_id],
                            boss_limit=boss_limit).get(player_id)


@events_bp.get("/events/<int:event_id>/effort")
async def get_event_effort(event_id: int):
    """Bingo EHB participation report — event managers only.

    "Five days into a weeklong bingo and someone's last activity was three days
    ago" is the question this answers, so it deliberately lists the WHOLE
    roster, quietest first, including members with no recorded effort at all.
    Admin-gated rather than public: it names people who look inactive, which is
    a leader's call to act on, not a public scoreboard.
    """
    viewer_id = current_user_id()

    def _load():
        with db_session() as s:
            ev = s.query(Event).filter(Event.id == event_id).first()
            if not ev:
                return None
            if not _is_event_admin(s, viewer_id, ev):
                abort_problem(403, "Not permitted",
                              "Only event managers can view the effort report.")
            roster = [
                {"player_id": pid, "player_name": pname, "team_id": tid,
                 "team_name": tname, "joined_at": joined_at}
                for pid, pname, tid, tname, joined_at in (
                    s.query(EventTeamMember.player_id, Player.player_name,
                            EventTeamMember.team_id, EventTeam.name,
                            EventTeamMember.joined_at)
                    .join(EventTeam, EventTeam.id == EventTeamMember.team_id)
                    .outerjoin(Player, Player.player_id == EventTeamMember.player_id)
                    .filter(EventTeamMember.event_id == event_id)
                    .all()
                )
            ]
            from web_api.event_effort import effort_report

            return {"event": _summary(ev), **effort_report(s, event_id, roster)}

    payload = await asyncio.to_thread(_load)
    if payload is None:
        abort_problem(404, "Event not found", f"No event {event_id}.")
    return private_no_store(jsonify(payload))


@events_bp.get("/events/<int:event_id>/players/<int:player_id>")
async def get_event_player(event_id: int, player_id: int):
    """One player's full contribution to an event: every item they pulled (with
    icon ids), their per-task contribution + split points, and recent activity.
    Backs the Players tab's row drill-down."""
    viewer_id = optional_user_id()

    def _load():
        with db_session() as s:
            ev = s.query(Event).filter(Event.id == event_id).first()
            if not ev:
                return None
            if _is_restricted(ev) and not _can_view_restricted(s, viewer_id, ev):
                _deny_restricted(ev, viewer_id)
                return None
            is_admin = _is_event_admin(s, viewer_id, ev)
            # Privacy opt-out: a hidden player's drill-down isn't exposed to a
            # non-admin (the list already masks them to an unlinkable "Hidden
            # player", so this is only reachable by guessing the id).
            if not is_admin and player_id in hidden_player_ids():
                return None
            # Board/task visibility (web112a): the per-task split and the
            # activity labels name tasks; the totals and items do not.
            show_tasks = is_admin or not _tasks_kept_to_admins(ev)

            name = (
                s.query(Player.player_name)
                .filter(Player.player_id == player_id).scalar()
            )
            mem = (
                s.query(EventTeamMember.team_id, EventTeam.name,
                        EventTeam.color, EventTeamMember.role)
                .join(EventTeam, EventTeam.id == EventTeamMember.team_id)
                .filter(EventTeamMember.event_id == event_id,
                        EventTeamMember.player_id == player_id)
                .first()
            )
            applied = (
                s.query(EventCompletion)
                .filter(EventCompletion.event_id == event_id,
                        EventCompletion.player_id == player_id,
                        EventCompletion.status.in_(_APPLIED_STATUSES))
                .order_by(EventCompletion.id.desc())
                .all()
            )
            if not applied and mem is None:
                return None  # not a participant and no contribution -> 404

            item_agg: dict[str, list] = {}   # name -> [quantity, drops]
            task_agg: dict[int, list] = {}    # task_id -> [ledger rows, quantity]
            for c in applied:
                q = int(c.quantity or 1)
                if c.matched_target:
                    a = item_agg.setdefault(c.matched_target, [0, 0])
                    a[0] += q
                    a[1] += 1
                t = task_agg.setdefault(c.task_id, [0, 0])
                t[0] += 1
                t[1] += q

            item_ids = _resolve_item_ids(s, set(item_agg))
            items = sorted(
                ({"name": mt, "item_id": item_ids.get(norm_item_name(mt)),
                  "quantity": q, "drops": d}
                 for mt, (q, d) in item_agg.items()),
                key=lambda r: (-r["quantity"], -r["drops"], r["name"].lower()),
            )

            tpoints = {
                tid: float(p or 0)
                for tid, p in (
                    s.query(EventPlayerPoints.task_id,
                            func.sum(EventPlayerPoints.points))
                    .filter(EventPlayerPoints.event_id == event_id,
                            EventPlayerPoints.player_id == player_id)
                    .group_by(EventPlayerPoints.task_id).all()
                )
            }
            task_meta = {
                t.id: (t.label, t.type)
                for t in s.query(EventTask.id, EventTask.label, EventTask.type)
                .filter(EventTask.event_id == event_id).all()
            }
            # A metric task's stream of progress rows is ONE contribution; item
            # tasks stay one per ledger row (web_api/event_players).
            tasks = sorted(
                ({"task_id": tid,
                  "task_label": task_meta.get(tid, (None, None))[0],
                  "task_type": task_meta.get(tid, (None, None))[1],
                  "completions": task_contributions(
                      task_meta.get(tid, (None, None))[1], rows),
                  "quantity": qty,
                  "points": round(tpoints.get(tid, 0.0), 2)}
                 for tid, (rows, qty) in task_agg.items()),
                key=lambda r: (-r["points"], -r["completions"], -r["quantity"]),
            )

            from services.event_engine import display_note as _dnote

            activity = [
                {
                    "id": c.id,
                    "task_id": c.task_id,
                    "task_label": (task_meta.get(c.task_id, (None, None))[0]
                                   if show_tasks else None),
                    "quantity": int(c.quantity or 1),
                    "source_type": c.source_type,
                    "matched_target": c.matched_target,
                    "note": _dnote(c.note),
                    "created_at": _ts(c.created_at),
                }
                for c in applied[:30]
            ]

            return {
                "event": _summary(ev),
                "player": {
                    "player_id": player_id,
                    "player_name": name or f"Player {player_id}",
                    "team_id": mem[0] if mem else None,
                    "team_name": mem[1] if mem else None,
                    "team_color": mem[2] if mem else None,
                    "role": mem[3] if mem else None,
                    "points": round(sum(tpoints.values()), 2),
                    "completions": sum(t["completions"] for t in tasks),
                    "quantity": sum(int(c.quantity or 1) for c in applied),
                    "tasks_contributed": len(task_agg),
                    "loot_gp": money(
                        loot_gp_by_player(s, ev, [player_id]).get(player_id, 0)
                    ),
                    # Full EHE breakdown here (unlike the list rows): the
                    # drill-down is where "what did they actually grind" is the
                    # question being asked.
                    "effort": (_player_effort(s, event_id, player_id)
                               if _effort_visible(s, viewer_id, ev) else None),
                },
                "items": items,
                "tasks": tasks if show_tasks else [],
                "tasks_hidden": not show_tasks,
                "activity": activity,
            }

    payload = await asyncio.to_thread(_load)
    if payload is None:
        abort_problem(404, "Player not found",
                      f"No contribution for player {player_id} in event {event_id}.")
    if viewer_id is not None:
        return private_no_store(jsonify(payload))
    return with_cache_headers(jsonify(payload), max_age=15)


def team_task_breakdown(s, event_id: int, task, team) -> dict:
    """One team's item-level progress on one task (GET .../breakdown).
    Also behind the plugin's event window (api/routes/plugin_events.py), so
    both read the same checklist."""
    # Lazy: event_breakdown pulls in services.event_engine, which the unit-test
    # conftest stubs — a module-level import breaks test collection.
    from web_api.event_breakdown import build_task_breakdown

    task_dict = {
        "id": task.id, "type": task.type, "label": task.label,
        "target": task.target or None, "target_value": task.target_value,
        "points": int(task.points or 0), "config": task.config or None,
    }
    # Uncapped: this is the detail read, so every requirement must be
    # named. The 12-icon collage budget is for board art only.
    _attach_task_tiles(s, [task_dict], cap=None)

    rows = (
        s.query(EventCompletion)
        .filter(EventCompletion.event_id == event_id,
                EventCompletion.task_id == task.id,
                EventCompletion.team_id == team.id,
                EventCompletion.status.in_(_APPLIED_STATUSES))
        .order_by(EventCompletion.id.desc())
        .all()
    )
    pending_rows = (
        s.query(EventCompletion)
        .filter(EventCompletion.event_id == event_id,
                EventCompletion.task_id == task.id,
                EventCompletion.team_id == team.id,
                EventCompletion.status == "pending")
        .order_by(EventCompletion.id.desc())
        .all()
    )
    progress_row = (
        s.query(EventProgress)
        .filter(EventProgress.task_id == task.id, EventProgress.team_id == team.id)
        .first()
    )
    pids = {r.player_id for r in rows if r.player_id}
    player_names: dict[int, str] = {}
    if pids:
        for pid, name in (
            s.query(Player.player_id, Player.player_name)
            .filter(Player.player_id.in_(pids)).all()
        ):
            player_names[pid] = name

    # Team-aware threshold (whole_team pb tasks scale to the roster).
    from services.event_engine import effective_threshold

    target_override = effective_threshold(
        s, {"type": task.type, "target_value": task.target_value,
            "config": task.config}, team.id)
    return build_task_breakdown(
        task_dict, task_dict.get("tile"), rows, progress_row,
        {"id": team.id, "name": team.name}, player_names, _ts,
        pending_rows=pending_rows, target_override=target_override,
    )


@events_bp.get("/events/<int:event_id>/tasks/<int:task_id>/breakdown")
async def get_task_breakdown(event_id: int, task_id: int):
    """Per-(task, team) item-level progress: which required items/requirements a
    team has obtained vs still needs, plus who contributed. ``team_id`` query
    param selects the team (defaults to the viewer's own team, else the current
    leader). Reconstructed from the applied ledger — see web_api/event_breakdown.
    """
    viewer_id = optional_user_id()
    team_arg = request.args.get("team_id") or request.args.get("teamId")

    def _load():
        with db_session() as s:
            ev = s.query(Event).filter(Event.id == event_id).first()
            if not ev:
                return None
            if _is_restricted(ev) and not _can_view_restricted(s, viewer_id, ev):
                _deny_restricted(ev, viewer_id)
                return None
            # Board/task visibility (web112a): this read is about one task by
            # name — nothing of it is for a viewer the board is hidden from.
            if not _tasks_visible(s, viewer_id, ev):
                _deny_hidden_tasks()
            task = (
                s.query(EventTask)
                .filter(EventTask.id == task_id, EventTask.event_id == event_id)
                .first()
            )
            if task is None:
                return None
            teams = (
                s.query(EventTeam)
                .filter(EventTeam.event_id == event_id)
                .order_by(EventTeam.score.desc(), EventTeam.id.asc())
                .all()
            )
            if not teams:
                return {"__no_teams__": True}

            team = None
            if team_arg:
                try:
                    tid = int(team_arg)
                except (TypeError, ValueError):
                    tid = None
                team = next((t for t in teams if t.id == tid), None)
            if team is None and viewer_id is not None:
                # Default to the viewer's own team — the thing they care about.
                my_pids = [
                    pid for (pid,) in
                    s.query(Player.player_id).filter(Player.user_id == viewer_id).all()
                ]
                if my_pids:
                    vt = (
                        s.query(EventTeamMember.team_id)
                        .filter(EventTeamMember.player_id.in_(my_pids),
                                EventTeamMember.team_id.in_([t.id for t in teams]))
                        .first()
                    )
                    if vt:
                        team = next((t for t in teams if t.id == vt[0]), None)
            if team is None:
                team = teams[0]

            return team_task_breakdown(s, event_id, task, team)

    payload = await asyncio.to_thread(_load)
    if payload is None:
        abort_problem(404, "Not found", f"No task {task_id} in event {event_id}.")
    if payload.get("__no_teams__"):
        abort_problem(409, "No teams", "This event has no teams yet.")
    if viewer_id is not None:
        return private_no_store(jsonify(payload))
    return with_cache_headers(jsonify(payload), max_age=15)


@events_bp.get("/events/<int:event_id>/tasks/<int:task_id>/requirements")
async def get_task_requirements(event_id: int, task_id: int):
    """What actually satisfies this task — every qualifying item/pet/NPC named
    and icon-resolved, with no per-team progress.

    The companion to ``/breakdown``: that one answers "how far has my team
    got", this one answers the question a participant asks first — *which
    pets/items count?* Team-independent, so it also serves events with no
    teams yet and the organiser's own proof-read of a task they just built.
    See web_api/task_requirements.py.
    """
    from web_api.task_requirements import (build_requirements, requirement_spec,
                                           spec_requirement_names)

    viewer_id = optional_user_id()

    def _load():
        with db_session() as s:
            ev = s.query(Event).filter(Event.id == event_id).first()
            if not ev:
                return None
            if _is_restricted(ev) and not _can_view_restricted(s, viewer_id, ev):
                _deny_restricted(ev, viewer_id)
                return None
            # Board/task visibility (web112a): this read is about one task by
            # name — nothing of it is for a viewer the board is hidden from.
            if not _tasks_visible(s, viewer_id, ev):
                _deny_hidden_tasks()
            task = (
                s.query(EventTask)
                .filter(EventTask.id == task_id, EventTask.event_id == event_id)
                .first()
            )
            if task is None:
                return None
            spec = requirement_spec({
                "id": task.id, "type": task.type, "label": task.label,
                "target": task.target or None, "target_value": task.target_value,
                "config": task.config or None,
            })
            item_names, npc_names = spec_requirement_names(spec)
            item_ids, npc_ids = _resolve_icon_ids(s, item_names, npc_names)
            payload = build_requirements(spec, item_ids, npc_ids)
            payload["task_id"] = task.id
            payload["label"] = task.label
            return payload

    payload = await asyncio.to_thread(_load)
    if payload is None:
        abort_problem(404, "Not found", f"No task {task_id} in event {event_id}.")
    # Requirements are a property of the task, not of the viewer or a team —
    # safe to cache for anyone who can see the event at all.
    return with_cache_headers(jsonify(payload), max_age=60)


@events_bp.get("/events/<int:event_id>/loot-sweep")
async def get_loot_sweep_board(event_id: int):
    """Loot Sweep live board: every ``loot_sweep`` "set" task with, per team,
    the per-item receipt counts, decayed points, and set-bonus status. Rebuilt
    from the applied ledger via services/loot_sweep.py — the same scoring the
    engine folds — so the board can never disagree with ``EventTeam.score``.

    ``sets[].items`` (config order) carries the item defs (id/name/points/cap);
    each ``sets[].teams[].items`` is the SAME-INDEXED per-item ``{count,
    scored, points}`` so the grid maps by position. Any event kind is served
    (a standard event could carry a loot_sweep task), keyed off the task type.
    """
    # Lazy: services is stubbed by the unit-test conftest.
    from db import NpcList
    from web_api.routes.profiles import npc_names_category
    from services.loot_sweep import (LootSweepConfig, counts_from_rows, score_counts,
                                     icon_ids_for, _norm)

    viewer_id = optional_user_id()

    def _load():
        with db_session() as s:
            ev = s.query(Event).filter(Event.id == event_id).first()
            if not ev:
                return None
            if _is_restricted(ev) and not _can_view_restricted(s, viewer_id, ev):
                _deny_restricted(ev, viewer_id)
                return None
            # Board/task visibility (web112a): the sets ARE the tasks.
            if not _tasks_visible(s, viewer_id, ev):
                _deny_hidden_tasks()
            from web_api.loot_sweep_order import ordered as _sweep_ordered

            # The organiser's set order (web_api.loot_sweep_order), else id.
            tasks = _sweep_ordered(
                s.query(EventTask)
                .filter(EventTask.event_id == event_id, EventTask.type == "loot_sweep")
                .all()
            )
            teams = (
                s.query(EventTeam)
                .filter(EventTeam.event_id == event_id)
                .order_by(EventTeam.score.desc(), EventTeam.id.asc())
                .all()
            )
            team_meta = [
                {"id": t.id, "name": t.name, "color": t.color, "score": score_num(t.score)}
                for t in teams
            ]
            base = {"event_id": event_id, "kind": ev.kind, "teams": team_meta, "sets": []}
            # Render the set/item structure even with no teams yet (a fresh
            # draft) — the board shows the boss sets greyed-out. Only bail when
            # there are no loot_sweep tasks at all.
            if not tasks:
                return base

            task_ids = [t.id for t in tasks]
            rows_by: dict = {}
            for r in (
                s.query(EventCompletion)
                .filter(EventCompletion.event_id == event_id,
                        EventCompletion.task_id.in_(task_ids),
                        EventCompletion.status.in_(_APPLIED_STATUSES))
                .all()
            ):
                rows_by.setdefault((r.task_id, r.team_id), []).append(r)

            cfgs = [(task, LootSweepConfig(task.config)) for task in tasks]
            # Resolve group NPCs -> ids so the board can show the boss's own
            # artwork (npcdb/{id}.png) when no custom image_url is set.
            all_npcs = {n for _t, cfg in cfgs for g in cfg.groups for n in g.npcs}
            npc_id_by_name: dict = {}
            if all_npcs:
                for nid, nname in (s.query(NpcList.npc_id, NpcList.npc_name)
                                   .filter(NpcList.npc_name.in_(list(all_npcs))).all()):
                    npc_id_by_name.setdefault(nname, nid)

            # Resolve match_name -> item id so a pooled/virtual entry can show a
            # cluster of the real pieces it stands for (the label itself has no
            # icon). Item names are case-insensitive in the DB collation.
            from db import ItemList
            all_aliases = {a for _t, cfg in cfgs for g in cfg.groups
                           for it in g.items for a in it.match_names}
            item_id_by_name: dict = {}
            if all_aliases:
                for iid, iname in (s.query(ItemList.item_id, ItemList.item_name)
                                   .filter(ItemList.item_name.in_(list(all_aliases))).all()):
                    item_id_by_name.setdefault(_norm(iname), iid)

            for task, cfg in cfgs:
                # Config-derived group/item defs (order matches the per-team
                # breakdown below, so the grid maps by position).
                groups_def = [
                    {
                        "label": g.label, "npcs": g.npcs,
                        "npc_id": next((npc_id_by_name.get(n) for n in g.npcs
                                        if npc_id_by_name.get(n) is not None), None),
                        "image_url": g.image_url,
                        "bonus_points": g.bonus_points, "bonus_max": g.bonus_max,
                        "items": [
                            {"item_id": it.item_id, "item_name": it.name,
                             "points": score_num(it.points), "awards_per_tier": it.awards_per_tier,
                             "max_awards": it.max_awards,
                             "counts_for_group": it.counts_for_group, "source": it.source,
                             "required": it.required, "match_names": it.match_names,
                             "virtual": it.virtual, "per_drop": it.per_drop,
                             "icon_ids": icon_ids_for(it, item_id_by_name),
                             # XP / KC entries: every `per` XP or kills is a
                             # receipt (services.loot_sweep.METRIC_SOURCES).
                             **({"per": it.per, "skill": it.skill,
                                 "metric_npcs": g.metric_npcs(it)}
                                if it.source in ("xp", "kc") else {})}
                            for it in g.items
                        ],
                    }
                    for g in cfg.groups
                ]
                teams_out = []
                for t in teams:
                    b = score_counts(
                        counts_from_rows(rows_by.get((task.id, t.id), []), cfg), cfg)
                    teams_out.append({
                        "team_id": t.id,
                        "total": score_num(b["total"]),
                        "set_completions": b["set_completions"],
                        "set_awarded": b["set_awarded"],
                        "set_total": score_num(b["set_total"]),
                        "groups": [
                            {
                                "completions": gb["completions"], "awarded": gb["awarded"],
                                "bonus_total": score_num(gb["bonus_total"]),
                                "item_total": score_num(gb["item_total"]),
                                "items": [
                                    {"count": bi["count"], "scored": bi["scored"],
                                     "points": score_num(bi["points"]),
                                     **({"progress": bi["progress"]}
                                        if "progress" in bi else {})}
                                    for bi in gb["items"]
                                ],
                            }
                            for gb in b["groups"]
                        ],
                    })
                base["sets"].append({
                    "task_id": task.id,
                    "label": task.label,
                    # Content heading for the board's category tabs (raids,
                    # gwd, dt2, bosses, slayer, wilderness, group, skilling,
                    # other), from the same classifier as the loot tracker.
                    "category": npc_names_category(
                        [n for g in cfg.groups for n in g.npcs]
                        + [g.label for g in cfg.groups] + [task.label]),
                    "decay_percent": cfg.decay_percent,
                    "decay_mode": cfg.decay_mode,
                    "set_bonus_points": cfg.set_bonus_points,
                    "set_bonus_max": cfg.set_bonus_max,
                    "groups": groups_def,
                    "teams": teams_out,
                })
            return base

    payload = await asyncio.to_thread(_load)
    if payload is None:
        abort_problem(404, "Event not found", f"No event {event_id}.")
    if viewer_id is not None:
        return private_no_store(jsonify(payload))
    return with_cache_headers(jsonify(payload), max_age=15)


@events_bp.get("/events/<int:event_id>/loot-sweep/summary")
async def get_loot_sweep_summary(event_id: int):
    """Compact Loot Sweep standings — the Discord-image view (a leaderboard, not
    the full per-item matrix, which is far too big to screenshot for a 300-item
    game-wide sweep). Per team: rank, score, sets completed / total, and the top
    contributing sets (label + boss npc_id + points). Rebuilt from the applied
    ledger via services/loot_sweep.py, so it can never disagree with the full
    board or ``EventTeam.score``.

    Powers ``/board-image/{id}`` for loot_sweep events (services/event_board_image.py)
    and any lightweight standings widget."""
    from db import NpcList
    from services.loot_sweep import LootSweepConfig, counts_from_rows, score_counts

    viewer_id = optional_user_id()
    render_bypass = render_token_authorized()  # the board-image page's token
    top_n = 3  # contributing sets shown per team

    def _load():
        with db_session() as s:
            ev = s.query(Event).filter(Event.id == event_id).first()
            if not ev:
                return None
            if (_is_restricted(ev) and not render_bypass
                    and not _can_view_restricted(s, viewer_id, ev)):
                _deny_restricted(ev, viewer_id)
                return None
            # Board/task visibility (web112a): the top sets name tasks. The
            # render token still reads it — its picture only reaches admins
            # (services/event_board_image._collect_render_inputs).
            if not render_bypass and not _tasks_visible(s, viewer_id, ev):
                _deny_hidden_tasks()
            from web_api.loot_sweep_order import ordered as _sweep_ordered

            tasks = _sweep_ordered(
                s.query(EventTask)
                .filter(EventTask.event_id == event_id, EventTask.type == "loot_sweep")
                .all())
            teams = (s.query(EventTeam)
                     .filter(EventTeam.event_id == event_id)
                     .order_by(EventTeam.score.desc(), EventTeam.id.asc()).all())
            base = {"event_id": event_id, "event_name": ev.name, "status": ev.status,
                    "sets_total": len(tasks), "teams": []}
            if not tasks:
                base["teams"] = [
                    {"team_id": t.id, "rank": i + 1, "name": t.name, "color": t.color,
                     "score": score_num(t.score), "sets_completed": 0, "top_sets": []}
                    for i, t in enumerate(teams)]
                return base

            task_ids = [t.id for t in tasks]
            rows_by: dict = {}
            for r in (s.query(EventCompletion)
                      .filter(EventCompletion.event_id == event_id,
                              EventCompletion.task_id.in_(task_ids),
                              EventCompletion.status.in_(_APPLIED_STATUSES)).all()):
                rows_by.setdefault((r.task_id, r.team_id), []).append(r)

            cfgs = [(task, LootSweepConfig(task.config)) for task in tasks]
            # First-group NPC per task → id, for the board's boss art.
            first_npc = {task.id: (cfg.groups[0].npcs[0] if cfg.groups and cfg.groups[0].npcs
                                   else None) for task, cfg in cfgs}
            npc_id_by_name: dict = {}
            wanted = {n for n in first_npc.values() if n}
            if wanted:
                for nid, nname in (s.query(NpcList.npc_id, NpcList.npc_name)
                                   .filter(NpcList.npc_name.in_(list(wanted))).all()):
                    npc_id_by_name.setdefault(nname, nid)

            for rank, t in enumerate(teams, start=1):
                completed = 0
                contribs = []  # (points, label, npc_id)
                for task, cfg in cfgs:
                    b = score_counts(counts_from_rows(rows_by.get((task.id, t.id), []), cfg), cfg)
                    if b["set_completions"] >= 1:
                        completed += 1
                    if b["total"] > 0:
                        contribs.append((b["total"], task.label,
                                         npc_id_by_name.get(first_npc.get(task.id))))
                contribs.sort(key=lambda c: c[0], reverse=True)
                base["teams"].append({
                    "team_id": t.id, "rank": rank, "name": t.name, "color": t.color,
                    "score": score_num(t.score), "sets_completed": completed,
                    "top_sets": [{"label": lbl, "npc_id": nid, "points": score_num(pts)}
                                 for pts, lbl, nid in contribs[:top_n]],
                })
            return base

    payload = await asyncio.to_thread(_load)
    if payload is None:
        abort_problem(404, "Event not found", f"No event {event_id}.")
    if viewer_id is not None:
        return private_no_store(jsonify(payload))
    return with_cache_headers(jsonify(payload), max_age=15)


@events_bp.get("/events/<int:event_id>/loot-sweep/receipts")
async def get_loot_sweep_receipts(event_id: int):
    """Per-team receipt ledger for ONE loot_sweep item — powers the board's
    hover card: who pulled each receipt, when, the points it credited, and the
    screenshot proof when the ledger row carries one.

    Query: ``task_id`` (the loot_sweep set task) + ``item`` (item name,
    normalized server-side to the config key) + optional ``group`` (the
    group's index in the set — needed when the item repeats across groups,
    e.g. Dragon 2h under two wilderness bosses; without it the first group
    listing the item answers). Receipts come back in credit
    order per team; ``n`` is the 1-based ordinal of the row's FIRST receipt
    (a quantity-3 stack consumes ordinals n..n+2), and ``points`` is exactly
    what that row added under the decay schedule (0 once past the cap) — the
    same ``item_points`` fold the engine scores with, so the card can never
    disagree with the board."""
    from db import Player
    from services.loot_sweep import LootSweepConfig, _norm, icon_ids_for, item_points

    viewer_id = optional_user_id()
    try:
        task_id = int(request.args.get("task_id", ""))
    except ValueError:
        abort_problem(400, "Bad request", "task_id must be an integer.")
    item_q = (request.args.get("item") or "").strip()
    if not item_q:
        abort_problem(400, "Bad request", "item is required.")
    group_q = request.args.get("group")
    group_idx = None
    if group_q not in (None, ""):
        try:
            group_idx = int(group_q)
        except ValueError:
            abort_problem(400, "Bad request", "group must be an integer.")

    def _load():
        nonlocal group_idx
        with db_session() as s:
            ev = s.query(Event).filter(Event.id == event_id).first()
            if not ev:
                return None
            if _is_restricted(ev) and not _can_view_restricted(s, viewer_id, ev):
                _deny_restricted(ev, viewer_id)
                return None
            # Board/task visibility (web112a): receipts are read per set.
            if not _tasks_visible(s, viewer_id, ev):
                _deny_hidden_tasks()
            task = (
                s.query(EventTask)
                .filter(EventTask.id == task_id,
                        EventTask.event_id == event_id,
                        EventTask.type == "loot_sweep")
                .first()
            )
            if not task:
                return None
            cfg = LootSweepConfig(task.config)
            key = _norm(item_q)
            # An entry answers for its own name or any of its match_names
            # aliases (the vestige + gold-ring case).
            if group_idx is None:
                group_idx = cfg.route(key)
            if group_idx is None or not 0 <= group_idx < len(cfg.groups):
                return None
            item = next((i for i in cfg.groups[group_idx].items if key in i.match_keys), None)
            if item is None:
                return None
            # Batch 2: this endpoint used to hydrate the task's ENTIRE ledger
            # to fold one item's receipts. The fold only ever advances on
            # rows whose normalized matched_target is this item's, so first
            # resolve which RAW target strings normalize into it (a cheap
            # DISTINCT over one indexed column), then fetch only those rows.
            distinct_targets = [
                t for (t,) in
                s.query(EventCompletion.matched_target)
                .filter(EventCompletion.event_id == event_id,
                        EventCompletion.task_id == task_id,
                        EventCompletion.status.in_(_APPLIED_STATUSES))
                .distinct().all()
            ]
            wanted_targets = [
                t for t in distinct_targets
                if t is not None and _norm(t) in item.match_keys
            ]
            if not wanted_targets:
                rows = []
            else:
                rows = (
                    s.query(EventCompletion, Player.player_name)
                    .outerjoin(Player, Player.player_id == EventCompletion.player_id)
                    .filter(EventCompletion.event_id == event_id,
                            EventCompletion.task_id == task_id,
                            EventCompletion.status.in_(_APPLIED_STATUSES),
                            EventCompletion.matched_target.in_(wanted_targets),
                            EventCompletion.team_id.isnot(None),
                            # NULL-safe: NULL source_type is NOT a bonus row.
                            sa_or(EventCompletion.source_type.is_(None),
                                  EventCompletion.source_type != "bonus"))
                    .order_by(EventCompletion.created_at.asc(),
                              EventCompletion.id.asc())
                    .all()
                )
            teams: dict[int, dict] = {}
            cum: dict[int, int] = {}
            metric = item.source in ("xp", "kc")
            for r, player_name in rows:
                if (r.source_type or "") == "bonus":
                    continue
                if r.team_id is None or _norm(r.matched_target) not in item.match_keys:
                    continue
                # A name shared across groups: only this group's receipts.
                if cfg.route(r.matched_target, r.matched_npc) != group_idx:
                    continue
                qty = max(int(r.quantity or 1), 1)
                raw_before = cum.get(r.team_id, 0)
                cum[r.team_id] = raw_before + qty
                before, after = raw_before, raw_before + qty
                if metric:
                    # An XP / KC entry: rows hold raw XP or kills; only a row
                    # that crossed a step is a receipt worth listing.
                    before, after = before // item.per, after // item.per
                    teams.setdefault(r.team_id, {"team_id": r.team_id, "receipts": []})[
                        "progress"] = raw_before + qty
                    if after == before:
                        continue
                    qty = after - before
                pts = (
                    item_points(item.points, after, item.max_awards,
                                cfg.decay_percent, item.awards_per_tier, cfg.decay_mode)
                    - item_points(item.points, before, item.max_awards,
                                  cfg.decay_percent, item.awards_per_tier, cfg.decay_mode)
                )
                entry = teams.setdefault(r.team_id, {"team_id": r.team_id, "receipts": []})
                entry["receipts"].append({
                    "n": before + 1,
                    "quantity": qty,
                    "player_id": r.player_id,
                    "player_name": player_name,
                    "received_at": int(r.created_at.timestamp()) if r.created_at else None,
                    # 2-decimal points (score_num keeps clean receipts as ints)
                    "points": score_num(pts),
                    # The name that actually dropped (may be an alias).
                    "matched_name": r.matched_target,
                    "proof_url": r.proof_url,
                    "source_type": r.source_type,
                })
            # Per-piece icons for a pooled/virtual entry (label first has none).
            from db import ItemList
            alias_ids: dict = {}
            if item.match_names:
                for iid, iname in (s.query(ItemList.item_id, ItemList.item_name)
                                   .filter(ItemList.item_name.in_(item.match_names)).all()):
                    alias_ids.setdefault(_norm(iname), iid)
            icon_ids = icon_ids_for(item, alias_ids)
            return {
                "event_id": event_id,
                "task_id": task_id,
                "group": group_idx,
                "item_name": item.name,
                "item_id": item.item_id,
                "virtual": item.virtual,
                "required": item.required,
                "match_names": item.match_names,
                "icon_ids": icon_ids,
                "teams": list(teams.values()),
                **({"source": item.source, "per": item.per, "skill": item.skill,
                    "metric_npcs": cfg.groups[group_idx].metric_npcs(item)}
                   if metric else {}),
            }

    payload = await asyncio.to_thread(_load)
    if payload is None:
        abort_problem(404, "Not found", f"No event {event_id}, or no such set/item.")
    if viewer_id is not None:
        return private_no_store(jsonify(payload))
    return with_cache_headers(jsonify(payload), max_age=15)


def _history_fold(tasks: dict, all_rows: list) -> tuple[dict, set]:
    """``({completion_id: points that row credited}, {ids that COMPLETED})``.

    The two travel separately because a task's face ``points`` is legitimately
    allowed to be 0 — a bingo tile scored purely by line/blackout bonuses is
    worth 0 on its own — so "this row scored" is NOT "this row finished
    something" and no caller may infer one from the other.

    loot_sweep tasks use the exact incremental receipt fold, and every receipt
    that matched a configured item is a discrete acquisition (decay pricing the
    n-th duplicate at 0 doesn't demote it to a progress tick). Every other task
    type credits its face ``points`` to the row that pushes a team's summed
    progress across the completion threshold (exact for simple count tasks, a
    reasonable approximation for distinct/grouped goals) and 0 to partial rows;
    that crossing row is the completion. The task's face value travels
    separately as ``task_points`` so the UI never has to infer it."""
    from collections import defaultdict

    from services.event_engine import _task_to_dict, completion_threshold
    from services.loot_sweep import LootSweepConfig, receipt_points_by_row

    by_task: dict = defaultdict(list)
    for r in all_rows:
        by_task[r.task_id].append(r)

    out: dict = {}
    completed: set = set()
    for task_id, rows in by_task.items():
        task = tasks.get(task_id)
        if task is None:
            for r in rows:
                out[r.id] = 0.0
            continue
        if task.type == "loot_sweep":
            config = LootSweepConfig(task.config)
            out.update(receipt_points_by_row(rows, config))
            keys = {k for it in config.all_items() for k in it.match_keys}
            for r in rows:
                if r.matched_target and norm_item_name(r.matched_target) in keys:
                    completed.add(r.id)
            continue
        try:
            threshold = max(int(completion_threshold(_task_to_dict(task))), 1)
        except Exception:
            threshold = 1
        face = float(task.points or 0)
        cum: dict = defaultdict(int)
        done: set = set()
        for r in rows:  # already global created-asc; monotonic per team
            pts = 0.0
            tid = r.team_id
            if tid is not None and tid not in done:
                before = cum[tid]
                after = before + max(int(r.quantity or 1), 1)
                cum[tid] = after
                if before < threshold <= after:
                    pts = face
                    done.add(tid)
                    completed.add(r.id)
            out[r.id] = pts
    return out, completed


_HISTORY_MODES = ("all", "completions", "progress")
# Admin actions that are never "progress" even when they land mid-threshold:
# a manual award and a bingo line/blackout bonus are each a discrete event a
# reader wants to see (bonus rows carry their granted points in ``quantity``,
# so the threshold fold can't price them — see award_bingo_bonuses).
_HISTORY_NOTABLE_SOURCES = ("manual", "bonus")


def _is_completion_entry(e: dict) -> bool:
    """True when a history entry finished something, as opposed to nudging a
    number forward.

    Keyed off the ``completed`` flag :func:`_history_fold` sets on exactly the
    row that crossed a task's completion threshold (and on every matched
    loot_sweep receipt) — NOT off credited points: a zero-point task is legal
    and common, and pricing its finishing row at 0.0 must not demote it to a
    progress tick. A loot_value task's 400 intermediate drops and a kc task's
    49 non-final kills carry no flag."""
    return bool(e.get("completed")) or (e.get("source_type") in _HISTORY_NOTABLE_SOURCES)


def _collapse_progress(entries: list) -> list:
    """Fold each run of consecutive progress rows by the same (player, task,
    team) into one "advanced N times" entry.

    A GP/KC task mints a ledger row per drop/kill, so one active player buries
    the timeline in ticks that say nothing individually. The codebase already
    treats repeated rows on those task types as a SINGLE contribution
    (:func:`web_api.event_players.is_metric_task`); this is that rule applied to
    the timeline. Only adjacent, non-scoring, note-less rows on metric tasks
    merge, so nothing that earned points or carries an organizer's note is ever
    hidden behind a count, and a masked "Hidden player" row never merges at all.

    ``entries`` is newest-first and stays that way; merged rows gain
    ``collapsed`` (rows folded in) and ``collapsed_since`` (the oldest folded
    row's timestamp), and drop ``matched_target`` because the items/targets
    across a run aren't one name."""

    def _mergeable(e: dict) -> bool:
        # player_id is required, not just compared: a masked row reaches a
        # non-admin viewer as (None, "Hidden player"), so two different hidden
        # players would otherwise fold into one run.
        return (not _is_completion_entry(e) and not e.get("note")
                and e.get("player_id") is not None
                and is_metric_task(e.get("task_type")))

    out: list = []
    for e in entries:
        prev = out[-1] if out else None
        if (prev is not None and _mergeable(e) and _mergeable(prev)
                and prev.get("task_id") == e.get("task_id")
                and prev.get("team_id") == e.get("team_id")
                and prev.get("player_id") == e.get("player_id")):
            merged = dict(prev)
            merged["collapsed"] = int(prev.get("collapsed") or 1) + 1
            merged["quantity"] = int(prev.get("quantity") or 0) + int(e.get("quantity") or 0)
            merged["collapsed_since"] = e.get("created_at")
            merged["matched_target"] = None
            merged["proof_url"] = prev.get("proof_url") or e.get("proof_url")
            out[-1] = merged
            continue
        out.append(e)
    return out


def completion_history_payload(s, ev, viewer_id, *, team_arg=None, task_arg=None,
                               player_q="", mode="all", source_filter=None,
                               type_filter=None, collapse=True, page=1, limit=50):
    """The /events/{id}/completions/history body past the visibility gate,
    shared with the plugin's event window (api/routes/plugin_events.py)."""
    from db import Player
    from services.event_engine import display_note

    event_id = ev.id
    is_admin = _is_event_admin(s, viewer_id, ev)

    task_rows = s.query(EventTask).filter(EventTask.event_id == event_id).all()
    tasks = {t.id: t for t in task_rows}
    # All tasks, for every viewer past the event gate — see the same
    # note in get_event_team_contributions (EventTask.visibility is
    # library sharing, not an audience).
    visible_task_ids = set(tasks)
    # Board/task visibility (web112a): the history keeps its rows —
    # who scored, for which team, when — minus the task names.
    hide_labels = not is_admin and _tasks_kept_to_admins(ev)

    base = {
        "event_id": event_id,
        "kind": getattr(ev, "kind", "standard") or "standard",
        "is_admin": bool(is_admin),
    }
    if not visible_task_ids:
        return {**base, "entries": [],
                "meta": {"page": page, "limit": limit, "total": 0,
                         "mode": mode, "completions_total": 0,
                         "progress_total": 0}}

    # Batch 2 scale rework. The per-row points are a stateful fold
    # over the ordered ledger (cumulative threshold crossing per
    # team; loot_sweep receipt decay per (team, item)), so a page
    # can't be computed from page rows alone. Two levers instead:
    # - teamId/taskId push into SQL — exact, because both folds are
    #   keyed by (task, team) and never read across the filter; and
    # - the expensive UNFILTERED view builds its entry list once per
    #   ledger version (max completion id) and serves pages from a
    #   short Redis cache — hot events stop re-folding the whole
    #   ledger for every viewer. (A revoke doesn't mint an id, so a
    #   revoked row can linger for up to the 30s TTL.)
    entries_all = None
    cache_key = None
    if team_arg is None and task_arg is None:
        try:
            from utils.redis import redis_client as _rc

            version = (
                s.query(func.max(EventCompletion.id))
                .filter(EventCompletion.event_id == event_id)
                .scalar() or 0
            )
            # v2 = entries carry ``completed``; v3 = no task-library
            # filter (a v2 public blob is missing library-private rows).
            cache_key = (
                f"events:{event_id}:history:v3:"
                f"{'admin' if is_admin else 'blind' if hide_labels else 'pub'}"
                f":{version}")
            cached = _rc.client.get(cache_key)
            if cached:
                entries_all = json.loads(cached)
        except Exception:
            cache_key = None

    if entries_all is None:
        rows_q = (
            s.query(EventCompletion)
            .filter(EventCompletion.event_id == event_id,
                    EventCompletion.status.in_(_APPLIED_STATUSES),
                    EventCompletion.task_id.in_(visible_task_ids))
        )
        if team_arg is not None:
            rows_q = rows_q.filter(EventCompletion.team_id == team_arg)
        if task_arg is not None:
            rows_q = rows_q.filter(EventCompletion.task_id == task_arg)
        all_rows = (
            rows_q
            .order_by(EventCompletion.created_at.asc(),
                      EventCompletion.id.asc())
            .all()
        )
        points_by_row, completed_rows = _history_fold(tasks, all_rows)

        team_names = dict(
            s.query(EventTeam.id, EventTeam.name)
            .filter(EventTeam.event_id == event_id).all()
        )
        pids = {r.player_id for r in all_rows if r.player_id}
        pnames: dict = {}
        phidden: set = set()
        if pids:
            for pid, name, hidden in (
                s.query(Player.player_id, Player.player_name, Player.hidden)
                .filter(Player.player_id.in_(pids)).all()
            ):
                pnames[pid] = name
                if hidden:
                    phidden.add(pid)
        hidden_global = hidden_player_ids()

        entries_all = []
        for r in reversed(all_rows):  # newest-first
            is_hidden = bool(r.player_id and
                             (r.player_id in phidden or r.player_id in hidden_global))
            if is_hidden and not is_admin:
                disp_name, disp_pid = "Hidden player", None
            else:
                disp_name, disp_pid = pnames.get(r.player_id), r.player_id
            task = tasks.get(r.task_id)
            entries_all.append({
                "completion_id": r.id,
                "task_id": r.task_id,
                "task_label": task.label if (task and not hide_labels) else None,
                "task_type": task.type if task else None,
                "task_points": int(task.points or 0) if task else 0,
                "team_id": r.team_id,
                "team_name": team_names.get(r.team_id),
                "player_id": disp_pid,
                "player_name": disp_name,
                "hidden": is_hidden,
                "matched_target": r.matched_target,
                "quantity": int(r.quantity or 1),
                "points": score_num(points_by_row.get(r.id, 0.0)),
                "completed": r.id in completed_rows,
                "source_type": r.source_type,
                "status": r.status,
                "proof_url": r.proof_url,
                "note": display_note(r.note),
                "created_at": _ts(r.created_at),
            })
        if cache_key is not None:
            try:
                from utils.redis import redis_client as _rc

                _rc.client.set(cache_key, json.dumps(entries_all), ex=30)
            except Exception:
                pass

    # View filters run over the BUILT list, not in SQL — deliberately.
    # Unlike teamId/taskId (which the points fold is keyed by, so
    # pushing them down stays exact), dropping progress rows from the
    # query would change what the cumulative fold sees and mis-price
    # the very rows we keep. Filtering here also keeps every mode on
    # the 30s Redis fast path above, which caches the unfiltered
    # superset once per ledger version for all viewers.
    entries = entries_all
    if source_filter is not None:
        entries = [e for e in entries
                   if (e.get("source_type") or "") in source_filter]
    if type_filter is not None:
        entries = [e for e in entries
                   if (e.get("task_type") or "") in type_filter]
    if player_q:
        entries = [e for e in entries
                   if e.get("player_name")
                   and rsn_contains(e["player_name"], player_q)]

    # Counted before `mode` narrows, so the UI can label its toggle
    # ("N progress updates hidden") without a second request.
    completions_total = sum(1 for e in entries if _is_completion_entry(e))
    progress_total = len(entries) - completions_total
    if mode == "completions":
        entries = [e for e in entries if _is_completion_entry(e)]
    elif mode == "progress":
        entries = [e for e in entries if not _is_completion_entry(e)]
    if mode != "completions" and collapse:
        entries = _collapse_progress(entries)

    total = len(entries)
    start = (page - 1) * limit
    return {**base, "entries": entries[start:start + limit],
            "meta": {"page": page, "limit": limit, "total": total,
                     "mode": mode,
                     "completions_total": completions_total,
                     "progress_total": progress_total}}


@events_bp.get("/events/<int:event_id>/completions/history")
async def get_completion_history(event_id: int):
    """Public, read-only timeline of applied task completions — the centralized
    "where the points came from" view for loot_sweep and every other kind.

    Applied rows (``auto``/``confirmed``/``manual``) on every task are visible
    to anyone who can view the event (task names blanked when the event keeps
    its tasks to admins); event admins additionally see the real RSN behind a
    hidden player (whose identity is otherwise
    masked to "Hidden player" — the completion itself always stays visible so
    public point totals reconcile, which is what keeps an event auditable and
    fair). Filter with ``teamId``, ``taskId``, ``player``, ``sourceType`` and
    ``taskType`` (the last two comma-separated); paginated.

    ``mode`` picks what a "row" is worth showing (t54 — a loot_value or kc task
    mints a ledger row per drop/kill, which drowns the timeline): ``all``
    (default, the raw ledger), ``completions`` (only rows that actually
    completed something — see :func:`_is_completion_entry`) or ``progress``
    (only the ticks). Whenever progress rows are included, consecutive ticks by
    one player on one metric task fold into a single ``collapsed`` entry unless
    ``collapse=0``. ``meta`` reports both bucket sizes so a caller can offer the
    switch honestly."""
    viewer_id = optional_user_id()

    def _int_or_none(name: str):
        raw = request.args.get(name)
        if raw in (None, ""):
            return None
        try:
            return int(raw)
        except (TypeError, ValueError):
            abort_problem(422, f"Invalid {name}", f"'{name}' must be an integer.")

    def _csv_set(name: str):
        raw = (request.args.get(name) or "").strip()
        vals = {v.strip() for v in raw.split(",") if v.strip()}
        return vals or None

    team_arg = _int_or_none("teamId")
    task_arg = _int_or_none("taskId")
    player_q = (request.args.get("player") or "").strip()
    mode = (request.args.get("mode") or "all").strip().lower()
    if mode not in _HISTORY_MODES:
        abort_problem(422, "Invalid mode",
                      f"'mode' must be one of {', '.join(_HISTORY_MODES)}.")
    source_filter = _csv_set("sourceType")
    type_filter = _csv_set("taskType")
    collapse = (request.args.get("collapse") or "1").strip() not in ("0", "false")
    page, limit = parse_page(request, default_limit=50, max_limit=100)

    def _load():
        with db_session() as s:
            ev = s.query(Event).filter(Event.id == event_id).first()
            if not ev:
                return None
            if _is_restricted(ev) and not _can_view_restricted(s, viewer_id, ev):
                _deny_restricted(ev, viewer_id)
                return None
            return completion_history_payload(
                s, ev, viewer_id, team_arg=team_arg, task_arg=task_arg,
                player_q=player_q, mode=mode, source_filter=source_filter,
                type_filter=type_filter, collapse=collapse, page=page, limit=limit)

    payload = await asyncio.to_thread(_load)
    if payload is None:
        abort_problem(404, "Not found", f"No event {event_id}.")
    if viewer_id is not None:
        return private_no_store(jsonify(payload))
    return with_cache_headers(jsonify(payload), max_age=15)


_LS_IMAGE_MAX_BYTES = 4 * 1024 * 1024
_LS_IMAGE_FORMATS = {"PNG": ("png", "image/png"), "JPEG": ("jpg", "image/jpeg"),
                     "WEBP": ("webp", "image/webp")}


@events_bp.post("/events/<int:event_id>/loot-sweep/image")
async def upload_loot_sweep_image(event_id: int):
    """Upload a custom boss/category image for a Loot Sweep group → B2 (the
    board-background pattern: server-side put, bucket CORS allows GET only).
    Returns the URL; the caller stores it in the group's ``image_url`` config."""
    import io
    import uuid as _uuid

    user_id = current_user_id()
    files = await request.files
    upload = files.get("file")
    if upload is None:
        abort_problem(422, "Invalid body", "A multipart 'file' field is required.")
    raw = upload.read()
    if not raw:
        abort_problem(422, "Empty file", "The uploaded image was empty.")
    if len(raw) > _LS_IMAGE_MAX_BYTES:
        abort_problem(422, "File too large", "Loot Sweep images are capped at 4 MB.")

    from PIL import Image, UnidentifiedImageError
    try:
        im = Image.open(io.BytesIO(raw))
        fmt_name = im.format
        width, height = im.size
        im.verify()
    except (UnidentifiedImageError, OSError, ValueError):
        abort_problem(422, "Unsupported image", "Upload a PNG, JPEG, or WebP image.")
    fmt = _LS_IMAGE_FORMATS.get(fmt_name or "")
    if fmt is None:
        abort_problem(422, "Unsupported image", "Upload a PNG, JPEG, or WebP image.")
    ext, content_type = fmt

    def _check():
        with db_session() as s:
            ev = s.query(Event).filter(Event.id == event_id).first()
            if ev is None:
                abort_problem(404, "Event not found", f"No event {event_id}.")
            _assert_event_admin(s, user_id, ev)

    await asyncio.to_thread(_check)

    key = f"dt_uploads/loot_sweep/{event_id}-{_uuid.uuid4().hex[:12]}.{ext}"
    try:
        from utils.b2_storage import upload_bytes
        from web_api.routes.submissions import B2_CDN_BASE_URL
        await upload_bytes(raw, key, content_type)
        public_url = f"{B2_CDN_BASE_URL.rstrip('/')}/{key}"
    except Exception as e:
        abort_problem(502, "Upload service unavailable", str(e))

    await asyncio.to_thread(_audit_ls_image, user_id, event_id, public_url)
    return private_no_store(jsonify({"url": public_url, "width": width, "height": height}))


def _audit_ls_image(user_id, event_id: int, url: str) -> None:
    with db_session() as s:
        ev = s.query(Event).filter(Event.id == event_id).first()
        s.add(AuditLog(actor_user_id=user_id, group_id=getattr(ev, "group_id", None),
                       event_id=event_id,
                       action="event.loot_sweep.image", target=str(event_id),
                       after=url[:250]))
        s.commit()


# --------------------------------------------------------------------------- #
# Admin writes
# --------------------------------------------------------------------------- #
def _assert_event_admin(s, user_id, ev_or_group_id):
    """Event-admin gate. Accepts an ``Event`` (any mode) or a raw group id
    (the create path, which has no event yet — always standard semantics).

    Standard/global: group admin + 'events' entitlement (superadmin only for
    global). clan_vs_clan: an owner/admin of ANY *accepted* participating clan
    may co-manage — the entitlement was paid by the host at create/invite
    time, and an accepting opponent never needs a tier.
    """
    ev = ev_or_group_id if hasattr(ev_or_group_id, "group_id") else None
    if ev is not None and is_staff_hosted(ev):
        # web119a: setup, tasks, scoring and lifecycle of a staff-hosted event
        # are staff-only. Clan-scoped routes gate on _assert_clan_manager.
        assert_superadmin(load_user(s, user_id))
        return
    if ev is not None and (getattr(ev, "mode", None) or "standard") == "clan_vs_clan":
        user = load_user(s, user_id)
        if is_superadmin(user):
            return
        mgids = manageable_guild_ids(user_id)
        for gid in participating_group_ids(s, ev):
            if (resolve_group_role(s, user_id, gid, mgids, user=user) in ("owner", "admin")
                    or is_event_manager(s, user_id, gid)):
                return
        abort_problem(403, "Forbidden", "You must administer a participating clan.")
    group_id = ev.group_id if ev is not None else ev_or_group_id
    # ---- standard/global path ----
    user = load_user(s, user_id)
    if not group_id:
        # Global events (group_id NULL) are administered by superadmins only.
        assert_superadmin(user)
        return
    # web64a: group admins OR event managers, and (for both) the events tier.
    assert_event_editor(
        s,
        user_id,
        group_id,
        manage_guild_ids=manageable_guild_ids(user_id),
        user=user,
    )


#: Items named on a bonus rule's public card before it collapses to a count.
_BONUS_PREVIEW_ITEMS = 8


def _bonus_rule_item_names(task_config: dict) -> list[str]:
    """Every item name an embedded bonus config references, in config order —
    flat lists, group lists, and either-or path lists alike."""
    names: list[str] = []

    def _add(items):
        for it in (items or []):
            name = (it if isinstance(it, str)
                    else (it or {}).get("item_name") or (it or {}).get("name")
                    if isinstance(it, dict) else None)
            if name and name not in names:
                names.append(str(name))

    _add(task_config.get("items"))
    groups = list(task_config.get("groups") or [])
    for path in (task_config.get("paths") or []):
        if isinstance(path, dict):
            groups.extend(path.get("groups") or [])
            _add(path.get("items"))
    for group in groups:
        if isinstance(group, dict):
            _add(group.get("items"))
    return names


def _serialize_bonus_rule(rule) -> dict:
    """One bonus rule as the public read model sees it.

    Dispatches per type instead of assuming ``pet`` or ``time_under`` — a
    third type serialized through an else-branch would ship ``npc: null,
    threshold_ms: 0`` and its real criteria would never reach the frontend.

    A ``task`` rule emits a DISPLAY PROJECTION, never its embedded config:
    the criteria can be a 40-item list with a source restriction per item, and
    the event detail payload is fetched by every viewer of the public page.
    """
    from services.competition import rule_label, rule_scope_line
    from utils.duplicate_pets import duplicates_count

    # ``max_awards`` is the admin's own number even when ``unlimited`` is on
    # (the effective cap is a sentinel): the wizard echoes it back, so turning
    # the toggle off restores what they had.
    entry = {"id": rule.id, "type": rule.type, "points": rule.points,
             "max_awards": rule.award_limit, "label": rule_label(rule)}
    if rule.unlimited:
        entry["unlimited"] = True
    if rule.label:
        # The admin's OWN wording, kept apart from `label` (which is the
        # DERIVED sentence when they didn't name the rule). The wizard echoes
        # this back on a round trip; echoing `label` instead would freeze a
        # derived name into the config and leave it stale after any edit.
        entry["custom_label"] = rule.label
    scope_line = rule_scope_line(rule)
    if scope_line:
        entry["scope_line"] = scope_line
    if rule.type == "pet":
        entry["pets"] = list(rule.pets)
        # Always sent: which way it goes decides "a pet" vs "a new pet".
        entry["duplicate_pets"] = rule.duplicate_pets
    elif rule.type == "time_under":
        entry["npc"] = rule.npc
        entry["threshold_ms"] = rule.threshold_ms
    elif rule.type == "milestone":
        entry["step"] = rule.step
    elif rule.type in ("party", "learner"):
        entry["scaling"] = rule.scaling
        if rule.scaling == "multiply":
            entry["bonus_pct"] = rule.bonus_pct
        if rule.type == "learner":
            entry["max_kc"] = rule.max_kc
    elif rule.type == "task":
        task = rule.task or {}
        task_config = task.get("config") or {}
        names = _bonus_rule_item_names(task_config)
        entry.update({
            "task_kind": task.get("type"),
            "progress_kind": rule.progress_kind,
            "need": rule.need,
            "npcs": list(rule.scope),
        })
        if rule.drop_mode:
            entry["drops"] = {"mode": rule.drop_mode}
            if rule.set_bonus:
                entry["drops"]["set_bonus"] = rule.set_bonus
            priced = list(rule.item_points.values())
            entry["item_points"] = [
                {"name": name, "points": points}
                for name, points in priced[:_BONUS_PREVIEW_ITEMS]]
            entry["points_range"] = [min(p for _n, p in priced),
                                     max(p for _n, p in priced)]
        if names:
            entry["items_preview"] = names[:_BONUS_PREVIEW_ITEMS]
            entry["item_count"] = len(names)
        if task.get("type") == "ca_target":
            entry["item_count"] = len(task_config.get("task_names") or ())
            entry["tiers"] = list(task_config.get("tiers") or ())
        if task.get("type") == "pet_collection":
            entry["pets"] = list(task_config.get("pets") or ())
            entry["duplicate_pets"] = duplicates_count("pet_collection", task_config)
        # The round-trippable criteria, in the shape the wizard PATCHes back.
        # Without this the manager's block -> input -> PATCH cycle would
        # silently ERASE every task rule the moment an admin re-saved a draft:
        # the projection above is for display and cannot be sent back. Bounded
        # by the same MAX_CONFIG_BYTES ceiling as the config it came from.
        entry["task"] = {
            "type": task.get("type"),
            "target": task.get("target"),
            "target_value": task.get("target_value"),
            "config": json.dumps(task_config) if task_config else None,
        }
    return entry


def _serialize_competition_config(s, config, comp_row) -> dict:
    """The competition block every read surface shares — config + WOM linkage
    state. NEVER includes ``wom_competition_code`` (a secret granting WOM
    edit/delete rights)."""
    from db import NpcList
    from services.competition import boss_name

    metric: dict = {"kind": config.metric_kind}
    if config.metric_kind == "skill":
        metric["skill"] = config.skill
        metric["display"] = (config.skill or "").title() or None
    else:
        metric["npcs"] = list(config.npcs)
        metric["display"] = (boss_name(config.npcs[0]) if config.npcs else None)
        if config.npcs:
            metric["npc_ids"] = {
                nname: nid
                for nid, nname in (
                    s.query(NpcList.npc_id, NpcList.npc_name)
                    .filter(func.lower(NpcList.npc_name).in_(
                        [n.lower() for n in config.npcs]))
                    .all()
                )
            }
    ranking: dict = {"mode": config.ranking_mode}
    if config.ranking_mode == "points":
        ranking["gained_per_point"] = config.gained_per_point
    rules = [_serialize_bonus_rule(rule) for rule in config.bonus_rules]
    out = {
        "metric": metric,
        "ranking": ranking,
        "bonus_rules": rules,
        "source_mode": getattr(comp_row, "source_mode", "hosted") if comp_row else "hosted",
        "wom": None,
        # Individual race, or a race between the event's teams (ranked by
        # their summed or per-member score).
        "format": config.format,
        "team_scoring": config.team_scoring,
        # Group content: whether a kill needs clanmates in it (and who
        # counts). None when the race has no such setting.
        "party": dict(config.party) if config.party else None,
    }
    if comp_row is not None and comp_row.wom_competition_id:
        out["wom"] = {
            "competition_id": comp_row.wom_competition_id,
            "url": f"https://wiseoldman.net/competitions/{comp_row.wom_competition_id}",
            "title": comp_row.wom_title,
            "starts_at": int(comp_row.wom_starts_at.timestamp()) if comp_row.wom_starts_at else None,
            "ends_at": int(comp_row.wom_ends_at.timestamp()) if comp_row.wom_ends_at else None,
            "synced_at": int(comp_row.wom_synced_at.timestamp()) if comp_row.wom_synced_at else None,
            "sync_error": comp_row.wom_sync_error,
        }
    return out


def competition_payload(s, ev):
    """The /events/{id}/competition body for a SOTW/BOTW event, shared with
    the plugin's event window (api/routes/plugin_events.py)."""
    event_id = ev.id
    from services.competition import CompetitionConfig, team_score_text
    from services.competition_setup import (competition_row,
                                            competition_task)
    from services.event_lifecycle import (competition_standings,
                                          frozen_competition_standings)

    task = competition_task(s, event_id)
    comp_row = competition_row(s, event_id)
    config = CompetitionConfig(task.config if task is not None else None)

    frozen = None
    if ev.status == "past" and comp_row is not None:
        frozen = frozen_competition_standings(comp_row.final_standings)
    if frozen is not None:
        ranked, teams = frozen["players"], frozen["teams"]
    else:
        live = competition_standings(s, ev)
        ranked, teams = live["players"], live["teams"]
        if live["config"] is not None:
            config = live["config"]

    totals = {
        "participants": len(ranked),
        "gained": sum(int(r.get("gained") or 0) for r in ranked),
        "bonus_points": sum(int(r.get("bonus_points") or 0) for r in ranked),
    }
    payload = {
        "event_id": event_id,
        "kind": ev.kind,
        "status": ev.status,
        "competition": _serialize_competition_config(s, config, comp_row),
        "totals": totals,
        "standings": ranked,
        "finalized": bool(comp_row is not None and comp_row.finalized_at),
        "updated_at": int(datetime.now().timestamp()),
    }
    if config.is_team_race:
        # Team standings alongside the per-player ones; every row's
        # ranked score comes pre-worded ("2.48M XP" / "41.3K XP per
        # member") so no client re-derives the wording.
        payload["teams"] = [
            {**t, "score_text": team_score_text(t.get("score") or 0, config)}
            for t in teams
        ]
    return payload


@events_bp.get("/events/<int:event_id>/luck-ladder")
async def get_luck_ladder(event_id: int):
    viewer = optional_user_id()

    def _load():
        from db.models.events import EventLuckLadder

        with db_session() as s:
            ev = _load_event_or_404(s, event_id)
            if _is_restricted(ev) and not _can_view_restricted(s, viewer, ev):
                _deny_restricted(ev, viewer)
                return None
            if ev.kind != "luck_ladder" or ev.status not in ("active", "past"):
                return None
            row = s.get(EventLuckLadder, event_id)
            return row.board if row else None

    result = await asyncio.to_thread(_load)
    if result is None:
        abort_problem(404, "Not found", "Luck Ladder standings unavailable.")
    return private_no_store(jsonify(result))


@events_bp.route("/events/<int:event_id>/luck-ladder/config", methods=["GET", "PUT"])
async def manage_luck_ladder(event_id: int):
    actor = current_user_id()
    write = request.method == "PUT"
    body = await request.get_json(silent=True) if write else None

    def _manage():
        from db.models.events import EventLuckLadder
        from services.luck_ladder_runtime import admin_view, update

        with db_session() as s:
            ev = _load_event_or_404(s, event_id)
            _assert_event_admin(s, actor, ev)
            if ev.kind != "luck_ladder":
                abort_problem(404, "Not found", "Luck Ladder unavailable.")
            if not write:
                return admin_view(s.get(EventLuckLadder, event_id))
            try:
                result = update(s, ev, actor, body)
            except ValueError as exc:
                abort_problem(422, "Invalid Luck Ladder change", str(exc))
            s.commit()
            return result

    return private_no_store(jsonify(await asyncio.to_thread(_manage)))


@events_bp.get("/events/<int:event_id>/loot-rush")
async def get_loot_rush_standings(event_id: int):
    viewer_id = optional_user_id()
    competitor_id = request.args.get("competitor_id", type=int)
    if "competitor_id" in request.args and (not competitor_id or not 0 < competitor_id < 2**63):
        abort_problem(400, "Invalid competitor", "Expected a positive competitor ID.")

    def _load():
        from services.loot_rush_runtime import collection_view

        with db_session() as s:
            ev = _load_event_or_404(s, event_id)
            if _is_restricted(ev) and not _can_view_restricted(s, viewer_id, ev):
                _deny_restricted(ev, viewer_id)
                return None
            return collection_view(s, ev, competitor_id)

    payload = await asyncio.to_thread(_load)
    if payload is None:
        abort_problem(404, "Not found", "Loot Rush standings unavailable.")
    return private_no_store(jsonify(payload))


def _loot_rush_config_payload(s, event_id, config):
    """Rules plus the selected bosses' names (the editor groups variant IDs
    under one name)."""
    names = {}
    from services.loot_rush_setup import tracking_config

    tracking = tracking_config(config)
    if config and "_tracking" in config:
        config = dict(config)
        config["sources"] = config.pop("_tracking")["sources"]
    ids = ((config or {}).get("sources") or {}).get("npc_ids") or []
    if ids:
        from db.models import NpcList

        for npc_id, name in (s.query(NpcList.npc_id, NpcList.npc_name)
                             .filter(NpcList.npc_id.in_(ids)).all()):
            names[str(npc_id)] = name
    return {"event_id": event_id, "config": config, "npc_names": names, "tracking": tracking}


def _load_loot_rush_admin(s, user_id, event_id):
    ev = _load_event_or_404(s, event_id)
    if (getattr(ev, "kind", None) or "standard") != "loot_rush":
        abort_problem(404, "Not found", "This event is not a Loot Rush.")
    _assert_event_admin(s, user_id, ev)
    return ev


@events_bp.get("/events/<int:event_id>/loot-rush/config")
async def get_loot_rush_config(event_id: int):
    """The event's Loot Rush rules (null until saved). Event admins."""
    actor = current_user_id()

    def _load():
        from db.models import EventLootRush

        with db_session() as s:
            _load_loot_rush_admin(s, actor, event_id)
            row = s.get(EventLootRush, event_id)
            return _loot_rush_config_payload(s, event_id, row.config if row else None)

    return private_no_store(jsonify(await asyncio.to_thread(_load)))


@events_bp.put("/events/<int:event_id>/loot-rush/config")
async def put_loot_rush_config(event_id: int):
    """Save a draft's Loot Rush rules. Event admins; drafts only."""
    actor = current_user_id()
    body = await request.get_json(silent=True)

    def _save():
        from services.loot_rush_setup import save_draft

        with db_session() as s:
            ev = _load_loot_rush_admin(s, actor, event_id)
            try:
                save_draft(s, actor_id=actor, group_id=ev.group_id or 0, event_id=event_id,
                           config=body)
            except PermissionError:
                abort_problem(404, "Not found", "Event unavailable.")
            except ValueError as exc:
                abort_problem(422, "Invalid Loot Rush rules", str(exc))
            from db.models import EventLootRush

            payload = _loot_rush_config_payload(s, event_id, s.get(EventLootRush, event_id).config)
            s.commit()
            return payload

    return private_no_store(jsonify(await asyncio.to_thread(_save)))


@events_bp.post("/events/<int:event_id>/loot-rush/tracking")
async def edit_loot_rush_tracking(event_id: int):
    actor = current_user_id()
    body = await request.get_json(silent=True)

    def _save():
        from services.loot_rush_setup import save_tracking

        with db_session() as s:
            ev = _load_loot_rush_admin(s, actor, event_id)
            s.refresh(ev, with_for_update=True)
            _assert_event_admin(s, actor, ev)
            try:
                config = save_tracking(s, ev, actor, body, datetime.now())
            except ValueError as exc:
                abort_problem(422, "Invalid Loot Rush tracking", str(exc))
            result = _loot_rush_config_payload(s, event_id, config)
            s.commit()
            _bump(event_id)
            return result

    return private_no_store(jsonify(await asyncio.to_thread(_save)))


@events_bp.get("/events/<int:event_id>/loot-rush/review")
async def get_loot_rush_reviews(event_id: int):
    """Drops waiting on a decision (clan moderation or confirmation policy).
    Event admins, like the completion review queue."""
    actor = current_user_id()

    def _load():
        from services.loot_rush_runtime import review_queue

        with db_session() as s:
            ev = _load_loot_rush_admin(s, actor, event_id)
            try:
                return review_queue(s, ev)
            except ValueError as exc:
                abort_problem(409, "Unavailable", str(exc))

    return private_no_store(jsonify(await asyncio.to_thread(_load)))


@events_bp.post("/events/<int:event_id>/loot-rush/review")
async def review_loot_rush_drop(event_id: int):
    actor = current_user_id()
    body = await request.get_json(silent=True)

    def _review():
        from services.loot_rush_runtime import review

        with db_session() as s:
            ev = _load_loot_rush_admin(s, actor, event_id)
            try:
                payload = review(s, ev, actor, body, datetime.now())
            except ValueError as exc:
                abort_problem(409, "Review failed", str(exc))
            s.commit()
            return payload

    return private_no_store(jsonify(await asyncio.to_thread(_review)))


@events_bp.get("/events/<int:event_id>/competition")
async def get_competition_standings(event_id: int):
    """SOTW/BOTW read model: the competition config + merged, ranked
    standings (DT ledger fold + cached WOM-only participants). Past events
    serve the frozen ``final_standings`` so the result never depends on a
    re-fold or a long-gone WOM competition."""
    viewer_id = optional_user_id()
    # Internal board-image render bypass (same as GET /events/{id}): the
    # chrome-less snapshot page must read private/draft competitions too.
    render_bypass = render_token_authorized()

    def _load():
        with db_session() as s:
            ev = s.query(Event).filter(Event.id == event_id).first()
            if not ev:
                return None
            if (_is_restricted(ev) and not render_bypass
                    and not _can_view_restricted(s, viewer_id, ev)):
                _deny_restricted(ev, viewer_id)
                return None
            if (ev.kind or "standard") not in COMPETITION_EVENT_KINDS:
                abort_problem(422, "Not a competition event",
                              "This event is not a Skill/Boss of the Week.")
            return competition_payload(s, ev)

    data = await asyncio.to_thread(_load)
    if data is None:
        abort_problem(404, "Event not found", f"No event {event_id}.")
    return jsonify(data)


@events_bp.get("/events/<int:event_id>/competition/players/<int:player_id>")
async def get_competition_player(event_id: int, player_id: int):
    """One participant's drill-in: their standings row + every bonus award
    (auditable ledger rows — when, which rule, what for, the proof)."""
    viewer_id = optional_user_id()

    def _load():
        with db_session() as s:
            ev = s.query(Event).filter(Event.id == event_id).first()
            if not ev:
                return None
            if _is_restricted(ev) and not _can_view_restricted(s, viewer_id, ev):
                _deny_restricted(ev, viewer_id)
                return None
            if (ev.kind or "standard") not in COMPETITION_EVENT_KINDS:
                abort_problem(422, "Not a competition event",
                              "This event is not a Skill/Boss of the Week.")
            from services.competition import (KILL_RULE_TYPES,
                                              CompetitionConfig, bonus_detail,
                                              parse_bonus_note)
            from services.competition_setup import competition_task
            from services.event_lifecycle import _competition_ranked_rows

            task = competition_task(s, event_id)
            if task is None:
                abort_problem(404, "No competition",
                              "This event has no competition configured.")
            config = CompetitionConfig(task.config)
            ranked, live_config, _team = _competition_ranked_rows(s, ev)
            if live_config is not None:
                config = live_config
            me = next((r for r in ranked
                       if r.get("player_id") == player_id), None)

            awards = []
            seen_by_rule: dict = {}
            rows = (
                s.query(EventCompletion)
                .filter(EventCompletion.event_id == event_id,
                        EventCompletion.task_id == task.id,
                        EventCompletion.player_id == player_id,
                        EventCompletion.status.in_(_APPLIED_STATUSES))
                .order_by(EventCompletion.created_at.asc(),
                          EventCompletion.id.asc())
                .all()
            )
            for r in rows:
                parsed = parse_bonus_note(r.note)
                if parsed is None:
                    continue
                _rtype, rule_id = parsed
                seen_by_rule[rule_id] = seen_by_rule.get(rule_id, 0) + 1
                time_text = None
                raw_note = str(r.note or "")
                if "|" in raw_note:
                    time_text = raw_note.split("|", 1)[1].strip() or None
                rule = config.rules_by_id.get(rule_id)
                is_task_rule = rule is not None and rule.type == "task"
                detail = bonus_detail(rule_id, config, seen_by_rule[rule_id],
                                      matched_target=r.matched_target,
                                      time_text=time_text,
                                      points=0 if is_task_rule else None)
                entry = {
                    "rule_id": rule_id,
                    "type": detail.get("type"),
                    "points": max(int(r.quantity or 0), 0),
                    "label": detail.get("reason") or detail.get("label"),
                    "matched_target": r.matched_target,
                    "proof_url": r.proof_url,
                    "awarded_at": int(r.created_at.timestamp()) if r.created_at else None,
                    "counted": seen_by_rule[rule_id] <= detail.get("max_awards", 1),
                }
                if is_task_rule:
                    # A task rule's rows are progress, not payouts — the row's
                    # quantity is credit units (a 50-weight drop is 50 units,
                    # not 50 points) and the payout only exists at the rule
                    # level, in the fold. Reporting quantity as points here
                    # would show a player "50 points" they never scored.
                    entry["points"] = 0
                    entry["contribution"] = max(int(r.quantity or 0), 0)
                    # Recorded at all ⇒ it moved the meter (the record-time
                    # gate drops rows that don't).
                    entry["counted"] = True
                elif rule is not None and rule.type in KILL_RULE_TYPES:
                    # A kill rule's row holds the mates in the kill (or 1 for
                    # a learner), not points. A flat rule prices one row
                    # exactly; a percentage only adds up over all of them
                    # (it floors on the total), so its rows show the units.
                    units = max(int(r.quantity or 0), 0)
                    if rule.scaling == "multiply":
                        entry["points"] = 0
                        entry["contribution"] = units
                    else:
                        entry["points"] = units * rule.points
                awards.append(entry)
            return {
                "event_id": event_id,
                "player_id": player_id,
                "row": me,
                "awards": awards,
            }

    data = await asyncio.to_thread(_load)
    if data is None:
        abort_problem(404, "Event not found", f"No event {event_id}.")
    return jsonify(data)


# wiseoldman.net/competitions/<id> (any scheme/path tail) or a bare number.
_WOM_COMP_URL_RE = re.compile(
    r"(?:wiseoldman\.net/competitions/)(\d+)", re.IGNORECASE)


def _parse_wom_competition_query(query) -> Optional[int]:
    """Competition id from a pasted URL or bare number, else None."""
    text = str(query or "").strip()
    if not text:
        return None
    m = _WOM_COMP_URL_RE.search(text)
    if m:
        return int(m.group(1))
    if text.isdigit():
        return int(text)
    return None


def _npc_display_for_boss_slug(s, slug) -> tuple[Optional[str], Optional[int]]:
    """Best-effort reverse of ``wom_boss_metric``: a canonical NpcList name
    (+ id) for a WOM boss slug, so the wizard can pre-fill the botw picker.
    None when no cheap transform lands — the admin picks the boss by hand."""
    from db import NpcList
    from utils.wiseoldman import _BOSS_METRIC_OVERRIDES

    token = str(slug or "").strip().lower()
    if not token:
        return None, None
    candidates = [token]
    # Names whose slug went through an override ("barrows" -> barrows_chests):
    # walking the override map backwards recovers the plugin-side token.
    candidates.extend(t for t, mapped in _BOSS_METRIC_OVERRIDES.items()
                      if mapped == token)
    for cand in candidates:
        name = cand.replace("_", " ")
        row = (s.query(NpcList.npc_id, NpcList.npc_name)
               .filter(func.lower(NpcList.npc_name) == name.lower())
               .order_by(NpcList.npc_id.asc())
               .first())
        if row is not None:
            return row.npc_name, row.npc_id
    return None, None


@events_bp.get("/events/meta/wom-competition")
async def preview_wom_competition():
    """Wizard link-validator: resolve a pasted WiseOldMan competition URL/id
    to a preview (title/metric/dates/participants) plus the machine-readable
    reasons it can or can't back a sotw/botw event. Session required; results
    ride the shared 240s raw-fetch cache."""
    current_user_id()
    comp_id = _parse_wom_competition_query(request.args.get("query"))
    if comp_id is None:
        abort_problem(422, "Invalid competition",
                      "Paste the full wiseoldman.net competition link or its "
                      "number.")
    event_kind = request.args.get("kind")
    group_id = request.args.get("group_id", type=int)
    # Individual races link classic competitions; team races link WOM team
    # competitions (their teams become the event's). Omitted = individual.
    race_format = "teams" if request.args.get("format") == "teams" else "individual"

    from services.competition_wom import (competition_link_problems,
                                          parse_competition, wom_team_names)
    from utils.wiseoldman import get_competition_raw, wom_metric_kind

    raw = await get_competition_raw(comp_id)
    if raw is None:
        abort_problem(503, "WiseOldMan unavailable",
                      "WiseOldMan is busy — try again in a minute.")
    comp = parse_competition(raw)
    if comp is None:
        abort_problem(404, "Competition not found",
                      f"No WiseOldMan competition {comp_id}.")

    kinds = {wom_metric_kind(m) for m in comp.get("metrics") or ()}
    metric_kind = kinds.pop() if len(kinds) == 1 else None
    problems = competition_link_problems(
        comp, event_kind or ("sotw" if metric_kind == "skill" else "botw"),
        race_format=race_format)
    team_sizes: dict = {}
    for p in comp.get("participations") or ():
        if p.get("team_name"):
            key = " ".join(str(p["team_name"]).lower().split())
            team_sizes[key] = team_sizes.get(key, 0) + 1
    teams_preview = [
        {"name": name, "participants": team_sizes.get(" ".join(name.lower().split()), 0)}
        for name in wom_team_names(comp)
    ]

    def _load_extras():
        with db_session() as s:
            from db import EventCompetition, Group

            linked_event_id = None
            row = (s.query(EventCompetition.event_id)
                   .filter(EventCompetition.wom_competition_id == comp_id)
                   .first())
            if row is not None:
                linked_event_id = row.event_id
            group_matches = None
            if group_id:
                g = s.query(Group.wom_id).filter(
                    Group.group_id == group_id).first()
                if g is not None and g.wom_id and comp.get("group_id"):
                    group_matches = int(g.wom_id) == int(comp["group_id"])
            mappable = None
            if metric_kind == "skill":
                mappable = {"event_kind": "sotw",
                            "skill": comp.get("metric"),
                            "display": str(comp.get("metric") or "").title()}
            elif metric_kind == "boss":
                # Every boss of a multi-metric comp; ``npc``/``npc_id`` stay
                # the first one for clients that pre-fill a single boss.
                bosses = []
                for slug in comp.get("metrics") or ():
                    name, npc_id = _npc_display_for_boss_slug(s, slug)
                    bosses.append({"slug": slug, "name": name, "npc_id": npc_id})
                first = bosses[0] if bosses else {}
                mappable = {"event_kind": "botw", "npc": first.get("name"),
                            "npc_id": first.get("npc_id"),
                            "npcs": bosses,
                            "display": ", ".join(
                                b["name"] or b["slug"].replace("_", " ").title()
                                for b in bosses)}
            return linked_event_id, group_matches, mappable

    linked_event_id, group_matches, mappable = await asyncio.to_thread(_load_extras)
    if linked_event_id is not None:
        problems = list(problems) + ["already_linked"]
    return private_no_store(jsonify({
        "id": comp["id"],
        "title": comp["title"],
        "url": f"https://wiseoldman.net/competitions/{comp['id']}",
        "metric": comp["metric"],
        "metrics": comp["metrics"],
        "metric_kind": metric_kind,
        "multi_metric": comp["multi_metric"],
        "type": comp["type"],
        "starts_at": int(comp["starts_at"].timestamp()) if comp["starts_at"] else None,
        "ends_at": int(comp["ends_at"].timestamp()) if comp["ends_at"] else None,
        "wom_group_id": comp["group_id"],
        "group_matches": group_matches,
        "participant_count": comp["participant_count"],
        # Team competitions: each WOM team and how many players it lists.
        "teams": teams_preview,
        "linkable": not problems,
        "problems": problems,
        "linked_event_id": linked_event_id,
        "mappable": mappable,
    }))


@events_bp.get("/events/meta/wom-readiness")
async def wom_readiness():
    """Create-on-WOM gating for the wizard: whether the group has a WOM group
    id and a stored verification code. Boolean-only — the code itself is a
    SENSITIVE_KEYS config and never leaves the server."""
    user_id = current_user_id()
    group_id = request.args.get("group_id", type=int)
    if not group_id:
        abort_problem(422, "Missing group", "group_id is required.")

    def _check():
        with db_session() as s:
            from db import Group, GroupConfiguration

            _assert_event_admin(s, user_id, group_id)
            g = s.query(Group.wom_id).filter(Group.group_id == group_id).first()
            wom_group_id = int(g.wom_id) if g is not None and g.wom_id else None
            code_row = (
                s.query(GroupConfiguration)
                .filter(GroupConfiguration.group_id == group_id,
                        GroupConfiguration.config_key == "wom_verification_code")
                .first()
            )
            has_code = bool(code_row is not None
                            and (code_row.long_value or code_row.config_value
                                 or "").strip())
            reason = None
            if wom_group_id is None:
                reason = "no_wom_id"
            elif not has_code:
                reason = "no_code"
            return {
                "wom_group_id": wom_group_id,
                "has_verification_code": has_code,
                "can_create": wom_group_id is not None and has_code,
                "reason": reason,
            }

    return private_no_store(jsonify(await asyncio.to_thread(_check)))


@events_bp.post("/events/<int:event_id>/competition/wom-link")
async def link_wom_competition(event_id: int):
    """Attach an existing WiseOldMan competition to a DRAFT sotw/botw event
    (source mode ``linked``): validates the competition backs the event's
    kind/metric, adopts its window, and stores the linkage. The poller takes
    it from there."""
    user_id = current_user_id()
    body = await json_body()
    comp_id = _parse_wom_competition_query(
        body.get("competition_id") or body.get("query"))
    if comp_id is None:
        abort_problem(422, "Invalid competition",
                      "Pass the WiseOldMan competition id (or its URL).")

    from services.competition_wom import (competition_link_problems,
                                          parse_competition)
    from utils.wiseoldman import get_competition_raw, wom_skill_metric

    raw = await get_competition_raw(comp_id)
    if raw is None:
        abort_problem(503, "WiseOldMan unavailable",
                      "WiseOldMan is busy — try again in a minute.")
    comp = parse_competition(raw)
    if comp is None:
        abort_problem(404, "Competition not found",
                      f"No WiseOldMan competition {comp_id}.")

    def _apply():
        with db_session() as s:
            ev = s.query(Event).filter(Event.id == event_id).first()
            if not ev:
                abort_problem(404, "Event not found", f"No event {event_id}.")
            _assert_event_admin(s, user_id, ev)
            if (ev.kind or "standard") not in COMPETITION_EVENT_KINDS:
                abort_problem(422, "Not a competition event",
                              "Only Skill/Boss of the Week events can link a "
                              "WiseOldMan competition.")
            if ev.status != "draft":
                abort_problem(409, "Event already started",
                              "The WOM link can only change while the event "
                              "is a draft.")
            from services.competition import CompetitionConfig
            from services.competition_setup import (competition_row,
                                                    competition_task)

            task = competition_task(s, event_id)
            config = CompetitionConfig(task.config if task is not None else None)
            if config.party_gated:
                abort_problem(409, "Clan-only race", _PARTY_WOM_DETAIL,
                              extra={"code": "wom_party_locked"})
            problems = competition_link_problems(comp, ev.kind,
                                                 race_format=config.format)
            if problems:
                abort_problem(
                    422, "Competition not linkable",
                    "This competition can't back the event: "
                    + ", ".join(problems) + ".",
                    extra={"problems": problems})

            other = (s.query(EventCompetition)
                     .filter(EventCompetition.wom_competition_id == comp_id,
                             EventCompetition.event_id != event_id)
                     .first())
            if other is not None:
                abort_problem(409, "Already linked",
                              f"That competition is already linked to event "
                              f"#{other.event_id}.")

            if not config.valid:
                abort_problem(422, "Pick the metric first",
                              "Set the event's skill/boss on the Competition "
                              "step before linking — it must match the "
                              "WiseOldMan competition.")
            # Metric consistency: the event races exactly what the comp measures.
            if config.metric_kind == "skill":
                ours = wom_skill_metric(config.skill)
                if ours != comp.get("metric"):
                    abort_problem(
                        422, "Metric mismatch",
                        f"The competition tracks '{comp.get('metric')}' but "
                        f"this event races '{config.skill}'.",
                        extra={"problems": ["metric_mismatch"]})
            else:
                # The race's WOM-tracked bosses must be exactly the
                # competition's, or the two standings would disagree.
                plan = _task_boss_plan(task)
                ours, theirs = set(plan["slugs"]), set(comp.get("metrics") or ())
                if ours != theirs:
                    missing = sorted(theirs - ours)
                    extra = sorted(ours - theirs)
                    parts = []
                    if missing:
                        parts.append("the competition also tracks "
                                     + _slug_list(missing)
                                     + ", which this event doesn't race")
                    if extra:
                        parts.append("this event races "
                                     + _slug_list(extra)
                                     + ", which the competition doesn't track")
                    abort_problem(
                        422, "Bosses don't match",
                        "The event's bosses must match the competition's: "
                        + "; ".join(parts) + ".",
                        extra={"problems": ["metric_mismatch"],
                               "missing": missing, "extra": extra})
                if plan["unsupported"] and not body.get("allow_partial"):
                    _abort_partial_wom(plan, linking=True)

            row = competition_row(s, event_id)
            if row is None:
                row = EventCompetition(event_id=event_id)
                s.add(row)
            row.source_mode = "linked"
            row.wom_competition_id = comp_id
            row.wom_competition_code = None
            row.wom_title = comp["title"]
            row.wom_starts_at = comp["starts_at"]
            row.wom_ends_at = comp["ends_at"]
            row.wom_synced_at = None
            row.wom_sync_error = None
            row.wom_standings = None
            # WOM owns the window from here (the poller re-syncs drift).
            if comp["starts_at"] is not None:
                ev.starts_at = comp["starts_at"]
            if comp["ends_at"] is not None:
                ev.ends_at = comp["ends_at"]
            s.add(AuditLog(
                actor_user_id=user_id, group_id=getattr(ev, "group_id", None),
                event_id=event_id, action="event.competition.wom_link",
                target=f"web_event_competitions.{event_id}",
                before=None, after=f"competition_id:{comp_id}",
            ))
            s.commit()
            if config.is_team_race:
                # A team race takes WOM's teams and rosters as its own — now,
                # so the draft shows them; the poller keeps them in step.
                from services.competition_wom import sync_linked_team_rosters_db

                sync_linked_team_rosters_db(event_id, comp, force=True, session=s)
            return _detail(s, ev, viewer_id=user_id)

    payload = await asyncio.to_thread(_apply)
    _bump(event_id)
    return jsonify(payload)


@events_bp.patch("/events/<int:event_id>/competition/rules/<int:rule_id>")
async def raise_competition_rule_cap_route(event_id: int, rule_id: int):
    """Raise one bonus rule's per-player cap on a running SOTW/BOTW, or switch
    it to "No limit" (ticket #581). Body: ``{"max_awards": int?, "unlimited":
    bool?}``. The rest of the competition settings stay locked once the race
    starts (PATCH /events {competition} 409s); this is the one edit that can't
    rewrite history, because a cap only ever goes up — see
    ``services.competition.raise_rule_cap``. Event admins; audit-logged."""
    user_id = current_user_id()
    body = await json_body(required=False) or {}
    if not isinstance(body, dict):
        abort_problem(422, "Invalid body", "Expected a JSON object.")
    unlimited = body.get("unlimited")
    if unlimited is not None and not isinstance(unlimited, bool):
        abort_problem(422, "Invalid limit", "'unlimited' must be a boolean.")
    max_awards = body.get("max_awards")
    if max_awards is not None and (isinstance(max_awards, bool)
                                   or not isinstance(max_awards, int)):
        abort_problem(422, "Invalid limit", "'max_awards' must be a whole number.")
    if max_awards is None and unlimited is None:
        abort_problem(422, "Nothing to change",
                      "Send a new 'max_awards' or 'unlimited': true.")

    def _apply():
        with db_session() as s:
            ev = _load_event_or_404(s, event_id)
            _assert_event_admin(s, user_id, ev)
            if (ev.kind or "standard") not in COMPETITION_EVENT_KINDS:
                abort_problem(422, "Not a competition event",
                              "Only Skill/Boss of the Week events have bonus rules.")
            if ev.status == "past":
                abort_problem(409, "Event has ended",
                              "The race is over and its results are final.")
            from services.competition import CapEditRefused, raise_rule_cap
            from services.competition_setup import competition_task

            task = competition_task(s, event_id)
            if task is None:
                abort_problem(404, "No race settings",
                              "This event has no competition settings yet.")
            try:
                config, before, after = raise_rule_cap(
                    task.config, rule_id, max_awards=max_awards,
                    unlimited=unlimited)
            except CapEditRefused as refused:
                abort_problem(409, "Limit can't change that way", str(refused))
            if after != before:
                task.config = json.dumps(config)
                s.add(AuditLog(
                    actor_user_id=user_id, group_id=ev.group_id, event_id=event_id,
                    action="event.competition.rule_cap",
                    target=f"web_events.{ev.id}",
                    after=json.dumps({"rule_id": rule_id, "from": before, "to": after}),
                ))
                s.commit()
            return _detail(s, ev, viewer_id=user_id)

    payload = await asyncio.to_thread(_apply)
    _bump(event_id)
    return jsonify(payload)


@events_bp.post("/events/<int:event_id>/competition/wom-create")
async def create_wom_competition_route(event_id: int):
    """Create the WiseOldMan competition for a DRAFT sotw/botw event
    (source mode ``created``): a group-linked classic competition matching
    the event's metric(s) and window. A multi-boss race makes a multi-metric
    competition; bosses WOM doesn't track need ``allow_partial`` (the
    organiser agreed DropTracker tracks them alone). DropTracker keeps the
    returned competition verification code — the only edit/delete
    credential — and from here the event behaves like ``linked`` plus write
    mirroring. Idempotent: an event that already has its competition is a
    no-op."""
    user_id = current_user_id()
    body = await json_body(required=False) or {}

    def _prepare():
        with db_session() as s:
            ev = s.query(Event).filter(Event.id == event_id).first()
            if not ev:
                abort_problem(404, "Event not found", f"No event {event_id}.")
            _assert_event_admin(s, user_id, ev)
            if (ev.kind or "standard") not in COMPETITION_EVENT_KINDS:
                abort_problem(422, "Not a competition event",
                              "Only Skill/Boss of the Week events can create "
                              "a WiseOldMan competition.")
            if ev.status != "draft":
                abort_problem(409, "Event already started",
                              "The WOM competition can only be created while "
                              "the event is a draft.")
            from services.competition import CompetitionConfig
            from services.competition_setup import (competition_row,
                                                    competition_task)

            row = competition_row(s, event_id)
            if (row is not None and row.wom_competition_id
                    and row.source_mode == "created"):
                return {"done": _detail(s, ev, viewer_id=user_id)}
            if row is not None and row.wom_competition_id:
                abort_problem(409, "Already linked",
                              "This event already mirrors a WiseOldMan "
                              "competition — unlink it first.")
            if ev.starts_at is None or ev.ends_at is None:
                abort_problem(422, "Dates required",
                              "Set the event's start and end dates first — "
                              "the WOM competition adopts them.")
            if ev.ends_at <= ev.starts_at:
                abort_problem(422, "Invalid dates",
                              "The end date must be after the start date.")
            task = competition_task(s, event_id)
            config = CompetitionConfig(task.config if task is not None else None)
            if not config.valid:
                abort_problem(422, "Pick the metric first",
                              "Set the event's skill/boss on the Competition "
                              "step before creating the WOM competition.")
            if config.party_gated:
                abort_problem(409, "Clan-only race", _PARTY_WOM_DETAIL,
                              extra={"code": "wom_party_locked"})
            from utils.wiseoldman import wom_skill_metric

            if config.metric_kind == "skill":
                skill_slug = wom_skill_metric(config.skill)
                slugs = [skill_slug] if skill_slug else []
                if not slugs:
                    abort_problem(422, "No WOM metric",
                                  "This skill isn't on the WiseOldMan hiscores, "
                                  "so the race runs on DropTracker alone.")
            else:
                plan = _task_boss_plan(task)
                slugs = plan["slugs"]
                if not slugs:
                    abort_problem(
                        422, "No bosses on WiseOldMan",
                        "WiseOldMan doesn't track any of this race's bosses, "
                        "so it can't host a competition for it. The race "
                        "still runs on DropTracker alone, tracked from the "
                        "plugin.", extra={"code": "wom_no_supported_bosses"})
                if plan["unsupported"] and not body.get("allow_partial"):
                    _abort_partial_wom(plan, linking=False)
            from db import Group, GroupConfiguration

            g = s.query(Group.wom_id).filter(
                Group.group_id == ev.group_id).first() if ev.group_id else None
            wom_group_id = int(g.wom_id) if g is not None and g.wom_id else None
            code_row = (
                s.query(GroupConfiguration)
                .filter(GroupConfiguration.group_id == ev.group_id,
                        GroupConfiguration.config_key == "wom_verification_code")
                .first()
            ) if ev.group_id else None
            group_code = ((code_row.long_value or code_row.config_value or "").strip()
                          if code_row is not None else "")
            if not wom_group_id or not group_code:
                abort_problem(
                    422, "WiseOldMan not configured",
                    "Creating the competition needs your WOM group linked and "
                    "its verification code saved in Group settings → "
                    "Integrations.",
                    extra={"code": "wom_not_ready"})
            teams = None
            if config.is_team_race:
                # A WOM team competition: its type is fixed at creation, so it
                # must be created WITH teams. WOM's own rules are checked here
                # so the organiser gets a precise message, not a generic 502.
                from services.competition_setup import competition_teams
                from services.competition_wom import team_roster_payload_db
                from utils.wiseoldman import WOM_TEAM_NAME_MAX

                names = [t.name for t in competition_teams(s, event_id)]
                too_long = [n for n in names if len(n.strip()) > WOM_TEAM_NAME_MAX]
                if too_long:
                    abort_problem(
                        422, "Team names too long for WiseOldMan",
                        f"WiseOldMan allows team names up to {WOM_TEAM_NAME_MAX} "
                        f"characters — shorten: {', '.join(too_long)}.",
                        extra={"code": "wom_team_name_length"})
                folded = [" ".join(n.lower().split()) for n in names]
                if len(set(folded)) != len(folded):
                    abort_problem(
                        422, "Duplicate team names",
                        "WiseOldMan needs every team name to be different.",
                        extra={"code": "wom_team_name_duplicate"})
                teams = team_roster_payload_db(s, event_id)
                if not teams:
                    abort_problem(
                        422, "Teams need players first",
                        "A WiseOldMan team competition must be created with at "
                        "least one team that has players on it. Put players on "
                        "your teams, then create it — later changes to the "
                        "rosters are sent to WiseOldMan automatically.",
                        extra={"code": "wom_teams_empty"})
            return {
                "title": ev.name,
                "slugs": slugs,
                "starts_at": ev.starts_at,
                "ends_at": ev.ends_at,
                "wom_group_id": wom_group_id,
                "group_code": group_code,
                "teams": teams,
            }

    prep = await asyncio.to_thread(_prepare)
    if "done" in prep:
        return jsonify(prep["done"])

    from utils.wiseoldman import create_wom_competition

    wom_errors: list = []
    created = await create_wom_competition(
        prep["title"], prep["slugs"], prep["starts_at"], prep["ends_at"],
        prep["wom_group_id"], prep["group_code"],
        teams=prep["teams"], errors=wom_errors)
    if created is None:
        detail = ("WiseOldMan did not accept the competition — check the "
                  "group verification code in Group settings and try "
                  "again in a minute.")
        if wom_errors:
            detail = f"WiseOldMan did not accept the competition: {wom_errors[0]}"
        abort_problem(502, "WiseOldMan create failed", detail)
    if prep["teams"]:
        from services.competition_wom import mark_team_rosters_pushed

        mark_team_rosters_pushed(event_id, prep["teams"])

    def _persist():
        with db_session() as s:
            ev = s.query(Event).filter(Event.id == event_id).first()
            if not ev:
                abort_problem(404, "Event not found", f"No event {event_id}.")
            from services.competition_setup import competition_row

            row = competition_row(s, event_id)
            if row is None:
                row = EventCompetition(event_id=event_id)
                s.add(row)
            row.source_mode = "created"
            row.wom_competition_id = created["competition_id"]
            row.wom_competition_code = created["verification_code"]
            row.wom_title = prep["title"]
            row.wom_starts_at = prep["starts_at"]
            row.wom_ends_at = prep["ends_at"]
            row.wom_sync_error = None
            s.add(AuditLog(
                actor_user_id=user_id, group_id=getattr(ev, "group_id", None),
                event_id=event_id, action="event.competition.wom_create",
                target=f"web_event_competitions.{event_id}",
                before=None,
                after=f"competition_id:{created['competition_id']}",
            ))
            s.commit()
            return _detail(s, ev, viewer_id=user_id)

    payload = await asyncio.to_thread(_persist)
    _bump(event_id)
    return jsonify(payload)


@events_bp.delete("/events/<int:event_id>/competition/wom-link")
async def unlink_wom_competition(event_id: int):
    """Detach the WOM competition from a DRAFT event — back to ``hosted``.
    A created-mode competition is DELETED on WiseOldMan first (DropTracker
    made it; an orphan comp with a lost code helps no one) — best-effort."""
    user_id = current_user_id()

    def _peek():
        with db_session() as s:
            from services.competition_setup import competition_row

            row = competition_row(s, event_id)
            if row is None:
                return None
            return (row.source_mode, row.wom_competition_id,
                    row.wom_competition_code)

    peek = await asyncio.to_thread(_peek)
    if peek is not None and peek[0] == "created" and peek[1] and peek[2]:
        from utils.wiseoldman import delete_wom_competition

        if not await delete_wom_competition(peek[1], peek[2]):
            # Keep going — the DT side must never be held hostage by WOM
            # availability; the orphaned comp is logged for manual cleanup.
            pass

    def _apply():
        with db_session() as s:
            ev = s.query(Event).filter(Event.id == event_id).first()
            if not ev:
                abort_problem(404, "Event not found", f"No event {event_id}.")
            _assert_event_admin(s, user_id, ev)
            if ev.status != "draft":
                abort_problem(409, "Event already started",
                              "The WOM link can only change while the event "
                              "is a draft.")
            from services.competition_setup import competition_row

            row = competition_row(s, event_id)
            if row is None or not row.wom_competition_id:
                return _detail(s, ev, viewer_id=user_id)
            before_id = row.wom_competition_id
            row.source_mode = "hosted"
            row.wom_competition_id = None
            row.wom_competition_code = None
            row.wom_title = None
            row.wom_starts_at = None
            row.wom_ends_at = None
            row.wom_synced_at = None
            row.wom_sync_error = None
            row.wom_standings = None
            s.add(AuditLog(
                actor_user_id=user_id, group_id=getattr(ev, "group_id", None),
                event_id=event_id, action="event.competition.wom_unlink",
                target=f"web_event_competitions.{event_id}",
                before=f"competition_id:{before_id}", after=None,
            ))
            s.commit()
            return _detail(s, ev, viewer_id=user_id)

    payload = await asyncio.to_thread(_apply)
    _bump(event_id)
    return jsonify(payload)


def _task_boss_plan(task) -> dict:
    """``wom_boss_plan`` over a competition task's bosses, with the names as
    the organiser typed them (CompetitionConfig lower-cases its copy)."""
    import json as _json

    from services.competition_wom import wom_boss_plan

    try:
        config = _json.loads(task.config or "{}") if task is not None else {}
    except (TypeError, ValueError):
        config = {}
    return wom_boss_plan(config.get("npcs") or ())


def _slug_list(slugs) -> str:
    return ", ".join(str(s).replace("_", " ").title() for s in slugs)


def _abort_partial_wom(plan: dict, *, linking: bool) -> None:
    """Some of the race's bosses aren't on the WiseOldMan hiscores. Don't
    decide for the organiser: say which, and offer both ways forward — keep
    the race on DropTracker alone, or confirm (``allow_partial``) and let
    WiseOldMan track the bosses it can while the plugin tracks the rest."""
    unsupported = plan["unsupported"]
    supported = plan["supported"]
    names = ", ".join(unsupported)
    verb = "link the competition" if linking else "create the competition"
    abort_problem(
        409, "Some bosses aren't on WiseOldMan",
        f"WiseOldMan doesn't track {names}. You can run this race on "
        f"DropTracker alone, without WiseOldMan, or {verb} for the "
        f"{len(supported)} boss{'es' if len(supported) != 1 else ''} it does "
        f"track and DropTracker will count {names} itself from the plugin. "
        f"WiseOldMan's own standings won't include {names}.",
        extra={"code": "wom_partial_bosses", "supported": supported,
               "unsupported": unsupported})


@events_bp.post("/events")
async def create_event():
    user_id = current_user_id()
    body = await json_body()
    group_id = body.get("group_id")
    name = (body.get("name") or "").strip()
    # group_id null => global event; _assert_event_admin requires superadmin.
    if group_id is not None and not isinstance(group_id, int):
        abort_problem(422, "Invalid group_id", "'group_id' must be an integer or null.")
    if not (1 <= len(name) <= 120):
        abort_problem(422, "Invalid name", "Event name must be 1–120 characters.")
    formation_mode = body.get("formation_mode") or "admin_assign"
    if formation_mode not in EVENT_FORMATION_MODES:
        abort_problem(
            422,
            "Invalid formation mode",
            f"formation_mode must be one of {list(EVENT_FORMATION_MODES)}.",
        )
    join_code = body.get("join_code")
    if join_code is not None and not isinstance(join_code, str):
        abort_problem(422, "Invalid join code", "join_code must be a string or null.")
    join_code = (join_code or "").strip()
    if len(join_code) > 32:
        abort_problem(422, "Invalid join code", "join_code must be at most 32 characters.")
    # Default: non-plugin (manual) submissions need admin review (2026-07-17).
    submission_policy = body.get("submission_policy") or "confirm_non_api"
    if submission_policy not in EVENT_SUBMISSION_POLICIES:
        abort_problem(
            422,
            "Invalid submission policy",
            f"submission_policy must be one of {list(EVENT_SUBMISSION_POLICIES)}.",
        )
    mode = body.get("mode") or "standard"
    if mode not in EVENT_MODES:
        abort_problem(422, "Invalid mode", f"mode must be one of {list(EVENT_MODES)}.")
    visibility = body.get("visibility") or "public"
    if visibility not in EVENT_VISIBILITIES:
        abort_problem(
            422, "Invalid visibility",
            f"visibility must be one of {list(EVENT_VISIBILITIES)}.",
        )
    # Game format (web43a) — orthogonal to mode. Which kinds THIS user may
    # create is gated inside _apply() (needs a session + superadmin check).
    kind = body.get("kind") or "standard"
    if kind not in EVENT_KINDS:
        abort_problem(422, "Invalid kind", f"kind must be one of {list(EVENT_KINDS)}.")
    # When the Discord scheduled-event mirror goes live: the creation form's
    # "create the Discord event now / when the event goes live" prompt.
    discord_event_policy = body.get("discord_event_policy") or "on_activate"
    if discord_event_policy not in EVENT_DISCORD_POLICIES:
        abort_problem(
            422, "Invalid Discord event policy",
            f"discord_event_policy must be one of {list(EVENT_DISCORD_POLICIES)}.",
        )
    discord_event_lead = _discord_event_lead(body.get("discord_event_lead"))
    ping_config = _parse_ping_config(body.get("pings"))
    if mode == "clan_vs_clan" and kind in COMPETITION_EVENT_KINDS:
        abort_problem(*_COMPETITION_CLAN_LOCK)
    if kind == "luck_ladder" and (mode != "standard" or group_id is None):
        abort_problem(422, "Luck Ladder", "Create Luck Ladder from a single clan.")
    if kind == "loot_rush" and (mode != "standard" or group_id is None):
        abort_problem(422, "Loot Rush runs inside one clan",
                      "A Loot Rush is a single-clan event: create it from your clan.")
    if formation_mode == "solo":
        from services.event_signup import solo_blocked_reason

        problem = solo_blocked_reason(kind, mode)
        if problem:
            abort_problem(422, "Free-for-all unavailable", problem)
    # web119a: clan-vs-clan with no host group = staff-hosted (superadmins
    # only — _assert_event_admin(None) below enforces it). Every clan fields
    # one team whose roster its leaders pick from the sign-up pool, and each
    # clan configures its own Discord channels.
    staff_hosted = mode == "clan_vs_clan" and group_id is None
    roster_min = roster_max = None
    roster_locked = True
    if staff_hosted:
        formation_mode = "signup_pool"
        roster_min = body.get("clan_roster_min")
        roster_max = body.get("clan_roster_max")
        problem = validate_roster_limits(roster_min, roster_max)
        if problem:
            abort_problem(422, "Invalid roster limits", problem)
        if "clan_roster_locked_at_start" in body:
            roster_locked = bool(body.get("clan_roster_locked_at_start"))

    def _apply():
        with db_session() as s:
            # Entitlement/admin on the HOST group — the host "pays" exactly
            # as for a standard event; invited opponents never need a tier.
            _assert_event_admin(s, user_id, group_id)
            # Site-wide event-type gate (web43a): a disabled/admin_only kind
            # is creatable only by superadmins and the kind's test groups.
            # Creation-only — existing events of a toggled-off kind still run.
            # creation_restricted is query-free on the common enabled path
            # (warm registry cache); the user lookup only happens for
            # restricted kinds.
            from services.event_types import creation_restricted

            if creation_restricted(s, kind, group_id=group_id) and not is_superadmin(
                load_user(s, user_id)
            ):
                abort_problem(
                    403, "Event type unavailable",
                    f"The '{kind}' event type is not currently available to "
                    "your group.",
                )
            # Group events default their Discord destination to the group's
            # linked guild (Task 19); admins can re-point it at any guild the
            # bot is in via PUT /events/{id}/discord.
            discord_guild_id = None
            if group_id:
                group = s.query(Group).filter(Group.group_id == group_id).first()
                if group and group.guild_id:
                    discord_guild_id = str(group.guild_id)
            # Explicit lifecycle (Task 21): events are born as drafts and go
            # live only through POST /events/{id}/activate (or the scheduler
            # sweep once starts_at passes). Drafts are unlimited; the tier
            # concurrency limit binds at activation.
            ev = Event(
                group_id=group_id,
                name=name,
                description=(body.get("description") or None),
                status="draft",
                visibility=visibility,
                hide_until_start=_reveal_setting(body),
                starts_at=_dt(body.get("starts_at")),
                ends_at=_dt(body.get("ends_at")),
                has_bingo=False,
                formation_mode=formation_mode,
                requires_confirmation=bool(body.get("requires_confirmation")),
                allow_live_edits=bool(body.get("allow_live_edits")),
                effort_visibility=_effort_visibility_value(
                    body.get("effort_visibility")),
                tasks_visibility=_tasks_visibility_value(
                    body.get("tasks_visibility")),
                allow_late_signups=bool(body.get("allow_late_signups")),
                team_chat_tags=body.get("team_chat_tags") is not False,
                partial_points=bool(body.get("partial_points")),
                partial_points_display=_partial_display(body.get("partial_points_display")),
                submission_policy=submission_policy,
                join_code=join_code or None,
                discord_guild_id=discord_guild_id,
                mode=mode,
                kind=kind,
                discord_event_policy=discord_event_policy,
                discord_event_lead=discord_event_lead,
                ping_config=ping_config,
                per_group_discord=staff_hosted,
                clan_roster_min=roster_min,
                clan_roster_max=roster_max,
                clan_roster_locked_at_start=roster_locked,
                message_config=_new_event_message_config(kind),
            )
            s.add(ev)
            s.commit()
            # Recurring schedule (web82a) — after the commit, so the windows
            # have an event id to hang off. Validation failures abort before
            # anything else is seeded (the draft row is left behind, exactly
            # as it is for any later failed step in this flow).
            if body.get("schedule"):
                _apply_schedule(s, ev, body.get("schedule"), kind=kind)
                s.commit()
            if mode == "clan_vs_clan" and not staff_hosted:
                # Seed the host as an accepted participant; opponents are
                # invited via POST /events/{id}/participants.
                s.add(EventGroup(
                    event_id=ev.id,
                    group_id=group_id,
                    role="host",
                    status="accepted",
                    invited_by_user_id=user_id,
                    responded_at=func.now(),
                ))
                s.commit()
            if kind in COMPETITION_EVENT_KINDS:
                # SOTW/BOTW: build the managed scaffold (hidden race task +
                # roster team + web_event_competitions row). The wizard may
                # create the draft with basics only and fill the competition
                # in on its own step — an empty config scaffolds as a typed
                # placeholder the activation blockers refuse until it's set.
                from services.competition_setup import (
                    ensure_competition_scaffold,
                )
                from web_api.routes.event_task_validation import (
                    validated_competition_config,
                )

                comp_body = body.get("competition")
                participation = _competition_participation_input(comp_body)
                if comp_body:
                    cfg = validated_competition_config(s, kind, comp_body)
                else:
                    cfg = {"kind": "competition",
                           "metric_kind": "skill" if kind == "sotw" else "boss"}
                ensure_competition_scaffold(s, ev, cfg, participation)
                s.commit()
            if ev.discord_guild_id:
                # Desired-state rows for the Discord scheduled event mirror.
                # Default policy ('on_activate') makes this a no-op for the
                # newborn draft — the rows are seeded by activate_event()
                # instead. 'immediate' seeds them now (and the bot reconciler
                # still holds off until starts_at is set and in the future).
                _sync_event_guilds(s, ev)
                s.commit()
            return ev.id

    ev_id = await asyncio.to_thread(_apply)
    return jsonify({"id": ev_id})


def _new_event_message_config(kind) -> str | None:
    """The messages a new event starts with. Races get their own short list
    (suggestion #312); every other kind follows the general defaults."""
    if kind not in COMPETITION_EVENT_KINDS:
        return None
    from services.event_notifications import competition_default_message_config

    return json.dumps(competition_default_message_config())


# Skill/Boss of the Week events are clan-locked: a race belongs to one clan
# (teams inside it are fine — see the ``format`` setting).
_COMPETITION_CLAN_LOCK = (
    422, "Clan-vs-clan not available",
    "Skill/Boss of the Week events run within one clan — use Standard "
    "ownership (teams inside your clan are available as a team race).",
)


def _competition_format_guard(s, ev, cfg: dict) -> None:
    """Refuse a race-format change a draft can't take: back to individual
    while it still has several teams, or any switch once a WiseOldMan
    competition is attached (WOM can't change a competition's type)."""
    from services.competition_setup import (competition_row, competition_teams,
                                            event_race_format)

    new_format = cfg.get("format") or "individual"
    old_format = event_race_format(s, ev.id)
    if new_format == old_format:
        return
    row = competition_row(s, ev.id)
    if row is not None and row.wom_competition_id:
        abort_problem(
            409, "Unlink WiseOldMan first",
            "WiseOldMan can't turn an individual competition into a team one "
            "(or back) — unlink the competition before switching the race "
            "format.", extra={"code": "wom_format_locked"})
    if new_format == "individual" and len(competition_teams(s, ev.id)) > 1:
        abort_problem(
            409, "Remove the extra teams first",
            "An individual race has a single roster — delete the extra teams "
            "(or keep the race as Teams).", extra={"code": "competition_extra_teams"})


_PARTY_WOM_DETAIL = (
    "Clan-only tracking counts kills from the plugin, which knows who was in "
    "each kill. WiseOldMan doesn't, so a clan-only race can't mirror a "
    "WiseOldMan competition.")


def _competition_party_guard(s, ev, cfg: dict) -> None:
    """Refuse clan-only tracking on a race that mirrors a WiseOldMan
    competition (WOM's numbers can't say who a kill was with)."""
    from services.competition_setup import competition_row

    party = cfg.get("party") or {}
    if party.get("require") not in ("any", "all"):
        return
    row = competition_row(s, ev.id)
    if row is not None and row.wom_competition_id:
        abort_problem(409, "Unlink WiseOldMan first", _PARTY_WOM_DETAIL,
                      extra={"code": "wom_party_locked"})


def _competition_participation_input(comp_body) -> str | None:
    """The wizard's participation choice ("whole_clan" / "signup"), validated;
    None = keep/derive the current mode (competition kinds only)."""
    if not isinstance(comp_body, dict):
        return None
    participation = comp_body.get("participation")
    if participation is None:
        return None
    if participation not in ("whole_clan", "signup"):
        abort_problem(422, "Invalid participation",
                      "participation must be 'whole_clan' or 'signup'.")
    return participation


def _event_settings_snapshot(ev) -> dict:
    """Audit snapshot of the scoring/config fields whose changes a manager
    needs to trace (web57a) — points multipliers, review policy, schedule and
    identity — so `event.settings.update` can record a precise before/after."""
    starts_at = getattr(ev, "starts_at", None)
    ends_at = getattr(ev, "ends_at", None)
    return {
        "name": getattr(ev, "name", None),
        "visibility": getattr(ev, "visibility", None),
        "hide_until_start": bool(getattr(ev, "hide_until_start", False)),
        "mode": getattr(ev, "mode", None),
        "kind": getattr(ev, "kind", None),
        "formation_mode": getattr(ev, "formation_mode", None),
        "requires_confirmation": bool(getattr(ev, "requires_confirmation", False)),
        "submission_policy": getattr(ev, "submission_policy", None),
        "bonus_line_points": int(getattr(ev, "bonus_line_points", 0) or 0),
        "bonus_blackout_points": int(getattr(ev, "bonus_blackout_points", 0) or 0),
        "buyins_enabled": bool(getattr(ev, "buyins_enabled", False)),
        "allow_live_edits": bool(getattr(ev, "allow_live_edits", False)),
        "effort_visibility": getattr(ev, "effort_visibility", None) or "public",
        "tasks_visibility": getattr(ev, "tasks_visibility", None) or "public",
        "allow_late_signups": bool(getattr(ev, "allow_late_signups", False)),
        "roster_clan_sync": bool(getattr(ev, "roster_clan_sync", False)),
        "team_chat_tags": getattr(ev, "team_chat_tags", True) is not False,
        "partial_points": bool(getattr(ev, "partial_points", False)),
        "partial_points_display": _partial_display(getattr(ev, "partial_points_display", None)),
        "task_tabs": event_task_tabs.tabs_payload(ev),
        "starts_at": starts_at.isoformat() if starts_at else None,
        "ends_at": ends_at.isoformat() if ends_at else None,
        # web82a — a schedule change moves when submissions count, which is
        # exactly the kind of edit a manager needs to be able to trace.
        "schedule": _schedule_summary(ev),
        # web119a — staff-hosted clan-vs-clan roster limits.
        "clan_roster_min": getattr(ev, "clan_roster_min", None),
        "clan_roster_max": getattr(ev, "clan_roster_max", None),
        "clan_roster_locked_at_start": bool(
            getattr(ev, "clan_roster_locked_at_start", True)),
    }


def clean_task_tab_or_422(ev, raw) -> str | None:
    """A task's tab (web187a) from a request body, or a 422."""
    try:
        return event_task_tabs.clean_task_tab(ev, raw)
    except event_task_tabs.TabError as exc:
        abort_problem(422, "Invalid tab", str(exc))


def _apply_task_tabs(s, ev: Event, raw) -> None:
    """PATCH ``task_tabs`` (web187a): ``{"enabled"?: bool, "tabs"?: [...]}``.

    Either key may be sent alone. Tasks in a tab that the new list drops go
    back to no tab ("Other"), so no task is left pointing at nothing.
    """
    if not isinstance(raw, dict):
        abort_problem(422, "Invalid tabs", "task_tabs must be an object.")
    if "tabs" in raw:
        try:
            after = event_task_tabs.clean_tabs(raw.get("tabs"))
        except event_task_tabs.TabError as exc:
            abort_problem(422, "Invalid tabs", str(exc))
        before = event_task_tabs.stored_tabs(getattr(ev, "task_tabs", None))
        gone = event_task_tabs.removed_keys(before, after)
        if gone:
            (s.query(EventTask)
             .filter(EventTask.event_id == ev.id, EventTask.tab.in_(gone))
             .update({EventTask.tab: None}, synchronize_session=False))
        ev.task_tabs = json.dumps(after) if after else None
    if "enabled" in raw:
        want = bool(raw.get("enabled"))
        if want and not event_task_tabs.stored_tabs(getattr(ev, "task_tabs", None)):
            abort_problem(422, "No tabs", "Add at least one tab before turning tabs on.")
        ev.task_tabs_enabled = want


@events_bp.patch("/events/<int:event_id>")
async def update_event(event_id: int):
    user_id = current_user_id()
    body = await json_body()
    # Set inside _apply when a created-mode race's WOM metrics changed.
    wom_metric_mirror: dict = {}

    def _apply():
        with db_session() as s:
            ev = s.query(Event).filter(Event.id == event_id).first()
            if not ev:
                abort_problem(404, "Event not found", f"No event {event_id}.")
            _assert_event_admin(s, user_id, ev)
            _settings_before = _event_settings_snapshot(ev)
            bank_changed = False
            if "name" in body:
                name = (body.get("name") or "").strip()
                if not (1 <= len(name) <= 120):
                    abort_problem(422, "Invalid name", "Event name must be 1–120 characters.")
                ev.name = name
            if "description" in body:
                ev.description = body.get("description") or None
            if "hide_until_start" in body:
                value = _reveal_setting(body)
                if ev.status != "draft" and value != bool(getattr(ev, "hide_until_start", False)):
                    abort_problem(409, "Event already started", "Only drafts can change the reveal.")
                ev.hide_until_start = value
            if "visibility" in body:
                vis = body.get("visibility") or "public"
                if vis not in EVENT_VISIBILITIES:
                    abort_problem(
                        422, "Invalid visibility",
                        f"visibility must be one of {list(EVENT_VISIBILITIES)}.",
                    )
                ev.visibility = vis
            if "starts_at" in body or "ends_at" in body:
                # LINKED competitions: WOM owns the window — the poller
                # re-syncs drift FROM the competition, so a DT-side edit
                # would be silently overwritten (or worse, freeze gains out
                # at the window gate until the next poll). CREATED comps are
                # DropTracker's own: the edit lands here and mirrors out
                # (the route body pushes it after commit).
                if (ev.kind or "standard") in COMPETITION_EVENT_KINDS:
                    from services.competition_setup import competition_row

                    comp_row = competition_row(s, ev.id)
                    if comp_row is not None and comp_row.source_mode == "linked" \
                            and comp_row.wom_competition_id:
                        abort_problem(
                            422, "Dates follow WiseOldMan",
                            "This event mirrors a WiseOldMan competition — "
                            "edit the dates on WiseOldMan and they sync here "
                            "within a few minutes.")
            if "starts_at" in body:
                ev.starts_at = _dt(body.get("starts_at"))
            if "ends_at" in body:
                ev.ends_at = _dt(body.get("ends_at"))
            if "formation_mode" in body:
                mode = body.get("formation_mode")
                if mode not in EVENT_FORMATION_MODES:
                    abort_problem(
                        422,
                        "Invalid formation mode",
                        f"formation_mode must be one of {list(EVENT_FORMATION_MODES)}.",
                    )
                if is_staff_hosted(ev) and mode != "signup_pool":
                    abort_problem(
                        422, "Sign-up pool only",
                        "Global clan-vs-clan events always use the sign-up pool: "
                        "members sign up and their clan picks the roster.")
                ev.formation_mode = mode
            if "join_code" in body:
                code = body.get("join_code")
                if code is not None and not isinstance(code, str):
                    abort_problem(422, "Invalid join code", "join_code must be a string or null.")
                code = (code or "").strip()
                if len(code) > 32:
                    abort_problem(422, "Invalid join code", "join_code must be at most 32 characters.")
                ev.join_code = code or None
            if "mode" in body:
                new_mode = body.get("mode") or "standard"
                if new_mode not in EVENT_MODES:
                    abort_problem(422, "Invalid mode", f"mode must be one of {list(EVENT_MODES)}.")
                if new_mode != (getattr(ev, "mode", None) or "standard"):
                    is_race = (getattr(ev, "kind", None) or "standard") in COMPETITION_EVENT_KINDS
                    if new_mode == "clan_vs_clan" and is_race:
                        abort_problem(*_COMPETITION_CLAN_LOCK)
                    # Mode is a structural choice: only a team-less draft may
                    # convert (participant rows and clan-bound teams would
                    # otherwise be stranded).
                    if ev.status != "draft":
                        abort_problem(409, "Event already started",
                                      "The event mode can only change while it is a draft.")
                    # Exception: a race drafted as clan-vs-clan before races
                    # were clan-locked may always go back to Standard — its
                    # only team is the roster scaffold, which stays valid.
                    if (not (is_race and new_mode == "standard")
                            and s.query(EventTeam.id)
                            .filter(EventTeam.event_id == ev.id).first()):
                        abort_problem(409, "Teams exist",
                                      "Remove the event's teams before changing its mode.")
                    if new_mode == "clan_vs_clan" and not ev.group_id:
                        # web119a: a global draft becomes staff-hosted
                        # clan-vs-clan (only superadmins reach this — they
                        # alone administer global events). No host row.
                        ev.formation_mode = "signup_pool"
                        ev.per_group_discord = True
                    elif new_mode == "clan_vs_clan":
                        s.add(EventGroup(
                            event_id=ev.id, group_id=ev.group_id, role="host",
                            status="accepted", invited_by_user_id=user_id,
                            responded_at=func.now(),
                        ))
                    else:
                        s.query(EventGroup).filter(
                            EventGroup.event_id == ev.id
                        ).delete(synchronize_session=False)
                    ev.mode = new_mode
            roster_keys = ("clan_roster_min", "clan_roster_max")
            if any(k in body for k in roster_keys) or "clan_roster_locked_at_start" in body:
                if not is_staff_hosted(ev):
                    abort_problem(422, "Not a global clan-vs-clan event",
                                  "Roster limits only apply to global clan-vs-clan events.")
                lo = body["clan_roster_min"] if "clan_roster_min" in body else ev.clan_roster_min
                hi = body["clan_roster_max"] if "clan_roster_max" in body else ev.clan_roster_max
                problem = validate_roster_limits(lo, hi)
                if problem:
                    abort_problem(422, "Invalid roster limits", problem)
                ev.clan_roster_min, ev.clan_roster_max = lo, hi
                if "clan_roster_locked_at_start" in body:
                    ev.clan_roster_locked_at_start = bool(body["clan_roster_locked_at_start"])
            if "kind" in body:
                new_kind = body.get("kind") or "standard"
                if new_kind not in EVENT_KINDS:
                    abort_problem(422, "Invalid kind",
                                  f"kind must be one of {list(EVENT_KINDS)}.")
                if new_kind != (getattr(ev, "kind", None) or "standard"):
                    # Kind is structural (board/bingo state hangs off it):
                    # drafts only, and the site-wide type gate re-binds.
                    if ev.status != "draft":
                        abort_problem(409, "Event already started",
                                      "The event kind can only change while it is a draft.")
                    from services.event_types import is_event_type_creatable

                    if not is_event_type_creatable(
                        s, new_kind,
                        is_superadmin=is_superadmin(load_user(s, user_id)),
                        group_id=ev.group_id,
                    ):
                        abort_problem(
                            403, "Event type unavailable",
                            f"The '{new_kind}' event type is not currently "
                            "available to your group.",
                        )
                    if (new_kind == "board_game"
                            and getattr(ev, "schedule_config", None)
                            and not body.get("schedule")):
                        abort_problem(
                            409, "Schedule not supported",
                            "Board-game events can't use a recurring schedule — "
                            "clear the schedule before switching the event type.",
                            extra={"code": "invalid_schedule", "target": "dates"})
                    if (new_kind == "conquest"
                            and getattr(ev, "schedule_config", None)
                            and not body.get("schedule")):
                        abort_problem(
                            409, "Schedule not supported",
                            "Conquest events can't use a recurring schedule yet. "
                            "Clear the schedule before switching the event type.",
                            extra={"code": "invalid_schedule", "target": "dates"})
                    if (new_kind in COMPETITION_EVENT_KINDS
                            and getattr(ev, "schedule_config", None)
                            and not body.get("schedule")):
                        abort_problem(
                            409, "Schedule not supported",
                            "Skill/Boss of the Week events run on one continuous "
                            "window — clear the schedule before switching the "
                            "event type.",
                            extra={"code": "invalid_schedule", "target": "dates"})
                    if (new_kind in COMPETITION_EVENT_KINDS
                            and (getattr(ev, "mode", None) or "standard") == "clan_vs_clan"):
                        abort_problem(*_COMPETITION_CLAN_LOCK)
                    if new_kind == "luck_ladder" and (
                            (getattr(ev, "mode", None) or "standard") != "standard"
                            or ev.group_id is None):
                        abort_problem(422, "Luck Ladder", "Create Luck Ladder from a single clan.")
                    if new_kind == "loot_rush" and (
                            (getattr(ev, "mode", None) or "standard") != "standard"
                            or ev.group_id is None):
                        abort_problem(422, "Loot Rush runs inside one clan",
                                      "A Loot Rush is a single-clan event.")
                    prev_kind = getattr(ev, "kind", None) or "standard"
                    ev.kind = new_kind
                    # SOTW/BOTW scaffold follows the kind: build it on the way
                    # in (typed placeholder — the Competition step fills it),
                    # tear it down on the way out. A sotw<->botw flip resets
                    # the metric side of the config (skill vs boss) and keeps
                    # the race format.
                    from services.competition_setup import (
                        competition_teams,
                        ensure_competition_scaffold,
                        event_race_format,
                        remove_competition_scaffold,
                    )

                    if (prev_kind in COMPETITION_EVENT_KINDS
                            and new_kind not in COMPETITION_EVENT_KINDS):
                        remove_competition_scaffold(s, ev)
                        if ev.message_config == _new_event_message_config(prev_kind):
                            ev.message_config = None  # untouched race defaults
                    elif new_kind in COMPETITION_EVENT_KINDS:
                        placeholder = {
                            "kind": "competition",
                            "metric_kind": ("skill" if new_kind == "sotw"
                                            else "boss"),
                        }
                        if prev_kind in COMPETITION_EVENT_KINDS:
                            placeholder["format"] = event_race_format(s, ev.id)
                        elif len(competition_teams(s, ev.id)) > 1:
                            # A draft that already has teams becomes a TEAM
                            # race — adopting one of them as an individual
                            # roster would silently drop the others.
                            placeholder["format"] = "teams"
                        ensure_competition_scaffold(s, ev, placeholder)
                        if not ev.message_config:
                            ev.message_config = _new_event_message_config(new_kind)
            if "discord_event_policy" in body:
                policy = body.get("discord_event_policy")
                if policy not in EVENT_DISCORD_POLICIES:
                    abort_problem(
                        422, "Invalid Discord event policy",
                        f"discord_event_policy must be one of {list(EVENT_DISCORD_POLICIES)}.",
                    )
                ev.discord_event_policy = policy
            if "discord_event_lead" in body:
                ev.discord_event_lead = _discord_event_lead(body.get("discord_event_lead"))
            if "pings" in body:
                # Merged by key: the wizard's Schedule step only edits the
                # "Discord event created" roles.
                incoming = body.get("pings") or {}
                clean = json.loads(_parse_ping_config(incoming) or "{}")
                pings = json.loads(ev.ping_config or "{}")
                for key in incoming:
                    pings.pop(key, None)
                pings.update(clean)
                ev.ping_config = json.dumps(pings) if pings else None
            if "competition" in body:
                # SOTW/BOTW settings (metric / source prep / ranking / bonus
                # rules / participation). Draft-only: baselines, WOM linkage
                # and paid-out bonuses all hang off this config once live.
                if (getattr(ev, "kind", None) or "standard") not in COMPETITION_EVENT_KINDS:
                    abort_problem(
                        422, "Not a competition event",
                        "Competition settings only apply to Skill/Boss of "
                        "the Week events.")
                if ev.status != "draft":
                    abort_problem(
                        409, "Competition settings locked",
                        "Competition settings are locked once the event "
                        "starts — you can still edit the end time, "
                        "description and Discord messages.")
                from services.competition_setup import (
                    ensure_competition_scaffold,
                )
                from web_api.routes.event_task_validation import (
                    validated_competition_config,
                )

                comp_body = body.get("competition") or {}
                cfg = validated_competition_config(s, ev.kind, comp_body)
                _competition_format_guard(s, ev, cfg)
                _competition_party_guard(s, ev, cfg)
                mirror_metrics = _competition_metric_guard(s, ev, cfg)
                if mirror_metrics:
                    wom_metric_mirror["metrics"] = mirror_metrics
                participation = _competition_participation_input(comp_body)
                ensure_competition_scaffold(s, ev, cfg, participation)
            if "requires_confirmation" in body:
                # Event-level force: all completions queue for review (PRD D3).
                ev.requires_confirmation = bool(body.get("requires_confirmation"))
            if "allow_live_edits" in body:
                # web68a: opt-in mid-event editability (unlocks the bingo board
                # while active). Flippable at any status — the settings-snapshot
                # diff below audits every change.
                ev.allow_live_edits = bool(body.get("allow_live_edits"))
            if "effort_visibility" in body:
                # web74a: whether EHE shows on the public team/player surfaces
                # or only in the managers' effort report. Recording is
                # unaffected, so flipping it ON later reveals the full history.
                ev.effort_visibility = _effort_visibility_value(
                    body.get("effort_visibility"))
            if "tasks_visibility" in body:
                # web112a: whether participants see the task list and board,
                # or only the organisers do. Flippable at any status — turn
                # it off to reveal a board that was built in private, or
                # leave it on for an event played blind. Every flip lands in
                # the settings-snapshot audit diff below.
                ev.tasks_visibility = _tasks_visibility_value(
                    body.get("tasks_visibility"))
            if "allow_late_signups" in body:
                # web70a: keep self sign-ups open after the event begins. Off by
                # default — the sign-up window normally ends at the start, and
                # the posted Discord prompt retires its button then. Flipping it
                # ON mid-event reopens sign-ups; the retired prompt is not
                # re-posted (post a fresh one from Event → Discord).
                ev.allow_late_signups = bool(body.get("allow_late_signups"))
            if "team_chat_tags" in body:
                # web152a: off stops the plugin badging teammates in clan chat
                # (a free-for-all has a team per player). Takes effect on the
                # next /event_state poll — the roster stamp goes away and the
                # client clears its badges.
                ev.team_chat_tags = body.get("team_chat_tags") is not False
            if "partial_points" in body:
                # web156a: unfinished "points from a list" tasks pay their
                # share of the task points when the event ends. Flipped on an
                # event that is already over, the payout (or its removal)
                # lands now, so a clan that forgot can still settle it.
                want = bool(body.get("partial_points"))
                if want != bool(getattr(ev, "partial_points", False)):
                    ev.partial_points = want
                    if ev.status == "past":
                        from services.event_partial_points import sync_partial_points

                        s.flush()
                        sync_partial_points(s, ev)
            if "partial_points_display" in body:
                # web169a (suggestion #261): how live standings show the
                # partial points a team would be paid if the event ended now.
                ev.partial_points_display = _partial_display(
                    body.get("partial_points_display"))
            if "task_tabs" in body:
                _apply_task_tabs(s, ev, body.get("task_tabs"))
            if "roster_clan_sync" in body:
                # web152a: keep the roster equal to the clan. Needs a host
                # clan — a staff-hosted event's per-clan rosters are picked
                # by hand within their limits.
                want = bool(body.get("roster_clan_sync"))
                if want and not ev.group_id:
                    abort_problem(422, "No host clan",
                                  "Only a clan's own events can follow the clan's members.")
                if want and _effective_status(ev) == "past":
                    abort_problem(409, "Event is over",
                                  "The roster can no longer be changed.")
                ev.roster_clan_sync = want
            if "submission_policy" in body:
                # null = reset to the default (manual submissions need review).
                policy = body.get("submission_policy") or "confirm_non_api"
                if policy not in EVENT_SUBMISSION_POLICIES:
                    abort_problem(
                        422,
                        "Invalid submission policy",
                        f"submission_policy must be one of {list(EVENT_SUBMISSION_POLICIES)}.",
                    )
                ev.submission_policy = policy
            if "leadership" in body:
                from web_api.event_leadership import (
                    effective_leadership,
                    normalize_leadership_input,
                )

                norm = normalize_leadership_input(body.get("leadership") or {})
                if norm is None:
                    abort_problem(
                        422, "Invalid leadership config",
                        "leadership must be {enabled?: bool, co_leaders?: bool, "
                        "selection?: 'admin'|'election'}.",
                    )
                merged = effective_leadership(getattr(ev, "leadership_config", None))
                merged.update(norm)
                ev.leadership_config = json.dumps(merged)
                if not merged["co_leaders"]:
                    # Co-leaders switched off: demote existing ones so the
                    # authority checks and rosters don't keep a dead role.
                    team_ids = [
                        tid for (tid,) in s.query(EventTeam.id)
                        .filter(EventTeam.event_id == ev.id).all()
                    ]
                    if team_ids:
                        (s.query(EventTeamMember)
                         .filter(EventTeamMember.team_id.in_(team_ids),
                                 EventTeamMember.role == "co_leader")
                         .update({EventTeamMember.role: None},
                                 synchronize_session=False))
            if "buyins_enabled" in body or "prize_config" in body:
                # Prize pot (web52a): master toggle + JSON knobs, merged like
                # the leadership config above.
                from db import EventBuyin
                from services.event_prizes import (
                    effective_prize_config,
                    normalize_prize_input,
                )

                from services.event_bank import (
                    bank_countable,
                    counts_in_bank,
                    prizes_state,
                    sync_event_bank,
                )

                counted_in_bank = counts_in_bank(ev)
                if "buyins_enabled" in body:
                    enabled = bool(body.get("buyins_enabled"))
                    if bool(getattr(ev, "buyins_enabled", False)) and not enabled:
                        # Confirm-on-disable: disabling hides the pot but keeps
                        # the records (re-enabling restores it), so any recorded
                        # buy-in/donation gates the toggle behind an explicit
                        # confirm_disable_buyins flag — the DELETE confirm_name
                        # idiom applied to the pot toggle. The 409 carries
                        # {count, total} so the client can render the confirm.
                        stats = (
                            s.query(
                                func.count(EventBuyin.id),
                                func.coalesce(func.sum(EventBuyin.amount), 0),
                            )
                            .filter(EventBuyin.event_id == ev.id,
                                    EventBuyin.status != "void")
                            .first()
                        )
                        count = int(stats[0] or 0)
                        total = int(stats[1] or 0)
                        if count > 0 and not bool(body.get("confirm_disable_buyins")):
                            abort_problem(
                                409, "Buy-ins present",
                                f"This event has {count} recorded buy-ins/donations "
                                f"totalling {total:,} GP — disabling hides the pot but "
                                "keeps the records. Re-send with confirm_disable_buyins "
                                "to continue.",
                                type_="buyins-present",
                                extra={"count": count, "total": total},
                            )
                    ev.buyins_enabled = enabled
                if "prize_config" in body:
                    norm = normalize_prize_input(body.get("prize_config") or {})
                    if norm is None:
                        abort_problem(
                            422, "Invalid prize config",
                            "prize_config must be {default_buyin?: int>=0, "
                            "distribution?: 'first_only'|'top_n'|'custom_split', "
                            "top_n?: int>=1, splits?: [positive ints summing to 100], "
                            "advertise?: bool, show_contributors?: bool, "
                            "allow_leader_mark?: bool}.",
                        )
                    merged = effective_prize_config(getattr(ev, "prize_config", None))
                    if norm.get("count_in_bank", merged["count_in_bank"]) != merged["count_in_bank"]:
                        # It moves the clan bank's balance, so it takes the
                        # right to manage the bank as well as the event.
                        if not bank_countable(ev):
                            abort_problem(
                                422, "No clan bank to count in",
                                "Only an event run by one clan can count in its bank.")
                        assert_group_permission(s, user_id, ev.group_id, "bank.manage",
                                                manageable_guild_ids(user_id))
                    merged.update(norm)
                    ev.prize_config = json.dumps(merged)
                if (counted_in_bank and not counts_in_bank(ev)
                        and prizes_state(s, ev)["recorded"]):
                    abort_problem(
                        409, "Prizes already recorded",
                        "Undo the recorded prizes first, then turn this off.")
                if counted_in_bank or counts_in_bank(ev):
                    s.flush()
                    bank_changed = sync_event_bank(s, ev, user_id, was_counting=counted_in_bank)
            # Bingo bonus config (Task 20, PRD D7): 0 disables a bonus. The
            # board itself is replaced via PUT /events/{id}/bingo.
            for key in ("bonus_line_points", "bonus_blackout_points"):
                if key in body:
                    val = body.get(key)
                    if not isinstance(val, int) or isinstance(val, bool) or val < 0:
                        abort_problem(
                            422, "Invalid bonus points",
                            f"'{key}' must be a non-negative integer.",
                        )
                    setattr(ev, key, val)
            # Recurring schedule (web82a). Runs after every other field is set
            # so windows materialize against the NEW dates, and re-runs on a
            # date change even when the rule itself didn't move — the windows
            # are clamped to [starts_at, ends_at] and would otherwise drift
            # out of sync with them.
            if "schedule" in body:
                _apply_schedule(s, ev, body.get("schedule"))
            elif (getattr(ev, "schedule_config", None)
                    and any(k in body for k in ("starts_at", "ends_at"))):
                from services.event_schedule import parse_config

                _apply_schedule(s, ev, parse_config(ev.schedule_config))
            if "hide_until_start" in body or (
                    "starts_at" in body and getattr(ev, "hide_until_start", False)):
                if hidden_before_start(ev):
                    # Changing a privacy setting must not delete existing Discord
                    # conversations, roles or scheduled events as a side effect.
                    from db.models import EventGuild, EventTeamDiscord

                    if (s.query(EventTeamDiscord.id).filter(
                            EventTeamDiscord.event_id == event_id,
                            sa_or(EventTeamDiscord.channel_id.isnot(None),
                                  EventTeamDiscord.role_id.isnot(None),
                                  EventTeamDiscord.voice_channel_id.isnot(None))).first()
                            or s.query(EventGuild.id).filter(
                                EventGuild.event_id == event_id,
                                EventGuild.discord_scheduled_event_id.isnot(None)).first()):
                        abort_problem(409, "Already published to Discord",
                                      "Remove the Discord event or team channels and roles before hiding this draft.")
                _sync_team_discord(s, ev)
            if any(k in body for k in ("name", "description", "starts_at", "ends_at",
                                       "hide_until_start", "discord_event_policy",
                                       "discord_event_lead")):
                # Flip synced guild rows back to pending so the bot edits the
                # live Discord scheduled event (never re-creates: the row
                # keeps its discord_scheduled_event_id).
                _sync_event_guilds(s, ev)
            # Free-for-all: checked against the FINAL kind/mode (either may
            # have moved in this same PATCH). Switching an event with shared
            # teams to solo splits them — each member onto a team of their
            # own, the ledger re-folded per player.
            solo_split = None
            if (ev.formation_mode or "") == "solo" and \
                    any(k in body for k in ("formation_mode", "kind", "mode")):
                from services.event_signup import (SignupError,
                                                   solo_blocked_reason,
                                                   split_into_solo_teams)

                problem = solo_blocked_reason(ev.kind, ev.mode)
                if problem:
                    abort_problem(422, "Free-for-all unavailable", problem)
                if _team_discord_enabled(ev):
                    abort_problem(422, "Team channels are on",
                                  "Turn off per-team Discord channels first — "
                                  "a free-for-all would get a channel per player.")
                if _settings_before.get("formation_mode") != "solo":
                    try:
                        solo_split = split_into_solo_teams(s, ev)
                    except SignupError as e:
                        abort_problem(e.status, e.title, e.detail)
                    if solo_split.get("new_teams"):
                        _mark_team_discord_dirty(s, event_id)
            roster_sync = None
            if getattr(ev, "roster_clan_sync", False) and not _settings_before.get("roster_clan_sync"):
                # Turned on: bring the roster in line now rather than on the
                # sweep's next tick, so the manager sees the result.
                from services.event_signup import sync_clan_roster

                s.flush()
                roster_sync = sync_clan_roster(s, ev)
                if roster_sync["added"] or roster_sync["removed"]:
                    _mark_team_discord_dirty(s, event_id)
            # Audit only the scoring/config fields that actually changed — a
            # no-op PATCH (or one touching non-tracked keys) writes no row.
            _settings_after = _event_settings_snapshot(ev)
            _changed = {
                k: {"from": _settings_before[k], "to": v}
                for k, v in _settings_after.items()
                if _settings_before.get(k) != v
            }
            if _changed:
                if solo_split and solo_split.get("split_teams"):
                    _changed["solo_split"] = solo_split
                if roster_sync:
                    _changed["roster_sync"] = roster_sync
                s.add(AuditLog(
                    actor_user_id=user_id, group_id=ev.group_id, event_id=event_id,
                    action="event.settings.update",
                    target=f"web_events.{ev.id}",
                    after=json.dumps(_changed),
                ))
            s.commit()
            if bank_changed:
                from services.event_bank import refresh_board

                refresh_board(ev)
            return _detail(s, ev, viewer_id=user_id)

    # A kind switch AWAY from a competition kind tears the scaffold down —
    # peek the created-mode linkage first so the WOM comp can be deleted
    # after (the row, and its code, are gone once _apply commits).
    switching_kind = "kind" in body
    created_before = None
    if switching_kind:
        def _peek_created_link():
            # Fail-soft like the delete peek: a kind switch on any ordinary
            # event must survive the pre-web105a-DDL window.
            try:
                with db_session() as s:
                    from services.competition_setup import competition_row

                    row = competition_row(s, event_id)
                    if (row is None or row.source_mode != "created"
                            or not row.wom_competition_id
                            or not row.wom_competition_code):
                        return None
                    return (row.wom_competition_id, row.wom_competition_code)
            except Exception:
                return None

        created_before = await asyncio.to_thread(_peek_created_link)

    payload = await asyncio.to_thread(_apply)
    if (created_before is not None
            and (body.get("kind") or "standard") not in COMPETITION_EVENT_KINDS):
        try:
            from utils.wiseoldman import delete_wom_competition

            await delete_wom_competition(*created_before)
        except Exception:
            pass  # best-effort; the orphan is logged by the wrapper
    # Created-mode competitions mirror name/date edits out to WiseOldMan
    # (best-effort — a WOM hiccup stamps wom_sync_error, never blocks the
    # edit; the admin sees the sync state on the event page).
    if (wom_metric_mirror
            or any(k in body for k in ("name", "starts_at", "ends_at"))):
        await _mirror_competition_edit(
            event_id, metrics=wom_metric_mirror.get("metrics"))
        if wom_metric_mirror:
            # Re-read: the response should show any mirror failure.
            def _reload():
                with db_session() as s:
                    ev = s.query(Event).filter(Event.id == event_id).first()
                    return _detail(s, ev, viewer_id=user_id) if ev else payload
            payload = await asyncio.to_thread(_reload)
    _bump(event_id)
    return private_no_store(jsonify(payload))


def _competition_metric_guard(s, ev, cfg: dict) -> Optional[list]:
    """A metric edit on a race that mirrors a WiseOldMan competition.

    Linked: WOM owns the competition, so the skill/bosses can't change here
    (the organiser unlinks first). Created: DropTracker owns it, so the edit
    goes out to WOM — returns the new WOM metric slugs when they changed
    (None when there is nothing to send). A boss race must keep at least one
    boss WOM tracks; the rest race plugin-only."""
    from services.competition import CompetitionConfig
    from services.competition_setup import competition_row, competition_task

    row = competition_row(s, ev.id)
    if row is None or not row.wom_competition_id:
        return None
    task = competition_task(s, ev.id)
    old = CompetitionConfig(task.config if task is not None else None)
    new = CompetitionConfig(cfg)
    if (old.metric_kind, old.skill, set(old.npcs)) == (
            new.metric_kind, new.skill, set(new.npcs)):
        return None
    if row.source_mode != "created":
        abort_problem(
            409, "Unlink WiseOldMan first",
            "This race mirrors a WiseOldMan competition, so its "
            f"{'bosses follow' if new.metric_kind == 'boss' else 'skill follows'} "
            "that competition. Unlink it to change them here.",
            extra={"code": "wom_linked_metric_locked"})

    from services.competition_wom import wom_boss_plan
    from utils.wiseoldman import wom_skill_metric

    def _slugs(config, raw_npcs):
        if config.metric_kind == "skill":
            slug = wom_skill_metric(config.skill) if config.skill else None
            return [slug] if slug else []
        return wom_boss_plan(raw_npcs)["slugs"]

    import json as _json

    try:
        old_raw = _json.loads(task.config or "{}") if task is not None else {}
    except (TypeError, ValueError):
        old_raw = {}
    new_slugs = _slugs(new, cfg.get("npcs") or ())
    if not new_slugs:
        abort_problem(
            409, "WiseOldMan can't track this",
            "WiseOldMan doesn't track "
            + ("any of these bosses" if new.metric_kind == "boss" else "this skill")
            + ", so the WiseOldMan competition can't follow this change. "
            "Delete the WiseOldMan competition to run the race on DropTracker "
            "alone, or keep at least one boss WiseOldMan tracks.",
            extra={"code": "wom_no_supported_bosses"})
    old_slugs = _slugs(old, old_raw.get("npcs") or ())
    return new_slugs if set(new_slugs) != set(old_slugs) else None


async def _mirror_competition_edit(event_id: int, metrics: Optional[list] = None) -> None:
    """Push a DT-side name/date (and, when given, metric) edit out to a
    created-mode WOM competition."""
    def _peek():
        with db_session() as s:
            ev = s.query(Event).filter(Event.id == event_id).first()
            if ev is None or (ev.kind or "standard") not in COMPETITION_EVENT_KINDS:
                return None
            from services.competition_setup import competition_row

            row = competition_row(s, event_id)
            if (row is None or row.source_mode != "created"
                    or not row.wom_competition_id or not row.wom_competition_code):
                return None
            return {"competition_id": row.wom_competition_id,
                    "code": row.wom_competition_code,
                    "title": ev.name,
                    "starts_at": ev.starts_at, "ends_at": ev.ends_at}

    info = await asyncio.to_thread(_peek)
    if info is None:
        return
    from utils.wiseoldman import edit_wom_competition

    ok = await edit_wom_competition(
        info["competition_id"], info["code"], title=info["title"],
        starts_at=info["starts_at"], ends_at=info["ends_at"], metrics=metrics)
    if ok and metrics:
        try:
            from utils.wiseoldman import invalidate_competition_cache

            invalidate_competition_cache(info["competition_id"])
        except Exception:
            pass

    def _stamp():
        with db_session() as s:
            row = (s.query(EventCompetition)
                   .filter(EventCompetition.event_id == event_id).first())
            if row is None:
                return
            if ok:
                row.wom_title = info["title"]
                row.wom_starts_at = info["starts_at"]
                row.wom_ends_at = info["ends_at"]
                row.wom_sync_error = None
            else:
                row.wom_sync_error = (
                    "edit mirror failed — WOM didn't accept the "
                    + ("boss/skill" if metrics else "title/date") + " update")[:255]
            s.commit()

    await asyncio.to_thread(_stamp)


def _enqueue_orphan_scheduled_events(s, event_id: int) -> None:
    """Before dropping an event's ``web_event_guilds`` rows, hand any live
    Discord scheduled events to the bot's teardown queue (the Web API never
    talks to Discord). Best-effort: a Redis hiccup must not block the delete —
    a stray Discord scheduled event is recoverable; a half-deleted event is
    not."""
    try:
        from services.event_scheduled_events import (
            ORPHAN_SCHED_EVENTS_KEY,
            orphan_scheduled_event_payloads,
        )
        from utils.redis import redis_client

        for payload in orphan_scheduled_event_payloads(s, event_id):
            redis_client.rpush(ORPHAN_SCHED_EVENTS_KEY, json.dumps(payload))
    except Exception:
        pass


def _enqueue_orphan_team_discord(s, event_id: int, team_id: int | None = None) -> None:
    """Before FK-wiping ``web_event_team_discord`` rows (event hard delete, or
    a single team's delete), hand any live auto-created roles/channels to the
    bot's teardown queue (web53a). Best-effort, same contract as
    :func:`_enqueue_orphan_scheduled_events`."""
    try:
        from services.event_team_discord import (
            enqueue_team_discord_orphans,
            orphan_team_discord_payloads,
        )
        from utils.redis import redis_client

        enqueue_team_discord_orphans(
            redis_client, orphan_team_discord_payloads(s, event_id, team_id))
    except Exception:
        pass


def _sync_team_discord(s, ev: Event) -> None:
    """Re-materialize the desired ``web_event_team_discord`` rows (web53a).
    ImportError-guarded like every web_api -> services lazy import (the
    unit-test conftest stubs ``services``); real failures still surface."""
    try:
        from services.event_team_discord import sync_event_team_discord
    except ImportError:
        return
    sync_event_team_discord(s, ev)


def _team_discord_enabled(ev: Event) -> bool:
    """Whether the event-level per-team Discord config provisions anything
    (free-for-all refuses to turn that into a channel per player)."""
    try:
        from services.event_team_discord import (config_enabled,
                                                 effective_team_discord_config)
    except ImportError:
        return False
    return config_enabled(effective_team_discord_config(
        getattr(ev, "team_discord_config", None)))


def _mark_team_discord_dirty(s, event_id: int, team_id: int | None = None) -> None:
    """Roster changed: flag the team's Discord rows for a membership re-sync
    on the bot's next tick (web53a). Same ImportError guard as above."""
    try:
        from services.event_team_discord import mark_team_members_dirty
    except ImportError:
        return
    mark_team_members_dirty(s, event_id, team_id)


def _sync_buyin_team(s, event_id: int, player_id: int, team_id: int | None) -> None:
    """Roster changed: point that player's live buy-ins at their new placement
    (``None`` = back in the pool / off the roster).

    This is what lets a buy-in be recorded at sign-up, before any draft: see
    ``services/event_buyins.py`` for the invariant. Lazy import — the unit-test
    conftest stubs the ``services`` package."""
    from services.event_buyins import sync_buyin_team

    sync_buyin_team(s, event_id, player_id, team_id)


def _purge_team(s, event_id: int, team) -> None:
    """Delete a team and every row scoped to it (services/event_team_purge.py
    — shared with clan withdrawal/removal and the start-of-event drop)."""
    from services.event_team_purge import purge_team

    purge_team(s, event_id, team)


def _cascade_delete_event(s, ev: Event) -> None:
    """Delete ``ev`` and every row scoped to it — children first, since no ORM
    cascade is configured on these FKs (mirrors the per-team cascade in
    ``delete_team``, widened to the whole event). Order matters: board-game
    effects reference inventory rows; everything team/task/cell-scoped is
    removed before the teams/tasks/cells themselves; event templates keep only
    a nullable provenance pointer, which we null out."""
    from db import (
        EventBoardConfig,
        EventBoardEffect,
        EventBoardPosition,
        EventBoardTile,
        EventBuyin,
        EventChannel,
        EventCoinLedger,
        EventGuild,
        EventShopRotation,
        EventTeamCooldown,
        EventTeamInventory,
        EventTemplate,
    )

    event_id = ev.id
    team_ids = [
        tid for (tid,) in s.query(EventTeam.id).filter(EventTeam.event_id == event_id).all()
    ]
    cell_ids = [
        cid
        for (cid,) in s.query(EventBingoCell.id).filter(EventBingoCell.event_id == event_id).all()
    ]

    def _wipe(model, *conds) -> None:
        s.query(model).filter(*conds).delete(synchronize_session=False)

    # Board-game economy (web44a–web50a). Effects reference inventory rows, so
    # they must go first; the rest are plain event_id children.
    _wipe(EventBoardEffect, EventBoardEffect.event_id == event_id)
    _wipe(EventCoinLedger, EventCoinLedger.event_id == event_id)
    _wipe(EventTeamCooldown, EventTeamCooldown.event_id == event_id)
    _wipe(EventTeamInventory, EventTeamInventory.event_id == event_id)
    _wipe(EventShopRotation, EventShopRotation.event_id == event_id)
    _wipe(EventBoardPosition, EventBoardPosition.event_id == event_id)
    _wipe(EventBoardConfig, EventBoardConfig.event_id == event_id)
    _wipe(EventBoardTile, EventBoardTile.event_id == event_id)

    # Conquest map + live state (web120a). Its event FKs cascade as well; wiped
    # explicitly like everything else here, but only for a Conquest event —
    # the tables don't exist before the web120a migration. Children of the
    # tiles first; rules also hang off the tasks deleted below.
    if (getattr(ev, "kind", None) or "standard") == "conquest":
        from db.models import (ConquestBattle, ConquestEdge, ConquestHold,
                               ConquestHotZone, ConquestMap, ConquestRegion,
                               ConquestRule, ConquestTeamState, ConquestTile,
                               ConquestTroops)
        for model in (ConquestBattle, ConquestHold, ConquestTroops, ConquestHotZone,
                      ConquestTeamState, ConquestEdge, ConquestRule, ConquestTile,
                      ConquestRegion, ConquestMap):
            _wipe(model, model.event_id == event_id)

    # Points / progress / completion ledger + prize-pot ledger (web52a), and
    # per-player kill effort (its team_id FK blocked team deletion: a group
    # removal failed on it, request 4).
    from db.models import EventEffort, EventGuest, EventWindow
    _wipe(EventEffort, EventEffort.event_id == event_id)
    _wipe(EventPlayerPoints, EventPlayerPoints.event_id == event_id)
    _wipe(EventProgress, EventProgress.event_id == event_id)
    _wipe(EventCompletion, EventCompletion.event_id == event_id)
    _wipe(EventBuyin, EventBuyin.event_id == event_id)

    # Clan-point payout config + award ledger (web114a). The clan points the
    # event already paid (player_points rows) deliberately STAY — they are the
    # clan's economy, not event state; revoke them from the manager first if
    # they should go too. Only the ledger linking them to this event goes.
    from db.models import EventPointAward, EventPointConfig
    _wipe(EventPointAward, EventPointAward.event_id == event_id)
    _wipe(EventPointConfig, EventPointConfig.event_id == event_id)

    # SOTW/BOTW linkage row (web105a). Any DT-created WOM competition is NOT
    # deleted here — phase 3's delete-mirroring handles it before this runs.
    from db import EventCompetition
    _wipe(EventCompetition, EventCompetition.event_id == event_id)

    # Bingo completions hang off cells (no event_id), so scope them by cell.
    if cell_ids:
        _wipe(EventBingoCompletion, EventBingoCompletion.cell_id.in_(cell_ids))
    _wipe(EventBingoCell, EventBingoCell.event_id == event_id)

    # Rosters / votes / signups. Team members hang off teams (no event_id).
    _wipe(EventLeaderVote, EventLeaderVote.event_id == event_id)
    _wipe(EventSignup, EventSignup.event_id == event_id)
    # Posted sign-up prompts (web70a). The Discord messages themselves go with
    # the channel/event teardown the caller already queued; these rows only
    # exist so the bot could find them, and their FK would block the delete.
    _wipe(EventSignupMessage, EventSignupMessage.event_id == event_id)
    _wipe(EventGuest, EventGuest.event_id == event_id)
    _wipe(EventWindow, EventWindow.event_id == event_id)
    if team_ids:
        _wipe(EventTeamMember, EventTeamMember.team_id.in_(team_ids))

    # Discord destination + scheduled-event mirror rows (the real Discord
    # scheduled events were already queued for teardown by the caller), plus
    # the per-team role/channel rows (web53a — real roles/channels likewise
    # already queued on the orphan list by the caller).
    from db import EventTeamDiscord
    from db.models import EventMessageLayout

    _wipe(EventChannel, EventChannel.event_id == event_id)
    _wipe(EventGuild, EventGuild.event_id == event_id)
    _wipe(EventTeamDiscord, EventTeamDiscord.event_id == event_id)
    # Per-event message-layout overrides (web66a; event_id 0 rows are the
    # group-level layouts and are untouched — event_id here is a real id).
    _wipe(EventMessageLayout, EventMessageLayout.event_id == event_id)

    # The tasks + teams those children referenced, then the participants.
    _wipe(EventTask, EventTask.event_id == event_id)
    _wipe(EventTeam, EventTeam.event_id == event_id)
    _wipe(EventGroup, EventGroup.event_id == event_id)

    # Templates keep a nullable provenance pointer (ondelete SET NULL). Null it
    # explicitly so the delete never trips the FK even if the live constraint
    # wasn't created with SET NULL — templates outlive the events they came
    # from.
    s.query(EventTemplate).filter(EventTemplate.source_event_id == event_id).update(
        {EventTemplate.source_event_id: None}, synchronize_session=False
    )

    s.delete(ev)


@events_bp.delete("/events/<int:event_id>")
async def delete_event(event_id: int):
    """Permanently delete an event and everything scoped to it — tasks, teams,
    rosters, progress/completion ledger, bingo + board-game state, sign-ups and
    Discord config rows. Event admins (group owner/admin, or superadmin for
    global events) only; audit-logged.

    Guardrails: a *live* event must be ended first (409) so its Discord
    scheduled events, standings board and active-matching state wind down in
    order; and the caller must echo the event's exact name in ``confirm_name``
    (422 otherwise) — the explicit confirmation that keeps a misfired request
    from erasing real history. Drafts and ended events are fair game (the point
    is to keep abandoned drafts from cluttering the history)."""
    user_id = current_user_id()
    body = await json_body()
    confirm = body.get("confirm_name")

    def _peek_created():
        # Fail-soft: this peek must never block an event delete — including
        # on a deploy that raced ahead of the web105a DDL (no table yet).
        try:
            with db_session() as s:
                from services.competition_setup import competition_row

                row = competition_row(s, event_id)
                if (row is None or row.source_mode != "created"
                        or not row.wom_competition_id
                        or not row.wom_competition_code):
                    return None
                return (row.wom_competition_id, row.wom_competition_code)
        except Exception:
            return None

    created_comp = await asyncio.to_thread(_peek_created)

    def _apply():
        with db_session() as s:
            ev = _load_event_or_404(s, event_id)
            _assert_event_admin(s, user_id, ev)
            if _effective_status(ev) == "active":
                abort_problem(
                    409,
                    "Event is live",
                    "End the event before deleting it — a running event can't "
                    "be deleted.",
                )
            # Explicit confirmation: the caller must echo the event name
            # (case/whitespace-insensitive), matching the UI's type-to-confirm.
            want = " ".join((ev.name or "").strip().lower().split())
            got = (
                " ".join(confirm.strip().lower().split())
                if isinstance(confirm, str)
                else ""
            )
            if not got or got != want:
                abort_problem(
                    422,
                    "Confirmation required",
                    "Type the event's exact name to confirm deletion.",
                )

            group_id = ev.group_id
            name = ev.name
            eff = _effective_status(ev)

            # Hand any live Discord scheduled events + auto-created team
            # roles/channels to the bot for teardown before we drop the rows
            # that describe them.
            _enqueue_orphan_scheduled_events(s, event_id)
            _enqueue_orphan_team_discord(s, event_id)
            _cascade_delete_event(s, ev)
            s.add(
                AuditLog(
                    actor_user_id=user_id,
                    group_id=group_id,
                    event_id=event_id,
                    action="event.delete",
                    target=f"web_events.{event_id}",
                    before=f"name:{name} status:{eff}",
                    after=None,
                )
            )
            s.commit()

    await asyncio.to_thread(_apply)
    # The event's DT rows are gone; a created-mode WOM competition goes with
    # it (DropTracker made it — an orphan with a lost code helps no one).
    # After the DB delete deliberately: a failed confirm above must never
    # cost the WOM comp. Best-effort — a WOM hiccup just logs the orphan.
    if created_comp is not None:
        try:
            from utils.wiseoldman import delete_wom_competition

            await delete_wom_competition(*created_comp)
        except Exception:
            pass
    # Forget it in Redis: drop from the active-matching set and nudge the
    # consumer to refresh its matcher state (both best-effort no-ops on error).
    try:
        from services.event_lifecycle import _mark_active_in_redis

        _mark_active_in_redis(event_id, False)
    except Exception:
        pass
    _bump(event_id)
    return jsonify({"ok": True})


# --------------------------------------------------------------------------- #
# Explicit lifecycle (Task 21): draft -> active -> past, one-way.
# The scheduler sweep in workers/event_consumer.py reuses the exact same
# services.event_lifecycle functions — one code path.
# --------------------------------------------------------------------------- #
def _run_lifecycle_transition(event_id: int, user_id: int, action: str,
                              *, start_now: bool = False) -> dict:
    # Lazy service import (pytest conftest stubs `services`).
    from services import event_lifecycle

    with db_session() as s:
        ev = _load_event_or_404(s, event_id)
        _assert_event_admin(s, user_id, ev)
        user = load_user(s, user_id)
        try:
            if action == "activate":
                event_lifecycle.activate_event(
                    s, ev, actor_user_id=user_id, user=user, start_now=start_now,
                )
            else:
                event_lifecycle.end_event(s, ev, actor_user_id=user_id)
        except event_lifecycle.LifecycleError as exc:
            abort_problem(exc.status, exc.title, exc.detail)
        s.commit()
        return _detail(s, ev, viewer_id=user_id)


@events_bp.get("/events/<int:event_id>/readiness")
async def event_readiness(event_id: int):
    """Pre-flight the activation checks WITHOUT activating (event admin). Powers
    the manager's "Check readiness" button so a leader can confirm the event
    will be ready when its start time is reached — and, when it isn't, get the
    structured list of what to fix (each tagged with the section to fix it in).
    Read-only; safe to poll."""
    user_id = current_user_id()

    def _check():
        from services import event_lifecycle

        with db_session() as s:
            ev = _load_event_or_404(s, event_id)
            _assert_event_admin(s, user_id, ev)
            return event_lifecycle.readiness_report(s, ev)

    return private_no_store(jsonify(await asyncio.to_thread(_check)))


@events_bp.post("/events/<int:event_id>/activate")
async def activate_event(event_id: int):
    """Explicit activation (event admin). Validates readiness (≥1 team, a
    complete bingo board when has_bingo, a future end date) and the tier's
    ``events_max_active`` concurrency limit (409 at the limit; global events
    and superadmins bypass). A draft scheduled for a future ``starts_at`` is
    refused with 409 unless the body carries ``{"start_now": true}`` — the
    schedule activates it on its own and sign-ups are already open. Effects
    live in services.event_lifecycle."""
    user_id = current_user_id()
    # Body optional: the bot and older clients POST with none.
    body = await json_body(required=False)
    start_now = bool(body.get("start_now")) if isinstance(body, dict) else False
    payload = await asyncio.to_thread(
        _run_lifecycle_transition, event_id, user_id, "activate", start_now=start_now,
    )
    _bump(event_id)
    return private_no_store(jsonify(payload))


@events_bp.post("/events/<int:event_id>/end")
async def end_event(event_id: int):
    """Explicit end (event admin): active -> past, final standings announced.
    A created-mode WOM competition is closed alongside (endsAt = now), so the
    public WOM page stops collecting gains this event no longer counts."""
    user_id = current_user_id()
    payload = await asyncio.to_thread(_run_lifecycle_transition, event_id, user_id, "end")
    try:
        from services.competition_wom import mirror_competition_end

        await mirror_competition_end(event_id)
    except Exception:
        pass  # best-effort; wom_sync_error carries the state
    _bump(event_id)
    return private_no_store(jsonify(payload))


def clean_task_visibility(body: dict, default: str | None = "private") -> str | None:
    """Validated EVENT_TASK_VISIBILITIES value from a request body.

    ``default`` is returned when the key is absent ("private" on create —
    audit: defaulting to public quietly shipped clan-specific labels into the
    shared cross-group library; sharing is now the deliberate choice — and
    None on PATCH, where an absent key means "leave the library copy
    alone")."""
    if "visibility" not in body:
        return default
    visibility = body.get("visibility")
    if visibility not in EVENT_TASK_VISIBILITIES:
        abort_problem(
            422, "Invalid visibility",
            f"visibility must be one of {list(EVENT_TASK_VISIBILITIES)}.",
        )
    return visibility


def _canonical_config(config) -> str | None:
    """Whitespace/key-order-insensitive form of a task config for equality
    checks. Falls back to the raw value on unparseable input."""
    if not config:
        return None
    try:
        parsed = json.loads(config) if isinstance(config, str) else config
    except (TypeError, ValueError):
        return str(config)
    if not parsed:
        return None
    return json.dumps(parsed, sort_keys=True)


def save_task_to_library(s, ev: Event, task: EventTask, visibility: str) -> str:
    """Upsert the task's reusable library copy (source='group').

    Public rows show in every group's picker; private rows only in the owning
    group's. Keyed per group by lower-cased name so re-saving a same-named
    task updates the preset instead of duplicating it. The bingo designer's
    ``bingo_auto`` config marker is task-instance bookkeeping and is stripped
    from the preset.

    The global library keeps at most one public preset per set of
    *requirements* (type + target + target_value + config; custom tasks are
    identified by their name too, since their requirements are free-form):

    - Copying a preset the group can already see (same name AND requirements)
      saves nothing — the picker row already exists.
    - Saving a same-requirements task under a new name as "public" is demoted
      to a private, group-only preset instead of a second public copy.
    - A "private" save never adopts a same-named PUBLIC row: library copies
      land in events as private tasks, so an edit of such a copy must stay
      independent of the shared template other clans already picked — only a
      deliberate "public" save updates the public preset.

    Returns the visibility actually stored so callers can mirror it onto the
    task row (it may differ from the requested one via the demotion rule)."""
    name = (task.label or "").strip()[:120]
    if not name:
        return visibility
    config = task.config
    if config:
        try:
            parsed = json.loads(config)
            # Task-instance bookkeeping, not part of the reusable preset:
            # the bingo designer's marker and a Loot Sweep set's position.
            if isinstance(parsed, dict):
                stripped = [parsed.pop(k, None) for k in ("bingo_auto", "position")]
                if any(v is not None for v in stripped):
                    config = json.dumps(parsed) if parsed else None
        except (TypeError, ValueError):
            pass
    target = task.target[:120] if task.target else None
    canon_config = _canonical_config(config)

    group_match = (
        EventTaskLibraryItem.group_id == ev.group_id
        if ev.group_id is not None
        else EventTaskLibraryItem.group_id.is_(None)
    )
    row = (
        s.query(EventTaskLibraryItem)
        .filter(
            EventTaskLibraryItem.source == "group",
            group_match,
            func.lower(EventTaskLibraryItem.name) == name.lower(),
        )
        .first()
    )
    if (row is not None and visibility == "private"
            and (row.visibility or "public") == "public"):
        # Editing an event task must not silently rewrite (or unshare) the
        # group's same-named PUBLIC preset — that's the shared template other
        # clans copy from. The task keeps its private visibility; the preset
        # only changes on an explicit "public" save.
        return visibility

    # Requirement duplicates among presets this group's picker already shows:
    # public rows from anywhere, plus the group's own. Target/type matching
    # rides the DB's case-insensitive collation; config equality is checked
    # canonically in Python (the table is small).
    target_filter = (
        EventTaskLibraryItem.target == target
        if target
        else sa_or(EventTaskLibraryItem.target.is_(None), EventTaskLibraryItem.target == "")
    )
    tv_filter = (
        EventTaskLibraryItem.target_value == task.target_value
        if task.target_value is not None
        else EventTaskLibraryItem.target_value.is_(None)
    )
    candidates = (
        s.query(EventTaskLibraryItem)
        .filter(
            EventTaskLibraryItem.active.is_(True),
            EventTaskLibraryItem.type == task.type,
            target_filter,
            tv_filter,
        )
        .all()
    )
    dups = [
        r for r in candidates
        if (row is None or r.id != row.id)
        and ((r.visibility or "public") == "public" or r.group_id == ev.group_id)
        and _canonical_config(r.config) == canon_config
    ]
    if task.type == "custom":
        # Free-form manual tasks: empty goal fields don't make two different
        # chores "the same task" — only an outright name collision does.
        dups = [r for r in dups if r.name.lower() == name.lower()]

    if row is None and any(r.name.lower() == name.lower() for r in dups):
        # Straight copy of a preset the group can already pick — saving a
        # duplicate row would only clutter the pickers.
        return visibility
    if visibility == "public" and any((r.visibility or "public") == "public" for r in dups):
        visibility = "private"

    if row is None:
        row = EventTaskLibraryItem(
            name=name, source="group", group_id=ev.group_id, default_points=0,
        )
        s.add(row)
    row.type = task.type
    row.target = target
    row.target_value = task.target_value
    row.default_points = int(task.points or 0)
    row.config = config or None
    row.visibility = visibility
    row.active = True
    # Board-game tier rides onto the preset ("change it if it already
    # exists" — the designer/task-form difficulty is the source of truth).
    if getattr(task, "difficulty", None) is not None:
        row.difficulty = task.difficulty
    return visibility


@events_bp.post("/events/<int:event_id>/tasks")
async def add_task(event_id: int):
    user_id = current_user_id()
    body = await json_body()
    ttype = body.get("type")
    label = (body.get("label") or "").strip()
    if ttype not in EVENT_TASK_TYPES:
        abort_problem(422, "Invalid task type", f"type must be one of {list(EVENT_TASK_TYPES)}.")
    if not label:
        abort_problem(422, "Invalid label", "Task label is required.")
    visibility = clean_task_visibility(body)
    # Board-game tier (web44a): tags the task into a difficulty-tile's roll
    # pool. Optional and harmless on non-board events.
    difficulty = body.get("difficulty")
    if difficulty is not None and difficulty not in EVENT_TASK_DIFFICULTIES:
        abort_problem(
            422, "Invalid difficulty",
            f"difficulty must be one of {list(EVENT_TASK_DIFFICULTIES)} or null.",
        )

    # Bounded here, not at the ORM: points is INT, so an out-of-range payout
    # would reach MySQL as an unhandled 1264 and 500 (see MAX_TASK_POINTS).
    # Mirrors the same check on the task PATCH route.
    from web_api.routes.event_task_validation import MAX_TASK_POINTS

    points = body.get("points") or 0
    if not isinstance(points, int) or isinstance(points, bool) or not (0 <= points <= MAX_TASK_POINTS):
        abort_problem(
            422, "Invalid points",
            f"'points' must be an integer between 0 and {MAX_TASK_POINTS:,}.",
        )

    def _apply():
        from web_api.routes.event_task_validation import validate_task_payload

        with db_session() as s:
            ev = s.query(Event).filter(Event.id == event_id).first()
            if not ev:
                abort_problem(404, "Event not found", f"No event {event_id}.")
            _assert_event_admin(s, user_id, ev)
            _assert_event_not_past(ev)
            normalized = validate_task_payload(s, body)
            tab = clean_task_tab_or_422(ev, body.get("tab"))
            task = EventTask(
                tab=tab,
                event_id=event_id,
                type=ttype,
                label=label,
                points=points,
                requires_confirmation=bool(body.get("requires_confirmation")),
                visibility=visibility,
                difficulty=difficulty,
                **normalized,
            )
            s.add(task)
            task.visibility = save_task_to_library(s, ev, task, visibility)
            s.flush()  # populate task.id for the audit target
            s.add(AuditLog(
                actor_user_id=user_id,
                group_id=ev.group_id,
                event_id=event_id,
                action="event.task.create",
                target=f"web_event_tasks.{task.id}",
                after=json.dumps({
                    "type": task.type, "label": task.label,
                    "points": int(task.points or 0),
                    "target": task.target, "target_value": task.target_value,
                    "visibility": task.visibility,
                }),
            ))
            s.commit()
            return task.id, task.visibility

    task_id, effective_visibility = await asyncio.to_thread(_apply)
    _bump(event_id)
    # visibility echoes what was stored: a "public" save whose requirements
    # duplicate an existing public preset is demoted to "private".
    return jsonify({"id": task_id, "visibility": effective_visibility})


_MAX_BULK_LIBRARY_TASKS = 100


def parse_library_bulk_body(body: dict) -> tuple[list[int], list[tuple], str | None]:
    """Validate a bulk library-copy request → ``(item_ids, picks, type_filter)``.

    Pure (aborts on bad input, touches nothing else) so the selection rules —
    de-duplication, the combined cap, the tier vocabulary — are unit-testable
    without a session. ``picks`` are ``(difficulty|None, count)`` pairs."""
    raw_ids = body.get("library_item_ids") or []
    if not isinstance(raw_ids, list) or len(raw_ids) > _MAX_BULK_LIBRARY_TASKS:
        abort_problem(422, "Invalid selection",
                      f"'library_item_ids' must be a list of at most "
                      f"{_MAX_BULK_LIBRARY_TASKS} ids.")
    item_ids: list[int] = []
    for raw in raw_ids:
        if not isinstance(raw, int) or isinstance(raw, bool) or raw <= 0:
            abort_problem(422, "Invalid selection",
                          "'library_item_ids' must contain positive integers.")
        if raw not in item_ids:
            item_ids.append(raw)

    raw_picks = body.get("picks") or []
    if not isinstance(raw_picks, list) or len(raw_picks) > 16:
        abort_problem(422, "Invalid picks", "'picks' must be a list (max 16).")
    picks: list[tuple] = []
    total_requested = len(item_ids)
    for raw in raw_picks:
        if not isinstance(raw, dict):
            abort_problem(422, "Invalid picks", "Each pick must be an object.")
        difficulty = raw.get("difficulty")
        if difficulty is not None and difficulty not in EVENT_TASK_DIFFICULTIES:
            abort_problem(
                422, "Invalid difficulty",
                f"difficulty must be one of {list(EVENT_TASK_DIFFICULTIES)} or null.")
        count = raw.get("count")
        if (not isinstance(count, int) or isinstance(count, bool)
                or not (0 <= count <= _MAX_BULK_LIBRARY_TASKS)):
            abort_problem(422, "Invalid picks",
                          f"'count' must be an integer 0–{_MAX_BULK_LIBRARY_TASKS}.")
        if count:
            picks.append((difficulty, count))
            total_requested += count
    if not item_ids and not picks:
        abort_problem(422, "Nothing selected",
                      "Provide 'library_item_ids' and/or 'picks'.")
    if total_requested > _MAX_BULK_LIBRARY_TASKS:
        abort_problem(422, "Too many tasks",
                      f"At most {_MAX_BULK_LIBRARY_TASKS} tasks can be added at once.")

    type_filter = body.get("type")
    if type_filter is not None and type_filter not in EVENT_TASK_TYPES:
        abort_problem(422, "Invalid type",
                      f"type must be one of {list(EVENT_TASK_TYPES)}.")
    return item_ids, picks, type_filter


def library_pick_pool(rows, seen_ids, existing_labels, types=None) -> list:
    """The presets a random pick may draw from: not chosen already, not in the
    event yet (by label, as the copy step compares them) and, when ``types`` is
    given, only of those types. Filtering BEFORE the draw is what makes "10
    more easy tasks" add ten on an event that already has some."""
    return [
        r for r in rows
        if r.id not in seen_ids
        and (r.name or "").strip()[:255].lower() not in existing_labels
        and (types is None or r.type in types)
    ]


@events_bp.post("/events/<int:event_id>/tasks/from-library")
async def add_tasks_from_library(event_id: int):
    """Copy many library presets into the event in one request.

    Stocking a board-game event means filling four difficulty pools; doing it
    through the single-task POST is one request, one round-trip and one click
    *per task*, which is why boards were being built with a handful of tasks
    instead of a real pool. Two selection modes, either or both:

    - ``library_item_ids``: explicit picks (the multi-select).
    - ``picks``: ``[{"difficulty": "air", "count": 10}, …]`` — take N random
      presets of that tier from everything the caller may see. This is the
      "give me 10 easy tasks" button.

    Copies are this event's own PRIVATE tasks (identical semantics to the
    one-at-a-time picker), and presets already copied into this event are
    skipped so pressing the button twice tops the pool up instead of
    duplicating it. Returns the created tasks plus what was skipped.
    """
    user_id = current_user_id()
    body = await json_body()
    item_ids, picks, type_filter = parse_library_bulk_body(body)

    def _apply():
        import random

        from web_api.routes.event_admin import _admin_group_ids
        from web_api.routes.event_task_validation import validate_task_payload

        with db_session() as s:
            ev = s.query(Event).filter(Event.id == event_id).first()
            if not ev:
                abort_problem(404, "Event not found", f"No event {event_id}.")
            _assert_event_admin(s, user_id, ev)
            _assert_event_not_past(ev)

            # Same visibility scoping as the picker's read side: public rows
            # plus the private saves of groups this user administers.
            user = load_user(s, user_id)
            visible = s.query(EventTaskLibraryItem).filter(
                EventTaskLibraryItem.active.is_(True))
            if not is_superadmin(user):
                from sqlalchemy import or_ as sa_or

                admin_gids = _admin_group_ids(s, user_id, manageable_guild_ids(user_id))
                clauses = [EventTaskLibraryItem.visibility == "public"]
                if admin_gids:
                    clauses.append(EventTaskLibraryItem.group_id.in_(sorted(admin_gids)))
                visible = visible.filter(sa_or(*clauses))
            if type_filter:
                visible = visible.filter(EventTaskLibraryItem.type == type_filter)

            # Presets already in this event: skip rather than duplicate, so the
            # button tops the pool up on a second press.
            existing = {
                label.strip().lower()
                for (label,) in s.query(EventTask.label)
                .filter(EventTask.event_id == event_id).all()
                if label
            }

            chosen: list = []
            seen_ids: set[int] = set()
            if item_ids:
                for row in visible.filter(EventTaskLibraryItem.id.in_(item_ids)).all():
                    if row.id not in seen_ids:
                        seen_ids.add(row.id)
                        chosen.append(row)

            # A dice-board tile only ever draws auto-tracked types, so a random
            # pick for one must not hand back a custom or pet task. Asking for
            # a type by name still gets it.
            drawable = None
            if ev.kind == "board_game" and not type_filter:
                from services.boardgame_engine import _ROLLABLE_TYPES

                drawable = _ROLLABLE_TYPES

            for difficulty, count in picks:
                tier = visible.filter(
                    EventTaskLibraryItem.difficulty == difficulty
                    if difficulty is not None
                    else EventTaskLibraryItem.difficulty.is_(None)
                ).all()
                pool = library_pick_pool(tier, seen_ids, existing, drawable)
                random.shuffle(pool)
                for row in pool[:count]:
                    seen_ids.add(row.id)
                    chosen.append(row)

            created: list[dict] = []
            skipped: list[str] = []
            for row in chosen:
                label = (row.name or "").strip()[:255]
                if not label or label.lower() in existing:
                    skipped.append(label or f"#{row.id}")
                    continue
                payload = {
                    "type": row.type,
                    "target": row.target,
                    "target_value": row.target_value,
                    "config": row.config,
                }
                try:
                    normalized = validate_task_payload(s, payload)
                except Exception:
                    # A preset that no longer validates (a renamed NPC, a
                    # retired item) must not sink the whole batch.
                    skipped.append(label)
                    continue
                task = EventTask(
                    event_id=event_id,
                    type=row.type,
                    label=label,
                    points=int(row.default_points or 0),
                    requires_confirmation=False,
                    # Library copies are the event's own private tasks — never
                    # write back to the shared preset other clans pick from.
                    visibility="private",
                    difficulty=row.difficulty,
                    **normalized,
                )
                s.add(task)
                s.flush()
                existing.add(label.lower())
                created.append({
                    "id": task.id,
                    "type": task.type,
                    "label": task.label,
                    "target": task.target or None,
                    "target_value": task.target_value,
                    "points": int(task.points or 0),
                    "requires_confirmation": False,
                    "visibility": "private",
                    "difficulty": task.difficulty,
                    "config": task.config or None,
                })
            if created:
                s.add(AuditLog(
                    actor_user_id=user_id,
                    group_id=ev.group_id,
                    event_id=event_id,
                    action="event.task.bulk_create",
                    target=f"web_events.{event_id}",
                    after=json.dumps({
                        "created": len(created),
                        "skipped": len(skipped),
                        "task_ids": [t["id"] for t in created],
                    }),
                ))
            s.commit()
            _attach_task_tiles(s, created)
            return {"created": created, "skipped": skipped}

    result = await asyncio.to_thread(_apply)
    if result["created"]:
        _bump(event_id)
    return jsonify(result)


@events_bp.get("/events/meta/types")
async def list_event_kinds():
    """Event kinds for the create form (session required).

    Every registry row is returned (so the UI can show 'staff testing'
    states), each annotated with ``creatable`` resolved for the current user
    and the ``group_id`` query param (omit/empty for a global event, where
    only superadmins create anyway)."""
    user_id = current_user_id()
    raw_gid = (request.args.get("group_id") or "").strip()
    group_id = int(raw_gid) if raw_gid.isdigit() else None

    def _read():
        from services.event_types import creatable_kinds

        with db_session() as s:
            user = load_user(s, user_id)
            return creatable_kinds(
                s, is_superadmin=is_superadmin(user), group_id=group_id
            )

    return private_no_store(jsonify(await asyncio.to_thread(_read)))


@events_bp.get("/events/meta/ai-quota")
async def ai_task_quota_status():
    """Remaining AI task generations for the caller in ``group_id``.

    Read-only; safe to poll. Backs the "try describing a task instead" panel
    in the task builder so it can show the allowance (and hide itself for
    tiers where the feature is off) before anyone spends one."""
    user_id = current_user_id()
    raw_gid = (request.args.get("group_id") or "").strip()
    group_id = int(raw_gid) if raw_gid.isdigit() else None

    def _read():
        from db.ai_task_quota import status as quota_status

        with db_session() as s:
            user = load_user(s, user_id)
            if group_id is not None:
                _assert_event_admin(s, user_id, group_id)
            elif not is_superadmin(user):
                abort_problem(403, "Forbidden", "Global events are managed by site staff.")
            return quota_status(s, group_id, user_id, is_superadmin=is_superadmin(user))

    return private_no_store(jsonify(await asyncio.to_thread(_read)))


@events_bp.post("/events/meta/ai-quota/consume")
async def ai_task_quota_consume():
    """Charge one AI task generation against the group's daily allowance.

    Separate from generation itself, which runs in the Next.js BFF (it owns
    the Claude CLI session). The BFF charges here first and calls
    ``/events/meta/ai-quota/refund`` if the generation then fails, so a failed
    attempt doesn't cost the group a unit."""
    user_id = current_user_id()
    body = await json_body(required=False) or {}
    raw_gid = body.get("group_id")
    group_id = int(raw_gid) if isinstance(raw_gid, int) or str(raw_gid or "").isdigit() else None

    def _charge():
        from db.ai_task_quota import QuotaExceeded, consume

        with db_session() as s:
            user = load_user(s, user_id)
            if group_id is not None:
                _assert_event_admin(s, user_id, group_id)
            elif not is_superadmin(user):
                abort_problem(403, "Forbidden", "Global events are managed by site staff.")
            try:
                return consume(s, group_id, user_id, is_superadmin=is_superadmin(user))
            except QuotaExceeded as exc:
                abort_problem(
                    429, "Daily limit reached", exc.detail, extra={"code": exc.code}
                )

    return private_no_store(jsonify(await asyncio.to_thread(_charge)))


@events_bp.post("/events/meta/ai-quota/refund")
async def ai_task_quota_refund():
    """Hand back a charge whose generation failed. Best-effort, always 200."""
    user_id = current_user_id()
    body = await json_body(required=False) or {}
    raw_gid = body.get("group_id")
    group_id = int(raw_gid) if isinstance(raw_gid, int) or str(raw_gid or "").isdigit() else None

    def _refund():
        from db.ai_task_quota import refund

        refund(group_id, user_id)
        return {"ok": True}

    return private_no_store(jsonify(await asyncio.to_thread(_refund)))


# A name only counts as "receivable" once this many drop-rollup rows exist
# across its item ids — a single misreported drop (e.g. the one historical
# charged "Scythe of vitur" row) must not resurrect an untrackable variant.
RECEIVABLE_MIN_ROWS = 3
_SEARCH_CANDIDATE_NAMES = 40
_ITEM_SEARCH_LIMIT = 25


def _match_tier(name: str, q: str) -> int:
    """How well ``name`` matches the typed query: exact, prefix, word-start,
    anywhere. Ranks "Tumeken's g" style queries by relevance instead of
    leaving it to name length alone."""
    n, q = name.lower(), q.lower()
    if n == q:
        return 0
    if n.startswith(q):
        return 1
    if re.search(r"(?:^|[\s(\-'])" + re.escape(q), n):
        return 2
    return 3


def _rank_item_matches(q: str, candidates, receivable, limit: int = _ITEM_SEARCH_LIMIT) -> list:
    """Order item-search candidates for the picker.

    ``candidates`` is ``[(name, min_id, ids)]``; ``receivable(name, ids)``
    says whether the name has ever dropped. Receivable names lead each match
    tier, but a never-dropped name is still listed (``tracked: false``) rather
    than hidden — hiding them made pets vanish from "Tumeken's" (pets never
    land in the item rollup) and only reappear once nothing tracked matched."""
    ranked = []
    for name, min_id, ids in candidates:
        tracked = bool(receivable(name, ids))
        ranked.append(((_match_tier(name, q), not tracked, len(name), name),
                       {"id": min_id, "name": name, "tracked": tracked}))
    ranked.sort(key=lambda r: r[0])
    return [entry for _, entry in ranked[:limit]]


@events_bp.get("/events/meta/items")
async def search_items():
    """Item-name autocomplete for the task form (session required).

    Tasks match drops by exact item name, so catalog-only variants (charged
    weapons, ornamented kits, …) create tasks no drop can ever complete.
    Each result therefore carries ``tracked``: true when the name has been
    seen in the drop history (``player_item_hourly_totals``) or is a pet
    (pets are recorded on their own path, never in the item rollup). Tracked
    names rank first within each relevance tier; the rest follow flagged
    ``tracked: false`` so the picker can warn the configurator."""
    current_user_id()
    q = (request.args.get("q") or "").strip()
    if len(q) < 2:
        return jsonify([])

    def _search():
        from db import ItemList, PlayerItemHourlyTotals
        from utils.osrs_pets import PET_DISPLAY_BY_NORM, _norm

        with db_session() as s:
            # Stack/noted variants share a name — collapse to one row per name,
            # keeping every id so the receivable probe covers all variants.
            # Prefix matches first so a long query's best hits aren't cut by
            # the candidate cap in favour of shorter mid-word matches.
            prefix_first = case((ItemList.item_name.ilike(f"{q}%"), 0), else_=1)
            candidates = (
                s.query(ItemList.item_name,
                        func.min(ItemList.item_id),
                        func.group_concat(ItemList.item_id))
                .filter(ItemList.item_name.ilike(f"%{q}%"), ItemList.noted.is_(False))
                .group_by(ItemList.item_name)
                .order_by(prefix_first, func.length(ItemList.item_name), ItemList.item_name)
                .limit(_SEARCH_CANDIDATE_NAMES)
                .all()
            )

            def receivable(name, ids):
                if _norm(name) in PET_DISPLAY_BY_NORM:
                    return True
                # Indexed probe, LIMIT'd so common items never scan rollups.
                seen = (
                    s.query(PlayerItemHourlyTotals.item_id)
                    .filter(PlayerItemHourlyTotals.item_id.in_(ids))
                    .limit(RECEIVABLE_MIN_ROWS)
                    .all()
                )
                return len(seen) >= RECEIVABLE_MIN_ROWS

            # Items sharing an in-game name with a different item (the Moon
            # key's halves) are offered under their own event name, and the
            # shared name then stands for the other item only.
            from utils.event_item_names import EVENT_ITEM_NAMES, split_search_candidates

            catalog_names = dict(
                s.query(ItemList.item_id, ItemList.item_name)
                .filter(ItemList.item_id.in_(list(EVENT_ITEM_NAMES))).all())
            return _rank_item_matches(
                q,
                split_search_candidates(
                    [(name, min_id, [int(x) for x in str(ids_csv or min_id).split(",")])
                     for name, min_id, ids_csv in candidates],
                    q, catalog_names),
                receivable,
            )

    return jsonify(await asyncio.to_thread(_search))


@events_bp.get("/events/meta/pets")
async def search_pets():
    """Pet-name autocomplete for the task form (session required).

    Names come from the pet taxonomy (``utils/osrs_pets``) so anything offered
    is guaranteed to validate as a pet; ids come from the item DB (every pet
    has a same-named inventory item) purely for the itemdb icons."""
    current_user_id()
    q = (request.args.get("q") or "").strip().lower()
    if len(q) < 2:
        return jsonify([])

    def _search():
        from utils.osrs_pets import PET_DISPLAY_BY_NORM
        from db import ItemList

        names = sorted(
            {n for n in PET_DISPLAY_BY_NORM.values() if q in n.lower()},
            key=lambda n: (len(n), n),
        )[:15]
        if not names:
            return []
        with db_session() as s:
            rows = (
                s.query(func.min(ItemList.item_id), ItemList.item_name)
                .filter(ItemList.item_name.in_(names), ItemList.noted.is_(False))
                .group_by(ItemList.item_name)
                .all()
            )
        id_by_name = {n: int(i) for i, n in rows}
        # Every current pet resolves to an item row; skip any future outlier
        # rather than break the picker's id contract.
        return [{"id": id_by_name[n], "name": n} for n in names if n in id_by_name]

    return jsonify(await asyncio.to_thread(_search))


@events_bp.get("/events/meta/pet-categories")
async def pet_category_catalog():
    """Full pet taxonomy for the task builder (session required).

    Every category with its member pets, so the form can seed a customizable
    pet list from a category preset (and preview what a category covers).
    Names come from ``utils/osrs_pets``; ids from the item DB purely for the
    itemdb icons (``id`` is null for a pet with no same-named item row —
    unlike the autocomplete, a preset must never silently drop a pet)."""
    current_user_id()

    def _catalog():
        from utils.osrs_pets import PET_DISPLAY_BY_NORM, pet_categories, pets_in_category
        from db import ItemList

        names_by_cat = {
            cat: sorted(PET_DISPLAY_BY_NORM[n] for n in pets_in_category(cat))
            for cat in pet_categories()
        }
        all_names = sorted({n for names in names_by_cat.values() for n in names})
        with db_session() as s:
            rows = (
                s.query(func.min(ItemList.item_id), ItemList.item_name)
                .filter(ItemList.item_name.in_(all_names), ItemList.noted.is_(False))
                .group_by(ItemList.item_name)
                .all()
            )
        id_by_name = {n: int(i) for i, n in rows}
        return [
            {"key": cat, "pets": [{"id": id_by_name.get(n), "name": n} for n in names]}
            for cat, names in names_by_cat.items()
        ]

    return jsonify(await asyncio.to_thread(_catalog))


@events_bp.get("/events/meta/ca-monsters")
async def ca_monster_catalog():
    """Every combat achievement by name, plus which bosses/activities have them
    and how many per tier (session required) — the ``ca_target`` task builder's
    two pickers.

    The counts are the point: an admin choosing "Zulrah, Master tier" needs to
    see that it is two tasks, not twenty, BEFORE saving. Read from the same
    registry the write validator resolves against, so the picker can never
    offer a combination the save would reject.
    """
    current_user_id()

    def _catalog():
        from utils.ca_tasks import CA_TIERS, catalog_records

        with db_session() as s:
            records = catalog_records(s)
        by_monster: dict = {}
        for rec in records:
            monster = str(rec.get("monster") or "").strip()
            if not monster:
                continue
            entry = by_monster.setdefault(monster, {"name": monster, "total": 0,
                                                    "tiers": {}})
            entry["total"] += 1
            tier = str(rec.get("tier") or "").strip()
            if tier:
                entry["tiers"][tier] = entry["tiers"].get(tier, 0) + 1
        return {
            "tiers": list(CA_TIERS),
            "monsters": sorted(by_monster.values(), key=lambda m: m["name"]),
            "tasks": sorted(
                ({"name": str(rec["name"]),
                  "tier": str(rec.get("tier") or ""),
                  "monster": str(rec.get("monster") or ""),
                  "description": str(rec.get("description") or "")}
                 for rec in records),
                key=lambda t: t["name"].lower()),
        }

    return jsonify(await asyncio.to_thread(_catalog))


@events_bp.get("/events/meta/slayer-masters")
async def slayer_master_catalog():
    """The slayer masters a ``slayer_target`` task can name, and the
    assignment names it can pin (session required) — the task builder's
    picker.

    Static reference data (utils/slayer_masters.py), served rather than
    duplicated in the front-end so the master ids the form writes are the ids
    the matcher reads. ``default_excluded`` is what a task gets when the
    builder leaves the masters alone: the streak-reset masters.
    """
    current_user_id()
    from utils.slayer_masters import (DEFAULT_EXCLUDED_MASTER_IDS,
                                      SLAYER_TASK_NAMES, catalog_records)

    return jsonify({
        "masters": catalog_records(),
        "default_excluded": sorted(DEFAULT_EXCLUDED_MASTER_IDS),
        "tasks": list(SLAYER_TASK_NAMES),
    })


@events_bp.get("/events/meta/resolve")
async def resolve_meta_names():
    """Resolve exact item/NPC names to their game ids (session required).

    Batch lookup for the task form's selection chips: tasks store names only,
    so editing an existing task needs a name -> id pass to render the
    itemdb/npcdb icons. ``names`` is |-separated (names never contain pipes);
    unknown names are simply absent from the response."""
    current_user_id()
    kind = (request.args.get("kind") or "item").strip()
    if kind not in ("item", "npc"):
        abort_problem(422, "Invalid kind", "kind must be 'item' or 'npc'.")
    names = [n.strip() for n in (request.args.get("names") or "").split("|") if n.strip()]
    if not names:
        return jsonify([])
    names = names[:250]

    def _resolve():
        from db import ItemList, NpcList

        with db_session() as s:
            if kind == "item":
                rows = (
                    s.query(func.min(ItemList.item_id), ItemList.item_name)
                    .filter(ItemList.item_name.in_(names), ItemList.noted.is_(False))
                    .group_by(ItemList.item_name)
                    .all()
                )
            else:
                rows = (
                    s.query(func.min(NpcList.npc_id), NpcList.npc_name)
                    .filter(NpcList.npc_name.in_(names))
                    .group_by(NpcList.npc_name)
                    .all()
                )
            return [{"id": i, "name": n} for i, n in rows]

    return jsonify(await asyncio.to_thread(_resolve))


@events_bp.get("/events/meta/npcs")
async def search_npcs():
    """NPC-name autocomplete for the task form (session required)."""
    current_user_id()
    q = (request.args.get("q") or "").strip()
    if len(q) < 2:
        return jsonify([])

    def _search():
        from db import NpcList, PlayerNpcHourlyTotals
        from web_api.routes.items import IMG_BASE
        from web_api.routes.npc_source_aliases import alias_search_entries

        with db_session() as s:
            # Multi-form bosses repeat a name (one row per form) — dedupe.
            rows = (
                s.query(func.min(NpcList.npc_id), NpcList.npc_name)
                .filter(NpcList.npc_name.ilike(f"%{q}%"))
                .group_by(NpcList.npc_name)
                .order_by(case((NpcList.npc_name.ilike(f"{q}%"), 0), else_=1),
                          func.length(NpcList.npc_name), NpcList.npc_name)
                .limit(15)
                .all()
            )
            # A name is `tracked` if ANY of its form ids has drop history —
            # mirrors the flag on /events/meta/item-sources so a monster added
            # via search renders (and warns) the same. One indexed probe over
            # the ≤15 result names (idx_npc_date_hour). Checking every form id,
            # not just the min we return, avoids flagging a boss "never seen"
            # when its tracked drops land on a different form's id.
            names = [n for _, n in rows]
            tracked_names = set()
            if names:
                tracked_names = {
                    n
                    for (n,) in s.query(NpcList.npc_name)
                    .join(
                        PlayerNpcHourlyTotals,
                        PlayerNpcHourlyTotals.npc_id == NpcList.npc_id,
                    )
                    .filter(NpcList.npc_name.in_(names))
                    .distinct()
                    .all()
                }
        # Source aliases ("Wintertodt" for its reward containers) lead the
        # list — task validators expand them back to the real recorded names.
        # ``wom_metric``: the NPC's WOM hiscores boss slug (None = plugin-only
        # tracking) — the botw picker badges non-rankable bosses with it.
        from utils.wiseoldman import wom_boss_metric
        from web_api.routes.npc_source_aliases import (
            expand_source_names, npc_hint, records_nothing)

        entries = alias_search_entries(q)
        for alias in entries:
            alias["wom_metric"] = wom_boss_metric(expand_source_names(alias["name"])[0])
        for i, n in rows:
            if records_nothing(n):
                continue
            entry = {
                "id": i,
                "name": n,
                "icon_url": f"{IMG_BASE}/npcdb/{i}.png",
                "tracked": n in tracked_names,
                "wom_metric": wom_boss_metric(n),
            }
            # What this NPC counts for, where that isn't obvious (Doom).
            hint = npc_hint(n)
            if hint:
                entry["hint"] = hint
            entries.append(entry)
        return entries[:15]

    return jsonify(await asyncio.to_thread(_search))


#: Fewer recorded kill times than this and a time bonus can't be relied on.
_MIN_KILL_TIMES = 10


@events_bp.get("/events/meta/boss-bonuses")
async def boss_bonuses():
    """What fits a race on these bosses (``npcs``, |-separated; session
    required): which of them send kill times, the game's own times for them,
    whether only one player can fight them, and suggested drops and pets with
    points (suggestion #312)."""
    current_user_id()
    names = [n.strip() for n in (request.args.get("npcs") or "").split("|") if n.strip()][:10]
    if not names:
        return jsonify({"timed": [], "times": [], "solo_only": False, "items": [], "pets": []})

    def _load():
        from db import NpcList
        from services.task_generator import item_rates
        from sqlalchemy import text as sql
        from utils.boss_facts import kill_times, solo_only, suggested_points
        from utils.ca_tasks import catalog_records
        from web_api.routes.npc_source_aliases import expand_source_names
        from web_api.task_generator_catalog import load_bosses

        with db_session() as s:
            real = list(dict.fromkeys(r for n in names for r in expand_source_names(n)))
            timed = []
            for name in real:
                ids = [i for (i,) in s.query(NpcList.npc_id)
                       .filter(NpcList.npc_name == name).limit(20).all()]
                n = sum(1 for i in ids for _ in s.execute(
                    sql("SELECT 1 FROM personal_best WHERE npc_id = :i LIMIT :n"),
                    {"i": i, "n": _MIN_KILL_TIMES}))
                if n >= _MIN_KILL_TIMES:
                    timed.append(name)
            times = kill_times(catalog_records(s), timed) if timed else []
            wanted = {n.lower() for n in real}
            items, pets = {}, {}
            for enc in load_bosses(s):
                if not wanted & {n.lower() for n in enc["kc_npcs"]}:
                    continue
                rates = item_rates(enc)
                for u in enc["uniques"]:
                    points = suggested_points(rates.get(u["name"].lower()))
                    # Two raced bosses with the same drop: the commoner one.
                    items[u["name"]] = min(points, items.get(u["name"], points))
                if enc["pet"]:
                    pets[enc["pet"]] = suggested_points(enc["pet_rate"])
            return {
                "timed": timed, "times": times, "solo_only": solo_only(real),
                "items": [{"name": n, "points": p} for n, p in items.items()],
                "pets": [{"name": n, "points": p} for n, p in pets.items()],
            }

    return jsonify(await asyncio.to_thread(_load))


_NPC_DROPS_LIMIT = 200
_PLACEHOLDER_ITEM = re.compile(r"^Item \d+$")


def _drop_rate_field(item_name: str, npc_name: str, npc_id: int) -> dict:
    """``{"rate": "1 in 256"}``, or ``{}`` when there is no clear rate."""
    from utils.drop_rarity import rarity_text

    text_ = rarity_text(item_name, npc_name, npc_id)
    return {"rate": text_.split(" (", 1)[0]} if text_ else {}


@events_bp.get("/events/meta/npc-drops")
async def npc_drop_items():
    """Item names on one NPC's drop table (session required).

    Backs the task form's "import a boss's drops" helper: pick a boss, get its
    droppable items to bulk-add to an item list. Sources mirror the public
    drop-table page — the wiki table, then the boss family's table, then items
    actually observed dropping (the last-drops registry, which covers activity
    sources with no wiki rows at all, e.g. Wintertodt's reward containers).
    Each entry carries ``tracked`` (same semantics as /events/meta/items) so
    the picker can warn on items never seen in the drop history."""
    current_user_id()
    raw = (request.args.get("npc_id") or "").strip()
    if not raw.isdigit():
        abort_problem(422, "Invalid npc_id", "npc_id must be an integer.")
    npc_id = int(raw)

    def _load():
        # Lazy imports keep events.py's conftest ``services``-stub isolation
        # and reuse the npc page's table readers (wiki + family + observed).
        from db import ItemList, NpcList, PlayerItemHourlyTotals
        from web_api.routes.npcs import (
            _family_table_rows,
            _observed_table_rows,
            _wiki_table_rows,
        )

        with db_session() as s:
            npc = s.query(NpcList).filter(NpcList.npc_id == npc_id).first()
            if not npc:
                abort_problem(404, "Unknown NPC", f"No NPC with id {npc_id}.")
            rows = _wiki_table_rows(s, npc_id)
            if not rows:
                rows = _family_table_rows(s, npc_id, npc.npc_name)
            if not rows:
                rows, _last, _status, _build = _observed_table_rows(
                    s, npc_id, npc.npc_name
                )
            picked, seen = [], set()
            # Unnoted rows first so the per-name dedupe keeps the id whose
            # itemdb icon players recognise.
            for item_id, item_name, _qty, noted, _rarity, _rolls in sorted(
                rows, key=lambda r: bool(r[3])
            ):
                name = str(item_name or "").strip()
                key = name.lower()
                if not name or key in seen or _PLACEHOLDER_ITEM.match(name):
                    continue
                seen.add(key)
                picked.append((int(item_id), name))
                if len(picked) >= _NPC_DROPS_LIMIT:
                    break

            # One name -> every variant id, in a single pass. A drop lands on
            # whichever id the client sent, so probing only the id printed on
            # the wiki row called real items untracked: ToB's table lists Vial
            # of blood as 22405 (no rollup rows) while receipts sit on 22446.
            # /events/meta/items already probes the whole variant set, so
            # without this the same item was tracked in one picker and flagged
            # "never seen in tracked drops" in the other.
            variant_ids: dict[str, list[int]] = {}
            for iid, iname in (
                s.query(ItemList.item_id, ItemList.item_name)
                .filter(ItemList.item_name.in_([n for _, n in picked]))
                .all()
            ):
                variant_ids.setdefault(iname, []).append(int(iid))

            out = []
            for item_id, name in picked:
                # Indexed LIMIT'd probe, mirroring /events/meta/items: tasks
                # match by name, so flag names never seen in the drop history.
                observed = (
                    s.query(PlayerItemHourlyTotals.item_id)
                    .filter(
                        PlayerItemHourlyTotals.item_id.in_(
                            variant_ids.get(name) or [item_id]
                        )
                    )
                    .limit(RECEIVABLE_MIN_ROWS)
                    .all()
                )
                out.append({
                    "id": item_id,
                    "name": name,
                    "tracked": len(observed) >= RECEIVABLE_MIN_ROWS,
                    # "1 in 256", or absent when the drop table gives no clear
                    # rate (utils.drop_rarity fails open).
                    **_drop_rate_field(name, npc.npc_name, npc_id),
                })
            return out

    return jsonify(await asyncio.to_thread(_load))


@events_bp.get("/events/meta/item-sources")
async def item_sources():
    """NPC drop sources for one or more items (session required).

    Backs the task-form "restrict to specific NPC sources" picker: an item
    task can optionally require the item to drop from a chosen NPC. Sources
    come from the OSRS Wiki drop table we ingest (``xenforo.dt_npc_loot``, the
    same data the public item pages show), each flagged ``tracked`` so the
    picker can warn on NPCs we've never observed dropping. ``items`` is
    |-separated exact item names (names never contain pipes); unknown names are
    absent from the response."""
    current_user_id()
    names = [n.strip() for n in (request.args.get("items") or "").split("|") if n.strip()]
    if not names:
        return jsonify([])
    names = names[:50]

    def _load():
        # Lazy import keeps events.py's conftest ``services``-stub isolation and
        # reuses items.py's 1h in-process per-item cache for the source query.
        from web_api.routes.items import _sources
        from db import ItemList

        with db_session() as s:
            rows = (
                s.query(ItemList.item_id, ItemList.item_name, ItemList.noted)
                .filter(ItemList.item_name.in_(names))
                .all()
            )
        # Keep EVERY id a name maps to. Collapsing to one (this used to take
        # MIN(item_id) over the unnoted rows) asked the wiki/drop tables about
        # a variant id that holds no rows, so the picker offered a fraction of
        # the real sources — "Vial of blood" showed only ToB Hard Mode because
        # every receipt is recorded on 22446 while MIN picked 22405. `item_id`
        # stays the primary unnoted id (the response's identity field).
        ids_by_name: dict[str, list[int]] = {}
        primary: dict[str, int] = {}
        for iid, name, noted in rows:
            ids_by_name.setdefault(name, []).append(int(iid))
            if not noted:
                primary[name] = min(primary.get(name, int(iid)), int(iid))
        # _sources opens its own db_session, so call it after the resolve
        # session above has closed rather than nesting.
        return [
            {"item_name": n, "item_id": primary.get(n, min(ids)), **_sources(ids)}
            for n, ids in ids_by_name.items()
        ]

    return jsonify(await asyncio.to_thread(_load))


@events_bp.delete("/events/<int:event_id>/tasks/<int:task_id>")
async def delete_task(event_id: int, task_id: int):
    """Delete a task and everything that references it.

    ``web_event_bingo_cells.task_id``, ``web_event_completions.task_id`` and
    ``web_event_progress.task_id`` all FK this row with no cascade, so a bare
    delete trips an IntegrityError the moment the task is bound to a board —
    which is exactly what template instantiation produces (this used to make
    tasks on template-created events undeletable). Bound cells survive as
    labeled, unbound cells (rebindable in the designer, same as a skipped
    template task); the task's ledger/progress rows are removed and any points
    it granted are taken back from team scores.

    ``?retro=keep_scores`` (web68a, active events): the change-maker chose to
    let teams KEEP the points this task already granted — the score
    subtraction is skipped while every task-keyed child row is still removed
    (the FKs demand it, so the per-player breakdown for this task is gone
    either way). Default (``revoke``) is the full unwind."""
    user_id = current_user_id()
    retro = request.args.get("retro") or "revoke"
    if retro not in ("revoke", "keep_scores"):
        abort_problem(422, "Invalid retro",
                      "'retro' must be 'revoke' or 'keep_scores'.")

    def _apply():
        with db_session() as s:
            ev = s.query(Event).filter(Event.id == event_id).first()
            if not ev:
                abort_problem(404, "Event not found", f"No event {event_id}.")
            _assert_event_admin(s, user_id, ev)
            _assert_event_not_past(ev)
            task = (
                s.query(EventTask)
                .filter(EventTask.id == task_id, EventTask.event_id == event_id)
                .first()
            )
            if not task:
                return
            if task.type == "competition":
                # SOTW/BOTW race task: managed with the event itself — it only
                # goes away by switching the event's kind (draft) or deleting
                # the event.
                abort_problem(422, "Managed task",
                              "The competition race task is managed by the "
                              "event — it can't be deleted on its own.")
            task_label = task.label

            # Take back points the task granted: a completed (task, team)
            # rollup awarded task.points, and applied bonus rows written
            # against this task's id store their granted points in quantity.
            # keep_scores: record the would-be deltas for the audit row but
            # leave every team score standing.
            deltas: dict[int, int] = {}
            points = int(task.points or 0)
            from utils import task_repeat

            ev_kind = getattr(ev, "kind", None) or "standard"
            if points and task_repeat.is_repeatable(
                    task_repeat.repeat_cap(task.type, task.config, event_kind=ev_kind)):
                # A repeatable task paid once per lap and may have paid laps
                # without being "completed" (its cap not reached yet).
                for p in (
                    s.query(EventProgress)
                    .filter(EventProgress.task_id == task_id)
                    .all()
                ):
                    laps = task_repeat.rollup_completions(
                        task.type, task.target_value, task.config, ev_kind,
                        p.progress, bool(p.completed))
                    if laps:
                        deltas[p.team_id] = deltas.get(p.team_id, 0) + points * laps
            elif points:
                for p in (
                    s.query(EventProgress)
                    .filter(EventProgress.task_id == task_id,
                            EventProgress.completed.is_(True))
                    .all()
                ):
                    deltas[p.team_id] = deltas.get(p.team_id, 0) + points
            for c in (
                s.query(EventCompletion)
                .filter(EventCompletion.task_id == task_id,
                        EventCompletion.source_type == "bonus",
                        EventCompletion.status.in_(_APPLIED_STATUSES))
                .all()
            ):
                if c.team_id is not None:
                    deltas[c.team_id] = deltas.get(c.team_id, 0) + max(int(c.quantity or 0), 0)
            # What lightning rounds paid on this task goes with it, and so does
            # the task's place in their scope. A round only about this task has
            # nothing left to be about.
            from services.event_lightning import drop_task

            for team_id_, paid in drop_task(s, event_id, task_id).items():
                deltas[team_id_] = deltas.get(team_id_, 0) + paid
            if retro != "keep_scores":
                for team_id_, delta in deltas.items():
                    team = s.query(EventTeam).filter(EventTeam.id == team_id_).first()
                    if team is not None:
                        team.score = max(round(float(team.score or 0) - delta, 2), 0)

            # Unbind the task's bingo cells — the labeled cell stays on the
            # board (rebindable), but its completions go with the binding.
            cell_ids = [
                cid for (cid,) in s.query(EventBingoCell.id)
                .filter(EventBingoCell.task_id == task_id)
                .all()
            ]
            if cell_ids:
                (s.query(EventBingoCompletion)
                 .filter(EventBingoCompletion.cell_id.in_(cell_ids))
                 .delete(synchronize_session=False))
                (s.query(EventBingoCell)
                 .filter(EventBingoCell.id.in_(cell_ids))
                 .update({EventBingoCell.task_id: None}, synchronize_session=False))

            (s.query(EventCompletion)
             .filter(EventCompletion.task_id == task_id)
             .delete(synchronize_session=False))
            (s.query(EventProgress)
             .filter(EventProgress.task_id == task_id)
             .delete(synchronize_session=False))

            # P0-5: task-keyed children the original cascade predates.
            # EventPlayerPoints.task_id is NOT NULL (would 500); board tile /
            # position pointers are nullable — unbind them so a pinned tile
            # falls back to a rest tile and a team's current-task pointer clears
            # (the engine reassigns on the next roll).
            from db import EventBoardPosition, EventBoardTile

            (s.query(EventPlayerPoints)
             .filter(EventPlayerPoints.task_id == task_id)
             .delete(synchronize_session=False))
            (s.query(EventBoardTile)
             .filter(EventBoardTile.task_id == task_id)
             .update({EventBoardTile.task_id: None}, synchronize_session=False))
            (s.query(EventBoardPosition)
             .filter(EventBoardPosition.current_task_id == task_id)
             .update({EventBoardPosition.current_task_id: None},
                     synchronize_session=False))
            s.delete(task)
            if retro != "keep_scores" and bool(ev.has_bingo):
                # Deleting this task's cell bindings can break lines that
                # OTHER tasks' bonuses were standing on — re-derive every
                # team's bonus set from the post-delete board (web68a; this
                # also fixes the pre-existing stale-line-bonus gap). Skipped
                # for keep_scores, which keeps granted points by definition.
                s.flush()
                from services.event_engine import reconcile_bingo_bonuses

                reconcile_bingo_bonuses(s, ev)
            s.add(AuditLog(
                actor_user_id=user_id,
                group_id=ev.group_id,
                event_id=ev.id,
                action="event.task.delete",
                target=f"web_events.{event_id}.task.{task_id}",
                before=f"label:{task_label}",
                after=json.dumps({"retro": retro, "score_deltas": deltas}),
            ))
            s.commit()

    await asyncio.to_thread(_apply)
    _bump(event_id)
    return jsonify({"ok": True})


@events_bp.post("/events/<int:event_id>/teams")
async def add_team(event_id: int):
    user_id = current_user_id()
    body = await json_body()
    name = (body.get("name") or "").strip()
    if not (1 <= len(name) <= 80):
        abort_problem(422, "Invalid name", "Team name must be 1–80 characters.")

    def _apply():
        with db_session() as s:
            ev = s.query(Event).filter(Event.id == event_id).first()
            if not ev:
                abort_problem(404, "Event not found", f"No event {event_id}.")
            _assert_event_admin(s, user_id, ev)
            _assert_event_not_past(ev)
            if getattr(ev, "formation_mode", None) == "solo":
                abort_problem(409, "Free-for-all", "Add individual players through sign-ups.")
            if (getattr(ev, "kind", None) or "standard") in COMPETITION_EVENT_KINDS:
                from services.competition_setup import event_race_format

                if event_race_format(s, ev.id) != "teams":
                    # An individual race scores ONE roster; a second team
                    # would score out of sight of every standings surface.
                    abort_problem(
                        409, "Individual race",
                        "This Skill/Boss of the Week is an individual race — "
                        "switch it to a team race in its Competition "
                        "settings to add teams.",
                        extra={"code": "competition_individual"})
            # clan_vs_clan: every team belongs to an accepted participant clan.
            # Standard/global teams stay unbound (group_id NULL).
            team_group_id = None
            if (getattr(ev, "mode", None) or "standard") == "clan_vs_clan":
                team_group_id = body.get("group_id")
                if not isinstance(team_group_id, int):
                    abort_problem(422, "Missing group_id",
                                  "Clan-vs-clan teams must name the clan they represent.")
                if team_group_id not in participating_group_ids(s, ev):
                    abort_problem(422, "Not an accepted participant",
                                  "That clan has not accepted this event.")
            team = EventTeam(event_id=event_id, name=name, score=0, group_id=team_group_id)
            s.add(team)
            s.flush()
            # Per-team Discord (web53a): seed the new team's desired rows when
            # the feature is configured (no-op otherwise).
            _sync_team_discord(s, ev)
            s.commit()
            return team.id

    team_id = await asyncio.to_thread(_apply)
    _bump(event_id)
    return jsonify({"id": team_id})


@events_bp.patch("/events/<int:event_id>/teams/<int:team_id>")
async def update_team(event_id: int, team_id: int):
    """Edit a team's cosmetics: rename (fix a typo), set its accent color
    and/or its in-game chat tag. Event admins (or, on a staff-hosted event, the managers of the clan it represents); audit-logged. The clan a
    clan_vs_clan team represents is fixed at create time. Allowed in any
    lifecycle state (cosmetic only).

    ``color`` is "#rrggbb", or null/"" to clear back to the palette default;
    ``short_tag`` is the ≤8-character label the plugin prints beside a
    teammate's name in clan chat, or null/"" to fall back to the tag derived
    from the team's name; any field may be omitted to change the others
    alone."""
    user_id = current_user_id()
    body = await json_body()
    name = (body.get("name") or "").strip() if "name" in body else None
    if name is not None and not (1 <= len(name) <= 80):
        abort_problem(422, "Invalid name", "Team name must be 1–80 characters.")
    has_color = "color" in body
    color = body.get("color")
    if has_color and color is not None:
        color = str(color).strip().lower() or None
        if color is not None and not re.fullmatch(r"#[0-9a-f]{6}", color):
            abort_problem(422, "Invalid color", 'Team color must be "#rrggbb" hex (or null to reset).')
    # Board-game game piece (web44a): an OSRS item id rendered via
    # /img/itemdb/{id}.png. Null clears back to the color-dot default.
    has_piece = "piece_item_id" in body
    piece_item_id = body.get("piece_item_id")
    if has_piece and piece_item_id is not None and (
            not isinstance(piece_item_id, int) or isinstance(piece_item_id, bool)
            or piece_item_id <= 0):
        abort_problem(422, "Invalid piece",
                      "'piece_item_id' must be a positive item id (or null to clear).")
    # In-game chat tag (web103a). The charset is what the game's chat font can
    # draw: a tag it has no glyph for renders as empty boxes in the one place
    # the tag exists to be read. Null/"" clears back to the derived tag.
    has_tag = "short_tag" in body
    short_tag = body.get("short_tag")
    if has_tag and short_tag is not None:
        short_tag = " ".join(str(short_tag).split()) or None
        if short_tag is not None and not re.fullmatch(r"[A-Za-z0-9 ]{1,8}", short_tag):
            abort_problem(422, "Invalid chat tag",
                          "Chat tag must be 1–8 letters, numbers or spaces "
                          "(or null to reset).")
    if name is None and not has_color and not has_piece and not has_tag:
        abort_problem(422, "Nothing to update",
                      "Provide a name, color, chat tag, and/or piece.")

    def _apply():
        with db_session() as s:
            ev = _load_event_or_404(s, event_id)
            team = (
                s.query(EventTeam)
                .filter(EventTeam.id == team_id, EventTeam.event_id == event_id)
                .first()
            )
            if not team:
                abort_problem(404, "Team not found", f"No team {team_id} in this event.")
            # web119a: a staff-hosted clan styles its own team (cosmetic only).
            _assert_team_manager(s, user_id, ev, team, roster=False)
            before = {"name": team.name, "color": team.color,
                      "short_tag": getattr(team, "short_tag", None),
                      "piece_item_id": getattr(team, "piece_item_id", None)}
            if name is not None:
                team.name = name
            if has_color:
                team.color = color
            if has_piece:
                team.piece_item_id = piece_item_id
            if has_tag:
                team.short_tag = short_tag
            after = {"name": team.name, "color": team.color,
                     "short_tag": getattr(team, "short_tag", None),
                     "piece_item_id": getattr(team, "piece_item_id", None)}
            if before == after:
                return  # no-op
            if before["name"] != after["name"] or before["color"] != after["color"]:
                # Re-pend the team's Discord rows so the bot renames/recolors
                # the auto-created role + channel (web53a; no-op when off).
                _sync_team_discord(s, ev)
            s.add(
                AuditLog(
                    actor_user_id=user_id,
                    group_id=ev.group_id or team.group_id,
                    event_id=ev.id,
                    action="event.team.update",
                    target=f"web_events.{event_id}.team.{team_id}",
                    before=json.dumps(before),
                    after=json.dumps(after),
                )
            )
            s.commit()

    await asyncio.to_thread(_apply)
    _bump(event_id)
    return jsonify({"ok": True})


@events_bp.delete("/events/<int:event_id>/teams/<int:team_id>")
async def delete_team(event_id: int, team_id: int):
    """Delete a mistakenly-created team and everything scoped to it — its
    roster, progress rollups, completion-ledger rows and bingo completions —
    so no orphaned rows reference the removed team. Blocked once the event is
    over (its history is then read-only, like the rest of the roster).
    Admin-only; audit-logged."""
    user_id = current_user_id()

    def _apply():
        with db_session() as s:
            ev = _load_event_or_404(s, event_id)
            _assert_event_admin(s, user_id, ev)
            _assert_roster_open(ev)
            team = (
                s.query(EventTeam)
                .filter(EventTeam.id == team_id, EventTeam.event_id == event_id)
                .first()
            )
            if not team:
                abort_problem(404, "Team not found", f"No team {team_id} in this event.")
            team_name = team.name
            # One cascade for every way a team disappears (web119a).
            _purge_team(s, event_id, team)
            # Every team after this one moves up an ordinal, and a colorless
            # team's default color follows its ordinal (on the site and in
            # Discord alike): re-pend the surviving teams' Discord rows so the
            # bot recolors their roles and channel circles to match.
            _sync_team_discord(s, ev)
            s.add(
                AuditLog(
                    actor_user_id=user_id,
                    group_id=ev.group_id,
                    event_id=ev.id,
                    action="event.team.delete",
                    target=f"web_events.{event_id}.team.{team_id}",
                    before=f"name:{team_name}",
                    after=None,
                )
            )
            s.commit()

    await asyncio.to_thread(_apply)
    _bump(event_id)
    return jsonify({"ok": True})


# --------------------------------------------------------------------------- #
# Team membership (Task 16, PRD D4/D10)
# --------------------------------------------------------------------------- #
def _bump(event_id: int | None = None) -> None:
    """Nudge the event consumer to refresh its matcher state right away
    (services.event_engine subscribes to the admin-bump channel). Safe no-op
    on any Redis problem."""
    try:
        from services.event_engine import publish_event_admin_bump

        publish_event_admin_bump(event_id)
    except Exception:
        pass


def _sync_event_guilds(s, ev: Event) -> None:
    """Write the desired ``web_event_guilds`` rows for ``ev`` — pure DB, the
    caller owns the commit. The core bot mirrors the rows onto real Discord
    scheduled events (services/event_scheduled_events.py); the Web API never
    talks to Discord."""
    # Lazy service import (pytest conftest stubs `services`).
    from services.event_scheduled_events import sync_event_guilds

    sync_event_guilds(s, ev)


def _load_event_or_404(s, event_id: int) -> Event:
    ev = s.query(Event).filter(Event.id == event_id).first()
    if not ev:
        abort_problem(404, "Event not found", f"No event {event_id}.")
    return ev


def _assert_roster_open(ev: Event) -> None:
    """Roster changes are allowed while draft or active; blocked once past."""
    if _effective_status(ev) == "past":
        abort_problem(409, "Event is over", "The roster can no longer be changed.")


def _load_owned_player(s, player_id, user_id: int) -> Player:
    """The player must exist and be linked to the session user."""
    if not isinstance(player_id, int):
        abort_problem(422, "Invalid player_id", "'player_id' must be an integer.")
    player = s.query(Player).filter(Player.player_id == player_id).first()
    if not player:
        abort_problem(404, "Player not found", f"No player {player_id}.")
    if player.user_id != user_id:
        abort_problem(403, "Forbidden", "That player is not linked to your account.")
    return player


def _assert_player_eligible(s, ev: Event, player_id: int) -> None:
    """Group events: the player must be a member of a participating group —
    for standard events that is exactly the event's one group. Global events
    (no participating groups): any player is eligible."""
    gids = participating_group_ids(s, ev)
    if not gids:
        return
    in_group = (
        s.query(user_group_association.c.id)
        .filter(
            user_group_association.c.player_id == player_id,
            user_group_association.c.group_id.in_(gids),
        )
        .first()
    )
    if not in_group:
        abort_problem(403, "Not a group member",
                      "That player is not a member of a participating clan.")


def _event_membership(s, event_id: int, player_id: int) -> EventTeamMember | None:
    """The player's membership row anywhere on this event (one team per
    player per event)."""
    return (
        s.query(EventTeamMember)
        .join(EventTeam, EventTeam.id == EventTeamMember.team_id)
        .filter(EventTeam.event_id == event_id, EventTeamMember.player_id == player_id)
        .first()
    )


def _signup_row(s, event_id: int, player_id: int) -> EventSignup | None:
    return (
        s.query(EventSignup)
        .filter(EventSignup.event_id == event_id, EventSignup.player_id == player_id)
        .first()
    )


def _signup_group_for_player(s, ev, player_id: int) -> int | None:
    """Which clan a player signs up under: their participating clan for
    clan_vs_clan, else the event's group (None for global)."""
    if (getattr(ev, "mode", None) or "standard") == "clan_vs_clan":
        overlap = (
            s.query(user_group_association.c.group_id)
            .filter(
                user_group_association.c.player_id == player_id,
                user_group_association.c.group_id.in_(participating_group_ids(s, ev)),
            )
            .first()
        )
        return overlap[0] if overlap else None
    return ev.group_id


def _assert_single_participating_clan(s, ev, player_id: int) -> None:
    """clan_vs_clan (G7): a player who belongs to MORE THAN ONE participating
    clan can't self-place — the system can't tell which side they're on. Block
    self sign-up (every self-service mode) and route them to a manual admin team
    add. No-op for standard/global events and single-clan players. One query
    (accepted-clan membership count) so the self-service path stays cheap."""
    if (getattr(ev, "mode", None) or "standard") != "clan_vs_clan":
        return
    n = (
        s.query(user_group_association.c.group_id)
        .join(EventGroup, EventGroup.group_id == user_group_association.c.group_id)
        .filter(
            user_group_association.c.player_id == player_id,
            EventGroup.event_id == ev.id,
            EventGroup.status == "accepted",
        )
        .distinct()
        .count()
    )
    if n > 1:
        abort_problem(
            409, "Multiple clans",
            "You're a member of more than one clan taking part in this event, so "
            "we can't add you to a team automatically — we don't know which side "
            "you're on. Ask a leader of the clan you want to play for to add you "
            "to one of their teams.",
        )


def _user_other_entry(s, ev, event_id: int, user_id: int, player_id: int) -> int | None:
    """A DIFFERENT account of ``user_id`` already signed up or placed on this
    event (one RSN per person). Returns that player_id, or None."""
    other_pids = [
        pid for (pid,) in
        s.query(Player.player_id).filter(Player.user_id == user_id).all()
        if pid != player_id
    ]
    if not other_pids:
        return None
    row = (
        s.query(EventSignup.player_id)
        .filter(EventSignup.event_id == event_id, EventSignup.player_id.in_(other_pids))
        .first()
    )
    if row:
        return row[0]
    row = (
        s.query(EventTeamMember.player_id)
        .join(EventTeam, EventTeam.id == EventTeamMember.team_id)
        .filter(EventTeam.event_id == event_id, EventTeamMember.player_id.in_(other_pids))
        .first()
    )
    return row[0] if row else None


@events_bp.post("/events/<int:event_id>/join")
async def join_event(event_id: int):
    """Player-facing join. Behavior depends on the event's formation mode
    (PRD D4): self_join picks a team (join code enforced when set),
    auto_assign balances onto the smallest team, solo makes the player a team
    of their own (free-for-all), admin_assign refuses."""
    user_id = current_user_id()
    body = await json_body()
    player_id = body.get("player_id")
    req_team_id = body.get("team_id")
    join_code = body.get("join_code")

    def _apply():
        with db_session() as s:
            ev = _load_event_or_404(s, event_id)
            _assert_roster_open(ev)
            if hidden_before_start(ev):
                abort_problem(404, "Event not found", f"No event {event_id}.")
            # Self sign-ups shut when the event begins unless it allows late
            # ones (web70a); admin placement is unaffected (roster_open above).
            _assert_signups_open(ev)
            _load_owned_player(s, player_id, user_id)
            _assert_player_eligible(s, ev, player_id)

            mode = ev.formation_mode or "admin_assign"
            if mode == "admin_assign":
                abort_problem(
                    403, "Admin-assigned event", "Only event admins can place players on teams."
                )
            if mode == "self_join" and ev.join_code:
                if not isinstance(join_code, str) or join_code.strip() != ev.join_code:
                    abort_problem(403, "Join code required", "The join code is missing or wrong.")

            # G7: a player in several participating clans can't self-place.
            _assert_single_participating_clan(s, ev, player_id)

            if _event_membership(s, event_id, player_id):
                abort_problem(409, "Already joined", "That player is already on a team in this event.")

            # One RSN per person on the new self-service surfaces (clan-vs-clan
            # and the sign-up pool). Legacy standard self_join/auto_assign events
            # keep their prior behavior untouched (no extra query, no new 409).
            if (getattr(ev, "mode", None) or "standard") == "clan_vs_clan" or \
                    mode in ("signup_pool", "solo"):
                other = _user_other_entry(s, ev, event_id, user_id, player_id)
                if other is not None:
                    abort_problem(
                        409, "Already signed up",
                        "You've already entered this event with another account. "
                        "Only one account per person can take part.",
                    )

            # Sign-up pool: record the opt-in with NO team; admins sort the pool
            # into teams later. Teams need not exist yet.
            if mode == "signup_pool":
                if _signup_row(s, event_id, player_id) is None:
                    s.add(EventSignup(
                        event_id=event_id, player_id=player_id,
                        group_id=_signup_group_for_player(s, ev, player_id),
                        user_id=user_id, source="web",
                    ))
                    s.commit()
                return {"team_id": None, "pooled": True}

            if mode == "solo":
                # Free-for-all: a team of the player's own, made on the spot.
                if req_team_id is not None:
                    abort_problem(422, "No team choice",
                                  "Everyone competes on their own in this event.")
                from services.event_signup import ensure_solo_team

                team_id = ensure_solo_team(s, ev, player_id)
                _sync_buyin_team(s, event_id, player_id, team_id)
                try:
                    s.commit()
                except IntegrityError:
                    s.rollback()  # concurrent double-join won the race
                    abort_problem(
                        409, "Already on a team",
                        "You're already in this event — refresh to see your "
                        "placement.")
                return team_id

            teams = (
                s.query(EventTeam)
                .filter(EventTeam.event_id == event_id)
                .order_by(EventTeam.id.asc())
                .all()
            )
            if not teams:
                abort_problem(404, "No teams", "This event has no teams to join yet.")

            if (getattr(ev, "mode", None) or "standard") == "clan_vs_clan":
                # A member can only land on their own clan's team(s): both the
                # self_join choice and the auto_assign balancing below operate
                # on this filtered list.
                my_gids = {
                    gid for (gid,) in
                    s.query(user_group_association.c.group_id)
                    .filter(user_group_association.c.player_id == player_id)
                    .all()
                }
                teams = [t for t in teams if t.group_id and t.group_id in my_gids]
                if not teams:
                    abort_problem(404, "No teams", "Your clan has no team on this event yet.")

            if mode == "self_join":
                if req_team_id is None and len(teams) == 1:
                    team = teams[0]
                else:
                    if not isinstance(req_team_id, int):
                        abort_problem(422, "Missing team_id", "'team_id' is required to join this event.")
                    team = next((t for t in teams if t.id == req_team_id), None)
                    if not team:
                        abort_problem(404, "Team not found", f"No team {req_team_id} in this event.")
            else:  # auto_assign — server places the player; no team choice.
                if req_team_id is not None:
                    abort_problem(
                        422, "No team choice", "This event assigns teams automatically."
                    )
                counts = dict(
                    s.query(EventTeamMember.team_id, func.count(EventTeamMember.player_id))
                    .filter(EventTeamMember.team_id.in_([t.id for t in teams]))
                    .group_by(EventTeamMember.team_id)
                    .all()
                )
                # Fewest members; ties -> lowest team id (teams already id-asc).
                team = min(teams, key=lambda t: (counts.get(t.id, 0), t.id))

            # joined_at (default now()) is the credit cutoff (PRD D10).
            s.add(EventTeamMember(team_id=team.id, player_id=player_id,
                                  event_id=event_id))
            # web71a: a buy-in paid at sign-up follows the player onto the team.
            _sync_buyin_team(s, event_id, player_id, team.id)
            # Per-team Discord (web53a): let the bot pick up the roster change.
            _mark_team_discord_dirty(s, event_id, team.id)
            try:
                s.commit()
            except IntegrityError:
                # web59a backstop: a concurrent join (double click / retry)
                # won the race — that's a success from the player's view.
                s.rollback()
                abort_problem(
                    409, "Already on a team",
                    "You're already on a team for this event — refresh to "
                    "see your placement.")
            return team.id

    result = await asyncio.to_thread(_apply)
    _bump(event_id)
    if isinstance(result, dict):
        return private_no_store(jsonify(result))
    return private_no_store(jsonify({"team_id": result}))


@events_bp.post("/events/<int:event_id>/leave")
async def leave_event(event_id: int):
    """Player-facing leave: deletes the membership row. Existing ledger rows
    and progress are untouched (history stands)."""
    user_id = current_user_id()
    body = await json_body()
    player_id = body.get("player_id")

    def _apply():
        with db_session() as s:
            ev = _load_event_or_404(s, event_id)
            _assert_roster_open(ev)
            _load_owned_player(s, player_id, user_id)
            membership = _event_membership(s, event_id, player_id)
            if membership:
                s.delete(membership)
                # A departed member neither votes nor stands in the election.
                (s.query(EventLeaderVote)
                 .filter(EventLeaderVote.event_id == event_id,
                         sa_or(EventLeaderVote.voter_player_id == player_id,
                               EventLeaderVote.candidate_player_id == player_id))
                 .delete(synchronize_session=False))
            # Also withdraw a sign-up-pool opt-in (and a free-for-all one —
            # "sign up all members" writes rows there). Other modes stay
            # byte-for-byte (no query).
            signup = None
            if (ev.formation_mode or "admin_assign") in ("signup_pool", "solo"):
                signup = _signup_row(s, event_id, player_id)
                if signup:
                    s.delete(signup)
            if membership or signup:
                if membership:
                    # web71a: off the roster -> their buy-in returns to the
                    # unassigned bucket (the GP stays in the pot; it just stops
                    # crediting a team they left).
                    _sync_buyin_team(s, event_id, player_id, None)
                    _mark_team_discord_dirty(s, event_id, membership.team_id)
                    if (ev.formation_mode or "") == "solo":
                        # Free-for-all: their own team goes too, unless it
                        # already scored (then it stays on the standings).
                        from services.event_signup import drop_empty_solo_team

                        s.flush()
                        drop_empty_solo_team(s, ev, membership.team_id)
                s.commit()

    await asyncio.to_thread(_apply)
    _bump(event_id)
    return private_no_store(jsonify({"ok": True}))


@events_bp.post("/events/<int:event_id>/teams/<int:team_id>/members")
async def admin_add_member(event_id: int, team_id: int):
    """Admin roster add — works in every formation mode and may move a player
    between teams (delete+insert: ``joined_at`` resets on move, so the credit
    cutoff restarts on the new team). Audit-logged."""
    user_id = current_user_id()
    body = await json_body()
    player_id = body.get("player_id")
    override = body.get("override") is True

    def _apply():
        with db_session() as s:
            ev = _load_event_or_404(s, event_id)
            _assert_roster_open(ev)
            team = (
                s.query(EventTeam)
                .filter(EventTeam.id == team_id, EventTeam.event_id == event_id)
                .first()
            )
            if not team:
                abort_problem(404, "Team not found", f"No team {team_id} in this event.")
            # web119a: a staff-hosted clan's leaders manage their own roster.
            as_staff = _assert_team_manager(s, user_id, ev, team)
            if getattr(ev, "formation_mode", None) == "solo":
                abort_problem(409, "Free-for-all", "Add individual players through sign-ups.")
            if not isinstance(player_id, int):
                abort_problem(422, "Invalid player_id", "'player_id' must be an integer.")
            player = s.query(Player).filter(Player.player_id == player_id).first()
            if not player:
                abort_problem(404, "Player not found", f"No player {player_id}.")
            from services.event_signup import GUEST, OTHER_CLAN, admission, mark_guests

            # A clan-bound team takes members of THAT clan; anyone in none of
            # the event's clans joins as a guest (web160a). Only a member of a
            # rival clan is refused.
            team_gid = getattr(team, "group_id", None)
            kind = admission(s, ev, [player_id],
                             {team_gid} if team_gid else None)[player_id]
            if kind == OTHER_CLAN:
                abort_problem(403, "Wrong clan",
                              "That player is in another clan taking part in this event.")

            existing = _event_membership(s, event_id, player_id)
            before = f"team:{existing.team_id}" if existing else None
            if existing:
                if existing.team_id == team_id:
                    return  # already on this team — no-op
                if not as_staff:
                    # A clan can't pull a player off a rival clan's team.
                    _assert_team_manager(s, user_id, ev, s.get(EventTeam, existing.team_id))
            _assert_roster_capacity(s, ev, team_id, [player_id],
                                    override=override and as_staff)
            if existing:
                s.delete(existing)  # move: joined_at resets on the new row
                # Votes don't cross teams: drop the mover's vote and any
                # votes cast for them on the old team.
                (s.query(EventLeaderVote)
                 .filter(EventLeaderVote.event_id == event_id,
                         sa_or(EventLeaderVote.voter_player_id == player_id,
                               EventLeaderVote.candidate_player_id == player_id))
                 .delete(synchronize_session=False))
                s.flush()
            s.add(EventTeamMember(team_id=team_id, player_id=player_id,
                                  event_id=event_id))
            if kind == GUEST:
                mark_guests(s, ev, [player_id], user_id)
            # web71a: carry a sign-up-time buy-in onto the team the draft (or
            # this move) just put them on.
            _sync_buyin_team(s, event_id, player_id, team_id)
            s.add(
                AuditLog(
                    actor_user_id=user_id,
                    group_id=ev.group_id or team.group_id,
                    event_id=ev.id,
                    action="event.member.add",
                    target=f"web_events.{event_id}.player.{player_id}",
                    before=before,
                    after=f"team:{team_id}",
                )
            )
            _mark_team_discord_dirty(s, event_id, team_id)
            try:
                s.commit()
            except IntegrityError:
                # web59a backstop: a concurrent add/join placed them first.
                s.rollback()
                abort_problem(
                    409, "Already placed",
                    "That player was just placed on a team by another "
                    "action — refresh the roster to see where.")

    await asyncio.to_thread(_apply)
    _bump(event_id)
    return private_no_store(jsonify({"ok": True}))


MAX_BULK_ADD_NAMES = 200


def _clean_bulk_names(names) -> tuple[list[str], set[str]]:
    """A pasted RSN list from a bulk-add body, validated: strings only, at
    most :data:`MAX_BULK_ADD_NAMES`, blanks dropped, and one account under two
    spellings ("1-19", "1 19") kept once. Returns ``(names, folded keys)``;
    a 422 problem on a bad list."""
    if not isinstance(names, list) or not names:
        abort_problem(422, "Invalid names", "'names' must be a non-empty list of player names.")
    if len(names) > MAX_BULK_ADD_NAMES:
        abort_problem(422, "Too many names",
                      f"At most {MAX_BULK_ADD_NAMES} names per request.")
    cleaned: list[str] = []
    seen_keys: set[str] = set()
    for raw in names:
        if not isinstance(raw, str):
            abort_problem(422, "Invalid names", "'names' must contain only strings.")
        name = raw.strip()
        if not name:
            continue
        key = normalize_player_display_equivalence(name)
        if not key or key in seen_keys:
            continue
        seen_keys.add(key)
        cleaned.append(name)
    if not cleaned:
        abort_problem(422, "Invalid names", "No usable names in the list.")
    return cleaned, seen_keys


def _resolve_bulk_names(s, cleaned: list[str], keys: set[str]) -> dict:
    """``{typed name: player (player_id, player_name) or None}`` for a cleaned
    list, in one query on the indexed folded name; the response keeps the
    DB's capitalization. OSRS treats '-', '_' and ' ' as one character and
    stored names usually carry WOM's space, so a pasted "1-19" used to miss
    its "1 19" row."""
    rows = (
        s.query(Player.player_id, Player.player_name)
        .filter(Player.player_name_norm.in_(list(keys)))
        .order_by(Player.player_id)
        .all()
    )
    by_key: dict[str, list] = {}
    for pid, pname in rows:
        by_key.setdefault(normalize_player_display_equivalence(pname), []).append(
            SimpleNamespace(player_id=pid, player_name=pname))
    return {
        name: pick_player_by_rsn(
            by_key.get(normalize_player_display_equivalence(name), ()), name)
        for name in cleaned
    }


@events_bp.post("/events/<int:event_id>/teams/<int:team_id>/members/bulk")
async def admin_add_members_bulk(event_id: int, team_id: int):
    """Admin roster add, list form ("paste your team"): resolves a list of
    RSNs case-insensitively and places every tracked, eligible player on the
    team in one call. Unlike the single-add route this never MOVES a player —
    anyone already placed on a team in this event comes back as skipped, so a
    pasted list can't silently reshuffle rosters. Per-name outcomes are
    returned so the UI can show exactly what happened. Audit-logged once."""
    user_id = current_user_id()
    body = await json_body()
    override = body.get("override") is True
    cleaned, seen_keys = _clean_bulk_names(body.get("names"))

    def _apply():
        with db_session() as s:
            ev = _load_event_or_404(s, event_id)
            _assert_roster_open(ev)
            team = (
                s.query(EventTeam)
                .filter(EventTeam.id == team_id, EventTeam.event_id == event_id)
                .first()
            )
            if not team:
                abort_problem(404, "Team not found", f"No team {team_id} in this event.")
            as_staff = _assert_team_manager(s, user_id, ev, team)
            if getattr(ev, "formation_mode", None) == "solo":
                abort_problem(409, "Free-for-all", "Add individual players through sign-ups.")

            hits = _resolve_bulk_names(s, cleaned, seen_keys)
            resolved_ids = list({h.player_id for h in hits.values() if h is not None})

            # Same rule as admin_add_member: members of the team's own clan
            # (any participating clan for an unbound team), and anyone in
            # none of the event's clans as a guest (web160a). A member of a
            # rival clan is refused.
            from services.event_signup import GUEST, OTHER_CLAN, admission, mark_guests

            team_gid = getattr(team, "group_id", None)
            kinds = admission(s, ev, resolved_ids,
                              {team_gid} if team_gid else None) if resolved_ids else {}

            # Existing placements anywhere on this event (one team per player).
            placed: dict[int, int] = {}
            if resolved_ids:
                placed = dict(
                    s.query(EventTeamMember.player_id, EventTeamMember.team_id)
                    .join(EventTeam, EventTeam.id == EventTeamMember.team_id)
                    .filter(
                        EventTeam.event_id == event_id,
                        EventTeamMember.player_id.in_(resolved_ids),
                    )
                    .all()
                )

            added: list[dict] = []
            skipped: list[dict] = []
            for name in cleaned:
                hit = hits.get(name)
                if not hit:
                    skipped.append({"name": name, "reason": "No tracked player by that name."})
                    continue
                pid, canonical = hit.player_id, hit.player_name
                if kinds.get(pid) == OTHER_CLAN:
                    skipped.append({
                        "name": canonical,
                        "reason": "In another clan taking part in this event.",
                    })
                    continue
                prior = placed.get(pid)
                if prior is not None:
                    skipped.append({
                        "name": canonical,
                        "reason": (
                            "Already on this team."
                            if prior == team_id
                            else "Already on another team in this event."
                        ),
                    })
                    continue
                s.add(EventTeamMember(team_id=team_id, player_id=pid,
                                      event_id=event_id))
                placed[pid] = team_id
                guest = kinds.get(pid) == GUEST
                added.append({"id": pid, "name": canonical, "guest": guest})

            if added:
                mark_guests(s, ev, [a["id"] for a in added if a["guest"]], user_id)
                # web119a: all-or-nothing against the clan's roster limit, so
                # a pasted list never half-lands.
                _assert_roster_capacity(s, ev, team_id, [a["id"] for a in added],
                                        override=override and as_staff)
                # web71a: one UPDATE for the whole batch's sign-up buy-ins.
                from services.event_buyins import sync_buyin_teams

                sync_buyin_teams(
                    s, event_id, {a["id"]: team_id for a in added}
                )
                s.add(
                    AuditLog(
                        actor_user_id=user_id,
                        group_id=ev.group_id or team.group_id,
                        event_id=ev.id,
                        action="event.member.bulk_add",
                        target=f"web_events.{event_id}.team.{team_id}",
                        before=None,
                        after=f"added:{len(added)}",
                    )
                )
                _mark_team_discord_dirty(s, event_id, team_id)
                try:
                    s.commit()
                except IntegrityError:
                    # web59a backstop: someone placed one of these players
                    # concurrently. The whole batch rolls back (atomic);
                    # re-running skips the now-placed names.
                    s.rollback()
                    abort_problem(
                        409, "Roster changed underneath you",
                        "A player in this list was just placed on a team by "
                        "another action. Re-run the paste — already-placed "
                        "names will be skipped.")
            return {"added": added, "skipped": skipped}

    result = await asyncio.to_thread(_apply)
    if result["added"]:
        _bump(event_id)
    return private_no_store(jsonify(result))


@events_bp.delete("/events/<int:event_id>/teams/<int:team_id>/members/<int:player_id>")
async def admin_remove_member(event_id: int, team_id: int, player_id: int):
    """Admin roster remove. Ledger rows and progress are untouched (history
    stands; revocation is a separate admin action). Audit-logged."""
    user_id = current_user_id()

    def _apply():
        with db_session() as s:
            ev = _load_event_or_404(s, event_id)
            _assert_roster_open(ev)
            team = (
                s.query(EventTeam)
                .filter(EventTeam.id == team_id, EventTeam.event_id == event_id)
                .first()
            )
            if not team:
                abort_problem(404, "Team not found", f"No team {team_id} in this event.")
            _assert_team_manager(s, user_id, ev, team)
            membership = (
                s.query(EventTeamMember)
                .filter(
                    EventTeamMember.team_id == team_id,
                    EventTeamMember.player_id == player_id,
                )
                .first()
            )
            if membership:
                s.delete(membership)
                # A departed member neither votes nor stands in the election.
                (s.query(EventLeaderVote)
                 .filter(EventLeaderVote.event_id == event_id,
                         sa_or(EventLeaderVote.voter_player_id == player_id,
                               EventLeaderVote.candidate_player_id == player_id))
                 .delete(synchronize_session=False))
                s.add(
                    AuditLog(
                        actor_user_id=user_id,
                        group_id=ev.group_id or team.group_id,
                        event_id=ev.id,
                        action="event.member.remove",
                        target=f"web_events.{event_id}.player.{player_id}",
                        before=f"team:{team_id}",
                        after=None,
                    )
                )
                # web71a: their buy-in returns to the unassigned bucket rather
                # than crediting a team they're no longer on.
                _sync_buyin_team(s, event_id, player_id, None)
                _mark_team_discord_dirty(s, event_id, team_id)
                s.commit()

    await asyncio.to_thread(_apply)
    _bump(event_id)
    return private_no_store(jsonify({"ok": True}))


# --------------------------------------------------------------------------- #
# Team leadership (web48a): leader / co-leader roles + elections
# --------------------------------------------------------------------------- #
def _load_team_or_404(s, event_id: int, team_id: int) -> EventTeam:
    team = (s.query(EventTeam)
            .filter(EventTeam.id == team_id, EventTeam.event_id == event_id)
            .first())
    if not team:
        abort_problem(404, "Team not found", f"No team {team_id} in this event.")
    return team


@events_bp.put("/events/<int:event_id>/teams/<int:team_id>/leadership")
async def set_team_leadership(event_id: int, team_id: int):
    """Assign a team's leader or co-leader. Event admins may assign either
    role; a team's LEADER may appoint their own co-leader (that's the point
    of executive authority). One holder per role — assigning demotes the
    previous holder to plain member."""
    user_id = current_user_id()
    body = await json_body()
    player_id = body.get("player_id")
    role = body.get("role")

    def _apply():
        from web_api.event_leadership import set_team_role, team_role_for_user

        with db_session() as s:
            ev = _load_event_or_404(s, event_id)
            config = _leadership(ev)
            if not config["enabled"]:
                abort_problem(409, "Leadership disabled",
                              "This event does not use team leaders.")
            if role not in EVENT_TEAM_ROLES:
                abort_problem(422, "Invalid role",
                              f"role must be one of {list(EVENT_TEAM_ROLES)}.")
            if role == "co_leader" and not config["co_leaders"]:
                abort_problem(409, "Co-leaders disabled",
                              "This event does not use co-leaders.")
            if not isinstance(player_id, int):
                abort_problem(422, "Invalid player_id", "'player_id' must be an integer.")
            team = _load_team_or_404(s, event_id, team_id)
            if not _manages_team(s, user_id, ev, team):
                if not (role == "co_leader"
                        and team_role_for_user(s, team_id, user_id) == "leader"):
                    abort_problem(403, "Not allowed",
                                  "Only event admins (or the team's leader, for a "
                                  "co-leader) can assign leadership.")
            if not set_team_role(s, team_id, player_id, role):
                abort_problem(404, "Not a member",
                              "That player is not on this team.")
            s.add(AuditLog(
                actor_user_id=user_id, group_id=ev.group_id or team.group_id,
                event_id=ev.id,
                action="event.leadership.assign",
                target=f"web_events.{event_id}.team.{team_id}",
                before=None, after=f"{role}:{player_id}",
            ))
            s.commit()

    await asyncio.to_thread(_apply)
    _bump(event_id)
    return private_no_store(jsonify({"ok": True}))


@events_bp.delete("/events/<int:event_id>/teams/<int:team_id>/leadership/<int:player_id>")
async def clear_team_leadership(event_id: int, team_id: int, player_id: int):
    """Remove a leadership role. Event admins always may; a team leader may
    demote their co-leader; and anyone may step down from a role held by a
    player they own."""
    user_id = current_user_id()

    def _apply():
        from web_api.event_leadership import team_role_for_user

        with db_session() as s:
            ev = _load_event_or_404(s, event_id)
            team = _load_team_or_404(s, event_id, team_id)
            member = (s.query(EventTeamMember)
                      .filter(EventTeamMember.team_id == team_id,
                              EventTeamMember.player_id == player_id)
                      .first())
            if member is None or not member.role:
                abort_problem(404, "No role", "That player holds no leadership role.")
            owns_player = bool(
                s.query(Player.player_id)
                .filter(Player.player_id == player_id, Player.user_id == user_id)
                .first()
            )
            allowed = (
                _manages_team(s, user_id, ev, team)
                or owns_player
                or (member.role == "co_leader"
                    and team_role_for_user(s, team_id, user_id) == "leader")
            )
            if not allowed:
                abort_problem(403, "Not allowed",
                              "Only event admins, the team leader (for a co-leader), "
                              "or the role holder can remove this role.")
            before = f"{member.role}:{player_id}"
            member.role = None
            s.add(AuditLog(
                actor_user_id=user_id, group_id=ev.group_id or team.group_id,
                event_id=ev.id,
                action="event.leadership.remove",
                target=f"web_events.{event_id}.team.{team_id}",
                before=before, after=None,
            ))
            s.commit()

    await asyncio.to_thread(_apply)
    _bump(event_id)
    return private_no_store(jsonify({"ok": True}))


@events_bp.post("/events/<int:event_id>/teams/<int:team_id>/leader-vote")
async def cast_leader_vote(event_id: int, team_id: int):
    """Cast (or change) the viewer's vote for their team's leader. Election
    mode only; one live vote per voter; a strict plurality promotes the
    winner immediately."""
    user_id = current_user_id()
    body = await json_body()
    candidate_id = body.get("candidate_player_id")

    def _apply():
        from web_api.event_leadership import apply_election

        with db_session() as s:
            ev = _load_event_or_404(s, event_id)
            config = _leadership(ev)
            if not config["enabled"] or config["selection"] != "election":
                abort_problem(409, "No election",
                              "This event does not elect team leaders.")
            if _effective_status(ev) == "past":
                abort_problem(409, "Event over", "The event has ended.")
            _load_team_or_404(s, event_id, team_id)
            if not isinstance(candidate_id, int):
                abort_problem(422, "Invalid candidate",
                              "'candidate_player_id' must be an integer.")
            my_pids = [
                pid for (pid,) in
                s.query(Player.player_id).filter(Player.user_id == user_id).all()
            ]
            voter = (s.query(EventTeamMember)
                     .filter(EventTeamMember.team_id == team_id,
                             EventTeamMember.player_id.in_(my_pids or [-1]))
                     .first())
            if voter is None:
                abort_problem(403, "Not on this team",
                              "Only members of the team can vote for its leader.")
            candidate = (s.query(EventTeamMember)
                         .filter(EventTeamMember.team_id == team_id,
                                 EventTeamMember.player_id == candidate_id)
                         .first())
            if candidate is None:
                abort_problem(404, "Not a member",
                              "The candidate is not on this team.")
            vote = (s.query(EventLeaderVote)
                    .filter(EventLeaderVote.event_id == event_id,
                            EventLeaderVote.voter_player_id == voter.player_id)
                    .first())
            if vote is None:
                s.add(EventLeaderVote(
                    event_id=event_id, team_id=team_id,
                    voter_player_id=voter.player_id,
                    candidate_player_id=candidate_id))
            else:
                vote.team_id = team_id
                vote.candidate_player_id = candidate_id
            s.flush()
            leader_id = apply_election(s, event_id, team_id)
            s.commit()
            return {"ok": True, "leader_player_id": leader_id}

    payload = await asyncio.to_thread(_apply)
    _bump(event_id)
    return private_no_store(jsonify(payload))


# --------------------------------------------------------------------------- #
# Sign-up pool (formation_mode == "signup_pool") — admin sort & randomize
# --------------------------------------------------------------------------- #
@events_bp.get("/events/<int:event_id>/signups")
async def list_event_signups(event_id: int):
    """The sign-up pool for an event: everyone who opted in, with each
    player's current team placement (null while unassigned). Event admins."""
    user_id = current_user_id()

    def _load():
        from services.event_signup import list_pool

        with db_session() as s:
            ev = _load_event_or_404(s, event_id)
            clan_ids = None
            if is_staff_hosted(ev) and not _is_event_admin(s, user_id, ev):
                # web119a: a clan's managers see only their own clan's pool.
                clan_ids = _clan_manager_group_ids(s, user_id, ev)
                if not clan_ids:
                    abort_problem(403, "Not your clan",
                                  "You can only manage the clan you lead in this event.",
                                  extra={"code": "not_clan_manager"})
            else:
                _assert_event_admin(s, user_id, ev)
            rows = list_pool(s, ev)
            if clan_ids is not None:
                rows = [r for r in rows if r.get("group_id") in clan_ids]
        # Enrich with each player's current-month loot from Redis (batched,
        # outside the DB session so no connection is held during Redis I/O).
        # Pairs with the EHB / total-level joined by list_pool so admins can
        # gauge a signed-up player's ability at a glance. Emitted as the
        # standard `{value, value_formatted}` money envelope like every other
        # loot figure in the contract.
        totals = player_month_totals([r["player_id"] for r in rows])
        for r in rows:
            r["monthly_loot"] = money(totals.get(r["player_id"], 0))
        return rows

    return private_no_store(jsonify(await asyncio.to_thread(_load)))


@events_bp.post("/events/<int:event_id>/signups/assign")
async def assign_signup(event_id: int):
    """Place one signed-up player onto a team (admin manual sort)."""
    user_id = current_user_id()
    body = await json_body()
    player_id = body.get("player_id")
    team_id = body.get("team_id")
    override = body.get("override") is True
    if not isinstance(player_id, int) or not isinstance(team_id, int):
        abort_problem(422, "Invalid body", "'player_id' and 'team_id' must be integers.")

    def _apply():
        from services.event_signup import SignupError, assign_from_pool

        with db_session() as s:
            ev = _load_event_or_404(s, event_id)
            _assert_roster_open(ev)
            team = _load_team_or_404(s, event_id, team_id)
            as_staff = _assert_team_manager(s, user_id, ev, team)
            _assert_roster_capacity(s, ev, team_id, [player_id],
                                    override=override and as_staff)
            try:
                assign_from_pool(s, ev, player_id, team_id)
            except SignupError as exc:
                abort_problem(exc.status, exc.title, exc.detail)
            s.add(AuditLog(
                actor_user_id=user_id, group_id=ev.group_id or team.group_id,
                event_id=ev.id,
                action="event.signup.assign",
                target=f"web_events.{event_id}.player.{player_id}",
                before=None, after=f"team:{team_id}",
            ))
            _mark_team_discord_dirty(s, event_id, team_id)
            s.commit()

    await asyncio.to_thread(_apply)
    _bump(event_id)
    return private_no_store(jsonify({"ok": True}))


@events_bp.post("/events/<int:event_id>/signups/unassign")
async def unassign_signup(event_id: int):
    """Move a signed-up player back to the pool: drop their team placement but
    keep the sign-up (undo a mis-assignment without withdrawing them)."""
    user_id = current_user_id()
    body = await json_body()
    player_id = body.get("player_id")
    if not isinstance(player_id, int):
        abort_problem(422, "Invalid body", "'player_id' must be an integer.")

    def _apply():
        from services.event_signup import SignupError, unassign_from_pool

        with db_session() as s:
            ev = _load_event_or_404(s, event_id)
            _assert_roster_open(ev)
            clan_id = _signup_clan_id(s, ev, player_id)
            _assert_clan_manager(s, user_id, ev, clan_id, roster=True)
            try:
                unassign_from_pool(s, ev, player_id)
            except SignupError as exc:
                abort_problem(exc.status, exc.title, exc.detail)
            s.add(AuditLog(
                actor_user_id=user_id, group_id=ev.group_id or clan_id,
                event_id=ev.id,
                action="event.signup.unassign",
                target=f"web_events.{event_id}.player.{player_id}",
                before=None, after="team:none",
            ))
            _mark_team_discord_dirty(s, event_id)
            s.commit()

    await asyncio.to_thread(_apply)
    _bump(event_id)
    return private_no_store(jsonify({"ok": True}))


@events_bp.post("/events/<int:event_id>/signups/randomize")
async def randomize_signups(event_id: int):
    """Randomly distribute the sign-up pool across teams (balanced; clan-aware).
    Repeatable — each call reshuffles everyone. Optional body ``{group_id}``
    re-rolls just one clan (clan-vs-clan)."""
    user_id = current_user_id()
    body = await json_body(required=False)
    group_id = (body or {}).get("group_id")
    if group_id is not None and not isinstance(group_id, int):
        abort_problem(422, "Invalid group_id", "'group_id' must be an integer or omitted.")

    def _apply():
        from services.event_signup import randomize_pool

        with db_session() as s:
            ev = _load_event_or_404(s, event_id)
            _assert_roster_open(ev)
            scope_gid = group_id
            if is_staff_hosted(ev):
                # web119a: one team per clan, so "randomize" fills a clan's
                # team from its sign-ups. Clan managers only ever touch their
                # own clan, and the whole pool must fit the roster limit.
                if scope_gid is None and not _is_event_admin(s, user_id, ev):
                    mine = _clan_manager_group_ids(s, user_id, ev)
                    if len(mine) == 1:
                        scope_gid = next(iter(mine))
                if scope_gid is None:
                    _assert_event_admin(s, user_id, ev)  # whole pool: staff
                else:
                    _assert_clan_manager(s, user_id, ev, scope_gid, roster=True)
                teams_q = s.query(EventTeam).filter(EventTeam.event_id == event_id)
                if scope_gid is not None:
                    teams_q = teams_q.filter(EventTeam.group_id == scope_gid)
                for t in teams_q.all():
                    pool = [pid for (pid,) in s.query(EventSignup.player_id)
                            .filter(EventSignup.event_id == event_id,
                                    EventSignup.group_id == t.group_id).all()]
                    # Counts from zero: the shuffle replaces every placement.
                    problem = capacity_problem(ev, 0, len(pool))
                    if problem:
                        abort_problem(
                            409, "Roster full",
                            f"{len(pool)} players signed up but the limit is "
                            f"{roster_limits(ev)[1]}. Pick the roster by hand.",
                            extra={"code": "roster_full"})
            else:
                _assert_event_admin(s, user_id, ev)
            result = randomize_pool(s, ev, group_id=scope_gid)
            s.add(AuditLog(
                actor_user_id=user_id, group_id=ev.group_id or scope_gid,
                event_id=ev.id,
                action="event.signup.randomize",
                target=f"web_events.{event_id}",
                before=None, after=f"assigned:{result['assigned']}",
            ))
            _mark_team_discord_dirty(s, event_id)
            s.commit()
            return result

    result = await asyncio.to_thread(_apply)
    _bump(event_id)
    return private_no_store(jsonify(result))


@events_bp.post("/events/<int:event_id>/signups/all-members")
async def signup_all_members_route(event_id: int):
    """Sign up every current member of the event's clan(s) in one go — the
    manager counterpart of a SOTW/BOTW "whole clan" roster, for any event
    kind. Pool events fill the pool; other formation modes also place the new
    players, balanced across teams. Only adds — never moves or removes anyone.
    Optional body ``{group_id}`` scopes a clan-vs-clan event to one clan (a
    staff-hosted event's clan managers are always scoped to their own)."""
    user_id = current_user_id()
    body = await json_body(required=False)
    group_id = (body or {}).get("group_id")
    if group_id is not None and (not isinstance(group_id, int) or isinstance(group_id, bool)):
        abort_problem(422, "Invalid group_id", "'group_id' must be an integer or omitted.")

    def _apply():
        from services.event_signup import signup_all_members, SignupError

        with db_session() as s:
            ev = _load_event_or_404(s, event_id)
            _assert_roster_open(ev)
            scope_gid = group_id
            if is_staff_hosted(ev):
                # Same scoping as randomize: a clan manager only ever adds
                # their own clan; the whole event is staff's call.
                if scope_gid is None and not _is_event_admin(s, user_id, ev):
                    mine = _clan_manager_group_ids(s, user_id, ev)
                    if len(mine) == 1:
                        scope_gid = next(iter(mine))
                if scope_gid is None:
                    _assert_event_admin(s, user_id, ev)
                else:
                    _assert_clan_manager(s, user_id, ev, scope_gid, roster=True)
            else:
                _assert_event_admin(s, user_id, ev)
            try:
                result = signup_all_members(s, ev, group_id=scope_gid)
            except SignupError as e:
                abort_problem(e.status, e.title, e.detail)
            if is_staff_hosted(ev) and result["per_team"]:
                s.flush()  # counts below include this call's placements
                for team_id, adding in result["per_team"].items():
                    problem = capacity_problem(ev, _team_member_count(s, team_id) - adding,
                                               adding)
                    if problem:
                        # Nothing committed yet — the session rolls back.
                        abort_problem(409, "Roster full",
                                      f"{problem} Pick the roster by hand.",
                                      extra={"code": "roster_full"})
            s.add(AuditLog(
                actor_user_id=user_id, group_id=ev.group_id or scope_gid,
                event_id=ev.id,
                action="event.signup.all_members",
                target=f"web_events.{event_id}",
                before=None,
                after=f"added:{result['added']} placed:{result['placed']}",
            ))
            if result["placed"]:
                _mark_team_discord_dirty(s, event_id)
            s.commit()
            result.pop("per_team", None)
            return result

    result = await asyncio.to_thread(_apply)
    _bump(event_id)
    return private_no_store(jsonify(result))


@events_bp.post("/events/<int:event_id>/signups")
async def add_event_signups(event_id: int):
    """Managers add chosen players to a sign-up pool or free-for-all: body
    ``{player_ids: [int]}`` (picked from search) or ``{names: [str]}`` (a
    pasted list, resolved like the team bulk add), plus an optional
    ``group_id`` scoping a clan-vs-clan event to one clan. Same permissions as
    "Sign up all clan members". Players who can't be added come back in
    ``skipped`` with the reason, in the team bulk add's response shape.
    Audit-logged once."""
    user_id = current_user_id()
    body = await json_body()
    group_id = body.get("group_id")
    if group_id is not None and (not isinstance(group_id, int) or isinstance(group_id, bool)):
        abort_problem(422, "Invalid group_id", "'group_id' must be an integer or omitted.")
    player_ids = body.get("player_ids")
    names = body.get("names")
    if (player_ids is None) == (names is None):
        abort_problem(422, "Invalid body", "Send either 'player_ids' or 'names'.")
    cleaned: list[str] = []
    keys: set[str] = set()
    if names is not None:
        cleaned, keys = _clean_bulk_names(names)
    else:
        if (not isinstance(player_ids, list) or not player_ids
                or len(player_ids) > MAX_BULK_ADD_NAMES
                or any(not isinstance(p, int) or isinstance(p, bool) for p in player_ids)):
            abort_problem(422, "Invalid player_ids",
                          f"'player_ids' must be a list of 1-{MAX_BULK_ADD_NAMES} integers.")
        player_ids = list(dict.fromkeys(player_ids))

    def _apply():
        from services.event_signup import SignupError, add_signups

        with db_session() as s:
            ev = _load_event_or_404(s, event_id)
            _assert_roster_open(ev)
            scope_gid = group_id
            if is_staff_hosted(ev):
                # Same scoping as Sign up all clan members.
                if scope_gid is None and not _is_event_admin(s, user_id, ev):
                    mine = _clan_manager_group_ids(s, user_id, ev)
                    if len(mine) == 1:
                        scope_gid = next(iter(mine))
                if scope_gid is None:
                    _assert_event_admin(s, user_id, ev)
                else:
                    _assert_clan_manager(s, user_id, ev, scope_gid, roster=True)
            else:
                _assert_event_admin(s, user_id, ev)

            # Resolve to (player_id, name, user_id), keeping each input's
            # label for the response.
            skipped: list[dict] = []
            players: list[tuple] = []
            if names is not None:
                hits = _resolve_bulk_names(s, cleaned, keys)
                for name in cleaned:
                    if hits.get(name) is None:
                        skipped.append({"name": name, "reason": "No tracked player by that name."})
                wanted = list(dict.fromkeys(h.player_id for h in hits.values() if h is not None))
            else:
                wanted = player_ids
            rows = {
                pid: (pname, uid) for pid, pname, uid in (
                    s.query(Player.player_id, Player.player_name, Player.user_id)
                    .filter(Player.player_id.in_(wanted)).all()
                )
            } if wanted else {}
            for pid in wanted:
                if pid in rows:
                    players.append((pid, rows[pid][0], rows[pid][1]))
                else:
                    skipped.append({"name": f"Player {pid}", "reason": "No tracked player."})

            try:
                result = add_signups(
                    s, ev, players,
                    scope_group_ids={scope_gid} if scope_gid is not None else None,
                    added_by=user_id)
            except SignupError as e:
                abort_problem(e.status, e.title, e.detail)
            except IntegrityError:
                s.rollback()
                abort_problem(409, "Sign-ups changed", "Refresh the roster and try again.")
            label = {pid: name for pid, name, _ in players}
            guests = set(result.get("guests") or ())
            added = [{"id": pid, "name": label[pid], "guest": pid in guests}
                     for pid in result["added"]]
            skipped += [{"name": label[pid], "reason": reason}
                        for pid, reason in result["skipped"].items()]
            if added:
                if ev.formation_mode == "solo":
                    _sync_team_discord(s, ev)
                s.add(AuditLog(
                    actor_user_id=user_id, group_id=ev.group_id or scope_gid,
                    event_id=ev.id,
                    action="event.signup.manual_add",
                    target=f"web_events.{event_id}",
                    before=None,
                    after=f"added:{len(added)}",
                ))
                try:
                    s.commit()
                except IntegrityError:
                    # A concurrent sign-up beat this one; nothing half-lands.
                    s.rollback()
                    abort_problem(409, "Sign-ups changed underneath you",
                                  "One of these players just signed up another way. "
                                  "Try again: anyone already in is skipped.")
            return {"added": added, "skipped": skipped}

    result = await asyncio.to_thread(_apply)
    if result["added"]:
        _bump(event_id)
    return private_no_store(jsonify(result))


@events_bp.post("/events/<int:event_id>/populate-random")
async def populate_random_members(event_id: int):
    """Admin-only scale/testing tool: bulk-fill this event's teams with random
    ACTIVE members, balanced across teams (clan-aware). Body:
    ``{ source: "group"|"global", count?: int }``. ``group`` draws from the
    event's linked group(s); ``global`` draws from every active player (only
    meaningfully different for global events — group/clan events can only place
    their own members). Returns a per-team summary. Audit-logged."""
    user_id = current_user_id()
    body = await json_body()
    source = body.get("source")
    count = body.get("count")
    if source not in ("group", "global"):
        abort_problem(422, "Invalid source", "'source' must be 'group' or 'global'.")
    if count is not None and (not isinstance(count, int) or isinstance(count, bool) or count <= 0):
        abort_problem(422, "Invalid count", "'count' must be a positive integer.")

    def _apply():
        from services.event_signup import populate_random, SignupError

        with db_session() as s:
            ev = _load_event_or_404(s, event_id)
            _assert_event_admin(s, user_id, ev)
            _assert_roster_open(ev)
            try:
                result = populate_random(s, ev, source=source, count=count)
            except SignupError as e:
                abort_problem(e.status, e.title, e.detail)
            s.add(AuditLog(
                actor_user_id=user_id, group_id=ev.group_id,
                event_id=ev.id,
                action="event.populate_random",
                target=f"web_events.{event_id}",
                before=None, after=f"source:{source} added:{result['added']}",
            ))
            _mark_team_discord_dirty(s, event_id)
            s.commit()
            return result

    result = await asyncio.to_thread(_apply)
    _bump(event_id)
    return private_no_store(jsonify(result))


@events_bp.post("/events/<int:event_id>/signup-message")
async def post_signup_message(event_id: int):
    """Post an interactive "Sign up" button to the event's Discord announcements
    channel. Event admin; self-signup events only; requires the announcements
    channel to be configured (Event → Discord).

    Optional body ``{group_id}`` (web119a, clan-vs-clan with per-clan Discord):
    post only to THAT clan's own channels. On a staff-hosted event this is how
    a clan's leaders advertise sign-ups in their server — they may only post
    for a clan they manage; staff may post for any clan or, without a
    group_id, to every clan at once."""
    user_id = current_user_id()
    body = await json_body(required=False)
    scope_gid = (body or {}).get("group_id")
    if scope_gid is not None and (not isinstance(scope_gid, int) or isinstance(scope_gid, bool)):
        abort_problem(422, "Invalid group_id", "'group_id' must be an integer or omitted.")

    def _apply():
        import json as _json
        from datetime import datetime as _dt2

        from db.models import EventChannel, NotificationQueue

        from services.event_signup import signup_close_at, signups_closed

        with db_session() as s:
            ev = _load_event_or_404(s, event_id)
            if scope_gid is None:
                _assert_event_admin(s, user_id, ev)
            else:
                if not getattr(ev, "per_group_discord", False):
                    abort_problem(409, "No per-clan Discord",
                                  "This event doesn't use per-clan Discord channels.")
                if scope_gid not in participating_group_ids(s, ev):
                    abort_problem(404, "Not a participant",
                                  "That clan is not taking part in this event.")
                _assert_clan_manager(s, user_id, ev, scope_gid)
            if (ev.formation_mode or "admin_assign") not in EVENT_SELF_SIGNUP_MODES:
                abort_problem(422, "Sign-ups closed",
                              "Set the event to let players sign up first "
                              "(self-join, auto-assign, or sign-up pool).")
            if hidden_before_start(ev):
                abort_problem(409, "Event hidden", "Wait until the event starts to post sign-ups.")
            # Don't post a button nobody can use (web70a).
            shut = signups_closed(ev)
            if shut:
                abort_problem(409, "Sign-ups closed", shut,
                              extra={"code": "signups_closed"})
            channel_q = s.query(EventChannel).filter(
                EventChannel.event_id == event_id,
                EventChannel.kind == "announcements")
            if scope_gid is not None:
                # The clan's own channel, or the shared set it falls back to.
                channel_q = channel_q.filter(sa_or(EventChannel.group_id == scope_gid,
                                                   EventChannel.group_id.is_(None)))
            channel = channel_q.first()
            if not channel:
                abort_problem(422, "No Discord channel",
                              "Configure this event's Discord announcements "
                              "channel first (Event → Discord).")
            rep = _representative_player_id(s, event_id)
            if rep is None:
                abort_problem(422, "No players", "There are no players to route the post through yet.")
            payload = {
                "event_id": event_id,
                "event_name": ev.name,
                "formation_mode": ev.formation_mode,
                "description": ev.description or None,
                "ends_at": _ts(ev.ends_at),
                # When the button stops working — the event's start, or its end
                # when late sign-ups are allowed (web70a). Drives the post's
                # "Sign-ups close …" line.
                "signup_close_at": _ts(signup_close_at(ev)),
                # Nonce so repeated posts don't collide on the notification
                # queue's unique (type, player, group, data) index.
                "posted_at": int(_dt2.now().timestamp()),
            }
            if scope_gid is not None:
                # The sender posts to this clan's destination only.
                payload["only_group_id"] = scope_gid
            s.add(NotificationQueue(
                notification_type="event_signup_prompt",
                player_id=rep,
                group_id=ev.group_id,
                data=_json.dumps(payload),
                status="pending",
            ))
            s.add(AuditLog(
                actor_user_id=user_id, group_id=ev.group_id or scope_gid,
                event_id=ev.id,
                action="event.signup.message",
                target=f"web_events.{event_id}", before=None, after="posted",
            ))
            s.commit()

    await asyncio.to_thread(_apply)
    return private_no_store(jsonify({"ok": True}))


def _representative_player_id(s, event_id: int) -> int | None:
    """A player id to hang the notification_queue row on (player_id is NOT
    NULL; the event sender never uses it). Prefers a roster member, else any
    player."""
    row = (
        s.query(EventTeamMember.player_id)
        .join(EventTeam, EventTeam.id == EventTeamMember.team_id)
        .filter(EventTeam.event_id == event_id)
        .first()
    )
    if row:
        return row[0]
    row = s.query(Player.player_id).order_by(Player.player_id.asc()).first()
    return row[0] if row else None


@events_bp.delete("/events/<int:event_id>/signups/<int:player_id>")
async def remove_event_signup(event_id: int, player_id: int):
    """Admin withdraws a player from the pool (and any team placement)."""
    user_id = current_user_id()

    def _apply():
        from services.event_signup import remove_signup

        with db_session() as s:
            ev = _load_event_or_404(s, event_id)
            _assert_roster_open(ev)
            clan_id = _signup_clan_id(s, ev, player_id)
            _assert_clan_manager(s, user_id, ev, clan_id, roster=True)
            remove_signup(s, ev, player_id)
            s.add(AuditLog(
                actor_user_id=user_id, group_id=ev.group_id or clan_id,
                event_id=ev.id,
                action="event.signup.remove",
                target=f"web_events.{event_id}.player.{player_id}",
                before="signed_up", after=None,
            ))
            s.commit()

    await asyncio.to_thread(_apply)
    _bump(event_id)
    return private_no_store(jsonify({"ok": True}))
