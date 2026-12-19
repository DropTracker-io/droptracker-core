"""Public item pages (the web front-end's `/items/{id}`).

  GET /api/v1/items/<item_id>  (public, cached)

Everything the site knows about one item: identity + GE value, lifetime /
current-month receive totals (from ``player_item_hourly_totals``, which covers
the full drops history), the players who received it most recently, all-time
top receivers, and which NPCs drop it (wiki table ``xenforo.dt_npc_loot``).

Stats cost: the hourly-totals scan is a single (item_id) index range, but the
value columns live on the row, so ubiquitous items pay millions of row lookups
(~15s for Coins). Those are computed once per _STATS_TTL; for items above
_INLINE_STATS_MAX_ROWS the cold compute runs in a background task and the
endpoint reports ``stats_status: "building"`` instead of blocking the request.
"""
from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta

from quart import Blueprint, jsonify
from sqlalchemy import bindparam, text

from db import ItemList, Player
from db.item_sources import (
    SOURCES_LIMIT as _SOURCES_LIMIT,
    observed_source_rows as _observed_source_rows,
    source_npc_rows,
    variant_item_ids,
)
from utils.ge_value import get_true_item_value
from utils.redis import redis_client
from web_api.common import (
    abort_problem,
    cache_get,
    cache_set,
    canonical_slug_for,
    db_session,
    get_current_partition,
    hidden_player_ids,
    money,
    with_cache_headers,
)

items_bp = Blueprint("v1_items", __name__)

IMG_BASE = "https://www.droptracker.io/img"
WIKI_BASE = "https://oldschool.runescape.wiki/w"

_STATS_TTL = 1800.0  # heavy aggregate (worst observed compute ~15s for Coins)
_RECENT_TTL = 60.0
_SOURCES_TTL = 3600.0

# Items whose hourly-totals row count exceeds this get their cold stats build
# deferred to a background task (row count itself is index-covered → cheap).
_INLINE_STATS_MAX_ROWS = 60_000
_STATS_LOCK_KEY = "item:stats:{item_id}:building"
_STATS_LOCK_TTL = 300

_RECENT_LIMIT = 15
_TOP_RECEIVERS_LIMIT = 10

# The source queries themselves live in ``db/item_sources.py`` — the events
# worker needs the same answer for effort attribution and must not import a
# route module. Imported above under their historical names; this module keeps
# only the presentation layer (icons, alias collapsing, caching).


def _rc():
    return getattr(redis_client, "client", None)


def _item_or_404(item_id: int, s) -> ItemList:
    item = s.query(ItemList).filter(ItemList.item_id == item_id).first()
    if item is None:
        abort_problem(404, "Unknown item", f"No item with id {item_id}.")
    return item


def _player_names(s, ids: set) -> dict:
    if not ids:
        return {}
    rows = (
        s.query(Player.player_id, Player.player_name)
        .filter(Player.player_id.in_(ids))
        .all()
    )
    return {int(pid): name for pid, name in rows}


# --------------------------------------------------------------------------- #
# Pet ledger (player_pets).                                                   #
# --------------------------------------------------------------------------- #
# A pet submission writes a ``player_pets`` row and, for most pets, nothing in
# ``drops`` — so the hourly totals and the recent-drops scan never see it, and a
# pet page (Orion: 316 owners, 0 drop rows) read as "never received". Some pets
# DO also arrive as a drop (raid loot: Nid, Youngllef land in both, a second
# apart), so a pet row only counts when no drop row of the same item by the
# same player sits within _PET_DROP_MATCH_WINDOW of it. player_pets keeps one
# row per (player, pet) — the first one — so a later duplicate pet that came in
# as a drop is still counted from ``drops``.
_PET_DROP_MATCH_WINDOW = timedelta(hours=1)


def _uncovered_pets(pets, drop_rows, window: timedelta = _PET_DROP_MATCH_WINDOW) -> list:
    """The pet rows ``drops`` does not already account for.

    ``pets``: (pet_row_id, player_id, date_added|None); ``drop_rows``:
    (player_id, date_added|None) for the same item and those players. An
    undated pet row (old ledger import) is covered by any drop of the item by
    that player; a dated one only by a drop within ``window``.
    """
    by_player: dict[int, list] = {}
    for pid, ts in drop_rows:
        by_player.setdefault(int(pid), []).append(ts)
    out = []
    for row in pets:
        _pet_id, pid, ts = row
        seen = by_player.get(int(pid))
        if not seen:
            out.append(row)
            continue
        if ts is None:
            continue
        if any(d is not None and abs(d - ts) <= window for d in seen):
            continue
        out.append(row)
    return out


def _pet_rows(s, item_id: int, newest: int | None = None) -> list:
    """player_pets rows for the item (item_id index; a few hundred at most).
    ``newest`` = only the N most recent dated rows."""
    sql = "SELECT id, player_id, date_added FROM player_pets WHERE item_id = :iid"
    params = {"iid": item_id}
    if newest is not None:
        sql += " AND date_added IS NOT NULL ORDER BY date_added DESC LIMIT :lim"
        params["lim"] = newest
    rows = s.execute(text(sql), params).fetchall()
    return _one_per_player([(int(r[0]), int(r[1]), r[2]) for r in rows if r[1] is not None])


def _one_per_player(pets: list) -> list:
    """player_pets is meant to hold one row per (player, pet), but only
    unique_id is constrained, so a replay race can leave two. Keep the earliest
    (undated rows sort last), in the input's order."""
    first: dict[int, tuple] = {}
    for row in pets:
        cur = first.get(row[1])
        if cur is None or (row[2] is not None and (cur[2] is None or row[2] < cur[2])):
            first[row[1]] = row
    keep = {id(r) for r in first.values()}
    return [r for r in pets if id(r) in keep]


def _pets_not_in_drops(s, item_id: int, pets: list) -> list:
    if not pets:
        return []
    pids = sorted({p[1] for p in pets})
    drop_rows = s.execute(
        text(
            "SELECT player_id, date_added FROM drops "
            "WHERE item_id = :iid AND player_id IN :pids"
        ).bindparams(bindparam("pids", expanding=True)),
        {"iid": item_id, "pids": pids},
    ).fetchall()
    return _uncovered_pets(pets, drop_rows)


def _players_in_totals(s, item_id: int, pids, partition=None) -> set:
    """Which of ``pids`` already have hourly-totals rows for the item."""
    if not pids:
        return set()
    sql = (
        "SELECT DISTINCT player_id FROM player_item_hourly_totals "
        "WHERE item_id = :iid AND player_id IN :pids"
    )
    params = {"iid": item_id, "pids": sorted(pids)}
    if partition is not None:
        sql += " AND `partition` = :part"
        params["part"] = partition
    rows = s.execute(text(sql).bindparams(bindparam("pids", expanding=True)), params).fetchall()
    return {int(r[0]) for r in rows}


def _partition_of(ts: datetime) -> int:
    return ts.year * 100 + ts.month


def _ts(value) -> int | None:
    try:
        return int(value.timestamp()) if value else None
    except Exception:
        return None


def _rank_by_count(tracked, extra_pets, clog, hidden, limit: int) -> list:
    """Top receivers of a zero-value item, by how many they have obtained (pure).

    A player's count is the larger of what we tracked (drop quantity plus pet
    ledger rows ``drops`` lacks) and their collection log quantity, which
    includes everything obtained before they used the plugin. ``tracked`` and
    ``clog`` are each the top rows of their own source; whoever is in the true
    top ``limit`` is in at least one of them, so merging the two is exact.

    Returns (player_id, value, quantity, drop_count) rows like the value
    ranking: value 0, quantity = obtained, drop_count = tracked receipts.
    """
    counts: dict[int, list] = {}  # pid -> [tracked qty, tracked receipts, clog qty]
    for pid, q, c in tracked:
        counts.setdefault(int(pid), [0, 0, 0])
        counts[int(pid)][0] += int(q or 0)
        counts[int(pid)][1] += int(c or 0)
    for _pet_id, pid, _ts in extra_pets:
        counts.setdefault(int(pid), [0, 0, 0])
        counts[int(pid)][0] += 1
        counts[int(pid)][1] += 1
    for pid, q in clog:
        counts.setdefault(int(pid), [0, 0, 0])
        counts[int(pid)][2] = max(counts[int(pid)][2], int(q or 0))
    rows = [
        (pid, 0, max(tq, cq), tc)
        for pid, (tq, tc, cq) in counts.items()
        if pid not in hidden and max(tq, cq) > 0
    ]
    rows.sort(key=lambda r: (-r[2], -r[3], r[0]))
    return rows[:limit]


def _add_pets_to_stats(stats: dict, extra: list, partition: int,
                       known_players: set, known_month_players: set) -> dict:
    """Fold uncovered pet rows into ``_compute_stats``' result (pure).

    Pets are untradeable, so value is untouched: each row adds one receipt
    (count and quantity), and a receiver the totals did not already know.
    """
    if not extra:
        return stats
    life = stats["lifetime"]
    month = stats["month"]
    life["drop_count"] += len(extra)
    life["quantity"] += len(extra)
    life["unique_players"] += len({p[1] for p in extra} - known_players)
    latest = max((_ts(p[2]) or 0 for p in extra), default=0)
    if latest and latest > (life["last_drop_ts"] or 0):
        life["last_drop_ts"] = latest
    this_month = [p for p in extra if p[2] is not None and _partition_of(p[2]) == partition]
    month["drop_count"] += len(this_month)
    month["quantity"] += len(this_month)
    month["unique_players"] += len({p[1] for p in this_month} - known_month_players)
    return stats


# --------------------------------------------------------------------------- #
# Aggregate stats (single pass over player_item_hourly_totals, cached).       #
# --------------------------------------------------------------------------- #
def _compute_stats(item_id: int) -> dict:
    hidden = hidden_player_ids()
    partition = get_current_partition()
    with db_session() as s:
        # Aggregate in SQL rather than hydrating every per-player group into
        # Python. Backed by the covering index idx_item_stats_covering
        # (item_id, player_id, partition, total_value, quantity, drop_count,
        # last_drop_time), all three reads are index-only — ubiquitous items
        # (Coins: 800k+ hourly rows) went from millions of row lookups / 25s+
        # (read-timeout → the failing background stats build) to a ~1s index
        # scan. Mirrors `_npc_stats`.
        lifetime = s.execute(
            text(
                "SELECT COALESCE(SUM(total_value),0), COALESCE(SUM(quantity),0), "
                "       COALESCE(SUM(drop_count),0), COUNT(DISTINCT player_id), "
                "       MAX(last_drop_time) "
                "FROM player_item_hourly_totals WHERE item_id = :iid"
            ),
            {"iid": item_id},
        ).fetchone()
        month = s.execute(
            text(
                "SELECT COALESCE(SUM(total_value),0), COALESCE(SUM(quantity),0), "
                "       COALESCE(SUM(drop_count),0), COUNT(DISTINCT player_id) "
                "FROM player_item_hourly_totals WHERE item_id = :iid AND `partition` = :part"
            ),
            {"iid": item_id, "part": partition},
        ).fetchone()
        # Pet receipts that only exist in player_pets (see _uncovered_pets).
        extra_pets = _pets_not_in_drops(s, item_id, _pet_rows(s, item_id))
        extra_pids = {p[1] for p in extra_pets}
        known_players = _players_in_totals(s, item_id, extra_pids)
        known_month_players = _players_in_totals(s, item_id, extra_pids, partition)

        lim = _TOP_RECEIVERS_LIMIT + len(hidden)
        # Ranking by GP means nothing for an item worth nothing (pets,
        # untradeables): every receiver ties at 0. Those rank by how many the
        # player has obtained instead (see _rank_by_count).
        ranked_by = "count" if int(lifetime[0] or 0) == 0 else "value"
        if ranked_by == "value":
            top_rows = s.execute(
                text(
                    "SELECT player_id, SUM(total_value) AS v, SUM(quantity) AS q, "
                    "       SUM(drop_count) AS c "
                    "FROM player_item_hourly_totals WHERE item_id = :iid "
                    "GROUP BY player_id ORDER BY v DESC LIMIT :lim"
                ),
                {"iid": item_id, "lim": lim},
            ).fetchall()
            top = [r for r in top_rows if int(r[0]) not in hidden][:_TOP_RECEIVERS_LIMIT]
        else:
            tracked = s.execute(
                text(
                    "SELECT player_id, SUM(quantity) AS q, SUM(drop_count) AS c "
                    "FROM player_item_hourly_totals WHERE item_id = :iid "
                    "GROUP BY player_id ORDER BY q DESC LIMIT :lim"
                ),
                {"iid": item_id, "lim": lim},
            ).fetchall()
            clog = s.execute(
                text(
                    "SELECT player_id, quantity FROM player_clog_items "
                    "WHERE item_id = :iid AND quantity > 0 "
                    "ORDER BY quantity DESC LIMIT :lim"
                ),
                {"iid": item_id, "lim": lim},
            ).fetchall()
            top = _rank_by_count(tracked, extra_pets, clog, hidden, _TOP_RECEIVERS_LIMIT)
        names = _player_names(s, {int(r[0]) for r in top})

    total_value = int(lifetime[0] or 0)
    total_qty = int(lifetime[1] or 0)
    total_count = int(lifetime[2] or 0)
    unique_players = int(lifetime[3] or 0)
    try:
        last_ts = int(lifetime[4].timestamp()) if lifetime[4] else None
    except Exception:
        last_ts = None

    stats = {
        "lifetime": {
            "loot": money(total_value),
            "quantity": total_qty,
            "drop_count": total_count,
            "unique_players": unique_players,
            "last_drop_ts": last_ts,
        },
        "month": {
            "partition": partition,
            "loot": money(month[0]),
            "quantity": int(month[1] or 0),
            "drop_count": int(month[2] or 0),
            "unique_players": int(month[3] or 0),
        },
        "top_receivers": [
            {
                "rank": i + 1,
                "player_id": int(pid),
                "player_name": names.get(int(pid), "Unknown"),
                "loot": money(int(v or 0)),
                "quantity": int(q or 0),
                "drop_count": int(c or 0),
            }
            for i, (pid, v, q, c) in enumerate(top)
        ],
        "top_receivers_by": ranked_by,
    }
    return _add_pets_to_stats(
        stats, extra_pets, partition, known_players, known_month_players
    )


def _stats_key(item_id: int) -> str:
    # v2: top receivers of zero-value items rank by count (top_receivers_by).
    return f"item:stats:v2:{item_id}"


def _stats_row_count(s, item_id: int) -> int:
    """Index-covered row count — cheap even for Coins-scale items."""
    row = s.execute(
        text("SELECT COUNT(*) FROM player_item_hourly_totals WHERE item_id = :iid"),
        {"iid": item_id},
    ).fetchone()
    return int(row[0] or 0)


def _build_stats_blocking(item_id: int) -> None:
    cache_set(_stats_key(item_id), _compute_stats(item_id))


async def _build_stats_background(item_id: int) -> None:
    conn = _rc()
    lock_key = _STATS_LOCK_KEY.format(item_id=item_id)
    if conn is not None:
        try:
            if not conn.set(lock_key, str(int(time.time())), nx=True, ex=_STATS_LOCK_TTL):
                return
        except Exception:
            pass
    try:
        await asyncio.to_thread(_build_stats_blocking, item_id)
    finally:
        if conn is not None:
            try:
                conn.delete(lock_key)
            except Exception:
                pass


def _stats_for(s, item_id: int) -> tuple[dict | None, str]:
    """(stats or None, "ready" | "building")."""
    cached = cache_get(_stats_key(item_id), _STATS_TTL)
    if cached is not None:
        return cached, "ready"
    if _stats_row_count(s, item_id) <= _INLINE_STATS_MAX_ROWS:
        stats = _compute_stats(item_id)
        cache_set(_stats_key(item_id), stats)
        return stats, "ready"
    return None, "building"


# --------------------------------------------------------------------------- #
# Cheap sections                                                              #
# --------------------------------------------------------------------------- #
def _recent_drops(item_id: int) -> list:
    """Latest tracked receipts of this item ((item_id, drop_id) index scan)."""
    key = f"item:recent:{item_id}"
    cached = cache_get(key, _RECENT_TTL)
    if cached is not None:
        return cached

    hidden = hidden_player_ids()
    with db_session() as s:
        rows = s.execute(
            text(
                "SELECT d.drop_id, d.npc_id, n.npc_name, d.player_id, d.value, "
                "       d.quantity, d.date_added "
                "FROM drops d LEFT JOIN npc_list n ON n.npc_id = d.npc_id "
                "WHERE d.item_id = :iid ORDER BY d.drop_id DESC LIMIT :lim"
            ),
            {"iid": item_id, "lim": _RECENT_LIMIT * 2},
        ).fetchall()
        rows = [r for r in rows if int(r[3]) not in hidden][:_RECENT_LIMIT]
        pets = [
            p for p in _pets_not_in_drops(s, item_id, _pet_rows(s, item_id, newest=_RECENT_LIMIT * 2))
            if p[1] not in hidden
        ]
        names = _player_names(s, {int(r[3]) for r in rows} | {p[1] for p in pets})

    out = []
    for drop_id, npc_id, npc_name, player_id, value, quantity, date_added in rows:
        try:
            ts = int(date_added.timestamp()) if date_added else 0
        except Exception:
            ts = 0
        out.append(
            {
                "drop_id": int(drop_id),
                "npc_id": int(npc_id) if npc_id else None,
                "npc_name": npc_name,
                "npc_icon_url": f"{IMG_BASE}/npcdb/{npc_id}.png" if npc_id else None,
                "player_id": int(player_id),
                "player_name": names.get(int(player_id), "Unknown"),
                "value": money((value or 0) * (quantity or 1)),
                "quantity": int(quantity or 1),
                "ts": ts,
            }
        )
    # Pet rows carry no drop id (keyed client-side by drop_id, so a negated
    # player_pets id keeps them unique) and no source NPC, so the pet's own
    # icon stands in for the NPC's.
    for pet_id, player_id, date_added in pets:
        out.append(
            {
                "drop_id": -pet_id,
                "npc_id": None,
                "npc_name": None,
                "npc_icon_url": f"{IMG_BASE}/itemdb/{item_id}.png",
                "player_id": player_id,
                "player_name": names.get(player_id, "Unknown"),
                "value": money(0),
                "quantity": 1,
                "ts": _ts(date_added) or 0,
            }
        )
    out.sort(key=lambda r: r["ts"], reverse=True)
    out = out[:_RECENT_LIMIT]
    cache_set(key, out)
    return out


def _sources(item_ids: list[int]) -> dict:
    """NPCs that drop this item, ready for display: the shared source rows
    (``db.item_sources.source_npc_rows``) with icons attached and alias groups
    (e.g. Wintertodt's two reward containers) collapsed to one entry.

    Takes EVERY ``items`` id the item's name maps to, not one — see
    :func:`db.item_sources.source_npc_rows` for why.
    """
    from web_api.routes.npc_source_aliases import alias_group_for_member

    ids = sorted({int(i) for i in item_ids})
    key = "item:sources:v2:" + ",".join(str(i) for i in ids)
    cached = cache_get(key, _SOURCES_TTL)
    if cached is not None:
        return cached

    with db_session() as s:
        wiki_total, rows = source_npc_rows(s, ids, limit=_SOURCES_LIMIT)

    # The wiki-gap fallback entries aren't in wiki_total, so they're added back
    # below; `observed` is a resolver detail and never reaches the payload.
    extra = sum(1 for row in rows if row.get("observed"))
    npcs = [
        {
            **{k: v for k, v in row.items() if k != "observed"},
            "icon_url": f"{IMG_BASE}/npcdb/{row['npc_id']}.png",
        }
        for row in rows
    ]
    # Collapse alias-group members ("Reward cart (Wintertodt)" + "Supply crate
    # (Wintertodt)") into one display entry. `members` carries the real names so
    # the source-restriction picker stores what drops actually record.
    # `member_ids` is the same list for id-keyed callers (the points
    # include/exclude lists store an npc id, not a name): the ids of the rows
    # that merged, NOT the alias's representative id, which only exists to pick
    # an icon and may name an npc no drop is ever recorded under.
    member_ids: dict[str, list[int]] = {}
    for entry in npcs:
        group = alias_group_for_member(entry["name"])
        if group is not None:
            member_ids.setdefault(group["name"], []).append(int(entry["npc_id"]))
    collapsed, seen_alias = [], set()
    for entry in npcs:
        group = alias_group_for_member(entry["name"])
        if group is None:
            collapsed.append(entry)
            continue
        if group["name"] in seen_alias:
            extra -= 1  # merged away
            continue
        seen_alias.add(group["name"])
        collapsed.append(
            {
                **entry,
                "npc_id": int(group["npc_id"]),
                "name": group["name"],
                "icon_url": f"{IMG_BASE}/npcdb/{group['npc_id']}.png",
                "members": list(group["members"]),
                "member_ids": member_ids.get(group["name"], []),
            }
        )
    out = {"total": int(wiki_total) + max(extra, 0), "npcs": collapsed}
    cache_set(key, out)
    return out


# --------------------------------------------------------------------------- #
# Route                                                                       #
# --------------------------------------------------------------------------- #
@items_bp.get("/items/<int:item_id>")
async def item_detail(item_id: int):
    def _load():
        with db_session() as s:
            item = _item_or_404(item_id, s)
            name = item.item_name or f"Item {item_id}"
            stackable = bool(item.stackable)
            stats, stats_status = _stats_for(s, item_id)
            # Drop sources are keyed by item id but recorded against whichever
            # variant id the client sent, so ask about the whole name -> ids
            # set (see _sources); landing on a "dead" variant id must not empty
            # the drop-source list.
            source_ids = variant_item_ids(s, item.item_name, item_id)
        return {
            "item_id": item_id,
            "name": name,
            "icon_url": f"{IMG_BASE}/itemdb/{item_id}.png",
            "wiki_url": f"{WIKI_BASE}/{name.replace(' ', '_')}",
            # Item name variants collapse to a primary id, so the slug is always
            # canonical (no session needed for npc/item). None only if unslugifiable.
            "canonical_slug": canonical_slug_for(None, "item", item_id, name),
            "stackable": stackable,
            "lifetime": stats["lifetime"] if stats else None,
            "month": stats["month"] if stats else None,
            "top_receivers": stats["top_receivers"] if stats else [],
            # "value": ranked by GP; "count": by times obtained (zero-value
            # items). Stats cached before this field existed read as value.
            "top_receivers_by": (stats or {}).get("top_receivers_by", "value"),
            "stats_status": stats_status,
            "recent_drops": _recent_drops(item_id),
            "sources": _sources(source_ids),
        }

    payload = await asyncio.to_thread(_load)

    # Live GE price via the shared Redis-cached wiki-prices helper (only hits
    # the external API on cache miss; never fails the page).
    try:
        price = await get_true_item_value(payload["name"], item_id=item_id)
        payload["ge_value"] = money(price) if price else None
    except Exception:
        payload["ge_value"] = None

    if payload["stats_status"] == "building":
        asyncio.get_running_loop().create_task(_build_stats_background(item_id))
    max_age = 15 if payload["stats_status"] == "building" else 120
    return with_cache_headers(jsonify(payload), max_age=max_age)
