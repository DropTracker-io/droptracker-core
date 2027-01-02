"""Safe deaths — the group setting that decides whether they are announced.

Dying in Castle Wars, a Gauntlet run, a raid wipe or your own POH costs
nothing, and a clan feed full of them buries the deaths people actually want to
see. Dink solves this client-side with ``deathIgnoreSafe`` (default on, per
user); this is the group-side equivalent, so a clan gets one answer for all its
members instead of depending on what each of them ticked.

Like ``db.notification_blacklist``, this is **one rule read by two gates** —
``data/submissions/common.create_notification`` when a death is queued, and
``services/notification_service`` when it is sent — so a leader flipping the
setting also affects deaths already sitting in the queue, and the two gates
cannot drift apart.

**Default: safe deaths are NOT announced.** Each sort has a switch
(``SAFE_KIND_CONFIG_KEYS``, suggestion #313): raids, entry mode raids, the
Gauntlet, minigames, and ``notify_deaths_safe`` for the rest. Last Man Standing
and the PK tutor have theirs too (``ACTIVITY_CONFIG_KEYS``), matched by region
and checked first.

**A death that costs a hardcore account its status or a group life is always
announced**, wherever it happened and whatever gear was worn, unless the group
turns ``notify_deaths_hardcore`` off; it then follows the same rules as anyone
else's.

**The minimum value lost only judges deaths that put items at risk.** A safe
death always loses 0 GP, so a minimum used to cancel the group's own "post
these" switch (suggestion #289).

Only group notifications are filtered. ``dm_death`` — the supporter's personal
submission DM — is out of scope for the same reason it escapes the blacklist:
it is the player's own record of their own death, not a clan's feed, and no
group's settings should reach into it.
"""
from __future__ import annotations

from utils import death_regions

#: Group config key for safe deaths that are none of the sorts below (your own
#: house, the clan hall, a place only the client knew was safe).
SAFE_DEATH_CONFIG_KEY = "notify_deaths_safe"

#: Sort of safe death -> the switch that announces it. Absent means off.
SAFE_KIND_CONFIG_KEYS = {
    death_regions.KIND_RAID: "notify_deaths_raids",
    death_regions.KIND_RAID_ENTRY: "notify_deaths_raids_entry",
    death_regions.KIND_GAUNTLET: "notify_deaths_gauntlet",
    death_regions.KIND_MINIGAME: "notify_deaths_minigames",
    death_regions.KIND_OTHER: SAFE_DEATH_CONFIG_KEY,
}

#: How each sort reads in a skip reason.
SAFE_KIND_LABELS = {
    death_regions.KIND_RAID: "raid death",
    death_regions.KIND_RAID_ENTRY: "entry mode raid death",
    death_regions.KIND_GAUNTLET: "Gauntlet death",
    death_regions.KIND_MINIGAME: "minigame death",
    death_regions.KIND_OTHER: "safe death",
}

#: Deaths that cost a hardcore account its status or a group life. Absent
#: means ON (utils/group_config.ABSENT_DEFAULTS).
HARDCORE_CONFIG_KEY = "notify_deaths_hardcore"

#: Group config key: deaths that put items at risk but lost less than this
#: much GP are not announced (suggestion #289, Dink's "Min Lost Value").
#: 0 / unset = all.
MIN_VALUE_CONFIG_KEY = "death_minimum_value"

#: Per-activity switches, checked before the safe-death rule and instead of it:
#: a group that keeps safe deaths on for raid wipes can still mute LMS. Absent
#: means off, like the safe-death key. The PK tutor alone sent 74% of all death
#: posts in its first week, which is why it is off unless a group asks.
ACTIVITY_CONFIG_KEYS = {
    "lms": "notify_deaths_lms",
    "pk_tutor": "notify_deaths_pk_tutor",
}

#: How each activity reads in a skip reason.
ACTIVITY_LABELS = {
    "lms": "Last Man Standing",
    "pk_tutor": "PK tutor",
}

#: Notification types this filter applies to. Deliberately not ``dm_death``.
FILTERABLE_TYPES = frozenset({"death"})

#: Seasonal submissions read their own prefixed config keys. Defined here
#: rather than imported so this module stays loadable by the web API without
#: dragging in the submission processors (the same reason
#: ``data/submissions/dispatch.py`` keeps its own copy).
SEASONAL_WORLD_TYPE = "seasonal"

_TRUE = frozenset({"true", "1", "yes", "y", "t"})
_FALSE = frozenset({"false", "0", "no", "n", "f"})


def parse_flag(value) -> bool | None:
    """A payload boolean, or ``None`` when the field is absent or unreadable.

    The plugin builds embed fields with ``String.valueOf``, so what arrives is
    the *string* ``"true"``/``"false"`` — and a value the plugin had nothing
    for becomes the literal ``"N/A"``. Distinguishing "absent" from "false"
    is the whole point: absent means fall back to the region, false means the
    client already told us this death was dangerous.
    """
    if isinstance(value, bool):
        return value
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return bool(value)
    text = str(value).strip().lower()
    if text in _TRUE:
        return True
    if text in _FALSE:
        return False
    return None


def is_safe_death(data) -> bool:
    """Whether this death cost the player nothing.

    Prefers the client's own answer: only the client can see account type
    (every death is dangerous for a hardcore ironman) and the live Pest Control
    overlay. Falls back to classifying the region alone when the flag is
    missing — a pre-6.0 client, or a manual submission.

    A death with neither signal is treated as **dangerous**, so it is announced.
    Guessing "safe" here would silently swallow real deaths.
    """
    if not isinstance(data, dict):
        return False
    flag = parse_flag(data.get("is_safe_death"))
    if flag is not None:
        return flag
    return death_regions.is_safe_region(data.get("region_id"))


def costs_hardcore(data) -> bool:
    """Whether this death took a hardcore account's status or a group life.

    The processor works it out (``costs_hardcore``). Without that, a client
    calling a safe place dangerous is saying the account is hardcore."""
    flag = parse_flag(data.get("costs_hardcore"))
    if flag is not None:
        return flag
    return (parse_flag(data.get("is_safe_death")) is False
            and death_regions.is_safe_region(data.get("region_id")))


def safe_kind(data) -> str | None:
    """Which sort of safe death this is, or ``None`` when items were at risk."""
    kind = data.get("death_kind")
    if kind in SAFE_KIND_CONFIG_KEYS:
        return kind
    return death_regions.safe_kind(data.get("region_id")) or (
        death_regions.KIND_OTHER if is_safe_death(data) else None)


def announces_kind(db_session, group_id, kind, world_type=None) -> bool:
    """Whether this group asked to see this sort of safe death.

    A missing row means the default, which is *no*. A config read that fails
    is treated the same way rather than failing open: the alternative is that a
    transient database fault floods every group's feed with exactly the deaths
    they configured away.
    """
    return _config_flag(db_session, group_id, SAFE_KIND_CONFIG_KEYS[kind], world_type)


def announces_hardcore(db_session, group_id, world_type=None) -> bool:
    """Whether hardcore losses are always announced here; on unless turned off."""
    return _config_flag(db_session, group_id, HARDCORE_CONFIG_KEY, world_type)


def announces_activity(db_session, group_id, activity, world_type=None) -> bool:
    """Whether this group asked to see deaths in this activity (``"lms"``).

    Same reading as :func:`announces_kind`: no row, or a failed read,
    is *no*.
    """
    key = ACTIVITY_CONFIG_KEYS.get(activity)
    if key is None:
        return True
    return _config_flag(db_session, group_id, key, world_type)


def _config_flag(db_session, group_id, key, world_type) -> bool:
    from utils import group_config as gc

    # Side worlds read their own mirrors; a group sharing its main settings
    # with Hardcore Worlds is answered from the main keys by gc.get.
    prefix = f"{world_type}_" if world_type in (SEASONAL_WORLD_TYPE, "hardcore") else ""
    try:
        value = gc.get(db_session, group_id, f"{prefix}{key}")
    except Exception:
        value = None
    return gc.is_truthy(gc.absent_default(key) if value is None else value)


def _config_int(db_session, group_id, key, world_type) -> int:
    """A non-negative int setting, 0 when unset, unreadable or failing."""
    from utils import group_config as gc

    prefix = f"{world_type}_" if world_type in (SEASONAL_WORLD_TYPE, "hardcore") else ""
    try:
        value = int(float(gc.get(db_session, group_id, f"{prefix}{key}") or 0))
    except Exception:
        return 0
    return max(value, 0)


def below_minimum_value(db_session, group_id, data) -> int | None:
    """The group's minimum when this death lost less than it, else ``None``.

    A death whose value lost is unknown (a client that does not report it)
    is posted: a gap in the data never hides a death."""
    try:
        lost = int(float(data.get("value_lost")))
    except (TypeError, ValueError):
        return None
    minimum = _config_int(db_session, group_id, MIN_VALUE_CONFIG_KEY, data.get("world_type"))
    return minimum if minimum and lost < minimum else None


def death_skip_reason(db_session, group_id, notification_type, data) -> str | None:
    """Why this group must not be told about this death, or ``None``.

    Returns a short greppable reason, matching ``blacklist_reason``, so a
    withheld notification is legible on its ``notification_queue`` row rather
    than just missing.
    """
    if not group_id or notification_type not in FILTERABLE_TYPES:
        return None
    if not isinstance(data, dict):
        return None
    # An activity with its own switch is decided by that switch alone, safe
    # or not, so turning minigames on does not bring LMS back.
    activity = death_regions.activity_for_region(data.get("region_id"))
    if activity is not None:
        if announces_activity(db_session, group_id, activity, data.get("world_type")):
            return None
        return f"{ACTIVITY_LABELS[activity]} death"
    world_type = data.get("world_type")
    if costs_hardcore(data) and announces_hardcore(db_session, group_id, world_type):
        return None
    kind = safe_kind(data)
    if kind is not None:
        if announces_kind(db_session, group_id, kind, world_type):
            return None
        where = data.get("region_name") or data.get("location")
        label = SAFE_KIND_LABELS[kind]
        return f"{label} ({where})" if where else label
    minimum = below_minimum_value(db_session, group_id, data)
    if minimum is None:
        return None
    lost = int(float(data.get("value_lost")))
    return f"lost {lost:,} GP, below the {minimum:,} minimum"
