"""Task 19 — per-event Discord notification routing + embed content specs.

The pieces of the event notification pipeline that are pure logic:

- which channel *kind* each ``notification_queue`` type posts to, with the
  spec'd fallback (completions/leaderboard/admin -> announcements, nothing
  configured -> skip),
- the content of each embed as a plain dict "spec" (title/description/fields/
  url/color/thumbnail), converted into a real ``interactions.Embed`` by
  ``utils.embeds.build_event_embed``.

Module-level imports are stdlib-only on purpose: the unit tests load this file
directly (like ``tests/unit/test_event_engine_matcher.py`` does for the
engine) so the conftest ``db``/``services`` stubs never interfere. Anything
DB-shaped is lazy-imported inside functions.
"""
from __future__ import annotations

from typing import Optional

EVENT_BASE_URL = "https://www.droptracker.io/events"

# Which channel kind each queue type posts to (19-event-discord.md spec table).
KIND_FOR_TYPE = {
    "event_started": "announcements",
    "event_ended": "announcements",
    # Recurring schedules (web82a): a scoring window opened / closed while the
    # event stays live between windows. The last close is silent — the event
    # ends the same tick and event_ended is the wrap-up message.
    "event_window_opened": "announcements",
    "event_window_closed": "announcements",
    "event_completion": "completions",
    "event_line": "completions",
    "event_blackout": "completions",
    # Loot Sweep (loot_sweep kind): three independently-toggleable verbosity
    # levels — an individual scoring receipt, a subset (group) bonus completing,
    # and the whole-set bonus completing. All post to the completions channel
    # (falling back to announcements), each enriched with the item/points detail.
    "event_sweep_item": "completions",
    "event_sweep_group": "completions",
    "event_sweep_set": "completions",
    "event_lead_change": "leaderboard",
    "event_pending": "admin",
    # Task 21: the scheduler sweep could not activate a scheduled draft.
    "event_activation_failed": "admin",
    # P0-8: an event's scheduled end failed, or ended with incomplete wrap-up
    # (standings/announcement/Discord retirement) — an admin should look.
    "event_end_failed": "admin",
    # G7: players left off the whole-clan teams at activation because they
    # belong to more than one participating clan (need a manual team add).
    "event_multi_clan_skipped": "admin",
    # t274: a scheduled end is being held while intake recovers from an
    # outage, or the hold hit its cap, or submissions earned during an ended
    # event arrived late. Code-default only, not toggleable.
    "event_recovery_notice": "admin",
    # Interactive "Sign up" prompt (posted on demand by an admin) — carries a
    # button the notification sender attaches (services/notification_service).
    "event_signup_prompt": "announcements",
    # Prize pot (web52a): the manual "advertise the pot now" post (admin action,
    # no toggle — always sends). Renders a plain text pot line via its layout.
    "event_pot": "announcements",
    # Partial task progress (opt-in via message_config.task_progress —
    # 'milestones' or 'all'; default off).
    "event_task_progress": "completions",
    # Board game (web44a): a team's dice roll + move + next task.
    "event_board_turn": "completions",
    # Board game (web53a): "your task is done — roll the dice". Team-channel
    # first: the main-channel toggle defaults OFF (a whole-event channel does
    # not need every team's roll nag), the per-team channel default is ON
    # (services/event_team_discord.DEFAULT_TEAM_MESSAGE_TOGGLES).
    "event_board_roll_prompt": "completions",
    # Board game (web61a): an offensive/defensive item hit a rival (or was
    # blocked) — the PvP layer made visible.
    "event_board_action": "completions",
    # Kind-agnostic lifecycle reminders (added with the competition kinds):
    # one-shot "starts in an hour" / "ends in an hour — top 3 so far",
    # enqueued by the lifecycle sweep (services/event_lifecycle.py).
    "event_starting_soon": "announcements",
    "event_ending_soon": "announcements",
    # SOTW/BOTW (sotw/botw kinds): a bonus-rule award landed (+N pts — a pet,
    # a sub-threshold kill time). The kind's signature moments.
    "event_competition_bonus": "completions",
    # Reserved for gained-milestone chatter; no sender emits it yet.
    "event_competition_milestone": "completions",
    # Conquest (web120a): a tile claimed/captured, a dice battle on a defended
    # tile, a whole region won or lost, and the periodic map update (the
    # summary is a standings post, so it goes where lead changes go).
    "event_conquest_capture": "completions",
    "event_conquest_battle": "completions",
    "event_conquest_region": "completions",
    "event_conquest_summary": "leaderboard",
    # web123a: an attack alert for the defending team (team channel only; the
    # main-channel toggle defaults off), and news: a phase begins, a hot zone
    # goes hot.
    "event_conquest_alert": "completions",
    "event_conquest_news": "leaderboard",
}

EVENT_NOTIFICATION_TYPES = tuple(KIND_FOR_TYPE)

# The only types still deliverable once an event's status is "past". An end —
# scheduled or manually cut short — makes the end announcement the last
# player-facing message: queued stragglers, video-deferred completions and
# failed-send retries are marked skipped at send time
# (services/notification_service) instead of trickling out after the
# "it's over" post. Admin failure notices stay deliverable — they exist to
# report on the end itself.
POST_END_ALLOWED_TYPES = (
    "event_ended",
    "event_end_failed",
    "event_activation_failed",
    "event_recovery_notice",
)

_MEDALS = ("\U0001F947", "\U0001F948", "\U0001F949")  # gold / silver / bronze

# Embed accent colors, keeping the drop-embed visual language (0x00ff00 green
# for "something good happened"; distinct hues for the other families).
_COLORS = {
    "event_started": 0x00FF00,
    "event_ended": 0xFFD700,
    "event_window_opened": 0x57F287,  # green — scoring is live again
    "event_window_closed": 0x95A5A6,  # neutral gray — paused, not over
    "event_completion": 0x00FF00,
    "event_line": 0x9B59B6,
    "event_blackout": 0x2C2F33,
    "event_sweep_item": 0x3498DB,   # informational blue — a drop scored
    "event_sweep_group": 0x1ABC9C,  # teal — a subset (boss) completed
    "event_sweep_set": 0x00FF00,    # green victory — the whole set completed
    "event_lead_change": 0xFFD700,
    "event_pending": 0xE67E22,
    "event_activation_failed": 0xED4245,
    "event_end_failed": 0xED4245,
    "event_multi_clan_skipped": 0xFAA61A,  # amber — an admin needs to act
    "event_recovery_notice": 0xFAA61A,  # amber — results delayed / late data
    "event_signup_prompt": 0x5865F2,  # Discord blurple — a call to action
    "event_pot": 0xFFD700,  # gold — the prize pot
    "event_task_progress": 0x3498DB,  # informational blue — progress, not victory
    "event_board_turn": 0xF1C40F,  # dice gold — movement on the board
    "event_board_roll_prompt": 0xF1C40F,  # same dice family — a nudge to roll
    "event_board_action": 0xE74C3C,  # combat red — an item struck a rival
    "event_starting_soon": 0x5865F2,  # blurple — a heads-up, not a result
    "event_ending_soon": 0xFAA61A,    # amber — the clock is running out
    "event_competition_bonus": 0x57F287,  # green — points just landed
    "event_competition_milestone": 0x3498DB,  # informational blue (reserved)
    "event_conquest_capture": 0xE67E22,  # banner orange — territory changed hands
    "event_conquest_battle": 0xE74C3C,   # combat red — dice were rolled
    "event_conquest_region": 0xFFD700,   # crown gold — a whole region held
    "event_conquest_summary": 0x5865F2,  # blurple — the periodic map update
    "event_conquest_alert": 0xED4245,    # alarm red — your land is under attack
    "event_conquest_news": 0xF39C12,     # hot orange — phases and hot zones
}


# --------------------------------------------------------------------------- #
# Per-event messaging verbosity (web_events.message_config)
# --------------------------------------------------------------------------- #
# Mirrors db.models.events.EVENT_TASK_PROGRESS_MODES / EVENT_MESSAGE_TOGGLE_KEYS
# (kept literal here so this module stays stdlib-only for the unit tests).
# The pre-composed extra lines an event_board_turn can carry, in display order
# (boardgame_engine.turn_notification_data). The legacy embed and the V2 layout
# context both read this list; an absent key is simply no line.
BOARD_TURN_LINE_KEYS = ("frozen_line", "stall_line", "roadblock_line", "jump_line",
                        "required_line", "overshoot_line", "toll_line", "finish_line")

TASK_PROGRESS_MODES = ("off", "milestones", "all")

# The percent thresholds 'milestones' mode announces when a team crosses them.
PROGRESS_MILESTONES = (25, 50, 75)

# Queue types a group leader can toggle per event, with their defaults. The
# defaults reproduce today's behaviour exactly (everything that used to post
# still posts; task progress is the one new, default-off type).
DEFAULT_MESSAGE_TOGGLES = {
    "event_started": True,
    "event_ended": True,
    "event_window_opened": True,
    "event_window_closed": True,
    "event_completion": True,
    "event_task_progress": True,  # gated separately by task_progress mode
    "event_line": True,
    "event_blackout": True,
    "event_lead_change": True,
    "event_pending": True,
    "event_activation_failed": True,
    "event_end_failed": True,
    "event_board_turn": True,
    "event_board_roll_prompt": False,  # team-channel first; opt-in for main channels
    "event_board_action": True,  # PvP moments are the point — announce by default
    # Loot Sweep verbosity: subset + whole-set completions announce by default;
    # per-item receipts are opt-in (a game-wide sweep would flood the channel).
    "event_sweep_item": False,
    "event_sweep_group": True,
    "event_sweep_set": True,
    # Lifecycle reminders + competition bonus awards: on by default (the
    # reminder ENQUEUE is additionally governed by
    # message_config.reminders.*_lead_minutes — 0 disables the enqueue).
    "event_starting_soon": True,
    "event_ending_soon": True,
    "event_competition_bonus": True,
    "event_competition_milestone": False,  # reserved; nothing emits it yet
    # Conquest: captures and region changes are the story; every dice roll on
    # a defended tile would flood a busy event's channel, so battles are
    # opt-in. The map update is its own cadence (settings.summary_hours).
    "event_conquest_capture": True,
    "event_conquest_battle": False,
    "event_conquest_region": True,
    "event_conquest_summary": True,
    "event_conquest_alert": False,
    "event_conquest_news": True,
}

# Loot Sweep messaging sub-config defaults (message_config["loot_sweep"]).
# ``item_min_points`` only posts an ``event_sweep_item`` when the receipt scored
# at least this many points — a way to enable item posts but keep them to the
# notable drops. 0 = every scoring receipt (when the toggle is on).
DEFAULT_LOOT_SWEEP_CONFIG = {"item_min_points": 0}

DEFAULT_MESSAGE_CONFIG = {
    "toggles": dict(DEFAULT_MESSAGE_TOGGLES),
    "task_progress": "off",
    # Verbose completion detail: the item that finished the task, how much of
    # the requirement it filled, and the requirement target — rendered on the
    # event_completion message on top of the always-present contributor list.
    # Default on (additive detail); a group can silence it per event.
    "item_details": True,
    "loot_sweep": dict(DEFAULT_LOOT_SWEEP_CONFIG),
    # lootboard: the event-wide loot/KC/EHE image posted beneath the live
    # board (lootboard/event_boards.py). Default on; needs the board channel.
    "leaderboard": {"live": True, "top_n": 10, "show_tasks": True, "lootboard": True},
}

LEADERBOARD_TOP_N_RANGE = (3, 25)


def effective_message_config(raw_json) -> dict:
    """The full messaging config for one event: defaults overlaid with the
    stored ``web_events.message_config`` JSON. Unknown keys and corrupt JSON
    are ignored (a bad config must never break a send) — callers always get
    every key of :data:`DEFAULT_MESSAGE_CONFIG` back, values normalized."""
    import json

    config = {
        "toggles": dict(DEFAULT_MESSAGE_TOGGLES),
        "task_progress": DEFAULT_MESSAGE_CONFIG["task_progress"],
        "item_details": DEFAULT_MESSAGE_CONFIG["item_details"],
        "loot_sweep": dict(DEFAULT_LOOT_SWEEP_CONFIG),
        "leaderboard": dict(DEFAULT_MESSAGE_CONFIG["leaderboard"]),
    }
    if not raw_json:
        return config
    if isinstance(raw_json, dict):
        data = raw_json
    else:
        try:
            data = json.loads(raw_json)
        except (ValueError, TypeError):
            return config
    if not isinstance(data, dict):
        return config

    toggles = data.get("toggles")
    if isinstance(toggles, dict):
        for key, value in toggles.items():
            if key in DEFAULT_MESSAGE_TOGGLES:
                config["toggles"][key] = bool(value)

    mode = data.get("task_progress")
    if mode in TASK_PROGRESS_MODES:
        config["task_progress"] = mode

    if "item_details" in data:
        config["item_details"] = bool(data["item_details"])

    sweep = data.get("loot_sweep")
    if isinstance(sweep, dict):
        try:
            mp = int(sweep.get("item_min_points"))
        except (TypeError, ValueError):
            mp = None
        if mp is not None:
            config["loot_sweep"]["item_min_points"] = max(0, mp)

    board = data.get("leaderboard")
    if isinstance(board, dict):
        if "live" in board:
            config["leaderboard"]["live"] = bool(board["live"])
        if "show_tasks" in board:
            config["leaderboard"]["show_tasks"] = bool(board["show_tasks"])
        if "lootboard" in board:
            config["leaderboard"]["lootboard"] = bool(board["lootboard"])
        try:
            top_n = int(board.get("top_n"))
        except (TypeError, ValueError):
            top_n = None
        if top_n is not None:
            lo, hi = LEADERBOARD_TOP_N_RANGE
            config["leaderboard"]["top_n"] = max(lo, min(hi, top_n))

    return config


def should_send_event_message(message_config: dict, notification_type: str) -> bool:
    """Whether one queue type is enabled by an event's (effective) messaging
    config. Types without a toggle (event_signup_prompt — an explicit admin
    action) always send. ``event_task_progress`` additionally requires the
    task_progress mode to be on."""
    toggles = (message_config or {}).get("toggles") or {}
    if notification_type not in DEFAULT_MESSAGE_TOGGLES:
        return True
    if not toggles.get(notification_type, DEFAULT_MESSAGE_TOGGLES[notification_type]):
        return False
    if notification_type == "event_task_progress":
        return (message_config or {}).get("task_progress", "off") != "off"
    return True


def progress_milestones_crossed(previous: int, current: int, target: int) -> list:
    """The :data:`PROGRESS_MILESTONES` percentages newly crossed when a team's
    task progress moves ``previous`` -> ``current`` toward ``target``.
    Empty when the target is unset/reached-before or nothing was crossed;
    100% is excluded (that's the completion notification's job)."""
    try:
        previous, current, target = int(previous or 0), int(current or 0), int(target or 0)
    except (TypeError, ValueError):
        return []
    if target <= 0 or current <= previous:
        return []
    crossed = []
    for pct in PROGRESS_MILESTONES:
        threshold = target * pct / 100.0
        if previous < threshold <= current < target:
            crossed.append(pct)
    return crossed


def format_gp(value) -> str:
    """Human-friendly quantity for a task's progress/target/contribution:
    plain comma-grouped below 100,000 (item counts like "3 / 5" stay exact),
    abbreviated K/M/B above that ("10000000" -> "10.00M") — matches the
    site's ``formatGp``/backend's ``format_number`` abbreviation exactly, just
    gated to only kick in once a value is large enough to need it."""
    try:
        value = int(value)
    except (TypeError, ValueError):
        return str(value)
    abs_value = abs(value)
    if abs_value <= 100_000:
        return f"{value:,}"
    sign = "-" if value < 0 else ""
    if abs_value >= 1_000_000_000:
        return f"{sign}{abs_value / 1_000_000_000:.2f}B"
    if abs_value >= 1_000_000:
        return f"{sign}{abs_value / 1_000_000:.2f}M"
    return f"{sign}{abs_value / 1_000:.2f}K"


def _received_item_text(data: dict) -> Optional[str]:
    """The verbose "what finished the task" line for an ``event_completion``
    message: ``**3× Dragon bones** (+3 of 100)`` — the item that completed the
    task, its drop quantity, and how much of the requirement that drop filled
    (the progress delta) against the requirement target.

    ``points_based`` payloads (point_collection tasks) store point credits in
    the ledger quantities, not item counts — the multiplier would read as "2×
    Bandos chestplate" when the item was one chestplate worth 2 points. Those
    render the bare item name with the points it earned:
    ``**Bandos chestplate** (+2 of 10 pts)``.

    Returns None when the enriching fields aren't present — non-item
    completions carry no ``received_item``, and the enrichment is omitted at
    enqueue time when the event's ``item_details`` config is off — so callers
    can drop the line entirely. Shared by the legacy embed and the V2 layout
    token so both render identically."""
    item = (data or {}).get("received_item")
    if not item:
        return None
    points_based = bool(data.get("points_based"))
    qty = int(data.get("received_qty") or 0)
    label = (f"**{qty}× {item}**" if qty and qty != 1 and not points_based
             else f"**{item}**")
    unit = " pts" if points_based else ""
    contributed = data.get("contributed")
    target = data.get("target")
    if contributed and target:
        return f"{label} (+{format_gp(contributed)} of {format_gp(target)}{unit})"
    if contributed:
        return f"{label} (+{format_gp(contributed)}{unit})"
    return label


# Caps for the "still needed" line: a 40-item collection-log tile must not
# turn one progress post into a wall of names.
_REMAINING_MAX_NAMES = 8
_REMAINING_MAX_SEGMENTS = 4


def _remaining_text(data: dict) -> Optional[str]:
    """What a tile still needs (suggestion #267), from the ``remaining``
    segments the engine attaches to progress posts — e.g. ``Bandos tassets,
    Bandos boots`` when every listed item is still needed, ``2 more of
    Armadyl hilt, Zamorak hilt, Saradomin hilt`` when only some are. Several
    segments (a ``groups`` tile) are joined with `` · ``. None when absent,
    so the line drops. Shared by the legacy embed and the V2 layout token."""
    segments = (data or {}).get("remaining")
    if not isinstance(segments, list):
        return None
    parts = []
    for seg in segments[:_REMAINING_MAX_SEGMENTS]:
        if not isinstance(seg, dict):
            continue
        items = [str(i) for i in (seg.get("items") or []) if i]
        if not items:
            continue
        shown = items[:_REMAINING_MAX_NAMES]
        names = ", ".join(shown)
        if len(items) > len(shown):
            names += f" +{len(items) - len(shown)} more"
        try:
            need = int(seg.get("need") or 0)
        except (TypeError, ValueError):
            need = 0
        if seg.get("all") or need <= 0:
            parts.append(names)
        elif len(items) == 1:
            parts.append(names if need == 1 else f"{format_gp(need)}× {names}")
        else:
            parts.append(f"{format_gp(need)} more of {names}")
    if len(segments) > _REMAINING_MAX_SEGMENTS and parts:
        parts.append(f"+{len(segments) - _REMAINING_MAX_SEGMENTS} more groups")
    return " · ".join(parts) or None


def fmt_pts(value) -> str:
    """Loot Sweep points are decimal-valued (a 1-pointer's 2nd receipt is 0.8),
    so render them tersely: ``9``, ``10.4`` — trailing ``.0`` dropped."""
    try:
        return f"{float(value):g}"
    except (TypeError, ValueError):
        return str(value)


def sweep_contributor_lines(contributors, limit: int = 5) -> Optional[str]:
    """Ranked contributor list for a Loot Sweep group/set completion (points-
    based ledger). Medals for the top three; a compact comma list past five.
    None when there is nobody to show."""
    contributors = contributors or []
    if not contributors:
        return None

    def one(c):
        return f"`{c.get('player_name') or 'Unknown'}` ({fmt_pts(c.get('quantity') or 0)} pts)"

    if len(contributors) <= limit:
        rows = [f"{_MEDALS[i] if i < len(_MEDALS) else '•'} {one(c)}"
                for i, c in enumerate(contributors)]
        return "\n".join(rows)
    return ", ".join(one(c) for c in contributors)


def _sweep_embed(notification_type, spec, field, data, team, player) -> None:
    """Fill a loot_sweep receipt / subset / whole-set completion embed spec.
    Shared by the legacy embed path (here) — the V2 layout renders the same
    detail from :func:`services.event_message_layouts.notification_context`."""
    task_label = data.get("task_label")
    who = f"**{team}**" if team else "A team"
    item = data.get("received_item")
    qty = int(data.get("received_qty") or 0)
    item_label = f"**{qty}× {item}**" if item and qty and qty != 1 else f"**{item}**"

    if notification_type == "event_sweep_item":
        spec["title"] = f"\U0001F4E5 {team or 'A team'} received {item or 'a drop'}"
        npc = data.get("npc")
        at = f" from **{npc}**" if npc else ""
        spec["description"] = (f"{who} received {item_label}{at} "
                               f"— `+{fmt_pts(data.get('received_points'))} pts`")
        scored, mx = data.get("item_scored"), data.get("item_max")
        if scored is not None and mx:
            nxt = data.get("next_receipt_points")
            tail = (f" • next `+{fmt_pts(nxt)}`"
                    if nxt not in (None, 0, 0.0) else " • fully farmed")
            field("Copies scored", f"`{int(scored)}/{int(mx)}`{tail}", inline=False)
        gl, gh, gn = data.get("group_label"), data.get("group_have"), data.get("group_need")
        if gl and gh is not None and gn:
            field(gl, f"`{int(gh)}/{int(gn)} items` collected")
        if data.get("player_name"):
            field("From", f"`{data['player_name']}`")
        if data.get("progress") is not None:
            field("Set total", f"`{fmt_pts(data['progress'])} pts`")

    elif notification_type == "event_sweep_group":
        spec["title"] = f"✅ {team or 'A team'} completed {data.get('group_label') or 'a boss set'}!"
        n = int(data.get("group_completion_n") or 1)
        again = f" (×{n})" if n > 1 else ""
        spec["description"] = (f"{who} collected every item in "
                               f"**{data.get('group_label') or task_label or 'the set'}**{again}")
        if data.get("bonus_points"):
            field("Set bonus", f"`+{fmt_pts(data['bonus_points'])} pts`")

    else:  # event_sweep_set
        spec["title"] = f"\U0001F3C6 {team or 'A team'} swept {task_label or 'the set'}!"
        n = int(data.get("set_completion_n") or 1)
        again = f" (×{n})" if n > 1 else ""
        spec["description"] = (f"{who} completed **every** boss in "
                               f"**{task_label or 'the set'}**{again} — full sweep!")
        if data.get("bonus_points"):
            field("Full-set bonus", f"`+{fmt_pts(data['bonus_points'])} pts`")

    # Shared tail: contributors (group/set), running team total, standing, icon.
    if notification_type in ("event_sweep_group", "event_sweep_set"):
        contribs = sweep_contributor_lines(data.get("contributors"))
        if contribs:
            field("Contributors", contribs, inline=False)
    if data.get("team_score") is not None:
        field("Team total", f"`{fmt_pts(data['team_score'])} pts`")
    rank, tcount = data.get("team_rank"), data.get("team_count")
    if rank and tcount:
        field("Team position", f"`#{int(rank)}/{int(tcount)} teams`")
    thumb = data.get("completion_icon") or data.get("proof_url")
    if thumb:
        spec["thumbnail"] = thumb


def line_label(note) -> str:
    """Human label for one bonus-line note (``line:r0`` → ``Row 1``,
    ``line:c2`` → ``Column 3``, ``line:d0``/``line:d1`` → the diagonals,
    ``blackout`` → ``Blackout``). Falls back to the raw note so an unknown
    shape still renders something."""
    key = str(note or "").strip()
    if key.startswith("line:"):
        key = key[5:]
    if len(key) >= 2 and key[0] in ("r", "c") and key[1:].isdigit():
        kind = "Row" if key[0] == "r" else "Column"
        return f"{kind} {int(key[1:]) + 1}"
    if key == "d0":
        return "Diagonal ↘"
    if key == "d1":
        return "Diagonal ↙"
    if key == "blackout":
        return "Blackout"
    return str(note or "").strip()


def line_bonus_lines(data: dict) -> list:
    """The bonus-line notes carried by one ``event_line`` payload — the
    coalesced ``lines`` list when present, else the legacy single ``line``.
    [] when the payload predates line identification entirely."""
    lines = (data or {}).get("lines")
    if isinstance(lines, list) and lines:
        return [str(n) for n in lines if n]
    single = (data or {}).get("line")
    return [str(single)] if single else []


def line_bonus_summary(data: dict) -> str:
    """The "completed …" clause of a line-bonus message, naming the line(s):
    ``completed a full line — **Row 2**`` or ``completed **3** full lines at
    once — **Row 1**, **Column 4**, **Diagonal ↘**``. Payloads without line
    identity keep the old wording so nothing renders blank."""
    labels = [line_label(n) for n in line_bonus_lines(data)]
    if not labels:
        return "completed a full line"
    if len(labels) == 1:
        return f"completed a full line — **{labels[0]}**"
    joined = ", ".join(f"**{label}**" for label in labels)
    return f"completed **{len(labels)}** full lines at once — {joined}"


def _completion_item_redundant(data: dict) -> bool:
    """True when a completion's received item should NOT get its own "Finished
    with" line — the task is essentially named after that single item, so the
    "{team} completed {task}" title already says it. Only fires for a
    single-item requirement (target <= 1) whose label matches the item name
    (ignoring surrounding markdown/count decoration like ``##`` or ``**``)."""
    item = (data or {}).get("received_item")
    if not item:
        return False
    try:
        target = int(data.get("target") or 0)
    except (TypeError, ValueError):
        target = 0
    if target > 1:
        return False

    def _n(s):
        return " ".join(str(s or "").strip().lower().split()).strip("#*• ").strip()

    ni, nl = _n(item), _n(data.get("task_label"))
    return bool(ni) and bool(nl) and (ni == nl or ni in nl or nl in ni)


def event_url(event_id) -> str:
    return f"{EVENT_BASE_URL}/{event_id}"


def event_footer_line(event_name, starts_at=None, ends_at=None) -> Optional[str]:
    """The universal ``-# {name} - Starts: <t:R> - Ends: <t:R>`` footer line
    appended to every event Discord message so a reader can tie the message
    back to its event at a glance.

    ``starts_at`` / ``ends_at`` are unix seconds (the ``_ts`` convention:
    ``int(dt.timestamp())``); each half is dropped when its timestamp is
    missing, and the whole line is ``None`` when there is no event name to
    anchor it. Rendered as ``-#`` subtext so it reads like a footer while the
    ``<t:…:R>`` tokens still resolve to relative times in a Discord message.
    """
    if not event_name:
        return None
    parts = [str(event_name)]
    for label, ts in (("Starts", starts_at), ("Ends", ends_at)):
        try:
            if ts:
                parts.append(f"{label}: <t:{int(ts)}:R>")
        except (TypeError, ValueError):
            continue
    return "-# " + " - ".join(parts)


def event_ping_role_ids(ping_config_json, key: str) -> list:
    """Role ids configured for one ping key in ``web_events.ping_config``
    (JSON ``{key: [role ids]}``). [] on unset/corrupt config — pings must
    never break a send."""
    import json

    if not ping_config_json:
        return []
    try:
        data = json.loads(ping_config_json)
    except (ValueError, TypeError):
        return []
    if not isinstance(data, dict):
        return []
    roles = data.get(key)
    if not isinstance(roles, list):
        return []
    return [str(r) for r in roles if r]


def ping_content(role_ids) -> Optional[str]:
    """`<@&id>` mention prefix for a notification message, or None when no
    roles are configured (embed-only send, exactly as before)."""
    mentions = " ".join(f"<@&{rid}>" for rid in role_ids)
    return mentions or None


def resolve_event_channel(channels_by_kind: dict, notification_type: str) -> Optional[str]:
    """The channel id a queue type should post to, or None to skip silently.

    ``channels_by_kind`` is {kind: channel_id} from ``web_event_channels``.
    completions/leaderboard/admin fall back to announcements when their own
    kind isn't configured; announcements has no fallback.
    """
    kind = KIND_FOR_TYPE.get(notification_type)
    if kind is None:
        return None
    channel_id = (channels_by_kind or {}).get(kind)
    if not channel_id and kind != "announcements":
        channel_id = (channels_by_kind or {}).get("announcements")
    return str(channel_id) if channel_id else None


def pending_review_fallback_channel(session, event) -> Optional[str]:
    """Where an ``event_pending`` card goes when the event itself has no
    Admin/Announcements channel: the hosting clan's manual-review channel
    (``channel_id_to_post_manual_review``), or None.

    A clan that reviews manual drops in Discord expects the event's
    awaiting-review cards there too; without this they were skipped outright
    and a staff member's own manual drop (which the clan policy trusts, so it
    never posts a clan card) reached nobody (Frontier PvM, 2026-11-22).
    Respects the event's own toggle for review pings."""
    group_id = getattr(event, "group_id", None)
    if not group_id:
        return None
    try:
        if not should_send_event_message(
                effective_message_config(getattr(event, "message_config", None)),
                "event_pending"):
            return None
        from utils import group_config as gc

        value = gc.get(session, int(group_id), "channel_id_to_post_manual_review")
    except Exception:
        return None
    value = str(value or "").strip()
    return value if value.isdigit() else None


def load_event_channels(session, event_id: int, group_id=None) -> dict:
    """{kind: channel_id} for one event (lazy db import — see module docstring).

    ``group_id`` selects a clan's own per-group channel set (web48a,
    Event.per_group_discord); None returns the shared/host rows (the only
    shape before web48a). Rows are partitioned — a group NEVER inherits
    individual kinds from the shared set here; fallback to the whole shared
    set is the caller's call (see notification_service per-group fan-out)."""
    from db.models import EventChannel

    query = session.query(EventChannel).filter(EventChannel.event_id == event_id)
    if group_id is None:
        query = query.filter(EventChannel.group_id.is_(None))
    else:
        query = query.filter(EventChannel.group_id == group_id)
    return {r.kind: str(r.channel_id) for r in query.all() if r.channel_id}


def per_group_discord_enabled(event) -> bool:
    """Whether this event fans notifications out per participating clan
    (clan_vs_clan + the per_group_discord flag)."""
    return bool(getattr(event, "per_group_discord", False)) and (
        (getattr(event, "mode", None) or "standard") == "clan_vs_clan")


def load_group_destinations(session, event) -> list:
    """Per-clan send destinations for a per-group-discord event: one entry per
    ACCEPTED participating clan — ``{"group_id", "channels", "message_config"}``
    where ``channels`` falls back to the event's shared rows when the clan
    hasn't configured its own, and ``message_config`` is the clan's effective
    verbosity (its own override or the event's). The caller dedupes by
    resolved channel id so two clans pointing at the same channel (e.g. both
    falling back to shared) never double-post."""
    from db.models import EventGroup

    shared = load_event_channels(session, event.id)
    groups = (session.query(EventGroup)
              .filter(EventGroup.event_id == event.id,
                      EventGroup.status == "accepted")
              .order_by(EventGroup.id.asc())
              .all())
    destinations = []
    for g in groups:
        own = load_event_channels(session, event.id, group_id=g.group_id)
        destinations.append({
            "group_id": g.group_id,
            "channels": own or shared,
            "own_channels": bool(own),
            "message_config": effective_message_config(
                g.message_config if g.message_config
                else getattr(event, "message_config", None)),
        })
    return destinations


# --------------------------------------------------------------------------- #
# Embed content specs
# --------------------------------------------------------------------------- #
def _standings_lines(standings, limit: int) -> str:
    lines = []
    for i, team in enumerate((standings or [])[:limit]):
        medal = _MEDALS[i] if i < len(_MEDALS) else "•"
        # ``score_text`` (competition standings: "2.48M XP" / "312 KC" /
        # "270 pts") wins over the bare-number "pts" rendering.
        score = team.get("score_text") or f"{int(team.get('score') or 0)} pts"
        lines.append(f"{medal} **{team.get('name')}** — `{score}`")
    return "\n".join(lines) if lines else "No teams yet."


def _fmt_ts(unix) -> Optional[str]:
    try:
        return f"<t:{int(unix)}:f>" if unix else None
    except (TypeError, ValueError):
        return None


def event_embed_spec(notification_type: str, data: dict, standings=None) -> dict:
    """Plain-dict embed description for one event notification.

    Returns {title, url, description, color, fields: [{name, value, inline}],
    thumbnail?, author_name?}. ``data`` is the (enriched) notification_queue
    JSON payload; ``standings`` is [{name, score}] best-first when the type
    needs them (lead change, event end).
    """
    data = data or {}
    event_id = data.get("event_id")
    event_name = data.get("event_name") or "Event"
    url = event_url(event_id) if event_id else None
    team = data.get("team_name") or (f"Team {data.get('team_id')}" if data.get("team_id") else None)
    player = data.get("player_name")
    task_label = data.get("task_label")
    points = int(data.get("points") or 0)

    spec = {
        "title": event_name,
        "url": url,
        "description": None,
        "color": _COLORS.get(notification_type, 0x00FF00),
        "fields": [],
        "thumbnail": None,
        "author_name": event_name,
    }

    def field(name, value, inline=True):
        if value:
            spec["fields"].append({"name": name, "value": value, "inline": inline})

    if notification_type == "event_started":
        spec["title"] = f"\U0001F3C1 {event_name} has started!"
        desc = data.get("description") or "The event is live — good luck!"
        spec["description"] = f"{desc}\n\n[Follow the event live]({url})" if url else desc
        starts, ends = _fmt_ts(data.get("starts_at")), _fmt_ts(data.get("ends_at"))
        if starts:
            field("Started", starts)
        if ends:
            field("Ends", ends)
        if data.get("team_count"):
            field("Teams", f"`{data['team_count']}`")

    elif notification_type == "event_ended":
        spec["title"] = f"\U0001F3C6 {event_name} has ended!"
        spec["description"] = f"[Full results]({url})" if url else None
        field("Final standings", _standings_lines(standings, 5), inline=False)
        # Clan points paid at the end (web114a); the field name already says
        # what the line's own "🪙 Clan points:" lead-in does.
        if data.get("clan_points_line"):
            paid = (str(data["clan_points_line"])
                    .replace("\U0001FA99 Clan points: ", "")
                    .replace("\U0001FA99 ", ""))
            field("\U0001FA99 Clan points", paid, inline=False)

    elif notification_type == "event_window_opened":
        spec["title"] = f"\U0001F7E2 {event_name} — scoring is live!"
        desc = "A scoring window just opened — drops count again."
        spec["description"] = f"{desc}\n\n[Follow the event live]({url})" if url else desc
        closes = _fmt_ts(data.get("window_ends_at"))
        if closes:
            field("Window closes", closes)
        nxt = _fmt_ts(data.get("next_window_starts_at"))
        if nxt:
            field("Next window", nxt)

    elif notification_type == "event_window_closed":
        spec["title"] = f"⏸️ {event_name} — scoring is paused"
        nxt = _fmt_ts(data.get("next_window_starts_at"))
        spec["description"] = (
            f"This scoring window has closed. Next window opens {nxt}."
            if nxt else "This scoring window has closed."
        )
        field("Standings so far", _standings_lines(standings, 5), inline=False)

    elif notification_type == "event_completion":
        spec["title"] = f"✅ Task complete: {task_label or 'Task'}"
        who = f"**{team}**" if team else "A team"
        spec["description"] = f"{who} completed **{task_label or 'a task'}**"
        if points:
            field("Points", f"`+{points}`")
        # The item that finished the task + how much of the requirement it
        # filled (item_details config, on by default). Skipped when the task is
        # named after that one item (title already says it), for non-item
        # completions, and when the toggle is off.
        if not _completion_item_redundant(data):
            received = _received_item_text(data)
            if received:
                field("Received", received, inline=False)
        # Manual awards: the organizer's reason for granting credit (payload
        # only carries it when one was written).
        if data.get("note"):
            field("Note", str(data["note"]), inline=False)
        # Who did it: a single person collapses to "Completed by"; several get
        # the full "Contributors" breakdown. Falls back to the completer when
        # the ledger lookup came up empty (e.g. a manually-awarded row).
        contributors = data.get("contributors") or []
        if len(contributors) > 1:
            # point_collection ledgers count points, not items — label them.
            unit = " pts" if data.get("points_based") else ""

            def _contrib(c):
                line = (f"`{c.get('player_name') or 'Unknown'}` "
                        f"({format_gp(c.get('quantity') or 0)}{unit})")
                share = c.get("points_share")  # task points × net share
                if share:
                    line += f" +{share:g} pts"
                return line
            if len(contributors) <= 5:
                # One contributor per line, ranked by contribution (medals for
                # the top three) so the breakdown reads like a table.
                medals = ("\U0001F947", "\U0001F948", "\U0001F949")  # 🥇 🥈 🥉
                rows = [f"{medals[i] if i < len(medals) else '•'} {_contrib(c)}"
                        for i, c in enumerate(contributors)]
                field("Contributors", "\n".join(rows), inline=False)
            else:
                # A big pile of contributors reads better as a compact list
                # than a six-plus-row table.
                field("Contributors", ", ".join(_contrib(c) for c in contributors),
                      inline=False)
        else:
            solo = (contributors[0].get("player_name") if contributors else None) or player
            if solo:
                field("Completed by", f"`{solo}`")
        # Team standing. Bingo events summarize the board (tiles done / total
        # points / position); every other kind shows the running team total.
        tiles = data.get("tiles_completed")
        rank, tcount = data.get("team_rank"), data.get("team_count")
        if tiles is not None or rank is not None:
            if tiles is not None:
                field("Total tiles completed", f"`{int(tiles)}`")
            if data.get("team_score") is not None:
                field("Total points earned", f"`{int(data['team_score'])} pts`")
            if rank and tcount:
                field("Team position", f"`#{int(rank)}/{int(tcount)} teams`")
        elif data.get("team_score") is not None:
            field("Team total", f"`{int(data['team_score'])} pts`")
        # Item icon (resolved by the sender), else the proof screenshot.
        thumb = data.get("completion_icon") or data.get("proof_url")
        if thumb:
            spec["thumbnail"] = thumb

    elif notification_type in ("event_sweep_item", "event_sweep_group",
                               "event_sweep_set"):
        _sweep_embed(notification_type, spec, field, data, team, player)

    elif notification_type == "event_task_progress":
        spec["title"] = f"\U0001F4C8 Progress: {task_label or 'Task'}"
        who = f"**{team}**" if team else "A team"
        by = f" (`{player}`)" if player else ""
        current = int(data.get("progress") or 0)
        target = int(data.get("target") or 0)
        milestone = data.get("milestone_pct")
        if milestone:
            spec["description"] = (
                f"{who} passed **{int(milestone)}%** of **{task_label or 'a task'}**{by}"
            )
        else:
            spec["description"] = f"{who} progressed **{task_label or 'a task'}**{by}"
        if target:
            spec["fields"].append(
                {"name": "Progress", "value": f"`{format_gp(current)} / {format_gp(target)}`", "inline": True}
            )
        # The item behind this step and what the tile still needs
        # (suggestion #267; enriched at enqueue when item_details is on).
        received = _received_item_text(data)
        if received:
            field("Received", received, inline=True)
        remaining = _remaining_text(data)
        if remaining:
            field("Still needed", remaining, inline=False)
        thumb = data.get("completion_icon") or data.get("task_icon")
        if thumb:
            spec["thumbnail"] = thumb

    elif notification_type == "event_board_turn":
        dice = data.get("dice") or []
        dice_str = " + ".join(str(d) for d in dice) if dice else "?"
        total = sum(int(d) for d in dice) if dice else 0
        jump = data.get("jump") if isinstance(data.get("jump"), dict) else {}
        # The chute/ladder, required-stop, overshoot and finish-task lines
        # (2026-09) are pre-composed at enqueue — same text as the V2 layout.
        extra = "\n".join(
            str(data[k]) for k in BOARD_TURN_LINE_KEYS if data.get(k))
        if data.get("won"):
            spec["title"] = f"\U0001F3C6 {team or 'A team'} reached the finish!"
            if data.get("won_by_ladder"):
                how = "took a ladder straight onto the finish!"
            elif dice:
                how = f"rolled `{dice_str}` and crossed the finish line!"
            else:
                how = "completed the final tile's task and crossed the finish line!"
            spec["description"] = f"**{team or 'A team'}** {how}"
        else:
            if dice:
                spec["title"] = f"\U0001F3B2 {team or 'A team'} rolled the dice"
                spec["description"] = (
                    f"**{team or 'A team'}** rolled `{dice_str}`"
                    + (f" (**{total}**)" if len(dice) > 1 else "")
                    + f" — tile `{data.get('tile_from')}` → `{data.get('tile_to')}`"
                )
            elif data.get("stalled"):
                spec["title"] = f"\U0001F6A7 {team or 'A team'} lost a turn"
                spec["description"] = (
                    f"**{team or 'A team'}** is held on tile `{data.get('tile_to')}`.")
            elif jump.get("kind") == "ladder":
                spec["title"] = f"\U0001FA9C {team or 'A team'} climbed a ladder"
                spec["description"] = (
                    f"**{team or 'A team'}** earned the climb — tile "
                    f"`{data.get('tile_from')}` → `{data.get('tile_to')}`")
            else:
                spec["title"] = f"\U0001F3B2 {team or 'A team'} moved"
                spec["description"] = (
                    f"**{team or 'A team'}** — tile `{data.get('tile_from')}` → "
                    f"`{data.get('tile_to')}`")
            if extra:
                spec["description"] += "\n" + extra
            nxt = data.get("next_task_label")
            if nxt:
                field("Next task", f"**{nxt}**", inline=False)
        if data.get("coins_awarded"):
            field("Coins", f"`+{int(data['coins_awarded'])}`")
        if data.get("coin_balance") is not None:
            field("Wallet", f"`{int(data['coin_balance'])} coins`")
        if data.get("turn") is not None:
            field("Turn", f"`#{int(data['turn'])}`")

    elif notification_type == "event_board_action":
        # Pre-composed at enqueue (services/boardgame_announce) so the embed and
        # the V2 layout say the same thing. Rows queued before action_title
        # existed fall back to the original skirmish titles.
        if data.get("action_title"):
            spec["title"] = str(data["action_title"])
        elif data.get("absorbed"):
            spec["title"] = "\U0001F6E1️ Attack blocked!"
        else:
            spec["title"] = "⚔️ Board skirmish"
        spec["description"] = (
            data.get("action_line")
            or f"**{team or 'A team'}** used **{data.get('item_name') or 'an item'}**.")
        if data.get("action_detail_line"):
            spec["description"] += "\n" + str(data["action_detail_line"])

    elif notification_type == "event_board_roll_prompt":
        spec["title"] = f"\U0001F3B2 {team or 'Your team'} can roll!"
        spec["description"] = (
            f"**{team or 'Your team'}** finished **{task_label or 'its task'}**"
            f"{f' (thanks {player})' if player else ''} — time to roll the dice "
            f"and move on."
        )
        if data.get("coins_awarded"):
            field("Coins", f"`+{int(data['coins_awarded'])}`")
        if data.get("coin_balance") is not None:
            field("Wallet", f"`{int(data['coin_balance'])} coins`")

    elif notification_type == "event_line":
        spec["title"] = "\U0001F4CF Line bonus!"
        spec["description"] = f"**{team or 'A team'}** {line_bonus_summary(data)}"
        bonus = int(data.get("bonus_points") or points or 0)
        if bonus:
            field("Bonus", f"`+{bonus} pts`")

    elif notification_type == "event_blackout":
        spec["title"] = "\U0001F311 BLACKOUT!"
        spec["description"] = f"**{team or 'A team'}** completed the entire board"
        bonus = int(data.get("bonus_points") or points or 0)
        if bonus:
            field("Bonus", f"`+{bonus} pts`")

    elif notification_type == "event_lead_change":
        spec["title"] = f"\U0001F451 New leader: {team or 'a new team'}"
        via = f" after **{task_label}**" if task_label else ""
        spec["description"] = f"**{team or 'A team'}** takes first place{via}!"
        # Loot Sweep names the drop (+ points) that took the lead.
        item = data.get("received_item")
        if item:
            pts = data.get("points")
            spec["description"] += (f"\n-# with **{item}**"
                                    + (f" (+{fmt_pts(pts)} pts)" if pts else ""))
        field("Standings", _standings_lines(standings, 3), inline=False)

    elif notification_type == "event_pending":
        spec["title"] = "\U0001F50D Completion awaiting review"
        spec["description"] = f"**{task_label or 'A task'}** needs an admin's confirmation."
        if data.get("matched_target"):
            field("Counted", f"**{data['matched_target']}**")
        if player:
            field("Player", f"`{player}`")
        if team:
            field("Team", f"**{team}**")
        if data.get("note"):
            # A player's own words on a manual-task claim (ticket #551).
            field("Note", str(data["note"])[:200], inline=False)
        review_url = data.get("review_url") or url
        if review_url:
            field("Review", f"[Open the review queue]({review_url})", inline=False)
        if data.get("proof_url"):
            spec["thumbnail"] = data["proof_url"]

    elif notification_type == "event_signup_prompt":
        spec["title"] = f"\U0001F4E3 Sign up for {event_name}"
        how = {
            "self_join": "Pick your account, then choose your team.",
            "auto_assign": "Pick your account — you'll be placed on a team automatically.",
            "signup_pool": "Pick your account to join the sign-up pool; "
                           "admins will sort teams later.",
            "solo": "Pick your account — it's a free-for-all, everyone "
                    "competes on their own.",
        }.get(data.get("formation_mode"), "Pick your account to enter.")
        spec["description"] = (
            f"{data.get('description') or 'This event is open for sign-ups!'}\n\n"
            f"{how}\n-# One account per person. "
            f"Not linked yet? Sign in at droptracker.io first."
        )
        # When the button stops working (web70a): the event's start unless
        # late sign-ups are on. ends_at only for payloads queued before then.
        closes = _fmt_ts(data.get("signup_close_at") or data.get("ends_at"))
        if closes:
            field("Sign-ups close", closes)

    elif notification_type == "event_activation_failed":
        spec["title"] = f"⚠️ {event_name} could not start"
        reason = data.get("reason") or "It failed the activation checks."
        spec["description"] = (
            f"The scheduled start passed, but the event could not be "
            f"activated: {reason}"
        )
        starts = _fmt_ts(data.get("starts_at"))
        if starts:
            field("Scheduled start", starts)
        if url:
            field("Fix it", f"[Open the event manager]({url})", inline=False)

    elif notification_type == "event_end_failed":
        spec["title"] = f"⚠️ {event_name} needs attention at the finish"
        reason = data.get("reason") or "The end-of-event wrap-up did not complete."
        spec["description"] = (
            f"Something went wrong while ending the event: {reason}\n"
            f"Check the final standings and announcements — some may need "
            f"to be posted by hand."
        )
        ends = _fmt_ts(data.get("ends_at"))
        if ends:
            field("Scheduled end", ends)
        if url:
            field("Review it", f"[Open the event manager]({url})", inline=False)

    elif notification_type == "event_recovery_notice":
        spec["title"] = data.get("notice_title") or f"{event_name}: processing notice"
        spec["description"] = data.get("notice_body") or ""
        if url:
            field("Review it", f"[Open the event manager]({url})", inline=False)

    elif notification_type == "event_multi_clan_skipped":
        count = data.get("skipped_count") or 0
        who = data.get("skipped_players") or f"{count} player(s)"
        spec["title"] = f"⚠️ {count} player(s) need a team"
        spec["description"] = (
            f"These players are in more than one clan competing in "
            f"**{event_name}**, so they weren't auto-added to a whole-clan "
            f"team. Add each to a specific team to include them:\n{who}"
        )
        if url:
            field("Manage teams", f"[Open the event manager]({url})", inline=False)

    elif notification_type == "event_starting_soon":
        minutes = int(data.get("minutes_left") or 0)
        when = _fmt_minutes_left(minutes)
        spec["title"] = f"⏳ {event_name} starts in {when}"
        desc = data.get("description") or None
        line = f"[View the event]({url})" if url else None
        spec["description"] = "\n\n".join(p for p in (desc, line) if p)
        starts, ends = _fmt_ts(data.get("starts_at")), _fmt_ts(data.get("ends_at"))
        if starts:
            field("Starts", starts)
        if ends:
            field("Ends", ends)
        if data.get("competition_metric_line"):
            field("Race", data["competition_metric_line"], inline=False)

    elif notification_type == "event_ending_soon":
        minutes = int(data.get("minutes_left") or 0)
        when = _fmt_minutes_left(minutes)
        spec["title"] = f"⌛ {event_name} ends in {when}"
        spec["description"] = (f"Last push — [follow it live]({url})"
                               if url else "Last push!")
        field("Top 3 so far", _standings_lines(standings, 3), inline=False)
        ends = _fmt_ts(data.get("ends_at"))
        if ends:
            field("Ends", ends)

    elif notification_type == "event_competition_bonus":
        bonus = data.get("bonus") or {}
        pts = int(data.get("points") or bonus.get("points") or 0)
        spec["title"] = f"🎉 {player or 'A player'} earned +{pts} pts"
        reason = bonus.get("reason") or bonus.get("label") or "Bonus award"
        lines = [f"**{reason}**"]
        if bonus.get("cap_line"):
            lines.append(f"-# {bonus['cap_line']}")
        rank = data.get("rank")
        if rank:
            total = data.get("total_points")
            entry = (f"Now **#{rank}**" + (f" · {total:,} pts" if total else ""))
            lines.append(entry)
        if url:
            lines.append(f"[View the leaderboard]({url})")
        spec["description"] = "\n".join(lines)

    elif notification_type in ("event_conquest_capture", "event_conquest_battle",
                               "event_conquest_region", "event_conquest_summary",
                               "event_conquest_alert", "event_conquest_news"):
        # Conquest (web120a): every line is pre-composed at enqueue
        # (services/conquest_engine) so the embed and the V2 layout read the
        # same text.
        spec["title"] = {
            "event_conquest_capture": "\U0001F6A9 Territory taken",
            "event_conquest_battle": "\U0001F3B2 Battle",
            "event_conquest_region": "\U0001F451 Region control",
            "event_conquest_summary": f"\U0001F5FA️ {event_name}: map update",
            "event_conquest_alert": "\U0001F6A8 Under attack",
            "event_conquest_news": f"\U0001F4E3 {event_name}",
        }[notification_type]
        lines = [data.get(k) for k in ("conquest_headline", "conquest_dice_line",
                                        "conquest_summary_block",
                                        "conquest_detail_line")]
        spec["description"] = "\n".join(str(v) for v in lines if v) or None
        if data.get("conquest_icon"):
            spec["thumbnail"] = data["conquest_icon"]

    else:
        # Unknown event type — generic card so nothing crashes.
        spec["description"] = f"[View the event]({url})" if url else None

    return spec


def _fmt_minutes_left(minutes: int) -> str:
    """``90`` -> "1h 30m", ``60`` -> "1 hour", ``5`` -> "5 minutes"."""
    minutes = max(int(minutes or 0), 1)
    hours, mins = divmod(minutes, 60)
    if hours and mins:
        return f"{hours}h {mins}m"
    if hours:
        return f"{hours} {'hour' if hours == 1 else 'hours'}"
    return f"{mins} {'minute' if mins == 1 else 'minutes'}"
