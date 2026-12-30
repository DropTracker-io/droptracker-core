"""Live event standings board — the lootboard pattern applied to events.

When an event has a ``leaderboard`` channel configured (web_event_channels)
and its message_config keeps the live board on (default), the core bot posts
one standings message to that channel as the event activates and then keeps
*that same message* edited in place for the whole event:

- immediately after score-changing notifications send (event started /
  completion / bingo / lead change / ended — see REFRESH_AFTER_TYPES), with a
  short cooldown so a burst of completions doesn't hammer the edit endpoint;
- on a 2-minute interval sweep from the core bot (bots/main.py) as a
  catch-all, which also renders the final "ended" state for events that
  finished in the last few minutes and then lets them go quiet.

The message id lives on the leaderboard EventChannel row itself
(``message_id`` / ``message_updated_at``, web41a) — post once, edit in
place, repost if it vanished. Rendering goes through the component layout
registry (services/event_message_layouts.py, message type ``event_board``).
"""
from __future__ import annotations

import asyncio

from datetime import datetime, timedelta
from typing import Optional

from db.app_logger import AppLogger
from utils.discord_threads import PROBLEM_STATES as THREAD_PROBLEM_STATES, ensure_thread_open
from utils.i18n import group_locale, tr, tr_plural

app_logger = AppLogger()

# One lock per event: the post-send hook and the 2-minute interval sweep both
# run in the core bot's loop, and rendering awaits for long enough (board
# image, Discord fetches) that unserialized they can BOTH see a NULL
# message_id and post duplicate boards (event 46, 2026-08-17). The dict only
# ever holds a lock per event seen since process start — no cleanup needed.
_refresh_locks: dict[int, asyncio.Lock] = {}


def _refresh_lock(event_id: int) -> asyncio.Lock:
    lock = _refresh_locks.get(event_id)
    if lock is None:
        lock = _refresh_locks[event_id] = asyncio.Lock()
    return lock

# Notification types whose successful send should immediately refresh the
# board (anything that changes scores or lifecycle state).
REFRESH_AFTER_TYPES = (
    "event_started",
    "event_completion",
    "event_line",
    "event_blackout",
    "event_lead_change",
    "event_ended",
    # web82a: a window opening/closing flips the board's status line between
    # "Live • Window closes" and "⏸️ Paused • Resumes" — redraw immediately
    # rather than leaving it wrong until the 2-minute sweep.
    "event_window_opened",
    "event_window_closed",
    # Loot Sweep bonus payouts change standings — keep the board hot. The
    # per-item event_sweep_item is deliberately excluded (the 2-min sweep +
    # Redis-cached image already cover it without an edit per drop).
    "event_sweep_group",
    "event_sweep_set",
    # SOTW/BOTW bonus awards move the points column immediately; the gained
    # stream itself rides the 2-min sweep (an edit per XP snapshot would hit
    # Discord's edit limits for nothing).
    "event_competition_bonus",
)

# Skip hook-triggered refreshes when the board was edited this recently; the
# interval sweep (force=True) trues everything up regardless.
REFRESH_COOLDOWN_SECONDS = 20

# How long after ending an event keeps getting swept (renders the final
# standings once or twice, then goes quiet forever).
RECENT_END_WINDOW_MINUTES = 15


def _board_rows(session, event) -> list:
    """The leaderboard EventChannel rows to keep boards on, each paired with
    the message_config that governs it: ``[(row, effective_config)]``.

    Default events: the single shared row (group_id NULL) + event config.
    Per-group clan-vs-clan (web48a): every leaderboard row — each clan's own
    row runs under that clan's verbosity override — deduped by channel id so
    a clan pointing at the host's channel doesn't get a second board."""
    from db.models import EventChannel, EventGroup
    from services.event_notifications import (
        effective_message_config,
        per_group_discord_enabled,
    )

    event_config = effective_message_config(getattr(event, "message_config", None))
    # populate_existing: the caller may hold rows loaded earlier in this
    # session (notification routing touches EventChannel) — re-read from the
    # DB so a message_id committed by a just-finished refresh is visible here.
    query = (session.query(EventChannel)
             .populate_existing()
             .filter(EventChannel.event_id == event.id,
                     EventChannel.kind == "leaderboard")
             .order_by(EventChannel.id.asc()))
    if not per_group_discord_enabled(event):
        rows = [r for r in query.all() if getattr(r, "group_id", None) is None]
        return [(r, event_config) for r in rows]

    group_configs = {
        g.group_id: effective_message_config(
            g.message_config if g.message_config
            else getattr(event, "message_config", None))
        for g in session.query(EventGroup)
        .filter(EventGroup.event_id == event.id, EventGroup.status == "accepted")
        .all()
    }
    out, seen = [], set()
    for r in query.all():
        gid = getattr(r, "group_id", None)
        if gid is not None and gid not in group_configs:
            continue  # declined/removed clan — leave its board alone
        if not r.channel_id or str(r.channel_id) in seen:
            continue
        seen.add(str(r.channel_id))
        out.append((r, event_config if gid is None else group_configs[gid]))
    return out


def _standings(session, event_id: int, limit: int, event=None, loc: str = "en") -> list:
    from db.models import EventTeam

    query = (
        session.query(EventTeam)
        .filter(EventTeam.event_id == event_id)
        .order_by(EventTeam.score.desc(), EventTeam.id.asc())
    )
    # web169a (suggestion #261): a running event's projected partial points,
    # added to the score (folded, which can reorder teams, so every team is
    # read) or shown beside it (separate).
    projected, mode = {}, "folded"
    if event is not None and getattr(event, "partial_points", False):
        try:
            from services.event_partial_points import display_mode, projected_partial

            projected, mode = projected_partial(session, event), display_mode(event)
        except Exception:
            import logging

            logging.getLogger(__name__).exception(
                "projected partial points failed for event %s", event_id)
    if not projected:
        return [{"name": t.name, "score": int(t.score or 0)}
                for t in query.limit(limit).all()]
    rows = []
    for t in query.all():
        banked, extra = int(t.score or 0), int(projected.get(t.id, 0))
        if mode == "folded":
            rows.append({"name": t.name, "score": banked + extra})
        elif extra:
            rows.append({"name": t.name, "score": banked,
                         "score_text": tr("{points} pts (+{extra} partial)", loc,
                                          points=banked, extra=extra)})
        else:
            rows.append({"name": t.name, "score": banked})
    if mode == "folded":
        rows.sort(key=lambda r: -r["score"])  # stable: ties keep id order
    return rows[:limit]


def _is_competition(event) -> bool:
    from db.models import COMPETITION_EVENT_KINDS

    return (getattr(event, "kind", None) or "standard") in COMPETITION_EVENT_KINDS


def _teams(n: int, loc: str) -> str:
    return tr_plural(n, "{count} team", "{count} teams", loc)


def _players(n: int, loc: str) -> str:
    return tr_plural(n, "{count} player", "{count} players", loc)


def _competition_board_data(session, event, limit: int, loc: str = "en") -> tuple:
    """``(standings_rows, summary_line, count_label)`` for a sotw/botw board,
    with pre-worded ``score_text`` on every row.

    An individual race lists PLAYERS (its one roster team would render a
    single meaningless line) under a "⚔️ 34 players · 129M XP gained"
    headline. A team race lists TEAMS, and the headline adds the top three
    players so the individual race stays visible in Discord too.
    ``count_label`` is the status-line entrant count ("34 players" /
    "3 teams · 24 players"). Fails soft to empty — the board must render
    regardless."""
    try:
        from services.competition import (format_gained, score_text,
                                          standings_table, team_score_text)
        from services.event_lifecycle import competition_standings

        data = competition_standings(session, event)
        config, ranked = data["config"], data["players"]
        if config is None:
            return [], None, None

        def _value(r):
            return r["points"] if config.ranking_mode == "points" else r["gained"]

        if config.is_team_race:
            teams = data["teams"]
            rows = [{"name": t["name"], "score": t["score"],
                     "score_text": team_score_text(t["score"], config),
                     "is_team": True, "table": standings_table(t, config, team=True)}
                    for t in teams[:limit]]
            label = f"{_teams(len(teams), loc)} · {_players(len(ranked), loc)}"
            summary = None
            if teams:
                total_gained = sum(int(t["gained"] or 0) for t in teams)
                summary = (f"⚔️ {label} · "
                           + tr("{amount} gained", loc,
                                amount=format_gained(total_gained, config.metric_kind)))
                top = [r for r in ranked if _value(r) > 0][:3]
                if top:
                    summary += "\n🏅 " + " · ".join(
                        f"{r['player_name']} ({score_text(_value(r), config)})"
                        for r in top)
            return rows, summary, label

        rows = [{"name": r["player_name"], "score": _value(r),
                 "score_text": score_text(_value(r), config),
                 "table": standings_table(r, config)}
                for r in ranked[:limit]]
        total_gained = sum(r["gained"] for r in ranked)
        summary = None
        if ranked:
            summary = (f"⚔️ {_players(len(ranked), loc)} · "
                       + tr("{amount} gained", loc,
                            amount=format_gained(total_gained, config.metric_kind)))
        return rows, summary, _players(len(ranked), loc)
    except Exception:
        return [], None, None


def styled_standings(rows: list, config: dict) -> list:
    """Race standings in the organiser's style: the table columns only stay on
    the rows when the event asks for a table."""
    if ((config or {}).get("leaderboard") or {}).get("style") == "table":
        return rows
    return [{k: v for k, v in r.items() if k != "table"} for r in rows]


def _tasks_summary(session, event, loc: str = "en") -> Optional[str]:
    """Aggregate progress line: task completions across all teams, plus
    claimed bingo cells when the event has a board."""
    from db.models import EventBingoCell, EventBingoCompletion, EventProgress, EventTeam

    completed = (
        session.query(EventProgress)
        .filter(EventProgress.event_id == event.id, EventProgress.completed.is_(True))
        .count()
    )
    # Repeatable tasks (utils.task_repeat) count every lap; laps below the cap
    # leave ``completed`` unset, so they are added from the running totals.
    from utils import task_repeat

    kind = getattr(event, "kind", None) or "standard"
    if task_repeat.event_allows(kind):
        from db.models import EventTask

        repeat_tasks = {
            t.id: t for t in session.query(EventTask)
            .filter(EventTask.event_id == event.id).all()
            if task_repeat.is_repeatable(
                task_repeat.repeat_cap(t.type, t.config, event_kind=kind))
        }
        if repeat_tasks:
            for p in (session.query(EventProgress)
                      .filter(EventProgress.task_id.in_(list(repeat_tasks))).all()):
                t = repeat_tasks[p.task_id]
                laps = task_repeat.rollup_completions(
                    t.type, t.target_value, t.config, kind, p.progress, False)
                # A capped rollup is already in ``completed`` once.
                completed += max(laps - (1 if p.completed else 0), 0)
    parts = []
    if completed:
        parts.append("\U0001F4CB " + tr_plural(completed, "{count} task completion",
                                               "{count} task completions", loc))
    if event.has_bingo:
        cells = (
            session.query(EventBingoCompletion)
            .join(EventBingoCell, EventBingoCompletion.cell_id == EventBingoCell.id)
            .filter(EventBingoCell.event_id == event.id)
            .count()
        )
        if cells:
            parts.append("\U0001F3AF " + tr_plural(cells, "{count} bingo cell claimed",
                                                   "{count} bingo cells claimed", loc))
    if not parts:
        return None
    return "-# " + " • ".join(parts)


def _window_state(session, event) -> dict | None:
    """``{open, current_end, next_start}`` (unix seconds) for a
    recurring-schedule event (web82a), or ``None`` for a continuous one.
    Fails open to None — the board must render regardless."""
    if not getattr(event, "schedule_config", None):
        return None
    try:
        from datetime import datetime as _dt

        from services.event_schedule import current_window, load_windows, next_window

        now = _dt.now()
        windows = load_windows(session, event.id)
        if not windows:
            return None
        cur, nxt = current_window(windows, now), next_window(windows, now)
        return {
            "open": cur is not None,
            "current_end": int(cur[1].timestamp()) if cur else None,
            "next_start": int(nxt[0].timestamp()) if nxt else None,
        }
    except Exception:
        return None


def _board_context(session, event, config: dict, loc: str = "en", *, rush=None) -> dict:
    from db.models import EventTeam
    from services.event_notifications import event_url

    team_count = session.query(EventTeam).filter(EventTeam.event_id == event.id).count()
    # SOTW/BOTW: "1 team" would be a meaningless status on an individual race;
    # count entrants (and teams, on a team race) and add the summary headline.
    comp_summary, comp_count = None, None
    if rush is not None:
        comp_summary, _, count = rush
        comp_count = tr("{count} ranked", loc, count=count)
    elif _is_competition(event):
        _rows, comp_summary, comp_count = _competition_board_data(session, event, 0, loc)
    if event.status == "past":
        status_line = tr("Final standings", loc) + " \U0001F3C1"
    else:
        # Recurring schedules (web82a): between scoring windows the event is
        # still live but nothing counts — say so, and when it resumes.
        window_state = _window_state(session, event)
        if rush is not None and event.ends_at and event.ends_at <= datetime.now():
            bits = [tr("Awaiting final results", loc)]
        elif window_state and not window_state["open"]:
            bits = ["⏸️ " + tr("Paused", loc)]
            if window_state["next_start"]:
                bits.append(tr("Resumes {time}", loc,
                               time=f"<t:{window_state['next_start']}:R>"))
        else:
            bits = [tr("Live", loc)]
            if window_state and window_state["current_end"]:
                bits.append(tr("Window closes {time}", loc,
                               time=f"<t:{window_state['current_end']}:R>"))
            elif event.ends_at:
                bits.append(tr("Ends {time}", loc,
                               time=f"<t:{int(event.ends_at.timestamp())}:R>"))
        if comp_count is not None:
            bits.append(comp_count)
        else:
            bits.append(_teams(team_count, loc))
        status_line = " • ".join(bits)

    context = {
        "event_name": event.name,
        "event_id": event.id,  # raw id — powers the "Open in Discord" launch button
        "event_url": event_url(event.id),
        "board_status_line": status_line,
        "team_count": team_count or None,
        "updated_ts": f"<t:{int(datetime.now().timestamp())}:R>",
        # Raw unix seconds for the universal event footer (event_footer_line).
        "starts_at_unix": int(event.starts_at.timestamp()) if event.starts_at else None,
        "ends_at_unix": int(event.ends_at.timestamp()) if event.ends_at else None,
    }
    if rush is not None:
        from services.loot_rush_discord import safe_name

        context["event_name"] = safe_name(event.name)
        context["competition_summary_line"] = comp_summary
        context.pop("team_count", None)
    elif _is_competition(event):
        # The task summary is meaningless for a race (one hidden task); the
        # competition headline replaces it (its own layout token).
        if comp_summary:
            context["competition_summary_line"] = comp_summary
    elif config["leaderboard"].get("show_tasks", True):
        summary = _tasks_summary(session, event, loc)
        if summary:
            context["tasks_summary"] = summary

    # Prize pot (web52a): a running headline on the board, gated on
    # buyins_enabled AND prize_config.advertise. Read fresh here so a config or
    # buy-in change surfaces on the next 2-min sweep with no pub/sub. The line
    # drops via the token-drop rule when pot_line is unset.
    from services.event_prizes import players_compete, pot_line, pot_summary
    from services.event_notifications import format_gp

    pot = pot_summary(session, event, team_count=team_count)
    if pot["enabled"] and pot["advertise"]:
        context["pot_line"] = pot_line(
            format_gp(pot["total"]), pot["distribution"], pot["top_n"],
            individual=players_compete(session, event),
        )
    return context


def _apply_top_n(layout: dict, top_n: int) -> dict:
    """Copy of ``layout`` with every standings block clamped to the event's
    configured top_n (the layout's own limit is just the template default)."""
    patched = dict(layout)
    patched["blocks"] = [
        {**b, "limit": top_n} if isinstance(b, dict) and b.get("type") == "standings" else b
        for b in layout.get("blocks") or []
    ]
    return patched


async def refresh_event_board(bot, session, event, *, force: bool = False) -> bool:
    """Render and post/edit one event's live standings board.

    Returns True when a Discord write happened. Never raises — board upkeep
    must not take down the caller (notification send loop / bot task).

    Serialized per event: concurrent callers (post-send hook vs interval
    sweep) queue behind the lock, and the later one re-reads the rows
    (populate_existing in _board_rows) so it edits the just-posted message
    instead of posting a duplicate."""
    from utils.event_window import hidden_before_start

    if hidden_before_start(event):
        return False
    async with _refresh_lock(getattr(event, "id", 0) or 0):
        return await _refresh_event_board_locked(bot, session, event,
                                                 force=force)


async def _refresh_event_board_locked(bot, session, event, *,
                                      force: bool = False) -> bool:
    try:
        from services.event_message_layouts import (
            build_components,
            deeplink_enabled,
            load_layout,
            render_message_spec,
        )
        from services.activity_launch import channel_supports_launch
        from services.event_notifications import event_footer_line

        wrote = False
        # The live board image (bingo grid / board-game overlay), rendered once
        # per sweep and reused across every leaderboard row. Computed lazily so
        # an all-muted event never renders; None (no visual board, or any
        # failure) just omits the image and keeps the text board. board_image_png
        # is itself Redis-cached on a state hash, so an unchanged board is cheap.
        board_img, board_img_computed = None, False
        for row, config in _board_rows(session, event):
            if not config["leaderboard"].get("live", True):
                continue
            if not row.channel_id:
                continue
            if (
                not force
                and row.message_updated_at is not None
                and datetime.now() - row.message_updated_at
                < timedelta(seconds=REFRESH_COOLDOWN_SECONDS)
            ):
                continue

            # A relay-owned server (web153a) answers with a RelayChannel: the
            # post/edit below is queued for the group's own bot.
            from services.discord_relay import fetch_channel as relay_fetch_channel

            channel = await relay_fetch_channel(bot, row.channel_id, feature="events",
                                                ref=f"event_board:{event.id}")
            if channel is None or not callable(getattr(channel, "send", None)):
                continue
            # Standings edited in place freeze once Discord auto-archives the
            # thread they live in (edits are not activity); reopen it first.
            if await ensure_thread_open(
                bot.http, channel,
                group_id=getattr(row, "group_id", None) or getattr(event, "group_id", None),
                feature="event_board",
            ) in THREAD_PROBLEM_STATES:
                continue

            # Render the board image once per sweep (reused across rows) —
            # unless this row's config switched the picture off (ticket #581),
            # in which case it neither renders nor attaches.
            row_img = None
            if config["leaderboard"].get("board_image", True):
                if not board_img_computed:
                    board_img_computed = True
                    try:
                        from services.event_board_image import board_image_png
                        board_img = await board_image_png(session, event)
                    except Exception:
                        board_img = None  # never let board art block the standings
                row_img = board_img

            top_n = int(config["leaderboard"].get("top_n") or 10)
            # Loot Sweep: the compact standings IMAGE carries the full
            # leaderboard, so the text collapses to a short top-3 fallback (for
            # image-muted clients). Only when the image actually rendered — a
            # render failure keeps the full text standings.
            if getattr(event, "kind", None) == "loot_sweep" and row_img is not None:
                top_n = min(top_n, 3)
            # The board is read by the whole server it is posted in: a clan's
            # own board row (clan-vs-clan) uses that clan's language.
            loc = group_locale(session, getattr(row, "group_id", None) or event.group_id)
            layout = _apply_top_n(
                load_layout(session, event.group_id, "event_board", event_id=event.id,
                            locale=loc),
                top_n)
            # SOTW/BOTW: player standings on an individual race (not its one
            # roster team); team standings on a team race.
            rush = None
            if getattr(event, "kind", None) == "luck_ladder":
                from services.luck_ladder_runtime import board_view as ladder_board

                rush = ladder_board(session, event, top_n, loc)
                standings = rush[1]
            elif getattr(event, "kind", None) == "loot_rush":
                from services.loot_rush_discord import board_view

                rush = board_view(session, event, loc, limit=top_n)
                standings = rush[1]
            elif _is_competition(event):
                standings = styled_standings(
                    _competition_board_data(session, event, top_n, loc)[0], config)
            else:
                standings = _standings(session, event.id, top_n, event=event, loc=loc)
            # Threads/announcement channels can't host a LAUNCH_ACTIVITY
            # callback — render an Activity Link URL button (client-side
            # launch) instead.
            enabled, supported = deeplink_enabled(), channel_supports_launch(channel)
            # The Activity does not yet implement GP standings. Keep the website link.
            enabled = enabled and rush is None
            context = _board_context(session, event, config, loc, rush=rush)
            spec = render_message_spec(
                layout,
                context,
                standings=standings,
                deep_link=enabled and supported,
                launch_link=enabled and not supported,
                footer=event_footer_line(
                    context.get("event_name"),
                    context.get("starts_at_unix"),
                    context.get("ends_at_unix"),
                    loc=loc,
                ),
                loc=loc,
            )
            # Attach the board as a FILE and reference it as attachment:// —
            # Components-V2 media galleries render attachments reliably where
            # external URLs spin forever. The bytes come from the Redis cache,
            # so re-attaching on every edit costs no re-render; attachments=[]
            # on edit drops the previous upload so files don't accumulate.
            board_file, image_ref = None, None
            if row_img:
                import io
                import interactions

                filename = f"event-board-{event.id}.png"
                board_file = interactions.File(io.BytesIO(row_img),
                                               file_name=filename)
                image_ref = f"attachment://{filename}"
            components = build_components(spec, image_ref=image_ref)

            message = None
            if row.message_id:
                try:
                    message = await channel.fetch_message(message_id=row.message_id)
                except Exception:
                    message = None  # deleted / inaccessible — repost below
            if message is not None:
                if board_file is not None:
                    await message.edit(components=components,
                                       files=board_file, attachments=[])
                else:
                    # Render failed/none: also clear any stale attachment so a
                    # gallery-less body doesn't ride with an orphaned file.
                    await message.edit(components=components, attachments=[])
            else:
                if board_file is not None:
                    message = await channel.send(components=components,
                                                 files=board_file)
                else:
                    message = await channel.send(components=components)
                row.message_id = str(message.id)
            row.message_updated_at = datetime.now()
            session.commit()
            wrote = True
        return wrote
    except Exception as e:
        try:
            session.rollback()
        except Exception:
            pass
        app_logger.log(
            log_type="error",
            data=f"Event board refresh failed for event {getattr(event, 'id', '?')}: {e}",
            app_name="event_board",
            description="refresh_event_board",
        )
        return False


async def refresh_after_notification(bot, session, event, notification_type: str) -> None:
    """Post-send hook (services/notification_service.py): keep the board hot
    on score changes without waiting for the interval sweep."""
    if notification_type not in REFRESH_AFTER_TYPES:
        return
    # Lifecycle transitions redraw unconditionally (first post / final state);
    # mid-event bursts respect the cooldown.
    force = notification_type in ("event_started", "event_ended",
                                  "event_window_opened", "event_window_closed")
    await refresh_event_board(bot, session, event, force=force)


async def run_board_sweep(bot) -> None:
    """Interval catch-all (bots/main.py, every 2 minutes): refresh every
    active event's board — plus recently-ended events so their message shows
    the final standings — regardless of notification traffic (time-remaining
    and 'updated' stamps drift otherwise)."""
    from db.models import Event, EventChannel, Session

    session = Session()
    try:
        cutoff = datetime.now() - timedelta(minutes=RECENT_END_WINDOW_MINUTES)
        events = (
            session.query(Event)
            .join(EventChannel, EventChannel.event_id == Event.id)
            .filter(
                EventChannel.kind == "leaderboard",
                (Event.status == "active")
                | ((Event.status == "past") & (Event.ended_at >= cutoff)),
            )
            .all()
        )
        for event in events:
            await refresh_event_board(bot, session, event, force=True)
        # The event lootboard (loot/KC/EHE image) sits directly beneath each
        # board post, so it rides the same sweep once the boards are fresh.
        from services.event_lootboard_post import refresh_event_lootboards

        await refresh_event_lootboards(bot, session, events)
    except Exception as e:
        app_logger.log(
            log_type="error",
            data=f"Event board sweep failed: {e}",
            app_name="event_board",
            description="run_board_sweep",
        )
    finally:
        session.close()
