"""Retiring the Discord sign-up prompt when sign-ups close (web70a).

An admin posts the "Sign up" prompt from the event manager
(``POST /events/{id}/signup-message``) and the notification service attaches
the ``evtsignup:{event_id}`` button as it sends. That post used to live
forever: once the event began, the button was still there and the message
still advertised a sign-up window, so players kept clicking a control that
would refuse them (or, worse, believed they were entered).

Two halves fix that:

- :func:`record_prompt` — the sender stores every posted prompt
  (``web_event_signup_messages``: event, channel, message) as each destination
  send succeeds. Nothing recorded the message id before, which is why the post
  could never be revisited.
- :func:`close_signup_prompts` — edits those messages into the
  ``event_signup_closed`` layout with **no button**, and stamps ``closed_at``.
  Driven from two places, the same belt-and-braces as the live board:
  immediately after the ``event_started`` announcement sends
  (services/notification_service.py), and from the core bot's 2-minute sweep
  (:func:`run_signup_prompt_sweep`) which also catches events that ended, a
  muted start announcement, an admin flipping ``allow_late_signups`` off, and
  anything missed while the bot was down.

While sign-ups are open the same rows drive the live count beside the button
(suggestion #323): :func:`refresh_signup_counts` re-renders a prompt when the
number of entries moved, a few seconds after a Discord sign-up
(:func:`refresh_soon`) and from the same 2-minute sweep for everything else
(the website, admins, withdrawals).

The button handler re-checks ``signups_closed`` itself
(services/event_signup_discord.py), so a message we cannot edit — deleted
channel, lost permissions — still can't take entries. Editing the post is
about honesty, not enforcement.
"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta
from typing import Optional

from db.app_logger import AppLogger
from utils.i18n import group_locale, tr

app_logger = AppLogger()

# How long after an event ends its prompts still get swept. The prompt closes
# at the *start* for a default event, so this only matters for the
# allow_late_signups events whose window runs to the end — after which they
# go quiet forever (mirrors event_board.RECENT_END_WINDOW_MINUTES).
RECENT_END_WINDOW_HOURS = 24

# What each open prompt shows right now (count, role mention).
SHOWN_KEY = "events:signup_prompt:{message_id}"
SHOWN_TTL_SECONDS = 120 * 24 * 3600
# Sign-ups this close together share one edit.
REFRESH_DELAY_SECONDS = 4
_refresh_pending: set = set()
_refresh_tasks: set = set()
# Counting and retiring edit the same posts; one at a time.
_edit_lock = asyncio.Lock()


def record_prompt(session, event_id: int, channel_id, message_id, group_id=None) -> None:
    """Remember one posted sign-up prompt so it can be retired later.

    Best-effort by design: a bookkeeping failure must never turn a delivered
    notification into a failed one (the caller has already sent the message).
    """
    from db.models import EventSignupMessage

    if not event_id or not channel_id or not message_id:
        return
    try:
        row = (
            session.query(EventSignupMessage)
            .filter(EventSignupMessage.event_id == event_id,
                    EventSignupMessage.message_id == str(message_id))
            .first()
        )
        if row is None:
            session.add(EventSignupMessage(
                event_id=event_id,
                channel_id=str(channel_id),
                message_id=str(message_id),
                group_id=group_id,
            ))
            session.commit()
    except Exception as e:
        try:
            session.rollback()
        except Exception:
            pass
        app_logger.log(
            log_type="error",
            data=f"Could not record sign-up prompt for event {event_id}: {e}",
            app_name="event_signup_prompt",
            description="record_prompt",
        )


def signup_count(session, event_id: int) -> int:
    """How many accounts have entered (one per person, by the sign-up rules)."""
    from sqlalchemy import func

    from db.models import EventSignup

    return int(session.query(func.count(EventSignup.id))
               .filter(EventSignup.event_id == event_id).scalar() or 0)


def signup_button_rows(event_id: int, count: int, loc: str = "en") -> list:
    """The prompt's button row: "Sign up", and beside it how many already did.

    A greyed-out button rather than a layout token, so prompts drawn from a
    clan's own saved layout show it too. Nothing is shown at zero."""
    import interactions

    buttons = [interactions.Button(
        style=interactions.ButtonStyle.PRIMARY,
        label=tr("Sign up", loc),
        emoji="\U0001F4DD",
        custom_id=f"evtsignup:{event_id}",
    )]
    if count > 0:
        buttons.append(interactions.Button(
            style=interactions.ButtonStyle.SECONDARY,
            label=tr("{count} signed up", loc, count=f"{count:,}"),
            emoji="\U0001F465",
            custom_id=f"evtsignup_count:{event_id}",
            disabled=True,
        ))
    return [interactions.ActionRow(*buttons)]


def _redis_conn():
    try:
        from utils.redis import redis_client

        return getattr(redis_client, "client", None)
    except Exception:
        return None


def remember_shown(message_id, count: int, ping_text: Optional[str] = None) -> None:
    """What a prompt currently shows, so the sweep edits only what moved."""
    conn = _redis_conn()
    if conn is None:
        return
    try:
        conn.set(SHOWN_KEY.format(message_id=message_id),
                 json.dumps({"count": int(count), "ping_text": ping_text}),
                 ex=SHOWN_TTL_SECONDS)
    except Exception:
        pass


def _shown(message_id) -> Optional[dict]:
    conn = _redis_conn()
    if conn is None:
        return None
    try:
        raw = conn.get(SHOWN_KEY.format(message_id=message_id))
        out = json.loads(raw) if raw else None
        return out if isinstance(out, dict) else None
    except Exception:
        return None


def _ping_on_message(event, message) -> Optional[str]:
    """The role mentions a prompt posted before this was recorded opens with,
    read back off the message so an edit does not drop them."""
    from services.event_notifications import event_ping_role_ids, ping_content

    ping = ping_content(event_ping_role_ids(getattr(event, "ping_config", None),
                                            "event_signup_prompt"))
    if not ping:
        return None
    try:
        body = json.dumps([c.to_dict() for c in (getattr(message, "components", None) or [])],
                          default=str)
    except Exception:
        return None
    return ping if ping in body else None


async def refresh_signup_counts(bot, session, event) -> int:
    """Bring the count on every open prompt of ``event`` up to date. Returns
    how many messages were edited. Never raises."""
    async with _edit_lock:
        return await _refresh_signup_counts(bot, session, event)


async def _refresh_signup_counts(bot, session, event) -> int:
    from db.models import EventSignupMessage
    from services.event_signup import is_self_signup_mode, signup_close_at, signups_closed

    edited = 0
    try:
        # Asked under the lock: a prompt being retired must not get its button back.
        if signups_closed(event) is not None or not is_self_signup_mode(event):
            return 0
        rows = (
            session.query(EventSignupMessage)
            .filter(EventSignupMessage.event_id == event.id,
                    EventSignupMessage.closed_at.is_(None))
            .all()
        )
        if not rows:
            return 0
        count = signup_count(session, event.id)

        for row in rows:
            shown = _shown(row.message_id)
            if shown is not None and shown.get("count") == count:
                continue
            try:
                if await _redraw_prompt(bot, session, event, row, count, shown,
                                        signup_close_at(event)):
                    edited += 1
            except Exception as e:
                # Remember the count anyway: a post that cannot be edited is
                # tried again when the number moves, not every two minutes.
                remember_shown(row.message_id, count, (shown or {}).get("ping_text"))
                app_logger.log(
                    log_type="error",
                    data=f"Could not update the count on sign-up prompt {row.message_id} "
                         f"(event {event.id}): {e}",
                    app_name="event_signup_prompt",
                    description="refresh_signup_counts",
                )
        return edited
    except Exception as e:
        try:
            session.rollback()
        except Exception:
            pass
        app_logger.log(
            log_type="error",
            data=f"Could not refresh sign-up counts for event "
                 f"{getattr(event, 'id', '?')}: {e}",
            app_name="event_signup_prompt",
            description="refresh_signup_counts",
        )
        return edited


async def _redraw_prompt(bot, session, event, row, count: int, shown, close_at) -> bool:
    """Edit one prompt to show ``count``; False when the post is gone."""
    from services.activity_launch import channel_supports_launch
    from services.discord_relay import fetch_channel as relay_fetch_channel
    from services.event_message_layouts import notification_context, render_event_components

    channel = await relay_fetch_channel(bot, row.channel_id, feature="events",
                                        ref=f"event_signup_prompt:{event.id}")
    message = await channel.fetch_message(message_id=row.message_id) if channel else None
    if message is None:
        # The retire pass decides what a missing post means; just stop asking.
        remember_shown(row.message_id, count, (shown or {}).get("ping_text"))
        return False
    ping_text = shown.get("ping_text") if shown else _ping_on_message(event, message)
    loc = group_locale(session, getattr(row, "group_id", None) or event.group_id)
    buttons = signup_button_rows(event.id, count, loc)
    if getattr(message, "embeds", None):
        # Sent through the legacy embed fallback: only its buttons can change.
        await message.edit(components=buttons)
    else:
        context = notification_context("event_signup_prompt", {
            "event_id": event.id,
            "event_name": event.name,
            "formation_mode": event.formation_mode,
            "description": event.description or None,
            "starts_at": int(event.starts_at.timestamp()) if event.starts_at else None,
            "ends_at": int(event.ends_at.timestamp()) if event.ends_at else None,
            "signup_close_at": int(close_at.timestamp()) if close_at else None,
        }, locale=loc)
        await message.edit(components=render_event_components(
            session, event.group_id, "event_signup_prompt", context,
            ping_text=ping_text, extra_rows=buttons,
            allow_launch=channel_supports_launch(channel),
            event_id=event.id, locale=loc,
        ))
    remember_shown(row.message_id, count, ping_text)
    return True


def refresh_soon(bot, event_id: int) -> None:
    """Update the count shortly after a Discord sign-up. A burst of clicks
    makes one edit: everything inside the delay is counted together."""
    if event_id in _refresh_pending:
        return
    _refresh_pending.add(event_id)
    task = asyncio.create_task(_refresh_later(bot, event_id))
    _refresh_tasks.add(task)
    task.add_done_callback(_refresh_tasks.discard)


async def _refresh_later(bot, event_id: int) -> None:
    from db.models import Event, Session

    try:
        await asyncio.sleep(REFRESH_DELAY_SECONDS)
    finally:
        # Cleared before counting, so a later sign-up schedules its own pass.
        _refresh_pending.discard(event_id)
    session = Session()
    try:
        event = session.get(Event, event_id)
        if event is not None:
            await refresh_signup_counts(bot, session, event)
    except Exception:
        pass  # the sweep picks it up
    finally:
        session.close()


def _closed_context(event, loc: str = "en") -> dict:
    """The token dict the closed layout renders from, in ``loc`` (the
    language of the group whose channel holds the prompt)."""
    from services.event_message_layouts import notification_context
    from services.event_signup import signup_close_at

    close_at = signup_close_at(event)
    if getattr(event, "allow_late_signups", False):
        line = tr("This event has ended — sign-ups are closed.", loc)
    elif close_at:
        line = tr("The event is underway — sign-ups closed {when}.", loc,
                  when=f"<t:{int(close_at.timestamp())}:R>")
    else:
        line = tr("The event is underway — sign-ups are closed.", loc)
    return notification_context("event_signup_prompt", {
        "event_id": event.id,
        "event_name": event.name,
        "starts_at": int(event.starts_at.timestamp()) if event.starts_at else None,
        "ends_at": int(event.ends_at.timestamp()) if event.ends_at else None,
        "signups_closed": True,
        "signup_closed_line": line,
    }, locale=loc)


async def close_signup_prompts(bot, session, event) -> int:
    """Retire every still-open sign-up prompt for ``event``. Returns how many
    messages were edited. Never raises — this is upkeep hanging off a send."""
    async with _edit_lock:
        return await _close_signup_prompts(bot, session, event)


async def _close_signup_prompts(bot, session, event) -> int:
    from db.models import EventSignupMessage

    edited = 0
    try:
        rows = (
            session.query(EventSignupMessage)
            .filter(EventSignupMessage.event_id == event.id,
                    EventSignupMessage.closed_at.is_(None))
            .all()
        )
        if not rows:
            return 0

        from services.activity_launch import channel_supports_launch
        from services.event_message_layouts import render_event_components

        contexts = {}  # per language: a multi-clan event's prompts sit in several servers
        for row in rows:
            try:
                from services.discord_relay import fetch_channel as relay_fetch_channel

                channel = await relay_fetch_channel(bot, row.channel_id, feature="events",
                                                    ref=f"event_signup_prompt:{event.id}")
            except Exception:
                channel = None
            if channel is None:
                # Unreachable right now — could be a deleted channel, could be
                # a Discord blip. Leave the row open so the next sweep tries
                # again; it stops being swept once the event has been over for
                # RECENT_END_WINDOW_HOURS. The button handler's own gate keeps
                # the meanwhile-stale post harmless.
                continue
            try:
                message = await channel.fetch_message(message_id=row.message_id)
            except Exception:
                message = None
            if message is None:
                row.closed_at = datetime.now()  # deleted by a human; nothing to do
                session.commit()
                continue
            loc = group_locale(session, getattr(row, "group_id", None) or event.group_id)
            if loc not in contexts:
                contexts[loc] = _closed_context(event, loc)
            components = render_event_components(
                session, event.group_id, "event_signup_prompt", contexts[loc],
                allow_launch=channel_supports_launch(channel),
                event_id=event.id,
                locale=loc,
            )
            try:
                # No extra_rows: dropping the "Sign up" button IS the fix.
                await message.edit(components=components)
            except Exception as edit_error:
                # A prompt that fell back to the legacy embed at send time is
                # not a Components-V2 message and cannot be re-rendered as one.
                # Stripping its components still removes the button, which is
                # the part that misleads people.
                try:
                    await message.edit(components=[])
                except Exception:
                    # We fetched the message, so this is not a transient
                    # reachability problem — retrying every sweep for the rest
                    # of the event would only spam Discord and the log. The
                    # button handler's gate keeps the stale post harmless.
                    app_logger.log(
                        log_type="error",
                        data=f"Could not retire sign-up prompt {row.message_id} "
                             f"(event {event.id}): {edit_error}",
                        app_name="event_signup_prompt",
                        description="close_signup_prompts",
                    )
                    row.closed_at = datetime.now()
                    session.commit()
                    continue
            row.closed_at = datetime.now()
            session.commit()
            edited += 1
        return edited
    except Exception as e:
        try:
            session.rollback()
        except Exception:
            pass
        app_logger.log(
            log_type="error",
            data=f"Could not retire sign-up prompts for event "
                 f"{getattr(event, 'id', '?')}: {e}",
            app_name="event_signup_prompt",
            description="close_signup_prompts",
        )
        return edited


async def close_after_notification(bot, session, event, notification_type: str) -> None:
    """Post-send hook (services/notification_service.py): the moment the start
    announcement lands, the prompt that advertised sign-ups stops offering
    them. ``event_ended`` covers allow_late_signups events."""
    if notification_type not in ("event_started", "event_ended"):
        return
    # Same gate the interval sweep applies: an allow_late_signups event keeps
    # its window open past the start announcement (until it ends), so starting
    # is only a closing moment when signups_closed() says so.
    from services.event_signup import signups_closed

    if signups_closed(event) is None:
        return
    await close_signup_prompts(bot, session, event)


async def run_signup_prompt_sweep(bot) -> None:
    """Interval catch-all (bots/main.py): update the count on open prompts,
    and retire the prompts of every event whose sign-ups have since closed — manual activations with the start
    announcement muted, a toggle flipped off, or anything the bot missed
    while it was down."""
    from db.models import Event, EventSignupMessage, Session
    from services.event_signup import signups_closed

    session = Session()
    try:
        cutoff = datetime.now() - timedelta(hours=RECENT_END_WINDOW_HOURS)
        events = (
            session.query(Event)
            .join(EventSignupMessage, EventSignupMessage.event_id == Event.id)
            .filter(
                EventSignupMessage.closed_at.is_(None),
                (Event.ended_at.is_(None)) | (Event.ended_at >= cutoff),
            )
            .distinct()
            .all()
        )
        for event in events:
            if signups_closed(event) is None:
                # Window still open: keep the button, freshen the count.
                await refresh_signup_counts(bot, session, event)
                continue
            await close_signup_prompts(bot, session, event)
    except Exception as e:
        app_logger.log(
            log_type="error",
            data=f"Sign-up prompt sweep failed: {e}",
            app_name="event_signup_prompt",
            description="run_signup_prompt_sweep",
        )
    finally:
        session.close()
