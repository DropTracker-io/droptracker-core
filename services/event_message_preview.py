"""What an event's Discord messages would say, for the message editor's preview
(suggestion #312).

The editor used to fill every placeholder with one fixed example, so a points
race previewed as "Zulrah — most kills gained wins". This builds the same
payloads the senders enqueue, from the event as it is saved now, and runs them
through the same :func:`services.event_message_layouts.notification_context`.

Some things aren't known until they happen (who leads, who earned a bonus).
Those are filled with stand-ins worded for THIS event, and reported in
``example`` so the editor can label them. A value of None means the message
goes out without that line.

Read-only: nothing here writes, enqueues or publishes.
"""
from __future__ import annotations

import logging
from datetime import datetime
from typing import Optional

log = logging.getLogger(__name__)

_PLAYERS = ("Zezima", "Durial321", "Woox")
_SCORES = {"points": (412, 398, 350), "boss": (312, 287, 241),
           "skill": (2_480_000, 2_150_000, 1_730_000)}
#: Types that only go out after something happened in the event, so their
#: standings are stand-ins until the event has started.
_STANDINGS_TYPES = ("event_window_closed", "event_ended", "event_ending_soon",
                    "event_lead_change", "event_board")
_SHORT_STANDINGS = ("event_ending_soon", "event_lead_change")


def _ts(value) -> Optional[int]:
    return int(value.timestamp()) if value else None


def _race_config(session, event):
    from db.models import COMPETITION_EVENT_KINDS

    if (getattr(event, "kind", None) or "standard") not in COMPETITION_EVENT_KINDS:
        return None
    from services.competition import CompetitionConfig
    from services.competition_setup import competition_task

    task = competition_task(session, event.id)
    return CompetitionConfig(task.config) if task is not None else None


def example_standings(config, team_names: list, table: bool = False,
                      gp: bool = False) -> list:
    """Three stand-in rows in the event's own scoring: players on an individual
    race, the event's real teams where it has them, and the right unit
    (``gp`` for the kinds ranked by loot value)."""
    from services.event_message_layouts import SAMPLE_STANDINGS

    if gp:
        return [{"name": n, "score": v, "score_text": f"{v:,} GP"}
                for n, v in zip(_PLAYERS, (48_200_000, 31_750_000, 12_400_000))]
    if config is None:
        names = team_names or [r["name"] for r in SAMPLE_STANDINGS]
        return [{"name": n, "score": r["score"]} for n, r in zip(names, SAMPLE_STANDINGS)]

    from services.competition import score_text, standings_table, team_score_text

    teams = config.is_team_race
    names = (team_names or [r["name"] for r in SAMPLE_STANDINGS]) if teams else _PLAYERS
    points = config.ranking_mode == "points"
    scores = _SCORES["points" if points else config.metric_kind or "boss"]
    rows = []
    for name, score in zip(names, scores):
        row = {"name": name, "score": score, "is_team": teams,
               "score_text": (team_score_text if teams else score_text)(score, config)}
        if table:
            bonus = score // 4 if points else 0
            gained = (score - bonus) * (config.gained_per_point if points else 1)
            row["table"] = standings_table(
                {"gained": gained, "bonus_points": bonus, "points": score, "score": score},
                config, team=teams)
        rows.append(row)
    return rows


def example_bonus(config) -> Optional[dict]:
    """The first bonus the event really has, as if someone just earned it."""
    from services.competition import bonus_detail

    if config is None or not config.bonus_rules:
        return None
    rule = config.bonus_rules[0]
    matched, points, time_text = None, None, None
    if rule.type == "pet" and rule.pets:
        matched = str(rule.pets[0]).title()
    elif rule.type == "time_under":
        from services.competition import format_time_ms

        time_text = format_time_ms(max(int(rule.threshold_ms * 0.9) // 600 * 600, 600))
    elif rule.drop_mode and rule.item_points:
        matched, points = next(iter(rule.item_points.values()))[:2]
    return bonus_detail(rule.id, config, 1, matched_target=matched,
                        time_text=time_text, points=points)


def _lead_data(config, rows: list) -> dict:
    """An individual race's "new leader" payload, from the stand-in rows."""
    if config is None or config.is_team_race:
        return {"team_name": rows[0]["name"]} if rows else {}
    from services.competition import format_gained

    first, second = rows[0], rows[1]
    margin = first["score"] - second["score"]
    points = config.ranking_mode == "points"
    return {
        "team_name": first["name"],
        "lead_score_text": (f"{first['score']:,} points" if points
                            else format_gained(first["score"], config.metric_kind)),
        "lead_margin_text": (f"{margin:,}" if points
                             else format_gained(margin, config.metric_kind)),
        "runner_up_name": second["name"],
    }


def _schedule_summary(event) -> Optional[str]:
    if not getattr(event, "schedule_config", None):
        return None
    try:
        from services.event_schedule import describe

        return describe(event.schedule_config)
    except Exception:
        return None


def _clan_points_auto(session, event) -> bool:
    """Whether the end message can say what clan points were paid."""
    from services.event_point_awards import (effective_points_config, load_config_row,
                                             pays_anything, scope_group_ids)

    for gid in scope_group_ids(session, event):
        row = load_config_row(session, event.id, gid)
        if row is None:
            continue
        config = effective_points_config(row.config)
        if config.get("award_mode") == "auto" and pays_anything(config):
            return True
    return False


def _real_standings(session, event, message_config: dict, loc: str) -> list:
    """The standings the senders would read right now ([] before the start)."""
    if event.status == "draft":
        return []
    from services.event_board import _is_competition, _standings, styled_standings
    from services.event_lifecycle import _competition_final_standings, final_standings

    top_n = int((message_config.get("leaderboard") or {}).get("top_n") or 10)
    if _is_competition(event):
        return styled_standings(_competition_final_standings(session, event, top_n),
                                message_config)
    if event.kind in ("loot_rush", "luck_ladder", "board_game", "conquest"):
        return final_standings(session, event.id, limit=top_n)
    return _standings(session, event.id, top_n, event, loc)


def _payloads(session, event, config, message_config: dict, rows: list, loc: str) -> dict:
    """``{type: (payload, tokens that are stand-ins)}`` for every message whose
    contents this event decides. Types not listed keep the editor's examples
    for everything but the event's own name, link and dates."""
    from db.models import EventTask, EventTeam
    from services import event_lifecycle as lifecycle
    from services.event_notifications import format_gp
    from services.event_prizes import players_compete, pot_line, pot_summary
    from services.event_signup import signup_close_at

    team_count = session.query(EventTeam).filter(EventTeam.event_id == event.id).count()
    schedule = _schedule_summary(event)
    metric = lifecycle._competition_metric_line(session, event)

    def lead(side):
        # 0 switches the reminder off; show it as it would read if turned on.
        return (lifecycle._reminder_lead_minutes(event, side)
                or lifecycle.DEFAULT_REMINDER_LEAD_MINUTES)

    out = {
        "event_started": (lifecycle.started_extra(session, event, team_count), ()),
        "event_starting_soon": (
            lifecycle.starting_soon_extra(session, event, lead("start")), ()),
        "event_ending_soon": ({"minutes_left": lead("end")}, ()),
        "event_signup_prompt": ({
            "formation_mode": event.formation_mode,
            "description": event.description or None,
            "signup_close_at": _ts(signup_close_at(event)),
        }, ()),
    }

    winner = rows[0]["name"] if rows else None
    decided = event.status == "past"
    ended = {"competition_metric_line": metric,
             "pot_result_line": lifecycle._pot_advertise_line(
                 session, event, None, ended=True, winner=winner)}
    guessed = [] if decided or not ended["pot_result_line"] else ["pot_result_line"]
    out["event_ended"] = (ended, tuple(guessed))

    lead_data = _lead_data(config, rows)
    if config is None or config.is_team_race:
        # A solo race's post names no task; elsewhere one of the event's own.
        task = (session.query(EventTask.label).filter(EventTask.event_id == event.id)
                .order_by(EventTask.id.asc()).first())
        lead_data["task_label"] = task[0] if task else None
    out["event_lead_change"] = (lead_data, ("team_name", "task_label", "lead_via_line"))

    if schedule:
        now = datetime.now()
        windows = {"schedule_summary": schedule}
        out["event_window_opened"] = (
            {**windows, "window_ends_at": _ts(event.ends_at or now)}, ("window_closes_at",))
        out["event_window_closed"] = (
            {**windows, "next_window_starts_at": _ts(event.starts_at or now)},
            ("next_window_opens_at",))

    if getattr(event, "buyins_enabled", False):
        pot = pot_summary(session, event, team_count=team_count)
        out["event_pot"] = ({"pot_announce_line": pot_line(
            format_gp(pot["total"]), pot["distribution"], pot["top_n"],
            individual=players_compete(session, event))}, ())

    bonus = example_bonus(config)
    if bonus:
        value = rows[1]["score_text"] if len(rows) > 1 else None
        out["event_competition_bonus"] = (
            {"player_name": _PLAYERS[0], "points": bonus["points"], "bonus": bonus,
             "rank": 2, "rank_value_text": value},
            ("player_name", "points", "bonus_reason_line", "bonus_cap_line",
             "competition_position_line"))
    return out


def message_preview(session, event) -> dict:
    """``{"types": {type: {"values", "example", "standings"}}, "footer",
    "banner_url"}`` for one event.

    ``values`` maps each placeholder this event settles to its text, or None
    when the message leaves the line out. Placeholders missing from it fall
    back to the editor's generic example. ``standings`` is ``{"text",
    "example", "limit"}``, already worded; ``limit`` is set where the sender
    overrides the block's own row count."""
    from db.models import EventTeam
    from services.event_board import _board_context
    from services.event_message_layouts import (_COMMON_TOKENS, TYPE_META,
                                                notification_context, standings_lines)
    from services.event_notifications import effective_message_config, event_footer_line
    from utils.i18n import group_locale

    loc = group_locale(session, event.group_id)
    message_config = effective_message_config(getattr(event, "message_config", None))
    config = _race_config(session, event)
    table = (message_config.get("leaderboard") or {}).get("style") == "table"
    top_n = int((message_config.get("leaderboard") or {}).get("top_n") or 10)

    team_names = [name for (name,) in session.query(EventTeam.name)
                  .filter(EventTeam.event_id == event.id)
                  .order_by(EventTeam.id.asc()).limit(3)]
    try:
        rows = _real_standings(session, event, message_config, loc)
    except Exception:
        log.exception("message preview: standings failed for event %s", event.id)
        rows = []
    real_rows = bool(rows)
    by_gp = event.kind in ("loot_rush", "luck_ladder")
    if not rows:
        rows = example_standings(config, team_names, table, by_gp)
    # The short top-3 posts never use the table style.
    plain = [{k: v for k, v in r.items() if k != "table"} for r in rows]

    # The words a stand-in message uses come from stand-in rows even mid-race:
    # "X just took the lead" about a real member would read as news.
    stand_ins = example_standings(config, team_names, gp=by_gp)
    payloads = _payloads(session, event, config, message_config,
                         rows if event.status == "past" else stand_ins, loc)

    base = {"event_id": event.id, "event_name": event.name,
            "starts_at": _ts(event.starts_at), "ends_at": _ts(event.ends_at)}
    if event.kind == "loot_rush":
        from services.loot_rush_discord import announcement

        for kind in ("event_started", "event_ended", "event_ending_soon"):
            announcement(session, event, loc, payloads[kind][0])

    types = {}
    for kind, meta in TYPE_META.items():
        payload, example = payloads.get(kind, (None, ()))
        context = notification_context(kind, {**base, **(payload or {})}, locale=loc)
        own = tuple(meta.get("tokens") or ())
        if kind == "event_board":
            context = {**_board_context(session, event, message_config, loc)}
            known = (*_COMMON_TOKENS, *own)
        elif payload is None:
            known = _COMMON_TOKENS
        elif kind == "event_ended":
            # What was paid out is only known afterwards; without automatic
            # clan points the line is never sent.
            try:
                pays = _clan_points_auto(session, event)
            except Exception:
                pays = True
            known = tuple(t for t in (*_COMMON_TOKENS, *own)
                          if t != "clan_points_line" or not pays)
        elif kind == "event_lead_change":
            # Only a Loot Sweep names the drop that took the lead, so elsewhere
            # its generic example would be wrong.
            known = tuple(t for t in (*_COMMON_TOKENS, *own)
                          if not (t == "lead_via_line" and event.kind == "loot_sweep"))
        elif kind == "event_competition_bonus":
            known = tuple(t for t in (*_COMMON_TOKENS, *own) if t != "completion_icon")
        else:
            known = (*_COMMON_TOKENS, *own)
        values = {t: (str(context[t]) if context.get(t) is not None else None)
                  for t in known}
        entry = {"values": values, "example": [t for t in example if values.get(t)],
                 "standings": None}
        if kind in _STANDINGS_TYPES:
            limit = 3 if kind in _SHORT_STANDINGS else 5
            shown = rows if kind in ("event_ended", "event_board") else plain
            entry["standings"] = {
                "text": standings_lines(shown, top_n if kind == "event_board" else limit, loc),
                "example": not real_rows,
                "limit": top_n if kind == "event_board" else None,
            }
        types[kind] = entry

    return {
        "types": types,
        "footer": event_footer_line(event.name, _ts(event.starts_at), _ts(event.ends_at),
                                    loc=loc),
        "banner_url": getattr(event, "banner_url", None) or None,
    }
