"""Feature flags: one way to roll something out to staff, a few groups, a
share of users, then everyone, without a deploy at each step.

Replaces the one-offs that each invented their own gate (the Loot Rush staff
allowlist, ``SITES_BETA_GROUP_IDS``, the leader-updates pilot list).

**Code declares, the database decides.** A flag exists because it is listed in
``FLAGS`` below, with a safe default and a description; ``is_enabled`` on an
unlisted key raises, so a typo fails loudly instead of reading "off" forever.
Rollout state lives in ``feature_flags`` / ``feature_flag_targets`` (web179a)
and is edited at /admin/flags. A flag with no row is at its default.

**The rule** (first match wins, and the reason is reported so the admin page
can say why someone has a flag):

1. ``enabled``                    -> on for everyone
2. the user, or one of the groups being asked about, is targeted -> on
3. ``staff`` and the user is staff -> on
4. ``rollout_percent``            -> on for that stable share of users (or of
                                     groups, when no user is in the question)
5. otherwise                      -> the code default

The rollout bucket is a hash of flag and user, so raising 10% to 20% keeps the
first 10% in, and different flags pick different people.

Reads come from an in-process snapshot refreshed every ``CACHE_SECONDS``: a
change takes up to that long to reach every process. Unreachable database ->
the last snapshot, or the defaults: a flag outage must not take a page down.
"""
from __future__ import annotations

import hashlib
import threading
import time
from dataclasses import dataclass, field
from typing import Iterable, Optional

CACHE_SECONDS = 30
TARGET_TYPES = ("user", "group")


@dataclass(frozen=True)
class Flag:
    key: str
    description: str
    default: bool = False
    # Sent to the website (GET /api/v1/flags). Server-only flags never leave
    # the backend.
    client: bool = True


FLAGS: dict[str, Flag] = {f.key: f for f in [
    Flag("clip_auto_videos",
         "Recorder clips uploaded by Bug Testers get an MP4 by themselves, "
         "without names or chat, so rendering is exercised (db/clip_videos.py).",
         default=False, client=False),
    Flag("product_analytics_beacon",
         "Website page views and feature use go to product analytics "
         "(services/product_analytics.py).", default=False),
    Flag("activity_stream_publish",
         "Processors publish to the shared activity stream "
         "(services/activity_stream.py).", default=False, client=False),
    Flag("guildtracker_link",
         "GuildTracker link: Discord nicknames from clan accounts and clan points "
         "for voice time (dev-tracker #47). Target clans (groups); staff see the "
         "settings card. Evaluated by the backend per clan.",
         default=False, client=False),
    Flag("guildtracker_settings",
         "Discord server tab: change some GuildTracker settings from the clan's "
         "admin pages. Needs Manage Server on Discord, checked live. Being tried "
         "out by staff; evaluated by the backend.",
         default=False, client=False),
    Flag("guildtracker_tickets",
         "Applications tab: set up GuildTracker's tickets and applications from the "
         "clan's admin pages. Needs Manage Server on Discord, checked live. Being "
         "tried out by staff; evaluated by the backend.",
         default=False, client=False),
    Flag("event_sites",
         "Event sites (web186a): groups may claim an osrs.site address for an "
         "event and design it in the page builder. Target pilot groups; the "
         "claim route checks it per host group.", default=False),
    Flag("event_server_clan_roles",
         "Event servers: the webhook bot gives each participating clan's members a "
         "'{Clan}' role and its owner/admins/event managers a '{Clan} - Staff' role "
         "(services/event_server_roles.py). On by default; turn off to stop it.",
         default=True, client=False),
    Flag("wom_name_change_submit",
         "Name changes: when a plugin submission proves an account was renamed "
         "(same account hash, new name), submit the change to Wise Old Man's "
         "review queue so its record catches up (utils/name_changes.py). A few "
         "requests a day. Off: renames still apply here at once, WOM is not told.",
         default=False, client=False),
]}


def flag(key: str) -> Flag:
    try:
        return FLAGS[key]
    except KeyError:
        raise KeyError(f"feature flag {key!r} is not declared in services/feature_flags.FLAGS") from None


# --------------------------------------------------------------------------- #
# Evaluation (pure)
# --------------------------------------------------------------------------- #

@dataclass
class FlagState:
    enabled: bool = False
    staff: bool = False
    rollout_percent: int = 0
    targets: set = field(default_factory=set)   # {("user", 12), ("group", 7)}


def bucket(key: str, subject: str) -> int:
    """0-99, stable for a (flag, subject)."""
    digest = hashlib.sha1(f"{key}:{subject}".encode()).digest()
    return int.from_bytes(digest[:4], "big") % 100


def evaluate(key: str, state: Optional[FlagState], *, user_id: Optional[int] = None,
             group_ids: Iterable[int] = (), is_staff: bool = False) -> tuple[bool, str]:
    """(on?, why). ``user_id`` 0 is a real account: compared, never truth-tested."""
    f = flag(key)
    if state is None:
        return f.default, "default"
    if state.enabled:
        return True, "everyone"
    groups = [int(g) for g in group_ids if g is not None]
    if user_id is not None and ("user", int(user_id)) in state.targets:
        return True, "user"
    if any(("group", g) in state.targets for g in groups):
        return True, "group"
    if state.staff and is_staff:
        return True, "staff"
    pct = max(0, min(100, int(state.rollout_percent or 0)))
    if pct:
        if user_id is not None:
            if bucket(key, f"user:{int(user_id)}") < pct:
                return True, f"rollout {pct}%"
        elif groups:
            if any(bucket(key, f"group:{g}") < pct for g in groups):
                return True, f"rollout {pct}%"
    return f.default, "default"


# --------------------------------------------------------------------------- #
# Snapshot
# --------------------------------------------------------------------------- #

_lock = threading.Lock()
_snapshot: dict[str, FlagState] | None = None
_loaded_at = 0.0


def load_states(session) -> dict[str, FlagState]:
    from db.models.feature_flags import FeatureFlag, FeatureFlagTarget

    states: dict[str, FlagState] = {}
    for row in session.query(FeatureFlag).all():
        states[row.key] = FlagState(bool(row.enabled), bool(row.staff),
                                    int(row.rollout_percent or 0))
    for t in session.query(FeatureFlagTarget).all():
        st = states.setdefault(t.flag_key, FlagState())
        st.targets.add((t.target_type, int(t.target_id)))
    return states


def snapshot(session=None, *, now: float | None = None) -> dict[str, FlagState]:
    global _snapshot, _loaded_at
    now = time.monotonic() if now is None else now
    with _lock:
        if _snapshot is not None and now - _loaded_at < CACHE_SECONDS:
            return _snapshot
    try:
        if session is not None:
            states = load_states(session)
        else:
            from db.models.base import Session

            s = Session()
            try:
                states = load_states(s)
            finally:
                s.close()
    except Exception:
        with _lock:
            # Keep serving the last good one (or the defaults, as an empty
            # snapshot) and retry after the cache window, not on every call.
            if _snapshot is None:
                _snapshot = {}
            _loaded_at = now
            return _snapshot
    with _lock:
        _snapshot, _loaded_at = states, now
    return states


def invalidate() -> None:
    """Drop this process's snapshot (after an edit, so the editor sees it)."""
    global _snapshot
    with _lock:
        _snapshot = None


def is_enabled(key: str, *, user_id: Optional[int] = None, group_ids: Iterable[int] = (),
               is_staff: bool = False, session=None) -> bool:
    flag(key)
    return evaluate(key, snapshot(session).get(key), user_id=user_id,
                    group_ids=group_ids, is_staff=is_staff)[0]


def client_flags(*, user_id: Optional[int] = None, group_ids: Iterable[int] = (),
                 is_staff: bool = False, session=None) -> dict[str, bool]:
    """Every client-visible flag, evaluated for this viewer."""
    states = snapshot(session)
    groups = list(group_ids)
    return {k: evaluate(k, states.get(k), user_id=user_id, group_ids=groups,
                        is_staff=is_staff)[0]
            for k, f in FLAGS.items() if f.client}
