"""Dead-man switches: notice when a pipeline that is "up" stops doing its work.

``scripts/health_watch.py`` already catches a unit that is down and a port that
stops answering. What it could not see is the commoner failure: the process is
running and healthy, and one loop inside it has quietly stopped. The GitHub
Pages publisher sat dead for three days after the 2026-12-12 reboot while
``droptracker-player-updates`` reported active the whole time.

So every recurring pipeline says "I finished a pass" here, and health_watch
compares that with how often it is supposed to happen:

* a bot task:   ``@Task.create(IntervalTrigger(seconds=10))``
                ``@deadman.task("outbox_drain")``          (under Task.create)
* a loop:       ``deadman.beat("npc_totals")`` at the end of a good iteration
* a failure:    ``deadman.beat("npc_totals", error=exc)`` keeps the last error
                for the alert, without counting as a pass

**The registry below is the contract.** A pipeline must be listed to beat
(an unknown name raises at import time, which the unit tests exercise), and a
listed pipeline that stops beating is reported, including after a reboot that
never brings it back: the Redis hash outlives the process, so "last pass 3 days
ago" is still there to be read. A pipeline that has never beaten at all is not
reported (it has not been deployed yet), so adding one here is safe before the
code that beats it is live.

Systemd timers need none of this: health_watch reads their last result from
systemd directly (``timer_checks``).

Everything here fails open. A Redis problem must never break the loop it is
watching; health_watch reports Redis itself.
"""
from __future__ import annotations

import functools
import time
from dataclasses import dataclass
from typing import Optional

KEY_PREFIX = "deadman:"
# Never alert faster than this, whatever the cadence: a restart or a deploy
# legitimately pauses every loop for a minute or two.
MIN_STALE_SECONDS = 600
STALE_FACTOR = 3


@dataclass(frozen=True)
class Pipeline:
    name: str
    label: str
    every: int                    # seconds between passes when healthy
    unit: str                     # systemd unit that runs it
    stale_after: Optional[int] = None  # override the computed threshold

    @property
    def threshold(self) -> int:
        if self.stale_after:
            return self.stale_after
        return max(self.every * STALE_FACTOR, MIN_STALE_SECONDS)


_CORE = "droptracker-core"
_UPDATES = "droptracker-player-updates"

PIPELINES: dict[str, Pipeline] = {p.name: p for p in [
    # Core bot (bots/main.py), interactions.py tasks.
    Pipeline("outbox_drain", "Discord outbox drain", 10, _CORE),
    Pipeline("lootboard_posts", "Lootboard posting", 15, _CORE),
    Pipeline("pvp_lootboard_posts", "PvP lootboard posting", 30, _CORE),
    Pipeline("event_boards", "Event board updates", 120, _CORE),
    Pipeline("event_team_boards", "Event team board posts", 60, _CORE),
    Pipeline("event_team_discord", "Event team channels", 30, _CORE),
    Pipeline("event_scheduled_events", "Event Discord scheduled events", 30, _CORE),
    Pipeline("event_signup_retire", "Event sign-up prompt retirement", 120, _CORE),
    Pipeline("points_boards", "Points boards", 300, _CORE),
    Pipeline("bank_boards", "Clan bank boards", 60, _CORE),
    Pipeline("status_channel", "#status cards", 60, _CORE),
    Pipeline("badge_cycle", "Badge awards", 3600, _CORE),
    Pipeline("clan_log_refresh", "Clan Log refresh", 1200, _CORE),
    Pipeline("group_sync", "Group member sync", 3600, _CORE),
    Pipeline("clan_chat_mirror", "Clan chat bridge", 3, _CORE),
    Pipeline("clip_videos", "Clip videos on notifications", 10, _CORE),
    Pipeline("activity_launch_cards", "Activity launch cards", 60, _CORE),
    Pipeline("rank_role_sync", "Rank role sync", 60, _CORE),
    Pipeline("bot_profile_sweep", "Bot profile sweep", 300, _CORE),
    Pipeline("notification_force", "Notification sender", 30, _CORE),
    # Player updates (data/player_total_updater.py), supervised asyncio loops.
    Pipeline("npc_totals", "NPC hourly rollup", 60, _UPDATES),
    Pipeline("item_totals", "Item hourly rollup", 60, _UPDATES),
    Pipeline("rank_milestones", "Rank milestones", 1200, _UPDATES),
    Pipeline("stat_derivations", "Stat derivations (gains, records)", 15, _UPDATES),
    # Runs at most every 30 min (its Redis gate) and re-checks every 10.
    Pipeline("github_pages", "GitHub Pages publisher", 1800, _UPDATES, stale_after=2 * 3600),
    # GuildTracker link (dev-tracker #47): event reader every ~30 s, and the
    # nightly name reconcile (after 04:00 UTC). Silent until a key is set.
    Pipeline("guildtracker_events", "GuildTracker event reader", 30, _UPDATES),
    Pipeline("guildtracker_names_reconcile", "GuildTracker nightly name reconcile", 86400, _UPDATES,
             stale_after=30 * 3600),
    # Other units.
    Pipeline("lootboard_generator", "Lootboard image generator", 60, "droptracker-lootboards"),
    # Scheduled activations and ends (the 2026-08-17 auto-activate outage).
    Pipeline("event_lifecycle", "Event lifecycle sweep", 60, "droptracker-events"),
]}


def get(name: str) -> Pipeline:
    try:
        return PIPELINES[name]
    except KeyError:
        raise KeyError(f"deadman: {name!r} is not in utils/deadman.PIPELINES") from None


def key(name: str) -> str:
    return f"{KEY_PREFIX}{name}"


def _conn(r=None):
    if r is not None:
        return r if hasattr(r, "pipeline") else getattr(r, "client", None)
    try:
        from utils.redis import redis_client

        return getattr(redis_client, "client", None)
    except Exception:
        return None


def beat(name: str, *, error: BaseException | str | None = None, r=None,
         now: float | None = None) -> None:
    """Record a pass (or, with ``error``, a failed one). Never raises."""
    get(name)  # an unregistered name is a bug, not a runtime condition
    conn = _conn(r)
    if conn is None:
        return
    ts = int(now if now is not None else time.time())
    try:
        if error is None:
            conn.hset(key(name), mapping={"last_ok": ts, "last_run": ts})
        else:
            conn.hset(key(name), mapping={"last_run": ts, "last_error": str(error)[:300],
                                          "error_at": ts})
    except Exception:
        pass


def task(name: str):
    """Decorate an async task body (sits UNDER ``@Task.create``). A pass is a
    return; an exception is recorded and re-raised, so the task behaves
    exactly as before."""
    get(name)

    def wrap(fn):
        @functools.wraps(fn)
        async def run(*args, **kwargs):
            try:
                out = await fn(*args, **kwargs)
            except Exception as exc:
                beat(name, error=exc)
                raise
            beat(name)
            return out
        return run
    return wrap


def _s(v) -> str:
    return v.decode() if isinstance(v, bytes) else ("" if v is None else str(v))


def _ago(seconds: float) -> str:
    seconds = int(seconds)
    if seconds < 120:
        return f"{seconds}s"
    if seconds < 7200:
        return f"{seconds // 60} min"
    if seconds < 172800:
        return f"{seconds / 3600:.1f} h"
    return f"{seconds / 86400:.1f} days"


def checks(r=None, now: float | None = None) -> list[tuple[str, str, bool, str]]:
    """health_watch rows: (key, label, ok, detail) per pipeline that has ever
    reported."""
    conn = _conn(r)
    if conn is None:
        return []
    now = time.time() if now is None else now
    try:
        pipe = conn.pipeline(transaction=False)
        names = list(PIPELINES)
        for name in names:
            pipe.hgetall(key(name))
        rows = pipe.execute()
    except Exception:
        return []  # health_watch reports Redis on its own
    out = []
    for name, raw in zip(names, rows):
        p = PIPELINES[name]
        data = {_s(k): _s(v) for k, v in (raw or {}).items()}
        if not data.get("last_ok") and not data.get("last_run"):
            continue  # never deployed yet
        last_ok = int(data.get("last_ok") or 0)
        age = now - last_ok if last_ok else None
        ok = age is not None and age <= p.threshold
        if ok:
            detail = ""
        else:
            detail = (f"no finished pass for {_ago(age)} (expected every {_ago(p.every)})"
                      if age is not None else "has run but never finished a pass")
            if data.get("last_error") and int(data.get("error_at") or 0) >= last_ok:
                detail += f"; last error {_ago(now - int(data['error_at']))} ago: {data['last_error']}"
            detail += f". Restart `{p.unit}` if it does not recover."
        out.append((f"deadman:{name}", f"{p.label} ({p.unit})", ok, detail))
    return out
