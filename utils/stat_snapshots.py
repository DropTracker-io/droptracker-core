"""The player stat history store: ``player_stat_snapshots``.

One table holds every observation of a player's stats, whichever source it
came from, and this module is the only thing that writes or reads it. The
plugin's state sync is the first writer (`record_plugin_snapshot`); the
hiscores poller and the WOM-shaped read API build on the same rows (dev
tracker project 40).

Readers ask for "the row at or before a time" (`snapshot_at`). That is the
XP at that time because a row is only written when the values changed.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from utils.xp_history import SKILLS, period_starts, skill_summary

SOURCE_PLUGIN = "plugin"
SOURCE_HISCORES = "hiscores"
SOURCE_WOM = "wom"

# Syncs inside one wall-clock window of this length share a row, so a player
# who syncs every minute costs at most 96 rows a day, not 1,440.
PLUGIN_BUCKET_MINUTES = 15


def encode_skills(xp: Mapping[str, Any]) -> str:
    """Canonical JSON for the ``skills`` column: known skills, panel order."""
    return json.dumps({skill: max(0, int(xp.get(skill, 0) or 0)) for skill in SKILLS},
                      separators=(",", ":"))


def decode_skills(raw: Any) -> Dict[str, int]:
    """``{skill: xp}`` from a ``skills`` column; ``{}`` if it is unreadable."""
    try:
        loaded = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
    except ValueError:
        return {}
    if not isinstance(loaded, dict):
        return {}
    out = {}
    for skill in SKILLS:
        value = loaded.get(skill)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            out[skill] = value
    return out


def encode_activities(scores: Optional[Mapping[str, Any]]) -> Optional[str]:
    """JSON for the ``activities`` column: metric -> score, non-zero only.

    A metric that is absent is unknown, never zero. None when there is
    nothing to store.
    """
    clean = {}
    for metric, score in (scores or {}).items():
        if isinstance(score, int) and not isinstance(score, bool) and score > 0 and metric:
            clean[str(metric)] = score
    if not clean:
        return None
    return json.dumps(dict(sorted(clean.items())), separators=(",", ":"))


def decode_activities(raw: Any) -> Dict[str, int]:
    """``{metric: score}`` from an ``activities`` column; ``{}`` if absent."""
    try:
        loaded = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
    except ValueError:
        return {}
    if not isinstance(loaded, dict):
        return {}
    return {
        str(metric): score for metric, score in loaded.items()
        if isinstance(score, int) and not isinstance(score, bool) and score > 0
    }


# Bosses where the plugin's own kill counter is not the number the hiscores
# publish, so it must never be merged with (or stand in for) a hiscores value.
# Measured 2026-11-18 on 4,364 players with both sources: the share of players
# whose plugin count was above a NEWER hiscores reading was 0.3-3% for normal
# bosses (lag) and 17-42% for these. The plugin counts reward chests, keys or
# attempts there (the Colosseum chest ran 8x Sol Heredit's kill count).
PLUGIN_COUNT_DIFFERS = frozenset({
    "sol_heredit", "bryophyta", "obor", "wintertodt", "the_hueycoatl", "doom_of_mokhaiotl",
})


def _activities_of(row) -> Dict[str, int]:
    """A row's activities as a reader may use them: a plugin row's counters
    that do not match the hiscores' are left out."""
    scores = decode_activities(row.activities)
    if row.source == SOURCE_PLUGIN:
        return {m: v for m, v in scores.items() if m not in PLUGIN_COUNT_DIFFERS}
    return scores


# Names the game uses in its "kill count is" chat line (which is what the
# client stores) that are not the hiscores' name for the same counter.
_CLIENT_BOSS_ALIASES = {
    "corrupted_gauntlet": "the_corrupted_gauntlet",
    "corrupted_hunllef": "the_corrupted_gauntlet",
    "gauntlet": "the_gauntlet",
    "crystalline_hunllef": "the_gauntlet",
    "the_nightmare": "nightmare",
    "lunar_chest": "lunar_chests",
    "barrows": "barrows_chests",
}


def client_boss_scores(kill_counts: Optional[Mapping[str, Any]]) -> Dict[str, int]:
    """Kill counts sent from the player's client (``kill_counts`` on a state
    sync: RuneLite's stored "kill count is" values), keyed by hiscores metric.

    These are the game's own numbers and are current mid-session, which the
    hiscores are not. Only names that resolve to a boss the hiscores track are
    kept; agility laps, chests and the rest that Chat Commands also stores
    under the same group are dropped. A name is tried as it is, through the
    alias table, and with a leading "the" added or removed.
    """
    try:
        from utils import efficiency
        from utils.osrs_hiscores import metric_slug

        bosses = set(efficiency.tables()["bosses"])
    except Exception:
        return {}
    out: Dict[str, int] = {}
    for name, count in (kill_counts or {}).items():
        if not isinstance(count, int) or isinstance(count, bool) or count <= 0:
            continue
        slug = _client_boss_metric(name, bosses, metric_slug)
        if slug and count > out.get(slug, 0):
            out[slug] = count
    return out


def _client_boss_metric(name: str, bosses, metric_slug) -> Optional[str]:
    slug = metric_slug(name)
    slug = _CLIENT_BOSS_ALIASES.get(slug, slug)
    if slug not in bosses:
        slug = slug[4:] if slug.startswith("the_") else f"the_{slug}"
    return slug if slug in bosses else None


def client_boss_names(kill_counts: Optional[Mapping[str, Any]]) -> Dict[str, Optional[str]]:
    """Each client kill-count name beside the hiscores metric it resolves to
    (None when it resolves to nothing), for checking the name table against
    what clients really send. Never raises."""
    try:
        from utils import efficiency
        from utils.osrs_hiscores import metric_slug

        bosses = set(efficiency.tables()["bosses"])
        return {str(name): _client_boss_metric(str(name), bosses, metric_slug)
                for name in (kill_counts or {})}
    except Exception:
        return {}


def plugin_boss_scores(db_session, player_id: int,
                       metric_for: Callable[[str], Optional[str]]) -> Dict[str, int]:
    """Boss kill counts the plugin has reported, keyed by hiscores metric.

    Read from the ``player_npc_kc`` watermarks. A partial set by nature: only
    bosses this player has killed with the plugin running. ``metric_for``
    maps an NPC name to its metric slug (`utils.wiseoldman.wom_boss_metric`)
    or None for an NPC the hiscores do not track. Two NPCs sharing a metric
    keep the higher count.
    """
    from db.models import NpcList, PlayerNpcKc

    rows = (
        db_session.query(NpcList.npc_name, PlayerNpcKc.kill_count, PlayerNpcKc.updated_at)
        .join(NpcList, NpcList.npc_id == PlayerNpcKc.npc_id)
        .filter(PlayerNpcKc.player_id == player_id)
        .all()
    )
    truth, truth_at = _latest_hiscores_counts(db_session, player_id) if rows else ({}, None)
    out: Dict[str, int] = {}
    for name, kill_count, updated_at in rows:
        metric = metric_for(name)
        if metric in PLUGIN_COUNT_DIFFERS:
            continue
        if metric and kill_count:
            count = settled_boss_count(int(kill_count), updated_at, truth.get(metric), truth_at)
            if count > out.get(metric, 0):
                out[metric] = count
    return out


def correct_plugin_boss_counts(db_session, player_id: int, hiscores_activities: Mapping[str, int],
                               hiscores_at: datetime, metric_for: Callable[[str], Optional[str]]) -> list:
    """Bring ``player_npc_kc.kill_count`` down to the hiscores' figure where
    it sat above it (`settled_boss_count`). Returns ``[(npc_name, old, new)]``
    for what changed. The caller commits.

    ``announced_kc`` keeps the old, higher figure, so the kill count rising
    past a milestone again does not announce it again (see the model).
    Counters that are not the hiscores' counter (`PLUGIN_COUNT_DIFFERS`) and
    bosses the reading did not rank are left alone: there is nothing to judge
    them by.
    """
    from db.models import NpcList, PlayerNpcKc

    if not hiscores_activities:
        return []
    rows = (
        db_session.query(PlayerNpcKc, NpcList.npc_name)
        .join(NpcList, NpcList.npc_id == PlayerNpcKc.npc_id)
        .filter(PlayerNpcKc.player_id == player_id)
        .all()
    )
    changed = []
    for row, name in rows:
        metric = metric_for(name)
        if not metric or metric in PLUGIN_COUNT_DIFFERS or not counts_only_up(metric):
            continue
        old = int(row.kill_count)
        new = settled_boss_count(old, row.updated_at, hiscores_activities.get(metric), hiscores_at)
        if new >= old:
            continue
        row.announced_kc = max(old, int(row.announced_kc or 0))
        row.kill_count = new
        changed.append((name, old, new))
    if changed:
        db_session.flush()
    return changed


def _latest_hiscores_counts(db_session, player_id: int) -> Tuple[Dict[str, int], Optional[datetime]]:
    """The newest trusted hiscores reading's activities and its time."""
    try:
        from db.models import PlayerStatSnapshot

        row = (
            _usable(db_session, player_id)
            .filter(PlayerStatSnapshot.source == SOURCE_HISCORES)
            .order_by(PlayerStatSnapshot.taken_at.desc())
            .first()
        )
        if row is None:
            return {}, None
        return decode_activities(row.activities), row.taken_at
    except Exception:
        return {}, None


# OSRS logs every account out after six hours, so a hiscores reading is never
# older than that as a record of the game's own counts. A plugin count last
# raised longer than this before the reading, and still above it, was wrong.
WATERMARK_SETTLED = timedelta(hours=7)


def settled_boss_count(plugin_count: int, plugin_updated_at: Optional[datetime],
                       hiscores_count: Optional[int], hiscores_at: Optional[datetime]) -> int:
    """The plugin's count for a boss, unless the hiscores have since shown it
    to be too high.

    The plugin's count is an estimate (a starting figure plus one per loot
    event) and the stored value only ever rises, so one overcount stays for
    good: 179 of 80,091 stored counts sat above the hiscores on 2026-12-02,
    most by one or two, one by 789. A count that is merely ahead mid-session
    is not wrong, which is what the wait is for.

    This is the reading side, for a count nobody has corrected yet. The
    stored count itself is brought down by `correct_plugin_boss_counts`.
    """
    if (isinstance(hiscores_count, int) and hiscores_count > 0 and plugin_count > hiscores_count
            and plugin_updated_at is not None and hiscores_at is not None
            and hiscores_at - plugin_updated_at >= WATERMARK_SETTLED):
        return hiscores_count
    return plugin_count


def _changed(player_id: int) -> None:
    """Tell the derivation loop this player has a new reading
    (services/stat_derivations.py: gains, records, achievements). Never raises."""
    try:
        from services.stat_derivations import mark_dirty

        mark_dirty(player_id)
    except Exception:
        pass


def same_bucket(a: datetime, b: datetime) -> bool:
    """Whether two times fall in the same plugin snapshot window."""
    def bucket(t: datetime) -> Tuple:
        return (t.date(), (t.hour * 60 + t.minute) // PLUGIN_BUCKET_MINUTES)
    return bucket(a) == bucket(b)


def record_plugin_snapshot(db_session, player_id: int, xp: Mapping[str, Any], *,
                           account_type: Optional[int] = None,
                           activities: Optional[Callable[[], Mapping[str, int]]] = None,
                           now: Optional[datetime] = None) -> bool:
    """Store the XP a state sync reported, if it is news. True if written.

    ``activities`` is called only when a row is about to be written, and its
    scores are stored with it; XP is what decides whether there is news.

    Nothing is written when XP equals the player's previous plugin row. A row
    from the current window is brought up to date in place (and re-stamped),
    so it ends as the window's closing values; a pinned row is left alone and
    a new one written beside it.

    Runs inside the caller's transaction, in a SAVEPOINT: a failure here (the
    table not migrated yet, a deadlock) must not cost the sync its commit.
    """
    from db.models import PlayerStatSnapshot

    now = (now or datetime.now()).replace(microsecond=0)
    try:
        with db_session.begin_nested():
            summary = skill_summary(xp)
            # All zeroes is a row that never carried XP, not an account.
            if summary["total_xp"] <= 0:
                return False
            payload = encode_skills(xp)
            last = (
                db_session.query(PlayerStatSnapshot)
                .filter(PlayerStatSnapshot.player_id == player_id,
                        PlayerStatSnapshot.source == SOURCE_PLUGIN)
                .order_by(PlayerStatSnapshot.taken_at.desc())
                .first()
            )
            if last is not None:
                if decode_skills(last.skills) == decode_skills(payload):
                    return False
                # A clock that stepped back must not write history out of order.
                if last.taken_at >= now and (last.pinned or last.taken_at > now):
                    return False
            if last is not None and not last.pinned and same_bucket(last.taken_at, now):
                row = last
                row.taken_at = now
            else:
                row = PlayerStatSnapshot(player_id=player_id, taken_at=now,
                                         source=SOURCE_PLUGIN)
                db_session.add(row)
            row.skills = payload
            row.total_xp = summary["total_xp"]
            row.total_level = summary["total_level"]
            if activities is not None:
                try:
                    with db_session.begin_nested():
                        scores = encode_activities(activities())
                except Exception:
                    scores = None
                # Never blank scores an earlier sync in this window stored.
                if scores is not None:
                    row.activities = scores
            if isinstance(account_type, int) and not isinstance(account_type, bool):
                row.account_type = account_type
            db_session.flush()
        _changed(player_id)
        return True
    except Exception:
        return False


def _usable(db_session, player_id: int):
    from db.models import PlayerStatSnapshot

    return (
        db_session.query(PlayerStatSnapshot)
        .filter(PlayerStatSnapshot.player_id == player_id,
                PlayerStatSnapshot.flagged.is_(False))
    )


def snapshot_at(db_session, player_id: int, when: datetime):
    """The latest usable row at or before ``when``, or None."""
    from db.models import PlayerStatSnapshot

    return (
        _usable(db_session, player_id)
        .filter(PlayerStatSnapshot.taken_at <= when)
        .order_by(PlayerStatSnapshot.taken_at.desc())
        .first()
    )


def earliest_snapshot(db_session, player_id: int):
    """The player's first usable row, or None."""
    from db.models import PlayerStatSnapshot

    return _usable(db_session, player_id).order_by(PlayerStatSnapshot.taken_at.asc()).first()


def _baseline(row):
    if row is None:
        return None
    xp = decode_skills(row.skills)
    return (row.taken_at, xp) if xp else None


def xp_baselines(db_session, player_id: int, now: datetime):
    """``(baselines, earliest)`` for `utils.xp_history.gains_since`.

    One indexed lookup per period plus one for the first row, rather than
    loading a month of rows to pick four out of.
    """
    baselines = {
        period: _baseline(snapshot_at(db_session, player_id, start))
        for period, start in period_starts(now).items()
    }
    earliest = None
    if any(value is None for value in baselines.values()):
        earliest = _baseline(earliest_snapshot(db_session, player_id))
    return baselines, earliest


# --------------------------------------------------------------------------- #
# Hiscores rows
# --------------------------------------------------------------------------- #

# A hiscores reading is only as fresh as the player's last logout, and the
# name on it can change hands. Before a reading becomes history it has to be
# believable next to the player's previous one.
#
# XP a player could not have earned: more than this per hour since the last
# reading, plus a flat allowance for lamps and banked turn-ins. Deliberately
# loose (the fastest sustained methods are around 1M to 1.5M an hour); it is
# there to catch a different account answering to the name, not to judge play.
MAX_XP_PER_HOUR = 2_500_000
XP_ALLOWANCE = 5_000_000

WRITTEN, UNCHANGED, FLAGGED, STALE = "written", "unchanged", "flagged", "stale"


def encode_metrics(values: Optional[Mapping[str, Any]]) -> Optional[str]:
    """JSON for ``ranks`` / hiscores ``skills``: only real, non-negative ints."""
    clean = {
        str(metric): value for metric, value in (values or {}).items()
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0 and metric
    }
    return json.dumps(dict(sorted(clean.items())), separators=(",", ":")) if clean else None


def counts_only_up(metric: str) -> bool:
    """Whether a hiscores activity is a running total that can never fall.

    Boss kill counts, clue scrolls and collection log slots are. Minigame
    RANK scores are not: Last Man Standing and PvP Arena scores drop when a
    player loses, and league, Deadman and grid points reset with their
    seasons. Only the first kind may be used to call a reading impossible.
    An activity we do not recognise is treated as able to fall, so a new
    hiscores entry can never get every reading of a player flagged.
    """
    if metric.startswith("clue_scrolls") or metric == "collections_logged":
        return True
    try:
        from utils import efficiency

        return metric in efficiency.tables()["bosses"]
    except Exception:
        return False


def plausibility_problem(previous_skills: Mapping[str, int], previous_activities: Mapping[str, int],
                         previous_at: datetime, skills: Mapping[str, int],
                         activities: Mapping[str, int], now: datetime) -> Optional[str]:
    """Why a hiscores reading cannot follow the previous one, or None.

    Compared metric by metric over what both readings know: a skill or boss
    missing from either side is unknown, not zero. Activities are only held
    to "never goes down" where that is true of them (`counts_only_up`).
    """
    for skill, xp in skills.items():
        before = previous_skills.get(skill)
        if before is not None and xp < before:
            return f"{skill} xp went down ({before} -> {xp})"
    for metric, score in activities.items():
        before = previous_activities.get(metric)
        if before is not None and score < before and counts_only_up(metric):
            return f"{metric} went down ({before} -> {score})"
    gained = sum(xp - previous_skills[s] for s, xp in skills.items() if s in previous_skills)
    hours = max(0.0, (now - previous_at).total_seconds() / 3600.0)
    if gained > XP_ALLOWANCE + MAX_XP_PER_HOUR * hours:
        return f"{gained} xp in {hours:.1f}h"
    return None


# A player whose readings keep being refused is not stuck forever. If the
# hiscores have told the same new story this many times in a row, over at
# least this long, the story is true (a rollback, or the name now belongs to
# another account) and becomes the baseline.
FLAG_HEAL_READINGS = 3
FLAG_HEAL_SECONDS = 24 * 3600
# A player who stopped playing gives the same reading every time, and an
# unchanged reading is not stored, so their run never reached three rows and
# never healed (28 players were stuck this way on 2026-12-01). The hiscores
# saying the same thing for this long, across at least a daily re-read, is
# the same evidence.
FLAG_HEAL_UNCHANGED_SECONDS = 48 * 3600


def flagged_run_is_consistent(flagged_rows, skills: Mapping[str, int],
                              activities: Mapping[str, int], now: datetime) -> bool:
    """Whether a new reading, plus the unbroken run of flagged readings before
    it (oldest first), is long and self-consistent enough to be believed."""
    if len(flagged_rows) < FLAG_HEAL_READINGS - 1:
        return False
    if (now - flagged_rows[0].taken_at).total_seconds() < FLAG_HEAL_SECONDS:
        return False
    chain = [(decode_skills(r.skills), decode_activities(r.activities), r.taken_at) for r in flagged_rows]
    chain.append((dict(skills), dict(activities), now))
    for (a_skills, a_acts, a_at), (b_skills, b_acts, b_at) in zip(chain, chain[1:]):
        if plausibility_problem(a_skills, a_acts, a_at, b_skills, b_acts, b_at):
            return False
    return True


def unchanged_flag_has_held(flagged_rows, now: datetime) -> bool:
    """Whether the hiscores have repeated the newest flagged reading, unchanged,
    for long enough to be believed. ``flagged_rows`` is every hiscores row since
    the last trusted one, oldest first; the caller has already established that
    the new reading equals the last of them."""
    if not flagged_rows or not all(r.flagged for r in flagged_rows):
        return False
    if (now - flagged_rows[-1].taken_at).total_seconds() < FLAG_HEAL_UNCHANGED_SECONDS:
        return False
    chain = [(decode_skills(r.skills), decode_activities(r.activities), r.taken_at) for r in flagged_rows]
    for (a_skills, a_acts, a_at), (b_skills, b_acts, b_at) in zip(chain, chain[1:]):
        if plausibility_problem(a_skills, a_acts, a_at, b_skills, b_acts, b_at):
            return False
    return True


def record_hiscores_snapshot(db_session, player_id: int, skills: Mapping[str, int],
                             activities: Mapping[str, int], ranks: Mapping[str, int], *,
                             total_xp: Optional[int] = None, total_level: Optional[int] = None,
                             account_type: Optional[int] = None, pinned: bool = False,
                             now: Optional[datetime] = None) -> str:
    """Store a hiscores reading. Returns WRITTEN, UNCHANGED, FLAGGED or STALE.

    - UNCHANGED: identical to the player's previous hiscores row. Nothing is
      written, unless ``pinned`` asks for a row at this moment regardless.
    - STALE: the plugin has already shown us more XP than this. The hiscores
      only catch up at logout, so the reading is old news; it is not written
      and, if ``pinned``, the plugin's latest numbers are repeated in a pinned
      row at this moment instead (`carry_forward`).
    - FLAGGED: it cannot follow the previous hiscores row (`plausibility_problem`).
      The row is kept, marked, and never read as a baseline.

    Unlike plugin rows, ``skills`` holds only what the hiscores ranked.
    The caller commits.
    """
    from db.models import PlayerStatSnapshot

    now = (now or datetime.now()).replace(microsecond=0)
    skills = {s: int(v) for s, v in skills.items() if s in SKILLS and isinstance(v, int) and v >= 0}
    if not skills:
        return UNCHANGED
    known_total = total_xp if isinstance(total_xp, int) and total_xp >= 0 else sum(skills.values())
    activities_json = encode_activities(activities)
    skills_json = encode_metrics(skills)

    def latest(*criteria):
        return (
            db_session.query(PlayerStatSnapshot)
            .filter(PlayerStatSnapshot.player_id == player_id, *criteria)
            .order_by(PlayerStatSnapshot.taken_at.desc())
            .first()
        )

    newest = latest(PlayerStatSnapshot.flagged.is_(False))
    if (newest is not None and newest.source == SOURCE_PLUGIN
            and int(newest.total_xp or 0) > known_total):
        if pinned:
            carry_forward(db_session, player_id, now)
        return STALE

    last = latest(PlayerStatSnapshot.source == SOURCE_HISCORES)
    same = (last is not None and decode_skills(last.skills) == skills
            and decode_activities(last.activities) == decode_activities(activities_json))
    healed = False
    if same and last.flagged:
        trusted = latest(PlayerStatSnapshot.source == SOURCE_HISCORES,
                         PlayerStatSnapshot.flagged.is_(False))
        run_query = db_session.query(PlayerStatSnapshot).filter(
            PlayerStatSnapshot.player_id == player_id,
            PlayerStatSnapshot.source == SOURCE_HISCORES)
        if trusted is not None:
            run_query = run_query.filter(PlayerStatSnapshot.taken_at > trusted.taken_at)
        run = run_query.order_by(PlayerStatSnapshot.taken_at.asc()).all()
        if not unchanged_flag_has_held(run, now):
            return FLAGGED
        healed = True   # the same reading is written again, trusted this time
    if same and not pinned and not healed:
        return UNCHANGED
    if last is not None and last.taken_at >= now:
        return UNCHANGED

    problem = None
    if not same:
        trusted = latest(PlayerStatSnapshot.source == SOURCE_HISCORES,
                         PlayerStatSnapshot.flagged.is_(False))
        if trusted is not None:
            problem = plausibility_problem(
                decode_skills(trusted.skills), decode_activities(trusted.activities),
                trusted.taken_at, skills, decode_activities(activities_json), now)
        if problem is not None:
            # Refused before as well? An unbroken, self-consistent run of
            # refusals means the hiscores are right and our baseline is not.
            run = (
                db_session.query(PlayerStatSnapshot)
                .filter(PlayerStatSnapshot.player_id == player_id,
                        PlayerStatSnapshot.source == SOURCE_HISCORES,
                        PlayerStatSnapshot.taken_at > (trusted.taken_at if trusted is not None else now))
                .order_by(PlayerStatSnapshot.taken_at.asc())
                .all()
            )
            if run and all(r.flagged for r in run) and flagged_run_is_consistent(
                    run, skills, decode_activities(activities_json), now):
                problem = None

    # A hiscores reading is complete (every skill and boss the player is
    # ranked in), so it can carry the player's EHP and EHB with it.
    scored = efficiency_for(skills, decode_activities(activities_json),
                            account_type if isinstance(account_type, int) else None) or {}
    db_session.add(PlayerStatSnapshot(
        player_id=player_id, taken_at=now, source=SOURCE_HISCORES,
        account_type=account_type if isinstance(account_type, int) else None,
        total_xp=known_total,
        total_level=total_level if isinstance(total_level, int) and total_level > 0 else 0,
        skills=skills_json, activities=activities_json, ranks=encode_metrics(ranks),
        ehp=scored.get("ehp"), ehb=scored.get("ehb"),
        flagged=problem is not None, pinned=bool(pinned) and problem is None,
    ))
    db_session.flush()
    if problem is None:
        _changed(player_id)
    return FLAGGED if problem else WRITTEN


def pin_latest(db_session, player_id: int) -> bool:
    """Pin the player's newest usable row, so downsampling keeps it. True if
    there was one."""
    from db.models import PlayerStatSnapshot

    row = _usable(db_session, player_id).order_by(PlayerStatSnapshot.taken_at.desc()).first()
    if row is None:
        return False
    if not row.pinned:
        row.pinned = True
        db_session.flush()
    return True


# --------------------------------------------------------------------------- #
# What a player's stats were at a moment
# --------------------------------------------------------------------------- #

def values_at(db_session, player_id: int, when: datetime) -> Optional[dict]:
    """A player's stats at ``when``, from every source we have:
    ``{"skills", "activities", "taken_at", "source"}``, or None with no rows.

    The plugin and the hiscores each know things the other does not: the
    plugin has exact XP but only the bosses it has seen killed; the hiscores
    have every boss but lag until logout. XP and kill counts only ever go up,
    so the two newest rows (one per source) are merged by taking the higher
    value of each metric. ``source`` names whichever row is newer.

    One exception: where a hiscores row is NEWER than the plugin row, its
    count for a boss replaces the plugin's. The hiscores are the game's own
    record as of the last logout, so a later hiscores count that is lower
    means the plugin's was wrong, and "higher wins" kept that wrong number
    for good (9 bosses on a handful of players, 2026-12-02: a plugin count 1
    to 17 above the hiscores, days running).
    """
    from db.models import PlayerStatSnapshot

    rows = []
    for name in (SOURCE_PLUGIN, SOURCE_HISCORES, SOURCE_WOM):
        row = (
            _usable(db_session, player_id)
            .filter(PlayerStatSnapshot.source == name, PlayerStatSnapshot.taken_at <= when)
            .order_by(PlayerStatSnapshot.taken_at.desc())
            .first()
        )
        if row is not None:
            rows.append(row)
    if not rows:
        return None
    skills: Dict[str, int] = {}
    activities: Dict[str, int] = {}
    for row in rows:
        for skill, xp in decode_skills(row.skills).items():
            # A plugin row lists every skill, with 0 for one it could not
            # read: 0 is "unknown" unless nothing better exists.
            if xp > skills.get(skill, -1):
                skills[skill] = xp
        for metric, score in _activities_of(row).items():
            if score > activities.get(metric, 0):
                activities[metric] = score
    by_source = {row.source: row for row in rows}
    plugin_row, hiscores_row = by_source.get(SOURCE_PLUGIN), by_source.get(SOURCE_HISCORES)
    if plugin_row is not None and hiscores_row is not None and hiscores_row.taken_at > plugin_row.taken_at:
        for metric, score in _activities_of(hiscores_row).items():
            if counts_only_up(metric):
                activities[metric] = score
    newest = max(rows, key=lambda r: r.taken_at)
    return {"skills": skills, "activities": activities,
            "taken_at": newest.taken_at, "source": newest.source}


def _with_ranks(values: dict, rows) -> dict:
    """Add what a public reading needs on top of `values_at`: the hiscores
    ranks (only a hiscores row has them) and the account type as a string."""
    from utils.account_types import account_type_from_varbit

    ranks: Dict[str, int] = {}
    varbit = None
    for row in sorted(rows, key=lambda r: r.taken_at, reverse=True):
        if not ranks and row.source == SOURCE_HISCORES and row.ranks:
            try:
                ranks = {str(k): int(v) for k, v in json.loads(row.ranks).items()
                         if isinstance(v, (int, float))}
            except (TypeError, ValueError):
                ranks = {}
        if varbit is None and row.account_type is not None:
            varbit = int(row.account_type)
    values["ranks"] = ranks
    values["account_type"] = account_type_from_varbit(varbit)
    return values


def _merge_rows(rows) -> Optional[dict]:
    """`values_at`'s merge of one newest row per source, plus ranks and type."""
    if not rows:
        return None
    skills: Dict[str, int] = {}
    activities: Dict[str, int] = {}
    for row in rows:
        for skill, xp in decode_skills(row.skills).items():
            if xp > skills.get(skill, -1):
                skills[skill] = xp
        for metric, score in _activities_of(row).items():
            if score > activities.get(metric, 0):
                activities[metric] = score
    by_source = {row.source: row for row in rows}
    plugin_row, hiscores_row = by_source.get(SOURCE_PLUGIN), by_source.get(SOURCE_HISCORES)
    if plugin_row is not None and hiscores_row is not None and hiscores_row.taken_at > plugin_row.taken_at:
        for metric, score in _activities_of(hiscores_row).items():
            if counts_only_up(metric):
                activities[metric] = score
    newest = max(rows, key=lambda r: r.taken_at)
    return _with_ranks({"skills": skills, "activities": activities,
                        "taken_at": newest.taken_at, "source": newest.source}, rows)


def reading_at(db_session, player_id: int, when: datetime) -> Optional[dict]:
    """`values_at` plus ``ranks`` and ``account_type`` (a `utils.account_types`
    string, or None when no reading says): what a public answer is built from."""
    from db.models import PlayerStatSnapshot

    rows = []
    for name in (SOURCE_PLUGIN, SOURCE_HISCORES, SOURCE_WOM):
        row = (
            _usable(db_session, player_id)
            .filter(PlayerStatSnapshot.source == name, PlayerStatSnapshot.taken_at <= when)
            .order_by(PlayerStatSnapshot.taken_at.desc())
            .first()
        )
        if row is not None:
            rows.append(row)
    return _merge_rows(rows)


def _edge_rows(db_session, player_ids: List[int], *, newest: bool, after: Optional[datetime] = None,
               before: Optional[datetime] = None, until: Optional[datetime] = None,
               sources: Tuple[str, ...] = (SOURCE_PLUGIN, SOURCE_HISCORES, SOURCE_WOM)) -> Dict[int, list]:
    """For many players at once, one row per source: the newest (or oldest)
    usable row, optionally bounded (``after`` inclusive, ``before`` exclusive,
    ``until`` inclusive). ``{player_id: [rows]}``; three queries per 500 players."""
    from sqlalchemy import and_, func

    from db.models import PlayerStatSnapshot

    ids = sorted({int(p) for p in player_ids})
    by_player: Dict[int, list] = {}
    pick = func.max if newest else func.min
    for offset in range(0, len(ids), 500):
        chunk = ids[offset:offset + 500]
        for name in sources:
            criteria = [PlayerStatSnapshot.player_id.in_(chunk), PlayerStatSnapshot.source == name,
                        PlayerStatSnapshot.flagged.is_(False)]
            if after is not None:
                criteria.append(PlayerStatSnapshot.taken_at >= after)
            if before is not None:
                criteria.append(PlayerStatSnapshot.taken_at < before)
            if until is not None:
                criteria.append(PlayerStatSnapshot.taken_at <= until)
            edge = (
                db_session.query(PlayerStatSnapshot.player_id.label("pid"),
                                 pick(PlayerStatSnapshot.taken_at).label("at"))
                .filter(*criteria).group_by(PlayerStatSnapshot.player_id).subquery()
            )
            rows = (
                db_session.query(PlayerStatSnapshot)
                .join(edge, and_(PlayerStatSnapshot.player_id == edge.c.pid,
                                 PlayerStatSnapshot.taken_at == edge.c.at))
                .filter(PlayerStatSnapshot.source == name)
                .all()
            )
            for row in rows:
                by_player.setdefault(int(row.player_id), []).append(row)
    return by_player


#: How far back the quick pass of `readings_now` looks.
RECENT_WINDOW = timedelta(hours=36)


def readings_now(db_session, player_ids: List[int], now: Optional[datetime] = None) -> Dict[int, dict]:
    """`reading_at(now)` for many players at once, for a whole clan in one
    answer. Players with no reading are absent.

    Finding "the newest row" with no bound walks a player's whole history
    (the source and the flag are not in the index), which for a 290-member
    clan took over two seconds. Almost every newest row is recent, so the
    recent stretch is searched first and the whole history only for the
    player-and-source pairs it did not settle.
    """
    now = now or datetime.utcnow()
    recent = _edge_rows(db_session, player_ids, newest=True, after=now - RECENT_WINDOW)
    rows_by_player: Dict[int, list] = {int(pid): list(rows) for pid, rows in recent.items()}
    unsettled: Dict[str, List[int]] = {}
    for pid in {int(p) for p in player_ids}:
        have = {row.source for row in rows_by_player.get(pid, [])}
        for name in (SOURCE_PLUGIN, SOURCE_HISCORES):
            if name not in have:
                unsettled.setdefault(name, []).append(pid)
    for name, ids in unsettled.items():
        older = _edge_rows(db_session, ids, newest=True, before=now - RECENT_WINDOW, sources=(name,))
        for pid, rows in older.items():
            rows_by_player.setdefault(int(pid), []).extend(rows)
    return {pid: _merge_rows(rows) for pid, rows in rows_by_player.items() if rows}


def readings_at(db_session, player_ids: List[int], when: datetime) -> Dict[int, dict]:
    """`reading_at(when)` for many players at once: `readings_now` for a
    moment in the past. Same two passes (the 36 hours up to ``when`` first,
    the rest of history only for what that did not settle), and nothing
    taken after ``when`` is used. Players with no reading by then are absent.
    """
    recent_from = when - RECENT_WINDOW
    recent = _edge_rows(db_session, player_ids, newest=True, after=recent_from, until=when)
    rows_by_player: Dict[int, list] = {int(pid): list(rows) for pid, rows in recent.items()}
    unsettled: Dict[str, List[int]] = {}
    for pid in {int(p) for p in player_ids}:
        have = {row.source for row in rows_by_player.get(pid, [])}
        for name in (SOURCE_PLUGIN, SOURCE_HISCORES):
            if name not in have:
                unsettled.setdefault(name, []).append(pid)
    for name, ids in unsettled.items():
        older = _edge_rows(db_session, ids, newest=True, before=recent_from, sources=(name,))
        for pid, rows in older.items():
            rows_by_player.setdefault(int(pid), []).extend(rows)
    return {pid: _merge_rows(rows) for pid, rows in rows_by_player.items() if rows}


def baseline_readings(db_session, player_ids: List[int], start: datetime,
                      max_age: timedelta) -> Dict[int, dict]:
    """For many players at once, what they stood at when ``start`` arrived:
    the newest row of each source taken in ``[start - max_age, start)``,
    merged as `values_at` merges. Players with no row in that stretch are
    absent.

    The opposite choice to `first_readings_in_window`, for a period total
    rather than an event: a reading from shortly before a month opens still
    says what the player had on its first day (XP does not move while
    logged out), so a player whose next reading comes a week in is not
    robbed of that week. ``max_age`` bounds how stale a baseline may be:
    past it, play nobody recorded (another client, no hiscores read) would
    be credited to the period.
    """
    rows = _edge_rows(db_session, player_ids, newest=True, after=start - max_age, before=start)
    return {pid: _merge_rows(found) for pid, found in rows.items() if found}


def first_readings_in_window(db_session, player_ids: List[int], start: datetime,
                             end: datetime) -> Dict[int, dict]:
    """For many players at once, each one's reading at the moment of their
    first row inside ``[start, end]``: the whole picture then (that row, plus
    what the other sources last said before the window), which is what
    `readings_between` gives as its first entry and what a Wise Old Man
    snapshot is. Players with no row in the window are absent.

    Not `first_values_in_window`, which deliberately uses nothing from before
    the window and so knows only what the in-window rows carry: right for
    scoring an event, wrong for a public "gained" answer, where a boss the
    first in-window row does not mention would start from nothing and report
    the player's whole kill count as gained.
    """
    firsts = _edge_rows(db_session, player_ids, newest=False, after=start, until=end)
    if not firsts:
        return {}
    priors = _edge_rows(db_session, list(firsts), newest=True, before=start)
    out: Dict[int, dict] = {}
    for pid, rows in firsts.items():
        opening = min(rows, key=lambda r: r.taken_at)
        state = {row.source: row for row in priors.get(pid, [])}
        state[opening.source] = opening
        merged = _merge_rows(list(state.values()))
        merged["taken_at"], merged["source"] = opening.taken_at, opening.source
        out[pid] = merged
    return out


#: Most rows read for one player's history in one request.
HISTORY_ROW_LIMIT = 4000


def readings_between(db_session, player_id: int, start: datetime, end: datetime,
                     row_limit: int = HISTORY_ROW_LIMIT) -> List[dict]:
    """A player's reading at every moment one was stored in ``[start, end]``,
    oldest first: each is the whole picture at that moment (`reading_at`),
    not just the row written then.

    Folded in memory from the rows in the window plus the newest row of each
    source before it, so it costs four queries whatever the length. Only the
    newest ``row_limit`` rows in the window are read; an older stretch of a
    very long window is simply not returned.
    """
    from db.models import PlayerStatSnapshot

    state = {}
    for name in (SOURCE_PLUGIN, SOURCE_HISCORES, SOURCE_WOM):
        row = (
            _usable(db_session, player_id)
            .filter(PlayerStatSnapshot.source == name, PlayerStatSnapshot.taken_at < start)
            .order_by(PlayerStatSnapshot.taken_at.desc())
            .first()
        )
        if row is not None:
            state[name] = row
    rows = (
        _usable(db_session, player_id)
        .filter(PlayerStatSnapshot.taken_at >= start, PlayerStatSnapshot.taken_at <= end)
        .order_by(PlayerStatSnapshot.taken_at.desc())
        .limit(int(row_limit))
        .all()
    )
    out: List[dict] = []
    for row in reversed(rows):
        state[row.source] = row
        merged = _merge_rows(list(state.values()))
        merged["taken_at"], merged["source"] = row.taken_at, row.source
        if out and out[-1]["taken_at"] == row.taken_at:
            out[-1] = merged
        else:
            out.append(merged)
    return out


def first_values_in_window(db_session, player_id: int, start: datetime, end: datetime) -> Optional[dict]:
    """A player's stats at the start of a window, the way Wise Old Man reads
    it: from the first reading taken INSIDE ``[start, end]``, shaped like
    `values_at` (``taken_at`` is that first reading's time).

    Nothing from before the window is used. A reading from before it cannot
    say what happened between then and the window opening, and counting that
    would let XP earned before an event be credited to it. The cost is the
    other way round and small: what a player gains between the window opening
    and their first reading in it is not counted. The poller keeps that gap
    short by taking a reading for every participant as an event starts.

    Each source's first reading in the window is used, and for each metric
    the earlier of them that knows it: a plugin row has exact XP but only
    some bosses, a hiscores row has every boss.
    """
    from db.models import PlayerStatSnapshot

    firsts = []
    for name in (SOURCE_PLUGIN, SOURCE_HISCORES, SOURCE_WOM):
        row = (
            _usable(db_session, player_id)
            .filter(PlayerStatSnapshot.source == name, PlayerStatSnapshot.taken_at >= start,
                    PlayerStatSnapshot.taken_at <= end)
            .order_by(PlayerStatSnapshot.taken_at.asc())
            .first()
        )
        if row is not None:
            firsts.append(row)
    if not firsts:
        return None
    firsts.sort(key=lambda r: r.taken_at)
    skills: Dict[str, int] = {}
    activities: Dict[str, int] = {}
    for row in firsts:
        for skill, xp in decode_skills(row.skills).items():
            # A plugin row lists every skill and writes 0 for one it could
            # not read; let a later reading that does know it fill that in.
            if skill not in skills or (skills[skill] == 0 and xp > 0):
                skills[skill] = xp
        for metric, score in _activities_of(row).items():
            activities.setdefault(metric, score)
    _raise_to_earlier_hiscores(db_session, player_id, firsts[0].taken_at, activities)
    return {"skills": skills, "activities": activities,
            "taken_at": firsts[0].taken_at, "source": firsts[0].source}


def _raise_to_earlier_hiscores(db_session, player_id: int, when: datetime,
                               activities: Dict[str, int]) -> None:
    """Lift opening kill counts that are provably too low, in place.

    The client's stored kill count for a boss the player has not killed in a
    while can sit far below the real one (a plugin row said Zulrah 44 while
    the hiscores said 77, 2026-12-18). Taken as a window's opening value, the
    next hiscores reading then counts the whole difference as kills made in
    the window. A hiscores reading taken at or before ``when`` is a floor on
    the real count at every reading after it, because counts only go up, so
    an opening below it is raised to it. This only ever lowers a gain. Metrics
    with no opening value are not added: a reading from before the window
    must never become a baseline (see `first_values_in_window`).
    """
    if not activities:
        return
    try:
        from db.models import PlayerStatSnapshot

        floor_row = (
            _usable(db_session, player_id)
            .filter(PlayerStatSnapshot.source == SOURCE_HISCORES,
                    PlayerStatSnapshot.taken_at <= when)
            .order_by(PlayerStatSnapshot.taken_at.desc())
            .first()
        )
    except Exception:
        return
    if floor_row is None:
        return
    for metric, floor in decode_activities(floor_row.activities).items():
        if metric in activities and counts_only_up(metric) and floor > activities[metric]:
            activities[metric] = floor


def carry_forward(db_session, player_id: int, now: datetime, *, pinned: bool = True) -> bool:
    """Write a row at ``now`` repeating the player's newest plugin reading.

    For the moment an event starts or ends: the plugin already has this
    player's exact numbers, so no hiscores request is needed, but the window
    still needs a reading of its own inside it (`first_values_in_window`).
    True if a row was written. The caller commits.
    """
    from db.models import PlayerStatSnapshot

    now = now.replace(microsecond=0)
    latest = (
        _usable(db_session, player_id)
        .filter(PlayerStatSnapshot.source == SOURCE_PLUGIN)
        .order_by(PlayerStatSnapshot.taken_at.desc())
        .first()
    )
    if latest is None or latest.taken_at >= now:
        if latest is not None and pinned and not latest.pinned:
            latest.pinned = True
            db_session.flush()
        return latest is not None
    db_session.add(PlayerStatSnapshot(
        player_id=player_id, taken_at=now, source=SOURCE_PLUGIN,
        account_type=latest.account_type, total_xp=latest.total_xp, total_level=latest.total_level,
        skills=latest.skills, activities=latest.activities, ranks=latest.ranks,
        ehp=latest.ehp, ehb=latest.ehb, flagged=False, pinned=bool(pinned)))
    db_session.flush()
    return True


def efficiency_for(skills: Mapping[str, int], activities: Mapping[str, int],
                   account_varbit: Optional[int] = None) -> Optional[dict]:
    """EHP and EHB for a set of stats (`utils.efficiency`), or None if the
    rate tables cannot be read. ``account_varbit`` is ``player_state.account_type``."""
    try:
        from utils import efficiency
        from utils.account_types import account_type_from_varbit

        return efficiency.player_efficiency(
            efficiency.from_our_skills(skills), activities,
            account_type=account_type_from_varbit(account_varbit))
    except Exception:
        return None
