import asyncio
import time
from datetime import datetime, timedelta
from urllib.parse import quote
import interactions
from sqlalchemy import func, text
from interactions import ActionRow, AllowedMentions, Button, ButtonStyle, ComponentContext, Embed, Extension, IntervalTrigger, OverwriteType, Permissions, SlashCommandChoice, Task, slash_command, slash_option, OptionType, SlashContext, listen
from interactions.api.events import MemberAdd, MessageCreate, MessageUpdate, Component, Startup
from interactions.models import (
    ContainerComponent,
    SectionComponent,
    SeparatorComponent,
    TextDisplayComponent,
    ThumbnailComponent,
    UnfurledMediaItem,
)

from commands import try_create_user
from db.models import Drop, Group, Player, Ticket, TicketMessage, User, Session, user_group_association
from services.ticket_transcripts import (
    STAFF_ROLE_IDS,
    SUPPORT_ROLE_ID,
    TICKETS_ROLE_ID,
    add_system_message,
    backfill_open_tickets,
    close_and_archive,
    upsert_message,
)
from utils.format import format_number
from utils.i18n import ctx_locale, ldesc, msg, tr, user_locale
from utils.redis import redis_client

def _opener_locale(*, discord_id=None, user_id=None) -> str:
    """Language of the ticket opener, for bot messages in the ticket channel
    that are written to them. Staff-only text stays English."""
    if discord_id is None and user_id is None:
        return "en"
    s = Session()
    try:
        return user_locale(s, discord_id=discord_id, user_id=user_id)
    except Exception:
        return "en"
    finally:
        s.close()


# Inactivity lifecycle: warn once a ticket has been idle this long, then
# auto-archive it this much later unless a human reply resets the clock.
INACTIVITY_WARN_AFTER = timedelta(days=5)
INACTIVITY_CLOSE_AFTER = timedelta(hours=24)

# Roles that may close a ticket, and so decide which tickets stay open: the
# same two that /close accepts. Ticket helpers (TICKETS_ROLE_ID) reply
# everywhere but can't close, so they can't exempt a ticket from auto-close.
TICKET_CLOSER_ROLE_IDS = {1342871954885050379, SUPPORT_ROLE_ID}


def _author_has_staff_role(author, role_ids=STAFF_ROLE_IDS) -> bool:
    """True if the author carries one of ``role_ids`` (default: any ticket staff role)."""
    for role in (getattr(author, "roles", None) or []):
        try:
            if int(getattr(role, "id", role)) in role_ids:
                return True
        except Exception:
            continue
    return False


def _inactivity_decision(status, last_activity, warned_at, now, exempt=False):
    """Pure sweep decision — returns 'warn', 'close', or None.

    * exempt (staff ran /autoclose off)                          -> None
    * open, never warned, idle beyond INACTIVITY_WARN_AFTER      -> 'warn'
    * open, warned, INACTIVITY_CLOSE_AFTER elapsed since the warn -> 'close'
    A human reply clears ``warned_at`` (in ticket_transcripts.upsert_message),
    so the 'close' branch only fires when nobody replied in the grace window.
    """
    if status != "open" or exempt:
        return None
    if warned_at is None:
        if last_activity is not None and last_activity < now - INACTIVITY_WARN_AFTER:
            return "warn"
        return None
    if warned_at < now - INACTIVITY_CLOSE_AFTER:
        return "close"
    return None


def _set_autoclose_exempt(ticket, exempt: bool, now: datetime) -> bool:
    """Apply an /autoclose change to a Ticket row. Returns False if nothing changed.

    Either way any pending 5-day warning is dropped. Left in place, a warning
    older than the 24h grace window would close the ticket on the first sweep
    after auto-close is turned back on, without a fresh warning. Turning it
    back on also restarts the idle clock (date_updated), so the ticket gets a
    full 5 days before the next warning.
    """
    if bool(ticket.autoclose_exempt) == exempt:
        return False
    ticket.autoclose_exempt = exempt
    ticket.inactivity_warned_at = None
    if not exempt:
        ticket.date_updated = now
    return True


def _apply_autoclose_setting(channel_id, setting):
    """DB half of /autoclose (runs in a worker thread).

    ``setting`` is 'off', 'on', or None to only read the current value.
    Returns (outcome, exempt) where outcome is one of 'not_ticket',
    'not_open', 'status', 'unchanged' or 'changed', and exempt is the
    ticket's setting afterwards.
    """
    s = Session()
    try:
        ticket = s.query(Ticket).filter(Ticket.channel_id == str(channel_id)).first()
        if ticket is None:
            return "not_ticket", False
        if ticket.status != "open":
            return "not_open", bool(ticket.autoclose_exempt)
        if setting is None:
            return "status", bool(ticket.autoclose_exempt)
        exempt = setting == "off"
        if not _set_autoclose_exempt(ticket, exempt, datetime.now()):
            return "unchanged", exempt
        s.commit()
        return "changed", exempt
    except Exception:
        s.rollback()
        raise
    finally:
        s.close()


def _autoclose_status_text(exempt: bool) -> str:
    if exempt:
        return (
            "📌 Auto-close is **off** for this ticket. It stays open until staff close it.\n"
            "-# Run `/autoclose` and pick On to turn it back on."
        )
    return (
        "⏰ Auto-close is **on** for this ticket. After 5 days without a reply it gets a "
        "warning, then closes 24 hours later.\n"
        "-# Run `/autoclose` and pick Off to keep it open until staff close it."
    )


# Welcome-card button that flips the ticket's ping mute (see /pings).
PINGS_TOGGLE_CUSTOM_ID = "ticket_pings_toggle"


def _next_pings_muted(current: bool, setting) -> bool | None:
    """Pure: the mute state ``setting`` asks for, or None to only read it.

    ``setting`` is 'off' (mute), 'on' (unmute), 'toggle' (the button), or
    None (/pings with no option).
    """
    if setting is None:
        return None
    if setting == "toggle":
        return not current
    return setting == "off"


def _apply_pings_setting(channel_id, setting):
    """DB half of /pings and the toggle button (runs in a worker thread).

    Returns (outcome, muted) where outcome is one of 'not_ticket', 'not_open',
    'status', 'unchanged' or 'changed', and muted is the setting afterwards.
    """
    s = Session()
    try:
        ticket = s.query(Ticket).filter(Ticket.channel_id == str(channel_id)).first()
        if ticket is None:
            return "not_ticket", False
        current = bool(ticket.pings_muted)
        if ticket.status != "open":
            return "not_open", current
        muted = _next_pings_muted(current, setting)
        if muted is None:
            return "status", current
        if muted == current:
            return "unchanged", current
        ticket.pings_muted = muted
        s.commit()
        return "changed", muted
    except Exception:
        s.rollback()
        raise
    finally:
        s.close()


def _ping_target(muted: bool, author, opener_discord_id):
    """Pure: who a new human message in a ticket should ghost-ping.

    Returns ('role', SUPPORT_ROLE_ID), ('user', opener id) or None.
    * muted (/pings off)                          -> None, either direction
    * the opener posts                            -> support role (even if
      the opener is staff: the opener check wins)
    * staff posts                                 -> the opener, if known
    * anyone else (on the "needs help" side)      -> support role
    """
    if muted:
        return None
    if opener_discord_id is not None and str(author.id) == str(opener_discord_id):
        return "role", SUPPORT_ROLE_ID
    if _author_has_staff_role(author):
        return ("user", opener_discord_id) if opener_discord_id else None
    return "role", SUPPORT_ROLE_ID


def _pings_status_text(muted: bool, loc: str = "en") -> str:
    if muted:
        return tr(
            "🔕 Pings are **off** for this ticket. New messages don't ping the opener or staff.\n"
            "-# Run `/pings` and pick On to turn them back on.",
            loc,
        )
    return tr(
        "🔔 Pings are **on** for this ticket. Staff replies ping the opener, and the "
        "opener's messages ping staff.\n"
        "-# Run `/pings` and pick Off to stop them.",
        loc,
    )


def _pings_changed_text(muted: bool, changed_by: str, loc: str = "en") -> str:
    if muted:
        return tr(
            "🔕 **Pings are off for this ticket.** New messages won't ping the opener or staff.\n"
            "-# Turned off by {name}. Press the button again or run `/pings` to turn them back on.",
            loc, name=changed_by,
        )
    return tr(
        "🔔 **Pings are back on for this ticket.** Staff replies ping the opener, and the "
        "opener's messages ping staff.\n"
        "-# Turned on by {name}",
        loc, name=changed_by,
    )


def _autoclose_changed_text(exempt: bool, changed_by: str) -> str:
    if exempt:
        return (
            "📌 **Auto-close is off for this ticket.** It will stay open until staff "
            "close it, with no inactivity reminders.\n"
            f"-# Turned off by {changed_by}"
        )
    return (
        "⏰ **Auto-close is back on for this ticket.** If it goes 5 days without a "
        "reply, it gets a warning and closes 24 hours later.\n"
        f"-# Turned on by {changed_by}"
    )


# --- Scheduled close (web166a) ---------------------------------------------
# Staff leave a final reply, then `/close hours:` (or the welcome card's
# "Close in 12h" button) schedules the close. The notice carries a "Keep open"
# button for the opener or any ticket staff; otherwise the 5-minute sweep
# archives the ticket once the time passes, replies or not.
SCHEDULED_CLOSE_DEFAULT_HOURS = 12
SCHEDULED_CLOSE_MAX_HOURS = 168
SCHEDULE_CLOSE_CUSTOM_ID = "ticket_schedule_close"
# Suffixed with the schedule's token, so a superseded notice's button can't
# cancel a newer schedule.
KEEP_OPEN_CUSTOM_ID_PREFIX = "ticket_keep_open:"


def _close_token(close_at) -> str:
    """Stable id for one schedule: its close time as unix seconds."""
    return str(int(close_at.timestamp()))


def _scheduled_close_at(now: datetime, hours: int) -> datetime:
    # Whole seconds: MySQL DATETIME rounds fractions, which would change
    # the token between the notice and the stored row.
    return (now + timedelta(hours=hours)).replace(microsecond=0)


def _scheduled_close_due(status, close_at, now) -> bool:
    """Pure sweep rule: an open ticket whose scheduled close time has passed."""
    return status == "open" and close_at is not None and close_at <= now


def _apply_schedule_close(channel_id, hours: int, scheduler_discord_id, now: datetime):
    """DB half of scheduling a close (runs in a worker thread).

    Returns (outcome, ticket_id, close_at, opener_discord_id); outcome is
    'not_ticket', 'not_open', 'scheduled' or 'rescheduled'. A pending
    inactivity warning is dropped: the schedule replaces it.
    """
    s = Session()
    try:
        ticket = s.query(Ticket).filter(Ticket.channel_id == str(channel_id)).first()
        if ticket is None:
            return "not_ticket", None, None, None
        if ticket.status != "open":
            return "not_open", ticket.ticket_id, None, None
        outcome = "rescheduled" if ticket.scheduled_close_at is not None else "scheduled"
        scheduler = s.query(User).filter(User.discord_id == str(scheduler_discord_id)).first()
        opener = s.query(User.discord_id).filter(User.user_id == ticket.created_by).first()
        close_at = _scheduled_close_at(now, hours)
        ticket.scheduled_close_at = close_at
        ticket.scheduled_close_by = scheduler.user_id if scheduler is not None else None
        ticket.inactivity_warned_at = None
        s.commit()
        opener_id = str(opener[0]) if opener and opener[0] else None
        return outcome, ticket.ticket_id, close_at, opener_id
    except Exception:
        s.rollback()
        raise
    finally:
        s.close()


def _apply_keep_open(channel_id, token: str, author_discord_id, author_is_staff: bool):
    """DB half of the notice's "Keep open" button (runs in a worker thread).

    Returns 'not_ticket', 'not_open', 'stale' (nothing scheduled, or this
    notice was replaced by a newer schedule), 'forbidden' (not the opener or
    ticket staff) or 'cancelled'.
    """
    s = Session()
    try:
        ticket = s.query(Ticket).filter(Ticket.channel_id == str(channel_id)).first()
        if ticket is None:
            return "not_ticket"
        if ticket.status != "open":
            return "not_open"
        if ticket.scheduled_close_at is None or _close_token(ticket.scheduled_close_at) != token:
            return "stale"
        if not author_is_staff:
            opener = s.query(User.discord_id).filter(User.user_id == ticket.created_by).first()
            if not (opener and opener[0] and str(opener[0]) == str(author_discord_id)):
                return "forbidden"
        ticket.scheduled_close_at = None
        ticket.scheduled_close_by = None
        # Kept open on purpose: give it a full inactivity window from now.
        ticket.date_updated = datetime.now()
        s.commit()
        return "cancelled"
    except Exception:
        s.rollback()
        raise
    finally:
        s.close()


def _scheduled_close_notice(close_at, scheduled_by: str, opener_discord_id, rescheduled: bool,
                            loc: str = "en"):
    """(content, components, allowed_mentions) for the public close notice.

    Written to the opener, so it's in their language (``loc``)."""
    ts_ = _close_token(close_at)
    opener_ping = f"<@{opener_discord_id}> " if opener_discord_id else ""
    if rescheduled:
        head = tr("🔒 **This ticket's close time has changed: {time} ({relative}).**", loc,
                  time=f"<t:{ts_}:F>", relative=f"<t:{ts_}:R>")
    else:
        head = tr("🔒 **This ticket is scheduled to close: {time} ({relative}).**", loc,
                  time=f"<t:{ts_}:F>", relative=f"<t:{ts_}:R>")
    content = (
        f"{head}\n\n{opener_ping}"
        + tr(
            "If you still need help, press **Keep open** below. "
            "Otherwise the ticket will be archived and closed automatically. "
            "You can always open a new one.\n"
            "-# Scheduled by {name}. Replying alone doesn't cancel it. "
            "Staff can run `/close` to close it right away.",
            loc, name=scheduled_by,
        )
    )
    components = [
        ActionRow(
            Button(label=tr("Keep open", loc), emoji="📌", style=ButtonStyle.SUCCESS,
                   custom_id=f"{KEEP_OPEN_CUSTOM_ID_PREFIX}{ts_}"),
        )
    ]
    allowed = AllowedMentions(users=[str(opener_discord_id)] if opener_discord_id else [])
    return content, components, allowed


_LOGO_MEDIA = UnfurledMediaItem(url="https://www.droptracker.io/img/droptracker-small.gif")

# Per-type copy for the welcome card. Unknown types fall back to _DEFAULT_TYPE_META.
TICKET_TYPE_META = {
    "players": {
        "label": msg("Player Support"),
        "emoji": "🧍",
        "accent": 0x3498DB,
        "intro": msg("Something not tracking right on one of your accounts? Let's get it sorted."),
        "checklist": [
            msg("**Which account** is affected — your claimed accounts are loaded below; only include the exact RSN if it isn't listed"),
            msg("What you expected to happen vs. what actually happened"),
            msg("Roughly **when** the issue occurred, so we can check the logs"),
            msg("A screenshot of your **RuneLite DropTracker plugin settings**, if submissions aren't arriving"),
        ],
    },
    "clans": {
        "label": msg("Clan / Group Support"),
        "emoji": "🏰",
        "accent": 0x2ECC71,
        "intro": msg("Questions about your group's setup, configuration, or tracking? We can help."),
        "checklist": [
            msg("**Which group** it's about, if it isn't one of the groups loaded below"),
            msg("Which feature or setting the question is about (notifications, lootboard, events, ...)"),
            msg("Screenshots of any settings or messages involved"),
            msg("Whether your **WiseOldMan group** is up to date, if it's a membership issue"),
        ],
    },
    "support": {
        "label": msg("Technical Support"),
        "emoji": "🛠️",
        "accent": 0xE67E22,
        "intro": msg("Hit a bug or something behaving strangely? Tell us about it."),
        "checklist": [
            msg("A description of the problem and **where it happens** (plugin, Discord bot, or website)"),
            msg("What you expected to happen vs. what actually happened"),
            msg("Screenshots or error messages, if you have any"),
        ],
    },
    "api_token": {
        "label": msg("API Token Request"),
        "emoji": "🔑",
        "accent": 0x1ABC9C,
        "intro": msg("Want to pull DropTracker data into your own app or site? Tell us what you're building."),
        "checklist": [
            msg("**What you're building** and where the data will be displayed"),
            msg("Whether you need one **group's** data or **every** group (a global key)"),
            msg("Which data you need — loot, collection log, personal bests, ranks…"),
            msg("Roughly **how often** you'll call the API, so we can size your limits"),
        ],
    },
    "other": {
        "label": msg("General Inquiry"),
        "emoji": "📩",
        "accent": 0x9B59B6,
        "intro": msg("Whatever it is, we're listening."),
        "checklist": [
            msg("A description of what you need help with"),
            msg("Any relevant screenshots or links"),
        ],
    },
}
def ticket_panel_buttons():
    """The "open a ticket" buttons, built FROM the registry.

    The live panel was posted to Discord by hand, so its buttons were a
    separate list that no longer existed anywhere in this repo — adding a
    ticket type updated the site and the welcome card but could never grow a
    button. Rendering them from ``TICKET_TYPE_META`` means the two cannot
    disagree again; re-post with ``scripts/post_ticket_panel.py``.

    Discord allows five buttons per row, which is exactly the number of types
    today; a sixth would need a second row, so this splits rather than
    silently dropping one.
    """
    buttons = [
        Button(
            label=meta["label"],
            emoji=meta["emoji"],
            style=ButtonStyle.SECONDARY if key == "other" else ButtonStyle.PRIMARY,
            custom_id=f"create_ticket_{key}",
        )
        for key, meta in TICKET_TYPE_META.items()
    ]
    return [ActionRow(*buttons[i:i + 5]) for i in range(0, len(buttons), 5)]


def _docs_footer_blocks(loc: str = "en"):
    """Trailing docs pointer for the account-snapshot card variants."""
    return [
        SeparatorComponent(divider=True),
        TextDisplayComponent(
            content=tr("-# If we take a little while to reply, the docs cover most common setup and tracking questions.", loc)
        ),
        ActionRow(
            Button(label=tr("Browse the Docs", loc), style=ButtonStyle.URL, url="https://www.droptracker.io/docs"),
        ),
    ]


_DEFAULT_TYPE_META = {
    "label": msg("Support"),
    "emoji": "🎫",
    "accent": 0x95A5A6,
    "intro": msg("Tell us what you need help with."),
    "checklist": [
        msg("A description of what you need help with"),
        msg("Any relevant screenshots or links"),
    ],
}


def build_ticket_welcome(ticket_type: str, ticket_id: int, author_mention: str, opened_ts: int,
                         loc: str = "en"):
    """Components-V2 welcome card posted as the first message in a new ticket.

    Written to the opener, so it's in their language (``loc``)."""
    meta = TICKET_TYPE_META.get(ticket_type, _DEFAULT_TYPE_META)
    checklist = "\n".join(f"> {i + 1}. {tr(item, loc)}" for i, item in enumerate(meta["checklist"]))
    return [
        ContainerComponent(
            SectionComponent(
                components=[
                    TextDisplayComponent(content=f"## {meta['emoji']} " + tr(
                        "{type} — Ticket #{ticket_id}", loc,
                        type=tr(meta["label"], loc), ticket_id=ticket_id)),
                    TextDisplayComponent(content=tr("-# Opened by {mention} • {time}", loc,
                                                    mention=author_mention, time=f"<t:{opened_ts}:f>")),
                ],
                accessory=ThumbnailComponent(media=_LOGO_MEDIA),
            ),
            SeparatorComponent(divider=True),
            TextDisplayComponent(
                content=tr(
                    "Hey {mention} — thanks for reaching out! "
                    "The {support} team has been notified and will be with you shortly.",
                    loc, mention=author_mention, support=f"<@&{SUPPORT_ROLE_ID}>",
                ) + "\n\n" + tr(meta["intro"], loc)
            ),
            TextDisplayComponent(content=tr("**While you wait, it helps a lot if you post:**", loc) + f"\n{checklist}"),
            SeparatorComponent(divider=True),
            TextDisplayComponent(
                content=tr(
                    "-# Your account details are being pulled up below so staff can assist faster. "
                    "This conversation is archived to your [ticket history](https://www.droptracker.io/tickets) on the website.",
                    loc,
                )
            ),
            ActionRow(
                Button(label=tr("Close Ticket", loc), style=ButtonStyle.DANGER, custom_id="close_ticket"),
                Button(label=tr("Close in {hours}h", loc, hours=SCHEDULED_CLOSE_DEFAULT_HOURS), emoji="⏳",
                       style=ButtonStyle.SECONDARY, custom_id=SCHEDULE_CLOSE_CUSTOM_ID),
                Button(label=tr("Mute/Unmute Pings", loc), emoji="🔕", style=ButtonStyle.SECONDARY,
                       custom_id=PINGS_TOGGLE_CUSTOM_ID),
                Button(label=tr("Docs", loc), style=ButtonStyle.URL, url="https://www.droptracker.io/docs"),
                Button(label=tr("My Tickets", loc), style=ButtonStyle.URL, url="https://www.droptracker.io/tickets"),
            ),
            accent_color=meta["accent"],
        )
    ]


def build_ticket_loading(loc: str = "en"):
    """Placeholder card shown while the account snapshot loads."""
    return [
        ContainerComponent(
            TextDisplayComponent(content=tr("### ⏳ Pulling up your account details...", loc)),
            TextDisplayComponent(content=tr("-# Checking claimed accounts, groups, and recent activity — one moment.", loc)),
            accent_color=0x3498DB,
        )
    ]


def build_ticket_snapshot(data: dict | None, loc: str = "en"):
    """Components-V2 account snapshot for staff: user/player/group names with IDs.

    The account details are staff lookup data and stay English; the parts
    addressed to the opener (no account, nothing claimed, docs pointer) use
    ``loc``.

    ``data`` is the dict produced by :func:`_get_data_for_ticket_sync`
    (plain values only — safe to use after the DB session is closed), or
    None when the Discord user has no DropTracker user row at all.
    """
    if not data:
        return [
            ContainerComponent(
                TextDisplayComponent(content=tr("### ❌ No DropTracker account found", loc)),
                TextDisplayComponent(
                    content=tr(
                        "-# This Discord account isn't registered with the DropTracker yet.\n"
                        "-# If your issue is about tracking, install the **DropTracker plugin** from the RuneLite "
                        "plugin hub, then use `/claim-rsn` to link your in-game account(s) to Discord.",
                        loc,
                    )
                ),
                *_docs_footer_blocks(loc),
                accent_color=0xE74C3C,
            )
        ]

    user = data["user"]
    players = data["players"]

    user_lines = [
        f"**Discord:** <@{user['discord_id']}> (`{user['discord_id']}`)",
        f"**DropTracker User ID:** `{user['user_id']}`" + (f" • **Username:** {user['username']}" if user.get("username") else ""),
    ]
    if user.get("registered_ts"):
        user_lines.append(f"**Registered:** <t:{user['registered_ts']}:D>")
    user_lines.append(f"**Claimed accounts:** {len(players)}")

    blocks = [
        SectionComponent(
            components=[
                TextDisplayComponent(content="## 📋 Account Snapshot"),
                TextDisplayComponent(content="-# Loaded automatically so staff can look things up faster."),
            ],
            accessory=ThumbnailComponent(media=_LOGO_MEDIA),
        ),
        SeparatorComponent(divider=True),
        TextDisplayComponent(content="\n".join(user_lines)),
    ]

    if not players:
        blocks.append(SeparatorComponent(divider=True))
        blocks.append(
            TextDisplayComponent(
                content=tr(
                    "-# No in-game accounts are claimed by this Discord account yet. "
                    "Use `/claim-rsn` to link one — it makes player-related issues much faster to investigate.",
                    loc,
                )
            )
        )
    for p in players:
        # WOM's site routes by display name, not numeric ID
        wom_url = f"https://wiseoldman.net/players/{quote(p['player_name'])}" if p.get("player_name") else None
        wom_part = f"[`{p['wom_id']}`]({wom_url})" if p.get("wom_id") and wom_url else "`—`"
        detail_lines = [
            f"### 🧍 [{p['player_name']}](https://www.droptracker.io/players/{p['player_id']})",
            f"-# Player ID `{p['player_id']}` • WOM ID {wom_part}" + (f" • Total level `{p['total_level']}`" if p.get("total_level") else ""),
        ]
        if p.get("account_hash"):
            detail_lines.append(f"-# Account hash `{p['account_hash']}`")
        if p.get("last_drop_ts"):
            detail_lines.append(f"**Last drop:** <t:{p['last_drop_ts']}:R> (<t:{p['last_drop_ts']}:f>)")
        else:
            detail_lines.append("**Last drop:** No drops recorded yet")
        detail_lines.append(f"**Loot this month:** {format_number(p['month_total'])} gp")
        if p["groups"]:
            group_bits = ", ".join(
                f"[{name}](https://www.droptracker.io/groups/{gid}) (`{gid}`)" for gid, name in p["groups"]
            )
            detail_lines.append(f"**Groups:** {group_bits}")
        else:
            detail_lines.append("**Groups:** Not in any groups")
        blocks.append(SeparatorComponent(divider=True))
        blocks.append(TextDisplayComponent(content="\n".join(detail_lines)))

    blocks.extend(_docs_footer_blocks(loc))
    return [ContainerComponent(*blocks, accent_color=0x2ECC71)]


def build_ticket_snapshot_error(loc: str = "en"):
    return [
        ContainerComponent(
            TextDisplayComponent(content=tr("### ⚠️ Couldn't load account details", loc)),
            TextDisplayComponent(
                content=tr(
                    "-# There was an issue loading your player information, but your ticket is ready.\n"
                    "-# Please describe your issue and our team will help you shortly.",
                    loc,
                )
            ),
            *_docs_footer_blocks(loc),
            accent_color=0xF39C12,
        )
    ]

TICKET_CATEGORY_ID = 1210785948892274698

# What a ticket opener is granted on their channel (creation and late join alike).
OPENER_PERMISSIONS = [
    Permissions.VIEW_CHANNEL,
    Permissions.SEND_MESSAGES,
    Permissions.READ_MESSAGE_HISTORY,
]


def _has_member_overwrite(channel, discord_id) -> bool:
    """True if the channel already carries an overwrite for this member.

    Any overwrite counts, including a deny: a deny is staff's decision and
    is never replaced by the late-join grant.
    """
    did = str(discord_id)
    for ow in (getattr(channel, "permission_overwrites", None) or []):
        if str(getattr(ow, "id", "")) == did:
            return True
    return False


def _late_join_text(discord_id) -> str:
    return (
        f"👋 <@{discord_id}> joined the DropTracker Discord, so they've been "
        "added to this ticket. You can reply here or on the website."
    )



async def create_ticket_channel(bot, *, ticket_type: str, author_name: str,
                                member_target=None):
    """Create a ticket text channel under the tickets category with the
    standard overwrites. Shared by the Discord button flow and the pending
    (web-created) provisioning path so the two can never drift.

    ``member_target`` is the opener (Member or raw id); ``None`` skips the
    member overwrite — a web-created ticket whose opener left the guild still
    gets a channel, and the site stays their surface.
    Raises on channel-creation failure; the member overwrite failing raises
    too (a channel its opener can't see is worse than no channel), while the
    helper-role overwrite stays best-effort.
    """
    category = bot.get_channel(TICKET_CATEGORY_ID)
    if not category:
        raise RuntimeError("ticket category not found")
    channel = await category.create_text_channel(
        name=f"{author_name}-{ticket_type}-{int(time.time()) % 10000}"
    )
    if member_target is not None:
        await channel.add_permission(
            target=member_target,
            type=OverwriteType.MEMBER,
            allow=OPENER_PERMISSIONS,
        )
    try:
        # Ticket-helper role: granted explicitly so access never depends on
        # the category-overwrite snapshot Discord takes at creation.
        # Non-fatal: the snapshot already carries the category overwrite.
        await channel.add_permission(
            target=TICKETS_ROLE_ID,
            type=OverwriteType.ROLE,
            allow=[
                Permissions.VIEW_CHANNEL,
                Permissions.SEND_MESSAGES,
                Permissions.READ_MESSAGE_HISTORY,
                Permissions.SEND_MESSAGES_IN_THREADS,
            ],
        )
    except Exception as e:
        print(f"[tickets] helper-role grant failed on {channel.id}: {e}")
    return channel


async def grant_opener_access(bot, ticket_id: int, channel_id, discord_id: str,
                              member=None) -> bool:
    """Give a late-joining opener their overwrite if the channel has none
    for them. Returns True when access was granted (and announced)."""
    try:
        channel = await bot.fetch_channel(int(channel_id))
    except Exception as e:
        print(f"[tickets] late-join fetch_channel failed ({ticket_id}): {e}")
        return False
    if channel is None or _has_member_overwrite(channel, discord_id):
        return False
    await channel.add_permission(
        target=member if member is not None else int(discord_id),
        type=OverwriteType.MEMBER,
        allow=OPENER_PERMISSIONS,
        reason=f"Ticket #{ticket_id} opener joined the server",
    )
    try:
        await channel.send(
            _late_join_text(discord_id),
            allowed_mentions=AllowedMentions(users=[str(discord_id)]),
        )
    except Exception as e:
        print(f"[tickets] late-join notice failed ({ticket_id}): {e}")
    print(f"[tickets] added opener {discord_id} to ticket {ticket_id} after they joined")
    return True


class Tickets(Extension):
    def __init__(self, bot):
        # channel_id (str) -> ticket_id for open tickets; kept warm by the
        # 15s task so the MessageCreate hot path never queries the DB for
        # non-ticket channels.
        self.ticket_channel_cache: dict[str, int] = {}
        # ticket_id -> consecutive provisioning failures for web-created
        # (status='pending') tickets; at 3 a system row tells the opener.
        self._pending_provision_fails: dict[int, int] = {}
        self._started = False
        # webhook_bot loads this extension INSIDE its own Startup handler, so
        # a @listen(Startup) here would register after the event already
        # fired and never run. Instead defer via a task that waits for ready
        # (returns immediately when the bot is already up).
        asyncio.create_task(self._deferred_start())

    async def _deferred_start(self):
        try:
            await self.bot.wait_until_ready()
        except Exception as e:
            print(f"[tickets] wait_until_ready failed: {e}")
        if self._started:
            return
        self._started = True
        self._refresh_ticket_cache()
        self.process_ticket_maintenance.start()
        self.process_ticket_inactivity.start()
        print(f"[tickets] extension started; tracking {len(self.ticket_channel_cache)} open ticket channels")
        # Sync history for all open tickets (idempotent) — heals any gap from
        # downtime and seeds transcripts for tickets that predate archiving.
        asyncio.create_task(backfill_open_tickets(self.bot))

    @listen(Startup)
    async def _tickets_startup(self, event: Startup):
        # Only fires if the extension is ever loaded before Startup; the
        # deferred-start guard makes double-fire harmless.
        await self._deferred_start()

    def _refresh_ticket_cache(self):
        local_session = Session()
        try:
            rows = (
                local_session.query(Ticket.channel_id, Ticket.ticket_id)
                .filter(Ticket.status.in_(["open", "close_requested"]))
                .all()
            )
            self.ticket_channel_cache = {str(c): t for c, t in rows}
        except Exception as e:
            print(f"Error refreshing ticket cache: {e}")
        finally:
            local_session.close()

    @Task.create(IntervalTrigger(seconds=15))
    async def process_ticket_maintenance(self):
        """Refresh the channel cache and act on web-requested closes.

        The admin dashboard (web_api PATCH /admin/tickets/{id}) flips a
        ticket to status='close_requested'; this loop archives the channel,
        marks it closed, and deletes the channel. Web-created tickets
        (status='pending', web102a) get their Discord channel provisioned
        here too.
        """
        self._refresh_ticket_cache()
        try:
            await self._provision_pending_tickets()
        except Exception as e:
            print(f"[tickets] pending provisioning sweep failed: {e}")
        local_session = Session()
        try:
            pending = (
                local_session.query(Ticket)
                .filter(Ticket.status == "close_requested")
                .all()
            )
            for t in pending:
                local_session.expunge(t)
        except Exception as e:
            print(f"Error reading close_requested tickets: {e}")
            pending = []
        finally:
            local_session.close()
        for ticket in pending:
            closer_name = "site staff"
            if ticket.closed_by is not None:
                s = Session()
                try:
                    closer = s.query(User).filter(User.user_id == ticket.closed_by).first()
                    if closer is not None and closer.username:
                        closer_name = closer.username
                finally:
                    s.close()
            await close_and_archive(
                self.bot,
                ticket.ticket_id,
                closed_by_user_id=ticket.closed_by,
                closed_by_name=closer_name,
                reason="closed from the web dashboard",
            )

    async def _provision_pending_tickets(self):
        """Give web-created tickets their Discord channel (web102a).

        One at a time, oldest first, capped per sweep — channel creation is
        rate-limited API territory. Failures leave the row pending for the
        next sweep; after 3 consecutive failures a system row tells the
        opener the site remains their surface.
        """
        s = Session()
        try:
            pending = (
                s.query(Ticket)
                .filter(Ticket.status == "pending")
                .order_by(Ticket.ticket_id.asc())
                .limit(3)
                .all()
            )
            rows = []
            for t in pending:
                opener = s.query(User).filter(User.user_id == t.created_by).first()
                rows.append(
                    (
                        t.ticket_id,
                        t.type or "other",
                        str(getattr(opener, "discord_id", "") or "") or None,
                        getattr(opener, "username", None),
                    )
                )
        except Exception as e:
            print(f"[tickets] pending scan failed: {e}")
            rows = []
        finally:
            s.close()
        for ticket_id, ticket_type, discord_id, username in rows:
            try:
                await self._provision_one_pending(
                    ticket_id, ticket_type, discord_id, username
                )
                self._pending_provision_fails.pop(ticket_id, None)
            except Exception as e:
                fails = self._pending_provision_fails.get(ticket_id, 0) + 1
                self._pending_provision_fails[ticket_id] = fails
                print(f"[tickets] provisioning ticket {ticket_id} failed (attempt {fails}): {e}")
                if fails == 3:
                    add_system_message(
                        ticket_id,
                        "Setting up the Discord channel for this ticket is taking "
                        "longer than expected. Staff have been notified — replies "
                        "on the website still reach the team.",
                    )

    async def _provision_one_pending(self, ticket_id: int, ticket_type: str,
                                     discord_id, username):
        """Channel + welcome + relay of the stored web-origin messages."""
        author_name = username or f"user-{ticket_id}"
        member = None
        category = self.bot.get_channel(TICKET_CATEGORY_ID)
        if discord_id and category is not None:
            try:
                member = await category.guild.fetch_member(discord_id)
            except Exception:
                member = None  # opener not in the guild; site stays their surface
        channel = await create_ticket_channel(
            self.bot,
            ticket_type=ticket_type,
            author_name=author_name,
            member_target=member,
        )
        # Flip the row first: if anything below fails, the sweep must not
        # create a second channel for the same ticket.
        s = Session()
        try:
            live = s.query(Ticket).filter(Ticket.ticket_id == ticket_id).first()
            if live is None or live.status != "pending":
                # Closed (or otherwise resolved) while we were provisioning.
                try:
                    await channel.delete()
                except Exception:
                    pass
                return
            live.channel_id = str(channel.id)
            live.status = "open"
            s.commit()
        finally:
            s.close()
        self.ticket_channel_cache[str(channel.id)] = ticket_id

        opener_loc = await asyncio.to_thread(_opener_locale, discord_id=discord_id) if discord_id else "en"
        try:
            welcome = build_ticket_welcome(
                ticket_type=ticket_type,
                ticket_id=ticket_id,
                author_mention=(f"<@{discord_id}>" if discord_id else author_name),
                opened_ts=int(time.time()),
                loc=opener_loc,
            )
            await channel.send(components=welcome)
            if member is None:
                await channel.send(
                    "-# The opener isn't in the DropTracker Discord yet, so they "
                    "can't see this channel. Replies here still reach them on the "
                    "website, and they're added automatically if they join.",
                    allowed_mentions=AllowedMentions.none(),
                )
            # Data-removal requests open their ticket from the site; the
            # card with the verification steps and staff buttons goes here.
            try:
                from services.data_removal_discord import post_removal_card

                await post_removal_card(self.bot, ticket_id, channel)
            except Exception as e:
                print(f"[tickets] removal card failed for ticket {ticket_id}: {e}")
            # API key requests are made on the site too; staff decide on
            # this card.
            try:
                from services.api_key_requests_discord import post_request_card

                await post_request_card(self.bot, ticket_id, channel)
            except Exception as e:
                print(f"[tickets] key-request card failed for ticket {ticket_id}: {e}")
            loading_message = await channel.send(components=build_ticket_loading(opener_loc))
            if discord_id:
                asyncio.create_task(
                    load_and_update_player_data(discord_id, channel, loading_message, loc=opener_loc)
                )
        except Exception as e:
            print(f"[tickets] intro cards failed for ticket {ticket_id}: {e}")

        # Carry the site-authored opener message(s) into the channel. The
        # relay marker keeps the mirror from re-importing them; the sent id
        # is written straight back (no outbox round-trip needed here).
        s = Session()
        try:
            web_rows = (
                s.query(TicketMessage)
                .filter(
                    TicketMessage.ticket_id == ticket_id,
                    TicketMessage.origin == "web",
                    TicketMessage.discord_message_id.is_(None),
                )
                .order_by(TicketMessage.id.asc())
                .all()
            )
            for r in web_rows:
                try:
                    # Same builder the reply route uses, so the relay marker
                    # (and therefore the mirror's skip) stays identical and
                    # any attachment URLs come along.
                    from web_api.routes.tickets import (
                        _attachment_entries,
                        _relay_content,
                    )

                    msg = await channel.send(
                        _relay_content(
                            r.author_name or "user",
                            r.content or "",
                            _attachment_entries(r.attachments_json),
                        )
                    )
                    r.discord_message_id = str(msg.id)
                    s.commit()
                except Exception as e:
                    s.rollback()
                    print(f"[tickets] web-row relay failed (ticket {ticket_id}, row {r.id}): {e}")
        finally:
            s.close()
        print(f"[tickets] provisioned channel {channel.id} for web ticket {ticket_id}")

    @Task.create(IntervalTrigger(minutes=5))
    async def process_ticket_inactivity(self):
        """Warn on tickets idle > 5 days, then auto-archive 24h later.

        Unlike the ghost pings, the warning message is left in place so both
        parties can read it. A single human reply (handled in
        ticket_transcripts.upsert_message) clears the warning and restarts the
        5-day clock; only tickets that stay silent through the 24h grace window
        are archived + closed.
        """
        try:
            await self._sweep_late_joiners()
        except Exception as e:
            print(f"[tickets] late-join sweep failed: {e}")
        now = datetime.now()
        to_warn = []   # (ticket_id, channel_id, created_by)
        to_close = []  # ticket_id
        scheduled_due = []  # ticket_id
        s = Session()
        try:
            for t in s.query(Ticket).filter(Ticket.status == "open").all():
                if t.scheduled_close_at is not None:
                    # A scheduled close owns this ticket's ending; no idle
                    # warning on top of it. It applies even with /autoclose off.
                    if _scheduled_close_due(t.status, t.scheduled_close_at, now):
                        scheduled_due.append(t.ticket_id)
                    continue
                decision = _inactivity_decision(
                    t.status, t.date_updated or t.date_added, t.inactivity_warned_at, now,
                    exempt=t.autoclose_exempt,
                )
                if decision == "warn":
                    to_warn.append((t.ticket_id, t.channel_id, t.created_by))
                elif decision == "close":
                    to_close.append(t.ticket_id)
        except Exception as e:
            print(f"[tickets] inactivity scan failed: {e}")
        finally:
            s.close()

        for ticket_id, channel_id, created_by in to_warn:
            try:
                await self._warn_inactive(ticket_id, channel_id, created_by)
            except Exception as e:
                print(f"[tickets] inactivity warn failed ({ticket_id}): {e}")

        for ticket_id in scheduled_due:
            try:
                await self._close_scheduled(ticket_id)
            except Exception as e:
                print(f"[tickets] scheduled close failed ({ticket_id}): {e}")

        for ticket_id in to_close:
            # Re-check under a fresh read: a reply may have landed since the
            # scan (which would have cleared the warning flag), or staff may
            # have turned auto-close off.
            recheck = Session()
            try:
                row = (
                    recheck.query(Ticket.status, Ticket.inactivity_warned_at, Ticket.autoclose_exempt)
                    .filter(Ticket.ticket_id == ticket_id)
                    .first()
                )
                still_due = (
                    _inactivity_decision(row[0], None, row[1], datetime.now(), exempt=row[2]) == "close"
                    if row is not None
                    else False
                )
            except Exception as e:
                print(f"[tickets] inactivity close re-check failed ({ticket_id}): {e}")
                still_due = False
            finally:
                recheck.close()
            if not still_due:
                continue
            await close_and_archive(
                self.bot,
                ticket_id,
                closed_by_user_id=None,
                closed_by_name="DropTracker (auto-close)",
                reason="closed automatically after 5 days of inactivity with no reply to the warning",
            )

    # --- Late joiners -------------------------------------------------------
    # A site-created ticket whose opener isn't in the server gets a channel
    # without their overwrite (create_ticket_channel). When they join later,
    # MemberAdd grants it at once; the 5-minute sweep below catches joins the
    # bot missed while it was down. Both only ever ADD an overwrite where the
    # opener has none, so a staff-set deny is left alone.

    @listen(MemberAdd)
    async def _ticket_member_join(self, event: MemberAdd):
        try:
            from services.discord_roles import MAIN_GUILD_ID

            if str(event.guild_id) != str(MAIN_GUILD_ID):
                return
            discord_id = str(event.member.id)
            rows = await asyncio.to_thread(self._open_tickets_for_discord_id, discord_id)
            for ticket_id, channel_id in rows:
                await grant_opener_access(self.bot, ticket_id, channel_id, discord_id, member=event.member)
        except Exception as e:
            print(f"[tickets] member-join ticket grant failed: {e}")

    @staticmethod
    def _open_tickets_for_discord_id(discord_id: str):
        """(ticket_id, channel_id) of open tickets this Discord user opened."""
        s = Session()
        try:
            return [
                (t_id, ch)
                for t_id, ch in (
                    s.query(Ticket.ticket_id, Ticket.channel_id)
                    .join(User, User.user_id == Ticket.created_by)
                    .filter(
                        User.discord_id == discord_id,
                        Ticket.status == "open",
                        Ticket.channel_id.isnot(None),
                    )
                    .all()
                )
            ]
        finally:
            s.close()

    @staticmethod
    def _web_tickets_awaiting_opener():
        """(ticket_id, channel_id, opener discord_id) for open tickets that
        were opened on the site (their first transcript row is web-origin).
        Tickets opened from the Discord button always carried the opener's
        overwrite, so a missing one there was removed on purpose."""
        s = Session()
        try:
            first_ids = (
                s.query(func.min(TicketMessage.id))
                .join(Ticket, Ticket.ticket_id == TicketMessage.ticket_id)
                .filter(Ticket.status == "open", Ticket.channel_id.isnot(None))
                .group_by(TicketMessage.ticket_id)
            )
            rows = (
                s.query(Ticket.ticket_id, Ticket.channel_id, User.discord_id)
                .join(TicketMessage, TicketMessage.ticket_id == Ticket.ticket_id)
                .join(User, User.user_id == Ticket.created_by)
                .filter(
                    TicketMessage.id.in_(first_ids),
                    TicketMessage.origin == "web",
                    User.discord_id.isnot(None),
                )
                .all()
            )
            return [(t, c, str(d)) for t, c, d in rows if d]
        finally:
            s.close()

    async def _sweep_late_joiners(self):
        from services import discord_membership

        rows = await asyncio.to_thread(self._web_tickets_awaiting_opener)
        for ticket_id, channel_id, discord_id in rows:
            if await asyncio.to_thread(discord_membership.is_member, discord_id) is not True:
                continue
            try:
                await grant_opener_access(self.bot, ticket_id, channel_id, discord_id)
            except Exception as e:
                print(f"[tickets] late-join grant failed ({ticket_id}): {e}")

    async def _warn_inactive(self, ticket_id: int, channel_id, created_by):
        """Post the 5-day idle warning (pinging both parties) and mark the ticket."""
        opener_discord_id = self._opener_discord_id(created_by)
        opener_ping = f"<@{opener_discord_id}> " if opener_discord_id else ""
        close_ts = int(time.time() + INACTIVITY_CLOSE_AFTER.total_seconds())
        loc = _opener_locale(discord_id=opener_discord_id)
        content = tr(
            "⏰ **This ticket has been inactive for 5 days.**\n\n"
            "{pings} — if this still needs attention, "
            "please reply here before {time} ({relative}). "
            "Otherwise it will be **automatically archived and closed** to keep the "
            "queue tidy.\n\n-# A single reply keeps it open and resets the timer for another 5 days.\n"
            "-# Staff: `/autoclose` keeps a long-running ticket open with no more reminders.",
            loc,
            pings=f"{opener_ping}<@&{SUPPORT_ROLE_ID}>",
            time=f"<t:{close_ts}:F>",
            relative=f"<t:{close_ts}:R>",
        )
        allowed = AllowedMentions(
            roles=[str(SUPPORT_ROLE_ID)],
            users=[str(opener_discord_id)] if opener_discord_id else [],
        )
        try:
            channel = await self.bot.fetch_channel(int(channel_id))
        except Exception as e:
            if "404" in str(e) or "Unknown Channel" in str(e):
                await self._reap_orphaned(ticket_id)
                return
            print(f"[tickets] inactivity warn fetch_channel failed ({ticket_id}): {e}")
            return
        if channel is None:
            # Channel deleted out-of-band — reap the orphaned open row instead
            # of warning into the void on every sweep.
            await self._reap_orphaned(ticket_id)
            return
        await channel.send(content, allowed_mentions=allowed)
        # Only enter the grace window once the warning is actually posted.
        s = Session()
        try:
            live = s.query(Ticket).filter(Ticket.ticket_id == ticket_id).first()
            # Exempted between the scan and now: never start the grace window.
            if (
                live is not None
                and live.status == "open"
                and live.inactivity_warned_at is None
                and not live.autoclose_exempt
            ):
                live.inactivity_warned_at = datetime.now()
                s.commit()
        except Exception as e:
            s.rollback()
            print(f"[tickets] inactivity warn state update failed ({ticket_id}): {e}")
        finally:
            s.close()

    async def _close_scheduled(self, ticket_id: int):
        """Archive a ticket whose scheduled close time passed.

        Re-read first: someone may have pressed Keep open (or rescheduled)
        since the scan.
        """
        s = Session()
        try:
            row = (
                s.query(Ticket.status, Ticket.scheduled_close_at, Ticket.scheduled_close_by)
                .filter(Ticket.ticket_id == ticket_id)
                .first()
            )
            if row is None or not _scheduled_close_due(row[0], row[1], datetime.now()):
                return
            closer_id = row[2]
            closer_name = "staff"
            if closer_id is not None:
                closer = s.query(User.username).filter(User.user_id == closer_id).first()
                if closer and closer[0]:
                    closer_name = closer[0]
        finally:
            s.close()
        await close_and_archive(
            self.bot,
            ticket_id,
            closed_by_user_id=closer_id,
            closed_by_name=f"{closer_name} (scheduled close)",
            reason="closed on schedule; nobody pressed Keep open",
        )

    async def _schedule_close(self, ctx, hours: int):
        """Shared by `/close hours:` and the welcome card's button."""
        if not _author_has_staff_role(ctx.author, TICKET_CLOSER_ROLE_IDS):
            return await ctx.send(
                ":warning: Only staff who can close tickets can schedule a close.", ephemeral=True
            )
        try:
            outcome, ticket_id, close_at, opener_id = await asyncio.to_thread(
                _apply_schedule_close, ctx.channel_id, hours, ctx.author.id, datetime.now()
            )
        except Exception as e:
            print(f"[tickets] schedule close failed (channel {ctx.channel_id}): {e}")
            return await ctx.send(":warning: Couldn't schedule the close. Please try again.", ephemeral=True)
        if outcome == "not_ticket":
            return await ctx.send(
                ":warning: This is not a ticket channel owned by the DropTracker ticket system.",
                ephemeral=True,
            )
        if outcome == "not_open":
            return await ctx.send("This ticket is already being closed.", ephemeral=True)
        opener_loc = await asyncio.to_thread(_opener_locale, discord_id=opener_id) if opener_id else "en"
        content, components, allowed = _scheduled_close_notice(
            close_at,
            ctx.author.display_name or ctx.author.username,
            opener_id,
            rescheduled=(outcome == "rescheduled"),
            loc=opener_loc,
        )
        # Public, so the opener sees it and the mirror records it.
        await ctx.send(content, components=components, allowed_mentions=allowed)

    async def _keep_open(self, ctx, token: str):
        """The close notice's Keep open button: the opener or ticket staff."""
        loc = ctx_locale(ctx)
        try:
            outcome = await asyncio.to_thread(
                _apply_keep_open, ctx.channel_id, token, ctx.author.id,
                _author_has_staff_role(ctx.author),
            )
        except Exception as e:
            print(f"[tickets] keep-open failed (channel {ctx.channel_id}): {e}")
            return await ctx.send(tr(":warning: Couldn't update this ticket. Please try again.", loc), ephemeral=True)
        if outcome == "not_ticket":
            return await ctx.send(
                tr(":warning: This is not a ticket channel owned by the DropTracker ticket system.", loc),
                ephemeral=True,
            )
        if outcome == "not_open":
            return await ctx.send(tr("This ticket is already being closed.", loc), ephemeral=True)
        if outcome == "stale":
            return await ctx.send(
                tr("That scheduled close was already cancelled or replaced by a newer one.", loc), ephemeral=True
            )
        if outcome == "forbidden":
            return await ctx.send(
                tr("Only the person who opened this ticket or staff can keep it open.", loc), ephemeral=True
            )
        name = ctx.author.display_name or ctx.author.username
        try:
            # Retire this notice's button so it can't be pressed again.
            await ctx.edit_origin(components=[])
        except Exception as e:
            print(f"[tickets] keep-open notice edit failed (channel {ctx.channel_id}): {e}")
        await ctx.channel.send(
            tr("📌 **{name} kept this ticket open.** The scheduled close is cancelled.", loc, name=name),
            allowed_mentions=AllowedMentions.none(),
        )

    async def _reap_orphaned(self, ticket_id: int):
        """Close an open ticket whose Discord channel no longer exists.

        close_and_archive already treats a 404 channel as 'nothing left to
        archive' and just flips the row to closed, so this simply keeps the
        DB from carrying ghost-open rows that would 404 on every sweep.
        """
        await close_and_archive(
            self.bot,
            ticket_id,
            closed_by_user_id=None,
            closed_by_name="DropTracker (auto-close)",
            reason="channel no longer exists (auto-reaped during inactivity sweep)",
        )

    def _opener_discord_id(self, created_by):
        """Discord id (str) of the ticket opener, or None."""
        s = Session()
        try:
            row = s.query(User.discord_id).filter(User.user_id == created_by).first()
            return str(row[0]) if row and row[0] else None
        except Exception as e:
            print(f"[tickets] opener lookup failed (user {created_by}): {e}")
            return None
        finally:
            s.close()

    @listen(MessageCreate)
    async def _mirror_ticket_message(self, event: MessageCreate):
        await self._mirror(event.message, is_edit=False)

    @listen(MessageUpdate)
    async def _mirror_ticket_edit(self, event: MessageUpdate):
        if event.after is not None:
            await self._mirror(event.after, is_edit=True)

    async def _mirror(self, message, *, is_edit=False):
        if message is None or getattr(message, "channel", None) is None:
            return
        ticket_id = self.ticket_channel_cache.get(str(message.channel.id))
        if ticket_id is None:
            return
        local_session = Session()
        try:
            ticket = local_session.query(Ticket).filter(Ticket.ticket_id == ticket_id).first()
            if ticket is None:
                return
            local_session.expunge(ticket)
        finally:
            local_session.close()
        # Snapshot the pending-auto-close state before upsert_message clears it.
        was_pending_autoclose = ticket.inactivity_warned_at is not None
        try:
            await upsert_message(ticket, message)
        except Exception as e:
            print(f"Error mirroring ticket message: {e}")
        # Edits only mirror; the notify + keep-open reactions are for new,
        # human-authored messages only.
        if is_edit:
            return
        author = getattr(message, "author", None)
        if author is None or getattr(author, "bot", False):
            return
        try:
            await self._notify_opposing(ticket, message)
        except Exception as e:
            print(f"[tickets] notify-opposing failed (ticket {ticket_id}): {e}")
        if ticket.scheduled_close_at is not None:
            try:
                await self._nudge_scheduled_close(ticket, message)
            except Exception as e:
                print(f"[tickets] scheduled-close nudge failed (ticket {ticket_id}): {e}")
        if was_pending_autoclose:
            # This reply cancelled the pending auto-close (upsert_message already
            # cleared the flag + reset the clock) — confirm it, and leave the
            # note in place so it's readable.
            try:
                loc = await asyncio.to_thread(_opener_locale, user_id=ticket.created_by)
                await message.channel.send(
                    tr("✅ Reply received — this ticket will stay open. The inactivity timer has been reset.", loc)
                )
            except Exception as e:
                print(f"[tickets] keep-open confirmation failed (ticket {ticket_id}): {e}")

    async def _nudge_scheduled_close(self, ticket, message):
        """The opener replied while a close is scheduled: a reply doesn't
        cancel it, so remind them (once per schedule) where the button is."""
        if str(message.author.id) != str(self._opener_discord_id(ticket.created_by)):
            return
        token = _close_token(ticket.scheduled_close_at)
        if not redis_client.set(f"ticket:close_nudge:{ticket.ticket_id}:{token}", "1",
                                nx=True, ex=SCHEDULED_CLOSE_MAX_HOURS * 3600):
            return
        loc = await asyncio.to_thread(_opener_locale, discord_id=message.author.id)
        await message.channel.send(
            tr("⏳ This ticket is still scheduled to close {relative}. "
               "If you still need help, press **Keep open**.", loc, relative=f"<t:{token}:R>"),
            components=[ActionRow(Button(label=tr("Keep open", loc), emoji="📌", style=ButtonStyle.SUCCESS,
                                         custom_id=f"{KEEP_OPEN_CUSTOM_ID_PREFIX}{token}"))],
            allowed_mentions=AllowedMentions.none(),
        )

    async def _notify_opposing(self, ticket, message):
        """Ghost-ping the *other* side of the conversation, then delete the ping.

        Who gets pinged is decided by ``_ping_target``. A brief message is sent
        purely to fire the notification, then removed so the channel stays
        clean (see the pure-mention skip in ticket_transcripts).
        """
        target = _ping_target(
            getattr(ticket, "pings_muted", False),
            message.author,
            self._opener_discord_id(ticket.created_by),
        )
        if target is None:
            return
        kind, target_id = target
        if kind == "role":
            await self._ghost_ping(
                message.channel, f"<@&{target_id}>", AllowedMentions(roles=[str(target_id)])
            )
        else:
            await self._ghost_ping(
                message.channel, f"<@{target_id}>", AllowedMentions(users=[str(target_id)])
            )

    async def _ghost_ping(self, channel, content: str, allowed: AllowedMentions):
        try:
            ping = await channel.send(content, allowed_mentions=allowed)
        except Exception as e:
            print(f"[tickets] ghost-ping send failed: {e}")
            return
        try:
            await ping.delete()
        except Exception as e:
            print(f"[tickets] ghost-ping delete failed: {e}")
    @slash_command(name="close",
                   description="Close a ticket now, or schedule it to close in a number of hours")
    @slash_option(
        name="hours",
        description="Close after this many hours unless the opener or staff press Keep open (empty = close now)",
        required=False,
        opt_type=OptionType.INTEGER,
        min_value=1,
        max_value=SCHEDULED_CLOSE_MAX_HOURS,
    )
    async def close_ticket(self, ctx: SlashContext, hours: int = None):
        if hours is not None:
            return await self._schedule_close(ctx, int(hours))
        author = ctx.author
        author_roles = author.roles
        can_close = False
        if 1342871954885050379 in [role.id for role in author_roles]:
            can_close = True
        if 1176291872143052831 in [role.id for role in author_roles]:
            can_close = True
        if not can_close:
            embed = Embed(description=":warning: You do not have permission to use this command.")
            await ctx.send(embeds=[embed])
            return
        
        # Use local session to avoid conflicts
        local_session = Session()
        try:
            ticket = local_session.query(Ticket).filter_by(channel_id=ctx.channel.id).first()
            if not ticket:
                embed = Embed(description=":warning: This is not a ticket channel owned by the DropTracker ticket system.")
                await ctx.send(embeds=[embed])
                return
            ticket_id = ticket.ticket_id
            closer = local_session.query(User).filter_by(discord_id=str(author.id)).first()
            closer_user_id = closer.user_id if closer else None
        except Exception as e:
            local_session.rollback()
            print(f"Error closing ticket: {e}")
            raise
        finally:
            local_session.close()
        await ctx.send(f"Ticket #{ticket_id} is being archived and closed...")
        ok = await close_and_archive(
            self.bot,
            ticket_id,
            closed_by_user_id=closer_user_id,
            closed_by_name=author.display_name or author.username,
        )
        if not ok:
            await ctx.channel.send(
                ":warning: Archiving the conversation failed, so the ticket was **not** closed. Please try again."
            )

    @slash_command(
        name="autoclose",
        description="Turn the 5-day inactivity auto-close off or on for this ticket",
        dm_permission=False,
    )
    @slash_option(
        name="setting",
        description="Off keeps this ticket open until staff close it. Leave empty to see the current setting.",
        required=False,
        opt_type=OptionType.STRING,
        choices=[
            SlashCommandChoice(name="Off (keep open until staff close it)", value="off"),
            SlashCommandChoice(name="On (warn after 5 idle days, then close)", value="on"),
        ],
    )
    async def autoclose_ticket(self, ctx: SlashContext, setting: str = None):
        if not _author_has_staff_role(ctx.author, TICKET_CLOSER_ROLE_IDS):
            return await ctx.send(
                ":warning: Only staff who can close tickets can change auto-close.", ephemeral=True
            )
        try:
            outcome, exempt = await asyncio.to_thread(
                _apply_autoclose_setting, ctx.channel_id, setting
            )
        except Exception as e:
            print(f"[tickets] /autoclose failed (channel {ctx.channel_id}): {e}")
            return await ctx.send(":warning: Couldn't update this ticket. Please try again.", ephemeral=True)
        if outcome == "not_ticket":
            return await ctx.send(
                ":warning: This is not a ticket channel owned by the DropTracker ticket system.",
                ephemeral=True,
            )
        if outcome == "not_open":
            return await ctx.send("This ticket is already being closed.", ephemeral=True)
        if outcome != "changed":
            return await ctx.send(_autoclose_status_text(exempt), ephemeral=True)
        # Public on purpose: both parties see it, and the mirror copies it into
        # the transcript as the record of who changed it.
        await ctx.send(
            _autoclose_changed_text(exempt, ctx.author.display_name or ctx.author.username)
        )

    @slash_command(
        name="pings",
        description=ldesc("Turn this ticket's message pings off or on"),
        dm_permission=False,
    )
    @slash_option(
        name="setting",
        description=ldesc("Off stops pinging the opener and staff on new messages. Leave empty to see the current setting."),
        required=False,
        opt_type=OptionType.STRING,
        choices=[
            SlashCommandChoice(name="Off (no pings on new messages)", value="off"),
            SlashCommandChoice(name="On (ping the other side on each message)", value="on"),
        ],
    )
    async def pings_ticket(self, ctx: SlashContext, setting: str = None):
        await self._change_pings(ctx, setting)

    async def _change_pings(self, ctx, setting):
        """Shared by /pings and the welcome card's toggle button. Anyone who can
        see the ticket channel may use either: the channel overwrites already
        limit that to the opener and staff.

        Replies are in the presser's language; the public change notice too
        (it's usually the opener, and staff read either)."""
        loc = ctx_locale(ctx)
        try:
            outcome, muted = await asyncio.to_thread(
                _apply_pings_setting, ctx.channel_id, setting
            )
        except Exception as e:
            print(f"[tickets] pings change failed (channel {ctx.channel_id}): {e}")
            return await ctx.send(tr(":warning: Couldn't update this ticket. Please try again.", loc), ephemeral=True)
        if outcome == "not_ticket":
            return await ctx.send(
                tr(":warning: This is not a ticket channel owned by the DropTracker ticket system.", loc),
                ephemeral=True,
            )
        if outcome == "not_open":
            return await ctx.send(tr("This ticket is already being closed.", loc), ephemeral=True)
        if outcome != "changed":
            return await ctx.send(_pings_status_text(muted, loc), ephemeral=True)
        # Public, like /autoclose: everyone in the ticket sees it and the
        # mirror records who changed it.
        await ctx.send(
            _pings_changed_text(muted, ctx.author.display_name or ctx.author.username, loc)
        )

    @listen(Component)
    async def on_component(self, event: Component):
        print("On component called")
        try:
            custom_id = event.ctx.custom_id

            from services.data_removal_discord import handle_component as _removal_component

            if await _removal_component(event.ctx):
                return

            from services.api_key_requests_discord import handle_component as _key_request_component

            if await _key_request_component(event.ctx):
                return

            if "create_ticket_" in custom_id:
                # Split on the prefix, not on "_": custom_id.split("_")[2] read
                # "create_ticket_api_token" as "api" and silently opened the
                # wrong kind of ticket.
                ticket_type = custom_id.split("create_ticket_", 1)[1]
                await self.create_ticket(event.ctx, ticket_type)
                return  # Exit early to prevent further processing

            if custom_id == PINGS_TOGGLE_CUSTOM_ID:
                await self._change_pings(event.ctx, "toggle")
                return

            if custom_id == SCHEDULE_CLOSE_CUSTOM_ID:
                await self._schedule_close(event.ctx, SCHEDULED_CLOSE_DEFAULT_HOURS)
                return

            if custom_id.startswith(KEEP_OPEN_CUSTOM_ID_PREFIX):
                await self._keep_open(event.ctx, custom_id[len(KEEP_OPEN_CUSTOM_ID_PREFIX):])
                return

            if "close_ticket" in custom_id:
                author = event.ctx.author
                loc = ctx_locale(event.ctx)
                author_roles = author.roles
                can_close = False
                if 1342871954885050379 in [role.id for role in author_roles]:
                    can_close = True
                if 1176291872143052831 in [role.id for role in author_roles]:
                    can_close = True
                
                # Use local session for this operation
                local_session = Session()
                try:
                    ticket = local_session.query(Ticket).filter_by(channel_id=event.ctx.channel.id).first()
                    if ticket:
                        user = local_session.query(User).filter_by(user_id=str(ticket.created_by)).first()
                        if user:
                            discord_id = user.discord_id
                        else:
                            discord_id = None
                        if str(discord_id) == str(author.id):
                            can_close = True
                    if not can_close:
                        embed = Embed(description=tr(":warning: You do not have permission to use this command.", loc))
                        await event.ctx.send(embeds=[embed])
                        return
                    if not ticket:
                        embed = Embed(description=tr(":warning: This is not a ticket channel owned by the DropTracker ticket system.", loc))
                        await event.ctx.send(embeds=[embed])
                        return
                    ticket_id = ticket.ticket_id
                    closer = local_session.query(User).filter_by(discord_id=str(author.id)).first()
                    closer_user_id = closer.user_id if closer else None
                except Exception as e:
                    local_session.rollback()
                    print(f"Error in close ticket component: {e}")
                    raise
                finally:
                    local_session.close()
                await event.ctx.send(tr("Ticket #{ticket_id} is being archived and closed...", loc, ticket_id=ticket_id))
                ok = await close_and_archive(
                    self.bot,
                    ticket_id,
                    closed_by_user_id=closer_user_id,
                    closed_by_name=author.display_name or author.username,
                )
                if not ok:
                    await event.ctx.channel.send(
                        tr(":warning: Archiving the conversation failed, so the ticket was **not** closed. Please try again.", loc)
                    )
                
        except Exception as e:
            print(f"Error in ticket component handler: {e}")
            try:
                await event.ctx.send(tr("An error occurred processing your request. Please try again.", ctx_locale(event.ctx)), ephemeral=True)
            except:
                pass  # Interaction might have already been responded to

    async def create_ticket(self, ctx: ComponentContext, ticket_type: str):
        # Defer the interaction IMMEDIATELY to prevent timeout
        await ctx.defer(ephemeral=True)
        # The clicker's language: the replies here are theirs alone, and the
        # welcome card and account card in the new channel are written to them.
        loc = ctx_locale(ctx)
        
        # Use local session for ticket creation
        local_session = Session()
        try:
            # Check if user already has an open ticket to prevent duplicates
            dt_user = local_session.query(User).filter_by(discord_id=str(ctx.author.id)).first()
            if not dt_user:
                await try_create_user(discord_id=str(ctx.author.id), username=ctx.author.username)
                dt_user = local_session.query(User).filter_by(discord_id=str(ctx.author.id)).first()
            
            # Check for existing open tickets ('pending' = web-created, channel
            # still provisioning — that one counts too).
            existing_ticket = local_session.query(Ticket).filter(
                Ticket.created_by == dt_user.user_id,
                Ticket.status.in_(("pending", "open", "close_requested")),
            ).first()

            if existing_ticket:
                where = (
                    f"<#{existing_ticket.channel_id}>"
                    if existing_ticket.channel_id
                    else tr("<https://www.droptracker.io/tickets> (its Discord channel is still being set up)", loc)
                )
                return await ctx.send(
                    tr("You already have an open ticket: {where}\n"
                       "Please use your existing ticket or close it before creating a new one.", loc, where=where),
                    ephemeral=True
                )

            try:
                ticket_channel = await create_ticket_channel(
                    self.bot,
                    ticket_type=ticket_type,
                    author_name=ctx.author.username,
                    member_target=ctx.author,
                )
            except Exception as e:
                print(f"Error creating ticket channel: {e}")
                return await ctx.send(tr("Failed to create ticket channel. Please try again later.", loc), ephemeral=True)

            # Create and save the ticket to database immediately
            ticket = Ticket(
                type=ticket_type, 
                channel_id=ticket_channel.id, 
                created_by=dt_user.user_id, 
                date_added=datetime.now(), 
                status="open"
            )
            local_session.add(ticket)
            local_session.commit()
            # Mirror messages in this channel immediately (don't wait for the
            # 15s cache refresh).
            self.ticket_channel_cache[str(ticket_channel.id)] = ticket.ticket_id
            
            # Respond to the interaction immediately to prevent timeout
            await ctx.send(
                tr("✅ Your `{type}` ticket has been created: {channel}\n"
                   "Please wait while we set up your ticket details...", loc,
                   type=ticket_type, channel=ticket_channel.mention),
                ephemeral=True
            )
            
        except Exception as e:
            local_session.rollback()
            print(f"Error creating ticket: {e}")
            await ctx.send(tr("Failed to create ticket. Please try again later.", loc), ephemeral=True)
            return
        finally:
            local_session.close()
        
        # Now do the heavy lifting asynchronously
        try:
            # Welcome card: type-aware guidance + close button. Mentions live
            # inside the TextDisplay components (V2 messages can't carry
            # content=), and still ping normally.
            welcome = build_ticket_welcome(
                ticket_type=ticket_type,
                ticket_id=ticket.ticket_id,
                author_mention=ctx.author.mention,
                opened_ts=int(time.time()),
                loc=loc,
            )
            await ticket_channel.send(components=welcome)

            # Account snapshot: placeholder card first, filled in by a
            # background task so channel setup never blocks on the DB.
            loading_message = await ticket_channel.send(components=build_ticket_loading(loc))
            asyncio.create_task(load_and_update_player_data(ctx.author.id, ticket_channel, loading_message, loc=loc))
            if ticket_type == "api_token":
                # Keys are requested on the site, where the request carries
                # the group and comes back here with staff's buttons.
                await ticket_channel.send(
                    tr("-# Tip: group admins can request a key from their group's **API access** "
                       "page on the site, and anyone can request a personal one at "
                       "<https://www.droptracker.io/api-keys>. The reference, with example "
                       "responses, is at <https://www.droptracker.io/docs/api>.", loc),
                    allowed_mentions=AllowedMentions.none(),
                )

        except Exception as e:
            print(f"Error setting up ticket details: {e}")
            # Even if this fails, the ticket channel was created successfully
            await ticket_channel.send(
                tr("⚠️ There was an issue loading your player information, but your ticket is ready!\n"
                   "Please describe your issue and our team will help you shortly.", loc)
            )

async def load_and_update_player_data(discord_id: str, ticket_channel, loading_message,
                                      loc: str = "en"):
    """Background task to load account data and swap the placeholder card.

    ``loc`` is the opener's language (see build_ticket_snapshot)."""
    try:
        data = await get_data_for_ticket(discord_id)
        await loading_message.edit(components=build_ticket_snapshot(data, loc))
    except Exception as e:
        print(f"Error loading player data in background: {e}")
        try:
            await loading_message.edit(components=build_ticket_snapshot_error(loc))
        except Exception as edit_error:
            print(f"Failed to update loading message: {edit_error}")


def _get_data_for_ticket_sync(discord_id: str):
    """Fetch the account snapshot (plain values only) — runs in a thread pool.

    Returns None when the Discord user has no DropTracker user row;
    otherwise {"user": {...}, "players": [...]} where players may be empty.
    Everything is extracted to primitives before the session closes so the
    async renderer never touches detached ORM objects.
    """
    local_session = Session()
    try:
        user = local_session.query(User).filter_by(discord_id=str(discord_id)).first()
        if not user:
            return None

        user_data = {
            "user_id": user.user_id,
            "discord_id": user.discord_id,
            "username": user.username,
            "registered_ts": int(user.date_added.timestamp()) if user.date_added else None,
        }

        # Limit to prevent abuse
        players = local_session.query(Player).filter_by(user_id=user.user_id).limit(5).all()

        players_data = []
        for player in players:
            if not player.player_id:
                continue

            # Get player's groups efficiently using joins
            groups = local_session.query(Group.group_id, Group.group_name).join(
                user_group_association, Group.group_id == user_group_association.c.group_id
            ).filter(
                user_group_association.c.player_id == player.player_id,
                Group.group_id != 2  # Exclude global group
            ).limit(3).all()  # Limit groups shown

            # Get last drop info with limit to avoid scanning large tables
            last_drop_record = local_session.query(Drop.date_added).filter_by(
                player_id=player.player_id
            ).order_by(Drop.date_added.desc()).limit(1).first()

            # Get monthly total from Redis (fast)
            month_total = 0
            try:
                partition = datetime.now().year * 100 + datetime.now().month
                player_total_key = f"player:{player.player_id}:{partition}:total_loot"
                month_total = redis_client.get(player_total_key)
                month_total = int(month_total or 0)
            except Exception as e:
                print(f"Redis error for player {player.player_id}: {e}")

            players_data.append({
                "player_id": player.player_id,
                "player_name": player.player_name,
                "wom_id": player.wom_id,
                "account_hash": player.account_hash,
                "total_level": player.total_level,
                "last_drop_ts": int(last_drop_record.date_added.timestamp()) if last_drop_record and last_drop_record.date_added else None,
                "month_total": month_total,
                "groups": [(gid, gname) for gid, gname in groups],
            })

        return {"user": user_data, "players": players_data}

    except Exception as e:
        print(f"Error in get_data_for_ticket: {e}")
        return None
    finally:
        local_session.close()


async def get_data_for_ticket(discord_id: str):
    """Async wrapper that runs database operations in thread pool to avoid blocking"""
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(None, _get_data_for_ticket_sync, discord_id)
