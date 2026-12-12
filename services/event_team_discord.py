"""Per-team Discord channels & roles (web53a) — desired-state model.

``web_event_team_discord`` holds one row per (team, guild) that should carry
an auto-created team role and/or team channel. The Web API only ever writes
*desired* state here — :func:`sync_event_team_discord` from the config PUT and
the team/lifecycle mutation routes, :func:`retire_event_team_discord` from
``end_event``, plus ``members_dirty`` flips from every roster mutation — and
never opens a Discord connection. The core bot's
``reconcile_event_team_discord`` task (services/event_team_discord_bot.py,
driven from bots/main.py) is the only place that talks to Discord: it creates
the role + channel (a text channel, or a thread inside the configured forum
channel), syncs role/thread membership against the materialized roster, and
writes back ``role_id``/``channel_id``.

Config lives as JSON on ``web_events.team_discord_config`` (event scope,
targeting ``Event.discord_guild_id``) and — clan-vs-clan only — on
``web_event_groups.team_discord_config`` (each clan provisions its OWN teams
into its OWN ``discord_guild_id``; deliberately no inheritance, nothing is
created in a clan's server unasked). Merge semantics in
:func:`effective_team_discord_config`.

Module-level imports are stdlib-only on purpose (the unit tests load this file
directly — see services/event_notifications.py); DB models are lazy-imported
inside functions.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Optional

# Redis list of Discord roles/channels orphaned by a *hard delete* (event or
# single team): the rows are FK-wiped immediately, so the bot could never see
# them — the Web API pushes ``{"guild_id","role_id","channel_id"}`` JSON here
# and the reconciler drains it best-effort (the events:sched:orphans pattern).
ORPHAN_TEAM_DISCORD_KEY = "events:team_discord:orphans"

# Redis SET of event ids whose board may have visually changed (web54a):
# ``event_engine._publish`` SADDs on every event frame; the bot's team-board
# refresher SPOPs and re-checks only those events' team posts (each row's
# ``board_state_hash`` then filters to boards that actually changed, so a
# noisy event doesn't re-screenshot unchanged team views).
TEAM_BOARD_DIRTY_KEY = "events:team_board:dirty"

# Statuses whose team channel EXISTS and may be written to — the gate every
# "send something into the team channel" query uses (board post, lootboard,
# team notifications). Note that it deliberately includes ``failed``.
#
# ``sync_status`` describes ROLE/CHANNEL PROVISIONING, not the bot's ability
# to post: the overwhelmingly common failure is the DropTracker role sitting
# below the team roles, which breaks member sync and nothing else. Gating the
# posting surfaces on ``synced`` therefore blacked out a channel the bot could
# still write to perfectly well — on 2026-09-01 one such row (event 46, team
# 104) meant a team's board post froze 30 seconds after it was created and its
# channel received no lootboard and not one event notification for a whole
# two-week event. A row is excluded only when its channel is on its way out.
LIVE_CHANNEL_STATUSES = ("pending", "synced", "failed")

# Natural-end grace: roles/channels of a 'delete_48h' event stay usable this
# long after the event ends (wrap-up pings), then the reconciler tears them
# down. A hard delete ignores this and tears down immediately.
END_GRACE = timedelta(hours=48)

# Message types a team channel can receive, with per-team defaults (editable
# by the team captain when leadership is enabled + captain_config is on, else
# by event admins). All team-scoped except event_lead_change, which posts to
# EVERY team channel (each team cares who leads).
#
# These static defaults are only the LAST fallback: a team's effective
# toggles/verbosity INHERIT from the scope's configured event verbosity
# (web_events.message_config / the clan's web48a override) until the team
# explicitly changes a knob — see :func:`inherited_team_defaults`. The one
# exception is event_board_roll_prompt: it is team-channel-native (its
# event-level toggle exists only as an opt-in mirror for main channels, and
# defaults OFF there), so inheriting it would silence roll prompts everywhere
# — it stays ON for team channels unless the team turns it off.
DEFAULT_TEAM_MESSAGE_TOGGLES = {
    "event_completion": True,
    "event_task_progress": True,
    "event_line": True,
    "event_blackout": True,
    "event_lead_change": True,
    "event_board_turn": True,
    "event_board_roll_prompt": True,
    # Board items and attacks: posts to the acting team's channel and, for an
    # attack, the target's too.
    "event_board_action": True,
    # Loot Sweep verbosity — inherits the event-level toggles (individual item
    # receipts default off; subset + whole-set completions default on).
    "event_sweep_item": False,
    "event_sweep_group": True,
    "event_sweep_set": True,
    # Conquest (web123a): "your tile is under attack / breached / taken",
    # posted to the DEFENDING team's channel only.
    "event_conquest_alert": True,
}

# Types never inherited from the event config: the roll prompt (see above) and
# the Conquest attack alert, which has no main-channel counterpart (it is off
# there by default and only means something in the defender's own channel).
_NEVER_INHERITED_TOGGLES = ("event_board_roll_prompt", "event_conquest_alert")

# Which team-channel messages mention @TeamRole. Send-toggles say "post it";
# these say "ping for it". Defaults keep pings for the actionable/celebratory
# moments and stay quiet for the high-frequency ones (progress ticks, dice
# results) — the anti-spam half of the captain-notifications feature.
DEFAULT_TEAM_MESSAGE_PINGS = {
    "event_completion": True,
    "event_task_progress": False,
    "event_line": True,
    "event_blackout": True,
    "event_lead_change": True,
    "event_board_turn": False,
    "event_board_roll_prompt": True,
    "event_board_action": False,
    # Ping for the celebratory set/subset completions; stay quiet for the
    # high-frequency individual item receipts.
    "event_sweep_item": False,
    "event_sweep_group": True,
    "event_sweep_set": True,
    # Conquest attack alerts are the "act now" message: ping.
    "event_conquest_alert": True,
}

# Progress verbosity for team channels ('off'|'milestones'|'all') when the
# scope has NO event verbosity to inherit (never in practice — the effective
# event config always carries a mode). 'milestones' keeps a fast-KC task to
# three posts.
DEFAULT_TEAM_TASK_PROGRESS = "milestones"

DEFAULT_TEAM_DISCORD_CONFIG = {
    "channels_enabled": False,
    "roles_enabled": False,
    # Temporary per-team VOICE channels: created alongside (or instead of) the
    # text channel, gated by the same team role, placed in the same category,
    # and torn down under the same retention rules.
    "voice_enabled": False,
    # Snowflake of a FORUM channel: when set, team channels are auto-created
    # threads inside it instead of guild text channels. WARNING: Discord
    # threads have no per-thread permissions, so every team can read every
    # other team's thread — use category_channel_id for private team channels.
    "forum_channel_id": None,
    # Snowflake of a CATEGORY channel: when set (and no forum), each team's
    # text channel is created INSIDE this category, so per-team permission
    # overwrites (role-restricted) actually isolate teams from one another.
    "category_channel_id": None,
    # EVENT_TEAM_DISCORD_RETENTIONS — what happens on natural event end.
    "retention": "delete_48h",
    # Whether team captains (leadership feature) may edit their own team's
    # notification toggles; off = event admins only.
    "captain_config": True,
    # Per-team overrides: {"<team_id>": {"role": bool, "channel": bool,
    # "toggles": {...}, "pings": {...}, "task_progress": mode}}. Absent team =
    # both on + inherited defaults.
    "teams": {},
}


def effective_team_discord_config(raw_json) -> dict:
    """Defaults overlaid with the stored JSON; corrupt JSON/unknown keys are
    ignored (a bad config must never break a sync or a send)."""
    import json

    config = {
        "channels_enabled": DEFAULT_TEAM_DISCORD_CONFIG["channels_enabled"],
        "roles_enabled": DEFAULT_TEAM_DISCORD_CONFIG["roles_enabled"],
        "voice_enabled": DEFAULT_TEAM_DISCORD_CONFIG["voice_enabled"],
        "forum_channel_id": None,
        "category_channel_id": None,
        "retention": DEFAULT_TEAM_DISCORD_CONFIG["retention"],
        "captain_config": DEFAULT_TEAM_DISCORD_CONFIG["captain_config"],
        "teams": {},
    }
    if not raw_json:
        return config
    try:
        data = json.loads(raw_json) if isinstance(raw_json, str) else dict(raw_json)
    except (ValueError, TypeError):
        return config
    if not isinstance(data, dict):
        return config
    for key in ("channels_enabled", "roles_enabled", "voice_enabled",
                "captain_config"):
        if isinstance(data.get(key), bool):
            config[key] = data[key]
    forum = data.get("forum_channel_id")
    if isinstance(forum, (str, int)) and str(forum).isdigit():
        config["forum_channel_id"] = str(forum)
    category = data.get("category_channel_id")
    if isinstance(category, (str, int)) and str(category).isdigit():
        config["category_channel_id"] = str(category)
    if data.get("retention") in ("delete_48h", "keep"):
        config["retention"] = data["retention"]
    teams = data.get("teams")
    if isinstance(teams, dict):
        for tid, entry in teams.items():
            if not isinstance(entry, dict):
                continue
            clean = {}
            for key in ("role", "channel", "voice"):
                if isinstance(entry.get(key), bool):
                    clean[key] = entry[key]
            toggles = entry.get("toggles")
            if isinstance(toggles, dict):
                clean["toggles"] = {
                    k: bool(v) for k, v in toggles.items()
                    if k in DEFAULT_TEAM_MESSAGE_TOGGLES and isinstance(v, bool)
                }
            pings = entry.get("pings")
            if isinstance(pings, dict):
                clean["pings"] = {
                    k: bool(v) for k, v in pings.items()
                    if k in DEFAULT_TEAM_MESSAGE_PINGS and isinstance(v, bool)
                }
            if entry.get("task_progress") in ("off", "milestones", "all"):
                clean["task_progress"] = entry["task_progress"]
            if clean:
                config["teams"][str(tid)] = clean
    return config


def config_enabled(config: dict) -> bool:
    """Whether this scope provisions anything at all."""
    return bool(config.get("channels_enabled") or config.get("roles_enabled")
                or config.get("voice_enabled"))


def team_flags(config: dict, team_id) -> dict:
    """{"role": bool, "channel": bool, "voice": bool} for one team under one
    scope config — the scope-level toggles ANDed with the per-team override
    (absent = on)."""
    entry = (config.get("teams") or {}).get(str(team_id)) or {}
    return {
        "role": bool(config.get("roles_enabled")) and entry.get("role", True),
        "channel": bool(config.get("channels_enabled")) and entry.get("channel", True),
        "voice": bool(config.get("voice_enabled")) and entry.get("voice", True),
    }


def inherited_team_defaults(message_config) -> dict:
    """Team-channel notification baseline derived from a scope's effective
    event verbosity (``services.event_notifications.effective_message_config``
    output): ``{"toggles": {...}, "task_progress": mode}``.

    The group's configured verbosity IS the team default — a type the group
    muted stays muted in team channels, and the group's task-progress mode
    carries over — until the team explicitly overrides a knob. Types in
    :data:`_NEVER_INHERITED_TOGGLES` keep their team-native default."""
    toggles = dict(DEFAULT_TEAM_MESSAGE_TOGGLES)
    mode = DEFAULT_TEAM_TASK_PROGRESS
    if isinstance(message_config, dict):
        event_toggles = message_config.get("toggles") or {}
        for key in toggles:
            if key in _NEVER_INHERITED_TOGGLES:
                continue
            if isinstance(event_toggles.get(key), bool):
                toggles[key] = event_toggles[key]
        if message_config.get("task_progress") in ("off", "milestones", "all"):
            mode = message_config["task_progress"]
    return {"toggles": toggles, "task_progress": mode}


def team_message_toggles(config: dict, team_id, inherited=None) -> dict:
    """Effective notification toggles for one team's channel: the inherited
    scope baseline (:func:`inherited_team_defaults`; static defaults when
    None) overlaid with the team's explicit choices."""
    entry = (config.get("teams") or {}).get(str(team_id)) or {}
    toggles = dict((inherited or {}).get("toggles") or DEFAULT_TEAM_MESSAGE_TOGGLES)
    toggles.update(entry.get("toggles") or {})
    return toggles


def team_message_pings(config: dict, team_id) -> dict:
    """Which of this team's channel messages mention @TeamRole. Pings are a
    team-channel-only concept (the event config has nothing to inherit), so
    the baseline is always :data:`DEFAULT_TEAM_MESSAGE_PINGS`."""
    entry = (config.get("teams") or {}).get(str(team_id)) or {}
    pings = dict(DEFAULT_TEAM_MESSAGE_PINGS)
    pings.update(entry.get("pings") or {})
    return pings


def team_task_progress_mode(config: dict, team_id, inherited=None) -> str:
    entry = (config.get("teams") or {}).get(str(team_id)) or {}
    fallback = (inherited or {}).get("task_progress") or DEFAULT_TEAM_TASK_PROGRESS
    return entry.get("task_progress", fallback)


# --------------------------------------------------------------------------- #
# Channel naming
# --------------------------------------------------------------------------- #
# Every auto-created team channel leads with a colored circle
# ("🔵┃blue-team"), so a server with several teams reads as a color-coded list
# instead of a wall of "team-…". The circle is always derived from the team's
# color as the site shows it (see :func:`effective_team_color`).

# The site's team palette, mirrored from TEAM_COLORS in the web repo's
# apps/web/lib/events.ts: keep the two lists identical, in the same order. A
# team with no accent color of its own shows ``TEAM_PALETTE[ordinal]`` on the
# site, so every other surface (the Discord channel circle, the team role's
# color, the in-game orb) must start from that same default. Until 2026-09 the
# Discord side rotated its own emoji list instead, and 7 of 8 colorless teams
# in a live event showed one color on the site and a different one in Discord.
TEAM_PALETTE = (
    "#e05c4c",  # red
    "#4c8fe0",  # blue
    "#4cb96b",  # green
    "#e0b34c",  # gold
    "#a05ce0",  # purple
    "#e07f4c",  # orange
    "#4cc9c0",  # teal
    "#e05ca8",  # pink
    "#6d5ce0",  # indigo
    "#e05cd0",  # fuchsia
    "#c9d94c",  # lime
    "#b07a4c",  # brown
    "#4cc9a0",  # aqua
    "#4c9fd8",  # cyan
    "#e04c72",  # rose
    "#9c8fd0",  # lavender
)

# Icon/name separator: U+2503 (heavy vertical bar), the Discord-convention
# divider. It survives channel-name normalization untouched, unlike a space.
TEAM_CHANNEL_SEPARATOR = "┃"

# Hue bands (degrees, upper bound exclusive) as a person would NAME a color,
# not where the emoji's own hue happens to sit: Twemoji's blue circle is a
# light sky blue (206°) that pure blue (#0000e0, 240°) is FARTHER from than
# the purple circle is, so nearest-center matching would put a "Blue Team" on
# 🟣. Bands keep the obvious answer obvious. Red owns both ends of the wheel.
# The orange/yellow edge sits at 40°, not 45°: the palette's gold (#e0b34c) is
# 41.8°, the same hue as Twemoji's own 🟡 (42°), and at 45° it landed on 🟠
# beside the palette's orange team.
_ICON_HUE_BANDS = (
    (15.0, "🔴"),
    (40.0, "🟠"),
    (70.0, "🟡"),
    (160.0, "🟢"),
    (250.0, "🔵"),
    (345.0, "🟣"),
    (360.0, "🔴"),
)

# Each circle's own fill color, as Discord actually draws it (Twemoji). A
# surface that cannot render an emoji — the game's chat font has no glyph for
# one — draws its own circle in these instead of in the team's raw accent
# color, which is what makes the in-game badge look like the Discord channel
# icon rather than merely close to it.
ORB_COLORS = {
    "🔴": "#dd2e44",
    "🟠": "#f4900c",
    "🟡": "#fdcb58",
    "🟢": "#78b159",
    "🔵": "#55acee",
    "🟣": "#aa8dd8",
    "⚪": "#e6e7e8",
}

# Below this saturation a color has no nameable hue (grays, near-black,
# near-white) and falls to the neutral circle.
_ICON_MIN_SATURATION = 0.15


def _normalize_hex(color) -> Optional[str]:
    """``"#rrggbb"`` (lowercase) for a usable color value, else None."""
    if not isinstance(color, str):
        return None
    value = color.strip().lstrip("#").lower()
    if len(value) != 6:
        return None
    try:
        int(value, 16)
    except ValueError:
        return None
    return "#" + value


def default_team_color(index: int = 0) -> str:
    """The site's palette default for the team at ``index`` (its ordinal
    within the event, see :func:`team_icon_index`)."""
    return TEAM_PALETTE[index % len(TEAM_PALETTE)]


def effective_team_color(color=None, index: int = 0) -> str:
    """The color a team actually shows everywhere: its admin-set accent when
    it has a usable one, else the site's palette default for its ordinal.
    Always a ``"#rrggbb"`` string."""
    return _normalize_hex(color) or default_team_color(index)


def _icon_for_color(color) -> Optional[str]:
    """Colored circle matching a "#rrggbb" color, or None when the value is
    not a usable color."""
    value = _normalize_hex(color)
    if value is None:
        return None
    red, green, blue = (int(value[i:i + 2], 16) / 255 for i in (1, 3, 5))
    import colorsys

    hue, _light, saturation = colorsys.rgb_to_hls(red, green, blue)
    if saturation < _ICON_MIN_SATURATION:
        return "⚪"
    degrees = (hue * 360) % 360
    for upper, icon in _ICON_HUE_BANDS:
        if degrees < upper:
            return icon
    return "🔴"


def team_channel_icon(color=None, index: int = 0) -> str:
    """The circle that leads a team's channel name, matched to the team's
    effective color (its accent, else the site's palette default for its
    ordinal), so the channel icon, the team role's color, the in-game orb and
    the site's team dot all agree."""
    return _icon_for_color(effective_team_color(color, index)) or "⚪"


def team_orb(color=None, index: int = 0) -> tuple:
    """``(circle, fill)`` for a team: the emoji Discord shows on its channel
    and that emoji's own color, for surfaces that must draw the circle
    themselves. See :data:`ORB_COLORS`."""
    icon = team_channel_icon(color, index)
    return icon, ORB_COLORS.get(icon, ORB_COLORS["⚪"])


def team_icon_index(session, event_id: int, team_id) -> int:
    """A team's ordinal within its event (creation order — stable across
    renames, recolors and roster edits; deleting a team shifts the ones after
    it). Picks the team's palette default, exactly as the site does from its
    id-ordered roster."""
    from db.models import EventTeam

    ids = [tid for (tid,) in (session.query(EventTeam.id)
                              .filter(EventTeam.event_id == event_id)
                              .order_by(EventTeam.id.asc())
                              .all())]
    try:
        return ids.index(team_id)
    except ValueError:
        return 0


def channel_name_for_team(name: str, color=None, index: int = 0) -> str:
    """Discord-safe TEXT channel name from a team name: colored circle, bar,
    slugified team name (lowercase, dashes) — "🔵┃blue-team"."""
    out = []
    prev_dash = False
    for ch in (name or "").strip().lower():
        if ch.isalnum():
            out.append(ch)
            prev_dash = False
        elif not prev_dash and out:
            out.append("-")
            prev_dash = True
    slug = "".join(out).strip("-") or "team"
    icon = team_channel_icon(color, index)
    return (icon + TEAM_CHANNEL_SEPARATOR + slug)[:90]


def thread_name_for_team(name: str, color=None, index: int = 0) -> str:
    """Same icon treatment for forum-thread team channels — threads keep the
    team's real name (Discord doesn't slugify them): "🔵┃Blue Team"."""
    icon = team_channel_icon(color, index)
    return (icon + TEAM_CHANNEL_SEPARATOR + ((name or "").strip() or "Team"))[:100]


def voice_name_for_team(name: str, color=None, index: int = 0) -> str:
    """Voice channels also keep the team's real name (Discord doesn't slugify
    voice channel names either): "🔵┃Blue Team"."""
    return thread_name_for_team(name, color, index)


# --------------------------------------------------------------------------- #
# Desired-state materialization (Web API side)
# --------------------------------------------------------------------------- #
def team_discord_scopes(session, event) -> list:
    """Provisioning scopes for one event:
    ``[{"group_id": None|gid, "guild_id": str, "config": effective}]``.

    The event scope (group_id None) covers EVERY team and targets
    ``Event.discord_guild_id``; a clan scope (clan-vs-clan) covers only that
    clan's teams and targets its own ``EventGroup.discord_guild_id``. Scopes
    with the feature off or no guild resolve to nothing.
    """
    scopes = []
    config = effective_team_discord_config(getattr(event, "team_discord_config", None))
    if config_enabled(config) and getattr(event, "discord_guild_id", None):
        scopes.append({
            "group_id": None,
            "guild_id": str(event.discord_guild_id),
            "config": config,
            # Raw event verbosity — the inheritance source for team defaults.
            "message_config": getattr(event, "message_config", None),
        })
    if (getattr(event, "mode", None) or "standard") == "clan_vs_clan":
        from db.models import EventGroup

        rows = (session.query(EventGroup)
                .filter(EventGroup.event_id == event.id,
                        EventGroup.status == "accepted",
                        EventGroup.team_discord_config.isnot(None))
                .order_by(EventGroup.id.asc())
                .all())
        for g in rows:
            gconfig = effective_team_discord_config(g.team_discord_config)
            if config_enabled(gconfig) and g.discord_guild_id:
                scopes.append({
                    "group_id": g.group_id,
                    "guild_id": str(g.discord_guild_id),
                    "config": gconfig,
                    # The clan's own verbosity override, else the event's
                    # (web48a semantics).
                    "message_config": (g.message_config
                                       or getattr(event, "message_config", None)),
                })
    return scopes


def _desired_rows(session, event) -> dict:
    """{(team_id, guild_id): scope_group_id} the event should have."""
    from db.models import EventTeam

    teams = (session.query(EventTeam)
             .filter(EventTeam.event_id == event.id)
             .all())
    desired = {}
    for scope in team_discord_scopes(session, event):
        for team in teams:
            if scope["group_id"] is not None and team.group_id != scope["group_id"]:
                continue
            flags = team_flags(scope["config"], team.id)
            if not (flags["role"] or flags["channel"] or flags["voice"]):
                continue
            desired[(team.id, scope["guild_id"])] = scope["group_id"]
    return desired


def sync_event_team_discord(session, event) -> None:
    """Reconcile the ``web_event_team_discord`` rows with the current config +
    team list (the ``sync_event_guilds`` pattern). Creates missing rows as
    ``pending``, re-pends existing rows so renames/config edits (and
    ``failed`` rows) get another pass, and marks rows whose (team, guild) is
    no longer desired ``delete_pending`` for immediate teardown. A past event
    desires nothing new but is left to :func:`retire_event_team_discord` /
    the reconciler for teardown."""
    from db.models import EventTeamDiscord

    rows = (session.query(EventTeamDiscord)
            .filter(EventTeamDiscord.event_id == event.id)
            .all())
    if getattr(event, "status", None) == "past":
        return
    from utils.event_window import hidden_before_start

    desired = {} if hidden_before_start(event) else _desired_rows(session, event)
    if desired:
        # No auto-created team roles/channels in a server whose events a relay
        # integration delivers (web153a) — our bot does not act there.
        from services.discord_relay import relay_owned_guild_ids

        relayed = relay_owned_guild_ids(session, "events")
        if relayed:
            desired = {k: v for k, v in desired.items() if str(k[1]) not in relayed}
    existing = {(r.team_id, str(r.guild_id)): r for r in rows}
    for key, scope_group_id in desired.items():
        row = existing.get(key)
        if row is None:
            session.add(EventTeamDiscord(
                event_id=event.id, team_id=key[0], guild_id=key[1],
                group_id=scope_group_id, sync_status="pending",
                members_dirty=True,
            ))
        elif row.sync_status != "pending":
            # delete_pending included: an un-toggled team toggled back on (or
            # a rename) beats the pending teardown — the bot re-creates
            # whatever it already tore down.
            row.sync_status = "pending"
            row.group_id = scope_group_id
            row.delete_after = None
            row.last_error = None
    for key, row in existing.items():
        if key not in desired and row.sync_status != "delete_pending":
            row.sync_status = "delete_pending"
            row.delete_after = None  # immediate: config/team removal
    session.flush()


def retire_event_team_discord(session, event, *, now: Optional[datetime] = None) -> None:
    """Natural event end: apply each scope's retention. ``keep`` releases the
    rows (delete them; the Discord role/channel stays forever), ``delete_48h``
    marks them ``delete_pending`` with a grace deadline so pings stay usable
    for wrap-up, then the reconciler tears them down."""
    from db.models import EventTeamDiscord

    now = now or datetime.now()
    retention_by_scope = {
        scope["group_id"]: scope["config"].get("retention", "delete_48h")
        for scope in team_discord_scopes(session, event)
    }
    rows = (session.query(EventTeamDiscord)
            .filter(EventTeamDiscord.event_id == event.id)
            .all())
    for row in rows:
        retention = retention_by_scope.get(row.group_id, "delete_48h")
        if retention == "keep":
            session.delete(row)
        elif row.sync_status != "delete_pending":
            row.sync_status = "delete_pending"
            row.delete_after = now + END_GRACE
    session.flush()


def mark_team_members_dirty(session, event_id: int, team_id=None) -> None:
    """Roster changed: flag the affected rows so the bot re-syncs role/thread
    membership on its next tick. Cheap no-op when the feature is off."""
    from db.models import EventTeamDiscord

    query = (session.query(EventTeamDiscord)
             .filter(EventTeamDiscord.event_id == event_id))
    if team_id is not None:
        query = query.filter(EventTeamDiscord.team_id == team_id)
    query.update({EventTeamDiscord.members_dirty: True}, synchronize_session=False)


def mark_player_teams_dirty(session, player_ids) -> int:
    """A player's Discord identity changed (RSN claimed or unclaimed): flag
    the team-Discord rows of every draft/active event team they are on, so
    the bot grants or withdraws the team role on its next tick. Roster edits
    flip the flag themselves; a claim is not a roster edit, which is how
    players who registered after their team's last sync never got the role
    (event 196, 2026-12-02). Returns the number of rows flagged. Caller owns
    the commit."""
    from db.models import Event, EventTeamDiscord, EventTeamMember

    ids = sorted({int(p) for p in (player_ids or []) if p is not None})
    if not ids:
        return 0
    team_ids = [
        tid for (tid,) in
        session.query(EventTeamMember.team_id)
        .join(Event, Event.id == EventTeamMember.event_id)
        .filter(EventTeamMember.player_id.in_(ids),
                Event.status.in_(("draft", "active")))
        .distinct()
        .all()
    ]
    if not team_ids:
        return 0
    return (session.query(EventTeamDiscord)
            .filter(EventTeamDiscord.team_id.in_(team_ids))
            .update({EventTeamDiscord.members_dirty: True},
                    synchronize_session=False)) or 0


def orphan_team_discord_payloads(session, event_id: int, team_id=None) -> list:
    """``{"guild_id","role_id","channel_id","voice_channel_id","channel_kind"}``
    dicts for every row that carries live Discord objects — enqueued on
    :data:`ORPHAN_TEAM_DISCORD_KEY` before a hard delete FK-wipes the rows."""
    from db.models import EventTeamDiscord

    query = (session.query(EventTeamDiscord)
             .filter(EventTeamDiscord.event_id == event_id))
    if team_id is not None:
        query = query.filter(EventTeamDiscord.team_id == team_id)
    out = []
    for row in query.all():
        if not (row.role_id or row.channel_id or row.voice_channel_id):
            continue
        out.append({
            "guild_id": str(row.guild_id),
            "role_id": str(row.role_id) if row.role_id else None,
            "channel_id": str(row.channel_id) if row.channel_id else None,
            "voice_channel_id": (str(row.voice_channel_id)
                                 if row.voice_channel_id else None),
            "channel_kind": row.channel_kind,
        })
    return out


def enqueue_team_discord_orphans(redis_conn, payloads: list) -> None:
    """RPUSH orphan payloads (best-effort; teardown loss is tolerable, FK
    integrity is not — mirrors _enqueue_orphan_scheduled_events)."""
    import json

    if not payloads or redis_conn is None:
        return
    try:
        redis_conn.rpush(ORPHAN_TEAM_DISCORD_KEY, *[json.dumps(p) for p in payloads])
    except Exception:
        pass


# --------------------------------------------------------------------------- #
# Notification routing (send + enqueue side)
# --------------------------------------------------------------------------- #
# Types that post to the owning team's channel only. event_lead_change instead
# posts to EVERY team channel (toggle-gated per team).
TEAM_SCOPED_TYPES = (
    "event_completion",
    "event_task_progress",
    "event_line",
    "event_blackout",
    "event_board_turn",
    "event_board_roll_prompt",
    "event_board_action",
    # Loot Sweep verbosity posts to the owning team's channel.
    "event_sweep_item",
    "event_sweep_group",
    "event_sweep_set",
    # Conquest (web123a): the defender's own channel.
    "event_conquest_alert",
)


def scope_inherited_defaults(scope: dict) -> dict:
    """:func:`inherited_team_defaults` for one :func:`team_discord_scopes`
    entry (lazy service import — unit-test stub convention)."""
    try:
        from services.event_notifications import effective_message_config
    except ImportError:  # unit-test stubs
        return inherited_team_defaults(None)
    return inherited_team_defaults(
        effective_message_config(scope.get("message_config")))


def team_channel_interest(session, event_id: int, notification_type: str,
                          team_id=None) -> bool:
    """Enqueue-side gate helper: could ANY team channel want this message?
    Used to enqueue types the event-level config has muted (the sender does
    the precise per-destination toggle filtering). Deliberately coarse — an
    existing live/pending row is 'interest'; a team that toggled the type off
    is filtered at send time."""
    if notification_type not in TEAM_SCOPED_TYPES + ("event_lead_change",):
        return False
    from db.models import EventTeamDiscord

    query = (session.query(EventTeamDiscord.id)
             .filter(EventTeamDiscord.event_id == event_id,
                     EventTeamDiscord.sync_status.in_(LIVE_CHANNEL_STATUSES)))
    if notification_type in TEAM_SCOPED_TYPES and team_id is not None:
        query = query.filter(EventTeamDiscord.team_id == team_id)
    return query.first() is not None


def team_progress_interest(session, event_id: int, team_id) -> str:
    """The most verbose task-progress mode ('off'|'milestones'|'all') any of
    this team's live team channels wants — the enqueue-side counterpart of the
    per-destination filtering in :func:`load_team_destinations`."""
    from db.models import Event, EventTeamDiscord

    has_row = (session.query(EventTeamDiscord.id)
               .filter(EventTeamDiscord.event_id == event_id,
                       EventTeamDiscord.team_id == team_id,
                       EventTeamDiscord.sync_status.in_(LIVE_CHANNEL_STATUSES))
               .first())
    if not has_row:
        return "off"
    event = session.query(Event).filter(Event.id == event_id).first()
    if event is None:
        return "off"
    order = {"off": 0, "milestones": 1, "all": 2}
    best = "off"
    for scope in team_discord_scopes(session, event):
        inherited = scope_inherited_defaults(scope)
        if not team_message_toggles(scope["config"], team_id,
                                    inherited=inherited).get(
                "event_task_progress", True):
            continue
        mode = team_task_progress_mode(scope["config"], team_id,
                                       inherited=inherited)
        if order[mode] > order[best]:
            best = mode
    return best


# Team-scoped types that also post to a second team: an item aimed at a rival
# reaches the victim's channel as well as the attacker's.
BOTH_TEAMS_TYPES = ("event_board_action",)


def load_team_destinations(session, event, notification_type: str,
                           team_id=None, milestone: bool = True,
                           progress_override: str = None,
                           target_team_id=None) -> list:
    """Send destinations for the team channels of one event:
    ``[{"channel_id", "role_id", "team_id"}]``, toggle-filtered per team.

    Team-scoped types resolve to the owning team's channel(s) (one per guild
    in clan-vs-clan); ``event_lead_change`` resolves to every team channel
    whose toggle is on. ``milestone`` carries whether an
    ``event_task_progress`` row crossed a milestone — teams in 'milestones'
    mode skip non-milestone increments. ``progress_override`` is the per-task
    ``config.progress_notify`` mode, which replaces the team's own progress
    verbosity when set (the per-type send toggle still applies).
    ``target_team_id`` adds the other team's channels for
    :data:`BOTH_TEAMS_TYPES`."""
    is_lead = notification_type == "event_lead_change"
    if notification_type not in TEAM_SCOPED_TYPES and not is_lead:
        return []
    if not is_lead and team_id is None:
        return []
    from db.models import EventTeamDiscord

    query = (session.query(EventTeamDiscord)
             .filter(EventTeamDiscord.event_id == event.id,
                     EventTeamDiscord.sync_status.in_(LIVE_CHANNEL_STATUSES),
                     EventTeamDiscord.channel_id.isnot(None)))
    if not is_lead:
        team_ids = [team_id]
        if (notification_type in BOTH_TEAMS_TYPES and target_team_id is not None
                and target_team_id != team_id):
            team_ids.append(target_team_id)
        query = query.filter(EventTeamDiscord.team_id.in_(team_ids))
    rows = query.all()
    if not rows:
        return []

    scopes_by_group = {
        scope["group_id"]: scope
        for scope in team_discord_scopes(session, event)
    }
    out = []
    for row in rows:
        scope = scopes_by_group.get(row.group_id)
        if scope is None:
            continue  # scope disabled since the row was created
        config = scope["config"]
        inherited = scope_inherited_defaults(scope)
        toggles = team_message_toggles(config, row.team_id, inherited=inherited)
        if not toggles.get(notification_type, True):
            continue
        if notification_type == "event_task_progress":
            mode = progress_override or team_task_progress_mode(
                config, row.team_id, inherited=inherited)
            if mode == "off" or (mode == "milestones" and not milestone):
                continue
        pings = team_message_pings(config, row.team_id)
        out.append({
            "channel_id": str(row.channel_id),
            "role_id": str(row.role_id) if row.role_id else None,
            "team_id": row.team_id,
            # Whether this message should mention @TeamRole (per-type,
            # captain-tunable; send-toggle already passed above).
            "ping": bool(pings.get(notification_type, True)),
        })
    return out
