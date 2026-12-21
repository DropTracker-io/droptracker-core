"""Which group channel a notification type posts to, and whether one is set.

Lightweight on purpose (only the ORM): the intake path, the sender and the
website API's "send a test notification" all read the same map.
"""
from __future__ import annotations

from db.models import GroupConfiguration

# Group-channel notification types -> the GroupConfiguration channel key(s)
# the notification service resolves at send time. The first key is the
# per-type channel; any later key is its fallback, mirroring the exact
# resolution order in services/notification_service.py (send_X_with_session).
# Types NOT listed here (dm_* DMs, new_npc/new_item/name_change/new_player
# system notifications, events, upgrades, ...) are never gated on this.
GROUP_CHANNEL_NOTIFICATION_KEYS = {
    "drop": ("channel_id_to_post_loot",),
    # The three level-family senders all fall back to the loot channel at send
    # time (send_level_up / send_xp_milestone in notification_service.py), so
    # the enqueue gate must too — for a while "level_up" listed only the levels
    # channel here, and groups with just a drops channel had their level-ups
    # silently dropped at enqueue.
    "level_up": ("channel_id_to_post_levels", "channel_id_to_post_loot"),
    "xp_milestone": ("channel_id_to_post_levels", "channel_id_to_post_loot"),
    "total_level_milestone": ("channel_id_to_post_levels", "channel_id_to_post_loot"),
    "quest": ("channel_id_to_post_quests", "channel_id_to_post_loot"),
    "death": ("channel_id_to_post_deaths", "channel_id_to_post_loot"),
    "diary": ("channel_id_to_post_diaries", "channel_id_to_post_loot"),
    "slayer": ("channel_id_to_post_slayer", "channel_id_to_post_loot"),
    "pb": ("channel_id_to_post_pb", "channel_id_to_post_loot"),
    "ca": ("channel_id_to_post_ca", "channel_id_to_post_loot"),
    "clog": ("channel_id_to_post_clog", "channel_id_to_post_loot"),
    "pet": ("channel_id_to_post_pets",),
    "kc_milestone": ("channel_id_to_post_kc", "channel_id_to_post_loot"),
    "rank_milestone": ("channel_id_to_post_ranks", "channel_id_to_post_loot"),
    # PvP has no fallback on purpose: a group that never set a PvP channel
    # should not start getting PK posts in its drops channel.
    "pvp_kill": ("channel_id_to_post_pvp",),
    "pvp_death": ("channel_id_to_post_pvp",),
}


def group_has_notification_channel(db_session, group_id, notification_type) -> bool:
    """Whether a group has a Discord channel this notification could be sent to.

    Mirrors the send-time channel resolution in
    services/notification_service.py so we stop enqueueing group-channel
    notifications that can only ever fail with "No channel configured".
    A value is considered configured when it is non-empty and not the
    legacy "0" unset sentinel. Unknown notification types (DMs, system
    notifications) always return True; lookup errors also return True so a
    transient DB issue never drops a notification.
    """
    keys = GROUP_CHANNEL_NOTIFICATION_KEYS.get(notification_type)
    if keys is None or not group_id:
        return True
    try:
        rows = (
            db_session.query(GroupConfiguration.config_key, GroupConfiguration.config_value)
            .filter(
                GroupConfiguration.group_id == group_id,
                GroupConfiguration.config_key.in_(keys),
            )
            .all()
        )
        values = {row[0]: row[1] for row in rows}
    except Exception:
        return True
    return any(str(values.get(key) or "").strip() not in ("", "0") for key in keys)
