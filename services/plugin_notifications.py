"""Event → plugin in-game notification inbox (P0 of the plan in
docs/EVENT_PLUGIN_NOTIFICATIONS_PLAN.md).

Per-player Redis inbox (``plugin:notify:{player_id}``) drained by
``GET /notifications`` on the intake API. Producers:

- ``services/event_engine._enqueue_notification`` → :func:`fan_out_event_notification`
  (called BEFORE the Discord message_config mute gate — a player's in-game
  notifications are independent of the event's Discord verbosity config),
- ``workers/webhook_consumer`` → :func:`push_submission_notice` (restores the
  ``/webhook`` response ``notice`` channel that queue mode silenced).

Safety contract: inbox entries are
``{id, type, ts, priority, event?, data, display?}`` (``priority`` is the
display importance hint described at :data:`PRIORITY_FOR_TYPE`; a client that
does not know it treats every entry as ``normal``). ``data`` is typed fields
only and is unchanged for older plugins, which render it themselves.
``display`` (since 2026-10) is the server-composed wording for newer plugins:
plain text in fixed slots, never markup, colours, format strings or links. See
services/plugin_display.py for what it may carry and why. Unknown types are
still dropped silently. ``submission_notice`` (legacy processor notice text)
is rendered by the plugin as sanitized plain chat gated by its existing
receiveInGameMessages toggle.

Per-type website prefs (``player_notification_prefs``) are enforced here at
delivery time: a disabled type never enters the inbox. ``event_task_progress``
is deliberately NOT web-configurable — it is always delivered and filtered by
a plugin-side config toggle (the mute switch for the noisiest type lives in
game, and no option may exist in two places).

Module-level imports are stdlib-only on purpose (the unit tests load this file
directly and the conftest stubs ``db``/``utils``); anything DB- or
Redis-shaped is lazy-imported inside functions. All Redis delivery is
best-effort: a Redis outage must never break event processing or submission
intake.
"""
from __future__ import annotations

import json
import time
import uuid
from urllib.parse import unquote

from utils.image_storage import IMG_PREFIX, key_from_url
from utils.task_progress import DISTINCT_GROUP_MODES, DISTINCT_ITEM_KINDS, GROUP_MODES

INBOX_KEY_TEMPLATE = "plugin:notify:{player_id}"
INBOX_CAP = 50
INBOX_TTL_SECONDS = 24 * 3600
DRAIN_BATCH_LIMIT = 25
# Long-poll wake channel: every inbox push publishes the player_id here so a
# held ``GET /notifications?wait=N`` returns immediately instead of waiting
# out its poll timer. Mirrored as a literal in api/notify_wake.py (the API
# process must not import services.* at module scope — test conftest stubs it).
WAKE_CHANNEL = "plugin:notify:wake"
# Free-form notice text is capped defensively; the plugin caps again on render.
NOTICE_MAX_CHARS = 500

# "What is this player working toward" stamp (P0.5): written at apply time
# when the player's own submission advances an incomplete task; read by
# /event_state to headline the HUD. A few hours is long enough to survive a
# session, short enough to fall back to team progress when they move on.
FOCUS_KEY_TEMPLATE = "plugin:focus:{player_id}:{event_id}"
FOCUS_TTL_SECONDS = 6 * 3600

# Public /img host (same values notification_service uses for Discord
# thumbnails) — used for focus-task icon URLs when the icon is not an item
# (NPC/skill icons have no client-side sprite).
IMG_BASE = "https://www.droptracker.io/img"
STATIC_IMG_DIR = "/store/droptracker/disc/static/assets/img"


def _img_url(relative_path):
    """Absolute /img/ URL for a relative asset path, or None."""
    return f"{IMG_BASE}/{relative_path}" if relative_path else None


def _img_relative(url):
    """Relative /img/ path for an asset URL already on our host, else None."""
    from utils.plugin_urls import img_relative
    return img_relative(url)

AUDIENCE_TEAM = "team"
AUDIENCE_EVENT = "event"

# /event_state per-entry list caps: the plugin renders a task picker and a
# roster inline in a 225px side panel — bound the payload, don't paginate.
TASKS_LIMIT = 60
REQUIREMENTS_LIMIT = 12
MEMBERS_LIMIT = 60

# GET /event_roster caps (web103a). This payload is the WHOLE event's
# membership, not the viewer's team: a three-clan clan-vs-clan of 400-member
# clans is ~1200 names, roughly 6 KB gzipped. That is fine for a fetch the
# client only repeats when ``roster_version`` changes, and would be indefensible
# inside the continuous /event_state poll — which is why it lives apart.
# Truncation keeps the oldest joiners so the badge set stays stable as a roster
# grows past the cap, rather than reshuffling under the player every refresh.
ROSTER_TEAMS_LIMIT = 32
ROSTER_NAMES_LIMIT = 2000
# Cached per EVENT, not per viewer: every client in the event reads byte-for-byte
# the same map, and a roster change is announced by roster_version anyway, so a
# stale window costs nothing but a late badge (audit P0-14's lesson).
ROSTER_CACHE_KEY_TEMPLATE = "plugin:event_roster:{event_id}"
ROSTER_CACHE_SECONDS = 300

# Team submissions feed (t68): the viewer's own team's scoring ledger, in the
# shape the plugin's RecentSubmission renderer already consumes. Cached per
# TEAM rather than per viewer — one completion wakes a whole roster's clients
# at once and every teammate reads the identical list (audit P0-14's lesson).
# The TTL is the freshness/cost trade: the query is a 10-row indexed read, so
# half a minute keeps the feed live without letting a 60-player roster turn a
# poll burst into 60 reads.
TEAM_SUBMISSIONS_LIMIT = 10
TEAM_SUBMISSIONS_CACHE_SECONDS = 30
TEAM_SUBMISSIONS_KEY_TEMPLATE = "plugin:team_subs:{team_id}"
# Ledger statuses that actually scored — rejected/revoked rows never show.
CREDITED_STATUSES = ("auto", "confirmed", "manual")

# Which notification_queue event types are delivered in-game, and to whom.
# Types absent here (event_pending, event_activation_failed,
# event_signup_prompt, event_pot) are Discord admin/announcement concerns
# with no in-game audience.
AUDIENCE_FOR_TYPE = {
    "event_completion": AUDIENCE_TEAM,
    "event_task_progress": AUDIENCE_TEAM,
    "event_line": AUDIENCE_TEAM,
    "event_blackout": AUDIENCE_TEAM,
    "event_board_turn": AUDIENCE_TEAM,
    "event_board_roll_prompt": AUDIENCE_TEAM,
    "event_lead_change": AUDIENCE_EVENT,
    "event_started": AUDIENCE_EVENT,
    "event_ended": AUDIENCE_EVENT,
    # Recurring schedules (web82a): scoring window opened/closed — every
    # participant wants "the weekend is live" in-game as much as on Discord.
    "event_window_opened": AUDIENCE_EVENT,
    "event_window_closed": AUDIENCE_EVENT,
    # A lightning round started, or its first-team bonus was claimed.
    "event_lightning": AUDIENCE_EVENT,
}

# Types a player may switch off on the website (P1 UI writes
# player_notification_prefs). Absent-from-prefs means enabled — defaults are
# all-on. event_task_progress is client-toggle-only by design (see module
# docstring); submission_notice is gated by the plugin's existing
# receiveInGameMessages config.
WEB_PREF_TYPES = (
    "event_completion",
    "event_line",
    "event_blackout",
    "event_board_turn",
    "event_board_roll_prompt",
    "event_lead_change",
    "event_started",
    "event_ended",
    "event_window_opened",
    "event_window_closed",
)

# Submission-side chat a player may switch off on the website. Not event types:
# they never go through fan-out, the submission processor checks them itself
# (:func:`player_pref_enabled`). drop_confirmation is the routine "Drop
# processed - a message has been sent to X" line. Plugin 6.0.10+ carries its
# own toggle and sends it on every submission; when that field is present it
# wins over this pref (see data/submissions/common.wants_drop_confirmation),
# so the website switch is what covers older plugin builds.
SUBMISSION_PREF_TYPES = ("drop_confirmation",)
# Clan-side chat a player may switch off on the website. Not event types
# either: a clan admin's "send in-game message to members" announcement
# (:func:`push_clan_announcement`) checks it itself.
CLAN_PREF_TYPES = ("clan_announcement",)
# Everything the website / Discord settings panels list per account.
PLAYER_PREF_TYPES = WEB_PREF_TYPES + SUBMISSION_PREF_TYPES + CLAN_PREF_TYPES

# Broadcast importance (t66): the plugin styles/queues pop-ups by this, so a
# raid drop that just finished a tile no longer reads like the next 50-KC
# tick. The distinguishing data was already on the wire (event_completion
# carries cell_idxs) — it was simply never labelled. Additive and
# versionless like the rest of the envelope: a client that predates the field
# (or sees a value it doesn't know) must treat it as PRIORITY_NORMAL.
PRIORITY_HIGH = "high"
PRIORITY_NORMAL = "normal"
PRIORITY_LOW = "low"

# Baseline importance per type. event_completion is the one type whose
# importance depends on its payload (see :func:`derive_priority`).
PRIORITY_FOR_TYPE = {
    "event_completion": PRIORITY_NORMAL,
    # The noisy one: progress ticks and KC/XP milestones alike.
    "event_task_progress": PRIORITY_LOW,
    "event_line": PRIORITY_HIGH,
    "event_blackout": PRIORITY_HIGH,
    "event_lead_change": PRIORITY_HIGH,
    "event_started": PRIORITY_HIGH,
    "event_ended": PRIORITY_HIGH,
    # Recurring schedules (web82a): a scoring window opening/closing is this
    # event starting/ending as far as a player in game is concerned.
    "event_window_opened": PRIORITY_HIGH,
    "event_window_closed": PRIORITY_HIGH,
    "event_lightning": PRIORITY_HIGH,
    # Board game: a move or a roll prompt is an action to take, not a
    # headline — the completion that earned the roll carries the weight.
    "event_board_turn": PRIORITY_NORMAL,
    "event_board_roll_prompt": PRIORITY_NORMAL,
    "submission_notice": PRIORITY_NORMAL,
    # Written by the clan's leadership for the whole clan: it should get
    # past the plugin's "important pop-ups only" filter.
    "clan_announcement": PRIORITY_HIGH,
}


def derive_priority(notification_type: str, data: dict) -> str:
    """How loudly the plugin should announce one broadcast.

    Pure and payload-only: this runs inside the envelope builder on the
    event-apply path, so it may never query anything. Unknown types resolve
    to ``PRIORITY_NORMAL`` — the same value old plugin builds assume for a
    missing field.
    """
    if notification_type == "event_completion":
        # cell_idxs is emitted for every completion (empty on non-bingo
        # events, or when the completion marked no new cell), so a non-empty
        # list means exactly "this one finished a tile".
        cell_idxs = (data or {}).get("cell_idxs")
        if isinstance(cell_idxs, (list, tuple)) and len(cell_idxs) > 0:
            return PRIORITY_HIGH
    return PRIORITY_FOR_TYPE.get(notification_type, PRIORITY_NORMAL)


def _redis():
    """Raw redis handle (the RedisClient wrapper exposes no pipeline/list-trim ops)."""
    from utils.redis import RedisClient

    return RedisClient().client


def _inbox_key(player_id) -> str:
    return INBOX_KEY_TEMPLATE.format(player_id=int(player_id))


def build_envelope(notification_type: str, data: dict, event: dict = None,
                   now: int = None) -> dict:
    """The typed wire envelope. Versionless by design: future needs are new
    ``type`` strings (which unaware plugins drop), never mutations of existing
    ones — or, as with ``priority``, a new optional field older builds ignore."""
    ts = int(now if now is not None else time.time())
    envelope = {
        "id": f"{ts}-{uuid.uuid4().hex[:8]}",
        "type": notification_type,
        "ts": ts,
        "priority": derive_priority(notification_type, data),
        "data": dict(data or {}),
    }
    if isinstance(event, dict) and event.get("id") is not None:
        envelope["event"] = {"id": event.get("id"), "name": event.get("name")}
    return envelope


def push_to_inbox(player_id, envelope: dict) -> bool:
    """Best-effort append to one player's inbox (capped, TTL-refreshed)."""
    if not player_id:
        return False
    try:
        serialized = json.dumps(envelope, default=str)
        key = _inbox_key(player_id)
        pipe = _redis().pipeline()
        pipe.rpush(key, serialized)
        pipe.ltrim(key, -INBOX_CAP, -1)
        pipe.expire(key, INBOX_TTL_SECONDS)
        pipe.publish(WAKE_CHANNEL, str(int(player_id)))
        pipe.execute()
        return True
    except Exception as e:
        print(f"[plugin_notifications] inbox push failed for player {player_id}: {e}")
        return False


def drain_inbox(player_id, limit: int = DRAIN_BATCH_LIMIT) -> list:
    """Pop up to ``limit`` entries (FIFO). LRANGE+LTRIM run in one MULTI/EXEC
    pipeline; the only reader of a given inbox is that player's own plugin, so
    there is no competing consumer to race."""
    if not player_id:
        return []
    key = _inbox_key(player_id)
    try:
        pipe = _redis().pipeline()
        pipe.lrange(key, 0, int(limit) - 1)
        pipe.ltrim(key, int(limit), -1)
        raw_items = pipe.execute()[0] or []
    except Exception as e:
        print(f"[plugin_notifications] inbox drain failed for player {player_id}: {e}")
        return []
    entries = []
    for item in raw_items:
        try:
            if isinstance(item, bytes):
                item = item.decode("utf-8")
            envelope = json.loads(item)
        except Exception:
            continue
        # An entry with an end time that has passed (a clan announcement about
        # something already over) is dropped here rather than shown.
        if expired(envelope):
            continue
        entries.append(envelope)
    return entries


def push_submission_notice(player_id, message) -> bool:
    """Deliver a processor notice (the pre-queue-mode /webhook ``notice``) to
    the submitting player's inbox."""
    if not player_id or not message:
        return False
    data = {"message": str(message)[:NOTICE_MAX_CHARS]}
    return push_to_inbox(player_id, build_envelope("submission_notice", data))


# --------------------------------------------------------------------------- #
# Clan announcements (group admin → every member's plugin)
# --------------------------------------------------------------------------- #
CLAN_ANNOUNCEMENT_TYPE = "clan_announcement"
#: In-game text cap. The plugin caps a display's text at 240 characters; the
#: clan-name prefix ("AstralStar: ") comes out of that budget.
CLAN_ANNOUNCEMENT_MAX_CHARS = 200
#: The global group: every player. Only site staff may message it in game
#: (web_api/routes/announcements.py), and its messages default to chat only.
GLOBAL_GROUP_ID = 2


#: Where the in-game line is drawn: a game message, or a clan broadcast line
#: (plugins 6.1.27+; older builds ignore the field and draw a game line).
CLAN_ANNOUNCEMENT_CHANNELS = ("game", "clan")


def clan_announcement_envelope(announcement_id, group_id, group_name, title, message,
                               now: int = None, until=None, channel: str = "game",
                               popup: bool = True, color: str = None,
                               icon_item_id: int = None) -> dict:
    """The ``clan_announcement`` envelope: rendered by plugins that read the
    server's ``display`` block (6.1.12+); older builds drop the unknown type.

    With no ``event`` on the envelope the plugin writes ``display.text`` as a
    plain ``[DropTracker]`` chat line, so the clan name leads the text. The
    pop-up draws ``display.card``: "<CLAN> ANNOUNCEMENT" over the title, the
    message as the detail line. Without a card the slim banner used the title
    as its caption and cut the message off mid-word (seen rendering it with
    the plugin's own code); ``STARTED`` is the kind with the flag emblem and
    no "time left" note. The chat line is where the full message reads.
    ``popup=False`` sends the chat line alone: every plugin that renders these
    at all (6.1.12+) reads ``display.toast``, so it needs no newer build.
    ``color`` and ``icon_item_id`` restyle the card (suggestion #319,
    ``services/announcement_style``): the icon is an item sprite the client
    draws itself, in place of the kind's emblem.
    Typographic punctuation is folded to ASCII for the game font.
    ``data.task_label`` is only there to give
    each announcement its own pop-up dedupe key (the plugin keys pop-ups on
    event|task|type, and two announcements inside its 10s window would
    otherwise swallow the second)."""
    from services.announcement_style import card_colors
    from services.plugin_display import clean

    group_name = clean(_game_text(group_name), 40) or "Your clan"
    message = (clean(_game_text(message), CLAN_ANNOUNCEMENT_MAX_CHARS)
               or clean(_game_text(title), CLAN_ANNOUNCEMENT_MAX_CHARS))
    title = clean(_game_text(title)) or f"{group_name} announcement"
    data = {
        "announcement_id": int(announcement_id),
        "group_id": int(group_id),
        "group_name": group_name,
        "message": message,
        "task_label": f"announcement {int(announcement_id)}",
    }
    envelope = build_envelope(CLAN_ANNOUNCEMENT_TYPE, data, now=now)
    if until is not None:
        # The inbox drain drops it past this instant (suggestion #247): a
        # "mass at 20:00" line should not greet a member the next morning.
        envelope["expires_at"] = _as_epoch(until)
    envelope["display"] = {
        "v": 1,
        "title": title,
        "text": f"{group_name}: {message}",
        "chat": {"tag": "ANNOUNCEMENT", "tone": "info", "emphasis": None,
                 "channel": "clan" if channel == "clan" else "game"},
        "toast": bool(popup),
        "icon_item_id": int(icon_item_id) if popup and icon_item_id else None,
        "card": {
            **card_colors(color),
            "caption": clean(f"{group_name} announcement", 40),
            "headline": title,
            "detail": message,
        } if popup else None,
    }
    return envelope


_GAME_PUNCTUATION = str.maketrans({
    "\u2014": "-", "\u2013": "-", "\u2018": "'", "\u2019": "'",
    "\u201c": '"', "\u201d": '"', "\u2026": "...", "\u00a0": " ",
})


def _game_text(value):
    """Typographic punctuation (what phones and word processors type) folded
    to what the game font has."""
    return None if value is None else str(value).translate(_GAME_PUNCTUATION)


def group_member_player_ids(session, group_id) -> set:
    """Every player in the group (``user_group_association``; a set, since
    the table can hold duplicate player rows)."""
    from sqlalchemy import text

    rows = session.execute(
        text("SELECT player_id FROM user_group_association "
             "WHERE group_id = :gid AND player_id IS NOT NULL"),
        {"gid": int(group_id)},
    ).fetchall()
    return {int(r[0]) for r in rows}


def _as_epoch(value) -> int:
    """A naive-UTC/aware datetime or a number -> unix seconds."""
    if hasattr(value, "timestamp"):
        if getattr(value, "tzinfo", None) is None:
            import calendar
            return int(calendar.timegm(value.timetuple()))
        return int(value.timestamp())
    return int(value)


def expired(envelope: dict, now: float = None) -> bool:
    """True once an envelope's optional ``expires_at`` has passed."""
    raw = (envelope or {}).get("expires_at")
    if raw in (None, ""):
        return False
    try:
        return float(raw) <= float(now if now is not None else time.time())
    except (TypeError, ValueError):
        return False


def clan_announcement_recipients(session, group_id, audience: dict = None) -> dict:
    """Who an in-game announcement would go to: ``{"player_ids": set,
    "members": int, "unknown_version": int}``. The composer's count and the
    send both use this, so the number shown is the number sent.

    Members who switched ``clan_announcement`` off are skipped. ``audience``
    is a normalized filter set (``services/announcement_audience.py``); a
    filter that can't be applied raises rather than messaging everyone."""
    members = group_member_player_ids(session, group_id)
    total, unknown = len(members), 0
    if audience:
        from services.announcement_audience import filter_members

        members, unknown = filter_members(session, group_id, members, audience)
    members = members - _players_with_type_disabled(session, CLAN_ANNOUNCEMENT_TYPE, members)
    return {"player_ids": members, "members": total, "unknown_version": unknown}


def push_clan_announcement(session, *, announcement_id, group_id, group_name, title,
                           message, until=None, channel: str = "game",
                           popup: bool = True, audience: dict = None,
                           color: str = None, icon_item_id: int = None) -> int:
    """Queue an announcement in the plugin inbox of every member the audience
    filters leave in (:func:`clan_announcement_recipients`). Returns how many
    inboxes it went to.

    An inbox lives 24h, so a member who logs in within a day still sees it;
    after that it is gone (the post itself stays on the site and Discord).
    One pipeline for the whole clan: a ~500-member clan is one round trip,
    not 500. Best-effort like every inbox write."""
    if not group_id:
        return 0
    members = clan_announcement_recipients(session, group_id, audience)["player_ids"]
    if not members:
        return 0
    envelope = clan_announcement_envelope(announcement_id, group_id, group_name, title, message,
                                          until=until, channel=channel, popup=popup,
                                          color=color, icon_item_id=icon_item_id)
    serialized = json.dumps(envelope, default=str)
    try:
        pipe = _redis().pipeline(transaction=False)
        for player_id in members:
            key = _inbox_key(player_id)
            pipe.rpush(key, serialized)
            pipe.ltrim(key, -INBOX_CAP, -1)
            pipe.expire(key, INBOX_TTL_SECONDS)
            pipe.publish(WAKE_CHANNEL, str(int(player_id)))
        pipe.execute()
    except Exception as e:
        print(f"[plugin_notifications] clan announcement push failed for group {group_id}: {e}")
        return 0
    return len(members)


def stamp_player_focus(player_id, event_id, task_id) -> None:
    """Record the task this player's own submission just advanced. Best-effort."""
    if not player_id or not event_id or not task_id:
        return
    try:
        key = FOCUS_KEY_TEMPLATE.format(player_id=int(player_id),
                                        event_id=int(event_id))
        _redis().setex(key, FOCUS_TTL_SECONDS, str(int(task_id)))
    except Exception:
        pass


def _stamped_focus_task_id(player_id, event_id):
    try:
        raw = _redis().get(FOCUS_KEY_TEMPLATE.format(
            player_id=int(player_id), event_id=int(event_id)))
        if raw is None:
            return None
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8")
        return int(raw)
    except Exception:
        return None


def resolve_item_icon_id(session, item_name):
    """Game item id for an item name (un-noted, lowest id), or None. The
    client renders the sprite locally via ItemManager — no image fetch."""
    if not item_name:
        return None
    try:
        from utils.event_item_names import ids_for_event_name

        listed = ids_for_event_name(item_name)
        if listed:
            return listed[0]
        from sqlalchemy import func

        from db.models import ItemList

        iid = (session.query(func.min(ItemList.item_id))
               .filter(ItemList.item_name == str(item_name),
                       ItemList.noted.is_(False))
               .scalar())
        return int(iid) if iid is not None else None
    except Exception:
        return None


def pick_focus_task(tasks, progress_by_task, stamped_task_id=None):
    """Choose the task to headline the HUD. Pure logic (unit-tested).

    ``tasks``: list of {"id", "label", "type", "target_value"} dicts.
    ``progress_by_task``: {task_id: {"progress": int, "completed": bool}}.

    Order: the stamped (player-inferred) task while it is still incomplete;
    else the most-progressed incomplete task (completion ratio, ties to the
    lower id); else the first task with no progress at all; else None (team
    finished everything). Returns (task_dict, source) or (None, None).
    """
    by_id = {t["id"]: t for t in tasks}

    def _completed(task_id):
        return bool((progress_by_task.get(task_id) or {}).get("completed"))

    if stamped_task_id is not None and stamped_task_id in by_id \
            and not _completed(stamped_task_id):
        return by_id[stamped_task_id], "inferred"

    best = None
    best_ratio = 0.0
    for task in tasks:
        state = progress_by_task.get(task["id"]) or {}
        if state.get("completed"):
            continue
        progress = int(state.get("progress") or 0)
        if progress <= 0:
            continue
        need = max(int(task.get("target_value") or 0), 1)
        if task.get("type") in ("pb_target", "skill_target"):
            need = 1
        ratio = progress / need
        if best is None or ratio > best_ratio \
                or (ratio == best_ratio and task["id"] < best["id"]):
            best = task
            best_ratio = ratio
    if best is not None:
        return best, "team_progress"

    for task in tasks:
        if not _completed(task["id"]):
            return task, "first_task"
    return None, None


def _task_icon(session, task_row):
    """(icon_item_id, icon_path) for an event task, via the site's task-tile
    derivation (the same source Discord thumbnails use). Prefers an item id
    (client renders the sprite locally); falls back to an /img-relative path for
    NPC/skill icons whose asset exists on disk. (None, None) when nothing
    resolves. Never raises.

    A path, not a URL: the RuneLite plugin may only load images from hosts
    hardcoded in the plugin, so it anchors this itself. See utils/group_icon.py
    for the same rule applied to group icons."""
    import os

    try:
        from sqlalchemy import func

        from db.models import ItemList, NpcList
        from web_api.task_tiles import (
            build_tile,
            icon_asset_path,
            spec_names,
            tile_spec,
        )

        spec = tile_spec({
            "id": task_row.id, "type": task_row.type, "label": task_row.label,
            "target": task_row.target, "target_value": task_row.target_value,
            "config": task_row.config,
        })
        item_names, npc_names = spec_names(spec)
        item_ids: dict = {}
        if item_names:
            for iid, name in (
                session.query(func.min(ItemList.item_id), ItemList.item_name)
                .filter(ItemList.item_name.in_(item_names), ItemList.noted.is_(False))
                .group_by(ItemList.item_name)
                .all()
            ):
                item_ids[" ".join(name.strip().lower().split())] = iid
        npc_ids: dict = {}
        if npc_names:
            for nid, name in (
                session.query(func.min(NpcList.npc_id), NpcList.npc_name)
                .filter(NpcList.npc_name.in_(npc_names))
                .group_by(NpcList.npc_name)
                .all()
            ):
                npc_ids[" ".join(name.strip().lower().split())] = nid
        tile = build_tile(spec, item_ids, npc_ids)
        for icon in tile.get("icons") or []:
            if icon.get("type") == "item" and icon.get("id"):
                return int(icon["id"]), None
        for icon in tile.get("icons") or []:
            rel = icon_asset_path(icon)
            if rel and os.path.exists(os.path.join(STATIC_IMG_DIR, rel)):
                return None, rel
    except Exception:
        pass
    return None, None


def _requirement_entries(config: dict) -> list:
    """Ordered, de-duplicated item requirements from an item_collection
    config, keeping per-item ``quantity`` and ``points`` (the fields
    ``web_api.task_tiles._config_items`` drops). Pure."""
    out: list = []
    seen: set = set()

    def _add(entry) -> None:
        if isinstance(entry, str):
            name, qty, pts = entry, None, None
        elif isinstance(entry, dict):
            name = entry.get("item_name") or entry.get("name")
            qty = entry.get("quantity")
            pts = entry.get("points")
        else:
            return
        key = " ".join(str(name or "").strip().lower().split())
        if not key or key in seen:
            return
        seen.add(key)
        row = {"name": str(name).strip()}
        try:
            if qty is not None and int(qty) > 1:
                row["quantity"] = int(qty)
        except (TypeError, ValueError):
            pass
        try:
            if pts is not None:
                row["points"] = int(float(pts))
        except (TypeError, ValueError):
            pass
        out.append(row)

    for it in config.get("items") or []:
        _add(it)
    for it in config.get("any_of") or []:
        _add(it)
    for group in config.get("groups") or []:
        if isinstance(group, dict):
            for it in group.get("items") or []:
                _add(it)
    for path in config.get("paths") or []:
        if isinstance(path, dict):
            for group in path.get("groups") or []:
                if isinstance(group, dict):
                    for it in group.get("items") or []:
                        _add(it)
            for it in path.get("items") or []:  # points path: weighted item list
                _add(it)
    return out


def _norm_name(value) -> str:
    """Case/whitespace-insensitive item-name key (mirrors event_engine._norm)."""
    return " ".join(str(value or "").strip().lower().split())


def mark_obtained_requirements(requirements: list, config: dict,
                               collected_names: set) -> list:
    """Annotate requirement entries with ``"obtained": True`` when the team
    has already banked that item AND re-receiving it can no longer advance
    the task — the plugin strikes those lines through in task tooltips.

    Eligible kinds: :data:`DISTINCT_ITEM_KINDS` (``all_of``/``assembly``/
    ``any_of_distinct`` — every listed item counts once), a list set to count
    each item once per team (``once_each``), and ``groups`` for
    items inside all_of / any_of_distinct groups. ``any_of`` re-receives still fold into
    progress and ``point_collection`` items are re-earnable for points, so
    those are never annotated. ``collected_names`` is a set of normalized
    ``EventCompletion.matched_target`` values.
    Mutates and returns ``requirements``. Pure.
    """
    if not requirements or not collected_names:
        return requirements
    kind = (config.get("kind") if isinstance(config, dict) else None) or "any_of"
    from utils import task_repeat

    # Only item lists carry requirement rows, so the type is known here.
    if kind in DISTINCT_ITEM_KINDS or task_repeat.once_each(
            "item_collection", None, config):
        eligible = None  # every listed item
    elif kind == "groups":
        eligible = set()
        for group in (config.get("groups") or []):
            if not isinstance(group, dict):
                continue
            mode = group.get("mode") if group.get("mode") in GROUP_MODES else "all_of"
            if mode not in DISTINCT_GROUP_MODES:
                continue
            for it in group.get("items") or []:
                name = it if isinstance(it, str) \
                    else (it or {}).get("item_name") or (it or {}).get("name")
                key = _norm_name(name)
                if key:
                    eligible.add(key)
    else:
        return requirements
    for req in requirements:
        key = _norm_name(req.get("name"))
        if key in collected_names and (eligible is None or key in eligible):
            req["obtained"] = True
    return requirements


def describe_task(task: dict) -> tuple:
    """(description, requirements) explaining one event task to the plugin.

    ``task``: {"type", "label", "target", "target_value", "config"} (the
    EventTask columns). The sentence is composed server-side so every client
    renders identical wording; ``requirements`` is the capped per-item list
    ([{"name", "quantity"?, "points"?}]) for item-list tasks, else []. Pure.
    """
    from web_api.task_tiles import _fmt_num, _fmt_time, _parse_config

    task_type = task.get("type")
    target = (task.get("target") or "").strip()
    tv = task.get("target_value")
    config = _parse_config(task.get("config"))

    if task_type == "item_collection":
        reqs = _requirement_entries(config)
        total = len(reqs)
        capped = reqs[:REQUIREMENTS_LIMIT]
        extra = f" (+{total - len(capped)} more)" if total > len(capped) else ""
        # Metric alternatives of an any_path config ("boss pet OR 5,000 GWD
        # kills") — summarized into the sentence; they carry no item rows.
        metric_bits = []
        for path in config.get("paths") or []:
            if not isinstance(path, dict):
                continue
            if path.get("kind") == "points":
                # Points path ("Full set OR 500 pts of listed items") — its
                # weighted items ride in the shared requirements list above.
                metric_bits.append(f"{_fmt_num(path.get('need'))} pts of listed items")
                continue
            if not path.get("metric"):
                continue
            npcs = [str(n).strip() for n in (path.get("npcs") or []) if str(n).strip()]
            at = f" at {', '.join(npcs[:4])}" if npcs else ""
            if path["metric"] == "kc":
                metric_bits.append(f"{_fmt_num(path.get('need'))} kills{at}")
            else:
                metric_bits.append(f"{_fmt_num(path.get('need'))} GP of drops{at}")
        if not reqs and not metric_bits:
            if target and isinstance(tv, int) and tv > 1:
                return f"Obtain {tv}× {target}.", []
            if target:
                return f"Obtain {target}.", []
            return None, []
        kind = config.get("kind") or "any_of"
        if kind == "point_collection":
            desc = (f"Earn {_fmt_num(tv)} points. Each listed item awards "
                    f"its own point value{extra}.")
        elif kind == "all_of":
            desc = f"Collect every one of the {total} listed items{extra}."
        elif kind == "any_of_distinct" and isinstance(tv, int) and tv > 1:
            desc = (f"Collect any {tv} different items from the {total} listed"
                    f"{extra}. Each item counts once.")
        elif kind == "assembly":
            desc = f"Assemble the complete set: {total} pieces{extra}."
        elif kind == "groups":
            desc = f"Complete every listed item requirement{extra}."
        elif kind == "any_path":
            ors = " OR ".join(metric_bits)
            if reqs and metric_bits:
                desc = f"Complete any one path: the listed items OR {ors}{extra}."
            elif metric_bits:
                desc = f"Complete any one path: {ors}."
            else:
                desc = f"Complete any one of the listed item paths{extra}."
        elif isinstance(tv, int) and tv > 1:
            desc = f"Collect any {tv} of the {total} listed items{extra}."
        else:
            desc = f"Collect any one of the {total} listed items{extra}."
        from utils import task_repeat
        if task_repeat.once_each(task_type, target, config):
            desc += " Each different item counts once per team."
        return desc, capped

    if task_type == "kc_target":
        return (f"Reach {_fmt_num(tv)} kills at {target or 'the target boss'}.", [])
    if task_type == "pb_target":
        boss = target or "the target boss"
        time_s = _fmt_time(tv)
        mode = config.get("mode")
        try:
            need = int(config.get("need") or 1)
        except (TypeError, ValueError):
            need = 1
        if mode == "whole_team":
            return (f"Every player on the team must beat {time_s} at {boss}.", [])
        if mode == "unique_players":
            return (f"{need} different players must each beat {time_s} at {boss}.", [])
        if mode == "times" and need > 1:
            return (f"Beat {time_s} at {boss} {need} times — repeat kills count.", [])
        return (f"Beat a personal best of {time_s} at {boss}.", [])
    if task_type == "xp_target":
        skill = target.capitalize() if target else "the target skill"
        return f"Gain {_fmt_num(tv)} {skill} XP as a team.", []
    if task_type == "skill_target":
        skill = target.capitalize() if target else "the target skill"
        return f"Reach level {tv} {skill} on one account.", []
    if task_type == "loot_value":
        sources = [str(n).strip() for n in (config.get("source_npcs") or []) if str(n).strip()]
        if target and target not in sources:
            sources.append(target)
        scope = f" from {', '.join(sources[:6])}" if sources else ""
        return f"Loot {_fmt_num(tv)} GP worth of drops{scope}.", []
    if task_type == "ca_target":
        from web_api.task_requirements import requirement_spec
        return requirement_spec(task)["summary"] + ".", []
    if task_type == "ehp_target":
        return f"Gain {_fmt_num(tv)} EHP (efficient hours played).", []
    if task_type == "ehb_target":
        return f"Gain {_fmt_num(tv)} EHB (efficient hours bossed).", []
    return None, []


def _batch_task_tiles(session, task_rows) -> dict:
    """{task_id: {"icon_item_id", "icon_path", "badge", "value"}} for a whole
    event's tasks, resolving item/NPC names in two bulk queries (the per-task
    variant of this is :func:`_task_icon`; a 30-task bingo board must not run
    60 lookups per /event_state). Never raises."""
    import os

    tiles: dict = {}
    try:
        from sqlalchemy import func

        from db.models import ItemList, NpcList
        from web_api.task_tiles import (
            build_tile,
            icon_asset_path,
            spec_names,
            tile_spec,
        )

        specs = {}
        item_names: set = set()
        npc_names: set = set()
        for task_row in task_rows:
            try:
                spec = tile_spec({
                    "id": task_row.id, "type": task_row.type,
                    "label": task_row.label, "target": task_row.target,
                    "target_value": task_row.target_value,
                    "config": task_row.config,
                })
            except Exception:
                continue
            specs[task_row.id] = spec
            items, npcs = spec_names(spec)
            item_names |= items
            npc_names |= npcs

        item_ids: dict = {}
        if item_names:
            for iid, name in (
                session.query(func.min(ItemList.item_id), ItemList.item_name)
                .filter(ItemList.item_name.in_(item_names), ItemList.noted.is_(False))
                .group_by(ItemList.item_name)
                .all()
            ):
                item_ids[" ".join(name.strip().lower().split())] = iid
        npc_ids: dict = {}
        if npc_names:
            for nid, name in (
                session.query(func.min(NpcList.npc_id), NpcList.npc_name)
                .filter(NpcList.npc_name.in_(npc_names))
                .group_by(NpcList.npc_name)
                .all()
            ):
                npc_ids[" ".join(name.strip().lower().split())] = nid

        for task_id, spec in specs.items():
            tile = build_tile(spec, item_ids, npc_ids)
            icon_item_id = None
            icon_path = None
            for icon in tile.get("icons") or []:
                if icon.get("type") == "item" and icon.get("id"):
                    icon_item_id = int(icon["id"])
                    break
            if icon_item_id is None:
                for icon in tile.get("icons") or []:
                    rel = icon_asset_path(icon)
                    if rel and os.path.exists(os.path.join(STATIC_IMG_DIR, rel)):
                        icon_path = rel
                        break
            tiles[task_id] = {
                "icon_item_id": icon_item_id,
                "icon_path": icon_path,
                "badge": tile.get("badge"),
                "value": tile.get("value"),
            }
    except Exception as e:
        print(f"[plugin_notifications] batch tile resolve failed: {e}")
    return tiles


def _task_screenshot_names(task_type, target, config: dict) -> set:
    """Normalized item names a task can be credited by — the pool the plugin
    force-screenshots for proof while the task is incomplete. Pure; config is
    an already-parsed dict. Only item-bearing task types contribute:

    - ``item_collection``: the single ``target`` plus every listed name
      (``items`` / ``any_of`` / ``groups`` / ``paths``), plus Gold ring
      when a DT2 vestige is listed and ``vestige_rings`` isn't off,
    - ``loot_sweep``: every drop-sourced matcher key (pet entries credit from
      pet submissions, which carry their own screenshot config).
    """
    names: set = set()
    try:
        if task_type == "item_collection":
            from services.event_engine import _config_item_entries, _norm

            names.update(_config_item_entries(config or {}).keys())
            target_norm = _norm(target)
            if target_norm:
                names.add(target_norm)
            # DT2 pity rolls: a Gold ring from a vestige's boss credits the
            # task AS that vestige (event_engine._ring_vestige_for_task), so
            # it needs proof too — unless the task switched rings off.
            from utils import vestige_rings

            if (vestige_rings.rings_count(config)
                    and any(vestige_rings.is_vestige(n) for n in names)):
                names.add(vestige_rings.RING_NAME)
        elif task_type == "loot_sweep":
            from services.loot_sweep import LootSweepConfig

            index = LootSweepConfig(config or {}).matcher_index()
            names.update(k for k, v in index.items()
                         if (v or {}).get("source") == "drop")
    except Exception as e:
        print(f"[plugin_notifications] screenshot-name extract failed: {e}")
    names.discard("")
    return names


def _active_task_screenshot_names(task_rows, progress_by_task: dict) -> set:
    """Every item name an incomplete task can be credited by — the plugin
    force-screenshots these for proof. Items the team already banked stay in:
    repeatable tasks (``point_collection``, quantity targets) score every copy,
    and a repeat drop without proof can't be verified (2026-11-21, Frontier PvM:
    a team's second Chromium ingot scored with no screenshot). Pure."""
    names: set = set()
    for task_row in task_rows:
        state = (progress_by_task or {}).get(task_row.id) or {}
        if state.get("completed"):
            continue
        try:
            raw_config = task_row.config
            if isinstance(raw_config, dict):
                task_config = raw_config
            elif raw_config:
                task_config = json.loads(raw_config)
            else:
                task_config = {}
            if not isinstance(task_config, dict):
                task_config = {}
        except Exception:
            task_config = {}
        names.update(_task_screenshot_names(task_row.type, task_row.target, task_config))
    return names


def _resolve_item_ids(session, names: set) -> list:
    """Item ids for a set of normalized item names (all variants of a name —
    noted/duplicate ids included, so the dropped id always matches client-side).
    MySQL's case-insensitive collation lets the indexed ``IN`` do the matching."""
    if not names:
        return []
    from db.models import ItemList

    rows = (
        session.query(ItemList.item_id)
        .filter(ItemList.item_name.in_(sorted(names)))
        .all()
    )
    return sorted({int(r[0]) for r in rows})


def _event_window_fields(session, event) -> dict:
    """HUD fields describing a recurring-schedule event's scoring state
    (web82a): ``{scoring_open, window_ends_at, next_window_at, schedule}``.
    Empty dict for continuous events; never raises."""
    if not getattr(event, "schedule_config", None):
        return {}
    try:
        from datetime import datetime as _dt

        from services.event_schedule import (
            current_window, describe, load_windows, next_window,
        )

        now = _dt.now()
        windows = load_windows(session, event.id)
        if not windows:
            return {}
        cur, nxt = current_window(windows, now), next_window(windows, now)
        return {
            "scoring_open": cur is not None,
            "window_ends_at": cur[1].isoformat() if cur else None,
            "next_window_at": nxt[0].isoformat() if nxt else None,
            "schedule": describe(event.schedule_config),
        }
    except Exception:
        return {}


def team_submission_entries(rows, tasks_by_id, item_ids_by_name) -> list:
    """A team's scoring ledger rendered as RecentSubmission dicts. Pure.

    ``rows``: newest-first ledger dicts ``{player_id, player_name,
    source_type, task_id, matched_target, quantity, proof_url,
    date_received}``.
    ``tasks_by_id``: ``{task_id: {"label", "type", "icon_path"}}`` — the task
    a row credited supplies its source line and its fallback icon.
    ``item_ids_by_name``: ``{normalized item name: item_id}``.

    Field names are the plugin's ``RecentSubmission`` model verbatim so the
    existing renderer takes this list unchanged; optional keys are omitted
    rather than sent as null.
    """
    from web_api.task_tiles import _fmt_num

    entries = []
    for row in rows or []:
        task = tasks_by_id.get(row.get("task_id")) or {}
        item_name = row.get("matched_target")
        item_id = item_ids_by_name.get(_norm_name(item_name)) if item_name else None
        # NULL source_type only happens on hand-awarded rows.
        submission_type = str(row.get("source_type") or "manual")
        entry = {
            "player_name": row.get("player_name") or f"Player {row.get('player_id')}",
            "submission_type": submission_type,
            "source_name": task.get("label"),
            "date_received": row.get("date_received"),
            "display_name": item_name or task.get("label"),
        }
        # ``quantity`` is raw GP on a loot_value task and an item/point count
        # everywhere else — only the former is a "value" worth printing.
        quantity = row.get("quantity")
        is_gp = task.get("type") == "loot_value"
        if is_gp and quantity:
            entry["value"] = _fmt_num(quantity)
        icon_path = f"itemdb/{item_id}.png" if item_id else task.get("icon_path")
        if icon_path:
            entry["image_path"] = icon_path
        proof_path = _img_relative(row.get("proof_url"))
        if proof_path:
            entry["submission_image_path"] = proof_path
        else:
            # On the CDN, which the plugin knows from 6.1.59 on.
            key = key_from_url(row.get("proof_url"))
            if key:
                entry["screenshot_path"] = unquote(key[len(IMG_PREFIX) + 1:])
        if item_id:
            detail = {
                "type": "clog_item" if submission_type == "clog" else "item",
                "name": item_name,
                "id": item_id,
            }
            if not is_gp:
                try:
                    detail["quantity"] = max(int(quantity or 1), 1)
                except (TypeError, ValueError):
                    pass
            entry["data"] = [detail]
        entries.append(entry)
    return entries


def _team_recent_submissions(session, event_id, team_id, tasks_by_id) -> list:
    """The team's last :data:`TEAM_SUBMISSIONS_LIMIT` scoring rows for this
    event, RecentSubmission-shaped. Per-team cached; never raises (an empty
    feed beats a failed /event_state)."""
    key = TEAM_SUBMISSIONS_KEY_TEMPLATE.format(team_id=int(team_id))
    try:
        cached = _redis().get(key)
        if cached is not None:
            if isinstance(cached, bytes):
                cached = cached.decode("utf-8")
            return json.loads(cached)
    except Exception:
        pass

    try:
        from sqlalchemy import func

        from db.models import EventCompletion, ItemList, Player

        rows = (
            session.query(
                EventCompletion.player_id, Player.player_name,
                EventCompletion.source_type, EventCompletion.task_id,
                EventCompletion.matched_target, EventCompletion.quantity,
                EventCompletion.proof_url, EventCompletion.created_at,
            )
            .outerjoin(Player, Player.player_id == EventCompletion.player_id)
            .filter(EventCompletion.event_id == int(event_id),
                    EventCompletion.team_id == int(team_id),
                    EventCompletion.status.in_(CREDITED_STATUSES),
                    # Bonus rows (line/blackout awards) carry no player: they
                    # are scoring events, not submissions.
                    EventCompletion.player_id.isnot(None))
            .order_by(EventCompletion.id.desc())
            .limit(TEAM_SUBMISSIONS_LIMIT)
            .all()
        )
        ledger = [{
            "player_id": r[0], "player_name": r[1], "source_type": r[2],
            "task_id": r[3], "matched_target": r[4], "quantity": r[5],
            "proof_url": r[6],
            "date_received": r[7].isoformat() if r[7] else None,
        } for r in rows]

        item_ids: dict = {}
        names = {e["matched_target"] for e in ledger if e["matched_target"]}
        if names:
            for iid, name in (
                session.query(func.min(ItemList.item_id), ItemList.item_name)
                .filter(ItemList.item_name.in_(sorted(names)), ItemList.noted.is_(False))
                .group_by(ItemList.item_name)
                .all()
            ):
                item_ids[_norm_name(name)] = int(iid)

        entries = team_submission_entries(ledger, tasks_by_id, item_ids)
    except Exception as e:
        print(f"[plugin_notifications] team submissions lookup failed: {e}")
        return []

    try:
        _redis().setex(key, TEAM_SUBMISSIONS_CACHE_SECONDS,
                       json.dumps(entries, default=str))
    except Exception:
        pass
    return entries


def tasks_kept_to_admins(event) -> bool:
    """Board/task visibility (web112a): the organisers keep this event's tasks
    to themselves. The plugin speaks for a player, not a user, so it has no
    notion of who is an admin — in-game the task list, the focus pick and the
    board pop-out are withheld from everyone while this is on; managers use
    the site. A board game's landed tile is the exception: a team must know
    the task it is standing on to play at all."""
    return (getattr(event, "tasks_visibility", None) or "public") == "admins"


def compose_event_state(session, player_id) -> dict:
    """The plugin's HUD/Events-tab state: one entry per active event the
    player is rostered in. All composition happens here so the client stays a
    dumb renderer of typed fields."""
    from db.models import Event, EventProgress, EventTask, EventTeam, EventTeamMember

    rows = (
        session.query(EventTeamMember, EventTeam, Event)
        .join(EventTeam, EventTeam.id == EventTeamMember.team_id)
        .join(Event, Event.id == EventTeam.event_id)
        .filter(EventTeamMember.player_id == int(player_id),
                Event.status == "active")
        .order_by(Event.activated_at.desc(), Event.id.desc())
        .all()
    )

    entries = []
    screenshot_names: set = set()
    for _member, team, event in rows:
        teams = (
            session.query(EventTeam)
            .filter(EventTeam.event_id == event.id)
            .order_by(EventTeam.score.desc(), EventTeam.id.asc())
            .all()
        )
        standings = []
        team_rank = None
        for idx, t in enumerate(teams, start=1):
            if t.id == team.id:
                team_rank = idx
            standings.append({
                "team_id": t.id,
                "name": t.name,
                "score": int(t.score or 0),
                "rank": idx,
                "color": t.color,
            })

        task_rows = (
            session.query(EventTask)
            .filter(EventTask.event_id == event.id)
            .order_by(EventTask.id.asc())
            .all()
        )
        progress_rows = (
            session.query(EventProgress)
            .filter(EventProgress.event_id == event.id,
                    EventProgress.team_id == team.id)
            .all()
        )
        progress_by_task = {
            p.task_id: {"progress": int(p.progress or 0),
                        "completed": bool(p.completed)}
            for p in progress_rows
        }
        if event.kind == "conquest":
            # Conquest tile tasks never complete: every multiple of the target
            # is a troop. Show progress toward the NEXT troop, not a running
            # total far past the target.
            targets = {t.id: max(int(t.target_value or 0), 1) for t in task_rows}
            for task_id, state in progress_by_task.items():
                state["progress"] = state["progress"] % targets.get(task_id, 1)
        # Repeatable tasks (utils.task_repeat): the running total keeps going
        # past the target, so show progress toward the NEXT lap, the laps
        # done so far, and count a task with a lap behind it as done.
        from utils import task_repeat

        repeat_laps: dict = {}
        for t in task_rows:
            cap = task_repeat.repeat_cap(t.type, t.config, event_kind=event.kind)
            state = progress_by_task.get(t.id)
            if not task_repeat.is_repeatable(cap) or state is None:
                continue
            lap = task_repeat.lap_threshold(t.type, t.target_value, t.config)
            laps = task_repeat.completion_count(state["progress"], lap, False, cap)
            repeat_laps[t.id] = laps
            state["completions"] = laps
            state["progress"] = int(task_repeat.cycle_progress(
                state["progress"], lap, laps, cap))
        tasks_total = len(task_rows)
        tasks_completed = sum(1 for p in progress_rows
                              if p.completed or repeat_laps.get(p.task_id))
        tiles = _batch_task_tiles(session, task_rows)
        # Counts stay either way — "3 of 25 done" gives nothing away.
        blind = tasks_kept_to_admins(event)

        board_status = None
        focus_row = None
        focus_source = None
        if event.kind == "board_game":
            # Board game: the team's current tile task IS the focus.
            from db.models import EventBoardPosition

            position = (
                session.query(EventBoardPosition)
                .filter(EventBoardPosition.event_id == event.id,
                        EventBoardPosition.team_id == team.id)
                .first()
            )
            if position is not None:
                board_status = position.status
                if position.current_task_id:
                    focus_row = (
                        session.query(EventTask)
                        .filter(EventTask.id == position.current_task_id)
                        .first()
                    )
                    focus_source = "board"
        # A blind event has no server pick for the HUD (that would name a
        # task); the board game's landed tile above is the one focus it keeps.
        if focus_row is None and not blind:
            task_dicts = [
                {"id": t.id, "label": t.label, "type": t.type,
                 "target_value": t.target_value}
                for t in task_rows
            ]
            stamped = _stamped_focus_task_id(player_id, event.id)
            picked, focus_source = pick_focus_task(
                task_dicts, progress_by_task, stamped)
            if picked is not None:
                focus_row = next(
                    (t for t in task_rows if t.id == picked["id"]), None)

        focus_task = None
        if focus_row is not None:
            state = progress_by_task.get(focus_row.id) or {}
            need = 1 if focus_row.type in ("pb_target", "skill_target") \
                else max(int(focus_row.target_value or 0), 1)
            focus_tile = tiles.get(focus_row.id)
            if focus_tile is not None:
                icon_item_id = focus_tile.get("icon_item_id")
                icon_path = focus_tile.get("icon_path")
            else:
                icon_item_id, icon_path = _task_icon(session, focus_row)
            focus_task = {
                "id": focus_row.id,
                "label": focus_row.label,
                "have": int(state.get("progress") or 0),
                "need": need,
                "icon_item_id": icon_item_id,
                "icon_url": _img_url(icon_path),
                "icon_path": icon_path,
                "source": focus_source,
            }

        # Which listed items the team has already banked, per task — drives
        # the struck-through requirement lines in plugin tooltips. One bulk
        # query; bonus rows carry no matched_target so the NULL filter drops
        # them.
        collected_by_task: dict = {}
        try:
            from db.models import EventCompletion

            listed_ids = [t.id for t in task_rows[:TASKS_LIMIT]]
            if listed_ids:
                credited = (
                    session.query(EventCompletion.task_id,
                                  EventCompletion.matched_target)
                    .filter(EventCompletion.task_id.in_(listed_ids),
                            EventCompletion.team_id == team.id,
                            EventCompletion.status.in_(CREDITED_STATUSES),
                            EventCompletion.matched_target.isnot(None))
                    .all()
                )
                for credited_task_id, credited_target in credited:
                    collected_by_task.setdefault(credited_task_id, set()).add(
                        _norm_name(credited_target))
        except Exception as e:
            print(f"[plugin_notifications] credited-item lookup failed: {e}")

        # Items the plugin should force-screenshot for proof. Resolved to ids
        # once, after all events.
        screenshot_names.update(_active_task_screenshot_names(task_rows, progress_by_task))

        # The full task list: powers the plugin's task picker (click a task to
        # track it on the HUD instead of the server's focus pick), tooltips
        # explaining each task's requirements, and per-task progress rows.
        tasks_payload = []
        for task_row in ([] if blind else task_rows[:TASKS_LIMIT]):
            state = progress_by_task.get(task_row.id) or {}
            need = 1 if task_row.type in ("pb_target", "skill_target") \
                else max(int(task_row.target_value or 0), 1)
            try:
                description, requirements = describe_task({
                    "type": task_row.type, "label": task_row.label,
                    "target": task_row.target,
                    "target_value": task_row.target_value,
                    "config": task_row.config,
                })
            except Exception:
                description, requirements = None, []
            try:
                raw_config = task_row.config
                if isinstance(raw_config, dict):
                    task_config = raw_config
                elif raw_config:
                    task_config = json.loads(raw_config)
                else:
                    task_config = {}
                if not isinstance(task_config, dict):
                    task_config = {}
                mark_obtained_requirements(
                    requirements, task_config,
                    collected_by_task.get(task_row.id) or set())
            except Exception:
                pass
            tile = tiles.get(task_row.id) or {}
            for requirement in requirements:
                requirement["label"] = requirement_label(requirement)
            tasks_payload.append({
                "id": task_row.id,
                "label": task_row.label,
                "type": task_row.type,
                "points": int(task_row.points or 0),
                "have": int(state.get("progress") or 0),
                "need": need,
                "completed": bool(state.get("completed")),
                "icon_item_id": tile.get("icon_item_id"),
                "icon_url": _img_url(tile.get("icon_path")),
                "icon_path": tile.get("icon_path"),
                "badge": tile.get("badge"),
                "value": tile.get("value"),
                "description": description,
                "requirements": requirements,
            })
            tasks_payload[-1]["tip"] = task_tip(tasks_payload[-1])

        # Own-team roster for the Events tab (names only; capped, with the
        # real total so the client can render "… and N more").
        members = []
        members_total = 0
        try:
            from db.models import Player

            members_total = (
                session.query(EventTeamMember.player_id)
                .filter(EventTeamMember.team_id == team.id)
                .count()
            )
            member_rows = (
                session.query(EventTeamMember.player_id, Player.player_name)
                .outerjoin(Player, Player.player_id == EventTeamMember.player_id)
                .filter(EventTeamMember.team_id == team.id)
                .order_by(Player.player_name.asc())
                .limit(MEMBERS_LIMIT)
                .all()
            )
            members = [
                {"player_id": pid, "name": name or f"Player {pid}"}
                for pid, name in member_rows
            ]
        except Exception as e:
            print(f"[plugin_notifications] roster lookup failed: {e}")

        # What the team has actually put on the board, newest first — the
        # team-scoped sibling of the player panel's recent submissions. Tasks
        # and tiles are already loaded, so the feed costs one indexed read
        # per team per TEAM_SUBMISSIONS_CACHE_SECONDS.
        # Blind: the feed keeps the items and who got them, but a row credits
        # "a hidden task" rather than naming it (or borrowing its icon).
        team_recent_submissions = _team_recent_submissions(
            session, event.id, team.id,
            {t.id: ({"label": "Hidden task", "type": t.type, "icon_path": None}
                    if blind else
                    {"label": t.label, "type": t.type,
                     "icon_path": (tiles.get(t.id) or {}).get("icon_path")})
             for t in task_rows},
        )

        entries.append({
            "event": {"id": event.id, "name": event.name, "kind": event.kind,
                      "has_bingo": bool(event.has_bingo),
                      "ends_at": event.ends_at.isoformat() if event.ends_at else None,
                      # Recurring schedules (web82a). Absent for continuous
                      # events, so older plugin builds are unaffected; newer
                      # ones show "scoring paused — resumes <time>" instead of
                      # letting a player grind for credit that won't land.
                      **_event_window_fields(session, event)},
            "team": {
                "id": team.id,
                "name": team.name,
                "color": team.color,
                "icon_item_id": team.piece_item_id,
                "icon_url": team.piece_icon_url,
                "icon_path": _img_relative(team.piece_icon_url),
                "score": int(team.score or 0),
                "rank": team_rank,
                "team_count": len(teams),
            },
            "focus_task": focus_task,
            "board_status": board_status,
            "tasks_completed": tasks_completed,
            "tasks_total": tasks_total,
            "tasks": tasks_payload,
            # Additive (web112a): newer plugins can say WHY the list is empty
            # and the board button is gone; older ones just see neither.
            "tasks_hidden": blind,
            "members": members,
            "members_total": members_total,
            "team_recent_submissions": team_recent_submissions,
            "board": {
                "available": bool(event.has_bingo or event.kind == "board_game")
                             and not blind,
                "team_id": team.id,
            },
            "standings": standings,
            # Version-gate for GET /event_roster (web103a). Additive: older
            # plugins ignore it, newer ones refetch the roster only when it
            # changes rather than polling a payload this size. Absent when the
            # event has clan-chat team tags turned off (web152a): every plugin
            # build reads a missing stamp as "no badges" and clears them.
            # Also absent when a badge could not tell anyone apart (bug #255).
            **({"roster_version": _roster_version(session, event.id, teams)}
               if chat_badges_apply(event, len(teams)) else {}),
        })

    screenshot_item_ids: list = []
    try:
        screenshot_item_ids = _resolve_item_ids(session, screenshot_names)
    except Exception as e:
        print(f"[plugin_notifications] screenshot-id resolve failed: {e}")
    return {"events": entries, "screenshot_item_ids": screenshot_item_ids}


# Plugin builds 6.0.3-6.0.8 badged a teammate's clan-chat line by renaming the
# chat MessageNode. RuneLite's setName rebuilds the node's sender identity from
# the text after the last '>', so a badged name (ending in </col>) lost it: the
# game stopped seeing a friend's PMs as a friend's and hid them under Private:
# Friends, and the walk over the chat buffer recoloured names in PMs too. Later
# builds decorate a line as it is drawn and send ``badges=2`` on /event_state.
# Anything that doesn't is served no roster_version, which those builds read as
# "server predates the stamp": they drop every badge within one poll and never
# rename another node.
BADGE_RENDERER_DRAW_TIME = 2


def badge_renderer(raw) -> int:
    """The ``badges`` capability a plugin sent on /event_state, or 0."""
    try:
        return int(raw)
    except (TypeError, ValueError):
        return 0


def withhold_roster_versions(state: dict) -> dict:
    """Strip every entry's roster_version, in place, for a plugin that must not
    badge chat. See :data:`BADGE_RENDERER_DRAW_TIME`."""
    for entry in (state or {}).get("events") or []:
        if isinstance(entry, dict):
            entry.pop("roster_version", None)
    return state


def roster_digest(member_count, latest_join, teams) -> str:
    """Short hash that changes whenever an event's chat badges would look
    different, and not otherwise.

    Three things move a badge: who is on a roster, which team they are on, and
    how a team renders. The member count catches joins and leaves; the newest
    ``joined_at`` catches a same-count swap (one player out, one in, or a move
    between teams, which rewrites the row); the team tuple catches a rename,
    recolor, retag or icon change. Anything else — a score tick, a completion,
    a board redraw — leaves it alone, which is the point: this string is polled
    continuously and every change costs every client in the event a fetch.
    """
    import hashlib

    parts = [str(member_count or 0), str(latest_join or "")]
    parts.extend(
        f"{t.id}:{t.name}:{t.color}:{getattr(t, 'short_tag', None)}:{t.piece_item_id}"
        for t in teams
    )
    return hashlib.sha1("|".join(parts).encode("utf-8")).hexdigest()[:16]


def _roster_version(session, event_id, teams) -> str:
    """:func:`roster_digest` over one event's live roster aggregate."""
    from sqlalchemy import func

    from db.models import EventTeamMember

    try:
        count, latest = (
            session.query(func.count(EventTeamMember.player_id),
                          func.max(EventTeamMember.joined_at))
            .filter(EventTeamMember.event_id == event_id)
            .first()
        ) or (0, None)
    except Exception as e:
        # An empty stamp means "no badges" to the client, which is the right
        # failure: better than a stable-looking hash over an unread roster.
        print(f"[plugin_notifications] roster version aggregate failed: {e}")
        return ""
    return roster_digest(count, latest, teams)


def chat_badges_apply(event, team_count: int) -> bool:
    """See :func:`chat_badges_apply_for`; reads the flags off an Event row."""
    return chat_badges_apply_for(
        getattr(event, "team_chat_tags", True),
        getattr(event, "formation_mode", None),
        team_count,
    )


def chat_badges_apply_for(team_chat_tags, formation_mode, team_count: int) -> bool:
    """Should clan chat be badged with this event's teams at all?

    Badges exist to tell rival teams apart. An event with one team (a
    BOTW/SOTW whole-clan roster, or a single pool) or one team per player
    (free-for-all) has no rivals to show, so every clanmate would wear the
    same badge, red by default — bug #255, where a clan's BOTW "Participants"
    team badged the whole chat. Off-switch (web152a) still applies.
    """
    if team_chat_tags is False or team_chat_tags == 0:
        return False
    if (formation_mode or "") == "solo":
        return False
    return int(team_count or 0) >= 2


def rostered_event_ids(session, player_id) -> list:
    """Live events this player is on a team of, newest first.

    This is the roster gate for /event_roster: an event absent from this list
    is not merely filtered from the response, it is not acknowledged to exist —
    private events are invisible to the plugin's identity model otherwise.
    Events with clan-chat team tags turned off are left out the same way.
    """
    from db.models import Event, EventTeam, EventTeamMember

    rows = (
        session.query(EventTeam.event_id)
        .join(EventTeamMember, EventTeamMember.team_id == EventTeam.id)
        .join(Event, Event.id == EventTeam.event_id)
        .filter(EventTeamMember.player_id == int(player_id),
                Event.status == "active",
                # web152a: an event with clan-chat team tags off serves no
                # roster at all, so nothing can badge from a stale fetch.
                Event.team_chat_tags.isnot(False))
        .order_by(Event.id.desc())
        .all()
    )
    ids = list(dict.fromkeys(eid for (eid,) in rows))
    if not ids:
        return []
    from sqlalchemy import func

    team_counts = dict(
        session.query(EventTeam.event_id, func.count(EventTeam.id))
        .filter(EventTeam.event_id.in_(ids))
        .group_by(EventTeam.event_id)
        .all()
    )
    modes = dict(
        session.query(Event.id, Event.formation_mode).filter(Event.id.in_(ids)).all()
    )
    # team_chat_tags is already filtered by the query above.
    return [eid for eid in ids
            if chat_badges_apply_for(True, modes.get(eid), team_counts.get(eid, 0))]


def compose_event_roster(session, player_id, event_id=None) -> dict:
    """Who is on which team, for every live event this player is rostered in.

    The point of the whole feature is that nobody maintains this list: the
    plugin badges clan chat straight from the event's real roster, so a player
    an admin moved between teams is badged correctly on their next refresh and
    a clanmate who never opens the website is badged at all.

    Roster-gated in both directions — an event the caller is not on a team of
    is not in the response, and ``event_id`` naming such an event returns
    nothing rather than confirming it exists. Hidden players are masked (they
    simply get no badge), matching every other event read surface.

    Names come back already normalized for comparison
    (``normalize_player_display_equivalence``): the client matches a chat
    sender against these keys, and a name that differs only in the underscore
    the plugin submits or the U+00A0 the game renders must not miss.
    """
    from utils.format import normalize_player_display_equivalence

    from db.models import EventTeam, EventTeamMember, Player
    from services.event_teams import assign_short_tags, team_badge

    visible = rostered_event_ids(session, player_id)
    if event_id is not None:
        event_id = int(event_id)
        visible = [e for e in visible if e == event_id]

    entries = []
    for eid in visible:
        all_teams = (
            session.query(EventTeam)
            .filter(EventTeam.event_id == eid)
            .order_by(EventTeam.id.asc())
            .all()
        )
        truncated = len(all_teams) > ROSTER_TEAMS_LIMIT
        teams = all_teams[:ROSTER_TEAMS_LIMIT]
        # Tags are assigned over ALL teams so a team past the cap can never
        # take a tag that a visible one is already using.
        tags = assign_short_tags(all_teams)
        team_payload = []
        for index, team in enumerate(teams):
            team_payload.append({
                "id": team.id,
                "name": team.name,
                "short_tag": tags.get(team.id),
                "icon_path": _img_relative(team.piece_icon_url),
                **team_badge(team, index),
            })

        # auto_clan (whole-clan) teams carry no roster rows in principle, but
        # services.event_lifecycle.sync_auto_clan_rosters materializes them
        # every sweep tick precisely so read surfaces like this one work. Read
        # the rows like everyone else; never re-expand the clan here.
        team_ids = [t.id for t in teams]
        members: dict = {}
        members_total = 0
        if team_ids:
            member_rows = (
                session.query(EventTeamMember.team_id, Player.player_name)
                .join(Player, Player.player_id == EventTeamMember.player_id)
                .filter(EventTeamMember.team_id.in_(team_ids),
                        (Player.hidden.is_(False)) | (Player.hidden.is_(None)))
                .order_by(EventTeamMember.joined_at.asc(),
                          EventTeamMember.player_id.asc())
                .limit(ROSTER_NAMES_LIMIT + 1)
                .all()
            )
            if len(member_rows) > ROSTER_NAMES_LIMIT:
                truncated = True
                member_rows = member_rows[:ROSTER_NAMES_LIMIT]
            for team_id, player_name in member_rows:
                key = normalize_player_display_equivalence(player_name)
                if not key:
                    continue
                members.setdefault(str(team_id), []).append(key)
                members_total += 1

        entries.append({
            "event_id": eid,
            # Hashed over the untruncated team list so this always equals the
            # stamp /event_state hands the same client — a mismatch would make
            # it refetch on every poll.
            "roster_version": _roster_version(session, eid, all_teams),
            "teams": team_payload,
            "members": members,
            "members_total": members_total,
            "truncated": truncated,
        })
    return {"events": entries}


def player_has_active_event(session, player_id) -> bool:
    """True when the player is on a team roster of a live event — the plugin's
    signal to start polling GET /notifications (analogue of track_xp_events)."""
    from sqlalchemy import text

    row = session.execute(
        text(
            "SELECT 1 FROM web_event_team_members m "
            "JOIN web_event_teams t ON t.id = m.team_id "
            "JOIN web_events e ON e.id = t.event_id "
            "WHERE m.player_id = :player_id AND e.status = 'active' LIMIT 1"
        ),
        {"player_id": int(player_id)},
    ).first()
    return row is not None


def _team_player_ids(session, team_id) -> list:
    from db.models.events import EventTeamMember

    rows = (
        session.query(EventTeamMember.player_id)
        .filter(EventTeamMember.team_id == int(team_id))
        .all()
    )
    return [r[0] for r in rows if r[0] is not None]


def _event_player_teams(session, event_id) -> dict:
    """{player_id: team_id} for everyone rostered in an event."""
    from db.models.events import EventTeam, EventTeamMember

    rows = (
        session.query(EventTeamMember.player_id, EventTeamMember.team_id)
        .join(EventTeam, EventTeam.id == EventTeamMember.team_id)
        .filter(EventTeam.event_id == int(event_id))
        .all()
    )
    return {r[0]: r[1] for r in rows if r[0] is not None}


# --------------------------------------------------------------------------- #
# Server-composed display (services/plugin_display.py)
# --------------------------------------------------------------------------- #
# The task part of a team's context (labels, points, icons, and each task's
# repeat rule) is the same for every team and costs a full task read plus a
# tile resolve, so it is cached per event for a few minutes in the worker.
# Scores, ranks and progress are read fresh on every fan-out: they are exactly
# what changes. A task added or edited mid-event shows up within the TTL.
_TASK_CTX_CACHE: dict = {}
TASK_CTX_TTL_SECONDS = 300


def _event_task_context(session, event) -> dict:
    """{"tasks": {id: card facts}, "laps": {id: lap size, repeatable tasks
    only}, "total": n}, cached per event."""
    now = time.time()
    hit = _TASK_CTX_CACHE.get(event.id)
    if hit and now - hit[0] < TASK_CTX_TTL_SECONDS:
        return hit[1]
    from db.models import EventTask
    from utils import task_repeat

    task_rows = (session.query(EventTask)
                 .filter(EventTask.event_id == event.id)
                 .order_by(EventTask.id.asc())
                 .all())
    laps = {}
    for t in task_rows:
        cap = task_repeat.repeat_cap(t.type, t.config, event_kind=event.kind)
        if task_repeat.is_repeatable(cap):
            laps[t.id] = (task_repeat.lap_threshold(t.type, t.target_value, t.config), cap)
    if tasks_kept_to_admins(event):
        # Members can't see these tasks in game; a card must not name their
        # worth or picture either.
        tasks = {}
    else:
        tiles = _batch_task_tiles(session, task_rows)
        tasks = {
            t.id: {
                "label": t.label,
                "points": int(t.points or 0),
                "icon_item_id": (tiles.get(t.id) or {}).get("icon_item_id"),
                "icon_path": (tiles.get(t.id) or {}).get("icon_path"),
            }
            for t in task_rows
        }
    facts = {"tasks": tasks, "laps": laps, "total": len(task_rows)}
    _TASK_CTX_CACHE[event.id] = (now, facts)
    return facts


def _tasks_completed(laps, progress_rows) -> int:
    """Tasks a team has done, counting a repeatable task with a lap behind it
    as done: the same count compose_event_state shows on the HUD."""
    from utils import task_repeat

    done = 0
    for p in progress_rows:
        if p.completed:
            done += 1
        elif p.task_id in laps:
            lap, cap = laps[p.task_id]
            if task_repeat.completion_count(int(p.progress or 0), lap, False, cap):
                done += 1
    return done


def team_contexts(session, event_id, team_ids) -> dict:
    """{team_id: ctx} for plugin_display.compose: each team's own standing,
    the event's task facts and when it ends. Best-effort: {} on any error,
    which composes context-free cards rather than none."""
    try:
        from datetime import datetime

        from db.models import Event, EventProgress, EventTeam
        from services.plugin_display import time_left

        event = session.query(Event).filter(Event.id == int(event_id)).first()
        if event is None:
            return {}
        teams = (session.query(EventTeam.id, EventTeam.name, EventTeam.score,
                               EventTeam.piece_item_id, EventTeam.piece_icon_url)
                 .filter(EventTeam.event_id == event.id)
                 .order_by(EventTeam.score.desc(), EventTeam.id.asc())
                 .all())
        wanted = {int(t) for t in team_ids if t is not None}
        progress = {}
        if wanted:
            for p in (session.query(EventProgress.team_id, EventProgress.task_id,
                                    EventProgress.completed, EventProgress.progress)
                      .filter(EventProgress.event_id == event.id,
                              EventProgress.team_id.in_(wanted))
                      .all()):
                progress.setdefault(p.team_id, []).append(p)
        facts = _event_task_context(session, event)
        ends_at = event.ends_at.isoformat() if event.ends_at else None
        left = time_left(event.ends_at, datetime.utcnow()) if event.ends_at else None
        out = {}
        for rank, team in enumerate(teams, start=1):
            if team.id not in wanted:
                continue
            out[team.id] = {
                "own": {
                    "id": team.id,
                    "name": team.name,
                    "score": int(team.score or 0),
                    "rank": rank,
                    "team_count": len(teams),
                    "icon_item_id": team.piece_item_id,
                    "icon_path": _img_relative(team.piece_icon_url),
                },
                "tasks_total": facts["total"],
                "tasks_completed": _tasks_completed(facts["laps"], progress.get(team.id, [])),
                "has_bingo": bool(event.has_bingo),
                "tasks": facts["tasks"],
                "ends_at": ends_at,
                "time_left": left,
            }
        return out
    except Exception as e:
        print(f"[plugin_notifications] team context failed for event {event_id}: {e}")
        return {}


def _event_player_ids(session, event_id) -> list:
    from db.models.events import EventTeam, EventTeamMember

    rows = (
        session.query(EventTeamMember.player_id)
        .join(EventTeam, EventTeam.id == EventTeamMember.team_id)
        .filter(EventTeam.event_id == int(event_id))
        .all()
    )
    return [r[0] for r in rows if r[0] is not None]


def _players_with_type_disabled(session, notification_type: str, player_ids) -> set:
    """Subset of player_ids whose stored website prefs disable this type.
    Missing rows / missing keys mean enabled (defaults are all-on)."""
    if notification_type not in PLAYER_PREF_TYPES or not player_ids:
        return set()
    # Fail-open: a prefs lookup failure (e.g. table not migrated yet) must
    # not kill delivery — defaults are all-on anyway.
    try:
        from db.models import PlayerNotificationPrefs

        rows = (
            session.query(PlayerNotificationPrefs)
            .filter(PlayerNotificationPrefs.player_id.in_(list(player_ids)))
            .all()
        )
    except Exception as e:
        print(f"[plugin_notifications] prefs lookup failed (delivering with defaults): {e}")
        return set()

    disabled = set()
    for row in rows:
        try:
            prefs = json.loads(row.prefs or "{}")
        except Exception:
            continue
        if prefs.get(notification_type) is False:
            disabled.add(row.player_id)
    return disabled


def player_pref_enabled(session, player_id, pref_type: str) -> bool:
    """Whether one player's stored website prefs leave ``pref_type`` on.
    Same semantics as delivery-time filtering: only an explicit ``false``
    disables, and a lookup failure fails open."""
    return player_id not in _players_with_type_disabled(session, pref_type, [player_id])


def fan_out_event_notification(session, notification_type: str, event: dict,
                               data: dict, only_player_ids=None) -> int:
    """Deliver one event notification to every in-game recipient.

    ``only_player_ids`` narrows the audience to those players (still only
    the ones on the resolved team/event): a competition bonus in an
    individual race is the earner's news, not the whole clan's (bug #266).

    The ``notification_queue`` row this mirrors carries only the *acting*
    player; the in-game audience is the whole team (or all event
    participants), resolved here at delivery time. Returns the number of
    inboxes pushed. Never raises — callers sit on the event-apply path.

    ``session`` is accepted for signature symmetry with the engine helpers but
    the reads run on a dedicated short-lived session: this is called
    mid-transaction on the event-apply session, and a failed read there
    (missing table, transient DB error) would poison the caller's transaction
    with a pending rollback. Rosters/prefs are written outside the apply
    transaction, so a fresh session always sees them.
    """
    try:
        audience = AUDIENCE_FOR_TYPE.get(notification_type)
        if audience is None:
            return 0
        event_id = event.get("id") if isinstance(event, dict) else None
        if audience == AUDIENCE_TEAM:
            team_id = (data or {}).get("team_id")
            if team_id is None:
                return 0
        elif event_id is None:
            return 0

        from db.models.base import Session

        read_session = Session()
        try:
            if audience == AUDIENCE_TEAM:
                player_ids = _team_player_ids(read_session, team_id)
                team_of = {pid: team_id for pid in player_ids}
            else:
                team_of = _event_player_teams(read_session, event_id)
                player_ids = list(team_of)
            if only_player_ids is not None:
                wanted = {int(p) for p in only_player_ids if p is not None}
                player_ids = [pid for pid in player_ids if pid in wanted]
            if not player_ids:
                return 0
            disabled = _players_with_type_disabled(
                read_session, notification_type, player_ids)
            # Uniform enrichment: every envelope that names a team carries its
            # name, so client renderers never need a lookup (lead changes and
            # completions only carry team_id upstream).
            if (data or {}).get("team_id") is not None and not (data or {}).get("team_name"):
                from db.models.events import EventTeam

                team_row = (read_session.query(EventTeam.name)
                            .filter(EventTeam.id == int(data["team_id"]))
                            .first())
                if team_row:
                    data = dict(data)
                    data["team_name"] = team_row[0]
            contexts = (team_contexts(read_session, event_id, set(team_of.values()))
                        if event_id is not None else {})
        finally:
            try:
                read_session.rollback()
            except Exception:
                pass
            read_session.close()

        envelope = build_envelope(notification_type, data, event=event)
        # One display per team: the cards speak from the reader's side ("Your
        # team: 2nd of 5"), and everyone on a team reads the same thing.
        by_team = {}
        try:
            from services.plugin_display import compose

            for tid in set(team_of.values()):
                display = compose(notification_type, event, data, contexts.get(tid))
                by_team[tid] = dict(envelope, display=display) if display else envelope
        except Exception as e:
            print(f"[plugin_notifications] display compose failed for {notification_type}: {e}")
        delivered = 0
        for pid in player_ids:
            if pid in disabled:
                continue
            if push_to_inbox(pid, by_team.get(team_of.get(pid), envelope)):
                delivered += 1
        return delivered
    except Exception as e:
        print(f"[plugin_notifications] fan-out failed for {notification_type}: {e}")
        return 0


# --------------------------------------------------------------------------- #
# Task tooltips for the plugin's Events tab
# --------------------------------------------------------------------------- #
# Plugin 6.1.15 draws these lines instead of assembling the tooltip itself.
# Plain text in a closed set of styles: "title" (bold), "note" (italic),
# "done" (struck through, a banked requirement); "" is a blank line.
def _commas(n: int) -> str:
    return f"{int(n):,}"


def _trim(value: float, decimals: int) -> str:
    return f"{value:.{decimals}f}".rstrip("0").rstrip(".")


def _abbrev(n: int) -> str:
    """The plugin's ValueFormat.abbrev: 10M, 1.25M, 813.6K, 500."""
    a = abs(n)
    if a >= 1_000_000_000:
        return _trim(n / 1_000_000_000, 2) + "B"
    if a >= 1_000_000:
        return _trim(n / 1_000_000, 2) + "M"
    if a >= 10_000:
        return _trim(n / 1_000, 1) + "K"
    return _commas(n)


def _progress(have: int, need: int) -> str:
    if need >= 100_000 or have >= 100_000:
        return f"{_abbrev(have)} / {_abbrev(need)}"
    return f"{_commas(have)} / {_commas(need)}"


def requirement_label(req: dict) -> str:
    """"Dragon claws ×2 (5 pts)": one requirement as the plugin shows it."""
    text = str(req.get("name") or "")
    if (req.get("quantity") or 0) > 1:
        text += f" ×{req['quantity']}"
    if req.get("points") is not None:
        text += f" ({req['points']} pts)"
    return text


def task_tip(task: dict) -> list:
    """The lines of a task's tooltip: what it is, what it needs, how far along."""
    lines = [{"text": str(task.get("label") or ""), "style": "title"}]
    if task.get("badge"):
        badge = str(task["badge"]) + (f" · {task['value']}" if task.get("value") else "")
        lines.append({"text": f"[{badge}]", "style": "note"})
    if task.get("description"):
        lines.append({"text": str(task["description"]), "style": None})
    if task.get("requirements"):
        lines.append({"text": "", "style": None})
        for req in task["requirements"]:
            done = req.get("obtained") is True
            lines.append({"text": "- " + req.get("label", requirement_label(req)) + (" (done)" if done else ""),
                          "style": "done" if done else None})
    have, need = int(task.get("have") or 0), int(task.get("need") or 1)
    if not task.get("completed") and (need > 1 or have > 0):
        lines += [{"text": "", "style": None}, {"text": "Progress: " + _progress(have, need), "style": None}]
    if task.get("completed"):
        lines += [{"text": "", "style": None}, {"text": "Completed", "style": None}]
    if int(task.get("points") or 0) > 0:
        lines.append({"text": f"Worth {int(task['points'])} points", "style": None})
    return lines
