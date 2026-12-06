"""Per-group manual-submission policy (suggestion #45).

Groups configure ``manual_submission_policy`` (registry-validated select):

- ``allow`` (default)   — manual submissions count immediately (legacy).
- ``confirm``           — an unauthorized member's manual drop is held
                          ``pending`` a group admin's review; it counts for the
                          group only once approved. Authorized members bypass.
- ``authorized_only``   — only the group's admins / authorized users' manual
                          submissions count; everyone else's are permanently
                          excluded from this group's boards & notifications.
- ``block``             — no manual submission ever counts for this group.

A policy only ever affects the configuring group: the drop row is always
written, always counts globally and for the player's other groups. Withheld
drops are made durable as ``drop_group_moderation`` rows so board rebuilds
(reconcile scripts, force-update) and the lootboard generator can re-apply
them — write-time Redis filtering alone would leak them back in on the next
rebuild. ``pending`` rows can later be ``approved`` (retro-applied, see
``services/drop_moderation.py``) or ``rejected``; ``excluded`` rows are
permanent.

``resolve_manual_moderation`` is pure (unit-tested in isolation); the session-
bound gatherers live alongside it.
"""
from __future__ import annotations

import json

from utils.i18n import msg, tr

MANUAL_POLICY_KEY = "manual_submission_policy"

# Policy values (mirror the registry select). 'allow' is the implicit default.
MANUAL_POLICIES = ("allow", "confirm", "authorized_only", "block")

# Group ids the policy never applies to (1 = template group, 2 = global).
_SYSTEM_GROUP_MAX = 2

# Raid loot submitted by hand has to say who was in the raid. The plugin reads
# the party from the game; a manual drop carries nothing, so leaving the split
# blank used to credit a team raid's loot as solo (Frontier PvM, 2026-11-01:
# a 4-man Fractured Archive Horn of Bran scored as a solo drop).
RAID_PARTY_REQUIRED = msg(
    "This is raid loot, so tell us who was in the raid: list the players you "
    "split it with, or confirm you did the raid solo."
)
RAID_SOLO_CONFLICT = msg(
    "You said you did this raid solo but also listed a split. Choose one."
)


# Slug prefixes that name a raid: the four chests plus the abbreviations a
# person types into a free-text box. Matched as a prefix so any mode or loose
# spelling ("tombs of amascut expert", "CoX CM") counts too; the pipeline can
# still resolve those to the raid's row (variant slugs, then a wiki lookup).
_RAID_SLUG_PREFIXES = (
    "theatre-of-blood", "tombs-of-amascut", "chambers-of-xeric", "fractured-archive",
    "tob", "toa", "cox", "tfa",
)


def is_raid_source(npc_name) -> bool:
    """Whether a drop source is a raid reward chest (any mode or spelling)."""
    from utils.npc_names import npc_match_key

    key = npc_match_key(npc_name) if npc_name else None
    if not key:
        return False
    if key.startswith("the-"):
        key = key[len("the-"):]
    return any(key == p or key.startswith(p + "-") for p in _RAID_SLUG_PREFIXES)


def raid_party_problem(npc_name, *, players_included=None, split_size=None,
                       raid_solo=False, loc: str = "en"):
    """Why a manual drop's raid party is unusable, or None when it's fine.

    Non-raid sources are never affected. For a raid, the submitter must either
    name a split (players or a size of 2+) or state the raid was solo, and not
    both. Pure; shared by the intake endpoint, the website and Discord.
    """
    if not is_raid_source(npc_name):
        return None
    try:
        sized = int(split_size or 0) >= 2
    except (TypeError, ValueError):
        sized = False
    has_split = bool(players_included) or sized
    if raid_solo and has_split:
        return tr(RAID_SOLO_CONFLICT, loc)
    if raid_solo or has_split:
        return None
    return tr(RAID_PARTY_REQUIRED, loc)


# A DT2 vestige drops only after two Gold ring rolls at its boss, and events
# count those rings AS the vestige. Players filed the rings by hand as the
# vestige itself to get event credit, which put the vestige's full price on
# their loot (bug #262, Frontier PvM 2026-11-22: seven stand-ins, ~517M). A
# ring is submitted as a ring; a hand-submitted vestige has to say it is one.
VESTIGE_NOT_RING = msg(
    "A DT2 vestige only drops after two Gold ring rolls at its boss. If you "
    "got a Gold ring, submit the Gold ring instead: events count it as the "
    "vestige, and your loot gets the ring's real value. If this really was "
    "the vestige itself, confirm that to submit it."
)


def vestige_confirm_problem(item_name, confirmed=False, loc: str = "en"):
    """Why a manual vestige drop can't be taken yet, or None.

    Only the four DT2 vestiges are affected, and only until the submitter
    confirms the item really was the vestige (not a Gold ring roll). Pure;
    shared by the intake endpoint, the website and Discord."""
    from utils.vestige_rings import is_vestige

    if confirmed or not is_vestige(item_name):
        return None
    return tr(VESTIGE_NOT_RING, loc)


def is_truthy_flag(value) -> bool:
    """A form/JSON boolean: true, "true", "1", "yes", "on"."""
    if value is True:
        return True
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


def resolve_manual_moderation(policies: dict, authorized_group_ids: set) -> dict:
    """Group id -> withhold status for a MANUAL submission (pure; no I/O).

    Returns ``{group_id: 'excluded' | 'pending'}`` for every group the
    submission must be withheld from. Groups that count normally are absent.

    - ``block``                       -> 'excluded' (permanent)
    - ``authorized_only`` + unauth    -> 'excluded' (permanent)
    - ``confirm`` + unauth            -> 'pending'  (reviewable)
    - authorized submitter            -> absent (bypasses confirm/auth_only)
    - ``allow`` / missing / unknown   -> absent (a bad config value must never
                                         silently withhold data)
    """
    out = {}
    for group_id, policy in policies.items():
        if group_id <= _SYSTEM_GROUP_MAX:
            continue
        authorized = group_id in authorized_group_ids
        if policy == "block":
            out[group_id] = "excluded"
        elif policy == "authorized_only" and not authorized:
            out[group_id] = "excluded"
        elif policy == "confirm" and not authorized:
            out[group_id] = "pending"
    return out


def _authorized_group_ids(session, user_id, group_ids) -> set:
    """Groups (of ``group_ids``) where ``user_id`` is an admin or authorized
    user: a ``group_admins`` grant, or the user's Discord id in the group's
    ``authed_users`` config (JSON list; spills into long_value — read both)."""
    if not user_id or not group_ids:
        return set()
    from db.models import GroupAdmin, GroupConfiguration, User

    out = {
        gid for (gid,) in
        session.query(GroupAdmin.group_id)
        .filter(GroupAdmin.user_id == user_id, GroupAdmin.group_id.in_(group_ids))
        .all()
    }
    discord_id = (
        session.query(User.discord_id).filter(User.user_id == user_id).scalar()
    )
    if discord_id:
        rows = (
            session.query(GroupConfiguration)
            .filter(
                GroupConfiguration.group_id.in_(group_ids),
                GroupConfiguration.config_key == "authed_users",
            )
            .all()
        )
        for row in rows:
            raw = row.config_value or getattr(row, "long_value", None)
            if not raw:
                continue
            try:
                authed = json.loads(raw)
            except (ValueError, TypeError):
                continue
            if isinstance(authed, list) and str(discord_id) in {str(a) for a in authed}:
                out.add(row.group_id)
    return out


def manual_moderation_for_player(session, player, group_ids,
                                 trusted_group_ids=()) -> dict:
    """Which of ``group_ids`` this player's MANUAL submission must be withheld
    from, as ``{group_id: (status, policy)}`` (status ∈ excluded|pending;
    policy feeds the moderation row's ``reason``). Empty dict = nothing held.

    The submitter is the player's owning user — the web API only lets a user
    manual-submit for players they own (web_api/routes/submissions.py), so no
    separate submitter identity travels with the payload.

    ``trusted_group_ids`` are groups whose own staff already reviewed the
    submission (a pre-approved submission-API key, suggestion #198): they
    count it as an authorized member's. Every other group still applies its
    own policy.
    """
    real_gids = [g for g in group_ids if g > _SYSTEM_GROUP_MAX]
    if not real_gids:
        return {}
    from utils import group_config as gc

    values = gc.get_bulk(session, real_gids, [MANUAL_POLICY_KEY])
    policies = {gid: values.get((gid, MANUAL_POLICY_KEY)) for gid in real_gids}
    if not any(p in ("block", "authorized_only", "confirm") for p in policies.values()):
        return {}
    authorized = _authorized_group_ids(
        session, getattr(player, "user_id", None), real_gids
    )
    authorized |= {int(g) for g in (trusted_group_ids or ())}
    statuses = resolve_manual_moderation(policies, authorized)
    return {gid: (status, policies.get(gid)) for gid, status in statuses.items()}


def record_moderation(session, drop_id, moderation: dict) -> None:
    """Durably record withheld (drop, group) rows (one per group)."""
    if not moderation or not drop_id:
        return
    from db.models import DropGroupModeration

    for gid in sorted(moderation):
        status, policy = moderation[gid]
        session.add(DropGroupModeration(
            drop_id=drop_id,
            group_id=gid,
            status=status,
            reason=f"policy:{policy}" if policy else "policy",
        ))


def manual_notification_suppressed_groups(session, player, group_ids,
                                          trusted_group_ids=()) -> set:
    """Groups whose Discord notification must be suppressed for a MANUAL
    non-drop submission (clog / pb / ca / pet) under a restrictive policy.

    These types have no group leaderboard to withhold from and their DB record
    is player-global, so the policy's only group-scoped effect is the
    notification — and there is nothing to retro-credit, so ``confirm`` here
    simply suppresses too (no review queue for non-drop types; only drops get
    the pending/approve flow). Reuses the exact drop resolution, so the
    authorized-member bypass and system-group carve-outs apply identically.
    """
    return set(manual_moderation_for_player(session, player, group_ids,
                                            trusted_group_ids=trusted_group_ids))


def manual_notification_split(session, player, group_ids,
                              trusted_group_ids=()) -> tuple:
    """``(excluded, held)`` group-id sets for a MANUAL non-drop submission
    (clog / pb / ca / pet).

    ``excluded`` (block / authorized_only) never announce it and award no
    points, as before. ``held`` (confirm) used to be silently suppressed too,
    with nothing for staff to approve — a pet received on mobile simply never
    posted (2026-11-22). Held groups now get the notification written as
    ``held`` plus a review card; approving releases it
    (services/manual_hold_review). Like a held drop, a held entry earns no
    group points."""
    moderation = manual_moderation_for_player(session, player, group_ids,
                                              trusted_group_ids=trusted_group_ids)
    held = {gid for gid, (status, _p) in moderation.items() if status == "pending"}
    excluded = set(moderation) - held
    return excluded, held


REVIEW_CHANNEL_KEY = "channel_id_to_post_manual_review"


def hold_review_buttons(group_id, notification_id) -> list:
    """Approve / Reject for a held non-drop notification
    (``dtrv:n:<action>:<group>:<notification_id>``) plus the website queue."""
    queue = {"label": "Open the review queue",
             "url": f"https://www.droptracker.io/groups/{int(group_id)}/submissions"}
    return [
        {"label": "Approve", "custom_id": f"dtrv:n:a:{int(group_id)}:{int(notification_id)}",
         "style": "success"},
        {"label": "Reject", "custom_id": f"dtrv:n:r:{int(group_id)}:{int(notification_id)}",
         "style": "danger"},
        queue,
    ]


_HOLD_NOUNS = {"clog": "a collection log slot", "pb": "a personal best",
               "ca": "a combat achievement", "pet": "a pet"}


def hold_summary(notification_type: str, data: dict) -> str:
    """One line naming what a held non-drop notification is about."""
    data = data or {}
    noun = _HOLD_NOUNS.get(notification_type, "a submission")
    if notification_type == "pet":
        what = data.get("pet_name")
    elif notification_type == "ca":
        what = data.get("task_name") or data.get("task")
    elif notification_type == "pb":
        boss, t = data.get("npc_name") or data.get("boss_name"), data.get("time_formatted") or data.get("kill_time")
        what = f"{boss} ({t})" if boss and t else boss
    else:
        what = data.get("item_name")
    return f"{noun}: **{what}**" if what else noun


def notify_pending_hold_review(session, group_id, notification_id, notification_type,
                               data: dict, flush: bool = True) -> bool:
    """Post the review card for a held non-drop notification to the group's
    manual-review channel (via ``discord_outbox``). Groups without one review
    on the website only. Best-effort; the caller owns the commit."""
    if not group_id or not notification_id:
        return False
    from utils import group_config as gc
    from services.discord_outbox import enqueue

    channel_id = gc.get(session, int(group_id), REVIEW_CHANNEL_KEY)
    if not channel_id:
        return False
    player_name = (data or {}).get("player_name") or "A player"
    content = (
        f"\U0001F50D **Manual submission awaiting review** — `{player_name}` "
        f"submitted {hold_summary(notification_type, data)}. "
        f"Approve to post it, or reject it, below or on the website."
    )
    enqueue(session, channel_id=str(channel_id), content=content,
            kind="message", ref_type="manual_hold_review",
            ref_id=int(notification_id), commit=False,
            components=hold_review_buttons(group_id, notification_id))
    if flush:
        session.flush()
    return True


def review_buttons(group_id, drop_id) -> list:
    """Outbox button specs for a review ping: Approve / Reject (answered by
    services/review_buttons_discord.py — ``dtrv:m:<action>:<group>:<drop>``)
    and the website queue. Without a drop id only the link is offered."""
    queue = {"label": "Open the review queue",
             "url": f"https://www.droptracker.io/groups/{int(group_id)}/submissions"}
    if drop_id is None:
        return [queue]
    return [
        {"label": "Approve", "custom_id": f"dtrv:m:a:{int(group_id)}:{int(drop_id)}",
         "style": "success"},
        {"label": "Reject", "custom_id": f"dtrv:m:r:{int(group_id)}:{int(drop_id)}",
         "style": "danger"},
        queue,
    ]


async def notify_pending_review(session, drop, player, item_name, npc_name, drop_value,
                                pending_group_ids, use_external_session: bool = False) -> None:
    """Ping each pending group's configured review channel about a manual drop
    now awaiting approval. Enqueues to ``discord_outbox`` (the core bot drains
    it); groups without ``channel_id_to_post_manual_review`` set are review-on-
    the-website only. Best-effort — never raises into the submission path."""
    pending_group_ids = [g for g in (pending_group_ids or []) if g]
    if not pending_group_ids:
        return
    from utils import group_config as gc
    from utils.format import format_number
    from services.discord_outbox import enqueue

    channels = gc.get_bulk(session, pending_group_ids, [REVIEW_CHANNEL_KEY])
    player_name = getattr(player, "player_name", "A player")
    enqueued = False
    for gid in pending_group_ids:
        channel_id = channels.get((gid, REVIEW_CHANNEL_KEY))
        if not channel_id:
            continue
        drop_id = getattr(drop, "drop_id", None)
        content = (
            f"\U0001F50D **Manual submission awaiting review** — "
            f"`{player_name}` submitted **{item_name}** from **{npc_name}** "
            f"(~{format_number(int(drop_value))} gp). "
            f"Approve or reject it below, or on the website."
        )
        enqueue(
            session, channel_id=str(channel_id), content=content,
            kind="message", ref_type="manual_review",
            ref_id=drop_id, commit=False,
            components=review_buttons(gid, drop_id),
        )
        enqueued = True
    if enqueued:
        if use_external_session:
            session.flush()
        else:
            session.commit()
