"""Event templates — save an event's structure for public/private re-use.

The whole-event analogue of the task library ("Saving/Rerunning Events"
suggestion): admins of an event in any lifecycle state snapshot its
*structure* (config + tasks + bingo layout or Conquest map + team names) as a
named template, shared ``public`` (every clan's picker) or ``private`` (owning
group only),
and instantiate it later as a fresh standard draft.

  POST   /api/v1/events/{id}/save-template   { name, description?,
                                               visibility?, include_teams?,
                                               include_discord? }
         -> { id }                    (upserts per group by lower-cased name)
  GET    /api/v1/event-templates?query=&groupId=&page=  -> EventTemplateSummary[]
         (session + any group admin / superadmin; public ∪ own-group private;
          groupId switches to that group's own templates for management)
  GET    /api/v1/event-templates/{id}          -> EventTemplateDetail (+ preview)
  POST   /api/v1/event-templates/{id}/instantiate
         { group_id, name?, description?, starts_at?, ends_at?, include_teams?,
           include_discord? }
         -> { id, skipped_tasks, discord }  (a fresh draft; bumps times_used.
            discord = {applied, reason?, dropped} or null)
  PATCH  /api/v1/event-templates/{id}          { name?, description?, visibility? }
  DELETE /api/v1/event-templates/{id}          -> { ok }   (soft: active=false)

Semantics:
- Snapshots capture structure only — never dates, rosters, ledger/progress,
  scores, join codes or clan-vs-clan participants. Discord config is opt-in
  (``include_discord`` on save, suggestion #197): the host scope's server,
  channels, scheduled-event policy, ping roles and event-wide team channel
  settings go in a ``discord`` block. Instantiation applies it only when the
  new event lands on that same server (the group's linked guild, or one the
  caller may target), drops channels/roles the bot cache says are gone, and
  reports the outcome. Previews show counts, never ids (templates can be
  public). A
  clan_vs_clan event saves its team *names* and re-runs as a standard draft
  (clan bindings and invites are inherently per-run).
- Skill/Boss of the Week events save their race config (metric, ranking,
  bonus rules, format) and participation mode in a ``competition`` block.
  The managed race task, the individual race's roster team and the WOM
  linkage stay behind; instantiation re-validates the config and rebuilds
  the scaffold exactly as the create wizard does.
- Templates are owned by the event's host group (``ev.group_id``; NULL for
  global events = site-wide, superadmin-managed).
- Instantiation re-validates every task through ``validate_task_payload`` —
  item/NPC names can drift between save and re-run — and is lenient: tasks
  that no longer validate are skipped and reported, never a hard failure.
  Their bingo cells survive unbound (rebindable in the designer).
- The payload is versioned JSON (``EVENT_TEMPLATE_SCHEMA_VERSION``);
  ``_normalize_payload`` is the upgrade shim for older snapshots.
"""
from __future__ import annotations

from web_api.event_task_tabs import TabError as _TabError
from web_api.event_task_tabs import clean_tabs as _clean_tabs
from web_api.event_task_tabs import stored_tabs as _stored_tabs

import asyncio
import copy
import json
from datetime import timedelta

from quart import Blueprint, jsonify, request
from sqlalchemy import func
from sqlalchemy import or_ as sa_or

from db import (
    AuditLog,
    Event,
    EventBingoCell,
    EventTask,
    EventTeam,
    EventTemplate,
    EVENT_TASK_TYPES,
    EVENT_TASK_VISIBILITIES,
    EVENT_TEMPLATE_SCHEMA_VERSION,
    Group,
)
from web_api.common import ProblemException, abort_problem, db_session, private_no_store
from web_api.deps import (
    current_user_id,
    is_superadmin,
    json_body,
    load_user,
    manageable_guild_ids,
)
from web_api.routes.events import (
    _assert_event_admin,
    _bump,
    _dt,
    _load_event_or_404,
    _event_pings,
    _parse_ping_config,
    _sync_event_guilds,
    _ts,
)

event_templates_bp = Blueprint("v1_event_templates", __name__)

_PAGE_SIZE = 20
_CONQUEST_ART_KEYS = ("background_url", "bg_width", "bg_height", "shape_width", "shape_height")


# --------------------------------------------------------------------------- #
# Snapshot / instantiate core (pure session-level helpers, unit-testable)
# --------------------------------------------------------------------------- #
def _strip_bingo_auto(config):
    """Drop the bingo designer's task-instance marker from a config JSON
    string (same bookkeeping strip as ``save_task_to_library``)."""
    if not config:
        return None
    try:
        parsed = json.loads(config)
    except (TypeError, ValueError):
        return config
    if isinstance(parsed, dict) and parsed.pop("bingo_auto", None) is not None:
        return json.dumps(parsed) if parsed else None
    return config


def snapshot_event(s, ev: Event) -> dict:
    """The event's structure as a version-stamped payload dict.

    Bingo cells reference tasks by ``task_ref`` — the task's index in the
    payload's ``tasks`` list — so the snapshot carries no row ids.
    """
    from services.competition import COMPETITION_KINDS, COMPETITION_TASK_TYPE

    kind = getattr(ev, "kind", None) or "standard"
    tasks = (
        s.query(EventTask)
        .filter(EventTask.event_id == ev.id)
        .order_by(EventTask.id.asc())
        .all()
    )
    # SOTW/BOTW: the hidden race task carries the whole race config. It goes
    # in its own block — the generic task pipeline refuses managed tasks.
    race_task = None
    if kind in COMPETITION_KINDS:
        race_task = next((t for t in tasks if t.type == COMPETITION_TASK_TYPE), None)
        tasks = [t for t in tasks if t.type != COMPETITION_TASK_TYPE]
    ref_by_task_id: dict[int, int] = {}
    tasks_out = []
    for i, t in enumerate(tasks):
        ref_by_task_id[t.id] = i
        tasks_out.append({
            "type": t.type,
            "label": t.label,
            "target": t.target or None,
            "target_value": t.target_value,
            "points": int(t.points or 0),
            "requires_confirmation": bool(t.requires_confirmation),
            "visibility": t.visibility or "public",
            "config": _strip_bingo_auto(t.config),
            # Board-game tier (web44a): a board's tiles roll from these pools,
            # so a template that dropped it re-ran with every pool empty.
            "difficulty": getattr(t, "difficulty", None) or None,
            # web187a: the tab it shows under (keys travel with task_tabs).
            "tab": getattr(t, "tab", None) or None,
        })

    teams = (
        s.query(EventTeam)
        .filter(EventTeam.event_id == ev.id)
        .order_by(EventTeam.id.asc())
        .all()
    )
    teams_out = [{"name": tm.name} for tm in teams]

    competition = None
    if kind in COMPETITION_KINDS:
        race_config = _parse_json_col(race_task.config if race_task is not None else None) or {}
        participation = None
        if race_config.get("format") != "teams":
            # Individual race: the one roster team is scaffolding (rebuilt on
            # instantiate) and its auto_clan flag IS the participation mode.
            participation = ("whole_clan" if teams and getattr(teams[0], "auto_clan", False)
                             else "signup")
            teams_out = []
        competition = {"config": race_config, "participation": participation}

    bingo = None
    if ev.has_bingo:
        cells = (
            s.query(EventBingoCell)
            .filter(EventBingoCell.event_id == ev.id)
            .order_by(EventBingoCell.idx.asc())
            .all()
        )
        bingo = {
            "size": int(ev.board_size or 5),
            "cells": [
                {
                    "idx": c.idx,
                    "label": c.label,
                    "task_ref": ref_by_task_id.get(c.task_id),
                }
                for c in cells
            ],
        }

    conquest = (_snapshot_conquest(s, ev, ref_by_task_id,
                                   {tm.id: i for i, tm in enumerate(teams)})
                if kind == "conquest" else None)

    # The owning clan's clan-point payout (web114a) — config only, never the
    # award state. Other clans' payouts on a clan-vs-clan event stay behind:
    # instantiation always produces a standard event for the owning group.
    clan_points = None
    if ev.group_id:
        from db.models import EventPointConfig

        cfg_row = (
            s.query(EventPointConfig)
            .filter(EventPointConfig.event_id == ev.id,
                    EventPointConfig.group_id == ev.group_id)
            .first()
        )
        clan_points = _parse_json_col(cfg_row.config) if cfg_row is not None else None

    return {
        "version": EVENT_TEMPLATE_SCHEMA_VERSION,
        "event": {
            "description": ev.description or None,
            "formation_mode": ev.formation_mode or "admin_assign",
            "requires_confirmation": bool(ev.requires_confirmation),
            "submission_policy": ev.submission_policy or "all",
            "has_bingo": bool(ev.has_bingo),
            "board_size": int(ev.board_size or 5),
            "bonus_line_points": int(ev.bonus_line_points or 0),
            "bonus_blackout_points": int(ev.bonus_blackout_points or 0),
            "mode": getattr(ev, "mode", None) or "standard",
            # Game format (web43a) — preserved so a loot_sweep/board_game
            # template instantiates as that kind, not a flat standard event.
            "kind": getattr(ev, "kind", None) or "standard",
            # Organizer settings (audit): these were silently dropped, so a
            # monthly re-run shipped with the pot/leadership/verbosity OFF
            # while the organizer believed the template carried them.
            "buyins_enabled": bool(getattr(ev, "buyins_enabled", False)),
            "prize_config": _parse_json_col(getattr(ev, "prize_config", None)),
            "leadership_config": _parse_json_col(
                getattr(ev, "leadership_config", None)),
            "message_config": _parse_json_col(
                getattr(ev, "message_config", None)),
            # Recurring schedule (web82a): the RULE travels, never the
            # materialized windows — instantiation recompiles it against the
            # new run's dates, which is the whole point of "run our weekend
            # event again next month".
            "schedule": _parse_json_col(getattr(ev, "schedule_config", None)),
            # web187a: task tabs (names + on/off); each task carries its key.
            "task_tabs": {
                "enabled": bool(getattr(ev, "task_tabs_enabled", False)),
                "tabs": _stored_tabs(getattr(ev, "task_tabs", None)),
            },
            # Clan-point payout (web114a) — see above; None when unset.
            "clan_points": clan_points,
        },
        "tasks": tasks_out,
        "teams": teams_out,
        "bingo": bingo,
        # SOTW/BOTW race config + participation; None for every other kind.
        "competition": competition,
        # The Conquest map (regions, territories, rules, borders, hot zones,
        # settings, art); None for every other kind.
        "conquest": conquest,
        # Lightning rounds (web194a), as offsets from the event's start.
        "lightning": _lightning().to_template(s, ev, ref_by_task_id),
    }


def _lightning():
    from services import event_lightning

    return event_lightning


def _snapshot_conquest(s, ev: Event, ref_by_task_id: dict, ref_by_team_id: dict) -> dict:
    """The event's Conquest map as designed, in the shape ``validate_map``
    takes. Rules name their task by ``task_ref``, homes their team by
    ``home_team_ref`` (indexes into the payload's lists) and hot zones start
    ``offset_s`` after the event. Owners, defense, battles and holds are one
    run's state and stay behind."""
    from db.models import (
        ConquestEdge,
        ConquestHotZone,
        ConquestRegion,
        ConquestRule,
        ConquestTile,
    )
    from services.conquest import conquest_settings
    from services.conquest_engine import load_map

    def rows(model, *order):
        return s.query(model).filter(model.event_id == ev.id).order_by(*order).all()

    map_row = load_map(s, ev.id)
    settings = conquest_settings(map_row.settings if map_row is not None else None)
    # Only the "homes" mode's homes are the organiser's; "scattered" writes
    # each team's random start there when the event begins.
    keep_homes = settings["start_mode"] == "homes"

    rules: dict[int, list] = {}
    for r in rows(ConquestRule, ConquestRule.tile_id, ConquestRule.sort, ConquestRule.id):
        if r.task_id in ref_by_task_id:
            rules.setdefault(r.tile_id, []).append({
                "task_ref": ref_by_task_id[r.task_id], "troops": int(r.troops or 1),
                "once": bool(r.once), "phase": int(r.phase or 0)})
    regions = [{
        "key": f"r{r.id}", "name": r.name, "color": r.color, "bonus": float(r.bonus or 0),
        "label_x": r.label_x, "label_y": r.label_y, "shape": r.shape,
        "contested": bool(r.contested),
    } for r in rows(ConquestRegion, ConquestRegion.sort, ConquestRegion.id)]
    tiles = [{
        "key": f"t{t.id}", "label": t.label, "x": t.x, "y": t.y,
        "kind": t.kind or "normal", "value": float(t.value or 0),
        "region_key": f"r{t.region_id}" if t.region_id is not None else None,
        "icon_npc_id": t.icon_npc_id, "icon_item_id": t.icon_item_id, "shape": t.shape,
        "max_defense": t.max_defense, "garrison": t.garrison,
        "home_team_ref": ref_by_team_id.get(t.home_team_id) if keep_homes else None,
        "rules": rules.get(t.id, []),
    } for t in rows(ConquestTile, ConquestTile.idx, ConquestTile.id)]
    hotzones = []
    if ev.starts_at is not None:
        for z in rows(ConquestHotZone, ConquestHotZone.starts_at, ConquestHotZone.id):
            hotzones.append({
                "region_key": f"r{z.region_id}",
                "offset_s": int((z.starts_at - ev.starts_at).total_seconds()),
                "hours": (z.ends_at - z.starts_at).total_seconds() / 3600})
    return {
        "settings": settings,
        "preset": map_row.preset if map_row is not None else None,
        "art": {k: getattr(map_row, k, None) for k in _CONQUEST_ART_KEYS},
        "regions": regions, "tiles": tiles,
        "edges": [[f"t{e.tile_a_id}", f"t{e.tile_b_id}"]
                  for e in rows(ConquestEdge, ConquestEdge.id)],
        "hotzones": hotzones,
    }


def _parse_json_col(raw) -> dict | None:
    """Parsed dict from a JSON text column (None for empty/corrupt/non-dict)."""
    if isinstance(raw, dict):
        return raw
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _normalize_payload(raw: str) -> dict:
    """Parse a stored payload and upgrade it to the current schema version.

    v1 is the only shape so far; when the snapshot changes, bump
    ``EVENT_TEMPLATE_SCHEMA_VERSION`` and add an upgrade step here so old
    templates keep instantiating.
    """
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        payload = None
    if not isinstance(payload, dict) or not isinstance(payload.get("tasks"), list):
        abort_problem(500, "Template unreadable", "Stored template payload is corrupt.")
    version = payload.get("version")
    if version != EVENT_TEMPLATE_SCHEMA_VERSION:
        abort_problem(
            500, "Template version unsupported",
            f"Template payload version {version!r} has no upgrade path.",
        )
    return payload


def instantiate_template(
    s,
    payload: dict,
    *,
    group_id: int | None,
    name: str,
    description,
    starts_at,
    ends_at,
    include_teams: bool,
    superadmin: bool = False,
    user_id: int | None = None,
) -> tuple[Event, list[dict]]:
    """Materialize a payload as a fresh draft event (preserving its ``kind``).

    Returns ``(event, skipped_tasks)`` — tasks that no longer validate
    (renamed items/NPCs, tightened rules) are skipped and reported instead of
    failing the whole instantiation; their bingo cells survive unbound.
    """
    from db import EVENT_KINDS
    from services.event_types import is_event_type_creatable
    from web_api.routes.event_task_validation import validate_task_payload

    spec = payload.get("event") or {}
    # Preserve the templated game format, but a restricted kind (loot_sweep is
    # admin_only until launch) still respects the create gate for this viewer.
    kind = spec.get("kind") or "standard"
    if kind not in EVENT_KINDS:
        kind = "standard"
    from services.competition import COMPETITION_KINDS, COMPETITION_TASK_TYPE

    is_competition = kind in COMPETITION_KINDS
    if kind != "standard" and not is_event_type_creatable(
        s, kind, is_superadmin=superadmin, group_id=group_id
    ):
        abort_problem(
            403, "Event type unavailable",
            f"This template creates a '{kind}' event, which isn't enabled for "
            "you yet. Ask a site admin to enable it or add your clan to its "
            "test list.",
        )

    # Group events default their Discord destination to the group's linked
    # guild, exactly like POST /events.
    discord_guild_id = None
    if group_id:
        group = s.query(Group).filter(Group.group_id == group_id).first()
        if group and group.guild_id:
            discord_guild_id = str(group.guild_id)

    ev = Event(
        group_id=group_id,
        name=name,
        description=description if description is not None else (spec.get("description") or None),
        status="draft",
        starts_at=starts_at,
        ends_at=ends_at,
        has_bingo=False,  # set below once cells exist
        formation_mode=spec.get("formation_mode") or "admin_assign",
        requires_confirmation=bool(spec.get("requires_confirmation")),
        submission_policy=spec.get("submission_policy") or "all",
        join_code=None,  # per-run secret, never templated
        discord_guild_id=discord_guild_id,
        kind=kind,  # preserve the templated game format (web43a)
        mode="standard",  # clan bindings/invites are per-run (CvC resets)
        discord_event_policy="on_activate",
        ping_config=None,
        board_size=int(spec.get("board_size") or 5),
        bonus_line_points=int(spec.get("bonus_line_points") or 0),
        bonus_blackout_points=int(spec.get("bonus_blackout_points") or 0),
        # Organizer settings carried by the template (audit) — absent on old
        # (pre-carry) templates, so each falls back to the create default.
        buyins_enabled=bool(spec.get("buyins_enabled")),
    )
    for json_key in ("prize_config", "leadership_config", "message_config"):
        value = spec.get(json_key)
        if isinstance(value, dict):
            setattr(ev, json_key, json.dumps(value))
    # web187a: task tabs, revalidated (an old or hand-edited template with a
    # bad list simply has none).
    tab_spec = spec.get("task_tabs") if isinstance(spec.get("task_tabs"), dict) else {}
    try:
        tabs = _clean_tabs(tab_spec.get("tabs"))
    except _TabError:
        tabs = []
    if tabs:
        ev.task_tabs = json.dumps(tabs)
        ev.task_tabs_enabled = bool(tab_spec.get("enabled"))
    tab_keys = {t["key"] for t in tabs}
    s.add(ev)
    s.flush()

    # Clan-point payout (web114a), for the owning group only. Stored as
    # captured: every read re-validates it (effective_points_config), and a
    # clan whose points system has since lapsed simply can't pay out.
    clan_points = spec.get("clan_points")
    if group_id and isinstance(clan_points, dict):
        from db.models import EventPointConfig

        s.add(EventPointConfig(event_id=ev.id, group_id=group_id, status="pending",
                               config=json.dumps(clan_points)))

    # Recurring schedule (web82a) — recompiled against THIS run's dates. A
    # template whose schedule no longer fits (dates too short for a single
    # window, or none supplied) instantiates as a continuous event rather
    # than failing the whole run; the organizer can re-add it in the manager.
    schedule = spec.get("schedule")
    if isinstance(schedule, dict) and schedule.get("rule") and starts_at and ends_at:
        from services.event_schedule import ScheduleError, apply_schedule, validate_config

        try:
            apply_schedule(s, ev, validate_config(schedule))
            s.flush()
        except ScheduleError:
            ev.schedule_config = None

    # Tasks — lenient revalidation; local payload index -> new row id.
    skipped: list[dict] = []
    task_id_by_ref: dict[int, int] = {}
    for i, t in enumerate(payload.get("tasks") or []):
        label = (str(t.get("label") or "")).strip()
        ttype = t.get("type")
        if ttype == COMPETITION_TASK_TYPE:
            continue  # managed race task — rebuilt from the competition block
        if ttype not in EVENT_TASK_TYPES or not label:
            skipped.append({"index": i, "label": label or "(unnamed)",
                            "reason": "Unknown task type." if label else "Missing label."})
            continue
        try:
            normalized = validate_task_payload(s, {
                "type": ttype,
                "target": t.get("target"),
                "target_value": t.get("target_value"),
                "config": t.get("config"),
            })
        except ProblemException as exc:
            skipped.append({"index": i, "label": label,
                            "reason": exc.detail or exc.title})
            continue
        points = t.get("points")
        visibility = t.get("visibility")
        task = EventTask(
            event_id=ev.id,
            type=ttype,
            label=label[:255],
            target=normalized["target"],
            target_value=normalized["target_value"],
            points=points if isinstance(points, int) and not isinstance(points, bool) and points >= 0 else 0,
            requires_confirmation=bool(t.get("requires_confirmation")),
            visibility=visibility if visibility in EVENT_TASK_VISIBILITIES else "public",
            config=normalized["config"],
            difficulty=(t.get("difficulty")
                        if t.get("difficulty") in ("air", "water", "earth", "fire") else None),
            tab=t.get("tab") if t.get("tab") in tab_keys else None,
        )
        s.add(task)
        s.flush()
        task_id_by_ref[i] = task.id

    # Bingo board — cells whose task was skipped stay as labeled, unbound
    # cells (rebindable in the designer), NOT silently free spaces.
    bingo = payload.get("bingo")
    if spec.get("has_bingo") and isinstance(bingo, dict) and isinstance(bingo.get("cells"), list):
        for cell in bingo["cells"]:
            idx = cell.get("idx")
            if not isinstance(idx, int) or isinstance(idx, bool) or idx < 0:
                continue
            ref = cell.get("task_ref")
            s.add(EventBingoCell(
                event_id=ev.id,
                idx=idx,
                label=(str(cell.get("label") or "") or "Free space")[:255],
                task_id=task_id_by_ref.get(ref) if isinstance(ref, int) else None,
            ))
        ev.has_bingo = True
        size = bingo.get("size")
        if isinstance(size, int) and not isinstance(size, bool) and size > 0:
            ev.board_size = size
        # No free-cell grants here — a fresh draft is not live; activation
        # (event_lifecycle) grants free cells exactly as for hand-built events.

    team_race = True
    if is_competition:
        team_race = _instantiate_competition(s, ev, kind, payload.get("competition"), skipped)

    # An individual race has exactly one roster (the scaffold's) — never
    # extra teams from the payload.
    team_by_ref: dict[int, EventTeam] = {}
    if include_teams and team_race:
        for i, team in enumerate(payload.get("teams") or []):
            tname = (str(team.get("name") or "")).strip()
            if tname:
                team_by_ref[i] = EventTeam(event_id=ev.id, name=tname[:80], score=0)
                s.add(team_by_ref[i])

    if kind == "conquest" and isinstance(payload.get("conquest"), dict):
        s.flush()  # home territories need the team ids
        _instantiate_conquest(s, ev, payload["conquest"], task_id_by_ref,
                              {i: tm.id for i, tm in team_by_ref.items()}, skipped,
                              user_id=user_id)

    rounds = payload.get("lightning") or []
    if rounds:
        s.flush()
        ranking = None
        if is_competition:
            race = payload.get("competition")
            ranking = _lightning().ranking_mode_of(
                race.get("config") if isinstance(race, dict) else None)
        lost = _lightning().from_template(s, ev, rounds, task_id_by_ref,
                                          ranking_mode=ranking, user_id=user_id)
        if lost:
            skipped.append({
                "index": -3, "label": "Lightning rounds",
                "reason": f"{lost} of {len(rounds)} didn't fit the new dates or tasks and "
                          "were left out. Plan them again in the event manager."})

    return ev, skipped


def _instantiate_conquest(s, ev: Event, spec: dict, task_id_by_ref: dict,
                          team_id_by_ref: dict, skipped: list[dict], *, user_id) -> None:
    """Rebuild a template's Conquest map through the designer's own validation
    and write. Rules whose task was skipped go with it; hot zones move to this
    run's dates, and ones that fall outside them are left out and reported."""
    from services.conquest import conquest_settings, validate_map
    from services.conquest_engine import ensure_map
    from web_api.routes.event_conquest import _write_map

    tiles = []
    for t in spec.get("tiles") or []:
        rules = [{"task_id": task_id_by_ref[r.get("task_ref")], "troops": r.get("troops"),
                  "once": r.get("once"), "phase": r.get("phase")}
                 for r in t.get("rules") or [] if r.get("task_ref") in task_id_by_ref]
        tiles.append({**t, "rules": rules,
                      "home_team_id": team_id_by_ref.get(t.get("home_team_ref"))})

    saved_zones = spec.get("hotzones") or []
    zones = []
    if ev.starts_at is not None:
        for z in saved_zones:
            start = ev.starts_at + timedelta(seconds=int(z.get("offset_s") or 0))
            if start >= ev.starts_at and (ev.ends_at is None or start < ev.ends_at):
                zones.append({"region_key": z.get("region_key"),
                              "starts_at": start.timestamp(), "hours": z.get("hours")})
    lost = len(saved_zones) - len(zones)
    if lost:
        skipped.append({
            "index": -2, "label": "Hot zones",
            "reason": (f"{lost} of {len(saved_zones)} fall outside the new dates and were "
                       "left out." if ev.starts_at is not None else
                       "They need a start date, so they were left out.")
                      + " Plan them in the map designer."})

    clean, errors = validate_map({"regions": spec.get("regions"), "tiles": tiles,
                                  "edges": spec.get("edges"), "hotzones": zones})
    if errors:
        abort_problem(422, "Map no longer valid", " ".join(errors[:5]))
    map_row = ensure_map(s, ev.id)
    map_row.settings = json.dumps(conquest_settings(spec.get("settings")))
    art = spec.get("art") if isinstance(spec.get("art"), dict) else {}
    for key in _CONQUEST_ART_KEYS:
        setattr(map_row, key, art.get(key))
    _write_map(s, ev, user_id, clean, preset=spec.get("preset"))


def _instantiate_competition(s, ev: Event, kind: str, spec, skipped: list[dict]) -> bool:
    """Rebuild a SOTW/BOTW scaffold from a template's ``competition`` block.

    The config is re-validated (NPC/pet names can drift between save and
    re-run). One that no longer validates falls back to the wizard's empty
    placeholder — the activation blockers refuse it until the organiser
    re-picks — and is reported in ``skipped`` instead of failing the run.
    Returns True for a team race (the payload's teams are the competitors).
    """
    from services.competition_setup import (
        PARTICIPATION_MODES,
        RACE_FORMATS,
        ensure_competition_scaffold,
    )
    from web_api.routes.event_task_validation import validated_competition_config

    spec = spec if isinstance(spec, dict) else {}
    raw = spec.get("config") if isinstance(spec.get("config"), dict) else {}
    race_format = raw.get("format") if raw.get("format") in RACE_FORMATS else "individual"
    cfg = {"kind": "competition", "metric_kind": "skill" if kind == "sotw" else "boss",
           "format": race_format}
    if raw.get("skill") or raw.get("npcs"):
        try:
            # deepcopy: the validator pops passthrough keys off its input.
            cfg = validated_competition_config(s, kind, copy.deepcopy(raw))
        except ProblemException as exc:
            skipped.append({
                "index": -1, "label": "Competition settings",
                "reason": f"{exc.detail or exc.title} Re-pick them in the "
                          "event's Competition settings.",
            })
    participation = spec.get("participation")
    if participation not in PARTICIPATION_MODES:
        participation = None
    ensure_competition_scaffold(s, ev, cfg, participation)
    return cfg.get("format") == "teams"


# --------------------------------------------------------------------------- #
# Auth / serialization helpers
# --------------------------------------------------------------------------- #
# --------------------------------------------------------------------------- #
# Optional Discord settings (suggestion #197)
# --------------------------------------------------------------------------- #
_TEAM_DISCORD_KEYS = ("channels_enabled", "roles_enabled", "voice_enabled",
                      "forum_channel_id", "category_channel_id", "retention",
                      "captain_config")


def snapshot_discord(s, ev: Event) -> dict | None:
    """The host scope's Discord settings, or None when the event posts
    nowhere. Per-clan scopes (clan-vs-clan) and per-team switches stay
    behind: both belong to one run's participants."""
    from db import EventChannel
    from services.event_team_discord import effective_team_discord_config

    guild_id = str(ev.discord_guild_id) if ev.discord_guild_id else None
    if not guild_id:
        return None
    rows = (s.query(EventChannel)
            .filter(EventChannel.event_id == ev.id)
            .all())
    channels = {r.kind: str(r.channel_id) for r in rows
                if r.channel_id and (getattr(r, "group_id", None) or None) is None}
    team = effective_team_discord_config(getattr(ev, "team_discord_config", None))
    return {
        "guild_id": guild_id,
        "channels": channels,
        "discord_event_policy": getattr(ev, "discord_event_policy", None) or "on_activate",
        "discord_event_lead": getattr(ev, "discord_event_lead", None),
        "pings": _event_pings(ev),
        "team": {k: team.get(k) for k in _TEAM_DISCORD_KEYS},
    }


def discord_preview(spec) -> dict | None:
    """What a template's Discord block holds, without any ids."""
    if not isinstance(spec, dict) or not spec.get("guild_id"):
        return None
    team = spec.get("team") or {}
    return {
        "channels": len(spec.get("channels") or {}),
        "pings": sum(len(v or []) for v in (spec.get("pings") or {}).values()),
        "team_channels": bool(team.get("channels_enabled") or team.get("roles_enabled")
                              or team.get("voice_enabled")),
    }


def apply_template_discord(s, ev: Event, spec, *, user_id: int) -> dict | None:
    """Apply a template's Discord block to a freshly instantiated draft.

    Returns a report for the UI: ``{"applied": bool, "reason"?: str,
    "dropped": int}``, or None when the template carries no Discord block.
    Never raises for stale data; a server the caller can't post to skips the
    whole block, a channel or role the warm bot cache no longer lists is
    dropped (a cold cache keeps everything, like the manual-id PUT path).
    """
    if not isinstance(spec, dict) or not spec.get("guild_id"):
        return None
    from db import (
        EVENT_CHANNEL_KINDS,
        EVENT_DISCORD_POLICIES,
        EVENT_TEAM_DISCORD_RETENTIONS,
        EventChannel,
    )
    from services.event_team_discord import config_enabled, effective_team_discord_config
    from web_api.routes.event_discord import (
        _assert_can_target_guild,
        _guild_channels,
        _guild_roles,
        _request_channel_refresh,
    )

    guild_id = str(spec["guild_id"]).strip()
    if not guild_id.isdigit():
        return {"applied": False, "reason": "The saved server id is invalid.", "dropped": 0}
    if str(ev.discord_guild_id or "") != guild_id:
        try:
            _assert_can_target_guild(s, user_id, guild_id)
        except ProblemException:
            return {"applied": False, "dropped": 0,
                    "reason": "The saved settings are for a Discord server you can't post to."}
        ev.discord_guild_id = guild_id

    cached_channels = _guild_channels(guild_id)
    if cached_channels is None:
        _request_channel_refresh(guild_id)
    known = ({str(c.get("id")): c for c in cached_channels}
             if cached_channels is not None else None)

    def _channel_ok(cid, *types) -> bool:
        if known is None:
            return True
        entry = known.get(str(cid))
        if entry is None:
            return False
        return entry.get("type") in types if types else entry.get("type") != "forum"

    dropped = 0
    for kind, cid in (spec.get("channels") or {}).items():
        cid = str(cid or "").strip()
        if kind not in EVENT_CHANNEL_KINDS or not cid.isdigit():
            continue
        if not _channel_ok(cid):
            dropped += 1
            continue
        s.add(EventChannel(event_id=ev.id, kind=kind, channel_id=cid, group_id=None))

    policy = spec.get("discord_event_policy")
    if policy in EVENT_DISCORD_POLICIES:
        ev.discord_event_policy = policy
    lead = spec.get("discord_event_lead")
    if isinstance(lead, int) and not isinstance(lead, bool) and 5 <= lead <= 10080:
        ev.discord_event_lead = lead

    pings = spec.get("pings")
    if isinstance(pings, dict) and pings:
        roles = _guild_roles(guild_id)
        role_ids = {str(r.get("id")) for r in roles} if roles is not None else None
        kept = {}
        for key, ids in pings.items():
            ids = [str(i) for i in (ids or []) if role_ids is None or str(i) in role_ids]
            dropped += len(pings.get(key) or []) - len(ids)
            if ids:
                kept[key] = ids
        try:
            ev.ping_config = _parse_ping_config(kept)
        except ProblemException:
            ev.ping_config = None

    team_spec = spec.get("team")
    if isinstance(team_spec, dict):
        team = effective_team_discord_config(None)
        for key in ("channels_enabled", "roles_enabled", "voice_enabled", "captain_config"):
            if isinstance(team_spec.get(key), bool):
                team[key] = team_spec[key]
        if team_spec.get("retention") in EVENT_TEAM_DISCORD_RETENTIONS:
            team["retention"] = team_spec["retention"]
        for key, kind in (("forum_channel_id", "forum"), ("category_channel_id", "category")):
            cid = str(team_spec.get(key) or "").strip()
            if cid.isdigit():
                if _channel_ok(cid, kind):
                    team[key] = cid
                else:
                    dropped += 1
        if (ev.formation_mode or "") == "solo" and config_enabled(team):
            for key in ("channels_enabled", "roles_enabled", "voice_enabled"):
                team[key] = False
        ev.team_discord_config = json.dumps(team)

    return {"applied": True, "dropped": dropped}


def _viewer_admin_group_ids(s, user_id: int) -> set[int]:
    """Group ids the user administers (web grants ∪ MANAGE_GUILD on linked
    guilds) — lazy import so this module stays importable under the pytest
    conftest stubs (same reason event_admin lazy-loads the engine)."""
    from web_api.routes.event_admin import _admin_group_ids

    return _admin_group_ids(s, user_id, manageable_guild_ids(user_id))


def _can_view_template(tmpl: EventTemplate, *, superadmin: bool, admin_gids: set[int]) -> bool:
    if superadmin:
        return True
    if tmpl.visibility == "public" or tmpl.group_id is None:
        # group_id NULL rows come from global events — always shareable.
        return tmpl.visibility == "public"
    return tmpl.group_id in admin_gids


def _assert_template_owner(s, user_id: int, tmpl: EventTemplate) -> None:
    """Mutations (rename / re-scope / delete): owning group's admins, or
    superadmin for site-wide (group_id NULL) templates."""
    user = load_user(s, user_id)
    if is_superadmin(user):
        return
    if tmpl.group_id is not None and tmpl.group_id in _viewer_admin_group_ids(s, user_id):
        return
    abort_problem(403, "Forbidden", "Only the owning clan's admins can manage this template.")


def _summary(tmpl: EventTemplate) -> dict:
    return {
        "id": tmpl.id,
        "name": tmpl.name,
        "description": tmpl.description,
        "source_event_id": tmpl.source_event_id,
        "group_id": tmpl.group_id,
        "visibility": tmpl.visibility or "private",
        "mode": tmpl.mode or "standard",
        "has_bingo": bool(tmpl.has_bingo),
        "board_size": int(tmpl.board_size or 5),
        "task_count": int(tmpl.task_count or 0),
        "team_count": int(tmpl.team_count or 0),
        "times_used": int(tmpl.times_used or 0),
        "created_at": _ts(tmpl.created_at),
        "updated_at": _ts(tmpl.updated_at),
    }


def _detail(tmpl: EventTemplate) -> dict:
    base = _summary(tmpl)
    payload = _normalize_payload(tmpl.payload)
    spec = payload.get("event") or {}
    base["preview"] = {
        "description": spec.get("description"),
        "formation_mode": spec.get("formation_mode") or "admin_assign",
        "requires_confirmation": bool(spec.get("requires_confirmation")),
        "submission_policy": spec.get("submission_policy") or "all",
        "bonus_line_points": int(spec.get("bonus_line_points") or 0),
        "bonus_blackout_points": int(spec.get("bonus_blackout_points") or 0),
        "tasks": [
            {
                "type": t.get("type"),
                "label": t.get("label"),
                "target": t.get("target"),
                "target_value": t.get("target_value"),
                "points": int(t.get("points") or 0),
            }
            for t in payload.get("tasks") or []
        ],
        "teams": [t.get("name") for t in payload.get("teams") or [] if t.get("name")],
        "kind": spec.get("kind") or "standard",
        # SOTW/BOTW race config (metric, ranking, bonus rules); None otherwise.
        "competition": payload.get("competition"),
        # Saved Discord settings (#197) as counts only; None when not saved.
        "discord": discord_preview(payload.get("discord")),
    }
    return base


def _clean_template_name(body: dict, *, required: bool) -> str | None:
    if "name" not in body and not required:
        return None
    name = (str(body.get("name") or "")).strip()
    if not (1 <= len(name) <= 120):
        abort_problem(422, "Invalid name", "Template name must be 1–120 characters.")
    return name


def _clean_template_visibility(body: dict, default: str | None) -> str | None:
    if "visibility" not in body:
        return default
    visibility = body.get("visibility")
    if visibility not in EVENT_TASK_VISIBILITIES:
        abort_problem(
            422, "Invalid visibility",
            f"visibility must be one of {list(EVENT_TASK_VISIBILITIES)}.",
        )
    return visibility


def _load_template_or_404(s, template_id: int) -> EventTemplate:
    tmpl = (
        s.query(EventTemplate)
        .filter(EventTemplate.id == template_id, EventTemplate.active.is_(True))
        .first()
    )
    if tmpl is None:
        abort_problem(404, "Template not found", f"No event template {template_id}.")
    return tmpl


# --------------------------------------------------------------------------- #
# Routes
# --------------------------------------------------------------------------- #
@event_templates_bp.post("/events/<int:event_id>/save-template")
async def save_event_template(event_id: int):
    """Snapshot an event as a template (any lifecycle state). Upserts per
    owning group by lower-cased name — re-saving a same-named template
    updates it instead of duplicating (task-library semantics)."""
    user_id = current_user_id()
    body = await json_body()
    name = _clean_template_name(body, required=True)
    visibility = _clean_template_visibility(body, default="private")
    include_teams = bool(body.get("include_teams", True))
    include_discord = body.get("include_discord", False)
    if not isinstance(include_discord, bool):
        abort_problem(422, "Invalid include_discord", "include_discord must be a boolean.")
    description = body.get("description")
    if description is not None and not isinstance(description, str):
        abort_problem(422, "Invalid description", "description must be a string or null.")

    def _apply():
        with db_session() as s:
            ev = _load_event_or_404(s, event_id)
            _assert_event_admin(s, user_id, ev)
            payload = snapshot_event(s, ev)
            if not include_teams:
                payload["teams"] = []
            if include_discord:
                payload["discord"] = snapshot_discord(s, ev)

            group_match = (
                EventTemplate.group_id == ev.group_id
                if ev.group_id is not None
                else EventTemplate.group_id.is_(None)
            )
            tmpl = (
                s.query(EventTemplate)
                .filter(group_match, func.lower(EventTemplate.name) == name.lower())
                .first()
            )
            created = tmpl is None
            if created:
                tmpl = EventTemplate(name=name, group_id=ev.group_id)
                s.add(tmpl)
            tmpl.name = name
            tmpl.description = (description or "").strip() or None
            tmpl.source_event_id = ev.id
            tmpl.created_by_user_id = user_id
            tmpl.visibility = visibility
            tmpl.mode = payload["event"]["mode"]
            tmpl.has_bingo = payload["event"]["has_bingo"]
            tmpl.board_size = payload["event"]["board_size"]
            tmpl.task_count = len(payload["tasks"])
            tmpl.team_count = len(payload["teams"])
            tmpl.schema_version = EVENT_TEMPLATE_SCHEMA_VERSION
            tmpl.payload = json.dumps(payload)
            tmpl.active = True
            s.flush()

            s.add(AuditLog(
                actor_user_id=user_id,
                group_id=ev.group_id,
                action="event.template.save",
                target=f"web_event_templates.{tmpl.id}",
                before=None,
                after=json.dumps({
                    "event_id": ev.id, "name": name, "visibility": visibility,
                    "tasks": tmpl.task_count, "teams": tmpl.team_count,
                    "created": created, "discord": bool(payload.get("discord")),
                }),
            ))
            s.commit()
            return tmpl.id

    tmpl_id = await asyncio.to_thread(_apply)
    return jsonify({"id": tmpl_id})


@event_templates_bp.get("/event-templates")
async def list_event_templates():
    """Picker/management list. Default: public rows ∪ the caller's own
    groups' private rows. ``groupId=`` narrows to that group's own templates
    (management view — requires admin of that group)."""
    user_id = current_user_id()
    query = (request.args.get("query") or "").strip()
    group_filter = request.args.get("groupId")
    try:
        page = max(int(request.args.get("page") or 1), 1)
    except (TypeError, ValueError):
        page = 1
    if group_filter is not None:
        try:
            group_filter = int(group_filter)
        except (TypeError, ValueError):
            abort_problem(422, "Invalid groupId", "groupId must be an integer.")

    def _load():
        with db_session() as s:
            user = load_user(s, user_id)
            superadmin = is_superadmin(user)
            admin_gids: set[int] = set()
            if not superadmin:
                admin_gids = _viewer_admin_group_ids(s, user_id)
                if not admin_gids:
                    abort_problem(403, "Forbidden", "Event admins only.")
            if (group_filter is not None and not superadmin
                    and group_filter not in admin_gids):
                abort_problem(403, "Forbidden", "You do not administer that group.")
            q = s.query(EventTemplate).filter(EventTemplate.active.is_(True))
            if group_filter is not None:
                q = q.filter(EventTemplate.group_id == group_filter)
            elif not superadmin:
                q = q.filter(sa_or(
                    EventTemplate.visibility == "public",
                    EventTemplate.group_id.in_(sorted(admin_gids)),
                ))
            if query:
                like = f"%{query}%"
                q = q.filter(EventTemplate.name.like(like)
                             | EventTemplate.description.like(like))
            rows = (
                q.order_by(EventTemplate.times_used.desc(), EventTemplate.name.asc())
                .offset((page - 1) * _PAGE_SIZE)
                .limit(_PAGE_SIZE)
                .all()
            )
            return [_summary(r) for r in rows]

    payload = await asyncio.to_thread(_load)
    return private_no_store(jsonify(payload))


@event_templates_bp.get("/event-templates/<int:template_id>")
async def get_event_template(template_id: int):
    """Template detail + preview (task list, team names) for the picker."""
    user_id = current_user_id()

    def _load():
        with db_session() as s:
            tmpl = _load_template_or_404(s, template_id)
            user = load_user(s, user_id)
            superadmin = is_superadmin(user)
            admin_gids = set() if superadmin else _viewer_admin_group_ids(s, user_id)
            if not _can_view_template(tmpl, superadmin=superadmin, admin_gids=admin_gids):
                abort_problem(404, "Template not found", f"No event template {template_id}.")
            return _detail(tmpl)

    payload = await asyncio.to_thread(_load)
    return private_no_store(jsonify(payload))


@event_templates_bp.post("/event-templates/<int:template_id>/instantiate")
async def instantiate_event_template(template_id: int):
    """Create a fresh draft event from a template. The caller must be able to
    *see* the template and must pass the exact create-event gate (group admin
    + events entitlement; superadmin for global) on the TARGET group."""
    user_id = current_user_id()
    body = await json_body()
    group_id = body.get("group_id")
    if group_id is not None and not isinstance(group_id, int):
        abort_problem(422, "Invalid group_id", "'group_id' must be an integer or null.")
    name = _clean_template_name(body, required=False)
    include_teams = bool(body.get("include_teams", True))
    include_discord = body.get("include_discord", True)
    if not isinstance(include_discord, bool):
        abort_problem(422, "Invalid include_discord", "include_discord must be a boolean.")
    description = body.get("description")
    if description is not None and not isinstance(description, str):
        abort_problem(422, "Invalid description", "description must be a string or null.")

    def _apply():
        with db_session() as s:
            tmpl = _load_template_or_404(s, template_id)
            user = load_user(s, user_id)
            superadmin = is_superadmin(user)
            admin_gids = set() if superadmin else _viewer_admin_group_ids(s, user_id)
            if not _can_view_template(tmpl, superadmin=superadmin, admin_gids=admin_gids):
                abort_problem(404, "Template not found", f"No event template {template_id}.")
            # Same gate as POST /events on the target group.
            _assert_event_admin(s, user_id, group_id)

            payload = _normalize_payload(tmpl.payload)
            ev, skipped = instantiate_template(
                s,
                payload,
                group_id=group_id,
                name=name or tmpl.name,
                description=description,
                starts_at=_dt(body.get("starts_at")),
                ends_at=_dt(body.get("ends_at")),
                include_teams=include_teams,
                superadmin=superadmin,
                user_id=user_id,
            )
            tmpl.times_used = int(tmpl.times_used or 0) + 1
            discord = (apply_template_discord(s, ev, payload.get("discord"), user_id=user_id)
                       if include_discord else None)
            if discord and discord.get("applied"):
                s.flush()
                from services.event_team_discord import sync_event_team_discord

                sync_event_team_discord(s, ev)
            if ev.discord_guild_id:
                # Desired-state rows for the scheduled-event mirror — a no-op
                # for on_activate drafts, kept for parity with POST /events.
                _sync_event_guilds(s, ev)

            s.add(AuditLog(
                actor_user_id=user_id,
                group_id=group_id,
                action="event.template.instantiate",
                target=f"web_events.{ev.id}",
                before=None,
                after=json.dumps({
                    "template_id": tmpl.id, "name": ev.name,
                    "skipped_tasks": len(skipped), "discord": discord,
                }),
            ))
            s.commit()
            return ev.id, skipped, discord

    ev_id, skipped, discord = await asyncio.to_thread(_apply)
    _bump(ev_id)
    return jsonify({"id": ev_id, "skipped_tasks": skipped, "discord": discord})


@event_templates_bp.patch("/event-templates/<int:template_id>")
async def update_event_template(template_id: int):
    """Rename / re-describe / re-scope (visibility) a template."""
    user_id = current_user_id()
    body = await json_body()
    name = _clean_template_name(body, required=False)
    visibility = _clean_template_visibility(body, default=None)
    description = body.get("description") if "description" in body else False  # False = absent
    if description not in (False, None) and not isinstance(description, str):
        abort_problem(422, "Invalid description", "description must be a string or null.")

    def _apply():
        with db_session() as s:
            tmpl = _load_template_or_404(s, template_id)
            _assert_template_owner(s, user_id, tmpl)
            before = {"name": tmpl.name, "visibility": tmpl.visibility,
                      "description": tmpl.description}
            if name is not None:
                tmpl.name = name
            if visibility is not None:
                tmpl.visibility = visibility
            if description is not False:
                tmpl.description = (description or "").strip() or None
            after = {"name": tmpl.name, "visibility": tmpl.visibility,
                     "description": tmpl.description}
            if after == before:
                return _summary(tmpl)
            s.add(AuditLog(
                actor_user_id=user_id,
                group_id=tmpl.group_id,
                action="event.template.update",
                target=f"web_event_templates.{tmpl.id}",
                before=json.dumps(before),
                after=json.dumps(after),
            ))
            s.commit()
            return _summary(tmpl)

    payload = await asyncio.to_thread(_apply)
    return private_no_store(jsonify(payload))


@event_templates_bp.delete("/event-templates/<int:template_id>")
async def delete_event_template(template_id: int):
    """Soft-delete (active=false) — instantiated events are untouched."""
    user_id = current_user_id()

    def _apply():
        with db_session() as s:
            tmpl = _load_template_or_404(s, template_id)
            _assert_template_owner(s, user_id, tmpl)
            tmpl.active = False
            s.add(AuditLog(
                actor_user_id=user_id,
                group_id=tmpl.group_id,
                action="event.template.delete",
                target=f"web_event_templates.{tmpl.id}",
                before=json.dumps({"name": tmpl.name, "visibility": tmpl.visibility}),
                after=None,
            ))
            s.commit()

    await asyncio.to_thread(_apply)
    return jsonify({"ok": True})
