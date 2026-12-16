"""Monthly / annual recap ("Wrapped") computation.

Builds the card payload for one subject over one period and persists it to
``recap_snapshots``. Rendering, Discord delivery and the web pages all read the
stored snapshot rather than recomputing — the snapshot *is* the artifact.

Design notes that are load-bearing, all measured on production:

**Never filter by ``partition =``.** Both ``drops`` and the two hourly rollups
have an index on ``player_id`` and a separate one on ``partition``, and no
composite of the two. A ``partition = :p`` equality therefore degrades to a
``ref`` on ``player_id`` alone — the player's entire lifetime — or worse, an
index merge against the whole month across every player. Measured on ``drops``:
4.9 s for ``partition = … AND player_id = …`` versus 56 ms for the equivalent
``date_added`` range. On the rollups the estimate drops from ~48,000 rows to
~520 for the same month. Every query here ranges on the date column, and the
``drops`` reads pin ``ix_drops_player_id_date_added`` explicitly, following
``web_api/routes/profiles.py:_month_npc_boxes`` which learned this the hard way
(the 2026-07-15 read-timeout incident).

**A year is not a query.** One player-year against ``drops`` measures 6.1 s, so
``compute_year`` folds the twelve stored monthly snapshots and never touches
``drops`` at all. That is the whole reason monthly snapshots are persisted
rather than cached.

**Redis owns the headline number.** ``player:{id}:{YYYYMM}:total_loot`` and the
monthly leaderboards are what the player already sees on the site, and they
persist with no TTL back to 202410. The rollups are used for *composition* (top
items, top bosses, activity histograms) but not for the headline total, so a
recap can never disagree with the leaderboard it links to. Both numbers are kept
in the payload so any drift is visible rather than silent.

**Hidden players.** The rollups do not filter hidden drops — ``services/badges``
had to solve the same problem with ``_visible_player_ids``. Group aggregates
here exclude ``hidden_player_ids()``.

``date_hour`` is ``VARCHAR(13)`` ``'YYYY-MM-DD-HH'``, zero-padded, so a
lexicographic ``BETWEEN`` is chronological — the same property
``lootboard/timeframe.py`` relies on.
"""
from __future__ import annotations

import json
from calendar import monthrange
from datetime import datetime
from typing import Iterable, Optional

from sqlalchemy import bindparam, text

from db.models.recap import (
    RECAP_SCHEMA_VERSION,
    SCOPE_GROUP,
    SCOPE_PLAYER,
    RecapSnapshot,
)

# How many entries each "top N" card carries. Generous enough that the design
# pass can choose how many to show without a recompute.
TOP_N = 10

# Subjects below this many drops in the period get no recap at all. An empty
# card is worse than no card — PlayStation's Wrap-Up gates on 10+ hours played
# for the same reason.
MIN_DROPS_FOR_RECAP = 25

# Every roster read here expands to ``player_id IN (...)``. Jagex caps a clan at
# 500 members, and the largest real group tracked is 505, so this ceiling only
# ever catches the synthetic groups (group 2 holds every tracked player, ~15.8k)
# — where the expanded IN list read-timeouts rather than returning. Skipping
# loudly beats melting a connection for a "group" nobody wants a recap for.
MAX_ROSTER_FOR_RECAP = 1500

# What the ``activity`` histograms count — see `activity_histograms`. Stamped
# on every payload as ``activity.weight``. Snapshots without it predate the
# change and are GP-weighted; nothing may mix or display those as activity.
ACTIVITY_WEIGHT = "active_hours"

# A clan's per-card item floor, set under Recaps in the group settings (empty or
# 0 = count every item). Same rule as the lootboard's "Hide items below minimum
# value" (lootboard/generator.get_drops_for_group): a member's month of an item
# counts only when its average value per item, total_value // quantity, reaches
# the floor. Group cards only; a player card is not one clan's to filter.
ITEM_FLOOR_KEY = "recap_minimum_item_value"


class RosterTooLarge(RuntimeError):
    """Raised instead of issuing a query that would read-timeout. Callers skip
    the subject; they should not retry."""


# --------------------------------------------------------------------------- #
# Period handling
#
# 'YYYY-MM' for a month, 'YYYY' for a year. Both sort chronologically as
# strings, and the length tells them apart, so no separate kind column exists.
# --------------------------------------------------------------------------- #
def month_period(partition: int) -> str:
    """``202607`` -> ``'2026-07'``."""
    p = int(partition)
    return f"{p // 100:04d}-{p % 100:02d}"


def period_partition(period: str) -> int:
    """``'2026-07'`` -> ``202607``. Raises for a year period."""
    if not is_month_period(period):
        raise ValueError(f"not a month period: {period!r}")
    year, month = period.split("-")
    return int(year) * 100 + int(month)


def is_month_period(period: str) -> bool:
    return len(period) == 7 and period[4] == "-"


def is_year_period(period: str) -> bool:
    return len(period) == 4 and period.isdigit()


def year_months(year: int) -> list[str]:
    """The twelve month periods of a calendar year, in order."""
    return [f"{int(year):04d}-{m:02d}" for m in range(1, 13)]


def month_bounds(period: str) -> tuple[str, str]:
    """Half-open ``[start, end)`` datetime strings for a ``drops.date_added``
    range. Half-open rather than BETWEEN so a drop at 23:59:59.999 on the last
    day of the month lands in exactly one period."""
    partition = period_partition(period)
    year, month = partition // 100, partition % 100
    end_year, end_month = (year + 1, 1) if month == 12 else (year, month + 1)
    return (
        f"{year:04d}-{month:02d}-01 00:00:00",
        f"{end_year:04d}-{end_month:02d}-01 00:00:00",
    )


def month_hour_bounds(period: str) -> tuple[str, str]:
    """Inclusive ``date_hour`` bounds for the rollups. Inclusive (not half-open)
    because ``date_hour`` is an hour bucket, not an instant — the last bucket of
    the month is ``…-23`` and must be included."""
    partition = period_partition(period)
    year, month = partition // 100, partition % 100
    last_day = monthrange(year, month)[1]
    return f"{year:04d}-{month:02d}-01-00", f"{year:04d}-{month:02d}-{last_day:02d}-23"


def previous_month_period(period: str) -> str:
    partition = period_partition(period)
    year, month = partition // 100, partition % 100
    return f"{year - 1:04d}-12" if month == 1 else f"{year:04d}-{month - 1:02d}"


def period_closed(period: str, now: Optional[datetime] = None) -> bool:
    """Whether the period has finished. Mirrors ``services/badges._period_closed``:
    a pure token comparison, so it needs no clock arithmetic. Publishing a
    partial month is the one mistake a recap cannot walk back."""
    now = now or datetime.now()
    if is_year_period(period):
        return int(period) < now.year
    return period < month_period(now.year * 100 + now.month)


# --------------------------------------------------------------------------- #
# Redis reads (headline totals + ranks)
# --------------------------------------------------------------------------- #
def _redis_totals(player_ids: list[int], partition: int) -> dict[int, int]:
    """``{player_id: gp}`` for the month, batched.

    ``web_api.common`` is imported lazily and only ever as a leaf helper — it
    pulls Quart, and this module runs inside the bot. Same pattern as
    ``services/event_board.py``'s ``web_api.event_prizes`` import.
    """
    if not player_ids:
        return {}
    try:
        from web_api.common import player_month_totals

        return player_month_totals(player_ids, partition)
    except Exception:
        return {}


def _player_rank(player_id: int, partition: int) -> tuple[Optional[int], Optional[int]]:
    """``(rank, ranked_players)`` on the global monthly board, 1-based."""
    try:
        from web_api.common import _rc, leaderboard_key, player_global_rank

        conn = _rc()
        total = int(conn.zcard(leaderboard_key(partition))) if conn else None
        return player_global_rank(player_id, partition), total
    except Exception:
        return None, None


# How long one game mode's ranked board is reused. A batch run generates
# thousands of player cards against the same closed month, so each mode's
# board is built once per run rather than once per card.
_MODE_BOARD_TTL = 300.0


def _player_account_type(player_id: int) -> Optional[str]:
    """The player's current game mode, or None if it has never been synced."""
    try:
        from web_api.common import player_account_types

        return player_account_types().get(int(player_id))
    except Exception:
        return None


def _mode_board(partition: int, mode: str) -> Optional[list[int]]:
    """Player ids on the monthly board who share ``mode``, best first.

    Same narrowing as the public ``?account_type=`` board
    (web_api/routes/leaderboards.py): hidden players drop out before ranking,
    so the card's number matches what the player sees on that board.
    """
    try:
        from web_api.common import (
            _rc, cache_get, cache_set, decode_member, hidden_player_ids,
            leaderboard_key, player_account_types,
        )

        cache_key = f"recap:mode_board:{partition}:{mode}"
        board = cache_get(cache_key, _MODE_BOARD_TTL)
        if board is not None:
            return board
        conn = _rc()
        if conn is None:
            return None
        types = player_account_types()
        if not types:
            return None
        hidden = hidden_player_ids()
        board = []
        for member_raw in conn.zrevrange(leaderboard_key(partition), 0, -1):
            pid = decode_member(member_raw)
            if pid is None or pid in hidden or types.get(pid) != mode:
                continue
            board.append(pid)
        cache_set(cache_key, board)
        return board
    except Exception:
        return None


def _player_mode_rank(
    player_id: int, partition: int, mode: str
) -> tuple[Optional[int], Optional[int]]:
    """``(rank, ranked_players)`` among players of one game mode, 1-based."""
    board = _mode_board(partition, mode)
    if not board:
        return None, None
    try:
        return board.index(int(player_id)) + 1, len(board)
    except ValueError:
        return None, len(board)


# Groups that exist on the leaderboard but are not clans anyone competes with:
# 0/1 are internal, and 2 ("DropTracker.io") is the global group every tracked
# player belongs to. Mirrors the filter in web_api/routes/leaderboards.py
# (`_read_group_totals_precomputed`), which is what the public board shows.
SYSTEM_GROUP_IDS = (0, 1, 2)


def _group_rank(
    group_id: int, partition: int
) -> tuple[Optional[int], Optional[int], Optional[int]]:
    """``(rank, ranked_groups, board_loot)`` from ``gleaderboard:{partition}``.

    Two caveats, both of which the payload surfaces rather than hides.

    *Coverage.* ``(None, None, None)`` before 202511 — that board is only
    written for the *current* partition, so no historical rows exist. It is also
    missing any group the lootboard hasn't rendered, so ~11 of 161 eligible
    groups legitimately have no rank. The loot total is unaffected: it is summed
    from member keys, which do persist back to 202410.

    *Scope.* The board is written by ``lootboard/generator.py``, which resolves
    a group's roster from **WOM** (``fetch_group_members``), whereas this
    module and the website's ``/groups/{id}`` page both use
    ``user_group_association``. Those populations diverge — historical members
    keep their association row after leaving the clan — so the board score and
    our summed total disagree, measured at ~13% for one 269-member clan. The
    rank is still the right rank (every group is measured the same way), but it
    is not derived from the same number we display. ``board_loot`` is returned
    so the card can show its provenance instead of implying one produced the
    other.
    """
    try:
        from web_api.common import _rc, group_totals_key

        conn = _rc()
        if conn is None:
            return None, None, None
        key = group_totals_key(partition)
        rank = conn.zrevrank(key, group_id)
        if rank is None:
            return None, None, None
        score = conn.zscore(key, group_id)

        # The board carries the system groups, and group 2 ("DropTracker.io")
        # holds every tracked player, so its score is an order of magnitude
        # above any real clan and sits at the top of the set permanently.
        # Counting it pushed EVERY clan down exactly one place: August's
        # top clan read "#2 of 284" on its own card while the site's own
        # leaderboard called it #1. web_api/routes/leaderboards.py has always
        # dropped these ids (`gid in (0, 2)`) and this is the same rule.
        #
        # Ranks are compared via zrevrank rather than scores so Redis's own
        # ordering decides, leaving no tie-break for this code to get wrong.
        above = 0
        present = 0
        for system_id in SYSTEM_GROUP_IDS:
            if int(system_id) == int(group_id):
                continue
            system_rank = conn.zrevrank(key, system_id)
            if system_rank is None:
                continue
            present += 1
            if int(system_rank) < int(rank):
                above += 1

        return (
            int(rank) + 1 - above,
            int(conn.zcard(key)) - present,
            int(score) if score is not None else None,
        )
    except Exception:
        return None, None, None


# --------------------------------------------------------------------------- #
# EHB (harvested from WOM, cached per month)
# --------------------------------------------------------------------------- #
def _ehb_gains(session, player_ids: list[int], period: str) -> dict[int, float]:
    """``{player_id: ehb gained}`` for the month, from ``recap_wom_gains``.

    Read-only and fail-soft, like every other source here: ``services.recap_ehb``
    fills the table ahead of a generation run, and a subject it hasn't reached
    yet simply has no EHB on their card. Computing this inline is not an option —
    it would put an external API call on a synchronous path that a web request
    waits on.

    A missing row means *unknown*, not zero, which is why callers check
    membership rather than reading a default.
    """
    if not player_ids:
        return {}
    try:
        from services.recap_ehb import stored_gains

        return stored_gains(session, player_ids, period)
    except Exception:
        return {}


def _apply_ehb(totals: dict, current: dict, previous: dict,
               player_ids: list[int]) -> None:
    """Put ``ehb`` (and its month-ago baseline) on a totals dict, or nothing.

    Scoped to ``player_ids`` on both sides, so a clan's comparison is its
    *current* roster measured across two months rather than two different sets
    of people — the same choice ``rank.previous_loot`` makes, and for the same
    reason: a member who left is not a decline in the clan's bossing.

    Within a harvested subject, a member with no row genuinely gained nothing
    (WOM omits members with no snapshot in the window), so they count as zero.
    But if *nothing* was harvested the stat is unknown, and an unknown stat is
    left off the card rather than reported as zero.
    """
    if not current:
        return
    totals["ehb"] = round(sum(current.get(pid, 0.0) for pid in player_ids), 1)
    if previous:
        totals["previous_ehb"] = round(
            sum(previous.get(pid, 0.0) for pid in player_ids), 1
        )


# --------------------------------------------------------------------------- #
# Rollup reads — composition (top items, top bosses, activity)
# --------------------------------------------------------------------------- #
def passes_item_floor(quantity, loot, floor: int) -> bool:
    """Whether one member's month of one item counts under ``floor``.

    The lootboard's rule exactly: the average value per item, not the stack's
    total, so 15M coins never pass a 1M floor and a 1.2M item always does.
    """
    if not floor:
        return True
    quantity = int(quantity or 0)
    if quantity <= 0:
        return False
    return int(loot or 0) // quantity >= floor


def _item_player_rows(session, player_ids: list[int], period: str) -> list:
    """``(item_id, item_name, player_id, qty, loot, drops)`` per member per item."""
    lo, hi = month_hour_bounds(period)
    return session.execute(
        text(
            "SELECT r.item_id, i.item_name, r.player_id, "
            "       SUM(r.quantity) AS qty, SUM(r.total_value) AS loot, "
            "       SUM(r.drop_count) AS drops "
            "FROM player_item_hourly_totals r "
            "LEFT JOIN items i ON i.item_id = r.item_id "
            "WHERE r.player_id IN :pids AND r.date_hour BETWEEN :lo AND :hi "
            "GROUP BY r.item_id, i.item_name, r.player_id"
        ).bindparams(bindparam("pids", expanding=True)),
        {"pids": player_ids, "lo": lo, "hi": hi},
    ).fetchall()


def _floored_player_loot(rows, floor: int) -> dict[int, int]:
    """Each member's loot from the items that pass ``floor``."""
    totals: dict[int, int] = {}
    for item_id, _name, player_id, qty, loot, _drops in rows:
        if item_id is None or player_id is None:
            continue
        if passes_item_floor(qty, loot, floor):
            totals[int(player_id)] = totals.get(int(player_id), 0) + int(loot or 0)
    return totals


def _item_rollup(session, player_ids: list[int], period: str, item_floor: int = 0) -> dict:
    """Totals, top items and the activity histograms, in two ranged reads.

    The hour-of-day and day-of-week histograms come out of the same index range
    as the totals, so they are effectively free: ``date_hour`` carries both
    (``RIGHT(...,2)`` is the hour, the date prefix gives the weekday).

    The item read groups by ``(item_id, player_id)`` rather than ``item_id``
    alone so each item can name **who received it** — the rollup already carries
    ``player_id``, so attribution costs one extra grouping column on a read that
    was happening anyway (measured 0.3s for a 269-member clan month). Folding to
    per-item totals then happens in Python, which also yields the receiver count
    for free.

    With ``item_floor`` set, (item, member) rows below it are dropped before the
    fold, so every figure here (loot, drops, unique items, top items) counts only
    what passes. ``all_drops`` is the unfiltered count, for the activity floor:
    a clan that played all month must not lose its card because few drops were
    big. ``player_loot`` and ``kept_pairs`` feed the member ranking and the
    floored boss read.
    """
    if not player_ids:
        return {
            "loot": 0, "drops": 0, "unique_items": 0, "all_drops": 0,
            "top_items": [], "by_hour": [0] * 24, "by_weekday": [0] * 7,
            "player_loot": {}, "kept_pairs": set(),
        }
    rows = _item_player_rows(session, player_ids, period)
    all_drops = sum(int(r[5] or 0) for r in rows if r[0] is not None)
    if item_floor:
        rows = [r for r in rows if passes_item_floor(r[3], r[4], item_floor)]
    kept_pairs = {(int(r[0]), int(r[2])) for r in rows if r[0] is not None and r[2] is not None}

    activity = activity_histograms(session, player_ids, period)

    # Fold the per-(item, player) rows into per-item totals, tracking who
    # received the most of each by value.
    merged: dict[int, dict] = {}
    for item_id, name, player_id, qty, loot, drops in rows:
        if item_id is None:
            continue
        entry = merged.setdefault(
            int(item_id),
            {
                "item_id": int(item_id),
                "name": name or f"Item {item_id}",
                "quantity": 0,
                "loot": 0,
                "drops": 0,
                "receivers": 0,
                "_top_pid": None,
                "_top_loot": -1,
            },
        )
        loot = int(loot or 0)
        entry["quantity"] += int(qty or 0)
        entry["loot"] += loot
        entry["drops"] += int(drops or 0)
        entry["receivers"] += 1
        if player_id is not None and loot > entry["_top_loot"]:
            entry["_top_loot"] = loot
            entry["_top_pid"] = int(player_id)

    items = sorted(merged.values(), key=lambda x: x["loot"], reverse=True)
    top = items[:TOP_N]

    # Names only for what's actually displayed — resolving every receiver of
    # every item in the month would be a much larger lookup for no benefit.
    names = _player_names(session, [i["_top_pid"] for i in top if i["_top_pid"]])
    for entry in items:
        pid = entry.pop("_top_pid")
        entry.pop("_top_loot")
        if pid and pid in names:
            entry["receiver"] = {"player_id": pid, "name": names[pid]}

    return {
        "loot": sum(i["loot"] for i in items),
        "drops": sum(i["drops"] for i in items),
        "unique_items": len(items),
        "all_drops": all_drops,
        "top_items": top,
        "by_hour": activity["by_hour"],
        "by_weekday": activity["by_weekday"],
        "player_loot": _floored_player_loot(rows, 0),
        "kept_pairs": kept_pairs,
    }


def activity_histograms(session, player_ids: list[int], period: str) -> dict:
    """When the subject plays: hour-of-day and day-of-week histograms.

    The unit is the **active hour** — one distinct ``(player_id, date_hour)``
    cell of the rollup, i.e. one player who received at least one drop in that
    clock hour. So ``by_hour[h]`` is how many days (member-days, for a group)
    someone was looting at ``h``:00 UTC, and ``by_weekday[d]`` is how many hours
    were spent looting on that weekday.

    These used to be weighted by GP, which made "Prime time" the hour the
    biggest drop landed rather than when anyone plays — a single 4.5M clue at
    04:25 decided a month that was otherwise played in the evenings (bug report
    #191). Counting cells means every hour of play counts the same whatever it
    paid out. ``ACTIVITY_WEIGHT`` is stamped on the payload so a reader can tell
    these apart from the GP-weighted ones in older snapshots.
    """
    if not player_ids:
        return {"by_hour": [0] * 24, "by_weekday": [0] * 7}
    lo, hi = month_hour_bounds(period)
    hist = session.execute(
        text(
            # DAYOFWEEK is 1=Sunday..7=Saturday; normalised to 0=Monday below so
            # the payload matches how the card will read left-to-right. Every
            # date_hour falls in exactly one (hh, dw) group, so the per-group
            # distinct counts sum without double-counting.
            "SELECT RIGHT(date_hour, 2) AS hh, "
            "       DAYOFWEEK(STR_TO_DATE(LEFT(date_hour, 10), '%Y-%m-%d')) AS dw, "
            "       COUNT(DISTINCT player_id, date_hour) AS active "
            "FROM player_item_hourly_totals "
            "WHERE player_id IN :pids AND date_hour BETWEEN :lo AND :hi "
            "GROUP BY hh, dw"
        ).bindparams(bindparam("pids", expanding=True)),
        {"pids": player_ids, "lo": lo, "hi": hi},
    ).fetchall()

    by_hour = [0] * 24
    by_weekday = [0] * 7
    for hh, dw, active in hist:
        active = int(active or 0)
        try:
            by_hour[int(hh)] += active
            by_weekday[(int(dw) + 5) % 7] += active  # 1=Sun -> index 6, 2=Mon -> 0
        except (TypeError, ValueError, IndexError):
            continue
    return {"by_hour": by_hour, "by_weekday": by_weekday}


def _npc_coverage(session, period: str) -> bool:
    """Whether ``player_npc_hourly_totals`` has been built for this month.

    It has not been, for most of history: the tailer only landed 2026-07-08 and
    the backfill covered 202410-202508 before stopping, leaving **202509 through
    202606 with no rows at all**. A recap for one of those months would
    otherwise report "0 bosses" as though the player killed nothing, which is
    the precise failure the whole feature has to avoid — a number nobody can
    trust poisons every other number on the card.

    So coverage is probed once per period and the NPC cards are omitted rather
    than zeroed. Running ``python -m scripts.backfill_npc_hourly_totals
    --from 202509`` closes the gap and the cards light up with no code change.
    """
    row = session.execute(
        text(
            "SELECT 1 FROM player_npc_hourly_totals "
            "WHERE `partition` = :p LIMIT 1"
        ),
        {"p": period_partition(period)},
    ).first()
    return row is not None


def _npc_rollup(session, player_ids: list[int], period: str) -> dict:
    if not player_ids:
        return {"unique_npcs": 0, "top_npcs": [], "available": True}
    if not _npc_coverage(session, period):
        return {"unique_npcs": None, "top_npcs": [], "available": False}
    lo, hi = month_hour_bounds(period)
    rows = session.execute(
        text(
            "SELECT r.npc_id, n.npc_name, SUM(r.total_value) AS loot, "
            "       SUM(r.drop_count) AS drops "
            "FROM player_npc_hourly_totals r "
            "LEFT JOIN npc_list n ON n.npc_id = r.npc_id "
            "WHERE r.player_id IN :pids AND r.date_hour BETWEEN :lo AND :hi "
            "GROUP BY r.npc_id, n.npc_name"
        ).bindparams(bindparam("pids", expanding=True)),
        {"pids": player_ids, "lo": lo, "hi": hi},
    ).fetchall()
    npcs = [
        {
            "npc_id": int(npc_id),
            "name": name or f"NPC {npc_id}",
            "loot": int(loot or 0),
            "drops": int(drops or 0),
        }
        for npc_id, name, loot, drops in rows
        if npc_id is not None
    ]
    npcs.sort(key=lambda x: x["loot"], reverse=True)
    return {"unique_npcs": len(npcs), "top_npcs": npcs[:TOP_N], "available": True}


def _floored_npc_rollup(session, kept_pairs: set, period: str) -> dict:
    """Top bosses counting only the items that passed the clan's item floor.

    ``player_npc_hourly_totals`` has no item dimension, so a floored boss total
    has to come from ``drops``. The read is narrowed to the members and items in
    ``kept_pairs`` (the (item, member) pairs the floored item rollup kept), then
    filtered to exactly those pairs here, so the boss totals add up to the same
    loot as the item list. Narrowing is what makes it cheap: the whole roster's
    month measured 5.8s (group 97) and 13s (group 14) under load, the narrowed
    read 0.3s and 1.0s.
    """
    if not kept_pairs:
        return {"unique_npcs": 0, "top_npcs": [], "available": True}
    start, end = month_bounds(period)
    rows = session.execute(
        text(
            "SELECT d.npc_id, n.npc_name, d.item_id, d.player_id, "
            "       SUM(d.value * d.quantity) AS loot, COUNT(*) AS drops "
            "FROM drops d FORCE INDEX (ix_drops_player_id_date_added) "
            "LEFT JOIN npc_list n ON n.npc_id = d.npc_id "
            "WHERE d.player_id IN :pids "
            "  AND d.date_added >= :start AND d.date_added < :end "
            "  AND d.hidden = 0 AND d.item_id IN :items "
            "GROUP BY d.npc_id, n.npc_name, d.item_id, d.player_id"
        ).bindparams(
            bindparam("pids", expanding=True), bindparam("items", expanding=True)
        ),
        {
            "pids": sorted({pid for _, pid in kept_pairs}),
            "items": sorted({iid for iid, _ in kept_pairs}),
            "start": start,
            "end": end,
        },
    ).fetchall()
    merged: dict[int, dict] = {}
    for npc_id, name, item_id, player_id, loot, drops in rows:
        if npc_id is None or (item_id, player_id) not in kept_pairs:
            continue
        entry = merged.setdefault(
            int(npc_id),
            {"npc_id": int(npc_id), "name": name or f"NPC {npc_id}", "loot": 0, "drops": 0},
        )
        entry["loot"] += int(loot or 0)
        entry["drops"] += int(drops or 0)
    npcs = sorted(merged.values(), key=lambda x: x["loot"], reverse=True)
    return {"unique_npcs": len(npcs), "top_npcs": npcs[:TOP_N], "available": True}


# --------------------------------------------------------------------------- #
# `drops` reads — the one source that carries a single row's identity
# --------------------------------------------------------------------------- #
# Where submission screenshots live on disk, and where nginx serves them from.
# Both halves are copied from ``utils/download.py``, which owns the convention.
_UPLOAD_DIR_MARKER = "/static/assets/img/"
_UPLOAD_URL_BASE = "https://www.droptracker.io/img/"


def _public_image_url(raw: Optional[str]) -> Optional[str]:
    """A screenshot URL a browser can actually fetch, or None.

    ``drops.image_url`` is not consistently a URL: some rows carry the on-disk
    path the file was written to (``/store/droptracker/disc/static/assets/img/
    user-upload/...``) instead of the address it's served at. Rendered as-is
    that's an ``<img>`` pointing at a filesystem path, which draws a broken-image
    box on the poster — strictly worse than the blank the layout already handles,
    because a card that shows its own plumbing failing discredits the numbers
    beside it.

    Absolute http(s) values pass through. A local path is mapped onto the public
    prefix. Anything else is dropped, on the same omit-never-zero principle as
    the rest of the card: no proof beats broken proof.
    """
    if not raw:
        return None
    url = raw.strip()
    if not url:
        return None
    if url.startswith(("http://", "https://")):
        return url
    marker = url.find(_UPLOAD_DIR_MARKER)
    if marker != -1:
        return _UPLOAD_URL_BASE + url[marker + len(_UPLOAD_DIR_MARKER):].lstrip("/")
    # Already site-relative ("/img/..."), which the site and the capture page
    # both resolve same-origin — but the snapshot is an archive that may be
    # rendered elsewhere, so store it absolute.
    if url.startswith("/img/"):
        return _UPLOAD_URL_BASE + url[len("/img/"):]
    return None


def _biggest_drop(
    session, player_ids: list[int], period: str, item_floor: int = 0
) -> Optional[dict]:
    """The period's single largest drop, with the evidence attached.

    Only ``drops`` can answer this: no rollup carries a single-row maximum, and
    ``image_url``/``drop_id``/``kill_count`` exist nowhere else. Capturing
    ``image_url`` into the snapshot matters — ``droptracker-prune-images.timer``
    deletes screenshots that are over 30 days old and worth under 1M GP, so a
    recap that resolved the image lazily would go blank over time. Capturing the
    URL is only half of it: the prune script reads these payloads back and skips
    the files they name, because a captured URL to a deleted file is just as
    blank. Both halves are load-bearing — see
    ``scripts/prune_drop_images.recap_protected_paths``.

    ``kill_count`` is populated from web76a onward and is NULL for everything
    before it, and for sources that don't report one.

    ``item_floor`` is checked per drop (``d.value`` is the value of one item),
    so a stack of 15M coins can't win a card that only counts 1M+ items.
    """
    if not player_ids:
        return None
    start, end = month_bounds(period)
    floor_sql = "  AND d.value >= :floor " if item_floor else ""
    row = session.execute(
        text(
            "SELECT d.drop_id, d.player_id, p.player_name, d.item_id, i.item_name, "
            "       d.npc_id, n.npc_name, d.value, d.quantity, "
            "       d.value * d.quantity AS total_value, d.date_added, "
            "       d.image_url, d.kill_count "
            "FROM drops d FORCE INDEX (ix_drops_player_id_date_added) "
            "LEFT JOIN items i ON i.item_id = d.item_id "
            "LEFT JOIN npc_list n ON n.npc_id = d.npc_id "
            "LEFT JOIN players p ON p.player_id = d.player_id "
            "WHERE d.player_id IN :pids "
            "  AND d.date_added >= :start AND d.date_added < :end "
            "  AND d.hidden = 0 "
            + floor_sql
            + "ORDER BY total_value DESC LIMIT 1"
        ).bindparams(bindparam("pids", expanding=True)),
        {"pids": player_ids, "start": start, "end": end, "floor": int(item_floor or 0)},
    ).first()
    if not row:
        return None
    (
        drop_id, player_id, player_name, item_id, item_name, npc_id, npc_name,
        value, quantity, total_value, date_added, image_url, kill_count,
    ) = row
    return {
        "drop_id": int(drop_id),
        "player_id": int(player_id),
        "player_name": player_name,
        "item_id": int(item_id) if item_id else None,
        "item_name": item_name,
        "npc_id": int(npc_id) if npc_id else None,
        "npc_name": npc_name,
        "value": int(value or 0),
        "quantity": int(quantity or 0),
        "total_value": int(total_value or 0),
        "date": date_added.isoformat() if date_added else None,
        "image_url": _public_image_url(image_url),
        "kill_count": int(kill_count) if kill_count is not None else None,
    }


def _true_kills(session, player_ids: list[int], period: str, npc_ids: list[int]) -> dict:
    """Distinct drop timestamps per NPC — kills as the lootboard has always
    counted them (a multi-item kill shares one timestamp), matching
    ``_month_npc_boxes``. The rollups' ``drop_count`` counts item rows, not
    kills, so it would overstate every multi-drop boss.

    Restricted to the NPCs already selected for the card, so this stays a
    bounded read rather than a whole-period group-by.
    """
    if not player_ids or not npc_ids:
        return {}
    start, end = month_bounds(period)
    rows = session.execute(
        text(
            "SELECT d.npc_id, COUNT(DISTINCT d.date_added) "
            "FROM drops d FORCE INDEX (ix_drops_player_id_date_added) "
            "WHERE d.player_id IN :pids "
            "  AND d.date_added >= :start AND d.date_added < :end "
            "  AND d.npc_id IN :npcs "
            "GROUP BY d.npc_id"
        ).bindparams(
            bindparam("pids", expanding=True), bindparam("npcs", expanding=True)
        ),
        {"pids": player_ids, "npcs": npc_ids, "start": start, "end": end},
    ).fetchall()
    return {int(npc_id): int(cnt or 0) for npc_id, cnt in rows}


# --------------------------------------------------------------------------- #
# Achievement counts
# --------------------------------------------------------------------------- #
# Each entry is (payload key, table, date column). All of these have an index on
# player_id and are small enough (the largest, `collection`, is ~260k rows) that
# the player_id ref does the work and the date filter is applied on top.
#
# Several of these only start partway through the tracked history, so a 0 here
# frequently means "not captured yet" rather than "the player did none". First
# row observed per table:
#
#   player_pets        2026-01-16
#   quest_completions  2026-02-13
#   player_deaths      2026-07-07   (flowing: ~66k rows by 2026-08)
#   diary_completions  never        (handler shipped 2026-07-07 and is in the
#                                    published v6.0 build, yet nothing has ever
#                                    landed -- treat a 0 here as unverified)
#
# They are all computed regardless, so the first month of real data lights them
# up with no migration and no schema bump. **The renderer must omit any card
# whose count is 0** rather than printing a zero — "0 pets in 2025" reads as a
# fact about the player when it is really a fact about our pipeline, and one
# untrustworthy number on a card discredits every number next to it.
_ACHIEVEMENT_SOURCES = (
    ("pbs", "personal_best", "date_added"),
    ("clog_slots", "collection", "date_added"),
    ("cas", "combat_achievement", "date_added"),
    ("pets", "player_pets", "date_added"),
    ("quests", "quest_completions", "date_added"),
    ("diaries", "diary_completions", "date_added"),
    ("deaths", "player_deaths", "date_added"),
)


def _achievements(session, player_ids: list[int], period: str) -> dict:
    if not player_ids:
        return {key: 0 for key, _, _ in _ACHIEVEMENT_SOURCES}
    start, end = month_bounds(period)
    out: dict[str, int] = {}
    for key, table, date_col in _ACHIEVEMENT_SOURCES:
        try:
            row = session.execute(
                text(
                    f"SELECT COUNT(*) FROM {table} "
                    f"WHERE player_id IN :pids "
                    f"  AND {date_col} >= :start AND {date_col} < :end"
                ).bindparams(bindparam("pids", expanding=True)),
                {"pids": player_ids, "start": start, "end": end},
            ).first()
            out[key] = int(row[0]) if row else 0
        except Exception:
            # A table that doesn't exist yet on some deployment must not take
            # the whole recap down with it.
            out[key] = 0
    return out


# --------------------------------------------------------------------------- #
# Subject resolution
# --------------------------------------------------------------------------- #
def _visible_group_player_ids(session, group_id: int) -> list[int]:
    """Group members, minus players who have opted out of public display.

    The rollups carry hidden players' rows, so the filter has to be applied
    here — the same correction ``services/badges._visible_player_ids`` makes.
    """
    rows = session.execute(
        text("SELECT player_id FROM user_group_association WHERE group_id = :gid"),
        {"gid": group_id},
    ).fetchall()
    ids = {int(r[0]) for r in rows if r[0]}
    if not ids:
        return []
    try:
        from web_api.common import hidden_player_ids

        ids -= set(hidden_player_ids())
    except Exception:
        pass
    return sorted(ids)


def parse_item_floor(raw) -> int:
    """A stored ``recap_minimum_item_value`` as GP. Empty, '0' (the legacy
    "unset" sentinel), negative or junk all mean "count every item"."""
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return 0
    return value if value > 0 else 0


def group_item_floor(session, group_id: int) -> int:
    """The clan's recap item floor in GP, 0 when it counts every item."""
    row = session.execute(
        text(
            "SELECT config_value FROM group_configurations "
            "WHERE group_id = :gid AND config_key = :key LIMIT 1"
        ),
        {"gid": group_id, "key": ITEM_FLOOR_KEY},
    ).first()
    return parse_item_floor(row[0]) if row else 0


# Groups 1 and 2 are infrastructure, not clans — 1 is the config template and 2
# holds every tracked player. Neither belongs in a player's clan line.
_NON_CLAN_GROUP_IDS = (1, 2)


def _player_groups(session, player_id: int, limit: int = 2) -> list[dict]:
    """The clans this player belongs to.

    On a personal card the clan name is the context the player didn't already
    know they'd get — it's what makes the card theirs rather than a stat sheet.
    Capped because a few players sit in many groups and the header has room for
    two. ``user_group_association`` carries no join date, so the order is by
    group id (stable, not chronological) and the cap takes the oldest clans.
    """
    rows = session.execute(
        text(
            "SELECT g.group_id, g.group_name FROM user_group_association a "
            "JOIN groups g ON g.group_id = a.group_id "
            "WHERE a.player_id = :pid AND a.group_id NOT IN :skip "
            "ORDER BY a.group_id"
        ).bindparams(bindparam("skip", expanding=True)),
        {"pid": player_id, "skip": list(_NON_CLAN_GROUP_IDS)},
    ).fetchall()
    return [{"id": int(gid), "name": name} for gid, name in rows[:limit] if gid and name]


def _player_is_hidden(player_id: int) -> bool:
    """Whether this player has opted out of public display.

    Group cards already drop hidden members from their aggregates
    (:func:`_visible_group_player_ids`); a *personal* card is the stronger case,
    because the whole card is about one person and it gets a permanent public
    URL. Fails closed: if the privacy list can't be read, treat the player as
    hidden rather than publish a card we can't confirm they allow.
    """
    try:
        from web_api.common import hidden_player_ids

        return player_id in hidden_player_ids()
    except Exception:
        return True


def _player_names(session, player_ids: list[int]) -> dict[int, str]:
    if not player_ids:
        return {}
    rows = session.execute(
        text(
            "SELECT player_id, player_name FROM players WHERE player_id IN :pids"
        ).bindparams(bindparam("pids", expanding=True)),
        {"pids": player_ids},
    ).fetchall()
    return {int(pid): name for pid, name in rows}


# --------------------------------------------------------------------------- #
# Compute
# --------------------------------------------------------------------------- #
def _base_month_payload(
    session, player_ids: list[int], period: str, item_floor: int = 0
) -> dict:
    """The parts of a card that are identical for a player and a group — one
    subject is just a player_id list of length one.

    With ``item_floor`` set (group cards only) every loot figure counts only the
    items that pass it, and two private keys ride along for the caller to pop:
    ``_all_drops`` (the unfiltered count, for the activity floor) and
    ``_player_loot`` (each member's floored loot, for the member ranking).
    """
    items = _item_rollup(session, player_ids, period, item_floor)
    npcs = (
        _floored_npc_rollup(session, items["kept_pairs"], period)
        if item_floor
        else _npc_rollup(session, player_ids, period)
    )
    kills = _true_kills(
        session, player_ids, period, [n["npc_id"] for n in npcs["top_npcs"]]
    )
    for npc in npcs["top_npcs"]:
        npc["kills"] = kills.get(npc["npc_id"], 0)
    return {
        "totals": {
            "loot_rollup": items["loot"],
            "drops": items["drops"],
            "unique_items": items["unique_items"],
            # None (not 0) when the NPC rollup has no rows for this month — see
            # `_npc_coverage`. Renderers must omit the card, never print a zero.
            "unique_npcs": npcs["unique_npcs"],
        },
        "top_items": items["top_items"],
        "top_npcs": npcs["top_npcs"],
        "npc_data_available": npcs["available"],
        "activity": {
            "by_hour": items["by_hour"],
            "by_weekday": items["by_weekday"],
            "weight": ACTIVITY_WEIGHT,
        },
        "biggest_drop": _biggest_drop(session, player_ids, period, item_floor),
        "achievements": _achievements(session, player_ids, period),
        "_all_drops": items["all_drops"],
        "_player_loot": items["player_loot"],
    }


def compute_player_month(session, player_id: int, period: str) -> Optional[dict]:
    """One player's recap for one month, or ``None`` if they're below the
    activity floor or have opted out of public display."""
    if _player_is_hidden(player_id):
        return None

    partition = period_partition(period)
    payload = _base_month_payload(session, [player_id], period)
    payload.pop("_all_drops", None)
    payload.pop("_player_loot", None)
    if payload["totals"]["drops"] < MIN_DROPS_FOR_RECAP:
        return None

    prev_period = previous_month_period(period)
    prev_partition = period_partition(prev_period)
    totals = _redis_totals([player_id], partition)
    prev_totals = _redis_totals([player_id], prev_partition)
    rank, ranked = _player_rank(player_id, partition)
    prev_rank, prev_ranked = _player_rank(player_id, prev_partition)
    names = _player_names(session, [player_id])

    payload["totals"]["loot"] = int(totals.get(player_id, 0))
    _apply_ehb(
        payload["totals"],
        _ehb_gains(session, [player_id], period),
        _ehb_gains(session, [player_id], prev_period),
        [player_id],
    )
    payload["scope"] = SCOPE_PLAYER
    payload["subject"] = {
        "id": player_id,
        "name": names.get(player_id),
        "groups": _player_groups(session, player_id),
    }
    # Per-item attribution is meaningful on a clan card and tautological on a
    # player's own: every item here was received by the subject. Strip it rather
    # than make the renderer special-case scope, and keep the stored payload from
    # repeating the subject's name once per item.
    for entry in payload.get("top_items", []):
        entry.pop("receiver", None)
        entry.pop("receivers", None)
    payload["rank"] = {
        "position": rank,
        "of": ranked,
        # Percentile is the highest-share-rate card type there is, and it costs
        # nothing here because the rank and the board size are both O(1) reads.
        "percentile": round(100.0 * rank / ranked, 1) if rank and ranked else None,
        "previous_loot": int(prev_totals.get(player_id, 0)),
        # Last month's placing, so the card can show movement. Both boards are
        # O(1) Redis reads.
        #
        # Deliberately NOT differenced into "up 40 places": the board's size
        # changes month to month, so a player who held still while 300 accounts
        # joined below them hasn't moved down, and subtracting positions would
        # claim they had. The card states both placings and lets the reader draw
        # the line. `previous_of` is here so that judgement stays auditable.
        "previous_position": prev_rank,
        "previous_of": prev_ranked,
    }
    # Suggestion #268: an ironman measures themselves against other ironmen,
    # not against mains with a GE. Exact mode (a hardcore ranks among
    # hardcores), using the mode they hold when the card is generated: a
    # hardcore who died mid-month is ranked as a regular ironman. Regular
    # accounts and players who never synced a mode keep the global rank only.
    mode = _player_account_type(player_id)
    if mode and mode != "normal":
        mode_rank, mode_ranked = _player_mode_rank(player_id, partition, mode)
        if mode_rank:
            prev_mode_rank, prev_mode_ranked = _player_mode_rank(
                player_id, prev_partition, mode
            )
            payload["rank"].update({
                "account_type": mode,
                "mode_position": mode_rank,
                "mode_of": mode_ranked,
                "mode_percentile": (
                    round(100.0 * mode_rank / mode_ranked, 1) if mode_ranked else None
                ),
                "mode_previous_position": prev_mode_rank,
                "mode_previous_of": prev_mode_ranked,
            })
    return _finalize(payload, period)


def compute_group_month(session, group_id: int, period: str) -> Optional[dict]:
    """One group's recap for one month.

    Computed as a single batched pass over the whole roster rather than a fold
    over per-member snapshots: one ranged rollup read covering N players beats N
    reads covering one, and it means group recaps don't depend on player
    snapshots existing.
    """
    partition = period_partition(period)
    player_ids = _visible_group_player_ids(session, group_id)
    if not player_ids:
        return None
    if len(player_ids) > MAX_ROSTER_FOR_RECAP:
        raise RosterTooLarge(
            f"group {group_id} has {len(player_ids)} members "
            f"(> {MAX_ROSTER_FOR_RECAP}); this is a synthetic group, not a clan"
        )

    item_floor = group_item_floor(session, group_id)
    payload = _base_month_payload(session, player_ids, period, item_floor)
    all_drops = payload.pop("_all_drops", None)
    floored_loot = payload.pop("_player_loot", None) or {}
    # The activity floor reads the unfiltered count: it asks whether the clan
    # played, not whether it pulled anything big.
    if (all_drops if item_floor else payload["totals"]["drops"]) < MIN_DROPS_FOR_RECAP:
        return None

    prev_period = previous_month_period(period)
    prev_partition = period_partition(prev_period)
    if item_floor:
        # Redis only holds every-item totals, so a floored card ranks members
        # (and compares with last month) on the same floored rollup as its items.
        member_totals = floored_loot
        prev_totals = _floored_player_loot(
            _item_player_rows(session, player_ids, prev_period), item_floor
        )
        payload["item_floor"] = item_floor
    else:
        member_totals = _redis_totals(player_ids, partition)
        prev_totals = _redis_totals(player_ids, prev_partition)
    names = _player_names(session, player_ids)
    rank, ranked, board_loot = _group_rank(group_id, partition)

    ranked_members = sorted(
        (
            {
                "player_id": pid,
                "name": names.get(pid),
                "loot": int(loot),
                "previous_loot": int(prev_totals.get(pid, 0)),
            }
            for pid, loot in member_totals.items()
            if loot
        ),
        key=lambda m: m["loot"],
        reverse=True,
    )

    group_row = session.execute(
        text("SELECT group_name FROM groups WHERE group_id = :gid"), {"gid": group_id}
    ).first()

    payload["totals"]["loot"] = sum(m["loot"] for m in ranked_members)
    # Summed from member keys rather than read from `gleaderboard:{partition}`,
    # which is only written for the current partition and so has no rows before
    # 202511. Member keys persist back to 202410, so this works for any month —
    # and it matches what the website's own `/groups/{id}` page reports, which
    # is the number a reader will compare against. (Hidden players are excluded
    # here and are not on that page; a public recap should honour the opt-out.)
    payload["totals"]["members_active"] = len(ranked_members)
    payload["totals"]["members_total"] = len(player_ids)
    _apply_ehb(
        payload["totals"],
        _ehb_gains(session, player_ids, period),
        _ehb_gains(session, player_ids, prev_period),
        player_ids,
    )
    payload["scope"] = SCOPE_GROUP
    payload["subject"] = {"id": group_id, "name": group_row[0] if group_row else None}
    payload["rank"] = {
        "position": rank,
        "of": ranked,
        "previous_loot": sum(m["previous_loot"] for m in ranked_members),
        # The score the rank was actually computed from — WOM-roster scoped, so
        # it won't equal totals.loot. Kept so the number is auditable rather
        # than looking like an arithmetic error. See `_group_rank`.
        "board_loot": board_loot,
    }
    payload["top_members"] = ranked_members[:TOP_N]
    payload["superlatives"] = _group_superlatives(session, player_ids, period, names)
    _apply_clan_stats(session, payload, player_ids, period, names,
                      floored_loot if item_floor else None)
    return _finalize(payload, period)


# How many skill / boss rows the card carries (the designer picks how many show).
CARD_SKILLS_N = 8
CARD_BOSSES_N = 8
CARD_PETS_N = 12


def _apply_clan_stats(session, payload: dict, player_ids: list[int], period: str,
                      names: dict, floored_loot: Optional[dict]) -> None:
    """The clan-stats additions (suggestion #224): ranked standouts in every
    category, the clan's XP by skill, kill counts by boss and the month's pets.

    Read from stored data only (``recap_wom_gains.metrics``, harvested before
    generation), so it adds no external call. Best-effort: a failure here
    leaves the card exactly as it was before this existed, never without one.
    """
    try:
        from services import group_stats as gs
        from services.recap_ehb import stored_metrics

        window = gs.parse_period(period)
        if window is None:
            return
        wom = gs.WomInputs(gains=stored_metrics(session, player_ids, period))
        table = gs.member_table(session, player_ids, window, wom, with_items=False)
        members = table["members"]
        if floored_loot is not None:
            for member in members:
                member["loot"] = int(floored_loot.get(member["player_id"], 0))
        biggest = payload.get("biggest_drop")
        big = [{"player_id": biggest["player_id"], "value": biggest["total_value"],
                "name": biggest.get("item_name"), "item_id": biggest.get("item_id")}] if biggest else []
        standouts = gs.build_standouts(members, big, table["skills"], table["bosses"])
        # `drops` needs the item rollup, which member_table skipped (the card
        # already read it once); the existing top_members carries loot.
        standouts["categories"] = [c for c in standouts["categories"] if c["key"] != "drops"]
        for group in (standouts["categories"], standouts["skills"], standouts["bosses"]):
            for row in group:
                for entry in row["entries"]:
                    entry["name"] = names.get(entry["player_id"])
        standouts["skills"] = standouts["skills"][:CARD_SKILLS_N]
        standouts["bosses"] = standouts["bosses"][:CARD_BOSSES_N]
        payload["standouts"] = standouts

        totals = table["totals"]
        if table["wom_available"]:
            for key in ("xp", "levels", "kills", "ehp", "clues"):
                if totals.get(key) is not None:
                    payload["totals"][key] = totals[key]
        for key in ("slayer_tasks", "pvp_kills"):
            if totals.get(key):
                payload["achievements"][key] = totals[key]

        feeds = gs._feeds(session, player_ids, window) if player_ids else {}
        pets = feeds.get("pets") or []
        payload["new_pets"] = [
            {"player_id": p["player_id"], "name": names.get(p["player_id"]),
             "item_id": p.get("item_id"), "pet": p.get("name"), "date": p.get("date")}
            for p in pets[:CARD_PETS_N]
        ]
    except Exception as e:
        try:
            session.rollback()
        except Exception:
            pass
        import logging

        logging.getLogger("services.recap").warning(
            "recap clan-stats extras failed for %s: %s", period, e, exc_info=True
        )


def _group_superlatives(session, player_ids: list[int], period: str, names: dict) -> dict:
    """Named per-member awards — the half of a clan card officers actually post.

    Each is a bounded ranged read over the roster, and each returns ``None``
    rather than a zero row when nobody qualifies, so the renderer can drop the
    card instead of printing "Most Pets: nobody, 0".
    """
    start, end = month_bounds(period)
    params = {"pids": player_ids, "start": start, "end": end}

    def _top_from(table: str, date_col: str = "date_added") -> Optional[dict]:
        try:
            row = session.execute(
                text(
                    f"SELECT player_id, COUNT(*) AS c FROM {table} "
                    f"WHERE player_id IN :pids "
                    f"  AND {date_col} >= :start AND {date_col} < :end "
                    f"GROUP BY player_id ORDER BY c DESC LIMIT 1"
                ).bindparams(bindparam("pids", expanding=True)),
                params,
            ).first()
        except Exception:
            return None
        if not row or not row[1]:
            return None
        return {"player_id": int(row[0]), "name": names.get(int(row[0])), "count": int(row[1])}

    return {
        "most_pbs": _top_from("personal_best"),
        "most_clog_slots": _top_from("collection"),
        "most_cas": _top_from("combat_achievement"),
        "most_pets": _top_from("player_pets"),
        # Populated once the plugin release carrying deaths goes live; the
        # renderer omits it while it's None. This is the roast card.
        "most_deaths": _top_from("player_deaths"),
    }


def _fold_receiver(agg: dict, entry: dict) -> None:
    """Carry per-item attribution through the annual fold, but only when it stays
    true.

    A monthly snapshot records the *top* receiver of an item for that month. Those
    can't be summed: if Chapsz got the June Masori body and Binny got the
    September one, neither is "the" receiver for the year, and picking the larger
    month would print one clanmate's name over another's drop.

    So a receiver survives the fold only while every folded month that saw the
    item reports the same sole receiver. The moment two months disagree — or any
    month had it shared — attribution is dropped and only the count remains,
    which the renderer reads as "shared" and shows no name for. Erring toward
    saying nothing is the whole point: a name a clanmate can disprove costs more
    than a blank.
    """
    receivers = int(entry.get("receivers") or 0)
    incoming = entry.get("receiver")

    # Once dropped, stay dropped — a later agreeing month must not resurrect it.
    if agg.get("_recv_conflict"):
        agg["receivers"] = max(int(agg.get("receivers") or 0), receivers)
        return

    if receivers > 1 or not incoming:
        agg["_recv_conflict"] = True
        agg.pop("receiver", None)
        agg["receivers"] = max(int(agg.get("receivers") or 0), receivers or 2)
        return

    held = agg.get("receiver")
    if held and held.get("player_id") != incoming.get("player_id"):
        agg["_recv_conflict"] = True
        agg.pop("receiver", None)
        # Distinct people across months: shared over the year, however sole it
        # was in any single month.
        agg["receivers"] = 2
        return

    agg["receiver"] = incoming
    agg["receivers"] = 1


def compute_year(session, scope: str, subject_id: int, year: int) -> Optional[dict]:
    """Fold the twelve stored monthly snapshots into an annual card.

    Deliberately reads *only* ``recap_snapshots`` — one player-year against
    ``drops`` measures 6.1 s, which is why the monthly rows are persisted in the
    first place. A year with no stored months yields ``None`` rather than a
    silently empty card.
    """
    months = []
    for period in year_months(year):
        stored = load_snapshot(session, scope, subject_id, period)
        if stored:
            months.append((period, stored))
    return fold_months(scope, months, str(year))


def fold_months(scope: str, months: list, label: str) -> Optional[dict]:
    """Fold ``[(period, payload), ...]`` monthly cards into one card for
    ``label`` (the year, ``'YYYY'``).

    Split out of :func:`compute_year` so a caller holding months in memory
    (the year-end Wrapped, which also folds a still-open month it must not
    persist) gets exactly the same fold as the stored annual card.
    """
    if not months:
        return None

    totals = {"loot": 0, "drops": 0, "loot_rollup": 0}
    items: dict[int, dict] = {}
    npcs: dict[int, dict] = {}
    achievements: dict[str, int] = {}
    by_hour = [0] * 24
    by_weekday = [0] * 7
    by_month = []
    biggest = None
    # The NPC rollup has month-sized holes (see `_npc_coverage`), so an annual
    # boss total is only trustworthy if every folded month had coverage. Tracked
    # rather than assumed: a partial year would otherwise understate kills
    # silently, which is worse than omitting the card.
    npc_months_covered = 0
    # EHB is folded outside `totals` because that loop coerces to int, and hours
    # bossed are fractional. Counted as well as summed: a year that harvested
    # three months would otherwise report those three as the annual figure.
    ehb_total = 0.0
    ehb_months = 0

    for period, snap in months:
        if snap.get("npc_data_available"):
            npc_months_covered += 1
        t = snap.get("totals", {})
        for key in totals:
            totals[key] += int(t.get(key, 0) or 0)
        if t.get("ehb") is not None:
            try:
                ehb_total += float(t["ehb"])
                ehb_months += 1
            except (TypeError, ValueError):
                pass
        by_month.append({"period": period, "loot": int(t.get("loot", 0) or 0)})

        for src, dest, id_key in ((snap.get("top_items", []), items, "item_id"),
                                  (snap.get("top_npcs", []), npcs, "npc_id")):
            for entry in src:
                key = entry.get(id_key)
                if key is None:
                    continue
                # Every accumulating field must be zeroed in the seed: `{**entry}`
                # carries the first month's values, so anything not reset here
                # gets counted twice.
                agg = dest.setdefault(
                    int(key),
                    {**entry, "loot": 0, "drops": 0, "kills": 0, "quantity": 0},
                )
                agg["loot"] += int(entry.get("loot", 0) or 0)
                agg["drops"] += int(entry.get("drops", 0) or 0)
                agg["kills"] += int(entry.get("kills", 0) or 0)
                agg["quantity"] += int(entry.get("quantity", 0) or 0)
                _fold_receiver(agg, entry)

        for key, value in (snap.get("achievements") or {}).items():
            achievements[key] = achievements.get(key, 0) + int(value or 0)

        # A month still carrying GP-weighted histograms can't be added to
        # active-hour counts, so it sits out of the fold rather than skewing it.
        activity = snap.get("activity") or {}
        if activity.get("weight") != ACTIVITY_WEIGHT:
            activity = {}
        for i, v in enumerate((activity.get("by_hour") or [])[:24]):
            by_hour[i] += int(v or 0)
        for i, v in enumerate((activity.get("by_weekday") or [])[:7]):
            by_weekday[i] += int(v or 0)

        candidate = snap.get("biggest_drop")
        if candidate and (
            biggest is None
            or int(candidate.get("total_value", 0)) > int(biggest.get("total_value", 0))
        ):
            biggest = candidate

    # Unique counts can't be summed across months — the same item dropping in
    # March and July is one unique item, not two. The folded maps hold only the
    # per-month top N, so these are a floor, and they're labelled as such.
    if ehb_months:
        totals["ehb"] = round(ehb_total, 1)

    top_items = sorted(items.values(), key=lambda x: x["loot"], reverse=True)[:TOP_N]
    top_npcs = sorted(npcs.values(), key=lambda x: x["loot"], reverse=True)[:TOP_N]
    # Drop the fold's bookkeeping flag before it reaches the stored payload.
    for entry in (*top_items, *top_npcs):
        entry.pop("_recv_conflict", None)

    payload = {
        "scope": scope,
        "subject": months[0][1].get("subject"),
        "totals": totals,
        "top_items": top_items,
        "top_npcs": top_npcs,
        "activity": {"by_hour": by_hour, "by_weekday": by_weekday, "weight": ACTIVITY_WEIGHT},
        "by_month": by_month,
        "biggest_drop": biggest,
        "achievements": achievements,
        "months_covered": [p for p, _ in months],
        # True only when every folded month had NPC rollup coverage.
        "npc_data_available": npc_months_covered == len(months),
        "npc_months_covered": npc_months_covered,
        # The best month is the card people screenshot; it falls out of the fold.
        "peak_month": max(by_month, key=lambda m: m["loot"]) if by_month else None,
    }
    # A clan that changed its item floor mid-year folds months counted on
    # different terms. Stated, never averaged: one shared floor is labelled as
    # such, anything else is flagged mixed so the card can say so.
    floors = {int(snap.get("item_floor") or 0) for _, snap in months}
    if len(floors) > 1:
        payload["item_floor_mixed"] = True
    elif floors and next(iter(floors)) > 0:
        payload["item_floor"] = next(iter(floors))
    return _finalize(payload, label)


def _finalize(payload: dict, period: str) -> dict:
    payload["period"] = period
    payload["schema_version"] = RECAP_SCHEMA_VERSION
    payload["generated_at"] = datetime.now().isoformat(timespec="seconds")
    return payload


# --------------------------------------------------------------------------- #
# Persistence
# --------------------------------------------------------------------------- #
def save_snapshot(session, scope: str, subject_id: int, period: str, payload: dict):
    """Upsert. Re-running a cycle for a period it has already done refreshes the
    row rather than duplicating it — the unique constraint is the guard."""
    row = (
        session.query(RecapSnapshot)
        .filter(
            RecapSnapshot.scope == scope,
            RecapSnapshot.subject_id == subject_id,
            RecapSnapshot.period == period,
        )
        .first()
    )
    blob = json.dumps(payload, separators=(",", ":"), default=str)
    if row:
        row.payload = blob
        row.schema_version = RECAP_SCHEMA_VERSION
        row.generated_at = datetime.now()
    else:
        row = RecapSnapshot(
            scope=scope,
            subject_id=subject_id,
            period=period,
            payload=blob,
            schema_version=RECAP_SCHEMA_VERSION,
            generated_at=datetime.now(),
        )
        session.add(row)
    return row


def load_snapshot(session, scope: str, subject_id: int, period: str) -> Optional[dict]:
    row = (
        session.query(RecapSnapshot)
        .filter(
            RecapSnapshot.scope == scope,
            RecapSnapshot.subject_id == subject_id,
            RecapSnapshot.period == period,
        )
        .first()
    )
    if not row:
        return None
    try:
        return json.loads(row.payload)
    except (TypeError, ValueError):
        return None


def stored_periods(session, scope: str, subject_id: int) -> list[str]:
    """Every period a subject has a recap for, newest first — backs the archive
    index on the profile."""
    rows = (
        session.query(RecapSnapshot.period)
        .filter(RecapSnapshot.scope == scope, RecapSnapshot.subject_id == subject_id)
        .all()
    )
    return sorted((r[0] for r in rows), reverse=True)
