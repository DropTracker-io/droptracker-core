"""``POST /state/sync`` — accept a full account state snapshot from the plugin.

The counterpart to the event submissions on ``/webhook``. Those say "this just
happened"; a snapshot says "this is everything, right now", which is the only
thing that can describe what a player already owned before they installed the
plugin.

Two properties this endpoint must hold:

* **Idempotent.** Every write is an upsert keyed by player, so replaying the
  same snapshot changes nothing and a client that could not tell whether its
  request landed may simply send it again.
* **Additive for collection log items.** A snapshot's item map is what that
  client has *seen*, which after a partial read is a subset of what the player
  owns. Rows are never deleted here; the authoritative slot totals travel
  separately in ``clog_slots``.

Derived notifications (new item, quest completed, ...) are computed but NOT
emitted yet — see ``_SYNC_EMIT_EVENTS``. Existing plugin handlers already
announce these live, so emitting from here before the dedupe against
``collection`` / ``combat_achievement`` rows is proven would double-notify every
user at once. The diff is logged so the shape can be checked against real
traffic first.
"""
import asyncio
import json
import os
import time
from datetime import datetime

from quart import Blueprint, jsonify, request

from api.core import get_db_session
from db.models import (
    Player,
    PlayerCollectionLogItem,
    PlayerCombatAchievementVarps,
    PlayerDiaryTier,
    PlayerQuestState,
    PlayerState,
)
from services.state_sync import (
    MAX_ITEMS,
    MAX_QUESTS,
    MAX_VARPS,
    combat_achievement_points,
    count_completed_combat_achievements,
    deserialize_varps,
    improved_diary_tiers,
    is_late_collection_log_init,
    new_collection_log_items,
    newly_completed_quests,
    parse_diary_tiers,
    parse_int_map,
    parse_kill_counts,
    parse_skills,
    repair_name_derived_items,
    serialize_varps,
    snapshot_summary,
)

state_sync_bp = Blueprint("state_sync", __name__)

# Off until the dedupe against existing event rows is verified against real
# traffic. Flipping this on without that is the one mistake here that would
# spam every user simultaneously.
_SYNC_EMIT_EVENTS = os.getenv("STATE_SYNC_EMIT_EVENTS", "false").lower() == "true"

# A snapshot is a few hundred KB at worst; anything larger is not a real client.
_MAX_BODY_BYTES = 2 * 1024 * 1024

# How many reported slots the structure cannot place are kept per snapshot.
# They are worth keeping — that is how a wrong id in the structure gets found
# and repaired — but they are also the one part of a snapshot the structure
# cannot bound, so they get an allowance rather than free rein. Accounts on a
# correct structure report a handful.
MAX_UNDEFINED_ITEMS = 200

# At most this many new slots in one snapshot are treated as items the player
# just received (each may have a drop submission still in the queue).
_PAIRED_UNLOCKS_MAX = 5


@state_sync_bp.post("/state/sync")
async def state_sync():
    if not request.is_json:
        return jsonify({"error": "Content-Type must be application/json"}), 415

    raw = await request.get_data()
    if len(raw) > _MAX_BODY_BYTES:
        return jsonify({"error": "Snapshot too large"}), 413

    try:
        snapshot = json.loads(raw)
    except ValueError:
        return jsonify({"error": "Malformed JSON"}), 400
    if not isinstance(snapshot, dict):
        return jsonify({"error": "Snapshot must be an object"}), 422

    player_name = snapshot.get("player_name")
    acc_hash = snapshot.get("acc_hash")
    if not acc_hash:
        return jsonify({"error": "acc_hash is required"}), 422

    started = time.monotonic()
    try:
        result = await asyncio.to_thread(_apply_snapshot, player_name, str(acc_hash), snapshot)
    except Exception as exc:
        print(f"/state/sync failed: {exc}")
        return jsonify({"error": "Could not apply snapshot"}), 500
    _record_sync_cost(snapshot.get("source"), len(raw), time.monotonic() - started)

    if result is None:
        # Unknown account: identity is established by the normal submission
        # flow (which creates the Player row via WOM). Answering 202 keeps the
        # client quiet — there is nothing for it to retry or fix.
        return jsonify({"accepted": False, "reason": "unknown_player"}), 202

    return jsonify({"accepted": True, **result}), 200


def _record_kill_count_names(kill_counts) -> None:
    """Tally which kill-count names clients send and what each resolves to,
    in Redis hash ``state_sync:kc_names`` (field ``metric|name``, ``-`` for a
    name that resolves to nothing; kept 30 days, at most 3000 names). A boss
    whose client name is not in the alias table shows up here under ``-``.
    Never raises."""
    if not kill_counts:
        return
    try:
        from utils.redis import redis_client
        from utils.stat_snapshots import client_boss_names

        conn = redis_client.client
        key = "state_sync:kc_names"
        if conn.hlen(key) >= 3000:
            return
        pipe = conn.pipeline()
        for name, metric in client_boss_names(kill_counts).items():
            pipe.hincrby(key, f"{metric or '-'}|{name[:64]}", 1)
        pipe.expire(key, 30 * 86400)
        pipe.execute()
    except Exception:
        pass


def _record_sync_cost(source, body_bytes: int, seconds: float) -> None:
    """Count what progress syncs cost, per hour and per trigger, in Redis hash
    ``state_sync:cost:{YYYYMMDDHH}`` (kept three days): how many, how long
    they took in total, how many were slow, how many bytes. Read it before
    changing how often the plugin syncs. Never raises."""
    try:
        from utils.redis import redis_client

        conn = redis_client.client
        key = f"state_sync:cost:{datetime.utcnow().strftime('%Y%m%d%H')}"
        trigger = str(source or "unknown")[:20]
        ms = int(seconds * 1000)
        pipe = conn.pipeline()
        pipe.hincrby(key, f"n:{trigger}", 1)
        pipe.hincrby(key, f"ms:{trigger}", ms)
        pipe.hincrby(key, "bytes", int(body_bytes))
        pipe.hincrby(key, "slow_250ms" if ms >= 250 else "fast", 1)
        if ms >= 1000:
            pipe.hincrby(key, "slow_1s", 1)
        pipe.expire(key, 3 * 86400)
        pipe.execute()
    except Exception:
        pass


# Reference data, so it is read once per process rather than per snapshot.
# Cached for a few minutes rather than forever: re-running the structure sync
# used to leave every long-lived API worker on the old slot set until it was
# restarted, which made a structure fix look like it had not worked.
_KNOWN_SLOTS_CACHE = None
_KNOWN_SLOTS_CACHED_AT = 0.0
_KNOWN_SLOTS_TTL_SECONDS = 300


def _known_collection_log_slots(db_session):
    """``(slot ids, name -> the one slot with that name)`` from the structure.

    The slot set is used to *report* how much of a snapshot the structure cannot
    place; nothing is filtered on it — see ``_apply_snapshot``. The name index
    is what repairs the plugin's name-derived unlock ids, and deliberately holds
    only names belonging to exactly one slot: twenty-three names (every Graceful
    piece, all the decorative armour) sit on several slots at once, and a name
    cannot say which of them a player unlocked.

    Both are empty when the structure is unknown.
    """
    global _KNOWN_SLOTS_CACHE, _KNOWN_SLOTS_CACHED_AT
    now = time.monotonic()
    if _KNOWN_SLOTS_CACHE is not None and now - _KNOWN_SLOTS_CACHED_AT < _KNOWN_SLOTS_TTL_SECONDS:
        return _KNOWN_SLOTS_CACHE

    from db.models import PluginManifestSection

    row = (
        db_session.query(PluginManifestSection)
        .filter(PluginManifestSection.key == "collection_log")
        .first()
    )
    slots = set()
    by_name = {}
    if row is not None:
        try:
            for tab in json.loads(row.payload):
                for page in tab.get("pages", []):
                    names = page.get("names") or []
                    for index, item_id in enumerate(page.get("items", [])):
                        if not isinstance(item_id, int):
                            continue
                        slots.add(item_id)
                        name = names[index] if index < len(names) else ""
                        if isinstance(name, str) and name.strip():
                            by_name.setdefault(name.strip().lower(), set()).add(item_id)
        except (TypeError, ValueError):
            slots, by_name = set(), {}

    unique_by_name = {name: ids.pop() for name, ids in by_name.items() if len(ids) == 1}

    _KNOWN_SLOTS_CACHE = (slots, unique_by_name)
    _KNOWN_SLOTS_CACHED_AT = now
    return _KNOWN_SLOTS_CACHE


def _name_lookup(db_session, item_ids):
    """Item id -> name, for the handful of ids the structure cannot place."""
    if not item_ids:
        return {}

    from db.models import ItemList

    return {
        row[0]: row[1]
        for row in db_session.query(ItemList.item_id, ItemList.item_name)
        .filter(ItemList.item_id.in_(list(item_ids)))
        .all()
        if row[1]
    }


def _resolve_player_id(db_session, player_name, acc_hash):
    """Hash-first identity, matching /notifications and /load_config."""
    from utils.account_hash import is_unusable_account_hash

    if is_unusable_account_hash(acc_hash):
        # Private-server / logged-out clients: no real account to sync into.
        return None
    player = db_session.query(Player).filter(Player.account_hash == acc_hash).first()
    if not player:
        player = (
            db_session.query(Player)
            .filter(Player.player_name == player_name, Player.account_hash == acc_hash)
            .first()
        )
    return player.player_id if player else None


def _apply_snapshot(player_name, acc_hash, snapshot):
    db_session = get_db_session()
    try:
        player_id = _resolve_player_id(db_session, player_name, acc_hash)
        if player_id is None:
            return None

        items = parse_int_map(snapshot.get("items"), limit=MAX_ITEMS, min_key=1, min_value=1)
        # Everything the client reports is stored, including ids the structure
        # does not define. This used to filter against the structure, on the
        # grounds that a client had once reported things that are not slots —
        # but back then the structure was scraped from the wiki and was *wrong*
        # about ~100 slots (variant ids: the log holds the uncharged Alchemist's
        # amulet, the empty Master scroll book), so the filter was throwing away
        # correct data from the game and leaving players' pages permanently
        # short. The structure now comes from the game cache and no longer
        # guesses, but the reasoning outlives that fix: a game update adds slots
        # before we ingest them, and the rendering side already ignores
        # undefined ids, so nothing reaches a collection log page that does not
        # belong on one. Keeping the rows means a structure refresh repairs
        # everyone who has already synced instead of only those who open their
        # log again afterwards.
        #
        # The structure is still what bounds the table, though: everything it
        # defines is kept, and only a small allowance of anything else, so a
        # client that reports five thousand invented ids cannot write five
        # thousand rows. Real accounts land two to four over.
        known_slots, slot_by_name = _known_collection_log_slots(db_session)
        undefined_items = 0
        repaired_items = 0
        if known_slots:
            repaired_items = repair_name_derived_items(
                items,
                known_slots,
                slot_by_name,
                _name_lookup(db_session, [i for i in items if i not in known_slots]),
            )
            undefined = [i for i in items if i not in known_slots]
            undefined_items = len(undefined)
            for item_id in undefined[MAX_UNDEFINED_ITEMS:]:
                del items[item_id]
        quests = parse_int_map(snapshot.get("quests"), limit=MAX_QUESTS, min_key=0, min_value=0)
        # min_value=None: a varp with its top bit set arrives as a negative
        # signed int, and dropping those would lose 32 completed tasks each.
        varps = parse_int_map(
            snapshot.get("ca_varps"), limit=MAX_VARPS, min_key=1, min_value=None
        )
        # Music unlock varps (plugin 6.1.31+, suggestion #252); raw like CA.
        music_varps = parse_int_map(
            snapshot.get("music_varps"), limit=MAX_VARPS, min_key=1, min_value=None
        )
        # Individually completed task varbits, when the client had a registry.
        raw_tasks = snapshot.get("ca_tasks")
        completed_tasks = []
        if isinstance(raw_tasks, list):
            for value in raw_tasks[:1000]:
                if isinstance(value, int) and not isinstance(value, bool) and value > 0:
                    completed_tasks.append(value)
        diary_tiers = parse_diary_tiers(snapshot.get("diary_tiers"))
        skills = parse_skills(snapshot.get("skills"))
        kill_counts = parse_kill_counts(snapshot.get("kill_counts"))
        _record_kill_count_names(kill_counts)

        previous_items = {
            row.item_id: row.quantity
            for row in db_session.query(PlayerCollectionLogItem)
            .filter(PlayerCollectionLogItem.player_id == player_id)
            .all()
        }
        previous_quests = {
            row.quest_id: row.state
            for row in db_session.query(PlayerQuestState)
            .filter(PlayerQuestState.player_id == player_id)
            .all()
        }
        previous_diaries = {
            (row.area_id, row.tier): row.completed_count
            for row in db_session.query(PlayerDiaryTier)
            .filter(PlayerDiaryTier.player_id == player_id)
            .all()
        }

        # ── Diff before writing ──────────────────────────────────────────────
        fresh_items = new_collection_log_items(previous_items, items)
        late_init = is_late_collection_log_init(len(previous_items), len(fresh_items))
        finished_quests = newly_completed_quests(previous_quests, quests)
        improved_diaries = improved_diary_tiers(previous_diaries, diary_tiers)

        # ── Persist ──────────────────────────────────────────────────────────
        _upsert_state(db_session, player_id, snapshot, skills, kill_counts)
        from utils import clog_live

        _upsert_items(db_session, player_id, previous_items, items,
                      may_lower=clog_live.fresh_read(snapshot))
        _upsert_quests(db_session, player_id, previous_quests, quests)
        _upsert_diaries(db_session, player_id, previous_diaries, diary_tiers)
        _upsert_combat_achievements(db_session, player_id, varps, completed_tasks)
        _upsert_music(db_session, player_id, music_varps)

        db_session.commit()

        # A new slot reported here usually has a drop on its way through the
        # submission queue; tell it the slot is already counted (clog_live).
        # A first full read reports hundreds and is not that.
        if len(fresh_items) <= _PAIRED_UNLOCKS_MAX:
            for item_id in fresh_items:
                clog_live.note_unlock(player_id, item_id)

        diff = {
            "new_items": len(fresh_items),
            "quests_completed": len(finished_quests),
            "diary_tiers_improved": len(improved_diaries),
            "late_clog_init": late_init,
            # Slots the game reported that the structure cannot place. A steady
            # non-zero figure here is the structure being wrong, not the client:
            # see scripts.sync_collection_log --audit.
            "undefined_items": undefined_items,
            # Name-derived unlock ids moved onto the slot they meant; zero once
            # clients resolve them against the log's own slots.
            "repaired_items": repaired_items,
        }
        print(
            f"/state/sync player={player_id} "
            f"{snapshot_summary(snapshot)} diff={diff} emit={_SYNC_EMIT_EVENTS}"
        )

        return {"stored": {"items": len(items), "quests": len(quests)}, "diff": diff}
    except Exception:
        db_session.rollback()
        raise
    finally:
        db_session.close()


#: Far above the game's total (357 in 2026-12); a bound against a bad client.
MAX_QUEST_POINTS = 1000


def _upsert_state(db_session, player_id, snapshot, skills, kill_counts=None):
    row = db_session.query(PlayerState).filter(PlayerState.player_id == player_id).first()
    if row is None:
        row = PlayerState(player_id=player_id)
        db_session.add(row)

    account_type = snapshot.get("account_type")
    combat_level = snapshot.get("combat_level")
    if isinstance(account_type, int):
        row.account_type = account_type
    if isinstance(combat_level, int):
        row.combat_level = combat_level

    clog_slots = snapshot.get("clog_slots")
    clog_total = snapshot.get("clog_slots_total")
    # Only trust the counters when the game actually reported them; the client
    # sends nothing when the varps were unreadable, and a zero here would look
    # like the player lost their whole collection log.
    if isinstance(clog_slots, int) and isinstance(clog_total, int) and clog_total > 0:
        row.clog_slots = clog_slots
        row.clog_slots_total = clog_total

    # The game's own quest-point count (ticket #574). Older clients send
    # nothing, and a zero means the varp was unread (every account has the
    # Tutorial Island point), so only a plausible positive value is kept.
    quest_points = snapshot.get("quest_points")
    if (isinstance(quest_points, int) and not isinstance(quest_points, bool)
            and 0 < quest_points <= MAX_QUEST_POINTS):
        row.quest_points = quest_points
        row.quest_points_at = datetime.now()

    manifest_version = snapshot.get("manifest_version")
    if isinstance(manifest_version, str):
        row.manifest_version = manifest_version[:32]

    source = snapshot.get("source")
    if isinstance(source, str):
        row.last_sync_source = source[:32]

    row.last_synced_at = datetime.now()

    if skills:
        _update_player_experience(db_session, player_id, skills, row.account_type, kill_counts)


def _update_player_experience(db_session, player_id, skills, account_type=None, kill_counts=None):
    """Refresh the existing latest-only per-skill XP row.

    Reuses ``player_exp`` rather than adding a second XP store. Per-skill
    history is ``player_stat_snapshots``, written through
    ``utils.stat_snapshots`` and nowhere else.
    """
    from db.models import PlayerExperience

    row = (
        db_session.query(PlayerExperience)
        .filter(PlayerExperience.player_id == player_id)
        .first()
    )
    if row is None:
        row = PlayerExperience(player_id=player_id)
        db_session.add(row)

    for name, xp in skills.items():
        column = name.strip().lower()
        # Only assign to real columns — a snapshot naming a skill we do not have
        # a column for (a new skill, or a hostile client) must not create
        # attributes on the ORM object.
        if hasattr(PlayerExperience, column) and column not in ("id", "player_id", "last_updated"):
            setattr(row, column, xp)
    row.last_updated = datetime.now()

    # The stat history (web161a): the one writer of player_stat_snapshots
    # on this path. Bounded by a 15-minute window per player, and skipped
    # outright when nothing changed since the player's previous row.
    from utils.stat_snapshots import record_plugin_snapshot
    from utils.xp_history import skills_from_row

    def boss_scores():
        from utils.stat_snapshots import client_boss_scores, plugin_boss_scores
        from utils.wiseoldman import wom_boss_metric

        # What our own submissions have counted, topped up with what the
        # player's client holds (6.1.30+): the game's numbers, for every boss
        # they have killed, not only the ones a submission happened to carry.
        scores = plugin_boss_scores(db_session, player_id, wom_boss_metric)
        for metric, count in client_boss_scores(kill_counts).items():
            if count > scores.get(metric, 0):
                scores[metric] = count
        return scores

    db_session.flush()
    record_plugin_snapshot(db_session, player_id, skills_from_row(row),
                           account_type=account_type, activities=boss_scores)


def _upsert_items(db_session, player_id, previous, incoming, may_lower=False):
    """Additive: writes new and changed slots, never removes.

    A partial read is a subset, so treating absence as removal would delete a
    player's collection log the first time they synced without opening it.

    A count only goes down when the snapshot is a fresh read of the open log
    (``may_lower``). Drops raise counts between reads (``utils/clog_live``),
    and the client resends its last read for the rest of the session, so an
    older copy of a count must not undo a newer one.
    """
    for item_id, quantity in incoming.items():
        before = previous.get(item_id)
        if before == quantity:
            continue
        if before is not None and quantity < before and not may_lower:
            continue
        if before is None:
            db_session.add(
                PlayerCollectionLogItem(
                    player_id=player_id, item_id=item_id, quantity=quantity
                )
            )
        else:
            (
                db_session.query(PlayerCollectionLogItem)
                .filter(
                    PlayerCollectionLogItem.player_id == player_id,
                    PlayerCollectionLogItem.item_id == item_id,
                )
                .update({"quantity": quantity})
            )


def _upsert_quests(db_session, player_id, previous, incoming):
    for quest_id, state in incoming.items():
        before = previous.get(quest_id)
        if before == state:
            continue
        if before is None:
            db_session.add(
                PlayerQuestState(player_id=player_id, quest_id=quest_id, state=state)
            )
        else:
            (
                db_session.query(PlayerQuestState)
                .filter(
                    PlayerQuestState.player_id == player_id,
                    PlayerQuestState.quest_id == quest_id,
                )
                .update({"state": state})
            )


def _upsert_diaries(db_session, player_id, previous, incoming):
    for area_id, tier, completed in incoming:
        before = previous.get((area_id, tier))
        if before == completed:
            continue
        if before is None:
            db_session.add(
                PlayerDiaryTier(
                    player_id=player_id,
                    area_id=area_id,
                    tier=tier,
                    completed_count=completed,
                )
            )
        else:
            (
                db_session.query(PlayerDiaryTier)
                .filter(
                    PlayerDiaryTier.player_id == player_id,
                    PlayerDiaryTier.area_id == area_id,
                    PlayerDiaryTier.tier == tier,
                )
                .update({"completed_count": completed})
            )


def _upsert_music(db_session, player_id, varps):
    """Raw music unlock varps plus the decoded counts (suggestion #252).

    In a savepoint and never raising: music is the newest and least important
    part of a sync, and must not cost a player the rest of it (nor fail every
    sync if the table is ever missing).
    """
    if not varps:
        return
    try:
        from db.models import PlayerMusicVarps
        from utils.music_tracks import decode, load_registry

        with db_session.begin_nested():
            row = (
                db_session.query(PlayerMusicVarps)
                .filter(PlayerMusicVarps.player_id == player_id)
                .first()
            )
            if row is None:
                row = PlayerMusicVarps(player_id=player_id, varps="{}")
                db_session.add(row)
            merged = deserialize_varps(row.varps)
            merged.update(varps)
            row.varps = serialize_varps(merged)
            tracks = load_registry(db_session)
            if tracks:
                counts = decode(merged, tracks)
                row.tracks_unlocked = counts["unlocked"]
                row.tracks_total = counts["total"]
    except Exception as exc:
        print(f"[state_sync] music varps not stored for player {player_id}: {exc}")


def _upsert_combat_achievements(db_session, player_id, varps, completed_tasks=None):
    """Stores the raw completion bits plus a task count, and offers what the
    bits are worth to the player's point total.

    Skipped entirely when the client sent no varps — that means it had no
    manifest, not that the player completed nothing, and overwriting real data
    with an empty set would look like mass un-completion.
    """
    if not varps and not completed_tasks:
        return

    row = (
        db_session.query(PlayerCombatAchievementVarps)
        .filter(PlayerCombatAchievementVarps.player_id == player_id)
        .first()
    )
    if row is None:
        row = PlayerCombatAchievementVarps(player_id=player_id, varps="{}")
        db_session.add(row)

    merged = deserialize_varps(row.varps)
    merged.update(varps)

    if varps:
        row.varps = serialize_varps(merged)
        row.tasks_completed = count_completed_combat_achievements(merged)

    # The per-task list is replaced wholesale rather than merged: it is a
    # complete read of the registry, so an absent task means "not completed",
    # not "not seen". Merging would make an un-completed task impossible.
    if completed_tasks is not None and completed_tasks:
        row.completed_tasks = json.dumps(sorted(set(completed_tasks)), separators=(",", ":"))

    if varps:
        _record_synced_points(db_session, player_id, merged)


def _record_synced_points(db_session, player_id, varps):
    """What the stored bits are worth, as a ``sync`` reading of the total.

    The merged bits, not just this snapshot's: a client on an older manifest
    reads fewer varps, and the ones it did not read are still known. The
    shared rule (``db/ca_points.py``) lets this raise the stored total but
    never lower it, so a registry that lags a game update, or a login read
    taken before the game sent the varps, cannot take points away.
    """
    from db.ca_points import SOURCE_SYNC, load_task_registry, record_ca_points

    points = combat_achievement_points(varps, load_task_registry(db_session))
    if points is None:
        # No registry to count against: "cannot count", not "zero points".
        return
    # The row may still be pending; the UPDATE below has to find it.
    db_session.flush()
    record_ca_points(db_session, player_id, points, SOURCE_SYNC, datetime.now())
