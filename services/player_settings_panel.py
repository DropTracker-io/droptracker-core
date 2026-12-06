"""The `/settings` panel — player self-service configuration inside Discord.

Everything here already existed on the website settings page; this panel
mirrors it so a player never *has* to open the site for the common toggles:

- DM notifications (account changes, monthly recap, clan invites, and the
  supporter per-type submission DMs + minimum drop value).
- In-game event notifications (per-RSN type toggles — the same
  ``player_notification_prefs`` rows the website writes, enforced at
  plugin-inbox delivery time).
- Pings & visibility (submission pings in the global/clan servers, and the
  global-listing hide switch).
- My messages (members' own death, collection log, drop and personal best
  messages, per account — the same ``player_custom_messages`` rows the website
  and the plugin write, with the rules in :mod:`db.member_messages`). Deaths
  are also reachable as ``/death-message``.

Design follows :mod:`services.recap_buttons` / :mod:`services.entry_modifier`:
every component is persistent (state travels in the ``custom_id``), handlers
identify the presser by Discord id and only ever edit rows belonging to that
user, and each interaction uses its own short-lived Session. Storage semantics
deliberately mirror ``web_api/routes/me.py`` (the website settings API) so the
two surfaces can never disagree about what a row means.
"""
from __future__ import annotations

import json

from interactions import (
    ActionRow,
    Button,
    ButtonStyle,
    ComponentContext,
    Extension,
    Modal,
    ShortText,
    SlashContext,
    StringSelectMenu,
    StringSelectOption,
    listen,
    slash_command,
)
from interactions.api.events import Component, ModalCompletion

from db.app_logger import AppLogger
from db.member_messages import (
    MAX_MESSAGE_LENGTH,
    MAX_MESSAGES,
    MESSAGE_KINDS,
    MESSAGE_TYPE_DEATH,
    MESSAGE_TYPES,
    VIA_DISCORD,
    MemberMessageError,
    load_member_messages,
    member_message_group_status,
    store_member_messages,
)
from utils.i18n import ctx_locale, ldesc, msg, tr, tr_default
from db.models import (
    Player,
    PlayerNotificationPrefs,
    Session,
    User,
    UserConfiguration,
)

app_logger = AppLogger()

PREFIX = "pset:"
SETTINGS_URL = "https://www.droptracker.io/settings"

# ── DM notification keys (mirrors web_api/routes/me.py) ──────────────────────
# (key, label, description, default_on). default_on: an absent row means
# enabled — the opt-OUT shape (me.py _CONFIG_SETTINGS_DEFAULT_ON).
DM_OPTIONS = (
    ("dm_account_changes", msg("Account name changes"), msg("When a claimed RSN changes names"), False),
    ("dm_monthly_recap", msg("Monthly recap"), msg("Your recap card on the 1st of each month"), False),
    ("dm_clan_invites", msg("Clan event invites"), msg("When another clan challenges yours"), True),
    ("dm_drops", msg("Drops (supporter)"), msg("DM me my tracked drops"), False),
    ("dm_pbs", msg("Personal bests (supporter)"), msg("DM me new personal bests"), False),
    ("dm_cas", msg("Combat achievements (supporter)"), msg("DM me combat achievement unlocks"), False),
    ("dm_clogs", msg("Collection log (supporter)"), msg("DM me new collection log slots"), False),
    ("dm_pets", msg("Pets (supporter)"), msg("DM me pet drops"), False),
    ("dm_quests", msg("Quests (supporter)"), msg("DM me quest completions"), False),
    ("dm_deaths", msg("Deaths (supporter)"), msg("DM me my deaths"), False),
    ("dm_diaries", msg("Achievement diaries (supporter)"), msg("DM me diary completions"), False),
    ("dm_levels", msg("Level ups (supporter)"), msg("DM me level-ups"), False),
)
DM_MIN_VALUE_KEY = "dm_min_value"
DM_MIN_VALUE_MAX = 2_147_483_647

# ── In-game event notification types ─────────────────────────────────────────
# Keys come from the delivery-time source of truth; labels mirror
# web_api/routes/me.py _EVENT_PREF_LABELS (private there, so kept in sync by
# hand). event_task_progress is deliberately absent — client-toggle-only.
EVENT_PREF_LABELS = {
    "event_completion": msg("Task completions"),
    "event_line": msg("Bingo line completions"),
    "event_blackout": msg("Bingo blackouts"),
    "event_board_turn": msg("Board rolls & moves"),
    "event_board_roll_prompt": msg("Roll-the-dice prompts"),
    "event_lead_change": msg("Lead changes"),
    "event_started": msg("Event started"),
    "event_ended": msg("Event ended"),
    "event_window_opened": msg("Scoring window opens"),
    "event_window_closed": msg("Scoring window closes"),
    # Not an event type: the routine "Drop processed" chat line. Plugin
    # 6.0.10+ has its own toggle, which overrides this one.
    "drop_confirmation": msg("Drop processed confirmations"),
    # Not an event type: a clan admin's announcement sent in game.
    "clan_announcement": msg("Clan announcements"),
}


def _event_pref_types() -> tuple:
    from services.plugin_notifications import PLAYER_PREF_TYPES

    return PLAYER_PREF_TYPES


# ── Pure selection <-> state mapping (unit-tested) ───────────────────────────

def dm_updates_from_selection(selected: set) -> dict:
    """Multi-select submission -> {config_key: "true"/"false"} for every DM
    key (selected = enabled; everything else explicitly disabled, matching the
    website's store-both semantics for these keys)."""
    return {key: ("true" if key in selected else "false")
            for key, _label, _desc, _default in DM_OPTIONS}


def event_prefs_from_selection(selected: set, types) -> str:
    """Multi-select submission -> the ``player_notification_prefs.prefs`` JSON.
    Only explicit ``false`` is persisted (absent = enabled, so future types
    default on) — mirrors PUT /me/players/{id}/notification-prefs."""
    return json.dumps({t: False for t in types if t not in selected})


def death_messages_from_modal(responses: dict) -> list:
    """The death message modal's five boxes, in order. Blank boxes stay in —
    db.member_messages.normalize_messages drops them when saving, the same way
    it drops an empty row from the website's editor."""
    return [str((responses or {}).get(f"m{i}") or "") for i in range(1, MAX_MESSAGES + 1)]


def display_death_message(text: str) -> str:
    """A stored message shown in Discord: as a code span, so it reads exactly
    as written, with backticks swapped out so it cannot close the span."""
    return "`" + str(text).replace("`", "'") + "`"


_MAX_LISTED_GROUPS = 15


def describe_death_message_groups(groups, loc: str = "en") -> str:
    """Where an account's message is posted, and why not everywhere."""
    if not groups:
        return tr("no clans yet", loc)
    parts = []
    for group in list(groups)[:_MAX_LISTED_GROUPS]:
        name = group.get("name") or tr("Group {id}", loc, id=group.get("id"))
        if group.get("blocked"):
            parts.append(tr("{name} (blocked by its leaders)", loc, name=name))
        elif group.get("allowed"):
            parts.append(f"**{name}**")
        else:
            parts.append(tr("{name} (not switched on)", loc, name=name))
    extra = len(groups) - _MAX_LISTED_GROUPS
    if extra > 0:
        parts.append(tr("and {count} more", loc, count=extra))
    return " · ".join(parts)


# ── DB helpers (one short-lived session per interaction) ─────────────────────

def _resolve_user_id(discord_id: str):
    s = Session()
    try:
        row = (s.query(User.user_id)
               .filter(User.discord_id == str(discord_id)).first())
        return int(row[0]) if row else None
    finally:
        s.close()


def _config_map(s, user_id: int) -> dict:
    rows = (s.query(UserConfiguration.config_key, UserConfiguration.config_value)
            .filter(UserConfiguration.user_id == user_id).all())
    return {k: v for k, v in rows}


def _dm_state(user_id: int) -> tuple[dict, int]:
    """({key: enabled}, dm_min_value)."""
    s = Session()
    try:
        cfg = _config_map(s, user_id)
        state = {}
        for key, _label, _desc, default_on in DM_OPTIONS:
            raw = cfg.get(key)
            if raw is None:
                state[key] = default_on
            elif default_on:
                state[key] = str(raw).lower() not in ("false", "0")
            else:
                state[key] = str(raw).lower() in ("true", "1")
        try:
            min_value = int(cfg.get(DM_MIN_VALUE_KEY) or 0)
        except (TypeError, ValueError):
            min_value = 0
        return state, min_value
    finally:
        s.close()


def _set_config_values(user_id: int, updates: dict) -> None:
    s = Session()
    try:
        existing = {
            row.config_key: row
            for row in s.query(UserConfiguration)
            .filter(UserConfiguration.user_id == user_id,
                    UserConfiguration.config_key.in_(list(updates)))
            .all()
        }
        for key, value in updates.items():
            row = existing.get(key)
            if row:
                row.config_value = value
            else:
                s.add(UserConfiguration(user_id=user_id, config_key=key,
                                        config_value=value))
        s.commit()
    finally:
        s.close()


def _players(user_id: int) -> list:
    s = Session()
    try:
        return [
            {"id": p.player_id, "name": p.player_name}
            for p in s.query(Player).filter(Player.user_id == user_id)
            .order_by(Player.player_name.asc()).all()
        ]
    finally:
        s.close()


def _event_prefs_state(player_id: int, types) -> dict:
    s = Session()
    try:
        row = (s.query(PlayerNotificationPrefs)
               .filter(PlayerNotificationPrefs.player_id == player_id).first())
        disabled = set()
        if row is not None:
            try:
                raw = json.loads(row.prefs or "{}")
                disabled = {k for k, v in raw.items() if v is False}
            except (TypeError, ValueError):
                disabled = set()
        return {t: (t not in disabled) for t in types}
    finally:
        s.close()


def _save_event_prefs(user_id: int, player_id: int, prefs_json: str) -> bool:
    """Write one owned account's prefs; False when the account isn't theirs
    (defensive — the select only ever lists their own accounts)."""
    s = Session()
    try:
        player = (s.query(Player)
                  .filter(Player.player_id == player_id,
                          Player.user_id == user_id).first())
        if not player:
            return False
        row = (s.query(PlayerNotificationPrefs)
               .filter(PlayerNotificationPrefs.player_id == player_id).first())
        if row is None:
            row = PlayerNotificationPrefs(player_id=player_id, prefs="{}")
            s.add(row)
        row.prefs = prefs_json
        s.commit()
        return True
    finally:
        s.close()


def _ping_state(user_id: int) -> dict:
    s = Session()
    try:
        user = s.query(User).filter(User.user_id == user_id).first()
        return {
            "global_ping": bool(user and user.global_ping),
            "group_ping": bool(user and user.group_ping),
            "never_ping": bool(user and user.never_ping),
            "hidden": bool(user and user.hidden),
        }
    finally:
        s.close()


def _save_ping_state(user_id: int, selected: set) -> None:
    s = Session()
    try:
        user = s.query(User).filter(User.user_id == user_id).first()
        if not user:
            return
        user.global_ping = "global" in selected
        user.group_ping = "group" in selected
        # The master no-pings override tracks the two toggles: nothing
        # selected reads as "never ping me", either selected clears it.
        user.never_ping = not (user.global_ping or user.group_ping)
        user.hidden = "visible" not in selected
        s.commit()
    finally:
        s.close()


def _death_message_state(user_id: int, player_id: int, message_type: str = MESSAGE_TYPE_DEATH):
    """{name, messages, groups} for one owned account and one message type, or
    None when the account isn't the user's."""
    s = Session()
    try:
        player = (s.query(Player)
                  .filter(Player.player_id == player_id,
                          Player.user_id == user_id).first())
        if not player:
            return None
        return {
            "name": player.player_name,
            "messages": load_member_messages(s, player_id, message_type),
            "groups": member_message_group_status(s, player_id, message_type),
        }
    finally:
        s.close()


def _save_death_messages(user_id: int, player_id: int, messages: list,
                         message_type: str = MESSAGE_TYPE_DEATH):
    """(saved list, None) or (None, reason to show the member)."""
    s = Session()
    try:
        player = (s.query(Player)
                  .filter(Player.player_id == player_id,
                          Player.user_id == user_id).first())
        if not player:
            return None, msg("That account isn't linked to you.")
        try:
            saved = store_member_messages(
                s, player_id, messages, via=VIA_DISCORD, user_id=user_id,
                message_type=message_type)
        except MemberMessageError as exc:
            s.rollback()
            return None, str(exc)
        s.commit()
        return saved, None
    finally:
        s.close()


# ── Panel builders ───────────────────────────────────────────────────────────

def _back_button(loc: str = "en") -> Button:
    return Button(style=ButtonStyle.SECONDARY, label=tr("← Back", loc),
                  custom_id=f"{PREFIX}home")


def build_main_panel(saved: str = "", loc: str = "en") -> tuple[str, list]:
    content = saved + tr(
        "## ⚙️ DropTracker settings\n"
        "Configure your notifications and privacy right here — no website "
        "needed. (Everything is also on [the settings page]({url}).)",
        loc, url=SETTINGS_URL,
    )
    row = ActionRow(
        Button(style=ButtonStyle.PRIMARY, label=tr("DM notifications", loc),
               emoji="🔔", custom_id=f"{PREFIX}dms"),
        Button(style=ButtonStyle.PRIMARY, label=tr("In-game notifications", loc),
               emoji="🎮", custom_id=f"{PREFIX}ig"),
        Button(style=ButtonStyle.PRIMARY, label=tr("Pings & visibility", loc),
               emoji="👁️", custom_id=f"{PREFIX}pings"),
        Button(style=ButtonStyle.PRIMARY, label=tr("My messages", loc),
               emoji="💬", custom_id=f"{PREFIX}dmsg"),
    )
    return content, [row]


def build_dms_panel(user_id: int, saved: str = "", loc: str = "en") -> tuple[str, list]:
    state, min_value = _dm_state(user_id)
    content = saved + tr(
        "## 🔔 DM notifications\n"
        "Tick the messages you want me to DM you. Submission DMs (drops, PBs, "
        "…) need an active **supporter** subscription to actually send — the "
        "choices save either way.",
        loc,
    ) + "\n" + (
        tr("Minimum drop value for drop DMs: **{value} GP**", loc, value=f"{min_value:,}")
        if min_value else
        tr("Minimum drop value for drop DMs: **0 GP** (every tracked drop)", loc)
    )
    select = StringSelectMenu(
        *[
            StringSelectOption(label=tr(label, loc), value=key, description=tr(desc, loc),
                               default=state[key])
            for key, label, desc, _default in DM_OPTIONS
        ],
        placeholder=tr("Choose which DMs you receive…", loc),
        min_values=0,
        max_values=len(DM_OPTIONS),
        custom_id=f"{PREFIX}dms:set",
    )
    buttons = ActionRow(
        _back_button(loc),
        Button(style=ButtonStyle.SECONDARY, label=tr("Minimum drop value…", loc),
               emoji="💰", custom_id=f"{PREFIX}dms:minval"),
    )
    return content, [ActionRow(select), buttons]


def build_ig_panel(user_id: int, player_id=None, saved: str = "", loc: str = "en") -> tuple[str, list]:
    players = _players(user_id)
    if not players:
        content = tr(
            "## 🎮 In-game notifications\n"
            "You haven't claimed a RuneScape account yet — use `/claim-rsn` "
            "first, then come back here.",
            loc,
        )
        return content, [ActionRow(_back_button(loc))]

    if player_id is None and len(players) > 1:
        content = saved + tr(
            "## 🎮 In-game notifications\n"
            "Which account do you want to configure?",
            loc,
        )
        select = StringSelectMenu(
            *[StringSelectOption(label=p["name"], value=str(p["id"]))
              for p in players[:25]],
            placeholder=tr("Pick an account…", loc),
            custom_id=f"{PREFIX}ig:acct",
        )
        return content, [ActionRow(select), ActionRow(_back_button(loc))]

    target = next((p for p in players if p["id"] == player_id), players[0])
    types = _event_pref_types()
    state = _event_prefs_state(target["id"], types)
    content = saved + tr(
        "## 🎮 In-game notifications — `{account}`\n"
        "Which event notifications the RuneLite plugin shows you in-game, "
        "and whether you get the *Drop processed* chat line. "
        "Task-progress ticks are muted in the plugin's own settings "
        "(*Task progress notifications*), and a plugin that has its own "
        "*Drop confirmations* setting uses that instead of this one.",
        loc, account=target["name"],
    )
    select = StringSelectMenu(
        *[
            StringSelectOption(label=tr(EVENT_PREF_LABELS[t], loc) if t in EVENT_PREF_LABELS else t,
                               value=t, default=state[t])
            for t in types
        ],
        placeholder=tr("Choose which in-game notifications you receive…", loc),
        min_values=0,
        max_values=len(types),
        custom_id=f"{PREFIX}ig:set:{target['id']}",
    )
    return content, [ActionRow(select), ActionRow(_back_button(loc))]


def build_pings_panel(user_id: int, saved: str = "", loc: str = "en") -> tuple[str, list]:
    state = _ping_state(user_id)
    content = saved + tr(
        "## 👁️ Pings & visibility\n"
        "Whether I @mention you when your submissions post to Discord, and "
        "whether your accounts appear in global listings. Unticking both ping "
        "options means you're never pinged.\n"
        "*(Hide a single account instead with `/hideme`.)*",
        loc,
    )
    select = StringSelectMenu(
        StringSelectOption(
            label=tr("Ping me in the global server", loc), value="global",
            description=tr("Mentions on your submissions in the DropTracker server", loc),
            default=state["global_ping"] and not state["never_ping"]),
        StringSelectOption(
            label=tr("Ping me in my clan's server(s)", loc), value="group",
            description=tr("Mentions on your submissions in clan servers", loc),
            default=state["group_ping"] and not state["never_ping"]),
        StringSelectOption(
            label=tr("Show my accounts in global listings", loc), value="visible",
            description=tr("Leaderboards, the global server, search", loc),
            default=not state["hidden"]),
        placeholder=tr("Choose your ping & visibility options…", loc),
        min_values=0,
        max_values=3,
        custom_id=f"{PREFIX}pings:set",
    )
    return content, [ActionRow(select), ActionRow(_back_button(loc))]


# The modal's custom_id carries the account it edits, like the component ids do:
# "dmsgsave:<player>" for deaths (as it always was), "dmsgsave:<type>:<player>"
# for the other message types.
DEATH_MESSAGE_MODAL_PREFIX = f"{PREFIX}dmsgsave:"

# How each message type is titled in the panel.
_MESSAGE_TITLES = {
    "death": ("💀", msg("Death message"), msg("What your clans see when you die.")),
    "clog": ("📖", msg("Collection log message"), msg("What your clans see when you log a new collection log slot.")),
    "drop": ("💰", msg("Drop message"), msg("What your clans see when you get a drop they announce.")),
    "pb": ("⏱️", msg("Personal best message"), msg("What your clans see when you set a personal best.")),
}

# Whole sentences per message type (a translated noun can't be glued into a
# Dutch sentence): (which account?, no messages yet, modal title, cleared note).
_MESSAGE_SENTENCES = {
    "death": (
        msg("Which account's death message do you want to change?"),
        msg("*No messages yet — your clans use their own death message.*"),
        msg("Your death messages"),
        msg("✅ **Cleared.** Your clans will use their own death message.\n"),
    ),
    "clog": (
        msg("Which account's collection log message do you want to change?"),
        msg("*No messages yet — your clans use their own collection log message.*"),
        msg("Your collection log messages"),
        msg("✅ **Cleared.** Your clans will use their own collection log message.\n"),
    ),
    "drop": (
        msg("Which account's drop message do you want to change?"),
        msg("*No messages yet — your clans use their own drop message.*"),
        msg("Your drop messages"),
        msg("✅ **Cleared.** Your clans will use their own drop message.\n"),
    ),
    "pb": (
        msg("Which account's personal best message do you want to change?"),
        msg("*No messages yet — your clans use their own personal best message.*"),
        msg("Your personal best messages"),
        msg("✅ **Cleared.** Your clans will use their own personal best message.\n"),
    ),
}


def _message_sentence(message_type: str, index: int, loc: str) -> str:
    sentences = _MESSAGE_SENTENCES.get(message_type)
    if sentences is not None:
        return tr(sentences[index], loc)
    # A message type added to db.member_messages without sentences here yet.
    noun = MESSAGE_KINDS[message_type].noun
    return (
        f"Which account's {noun} message do you want to change?",
        f"*No messages yet — your clans use their own {noun} message.*",
        f"Your {noun} messages",
        f"✅ **Cleared.** Your clans will use their own {noun} message.\n",
    )[index]


def _msg_action(message_type: str, rest: str = "") -> str:
    """A component custom_id for the messages panel: ``dmsg`` / ``dmsg@clog``."""
    head = "dmsg" if message_type == MESSAGE_TYPE_DEATH else f"dmsg@{message_type}"
    return f"{PREFIX}{head}{':' + rest if rest else ''}"


def parse_msg_action(action: str):
    """``(message_type, rest)`` for a messages-panel action, else None.

    ``dmsg``, ``dmsg:acct``, ``dmsg:edit:9`` are deaths, as before this panel
    covered other types; ``dmsg@clog:edit:9`` names its type.
    """
    head, _, rest = action.partition(":")
    if head == "dmsg":
        return MESSAGE_TYPE_DEATH, rest
    if head.startswith("dmsg@"):
        message_type = head[len("dmsg@"):]
        if message_type in MESSAGE_KINDS:
            return message_type, rest
    return None


def _modal_id(message_type: str, player_id: int) -> str:
    if message_type == MESSAGE_TYPE_DEATH:
        return f"{DEATH_MESSAGE_MODAL_PREFIX}{player_id}"
    return f"{DEATH_MESSAGE_MODAL_PREFIX}{message_type}:{player_id}"


def parse_modal_id(custom_id: str):
    """``(message_type, player_id)`` for a messages modal, else None."""
    tail = (custom_id or "")[len(DEATH_MESSAGE_MODAL_PREFIX):]
    message_type, _, raw_id = tail.rpartition(":")
    message_type = message_type or MESSAGE_TYPE_DEATH
    if message_type not in MESSAGE_KINDS:
        return None
    try:
        return message_type, int(raw_id)
    except ValueError:
        return None


def _type_picker(message_type: str, player_id, loc: str = "en") -> StringSelectMenu:
    """Switch between message types, staying on the same account."""
    return StringSelectMenu(
        *[
            StringSelectOption(
                label=tr(_MESSAGE_TITLES[t][1], loc), value=t, emoji=_MESSAGE_TITLES[t][0],
                default=t == message_type,
            )
            for t in MESSAGE_TYPES
        ],
        placeholder=tr("Which message?", loc),
        custom_id=f"{PREFIX}dmsg:type:{player_id if player_id is not None else ''}",
    )


def build_death_message_panel(user_id: int, player_id=None, saved: str = "",
                              message_type: str = MESSAGE_TYPE_DEATH,
                              loc: str = "en") -> tuple[str, list]:
    kind = MESSAGE_KINDS[message_type]
    emoji, title, what = _MESSAGE_TITLES[message_type]
    title, what = tr(title, loc), tr(what, loc)
    players = _players(user_id)
    if not players:
        content = f"## {emoji} {title}\n" + tr(
            "You haven't claimed a RuneScape account yet — use `/claim-rsn` "
            "first, then come back here.",
            loc,
        )
        return content, [ActionRow(_back_button(loc))]

    if player_id is None and len(players) > 1:
        content = (
            f"{saved}## {emoji} {title}\n"
            + _message_sentence(message_type, 0, loc)
        )
        select = StringSelectMenu(
            *[StringSelectOption(label=p["name"], value=str(p["id"]))
              for p in players[:25]],
            placeholder=tr("Pick an account…", loc),
            custom_id=_msg_action(message_type, "acct"),
        )
        return content, [
            ActionRow(select), ActionRow(_type_picker(message_type, None, loc)), ActionRow(_back_button(loc)),
        ]

    target = next((p for p in players if p["id"] == player_id), players[0])
    state = _death_message_state(user_id, target["id"], message_type=message_type) or {
        "messages": [], "groups": [],
    }
    lines = [
        f"{saved}## {emoji} {title} — `{target['name']}`",
        what + " " + tr(
            "One of your messages is picked at random each time, in every "
            "clan whose leaders let members write their own.",
            loc,
        ),
    ]
    if state["messages"]:
        lines.append(tr("**Your messages**", loc))
        lines.extend(
            f"{i}. {display_death_message(message)}"
            for i, message in enumerate(state["messages"], start=1)
        )
    else:
        lines.append(_message_sentence(message_type, 1, loc))
    lines.append(tr("**Posted in:** {clans}", loc,
                    clans=describe_death_message_groups(state["groups"], loc)))
    lines.append(tr(
        "-# Placeholders: {tokens}. Up to {max_messages} messages, {max_length} characters "
        "each, no links or mentions. Also on the website and in the RuneLite plugin.",
        loc,
        tokens=" ".join(f"`{doc['token']}`" for doc in kind.tokens),
        max_messages=MAX_MESSAGES,
        max_length=MAX_MESSAGE_LENGTH,
    ))
    buttons = [
        Button(style=ButtonStyle.PRIMARY, label=tr("Edit messages…", loc), emoji="✏️",
               custom_id=_msg_action(message_type, f"edit:{target['id']}")),
        Button(style=ButtonStyle.DANGER, label=tr("Clear", loc),
               custom_id=_msg_action(message_type, f"clear:{target['id']}"),
               disabled=not state["messages"]),
    ]
    if len(players) > 1:
        buttons.append(Button(style=ButtonStyle.SECONDARY, label=tr("Other account", loc),
                              custom_id=_msg_action(message_type)))
    buttons.append(_back_button(loc))
    return "\n".join(lines), [
        ActionRow(_type_picker(message_type, target["id"], loc)), ActionRow(*buttons),
    ]


def build_death_message_modal(player_id: int, messages: list,
                              message_type: str = MESSAGE_TYPE_DEATH,
                              loc: str = "en") -> Modal:
    """Five boxes, one message each, filled with what is saved now."""
    kind = MESSAGE_KINDS[message_type]
    boxes = []
    for i in range(MAX_MESSAGES):
        kwargs = {
            "label": tr("Message {number}", loc, number=i + 1),
            "custom_id": f"m{i + 1}",
            # A default example (marked in db.member_messages): placeholders kept.
            "placeholder": tr_default(kind.example, loc),
            "required": False,
            "max_length": MAX_MESSAGE_LENGTH,
        }
        if i < len(messages) and messages[i]:
            kwargs["value"] = messages[i]
        boxes.append(ShortText(**kwargs))
    return Modal(*boxes, title=_message_sentence(message_type, 2, loc),
                 custom_id=_modal_id(message_type, player_id))


SAVED = msg("✅ **Saved.**\n")


def _cleared_note(message_type: str, loc: str = "en") -> str:
    return _message_sentence(message_type, 3, loc)


async def handle_death_message_modal(ctx) -> None:
    """Saves a messages modal's five boxes and answers with the updated
    panel, or with the rule the messages broke. Module-level so it is
    testable without the interactions Extension machinery."""
    parsed = parse_modal_id(ctx.custom_id)
    if parsed is None:
        return
    message_type, player_id = parsed
    loc = ctx_locale(ctx)
    user_id = _resolve_user_id(str(ctx.author.id))
    if user_id is None:
        await ctx.send(tr("I couldn't find your DropTracker account.", loc), ephemeral=True)
        return
    try:
        messages = death_messages_from_modal(ctx.responses)
        if message_type == MESSAGE_TYPE_DEATH:
            saved, error = _save_death_messages(user_id, player_id, messages)
        else:
            saved, error = _save_death_messages(user_id, player_id, messages,
                                                message_type=message_type)
        if error:
            await ctx.send(
                tr("⚠️ **Not saved:** {error}\nPress **Edit messages…** to try again.",
                   loc, error=tr(error, loc)),
                ephemeral=True)
            return
        note = tr(SAVED, loc) if saved else _cleared_note(message_type, loc)
        content, components = build_death_message_panel(
            user_id, player_id=player_id, saved=note, message_type=message_type, loc=loc)
        await ctx.send(content, components=components, ephemeral=True)
    except Exception as e:
        app_logger.log(log_type="error",
                       data=f"/settings {message_type} message save failed: {e}",
                       app_name="core", description="player_settings_panel")
        await ctx.send(tr("Something went wrong saving that — try again.", loc), ephemeral=True)


class PlayerSettingsPanel(Extension):
    @slash_command(
        name="settings",
        description=ldesc("Configure your DropTracker notifications & privacy without leaving Discord"),
    )
    async def settings_cmd(self, ctx: SlashContext):
        loc = ctx_locale(ctx)
        user_id = _resolve_user_id(str(ctx.author.id))
        if user_id is None:
            await ctx.send(
                tr("I couldn't find a DropTracker account for you yet — claim an "
                   "account with `/claim-rsn` (or sign in once at "
                   "{url}) and try again.", loc, url=SETTINGS_URL),
                ephemeral=True,
            )
            return
        content, components = build_main_panel(loc=loc)
        await ctx.send(content, components=components, ephemeral=True)

    @slash_command(
        name="death-message",
        description=ldesc("Write what your clan sees when you die"),
    )
    async def death_message_cmd(self, ctx: SlashContext):
        loc = ctx_locale(ctx)
        user_id = _resolve_user_id(str(ctx.author.id))
        if user_id is None:
            await ctx.send(
                tr("I couldn't find a DropTracker account for you yet — claim an "
                   "account with `/claim-rsn` (or sign in once at "
                   "{url}) and try again.", loc, url=SETTINGS_URL),
                ephemeral=True,
            )
            return
        content, components = build_death_message_panel(user_id, loc=loc)
        await ctx.send(content, components=components, ephemeral=True)

    @listen(Component)
    async def on_component(self, event: Component):
        ctx: ComponentContext = event.ctx
        custom_id = ctx.custom_id or ""
        if not custom_id.startswith(PREFIX):
            return
        try:
            await self._route(ctx, custom_id[len(PREFIX):])
        except Exception as e:
            app_logger.log(log_type="error",
                           data=f"/settings panel failed on {custom_id}: {e}",
                           app_name="core", description="player_settings_panel")
            try:
                await ctx.send(tr("Something went wrong — try `/settings` again.", ctx_locale(ctx)),
                               ephemeral=True)
            except Exception:
                pass

    async def _route(self, ctx: ComponentContext, action: str):
        loc = ctx_locale(ctx)
        saved_note = tr(SAVED, loc)
        user_id = _resolve_user_id(str(ctx.author.id))
        if user_id is None:
            await ctx.send(
                tr("I couldn't find a DropTracker account for you — use "
                   "`/claim-rsn` first.", loc), ephemeral=True)
            return

        if action == "home":
            content, components = build_main_panel(loc=loc)
        elif action == "dms":
            content, components = build_dms_panel(user_id, loc=loc)
        elif action == "dms:set":
            _set_config_values(user_id, dm_updates_from_selection(set(ctx.values)))
            content, components = build_dms_panel(user_id, saved=saved_note, loc=loc)
        elif action == "dms:minval":
            modal = Modal(
                ShortText(
                    label=tr("Minimum drop value (GP) for drop DMs", loc),
                    custom_id="value",
                    placeholder=tr("e.g. 1000000 — 0 for every tracked drop", loc),
                    required=True,
                ),
                title=tr("Minimum drop value", loc),
                custom_id=f"{PREFIX}minval",
            )
            await ctx.send_modal(modal)
            return
        elif action == "ig":
            content, components = build_ig_panel(user_id, loc=loc)
        elif action == "ig:acct":
            try:
                player_id = int(ctx.values[0])
            except (ValueError, IndexError):
                return
            content, components = build_ig_panel(user_id, player_id=player_id, loc=loc)
        elif action.startswith("ig:set:"):
            try:
                player_id = int(action.rsplit(":", 1)[1])
            except ValueError:
                return
            types = _event_pref_types()
            ok = _save_event_prefs(
                user_id, player_id,
                event_prefs_from_selection(set(ctx.values), types))
            content, components = build_ig_panel(
                user_id, player_id=player_id,
                saved=saved_note if ok else tr("⚠️ **That account isn't linked to you.**\n", loc),
                loc=loc)
        elif action == "pings":
            content, components = build_pings_panel(user_id, loc=loc)
        elif action == "pings:set":
            _save_ping_state(user_id, set(ctx.values))
            content, components = build_pings_panel(user_id, saved=saved_note, loc=loc)
        elif parse_msg_action(action) is not None:
            message_type, rest = parse_msg_action(action)
            if rest.startswith("type:"):
                # The type picker: values[0] is the type, the id the account.
                chosen = (ctx.values or [MESSAGE_TYPE_DEATH])[0]
                if chosen not in MESSAGE_KINDS:
                    return
                raw_id = rest[len("type:"):]
                content, components = build_death_message_panel(
                    user_id, player_id=int(raw_id) if raw_id.isdigit() else None,
                    message_type=chosen, loc=loc)
            elif rest == "":
                content, components = build_death_message_panel(
                    user_id, message_type=message_type, loc=loc)
            elif rest == "acct":
                try:
                    player_id = int(ctx.values[0])
                except (ValueError, IndexError):
                    return
                content, components = build_death_message_panel(
                    user_id, player_id=player_id, message_type=message_type, loc=loc)
            elif rest.startswith("edit:"):
                try:
                    player_id = int(rest.rsplit(":", 1)[1])
                except ValueError:
                    return
                state = _death_message_state(user_id, player_id, message_type=message_type)
                if state is None:
                    await ctx.send(tr("That account isn't linked to you.", loc), ephemeral=True)
                    return
                await ctx.send_modal(build_death_message_modal(
                    player_id, state["messages"], message_type=message_type, loc=loc))
                return
            elif rest.startswith("clear:"):
                try:
                    player_id = int(rest.rsplit(":", 1)[1])
                except ValueError:
                    return
                _saved, error = _save_death_messages(
                    user_id, player_id, [], message_type=message_type)
                content, components = build_death_message_panel(
                    user_id, player_id=player_id, message_type=message_type,
                    saved=f"⚠️ **{tr(error, loc)}**\n" if error else _cleared_note(message_type, loc),
                    loc=loc)
            else:
                return
        else:
            return
        await ctx.edit_origin(content=content, components=components)

    @listen(ModalCompletion)
    async def on_modal(self, event: ModalCompletion):
        ctx = event.ctx
        if (ctx.custom_id or "").startswith(DEATH_MESSAGE_MODAL_PREFIX):
            await handle_death_message_modal(ctx)
            return
        if ctx.custom_id != f"{PREFIX}minval":
            return
        loc = ctx_locale(ctx)
        user_id = _resolve_user_id(str(ctx.author.id))
        if user_id is None:
            await ctx.send(tr("I couldn't find your DropTracker account.", loc),
                           ephemeral=True)
            return
        raw = (ctx.responses.get("value") or "").strip()
        cleaned = raw.replace(",", "").replace(" ", "").lower()
        # Accept shorthand ("5m", "250k") — it's how players write GP.
        multiplier = 1
        if cleaned.endswith("k"):
            multiplier, cleaned = 1_000, cleaned[:-1]
        elif cleaned.endswith("m"):
            multiplier, cleaned = 1_000_000, cleaned[:-1]
        elif cleaned.endswith("b"):
            multiplier, cleaned = 1_000_000_000, cleaned[:-1]
        try:
            value = int(float(cleaned) * multiplier)
        except (TypeError, ValueError):
            await ctx.send(tr("That doesn't look like a GP amount — try e.g. "
                              "`1000000`, `1m` or `250k`.", loc), ephemeral=True)
            return
        if value < 0 or value > DM_MIN_VALUE_MAX:
            await ctx.send(tr("That amount is out of range.", loc), ephemeral=True)
            return
        _set_config_values(user_id, {DM_MIN_VALUE_KEY: str(value)})
        if value == 0:
            reply = tr("✅ Drop DMs will now cover every tracked drop.", loc)
        else:
            reply = tr("✅ Drop DMs will now cover drops worth **{value} GP** or more.",
                       loc, value=f"{value:,}")
        await ctx.send(reply, ephemeral=True)


def setup(bot):
    PlayerSettingsPanel(bot)
