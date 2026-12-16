"""The section registry: what ``?include=`` can ask for, and what it costs.

One registry drives both surfaces. ``/v2/players/<id>`` and
``/v2/groups/<id>/players`` call the *same* loaders — every loader takes a
list of player ids and returns ``{player_id: payload}``, so the single-player
route is simply the bulk route with one id. There is no second code path to
keep in sync, and no N+1: a loader issues one query for the whole page.

Each section declares a **cost weight**. A request's cost is
``len(player_ids) * sum(weight of each requested section)``, and that number
is what the rate limiter budgets against (``data_api.limits``).

**The weights are measured, not guessed.** One unit is roughly 0.05 ms of
server work per player, taken from timing every loader over 100 real players
with warm caches. The first version of this table was ordered by intuition on
a 1-8 scale; the real spread turned out to be 475:1, which meant the two
sections that actually cost something were priced like the ones that cost
nothing. Re-measure (and re-scale) if a loader's query changes materially —
`scripts/` has no runner for this, it is a manual benchmark.

Production is roughly twice as slow as the box these were taken on, which the
tier budgets account for rather than the weights: the weights only need to be
right *relative to each other*.

Nothing here may touch ``drops`` for an *aggregate*. The 207M-row table has
exactly one safe shape (``player_id`` + ``date_added`` range, index forced)
and it does not survive being run for a page of 100 players over a month, so
the loot sections read the hourly rollups and Redis instead. That is the whole
reason the rollups exist.

The single exception is ``drops`` — the individual-drop feed — which uses
exactly that one shape and nothing else: the window is capped at seven days,
the rows per player are capped, and the cost scales with the window so a
week costs seven times a day. Measured on production: 100 players over 24
hours in ~200 ms, over 7 days in ~800 ms, both far inside the 10 s ceiling.
Any other read of ``drops`` in this module is a regression, and
``tests/unit/test_data_api_sections.py`` pins the shape.
"""
from __future__ import annotations

import logging
from collections import defaultdict
from datetime import datetime
from typing import Any, Callable, Dict, Iterable, List, NamedTuple, Tuple

from sqlalchemy import text

logger = logging.getLogger("data_api.sections")

#: Sections returned when the caller does not ask for any.
DEFAULT_SECTIONS = ("identity",)

#: Skill columns on ``player_exp``, in the game's own order.
SKILLS = (
    "attack", "strength", "defence", "ranged", "prayer", "magic", "runecraft",
    "hitpoints", "crafting", "mining", "smithing", "woodcutting", "farming",
    "firemaking", "fishing", "hunter", "herblore", "cooking", "thieving",
    "construction", "slayer", "agility", "fletching", "sailing",
)


class Section(NamedTuple):
    key: str
    cost: int
    #: ``(session, player_ids, ctx) -> {player_id: payload}``
    loader: Callable
    description: str
    #: A modifier changes the shape of *another* section's payload and emits
    #: nothing of its own (``drop_ids`` adds ``drop_id`` to ``drops``). It is
    #: never run as a loader and never appears as a key in a player object.
    modifier: bool = False
    #: Whether ``?include=all`` expands to this section. Profile sections yes;
    #: the drop feed no — ``all`` is "everything about a player", and a feed
    #: of individual events is a different kind of question with its own
    #: window parameters, so it has to be asked for by name.
    in_all: bool = True
    #: Optional ``(ctx) -> multiplier`` for sections whose real cost depends
    #: on a request parameter (the drop feed's window). ``cost`` is then the
    #: price at multiplier 1.
    scale: Callable | None = None


def _iso(value):
    """A timestamp column as ISO-8601, or None.

    Not every DATETIME arrives as a ``datetime``. MySQL's zero-date,
    ``'0000-00-00 00:00:00'``, is not a representable moment, so the driver
    hands back the raw string — 2,459 ``player_state`` rows carry exactly that.
    A bare ``.isoformat()`` therefore raises on real data. Treat the zero-date
    as what it means, "no timestamp", and pass any other string through rather
    than guessing at its format.
    """
    if value is None:
        return None
    isoformat = getattr(value, "isoformat", None)
    if isoformat is not None:
        return isoformat()
    text_value = str(value)
    return None if text_value.startswith("0000-00-00") else text_value


def _unix(value) -> int | None:
    """A naive-UTC DATETIME as unix seconds, or None.

    ``drops.date_added`` is written by the intake path as naive UTC (the
    server's zone is UTC, so ``NOW()`` and ``UTC_TIMESTAMP()`` agree). Treat
    the value as UTC explicitly rather than through ``.timestamp()``, which
    would apply the *process* zone to a naive datetime.
    """
    if value is None or not hasattr(value, "timetuple"):
        return None
    import calendar

    return int(calendar.timegm(value.timetuple()))


def _rows_by_player(rows) -> Dict[int, list]:
    grouped = defaultdict(list)
    for row in rows:
        grouped[int(row[0])].append(row)
    return grouped


# ── loaders ──────────────────────────────────────────────────────────────────

def _load_identity(session, player_ids: List[int], ctx) -> Dict[int, dict]:
    from utils.account_types import account_type_from_varbit

    rows = session.execute(text("""
        SELECT p.player_id, p.player_name, p.total_level, p.ehb, p.log_slots,
               p.date_added, p.account_type, s.account_type, s.combat_level,
               s.last_synced_at
        FROM players p
        LEFT JOIN player_state s ON s.player_id = p.player_id
        WHERE p.player_id IN :ids
    """).bindparams(ids=tuple(player_ids)))

    out, state_synced = {}, {}
    for r in rows:
        state_synced[int(r[0])] = r[9]
        # The state-sync varbit is the live value; players.account_type is the
        # older wire-string path and only fills the gap before a first sync.
        account_type = account_type_from_varbit(r[7]) or r[6] or None
        out[int(r[0])] = {
            "player_id": int(r[0]),
            "name": r[1],
            "account_type": account_type,
            "combat_level": r[8],
            "total_level": r[2],
            "ehb": float(r[3]) if r[3] is not None else None,
            "first_seen": _iso(r[5]),
            "last_synced": _iso(r[9]),
            "last_seen": None,
        }

    # Only for players the query found: an empty IN () is a syntax error.
    seen = _last_seen(session, list(out)) if out else {}
    for player_id, entry in out.items():
        # The account sync is also the plugin talking to us, and it does not
        # pass through the submission path the tracker hooks.
        entry["last_seen"] = _iso(_latest(seen.get(player_id),
                                          state_synced.get(player_id)))
    return out


def _latest(*values):
    """The newest of some DATETIME values, ignoring NULLs and zero-dates."""
    real = [v for v in values if v is not None and hasattr(v, "timetuple")]
    return max(real) if real else None


def _last_seen(session, player_ids: List[int]) -> Dict[int, object]:
    """``{player_id: datetime}`` from ``player_last_seen``; ``{}`` on any error.

    Kept out of the identity query and allowed to fail on its own:
    ``identity`` is in every response, and a missing table or grant here must
    cost a caller ``last_seen: null``, never the whole player object.
    """
    try:
        rows = session.execute(text("""
            SELECT player_id, last_seen_at FROM player_last_seen
            WHERE player_id IN :ids
        """).bindparams(ids=tuple(player_ids)))
        return {int(pid): seen for pid, seen in rows}
    except Exception as exc:
        from data_api.core import is_statement_timeout

        if is_statement_timeout(exc):
            raise
        logger.warning("data_api last_seen unavailable: %s", exc)
        try:
            session.rollback()
        except Exception:
            pass
        return {}


def _load_discord(session, player_ids: List[int], ctx) -> Dict[int, dict]:
    """Which Discord account has claimed each player, if any.

    This is the ``/claim-rsn`` link read back out. A clan's Discord bot has the
    Discord id of everyone in its server and needs to know which in-game name
    belongs to which member; without this it has to ask every member to say the
    same name a second time in a second bot.

    Deliberately *not* part of ``identity`` and not part of ``all``: it must be
    asked for by name, so an integration already calling ``include=all`` does
    not silently begin receiving personal identifiers it never requested. The
    scope gate is what actually protects the data — a group key reads only its
    own members, and a hidden player or hidden owner is already invisible here
    (``data_api.scope``), so this exposes no one the caller could not already
    enumerate by name.

    ``discord_id`` is a string: a snowflake exceeds the range a JSON number
    survives intact in JavaScript.
    """
    rows = session.execute(text("""
        SELECT p.player_id, u.discord_id
        FROM players p
        LEFT JOIN users u ON u.user_id = p.user_id
        WHERE p.player_id IN :ids
    """).bindparams(ids=tuple(player_ids)))

    out = {}
    for player_id, discord_id in rows:
        # A users row can exist with no discord_id (created by the website's
        # forum import), which is not a claim.
        claimed = bool(discord_id and str(discord_id).strip())
        out[int(player_id)] = {
            "discord_id": str(discord_id).strip() if claimed else None,
            "claimed": claimed,
        }
    return out


def _load_stats(session, player_ids: List[int], ctx) -> Dict[int, dict]:
    columns = ", ".join(SKILLS)
    rows = session.execute(text(f"""
        SELECT player_id, {columns}, last_updated
        FROM player_exp WHERE player_id IN :ids
    """).bindparams(ids=tuple(player_ids)))

    out = {}
    for r in rows:
        skills = {name: int(r[i + 1] or 0) for i, name in enumerate(SKILLS)}
        out[int(r[0])] = {
            "skills": skills,
            "total_experience": sum(skills.values()),
            "last_updated": _iso(r[len(SKILLS) + 1]),
        }
    return out


def _load_clog(session, player_ids: List[int], ctx) -> Dict[int, dict]:
    # The game's own counter (clog_slots/_total) is authoritative for progress;
    # our per-item rows can only ever be a subset of what it has seen.
    state = session.execute(text("""
        SELECT player_id, clog_slots, clog_slots_total
        FROM player_state WHERE player_id IN :ids
    """).bindparams(ids=tuple(player_ids)))
    out = {int(r[0]): {"obtained": r[1], "total": r[2], "tracked_items": 0}
           for r in state}

    counts = session.execute(text("""
        SELECT player_id, COUNT(*) FROM player_clog_items
        WHERE player_id IN :ids GROUP BY player_id
    """).bindparams(ids=tuple(player_ids)))
    for player_id, tracked in counts:
        out.setdefault(int(player_id), {"obtained": None, "total": None})
        out[int(player_id)]["tracked_items"] = int(tracked)
    return out


def _load_clog_slots(session, player_ids: List[int], ctx) -> Dict[int, dict]:
    """Every recorded slot — the largest payload this API produces.

    Returned as a sorted id array plus a *sparse* quantity map rather than one
    object per slot. 61% of slots have quantity 1, so repeating
    ``{"item_id": …, "quantity": 1}`` 300,000 times is mostly punctuation:
    measured over 400 players it is 11.0 MB against 3.8 MB for this shape, and
    the difference is memory and serialisation time on every such request.

    Deliberately *not* delta-encoded, which would save a further 1.2x on the
    wire but make every consumer write a decoder to read a list of item ids.
    Absent from ``quantities`` means 1.
    """
    rows = session.execute(text("""
        SELECT player_id, item_id, quantity FROM player_clog_items
        WHERE player_id IN :ids ORDER BY player_id, item_id
    """).bindparams(ids=tuple(player_ids)))

    out: Dict[int, dict] = {}
    for player_id, item_id, quantity in rows:
        entry = out.setdefault(int(player_id), {"items": [], "quantities": {}})
        entry["items"].append(int(item_id))
        quantity = int(quantity or 0)
        if quantity != 1:
            entry["quantities"][str(int(item_id))] = quantity
    return out


def _load_combat_achievements(session, player_ids: List[int], ctx) -> Dict[int, dict]:
    """Points, the tier they reach and the distance to the next, per player.

    ``points`` is kept current by every combat achievement completion (the
    game's own total) as well as by the account sync (``db/ca_points.py``);
    ``tasks_completed`` comes from the sync alone, so it is null for a player
    who has completed tasks since installing the plugin but never synced. Both
    are denormalised so a summary never decodes the raw varps; the per-tier
    breakdown stays on the site.

    The tier is derived here rather than stored because the thresholds move
    with every batch of new tasks. ``ctx["ca_thresholds"]`` is set by the
    request (``data_api.serving``) without waiting on the wiki.
    """
    from services.ca_tiers import ca_tier_summary, current_tier_thresholds

    thresholds = ctx.get("ca_thresholds") or current_tier_thresholds()
    rows = session.execute(text("""
        SELECT player_id, tasks_completed, points, updated_at
        FROM player_ca_varps WHERE player_id IN :ids
    """).bindparams(ids=tuple(player_ids)))
    return {int(r[0]): {"tasks_completed": r[1], "points": r[2],
                        **ca_tier_summary(r[2], thresholds),
                        "updated_at": _iso(r[3])}
            for r in rows}


#: The ``plugin_manifest_sections`` row holding the combat achievement task
#: registry (cache-derived: every task's id, name, tier, monster, varp, bit).
CA_REGISTRY_KEY = "combat_achievement_tasks"
_CA_REGISTRY_TTL = 600.0
_ca_registry_cache: tuple | None = None


def ca_task_registry(session) -> tuple:
    """``(tasks, updated_at)`` from the manifest row, cached for ten minutes.

    An empty or unreadable row is returned but never cached, so a registry
    rebuilt mid-outage is picked up on the next request rather than after the
    process restarts (the rule ``db/ca_points.load_task_registry`` follows).
    """
    import json
    import time

    global _ca_registry_cache
    now = time.monotonic()
    if _ca_registry_cache is not None and _ca_registry_cache[0] > now:
        return _ca_registry_cache[1], _ca_registry_cache[2]
    row = session.execute(text(
        "SELECT payload, updated_at FROM plugin_manifest_sections WHERE `key` = :k"
    ).bindparams(k=CA_REGISTRY_KEY)).first()
    tasks: list = []
    updated_at = None
    if row is not None:
        try:
            loaded = json.loads(row[0])
        except (TypeError, ValueError):
            loaded = None
        if isinstance(loaded, dict) and isinstance(loaded.get("tasks"), list):
            tasks = [t for t in loaded["tasks"] if isinstance(t, dict)]
        updated_at = row[1]
    if tasks:
        _ca_registry_cache = (now + _CA_REGISTRY_TTL, tasks, updated_at)
    return tasks, updated_at


def _load_ca_tasks(session, player_ids: List[int], ctx) -> Dict[int, dict]:
    """Which combat achievement tasks each player has completed (ticket #574).

    ``completed`` is a sorted array of task ids; ``/v2/combat-achievements``
    names them (tier, monster, description). Ids only, as ``clog_slots`` does
    for items: a player with 600 tasks would otherwise repeat 600 names.

    Decoded on read from the raw completion bits account sync stores
    (``player_ca_varps.varps``), so a registry fix applies to everything
    already stored. A player whose row has no bits (they have never synced:
    Use API off, or a row created by a completion notification) is absent,
    because "no bits" is not "nothing completed".
    """
    from services.state_sync import completed_task_ids, deserialize_varps

    tasks, _ = ca_task_registry(session)
    if not tasks:
        return {}
    rows = session.execute(text("""
        SELECT c.player_id, c.varps, c.updated_at, s.last_synced_at
        FROM player_ca_varps c LEFT JOIN player_state s ON s.player_id = c.player_id
        WHERE c.player_id IN :ids AND c.varps IS NOT NULL
    """).bindparams(ids=tuple(player_ids)))
    out: Dict[int, dict] = {}
    for player_id, raw, updated_at, synced_at in rows:
        done = completed_task_ids(deserialize_varps(raw), tasks)
        if done is None:
            continue
        out[int(player_id)] = {"completed": done, "count": len(done),
                               "updated_at": _iso(updated_at), "synced_at": _iso(synced_at)}
    return out


#: Grandmaster quests, from the wiki's quest list (difficulty column), 2026-09-10.
#: Names as the plugin reports them in quest-completion notifications.
GRANDMASTER_QUESTS = (
    "While Guthix Sleeps",
    "Monkey Madness II",
    "Dragon Slayer II",
    "Song of the Elves",
    "Desert Treasure II - The Fallen Empire",
    "The Blood Moon Rises",
)


def _load_quests(session, player_ids: List[int], ctx) -> Dict[int, dict]:
    """Every quest's state, counts by state, quest points and grandmaster
    completions.

    ``list`` holds one ``{"id", "name", "state"}`` per quest the player's
    client reported (suggestion #258), named from ``data/quests.json`` and in
    the in-game list's order; the counts are counts of that list, so the two
    always agree. Ids the game has retired are left out of both, and a quest
    newer than the name file appears with a null name (``utils/quests.py``).

    The list and counts come from account sync. Quest points have three
    sources and the highest wins, since quest points only go up (ticket #574):

    * ``game``: the game's own count (varp 101), sent with account sync by
      plugin builds that have it (``player_state.quest_points``);
    * ``notification``: the highest value any quest-completion notification
      recorded (highest, not latest, so a replayed one cannot lower it);
    * ``quest_list``: the synced list's finished quests summed at the wiki's
      per-quest values (``utils.quests.quest_points_from_states``).

    ``quest_points_source`` names the winner, ``quest_points_at`` is when it was
    observed, and ``quest_points`` stays null only for a player with neither.
    ``total_quest_points`` is the game's current total from the quest file, or
    the notification's when the file has none; ``quest_cape`` compares the two.
    ``grandmaster_quests`` lists only those completed with the plugin running.
    """
    from utils.quests import (count_states, quest_list, quest_points_from_states,
                              total_quest_points)

    ids = tuple(player_ids)
    # One row per player, not one per quest: 100 players are 22,000 quest
    # rows, and fetching those one by one cost five times what this does. A
    # player's whole string is about 1.3 KB against MariaDB's 1 MB
    # group_concat_max_len, so it cannot truncate.
    rows = session.execute(text("""
        SELECT player_id, GROUP_CONCAT(quest_id, ':', state), MAX(updated_at)
        FROM player_quest_states
        WHERE player_id IN :ids GROUP BY player_id
    """).bindparams(ids=ids))

    def blank():
        return {"not_started": 0, "in_progress": 0, "finished": 0,
                "miniquests": {"not_started": 0, "in_progress": 0, "finished": 0},
                "quest_points": None, "total_quest_points": None,
                "quest_points_at": None, "quest_points_source": None,
                "quest_cape": False, "grandmaster_quests": [], "list": []}

    states: Dict[int, Dict[int, int]] = {}
    states_at: Dict[int, Any] = {}
    for row in rows:
        player_id, packed = row[0], row[1]
        states_at[int(player_id)] = row[2] if len(row) > 2 else None
        by_quest = states.setdefault(int(player_id), {})
        for pair in str(packed or "").split(","):
            quest_id, _, state = pair.partition(":")
            if quest_id and state:
                by_quest[int(quest_id)] = int(state)

    out: Dict[int, dict] = {}
    for player_id, by_quest in states.items():
        entry = out.setdefault(player_id, blank())
        entry["list"] = quest_list(by_quest)
        entry.update(count_states(entry["list"]))

    # Highest quest points per player, and the total recorded alongside it.
    best = session.execute(text("""
        SELECT q.player_id, q.quest_points, q.total_quest_points, q.date_added
        FROM quest_completions q
        JOIN (SELECT player_id, MAX(quest_points) AS qp FROM quest_completions
              WHERE player_id IN :ids AND quest_points > 0 GROUP BY player_id) m
          ON m.player_id = q.player_id AND m.qp = q.quest_points
        WHERE q.player_id IN :ids
        ORDER BY q.player_id, q.date_added DESC
    """).bindparams(ids=ids))
    # player_id -> [(points, total recorded with it, observed at, source)].
    # Order is the tie-break: the game's own count, then a notification's
    # recorded value, then the derived sum.
    candidates: Dict[int, list] = defaultdict(list)
    for player_id, qp, at in session.execute(text("""
        SELECT player_id, quest_points, quest_points_at FROM player_state
        WHERE player_id IN :ids AND quest_points > 0
    """).bindparams(ids=ids)):
        candidates[int(player_id)].append((int(qp), None, at, "game"))
    seen = set()
    for player_id, qp, total, at in best:
        if int(player_id) in seen:
            continue  # ties on quest_points: the newest row came first
        seen.add(int(player_id))
        candidates[int(player_id)].append(
            (int(qp), int(total) if total else None, at, "notification"))
    for player_id, by_quest in states.items():
        summed = quest_points_from_states(by_quest)
        if summed:
            candidates[player_id].append((summed, None, states_at.get(player_id), "quest_list"))

    game_total = total_quest_points()
    for player_id, found in candidates.items():
        entry = out.setdefault(player_id, blank())
        # Highest wins; on a tie the earlier source in the list (the
        # notification, an observed value) is kept over the derived sum.
        qp, recorded_total, at, source = max(found, key=lambda c: c[0])
        total = game_total or recorded_total
        entry["quest_points"] = qp
        entry["total_quest_points"] = total
        entry["quest_points_at"] = _iso(at)
        entry["quest_points_source"] = source
        entry["quest_cape"] = bool(total) and qp >= total

    gm = session.execute(text("""
        SELECT DISTINCT player_id, quest_name FROM quest_completions
        WHERE player_id IN :ids AND quest_name IN :names
    """).bindparams(ids=ids, names=GRANDMASTER_QUESTS))
    for player_id, name in gm:
        out.setdefault(int(player_id), blank())["grandmaster_quests"].append(name)
    for entry in out.values():
        entry["grandmaster_quests"].sort()
    return out


def _load_diaries(session, player_ids: List[int], ctx) -> Dict[int, dict]:
    """Completed task counts per diary area and tier, named and totalled.

    ``areas`` is the original bare shape, ``{area_id: {tier: completed}}``, kept
    as it was so existing readers do not break. The ids are the game's own
    (``[proc,diary_completion_info]``: 0 Karamja, 1 Ardougne ... 11 Kourend &
    Kebos), **not** alphabetical, which is what made it unreadable on its own
    (ticket #574). ``list`` carries the same counts with names, each tier's
    task total and whether it is complete, in area-id order.

    Names and totals come from ``data/diary_tasks.json`` (``utils/diary_tasks``,
    scraped from the wiki and checked against the game's counts). An area or
    tier the file does not know still appears, with null name/total/complete,
    rather than vanishing. A synced player gets every known area, so a tier
    with no row reads 0 done rather than missing.
    """
    from utils.diary_tasks import TIER_NAMES, diary_reference

    rows = session.execute(text("""
        SELECT player_id, area_id, tier, completed_count, updated_at FROM player_diary_tiers
        WHERE player_id IN :ids ORDER BY player_id, area_id, tier
    """).bindparams(ids=tuple(player_ids)))

    counts: Dict[int, Dict[Tuple[int, int], int]] = {}
    latest: Dict[int, Any] = {}
    out: Dict[int, dict] = {}
    for player_id, area_id, tier, completed, updated_at in rows:
        pid, area, tier = int(player_id), int(area_id), int(tier)
        done = int(completed or 0)
        entry = out.setdefault(pid, {"areas": {}})
        entry["areas"].setdefault(str(area), {})[str(tier)] = done
        counts.setdefault(pid, {})[(area, tier)] = done
        if isinstance(updated_at, datetime) and (
                not isinstance(latest.get(pid), datetime) or updated_at > latest[pid]):
            latest[pid] = updated_at

    synced: Dict[int, Any] = {}
    if out:
        synced = {int(pid): at for pid, at in session.execute(text("""
            SELECT player_id, last_synced_at FROM player_state WHERE player_id IN :ids
        """).bindparams(ids=tuple(out)))}

    reference = {int(a["area_id"]): a for a in diary_reference()}
    for pid, entry in out.items():
        by_tier = counts[pid]
        area_ids = sorted(set(reference) | {area for area, _ in by_tier})
        areas = []
        for area_id in area_ids:
            known = reference.get(area_id)
            sizes = ({int(t["tier"]): len(t["tasks"]) for t in known["tiers"]}
                     if known else {})
            tier_ids = sorted(set(sizes) | {t for a, t in by_tier if a == area_id})
            tiers = []
            for tier in tier_ids:
                done = by_tier.get((area_id, tier), 0)
                total = sizes.get(tier)
                tiers.append({
                    "tier": tier,
                    "name": TIER_NAMES[tier] if 0 <= tier < len(TIER_NAMES) else None,
                    "completed": done,
                    "total": total,
                    "complete": None if total is None else done >= total,
                })
            areas.append({
                "area_id": area_id,
                "name": known["name"] if known else None,
                "tiers": tiers,
                # Unknown if any tier's size is; otherwise every tier done.
                "complete": (None if any(t["complete"] is None for t in tiers)
                             else bool(tiers) and all(t["complete"] for t in tiers)),
            })
        entry["list"] = areas
        entry["tiers_complete"] = sum(1 for a in areas for t in a["tiers"] if t["complete"])
        entry["tiers_total"] = sum(len(a["tiers"]) for a in areas)
        # A count's row is only rewritten when the count changes, so this is
        # the last *change*; synced_at is the last time the plugin re-read it.
        entry["updated_at"] = _iso(latest.get(pid))
        entry["synced_at"] = _iso(synced.get(pid))
    return out


def _load_personal_bests(session, player_ids: List[int], ctx) -> Dict[int, dict]:
    # Bounded (~85 tracked bosses per player), so the whole set is safe to
    # return. MIN() collapses the per-attempt rows to the best per bracket.
    #
    # ``npc_id IS NOT NULL`` is not decoration: 100 legacy rows (43 players,
    # all written May-Sep 2025, before the writers started resolving the NPC
    # before inserting) carry a time with no boss attached. A PB that cannot
    # name what was killed is not reportable, and `int(None)` in the loop
    # below used to raise -- which cost every player on the page their whole
    # personal_bests section, not just the one holding the bad row.
    #
    # ``npc_name`` rides along from ``npc_list`` (suggestion #232): without it
    # every consumer kept a hand-made id -> name table that went stale on each
    # new boss. LEFT JOIN so a PB whose npc row is missing still reports, with
    # a null name, rather than vanishing.
    rows = session.execute(text("""
        SELECT pb.player_id, pb.npc_id, pb.team_size, MIN(pb.personal_best) AS best,
               MAX(n.npc_name) AS npc_name
        FROM personal_best pb
        LEFT JOIN npc_list n ON n.npc_id = pb.npc_id
        WHERE pb.player_id IN :ids AND pb.npc_id IS NOT NULL
          AND pb.personal_best IS NOT NULL AND pb.personal_best > 0
        GROUP BY pb.player_id, pb.npc_id, pb.team_size
        ORDER BY pb.player_id, pb.npc_id
    """).bindparams(ids=tuple(player_ids)))

    out: Dict[int, dict] = {}
    for player_id, npc_id, team_size, best, npc_name in rows:
        entry = out.setdefault(int(player_id), {"bests": []})
        if npc_id is None:
            # Belt and braces with the WHERE clause above: the loop must not
            # be the thing standing between a nullable column and a section
            # that fails for everyone.
            continue
        entry["bests"].append({
            "npc_id": int(npc_id),
            "npc_name": npc_name or None,
            "team_size": team_size or "Solo",
            "best_ms": int(best),
        })
    return out


def _load_points(session, player_ids: List[int], ctx) -> Dict[int, dict]:
    rows = session.execute(text("""
        SELECT player_id, COALESCE(SUM(amount), 0) FROM point_credits
        WHERE player_id IN :ids AND source NOT LIKE '%Upgrade%'
        GROUP BY player_id
    """).bindparams(ids=tuple(player_ids)))
    return {int(pid): {"lifetime_earned": int(total or 0)} for pid, total in rows}


def _load_badges(session, player_ids: List[int], ctx) -> Dict[int, dict]:
    rows = session.execute(text("""
        SELECT pb.player_id, b.`key`, b.name, pb.group_id, pb.awarded_at
        FROM player_badges pb JOIN badges b ON b.badge_id = pb.badge_id
        WHERE pb.player_id IN :ids AND pb.status = 'active' AND b.active = 1
        ORDER BY pb.player_id, pb.awarded_at DESC
    """).bindparams(ids=tuple(player_ids)))

    out: Dict[int, dict] = {}
    for player_id, key, name, group_id, awarded_at in rows:
        entry = out.setdefault(int(player_id), {"badges": []})
        entry["badges"].append({
            "key": key, "name": name, "group_id": group_id,
            "awarded_at": _iso(awarded_at),
        })
    return out


def _load_pets(session, player_ids: List[int], ctx) -> Dict[int, dict]:
    rows = session.execute(text("""
        SELECT player_id, item_id, pet_name, date_added FROM player_pets
        WHERE player_id IN :ids ORDER BY player_id, date_added
    """).bindparams(ids=tuple(player_ids)))

    out: Dict[int, dict] = {}
    for player_id, item_id, pet_name, date_added in rows:
        entry = out.setdefault(int(player_id), {"pets": []})
        entry["pets"].append({
            "item_id": int(item_id) if item_id is not None else None,
            "name": pet_name,
            "received": _iso(date_added),
        })
    return out


def _load_deaths(session, player_ids: List[int], ctx) -> Dict[int, dict]:
    rows = session.execute(text("""
        SELECT player_id, COUNT(*), MAX(date_added) FROM player_deaths
        WHERE player_id IN :ids GROUP BY player_id
    """).bindparams(ids=tuple(player_ids)))
    return {int(pid): {"count": int(count), "last": _iso(last)}
            for pid, count, last in rows}


def _load_loot(session, player_ids: List[int], ctx) -> Dict[int, dict]:
    """Headline GP from Redis — the same keys the leaderboard reads.

    Deliberately not recomputed from ``drops``: the leaderboard and this API
    must never disagree, and Redis already holds the answer batched.
    """
    from web_api.common import get_current_partition, player_month_totals

    partition = ctx.get("partition") or get_current_partition()
    month = player_month_totals(player_ids, partition)

    all_time = {}
    try:
        from utils.redis import RedisClient

        conn = RedisClient().client
        pipe = conn.pipeline()
        for pid in player_ids:
            pipe.get(f"player:{pid}:all:total_loot")
        for pid, raw in zip(player_ids, pipe.execute()):
            all_time[pid] = int(raw) if raw else 0
    except Exception:
        all_time = {pid: None for pid in player_ids}

    return {int(pid): {"partition": partition,
                       "month_gp": int(month.get(pid, 0) or 0),
                       "all_time_gp": all_time.get(pid)}
            for pid in player_ids}


def _load_loot_npcs(session, player_ids: List[int], ctx) -> Dict[int, dict]:
    """Per-NPC loot from the hourly rollup over a date range.

    Ranges on ``date_hour`` (a zero-padded 'YYYY-MM-DD-HH' string, so
    lexicographic order is chronological) under ``idx_player_npc_date_hour``.
    Never an equality on ``partition``, which degrades to a player-only scan.
    """
    start, end = ctx["date_hour_range"]
    limit = ctx.get("per_player_limit", 10)

    # The top-N is taken inside the query. Aggregating every NPC and trimming
    # in Python meant fetching ~5,600 rows to keep ~950 of them; ROW_NUMBER
    # discards the rest before they cross the wire (measured 144ms -> 82ms).
    rows = session.execute(text("""
        SELECT player_id, npc_id, gp, drops FROM (
            SELECT player_id, npc_id,
                   SUM(total_value) AS gp, SUM(drop_count) AS drops,
                   ROW_NUMBER() OVER (
                       PARTITION BY player_id ORDER BY SUM(total_value) DESC
                   ) AS rn
            FROM player_npc_hourly_totals
            WHERE player_id IN :ids AND date_hour BETWEEN :start AND :end
            GROUP BY player_id, npc_id
        ) ranked
        WHERE rn <= :limit
        ORDER BY player_id, gp DESC
    """).bindparams(ids=tuple(player_ids), start=start, end=end, limit=limit))

    out: Dict[int, dict] = {}
    for player_id, npc_id, gp, drop_count in rows:
        entry = out.setdefault(int(player_id), {"from": start, "to": end, "npcs": []})
        entry["npcs"].append({"npc_id": int(npc_id), "gp": int(gp or 0),
                              "drops": int(drop_count or 0)})
    return out


def _load_loot_items(session, player_ids: List[int], ctx) -> Dict[int, dict]:
    start, end = ctx["date_hour_range"]
    limit = ctx.get("per_player_limit", 10)

    # Same pushdown as the NPC breakdown, and it matters far more here: the
    # item rollup is the biggest table this API reads, and trimming in Python
    # meant building 33,481 dicts to keep 977. End to end, 2,289ms -> ~700ms.
    rows = session.execute(text("""
        SELECT player_id, item_id, gp, qty, drops FROM (
            SELECT player_id, item_id,
                   SUM(total_value) AS gp, SUM(quantity) AS qty,
                   SUM(drop_count) AS drops,
                   ROW_NUMBER() OVER (
                       PARTITION BY player_id ORDER BY SUM(total_value) DESC
                   ) AS rn
            FROM player_item_hourly_totals
            WHERE player_id IN :ids AND date_hour BETWEEN :start AND :end
            GROUP BY player_id, item_id
        ) ranked
        WHERE rn <= :limit
        ORDER BY player_id, gp DESC
    """).bindparams(ids=tuple(player_ids), start=start, end=end, limit=limit))

    out: Dict[int, dict] = {}
    for player_id, item_id, gp, quantity, drop_count in rows:
        entry = out.setdefault(int(player_id), {"from": start, "to": end, "items": []})
        entry["items"].append({"item_id": int(item_id), "gp": int(gp or 0),
                               "quantity": int(quantity or 0),
                               "drops": int(drop_count or 0)})
    return out


#: Longest window the drop feed will read, in hours. Seven days of a 100-player
#: page is ~800 ms on production; the ceiling is 10 s. Wider windows are what
#: the rollup-backed loot sections are for.
DROPS_MAX_WINDOW_HOURS = 24 * 7
DROPS_DEFAULT_WINDOW_HOURS = 24
#: Rows per player per request. Newest first, so a busy player's older drops
#: in the window fall off the end — the payload says so (``truncated``) and
#: carries ``oldest`` so a caller can narrow ``until`` and continue.
DROPS_DEFAULT_PER_PLAYER = 50
DROPS_MAX_PER_PLAYER = 200

#: The index the loot pages, the recap and the profile all force for this
#: exact shape. Kept in sync with the drops schema (ix_drops_player_id_date_added).
_DROPS_INDEX_HINT = "FORCE INDEX (ix_drops_player_id_date_added)"


#: ``npc_list`` is ~3,700 rows and only ever grows; one read per process every
#: five minutes is plenty, and it keeps the boss filter from adding a query to
#: every filtered request.
_NPC_CACHE_TTL = 300
_npc_cache: dict = {"rows": None, "at": 0.0}
_SLUG_SHAPE = __import__("re").compile(r"^[a-z0-9_]+$")


def _boss_metric_of(npc_name: str):
    """NPC display name -> WOM boss slug, or None.

    Lazily imports ``utils.wiseoldman``: that module pulls in the WOM client,
    Redis and the shared DB engine at import time, none of which the data API
    needs on its import path. Indirected through a module function so tests
    can stub it.

    ``db`` is imported first on purpose. ``db.ops`` imports ``utils.wiseoldman``
    and ``utils.wiseoldman`` imports ``db``; every long-running process enters
    that cycle from the ``db`` side and it resolves, but entering from the
    ``utils.wiseoldman`` side raises ImportError on a partially initialised
    module. The auth hook already imports ``db`` before any route runs, so in
    production this line is a no-op; it exists so scripts and tests that call
    the resolver cold get the same order.
    """
    import db  # noqa: F401  (see docstring: must precede utils.wiseoldman)
    from utils.wiseoldman import wom_boss_metric

    return wom_boss_metric(npc_name)


def _npc_rows(session) -> list:
    import time

    now = time.monotonic()
    if _npc_cache["rows"] is None or now - _npc_cache["at"] > _NPC_CACHE_TTL:
        rows = session.execute(text("SELECT npc_id, npc_name FROM npc_list")).fetchall()
        _npc_cache["rows"] = [(int(r[0]), r[1] or "") for r in rows]
        _npc_cache["at"] = now
    return _npc_cache["rows"]


def resolve_npc_ids(session, raw: str) -> list[int]:
    """A boss name or WOM boss slug -> every matching ``npc_list`` id, sorted.

    Two passes, unioned. Name equality goes through ``npc_match_key`` — the
    one spelling-insensitive identity rule in this codebase — so "Barrows",
    "barrows", "The Whisperer"/"Whisperer" and the Hunllef/Gauntlet aliases
    all land. A token shaped like a slug (``barrows_chests``, ``sol_heredit``)
    is also compared with each row's own WOM slug, which is how a caller
    holding a Wise Old Man competition metric asks for the drops without
    knowing DropTracker's spelling. A slug can legitimately hit several rows
    (Sol Heredit and Fortis Colosseum both score under ``sol_heredit``), and
    a base raid slug never picks up its harder modes (they have their own).
    """
    from utils.npc_names import npc_match_key

    token = (raw or "").strip()
    if not token:
        return []
    wanted_key = npc_match_key(token)
    wanted_slug = token.lower() if _SLUG_SHAPE.match(token.lower()) else None

    ids: set = set()
    for npc_id, npc_name in _npc_rows(session):
        if wanted_key and npc_match_key(npc_name) == wanted_key:
            ids.add(npc_id)
        elif wanted_slug is not None and _boss_metric_of(npc_name) == wanted_slug:
            ids.add(npc_id)
    return sorted(ids)


def _drops_window_hours(ctx) -> float:
    window = ctx.get("drops_window")
    if not window:
        return DROPS_DEFAULT_WINDOW_HOURS
    since, until = window
    return max(0.0, (until - since).total_seconds() / 3600.0)


def _drops_cost_scale(ctx) -> int:
    """Whole 24-hour blocks in the window, at least one.

    A day costs the base price, a week costs seven times it. Rounded up so a
    25-hour window is priced as two days rather than as one-and-a-bit — the
    cost has to be an integer the limiter can charge before the query runs.
    """
    import math

    return max(1, math.ceil(_drops_window_hours(ctx) / 24.0))


def _drop_image_url(url):
    """The submitted screenshot if it is one we host, else None.

    Screenshots live on the image CDN (``video.droptracker.io/dt_img/``);
    ``web_api.common.proof_url`` alone accepts only the site's own host and
    would null every one of them. Older rows point at the Discord CDN, whose
    links expire, so those are withheld rather than handed out broken.
    """
    from utils.image_storage import key_from_url
    from web_api.common import proof_url

    if not isinstance(url, str) or not url:
        return None
    if key_from_url(url):
        return url.strip()
    return proof_url(url)


def _load_drops(session, player_ids: List[int], ctx) -> Dict[int, dict]:
    """Individual drops per player, newest first, inside a bounded window.

    This is the *one* sanctioned read of ``drops`` in this module (see the
    module docstring). The shape is fixed: ``player_id IN`` + a ``date_added``
    range, with the composite index forced so the planner cannot pick the
    ``player_id``-only index and walk a player's whole history. The window is
    capped in ``serving.drops_window`` and the per-player row cap is applied
    inside the query (``ROW_NUMBER``), so the rows crossing the wire are
    bounded by ``players x max_drops`` regardless of how busy the clan is.

    Every entry carries ``received_at`` as unix seconds (UTC) — the time the
    submission was accepted, which is what the intake path writes to
    ``date_added`` — alongside the ISO form. ``drop_id`` is attached only when
    the ``drop_ids`` modifier is also included: it is the stable identity an
    integration needs for exactly-once processing, and it is opt-in so a
    consumer that only wants "what dropped" is not handed one more id per row.
    """
    since, until = ctx["drops_window"]
    per_player = int(ctx.get("drops_per_player") or DROPS_DEFAULT_PER_PLAYER)
    with_ids = "drop_ids" in (ctx.get("sections") or ())
    npc_ids = [int(i) for i in (ctx.get("drops_npc_ids") or [])]

    # The boss filter sits INSIDE the ranked subquery so the per-player cap
    # counts only that boss's drops — a competition board wants "your 200
    # most recent Barrows drops", not "your 200 most recent drops, some of
    # which are Barrows". Same index either way: npc_id is filtered on rows
    # the composite index already narrowed to this player and window.
    npc_clause = "AND d.npc_id IN :npc_ids" if npc_ids else ""
    # Same placement and reasoning for the value floor: "your 50 most recent
    # drops worth 1M+" rather than "50 drops, keep the 1M+ ones". Compared on
    # the stack total (value x quantity), the number the site shows.
    min_value = int(ctx.get("drops_min_value") or 0)
    value_clause = "AND d.value * d.quantity >= :min_value" if min_value > 0 else ""
    statement = text(f"""
        SELECT player_id, drop_id, item_id, item_name, npc_id, npc_name,
               quantity, value, date_added, image_url
        FROM (
            SELECT d.player_id, d.drop_id, d.item_id, i.item_name,
                   d.npc_id, n.npc_name, d.quantity, d.value, d.date_added,
                   d.image_url,
                   ROW_NUMBER() OVER (
                       PARTITION BY d.player_id
                       ORDER BY d.date_added DESC, d.drop_id DESC
                   ) AS rn
            FROM drops d {_DROPS_INDEX_HINT}
            LEFT JOIN items i ON i.item_id = d.item_id
            LEFT JOIN npc_list n ON n.npc_id = d.npc_id
            WHERE d.player_id IN :ids
              AND d.date_added >= :start AND d.date_added < :end
              AND d.hidden = 0
              {npc_clause}
              {value_clause}
        ) ranked
        WHERE rn <= :lim
        ORDER BY player_id, date_added DESC, drop_id DESC
    """).bindparams(ids=tuple(player_ids), start=since, end=until, lim=per_player)
    if npc_ids:
        statement = statement.bindparams(npc_ids=tuple(npc_ids))
    if min_value > 0:
        statement = statement.bindparams(min_value=min_value)
    rows = session.execute(statement)

    window = {"from": _unix(since), "to": _unix(until)}
    if npc_ids:
        window["npc_ids"] = npc_ids
    if min_value > 0:
        window["min_value"] = min_value
    out: Dict[int, dict] = {
        pid: {**window, "count": 0, "truncated": False, "oldest": None, "drops": []}
        for pid in player_ids
    }
    for (player_id, drop_id, item_id, item_name, npc_id, npc_name,
         quantity, value, date_added, image_url) in rows:
        entry = out[int(player_id)]
        quantity = int(quantity or 0)
        value = int(value or 0)
        drop = {
            "item_id": int(item_id) if item_id is not None else None,
            "item_name": item_name,
            "npc_id": int(npc_id) if npc_id is not None else None,
            "npc_name": npc_name,
            "quantity": quantity,
            "value_each": value,
            "total_value": value * quantity,
            "received_at": _unix(date_added),
            "received_at_iso": _iso(date_added),
            "image_url": _drop_image_url(image_url),
        }
        if with_ids:
            drop["drop_id"] = int(drop_id)
        entry["drops"].append(drop)

    for entry in out.values():
        entry["count"] = len(entry["drops"])
        if entry["drops"]:
            entry["oldest"] = entry["drops"][-1]["received_at"]
        # A full page means the cap bit; there may be older drops in the
        # window that were not returned. Equal-to-cap is reported as
        # truncated even when it is exactly the cap, because the query
        # cannot tell the two apart without fetching one more row per player.
        entry["truncated"] = len(entry["drops"]) >= per_player
    return out


def _load_drop_ids(session, player_ids: List[int], ctx) -> Dict[int, dict]:
    """Never called: ``drop_ids`` is a modifier read by ``_load_drops``."""
    return {}


def _load_plugin_config(session, player_ids: List[int], ctx) -> Dict[int, dict]:
    """The player's DropTracker plugin settings, as their client last sent them.

    Same fields as the website's plugin-config page (shared through
    ``utils.plugin_config_view``), current snapshot only. ``None`` for a
    player whose plugin has never sent one (plugin 6.0.16+ sends it after
    login and whenever a setting changes).

    A global key does not see ``env.custom_api_endpoint``: that can be a
    private server's address, and a global key is a third party rather than
    the player's own clan or the player themselves.
    """
    from types import SimpleNamespace

    from utils.plugin_config_view import snapshot_fields

    # Fail closed: only the scopes that read their own players get it.
    redact = ctx.get("key_scope") not in ("user", "group")
    rows = session.execute(text("""
        SELECT player_id, config_json, plugin_version, runelite_version,
               used_api, captured_at
        FROM player_plugin_config WHERE player_id IN :ids
    """).bindparams(ids=tuple(player_ids)))

    out: Dict[int, dict] = {}
    for player_id, config_json, plugin_version, runelite_version, used_api, captured in rows:
        row = SimpleNamespace(
            config_json=config_json,
            plugin_version=plugin_version,
            runelite_version=runelite_version,
            used_api=None if used_api is None else bool(used_api),
        )
        out[int(player_id)] = {
            "captured_at": _iso(captured),
            **snapshot_fields(row, redact_private=redact),
        }
    return out


def _load_meta(session, player_ids: List[int], ctx) -> Dict[int, dict]:
    """Where each player sits on the boards, and which groups they are in.

    Free (cost 0) because it is two pipelined Redis round trips for the whole
    page plus one indexed query — no per-player work. The ranks come from the
    same sorted sets the site's leaderboards render, so they cannot disagree
    with a player's profile page.
    """
    from data_api.group_meta import player_ranks
    from web_api.common import get_current_partition

    partition = ctx.get("partition") or get_current_partition()
    ranks = player_ranks(player_ids, partition)

    memberships: Dict[int, list] = {pid: [] for pid in player_ids}
    rows = session.execute(text("""
        SELECT a.player_id, g.group_id, g.group_name
        FROM user_group_association a
        JOIN groups g ON g.group_id = a.group_id
        WHERE a.player_id IN :ids AND a.group_id > 2
        ORDER BY a.player_id, g.group_id
    """).bindparams(ids=tuple(player_ids)))
    for player_id, group_id, name in rows:
        memberships[int(player_id)].append({"group_id": int(group_id), "name": name})

    return {pid: {"partition": partition, **ranks.get(pid, {}),
                  "groups": memberships.get(pid, [])}
            for pid in player_ids}


# ── registry ─────────────────────────────────────────────────────────────────

_SECTIONS = (
    Section("identity", 0, _load_identity,
            "Name, account type, combat/total level, EHB, last sync, and "
            "last_seen: when the player's DropTracker plugin was last seen "
            "(any submission, account sync or event poll; accurate to about "
            "5 minutes; null if never seen)."),
    Section("discord", 1, _load_discord,
            "The Discord account that has claimed this player, from /claim-rsn: "
            "discord_id (a string) and claimed. One indexed lookup for the whole "
            "page — priced rather than free so polling it is budgeted like any "
            "other read. Must be asked for by name: not part of 'all', so an "
            "existing include=all integration does not start receiving personal "
            "identifiers it did not ask for.",
            in_all=False),
    Section("stats", 1, _load_stats,
            "Experience in all 24 skills, and their total."),
    Section("clog", 8, _load_clog,
            "Collection log progress: obtained / total, and rows we track."),
    Section("clog_slots", 161, _load_clog_slots,
            "Every recorded collection log slot with its quantity (~1.5k rows/player)."),
    Section("combat_achievements", 1, _load_combat_achievements,
            "Combat achievement points, the tier they reach, and the next tier "
            "with the points still needed and progress through the current "
            "tier (%). Points refresh on every task completion; "
            "tasks_completed comes from account sync."),
    # 20 since the per-quest list (2026-11-24): ~1 ms and ~14 KB per player
    # with serialisation, measured over 100 synced players. Was 4.
    # 4: ~3 ms per 100 players to decode 655 bits each, and up to ~3 KB of
    # ids per player, against combat_achievements' 1 for four numbers. Kept
    # out of include=all so that callers' payload and price do not change.
    Section("ca_tasks", 4, _load_ca_tasks,
            "Which combat achievement tasks the player has completed: "
            "completed is a sorted array of task ids (name, tier, monster and "
            "description from /v2/combat-achievements), with count, "
            "updated_at (last change) and synced_at (last account sync). "
            "Decoded from account sync, so absent for a player who has never "
            "synced (the plugin's Use API setting is off). Not in "
            "include=all; ask for it by name.",
            in_all=False),
    Section("quests", 20, _load_quests,
            "Every quest's state from account sync: list holds one "
            "{id, name, state, kind} per quest (state is not_started, "
            "in_progress or finished; kind is quest, miniquest or subquest, "
            "the last being the Recipe for Disaster parts; name is null for "
            "a quest newer than our name list). The counts by state beside it "
            "are quests only, as the game counts them; miniquests holds the "
            "same counts for miniquests, and subquests are in neither. "
            "Empty for a player who has not synced. Plus quest_points (the "
            "highest of the game's own count from account sync, "
            "quest-completion notifications, and the synced list summed at "
            "the wiki's per-quest values; quest_points_source is game, "
            "notification or quest_list, quest_points_at when it was seen; "
            "null with none), "
            "total_quest_points (the game's total), quest_cape, and the "
            "grandmaster quests completed with the plugin running."),
    Section("diaries", 8, _load_diaries,
            "Achievement diary progress. list holds one {area_id, name, "
            "complete, tiers} per area in the game's area order (0 Karamja, "
            "1 Ardougne, 2 Falador, 3 Fremennik, 4 Kandarin, 5 Desert, "
            "6 Lumbridge & Draynor, 7 Morytania, 8 Varrock, 9 Wilderness, "
            "10 Western Provinces, 11 Kourend & Kebos); each tier is "
            "{tier, name, completed, total, complete} with tier 0 Easy to "
            "3 Elite and completed counting tasks done. tiers_complete/"
            "tiers_total summarise it; updated_at is the last account sync "
            "that changed a count and synced_at the last account sync at "
            "all. areas is the same counts as a bare {area_id: {tier: "
            "completed}} map, kept for older readers. Empty "
            "for a player who has not synced."),
    Section("personal_bests", 8, _load_personal_bests,
            "Best time per boss and team-size bracket, with the boss's "
            "npc_id and npc_name (see /v2/npcs)."),
    Section("points", 8, _load_points,
            "Lifetime points earned."),
    Section("badges", 1, _load_badges,
            "Currently held badges."),
    Section("pets", 3, _load_pets,
            "Pets received."),
    Section("deaths", 3, _load_deaths,
            "Recorded death count and most recent."),
    Section("meta", 0, _load_meta,
            "Board standing (monthly and all-time rank) and group memberships. "
            "Free: two pipelined Redis round trips for the whole page. On a "
            "group request it also attaches the group's own stats."),
    Section("loot", 1, _load_loot,
            "Headline loot GP this month and all time (matches the leaderboard)."),
    Section("loot_npcs", 16, _load_loot_npcs,
            "Top NPCs by loot value over the requested window."),
    Section("loot_items", 121, _load_loot_items,
            "Top items by loot value over the requested window."),
    Section("plugin_config", 1, _load_plugin_config,
            "The player's DropTracker plugin settings as their client last "
            "reported them (plugin 6.0.16+): captured_at, plugin and RuneLite "
            "versions, transport, settings by section, the keys changed from "
            "their defaults (customized), and client environment. null if the "
            "plugin has never sent one. Self-reported by the client. Global "
            "keys do not receive env.custom_api_endpoint. Must be asked for "
            "by name: not part of 'all'.",
            in_all=False),
    Section("drops", 50, _load_drops,
            "Individual drops, newest first, inside a bounded window "
            "(?since / ?until as unix seconds, default the last 24 hours, "
            "maximum 7 days; ?max_drops rows per player, default 50, maximum "
            "200). Each carries received_at as unix seconds UTC and image_url "
            "(the submitted screenshot, or null). Optional ?npc= (a boss name "
            "or Wise Old Man boss slug) restricts the feed to that boss, and "
            "?min_value= (gp, stack total) to drops worth at least that much; "
            "the per-player cap then counts only matching drops. Priced "
            "per 24 hours of window. Not part of 'all'.",
            in_all=False, scale=_drops_cost_scale),
    Section("drop_ids", 0, _load_drop_ids,
            "Modifier: adds drop_id to every entry of 'drops'. Free, emits "
            "nothing on its own, and has no effect without 'drops'.",
            modifier=True, in_all=False),
)

REGISTRY: Dict[str, Section] = {s.key: s for s in _SECTIONS}
ALL_SECTION_KEYS = tuple(s.key for s in _SECTIONS)


def parse_include(raw: str) -> List[str]:
    """``?include=`` → an ordered, de-duplicated list of known section keys.

    ``all`` expands to everything. Unknown names raise ``ValueError`` rather
    than being ignored: a caller who misspells a section should be told, not
    handed a response silently missing the data they asked for.
    """
    if not raw or not raw.strip():
        return list(DEFAULT_SECTIONS)

    requested, seen = [], set()
    for part in raw.split(","):
        name = part.strip().lower()
        if not name:
            continue
        if name == "all":
            for key in ALL_SECTION_KEYS:
                if not REGISTRY[key].in_all:
                    continue
                if key not in seen:
                    seen.add(key)
                    requested.append(key)
            continue
        if name not in REGISTRY:
            raise ValueError(name)
        if name not in seen:
            seen.add(name)
            requested.append(name)

    for key in DEFAULT_SECTIONS:
        if key not in seen:
            requested.insert(0, key)
            seen.add(key)
    return requested


def cost_of(sections: Iterable[str], player_count: int, ctx: dict | None = None) -> int:
    """What this request will be charged against the caller's budget.

    ``ctx`` lets a section whose real work depends on a parameter (the drop
    feed's window) price itself accordingly; without it every section is
    charged at its base weight.
    """
    per_player = 0
    for key in sections:
        section = REGISTRY.get(key)
        if section is None:
            continue
        cost = section.cost
        if section.scale is not None and ctx is not None:
            cost = int(cost * max(1, int(section.scale(ctx))))
        per_player += cost
    return max(1, per_player * max(1, player_count))


def _run_loader(session, section: Section, player_ids: List[int],
                ctx: dict) -> tuple:
    """``(produced, failed_ids)`` — a section's data, minus whoever broke it.

    A loader reads the whole page in one query, so anything that raises while
    walking the result set aborts it for *every* player on that page. One
    legacy ``personal_best`` row with a NULL ``npc_id`` therefore returned
    ``{"error": "unavailable"}`` for all 100 members of a roster, and the
    section looked broken for clans where 99 players were perfectly fine.

    So a page failure is not the answer, it is the prompt for a second
    question: re-run the loader one player at a time and let only the players
    who actually fail carry the error. Bounded by the page ceiling and only
    ever reached once something is already wrong, which is the moment to
    spend a few extra indexed lookups rather than throw good data away.

    A statement timeout is re-raised either way: that is the server saying the
    work is too heavy, and retrying it per player is exactly the wrong move.

    An empty page never reaches a loader. A roster with no visible members, or
    a cursor past the last player, resolves to no ids at all, and every loader
    filters on ``player_id IN :ids``: an empty tuple renders as ``IN ()``,
    which MariaDB rejects as a syntax error instead of matching nothing. Every
    such page used to log one traceback per section and "retry" for no one.
    """
    if not player_ids:
        return {}, []

    from data_api.core import is_statement_timeout

    try:
        return section.loader(session, player_ids, ctx), []
    except Exception as exc:
        if is_statement_timeout(exc):
            raise
        logger.exception(
            "data_api section %r failed for %d player(s); retrying per player",
            section.key, len(player_ids))

    if len(player_ids) == 1:
        return {}, list(player_ids)

    # A DBAPI error leaves the connection needing one before it is reusable;
    # a plain TypeError in the row loop does not, and rolling back a
    # read-only session costs nothing.
    try:
        session.rollback()
    except Exception:
        pass

    produced: Dict[int, dict] = {}
    failed: List[int] = []
    for player_id in player_ids:
        try:
            produced.update(section.loader(session, [player_id], ctx))
        except Exception as exc:
            if is_statement_timeout(exc):
                raise
            logger.error("data_api section %r is unavailable for player %s: %s",
                         section.key, player_id, exc)
            failed.append(player_id)
            try:
                session.rollback()
            except Exception:
                pass
    return produced, failed


def load_sections(session, sections: Iterable[str], player_ids: List[int],
                  ctx: dict) -> Dict[int, dict]:
    """Run each loader once for the whole page and merge by player.

    A loader that raises takes down only its own section, and within that
    section only the players it actually cannot serve (see :func:`_run_loader`):
    the rest of the response is still useful, and the caller is told which
    part is missing rather than getting a 500 for the whole page.
    """
    merged: Dict[int, dict] = {pid: {} for pid in player_ids}
    for key in sections:
        section = REGISTRY.get(key)
        if section is None or section.modifier:
            # A modifier is consumed by the section it modifies (it reads
            # ctx["sections"]); it has no payload and no key of its own.
            continue
        produced, failed = _run_loader(session, section, player_ids, ctx)
        failed_ids = set(failed)
        for pid in player_ids:
            if pid in failed_ids:
                merged[pid][key] = {"error": "unavailable"}
            elif key == "identity":
                merged[pid].update(produced.get(pid, {}))
            else:
                merged[pid][key] = produced.get(pid)
    return merged
