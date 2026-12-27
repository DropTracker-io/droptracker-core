"""Drop submissions processor."""

import asyncio
import json
import time

from .common import (
    is_side_world,
    HARDCORE_WORLD_TYPE,
    get_world_model,
    received_at,
    SubmissionResponse,
    ensure_item_for_drop,
    apply_account_type,
    ensure_player_and_auth,
    ensure_npc_id_for_player,
    resolve_attachment_from_drop_data,
    get_player_groups_with_global,
    is_user_dm_enabled,
    wants_drop_confirmation,
    screenshot_gate_notice,
    screenshot_required,
    select_session_and_flag,
    create_notification,
    get_point_divisor,
    get_true_item_value,
    RedisClient,
    DatabaseOperations,
    debug_print,
    award_points_to_player,
    player_list,
    redis_updates,
    get_config_prefix,
    envelope_from_plugin,
    trusted_event_ids,
    trusted_group_ids,
    event_ts,
    SEASONAL_WORLD_TYPE,
    SeasonalDrop,
    reraise_if_session_broken,
)
from utils.valuation_guard import sanitize_quantity, exceeds_value_sanity_limit
from utils.display_kc import display_kc_fields


redis_client = RedisClient()
db = DatabaseOperations()


def _verify_high_value_drop_sync(item_name, npc_name, timeout: float = 20.0) -> bool:
    """Verify a >1M drop's item/NPC pairing against the OSRS wiki, off the loop.

    Runs inside a worker thread with its own event loop (dispatched via
    ``asyncio.to_thread``) so the wiki lookup can never stall the caller's event
    loop. The webhook bot shares that loop with a systemd-watchdog health check;
    a slow/hanging wiki call here used to block the loop past the 30s health
    threshold, so the external monitor SIGTERM-restarted the service (~2x/hr).
    The osrs_api aiohttp client sets no request timeout, so we bound it here.

    Returns True when the item is a valid drop from the NPC, or when the check
    can't finish within ``timeout`` (fail-open — a slow wiki must not reject a
    legitimate high-value submission). Returns False only when the wiki
    definitively reports the pairing is invalid.

    The redis cache passed to the client keeps repeat lookups for the same
    item off api.php for up to a week — the wiki blocklisted our old
    User-Agent in 2026-08 for query volume, which silently fail-opened this
    entire check. check_drop revalidates any cache-derived rejection live, so
    the cache cannot false-reject.
    """
    from utils.external_calls import external_apis_allowed
    from utils.mirror_context import is_mirrored_submission

    # Dev instances do not query the wiki, and mirrored traffic never does even
    # on a dev box that has opted in. The wiki blocklisted our User-Agent in
    # 2026-08 over query volume, which silently fail-opened this check for
    # everyone; a dev box running on a production dump has a cold cache and
    # would double that volume for results nobody reads. Fail-open is already
    # this function's answer for "could not check", so the drop is simply
    # unverified rather than rejected.
    if not external_apis_allowed() or is_mirrored_submission():
        return True

    from .common import osrs_api

    async def _check() -> bool:
        async with osrs_api.create_client(cache=redis_client.client) as client:
            return await client.semantic.check_drop(item_name, npc_name)

    try:
        return asyncio.run(asyncio.wait_for(_check(), timeout=timeout))
    except asyncio.TimeoutError:
        print(f"[DropPerf] high_value_verification timed out after {timeout}s for "
              f"{item_name!r} from {npc_name!r}; allowing drop (fail-open)")
        return True
    except Exception as e:
        print(f"High value verification errored for {item_name!r} from "
              f"{npc_name!r}: {e}; allowing drop (fail-open)")
        return True


def _resolve_split_participants(session, players_included, receiver_player_id):
    """Submitted participant names -> the distinct non-receiver Player rows.

    The plugin submits the RSN exactly as the game spells it ("X-tra",
    "Beast_Owned") — it does no normalization — while WOM, our identity source,
    folds both "-" and "_" to spaces, so the row we stored is usually "x tra".
    Neither spelling is wrong and utf8mb4_general_ci does not treat them as
    equal, so resolution has to fold both separators in both directions. A
    lookup that only knows about underscores drops every hyphenated
    participant (X-tra, Tzuk-Kal-Lag, NoX-EvilAce, …): they resolve to nothing
    and silently miss their share of the split.

    Two filters ride along, both of which only matter once the folding above
    makes more names resolve:

    * the receiver is dropped by **id**, not name — they are counted separately
      (they anchor the divisor and take the receiver adjustment), and upstream
      only filters them out of the list by name, which cannot see through the
      spelling gap;
    * a payload naming one account twice ("X-tra" and "x tra") now resolves to
      the same row twice, and must still be credited once.
    """
    from db.ops import resolve_player_for_display

    participants = []
    seen_player_ids = set()
    for name in players_included or []:
        p = resolve_player_for_display(session, name)
        if p is None:
            continue
        try:
            if int(p.player_id) == int(receiver_player_id):
                continue
        except (TypeError, ValueError):
            pass
        if p.player_id in seen_player_ids:
            continue
        seen_player_ids.add(p.player_id)
        participants.append(p)
    return participants


def _resolve_group_split_members(session, players_included, receiver_player_id, group_id):
    """``_resolve_split_participants``, narrowed to members of ``group_id``.

    Split credit is a per-group statement, so an outsider's share is
    uncreditable there. Shared by the plugin path and the Discord "Modify
    Splits" edit, which used to resolve typed names with a strict ``==``:
    hyphenated participants got no GP share, and nothing removed the receiver,
    who could be credited a share on top of their own drop.
    """
    from db.models import user_group_association

    members = []
    for p in _resolve_split_participants(session, players_included, receiver_player_id):
        is_member = (
            session.query(user_group_association)
            .filter(
                user_group_association.c.player_id == p.player_id,
                user_group_association.c.group_id == group_id,
            )
            .first()
        )
        if is_member:
            members.append(p)
    return members


async def _award_split_gp_credits(session, drop, group, receiver_player_id: int,
                                   players_included: list, drop_value: int,
                                   world_type: str = "main",
                                   split_size: int = None) -> int:
    """
    For groups with split_gp_tracking enabled, distribute group leaderboard GP
    credit equally among all split participants (including the receiver).

    - Non-receiver participants get split_value credited via add_split_credit().
    - The receiver's group leaderboard score is reduced by (full_value - split_value)
      so their net group credit equals split_value rather than the full drop value.
    - A DropSplit row is persisted for each non-receiver participant as the
      source-of-truth for Redis force-rebuilds.

    The global leaderboard and individual player:*:total_loot keys are never
    modified here.

    ``split_size`` is the number of people the drop was ACTUALLY split between,
    including the receiver — the real-world party size. It exists because the
    denominator and the credit list are different questions: a share taken by
    someone DropTracker can't credit (not tracked at all, tracked but not in this
    group, or deliberately left unnamed) still has to shrink everyone else's
    share. Without it the divisor collapsed to the people we happened to
    recognise, so a 4-way split with 3 tracked members paid out thirds and
    over-credited the whole group by a full share. Group-independent by design:
    the party size is a fact about the kill, not about any one group's roster.

    ``split_size`` only ever RAISES the divisor (``max`` against the people we
    actually resolved), so a stale or under-counted value can never inflate
    anyone's credit.

    Returns the number of non-receiver participants credited.
    """
    from db.models.drop_split import DropSplit

    group_id = group.group_id
    partition = drop.partition

    # Keep only the resolved participants who are members of this group; an
    # outsider's share still shrinks everyone's cut, via the divisor below.
    valid_participants = _resolve_group_split_members(
        session, players_included, receiver_player_id, group_id)

    # Total participants = receiver + everyone else who took a share. Prefer the
    # submitted party size, but never let it go below the people we resolved
    # (a bogus small split_size must not inflate credit).
    resolved_count = 1 + len(valid_participants)
    try:
        total_count = max(int(split_size or 0), resolved_count)
    except (TypeError, ValueError):
        total_count = resolved_count

    if total_count <= 1:
        return 0

    split_value = drop_value // total_count

    # Guard: nothing to do if split equals full value (1-way "split")
    if split_value >= drop_value:
        return 0

    # Uncreditable shares (untracked / out-of-group / unnamed) still shrink
    # everyone's cut, but there is nobody to hand them to — they are credited to
    # no one rather than being redistributed.
    uncredited = total_count - resolved_count
    if uncredited > 0:
        print(f"[SplitTracking] Drop {drop.drop_id}: {total_count}-way split, "
              f"{uncredited} share(s) not creditable (untracked or not in group "
              f"{group_id}); {split_value} gp each goes to nobody")

    if not valid_participants:
        # Every share went to someone this group can't credit. The receiver's
        # reduction is deliberately NOT applied: it is reconstructed on rebuild
        # from a DropSplit row's split_value (see redis_updates
        # ._apply_split_receiver_adjustments), so with no rows to anchor it the
        # reduction would be silently undone by the next force-rebuild. A
        # consistent no-op beats a reduction that quietly reverts itself.
        print(f"[SplitTracking] Drop {drop.drop_id}: no split participants are in "
              f"group {group_id} — leaving the receiver at full group credit "
              f"(nothing would persist a reduction).")
        return 0

    # 1. Adjust receiver's group leaderboard down from full_value to split_value
    receiver_adjustment = split_value - drop_value  # negative
    redis_updates.add_split_credit(receiver_player_id, receiver_adjustment, partition, group_id, world_type)

    # 2. Credit each non-receiver participant
    for p in valid_participants:
        # Persist the split record (skip if already exists to avoid duplicates)
        existing = (
            session.query(DropSplit)
            .filter(
                DropSplit.drop_id == drop.drop_id,
                DropSplit.player_id == p.player_id,
                DropSplit.group_id == group_id,
            )
            .first()
        )
        if existing is None:
            split_row = DropSplit(
                drop_id=drop.drop_id,
                player_id=p.player_id,
                group_id=group_id,
                split_value=split_value,
            )
            session.add(split_row)

        redis_updates.add_split_credit(p.player_id, split_value, partition, group_id, world_type)

    session.flush()
    return len(valid_participants)


def _strip_empty_sentinel(cleaned):
    """Drop the legacy "none" sentinel meaning no players were nearby.

    Plugins since ~5.3 (NearbyPlayerTracker) send "nearby_players" and simply
    omit the field when empty; the literal string "none" came from the legacy
    "members" field and is still stripped here for older clients.
    """
    if cleaned and len(cleaned) == 1 and cleaned[0].lower() == "none":
        return None
    return cleaned or None


def _normalize_incoming_players(players_included):
    """Normalize participant payloads from all drop ingestion paths."""
    if players_included is None:
        return None
    if isinstance(players_included, list):
        cleaned = [str(name).strip() for name in players_included if name and str(name).strip()]
        return _strip_empty_sentinel(cleaned)
    if isinstance(players_included, str):
        raw_text = players_included.strip()
        if not raw_text:
            return None
        if raw_text.startswith("["):
            try:
                parsed = json.loads(raw_text)
                if isinstance(parsed, list):
                    cleaned = [str(name).strip() for name in parsed if name and str(name).strip()]
                    return _strip_empty_sentinel(cleaned)
            except Exception:
                pass
        cleaned = [part.strip() for part in raw_text.replace("\n", ",").split(",") if part.strip()]
        return _strip_empty_sentinel(cleaned)
    if isinstance(players_included, dict):
        cleaned = [str(name).strip() for name in players_included.values() if name and str(name).strip()]
        return _strip_empty_sentinel(cleaned)
    return None


# A split bigger than a raid team is a typo, not a party. Chambers of Xeric caps
# at 100 players, which is the largest group content in the game.
MAX_SPLIT_SIZE = 100


def _normalize_split_size(raw, players_included):
    """Coerce a submitted party size into a trustworthy divisor, or None.

    Returns None for anything absent, unparseable, or too small to matter — the
    caller then falls back to counting the participants it resolved. A value is
    only meaningful when it is at least (receiver + named participants); anything
    lower contradicts the names in the same payload, so it is ignored rather than
    used to shrink the divisor.
    """
    if raw is None or raw is True or raw is False:
        return None
    try:
        size = int(str(raw).strip())
    except (TypeError, ValueError):
        return None
    if size < 2 or size > MAX_SPLIT_SIZE:
        return None
    named = len(players_included or [])
    return size if size >= named + 1 else None


# Raids whose loot room the plugin's ``in_raid`` cannot see. Tombs of Amascut
# and the Fractured Archive (which copies ToA's party varbits) drop their
# "inside the raid" state before the chest is opened, so plugin 6.1.27 reports
# ``in_raid=false`` for loot claimed in the loot room itself. Applying the rule
# there withheld points from 57 legitimate chests in its first two days, solos
# and unpartied teams alike (reported by Sokira2, 2026-11-17). Until a plugin
# reports those loot rooms correctly, the flag proves nothing for these raids.
_IN_RAID_UNRELIABLE_SOURCES = ("tombs of amascut", "fractured archive")


def raid_loot_points_eligible(drop_data) -> bool:
    """Whether a raid drop may earn clan points, from where it was claimed.

    Plugin 6.1.27+ sends ``in_raid`` (the game's raid varbits still place the
    player inside) and ``in_party`` (a RuneLite party is open) with every
    raid-sourced drop. A chest claimed OUTSIDE the raid by someone in no party
    is the leaver's trick: drop out of the team, open the chest from the bank
    collection box, and the "solo" drop earns full points with no split
    (robbe_b, #points-system-chat 2026-11-01). Rule agreed 2026-11-13: points
    inside the loot room, or outside the raid while still in a party; never
    outside and alone. Older plugins send neither field and stay eligible, and
    so do the raids in ``_IN_RAID_UNRELIABLE_SOURCES``, where ``in_raid=false``
    is what a claim inside the loot room looks like.
    """
    def _flag(key):
        raw = drop_data.get(key)
        if raw is None:
            return None
        return str(raw).strip().lower() in ("true", "1", "yes")

    in_raid, in_party = _flag("in_raid"), _flag("in_party")
    if in_raid is None:
        return True
    if in_raid or bool(in_party):
        return True
    source = str(drop_data.get("source") or drop_data.get("npc_name") or "").lower()
    return any(name in source for name in _IN_RAID_UNRELIABLE_SOURCES)


def _normalize_raid_party_size(raw):
    """Plugin-reported raid party size (receiver included), or None.

    Unlike ``_normalize_split_size``, 1 is a *valid* value here — it is the
    plugin's proof that the raid was solo, which is exactly the case the
    evidence exists for. Sent by plugin >= 5.4.3 on raid-sourced submissions
    only (max of the game's own team-size varbits sampled through the raid,
    the live read, and named-participants + 1 — see the plugin's
    ``NearbyPlayerTracker.computeRaidPartySize``).
    """
    if raw is None or raw is True or raw is False:
        return None
    try:
        size = int(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return size if 1 <= size <= MAX_SPLIT_SIZE else None


def _apply_raid_party_evidence(players_included, split_size, raid_party_size, roster_source):
    """Reconcile the participant list with the raid-party evidence beside it.

    The plugin sends the evidence behind its participant list, not just the
    list, so the server never has to take a roster on faith:

    - **Proven solo** (``raid_party_size == 1`` or ``roster_source == "solo"``):
      nobody else was in the raid, so any claimed participants are impossible
      and the whole split is off — participants and divisor both cleared. This
      is the hard guarantee that a roster bug (the 2026-08-11 incident: a solo
      CoX credited a RuneLite party member who had logged off 57 minutes
      earlier) or a stale client can never again share credit from a solo raid.
    - **Proven team** (``raid_party_size >= 2``): the party size floors the
      split divisor, so raiders DropTracker can't resolve still shrink every
      tracked player's cut instead of silently inflating it. Like the manual
      ``split_size``, it can only ever *raise* the divisor.
    - **No evidence** (absent — pre-5.4.3 client, or non-raid): unchanged.

    Returns ``(players_included, split_size, note, stripped)``: ``note`` is a
    human-readable reason when the evidence changed anything (else None), and
    ``stripped`` is True when a proven-solo raid had claimed participants
    removed — the exact signature of the leak this gate exists to stop.
    """
    normalized_source = str(roster_source or "").strip().lower() or None
    if raid_party_size == 1 or normalized_source == "solo":
        if players_included:
            note = (
                f"solo raid (raid_party_size={raid_party_size}, "
                f"roster_source={normalized_source}): stripped impossible "
                f"participants {players_included}"
            )
            return None, None, note, True
        return None, None, None, False
    if raid_party_size is not None and raid_party_size >= 2:
        if not players_included:
            # No one to credit, so no split will run; leaving split_size alone
            # keeps the split block (and its policy counters) dormant.
            return players_included, split_size, None, False
        floored = max(split_size or 0, raid_party_size)
        note = None
        if floored != (split_size or 0):
            note = (
                f"raid_party_size={raid_party_size} floors the split divisor "
                f"(was {split_size})"
            )
        return players_included, floored, note, False
    return players_included, split_size, None, False


async def drop_processor(drop_data, external_session=None, world_type="main"):
    """Process a drop submission and create notifications when appropriate."""

    debug_print(f"=== DROP PROCESSOR START (world_type={world_type}) ===")
    debug_print(f"Raw drop data: {drop_data}")
    debug_print(f"External session provided: {external_session is not None}")

    session, use_external_session = select_session_and_flag(external_session)
    debug_print(f"Using external session: {use_external_session}")

    # Set variables to be used in SubmissionResponse data
    notice = ""
    message = ""
    start_time = time.perf_counter()
    last_checkpoint = start_time
    CHECKPOINT_THRESHOLD = 0.2

    def log_checkpoint(label: str):
        nonlocal last_checkpoint
        now = time.perf_counter()
        delta = now - last_checkpoint
        total = now - start_time
        if delta >= CHECKPOINT_THRESHOLD:
            print(f"[DropPerf] {label} delta={delta:.3f}s total={total:.3f}s")
        last_checkpoint = now

    try:
        npc_name = drop_data.get("source", drop_data.get("npc_name", None))
        value = drop_data["value"]
        item_id = drop_data.get("item_id", drop_data.get("id", None))
        item_name = drop_data.get("item_name", drop_data.get("item", None))
        quantity = sanitize_quantity(drop_data.get("quantity"))
        if quantity is None:
            return SubmissionResponse(success=False, message="Invalid drop quantity")
        auth_key = drop_data.get("auth_key", None)
        player_name = drop_data.get("player_name", drop_data.get("player", None))
        account_hash = drop_data["acc_hash"]
        plugin_version = drop_data.get("p_v", None)
        # The RuneLite plugin sends this embed field as "killcount" (no
        # underscore) and uses 0 when the KC isn't available — treat both as
        # absent rather than letting 0 read as a real kill count.
        kill_count = drop_data.get("kill_count", drop_data.get("killcount", None))
        try:
            kill_count = int(kill_count)
        except (TypeError, ValueError):
            kill_count = None
        if kill_count is not None and kill_count <= 0:
            kill_count = None
        player_name = str(player_name).strip()
        account_hash = str(account_hash)
        guid = drop_data.get("guid", None)
        downloaded = drop_data.get("downloaded", False)
        image_url = drop_data.get("image_url", None)
        used_api = drop_data.get("used_api", False)
        # Intake path: 'manual' = website manual submit (/manual-submit). NOT
        # drop_data["source"] — that key is the NPC name (line below). Drives
        # per-group manual-submission policies (suggestion #45).
        intake_source = drop_data.get("intake_source") or None
        raw_players_included = drop_data.get("players_included", drop_data.get("nearby_players"))
        if raw_players_included is None:
            # Legacy fallback: pre-5.3 plugins sent the participant list as a
            # "members" embed field (comma-separated, literal "none" when
            # empty). Since ~5.3 (NearbyPlayerTracker, plugin commit 84356cc)
            # the plugin sends "nearby_players" — handled above — and omits it
            # entirely when nobody is nearby; see services/split_observer.py.
            raw_players_included = drop_data.get("members")
        players_included = _normalize_incoming_players(raw_players_included)
        # How many people the drop was ACTUALLY split between, receiver included.
        # Lets a submitter account for shares taken by people DropTracker can't
        # credit (untracked, not in the group, or left unnamed) so the divisor
        # matches the real party instead of collapsing to whoever we recognise.
        split_size = _normalize_split_size(drop_data.get("split_size"), players_included)
        # Raid-party evidence (plugin >= 5.4.3, raid-sourced only): the party
        # size the game itself reported plus which source produced the roster.
        # Reconciled against the participant list BEFORE anything consumes it —
        # points, GP splits, the events queue and the observer all see the
        # gated result, so a proven-solo raid can never share credit.
        raid_party_size = _normalize_raid_party_size(drop_data.get("raid_party_size"))
        roster_source = drop_data.get("roster_source")
        players_included, split_size, evidence_note, solo_stripped = _apply_raid_party_evidence(
            players_included, split_size, raid_party_size, roster_source
        )
        if evidence_note:
            print(f"[RaidPartyGuard] {player_name} / {npc_name} "
                  f"(guid={guid}): {evidence_note}")
        debug_print(
            "Drop split payload players_included "
            f"raw_type={type(raw_players_included).__name__} raw_value={raw_players_included} "
            f"normalized_type={type(players_included).__name__} normalized_value={players_included} "
            f"raid_party_size={raid_party_size} roster_source={roster_source} split_size={split_size}"
        )

        config_prefix = get_config_prefix(world_type)
        # Seasonal or hardcore: mirror tables, main-only features skipped.
        side_world = is_side_world(world_type)
        dedup_type = f"{world_type}_drop" if side_world else "drop"

        # dedupe via NotifiedSubmission cache in caller; keep local prevention via ensure_can_create
        from .common import ensure_can_create

        if not await ensure_can_create(session, guid, dedup_type):
            return

        debug_print(
            f"Extracted data - Player: {player_name}, Item: {item_name} (ID: {item_id}), NPC: {npc_name}"
        )
        debug_print(f"Value: {value}, Quantity: {quantity}, Used API: {used_api}")
        debug_print(f"Account hash: {account_hash[:8]}... (truncated), Kill count: {kill_count}")
        debug_print(f"Ensuring item exists for drop...")

        item = await ensure_item_for_drop(session, item_id, item_name)
        if not item:
            debug_print(f"Item {item_name} not found in database, aborting")
            return SubmissionResponse(success=False, message=f"Item was not found in the database")
        item_id = item.item_id
        debug_print(f"Item validated - ID: {item_id}, Name: {item_name}")
        log_checkpoint("ensure_item_for_drop")

        debug_print(f"Ensuring player and auth...")
        player, authed, user_exists = await ensure_player_and_auth(
            session, player_name, account_hash, auth_key, world_type=world_type
        )
        if not player:
            debug_print("Player not found in the database")
            return SubmissionResponse(success=False, message=f"Player {player_name} not found in the database")
        if not user_exists or not authed:
            debug_print(player_name + " failed auth check")
            return SubmissionResponse(success=False, message=f"Player {player_name} failed auth check")
        apply_account_type(player, drop_data.get("account_type"), world_type)
        debug_print(
            f"Player validated - ID: {player.player_id}, Name: {player_name}, Authed: {authed}"
        )
        log_checkpoint("ensure_player_and_auth")

        debug_print(f"Ensuring NPC ID for {npc_name}...")
        npc_id, npc_name = await ensure_npc_id_for_player(
            session, npc_name, player.player_id, player_name, use_external_session
        )
        if npc_id is None:
            debug_print(f"NPC ID could not be resolved for {npc_name}, aborting")
            return SubmissionResponse(success=False, message=f"NPC ID could not be resolved for {npc_name}, aborting")
        debug_print(f"NPC validated - ID: {npc_id}, Name: {npc_name}")
        log_checkpoint("ensure_npc_id_for_player")

        player_id = player.player_id
        # "Item is known" cache. Namespaced + TTL'd: this used to be
        # `SET <item_id> <item_id>` with no expiry, which littered the
        # keyspace with thousands of permanent bare-number keys.
        item_known_key = f"item:known:{item_id}"
        item_cache = redis_client.get(item_known_key)
        if not item_cache:
            item_cache = session.query(type(item).item_id).filter(type(item).item_id == item_id).first()
        if item_cache:
            redis_client.client.set(item_known_key, "1", ex=7 * 24 * 3600)
        else:
            notification_data = {
                "item_name": item_name,
                "player_name": player_name,
                "item_id": item_id,
                "npc_name": npc_name,
                "value": value,
            }
            await create_notification(
                "new_item",
                player_id,
                notification_data,
                existing_session=session if use_external_session else None,
            )
            debug_print(f"Item not found... {item_id} {item_name}")
            return SubmissionResponse(
                success=False, message=f"Item {item_name} not found in the database"
            )

        debug_print(f"Calculating drop value...")
        if world_type == HARDCORE_WORLD_TYPE:
            # The client's price, as sent: our values are main-game GE prices,
            # and Hardcore Worlds have an economy of their own.
            raw_drop_value = int(value)
        else:
            raw_drop_value = await get_true_item_value(item_name, int(value), item_id=item_id)
        drop_value = int(raw_drop_value) * int(quantity)
        debug_print(
            f"Drop value calculated - Raw: {raw_drop_value}, Total: {drop_value} ({quantity}x)"
        )

        # Reject implausible totals (spoofed quantity on a valuable item).
        if exceeds_value_sanity_limit(raw_drop_value, quantity):
            print(
                f"[DropGuard] Rejected implausible drop total: {item_name} "
                f"unit={raw_drop_value} x qty={quantity} from {player_name}"
            )
            return SubmissionResponse(
                success=False,
                message="Drop value exceeds the plausible maximum and was rejected",
            )

        from .clog_drop_mirror import is_mirrored_pair

        if drop_value > 1000000 and not is_mirrored_pair(item_id, npc_name):
            debug_print(f"High value drop detected, verifying item/NPC combination...")
            # Offload the wiki lookup to a worker thread so a slow/hanging
            # verification can't block this event loop (and the systemd-watchdog
            # health check that shares it). See _verify_high_value_drop_sync.
            is_from_npc = await asyncio.to_thread(
                _verify_high_value_drop_sync, item_name, npc_name
            )
            if not is_from_npc:
                print(f"Verification failed: {item_name} is not from {npc_name}")
                return SubmissionResponse(
                    success=False, message=f"Item {item_name} is not from NPC {npc_name}"
                )
            debug_print(f"Item/NPC combination verified successfully")
        log_checkpoint("high_value_verification")

        debug_print(f"Processing attachment data...")
        attachment_url, attachment_type = resolve_attachment_from_drop_data(drop_data)
        debug_print(f"Attachment resolved - URL: {attachment_url}, Type: {attachment_type}")
        video_key = drop_data.get("video_key")

        debug_print(f"Creating drop object in database...")
        drop = await db.create_drop_object(
            item_id=item_id,
            player_id=player_id,
            # Server ACCEPT time, not worker-pickup time: a queue backlog must
            # not book a kill earned before midnight into the next month.
            date_received=received_at(drop_data),
            npc_id=npc_id,
            value=int(raw_drop_value),
            quantity=int(quantity),
            image_url=attachment_url if attachment_url else None,
            authed=authed,
            attachment_url=attachment_url,
            attachment_type=attachment_type,
            used_api=used_api,
            unique_id=guid,
            existing_session=session if use_external_session else None,
            model_class=get_world_model(world_type, "drop"),
            source=intake_source,
            kill_count=kill_count,
        )
        

        

        #debug_print(f"Drop created successfully - Drop ID: {drop.drop_id if drop else 'None'}")
        if not drop:
            debug_print("Failed to create drop")
            return SubmissionResponse(success=False, message=f"Failed to create drop")
        log_checkpoint("create_drop_object")
        if not side_world and intake_source != "manual":
            # An item with a collection log slot: the player's stored log
            # counts it now instead of at their next read of the log.
            from utils import clog_live

            if clog_live.record_drop(session, player_id, item_id, quantity) is not None:
                try:
                    if use_external_session:
                        session.flush()
                    else:
                        session.commit()
                except Exception as e:
                    session.rollback()
                    print(f"[ClogLive] Couldn't save the count for drop {drop.drop_id}: {e}")
        bundle_id = drop_data.get("_bundle_id")
        if bundle_id:
            # The kill's whole-loot tally, for {loot_value} on a combined post
            # (services/combined_notifications.py). Below-minimum items count.
            try:
                from services.combined_notifications import record_bundle_item
                record_bundle_item(bundle_id, drop_value)
            except Exception as e:
                print(f"[CombinedPosts] Couldn't tally bundle {bundle_id}: {e}")

        # Per-group manual-submission policy (suggestion #45): a group may
        # withhold manual drops from ITS boards/notifications — permanently
        # ('excluded': block / authorized_only) or pending an admin's review
        # ('pending': confirm). Never affects global tracking or the player's
        # other groups. Recorded durably so board rebuilds re-apply it
        # (drop_group_moderation). Both statuses withhold at intake.
        manual_moderation = {}
        if intake_source == "manual" and not side_world:
            try:
                from .manual_policy import manual_moderation_for_player, record_moderation
                manual_moderation = manual_moderation_for_player(
                    session, player, [g.group_id for g in (player.groups or [])],
                    trusted_group_ids=trusted_group_ids(drop_data),
                )
                if manual_moderation:
                    record_moderation(session, drop.drop_id, manual_moderation)
                    try:
                        if use_external_session:
                            session.flush()
                        else:
                            session.commit()
                    except Exception:
                        # A failed flush/commit leaves the session pending-
                        # rollback; clear it before the outer handler's
                        # "never fail the submission" continue, or every
                        # later commit on this session dies too.
                        try:
                            session.rollback()
                        except Exception:
                            pass
                        raise
                    print(f"[ManualPolicy] Drop {drop.drop_id} withheld from groups "
                          f"{ {g: s for g, (s, _p) in manual_moderation.items()} } "
                          f"by manual_submission_policy")
                    # Ping each group's admin channel about drops now awaiting
                    # review (confirm policy). Best-effort; never fails intake.
                    try:
                        from .manual_policy import notify_pending_review
                        await notify_pending_review(
                            session, drop, player, item_name, npc_name, drop_value,
                            [g for g, (s, _p) in manual_moderation.items() if s == "pending"],
                            use_external_session=use_external_session,
                        )
                    except Exception as ne:
                        print(f"[ManualPolicy] Couldn't queue pending-review ping: {ne}")
            except Exception as e:
                # A policy failure must never fail the submission; the drop
                # counts everywhere (legacy behavior) rather than nowhere.
                manual_moderation = {}
                print(f"[ManualPolicy] Policy check failed for drop {getattr(drop, 'drop_id', '?')}: {e}")
        excluded_group_ids = set(manual_moderation)
        log_checkpoint("manual_policy")

        try:
            debug_print("Updating player in redis...")
            redis_updates.add_to_player(
                player, drop, world_type=world_type, item_name=item_name, npc_name=npc_name,
                exclude_group_ids=excluded_group_ids,
            )
            debug_print("Player redis update completed")
        except Exception as e:
            print(f"[RedisSync] Failed to update player {player_id} in redis for drop {getattr(drop, 'drop_id', '?')}: {e}")
        log_checkpoint("redis_add_to_player")

        # Event engine hook (Task 17): one gated, fire-and-forget LPUSH.
        # No DB queries; a Redis hiccup can never fail the submission.
        try:
            from services.event_engine import queue_submission
            queue_submission(
                "drop", player_id, guid,
                {
                    "item_id": item_id,
                    "item_name": item_name,
                    "npc_id": npc_id,
                    "npc_name": npc_name,
                    "value": int(raw_drop_value),
                    "quantity": int(quantity),
                    "total_value": int(drop_value),
                    "kill_count": kill_count,
                    # The payload (= one kill's loot) this drop arrived in.
                    # Effort counts the kill by it when there is no kill count.
                    "kill_id": drop_data.get("_kill_id"),
                    "image_url": drop.image_url,
                    "source_id": getattr(drop, "drop_id", None),
                    "plugin_version": plugin_version,
                    # Who else was in the kill, after the raid-party evidence
                    # gate above (a proven-solo raid arrives as []), plus the
                    # game's own head count for raids. Group-content BotW
                    # races judge the kill on these; nothing else reads them.
                    "party": list(players_included or []),
                    "party_size": raid_party_size,
                },
                world_type=world_type, player_name=player_name,
                # The envelope's used_api means "came from the plugin" to the
                # events engine (submission_policy confirm_non_api/api_only) —
                # independent of the Drop row's used_api column, which records
                # the intake transport (API vs Discord webhook).
                ts=event_ts(drop_data),
                used_api=envelope_from_plugin(drop_data),
                trusted_event_ids=trusted_event_ids(drop_data),
            )
        except Exception:
            pass

        # TEMP (2026-08) split-source observation: records which sources arrive
        # with nearby players so we can pick where split tracking belongs.
        # Fail-open; remove this call with services/split_observer.py once the
        # split-source list is settled.
        try:
            if world_type == "main" and envelope_from_plugin(drop_data):
                from services.split_observer import record_drop
                record_drop(
                    npc_id=npc_id,
                    npc_name=npc_name,
                    player_name=player_name,
                    players=players_included,
                    plugin_version=plugin_version,
                    guid=guid,
                    party_size=raid_party_size,
                    roster_source=roster_source,
                    solo_stripped=solo_stripped,
                )
        except Exception:
            pass

        debug_print(f"Getting player groups for {player_name}...")
        player_groups = get_player_groups_with_global(session, player)
        log_checkpoint("get_player_groups")
        debug_print(
            f"Player groups found: {[group.group_name for group in player_groups]}"
        )
        group_ids = [group.group_id for group in player_groups]
        group_config_values = {}
        if group_ids:
            from utils import group_config as gc
            group_config_values = gc.get_bulk(
                session,
                group_ids,
                [
                    f"{config_prefix}minimum_value_to_notify",
                    f"{config_prefix}send_stacks_of_items",
                    "split_gp_tracking",
                ],
            )
            debug_print(
                "Loaded group notification configs: "
                + ", ".join(
                    f"group_id={gid} {key}={val}"
                    for (gid, key), val in group_config_values.items()
                )
                if group_config_values
                else "Loaded group notification configs: none"
            )

        log_checkpoint("group_config_queries")

        # Split-source policy: whether this NPC is a place we track splits at
        # all. Group-independent (a fact about the kill, not about a roster), so
        # it is resolved once here rather than per group. Ships in shadow mode:
        # allows_split() only ever returns False once an admin sets the policy
        # to "enforce" — until then it just counts what enforcement would stop.
        split_source_allowed = True
        # Team size for the posts, from the same list: it doubles as the record
        # of which bosses can be done in a group. Display only.
        team_size = None
        try:
            from services.split_observer import pv_capable
            from utils.drop_team_size import drop_team_size
            from utils.split_policy import get_eligible

            team_size = drop_team_size(
                get_eligible(session).get(int(npc_id)) if npc_id else None, npc_name,
                players=players_included, split_size=split_size,
                raid_party_size=raid_party_size, roster_source=roster_source,
                reports_nearby=intake_source != "manual" and pv_capable(plugin_version),
            )
        except Exception as e:
            print(f"Couldn't work out the team size for {npc_name}: {e}")
        try:
            from utils import split_policy

            split_source_allowed = split_policy.allows_split(
                npc_id, npc_name=npc_name, session=session
            )
        except Exception as e:
            # A policy read must never cost a submission its splits.
            print(f"[SplitPolicy] Eligibility check failed for npc_id={npc_id}: {e}")
        log_checkpoint("split_policy")

        sent_group_notifications = []
        debug_print(f"Processing notifications for {len(player_groups)} groups...")
        has_awarded_points = False
        for group in player_groups:
            await asyncio.sleep(0)
            group_id = group.group_id
            if group_id in excluded_group_ids:
                # manual_submission_policy withheld this drop from this group:
                # no notification, no group points, no split credits.
                debug_print(f"Group {group_id} excluded by manual_submission_policy - skipping")
                continue
            group_points_result = {
                "receiver_points_awarded": 0,
                "receiver_current_points": 0,
                "total_points_awarded": 0,
                "awarded_members": [],
            }
            # print(f"Processing group: {group.group_name} (ID: {group_id})")
            """ Here we can process the drop to determine if it needs to be calculated for a point award (group-specific points) """

            if side_world:
                # TODO: award group points for seasonal drops once award_points_in_leagues
                # config key is supported. Check group config for "award_points_in_leagues"
                # before calling check_and_award_points with the seasonal entry_id.
                pass
            else:
                async def perform_point_check():
                    nonlocal has_awarded_points, group_points_result
                    from .common import check_group_point_system_active
                    point_system_active = check_group_point_system_active(group_id, session)
                    if point_system_active and not raid_loot_points_eligible(drop_data):
                        print(f"[RaidPartyGuard] {player_name} / {npc_name} (guid={guid}): "
                              "raid loot claimed outside the raid with no party open; no points")
                        point_system_active = False
                    debug_print(
                        f"Group {group_id} point check start: active={point_system_active}, "
                        f"players_included={players_included}, item_id={item_id}, npc_id={npc_id}, "
                        f"value={int(drop.value) * int(drop.quantity)}, quantity={int(drop.quantity)}"
                    )
                    if point_system_active:
                        from .point_awards import check_and_award_points
                        group_points_result = await check_and_award_points(
                            "drop",
                            group_id,
                            player_id,
                            int(drop.value) * int(drop.quantity),
                            players_included=players_included,
                            item_id=item_id,
                            npc_id=npc_id,
                            quantity=int(drop.quantity),
                            entry_id=getattr(drop, "drop_id", None),
                            submission_guid=guid,
                            submission_timestamp=drop_data.get("timestamp"),
                            external_session=session,
                        )
                        debug_print(
                            f"Group {group_id} point check result: receiver_points_awarded="
                            f"{group_points_result.get('receiver_points_awarded', 0)} "
                            f"receiver_current_points={group_points_result.get('receiver_current_points', 0)} "
                            f"total_points_awarded={group_points_result.get('total_points_awarded', 0)} "
                            f"awarded_members={group_points_result.get('awarded_members', [])}"
                        )
                        if int(group_points_result.get("total_points_awarded", 0)) > 0:
                            has_awarded_points = True
                    else:
                        pass # print("Group does not have custom point system active")

                try:
                    await perform_point_check()
                except Exception as e:
                    print(f"Couldn't perform check against group point awards... e: {e}")
                    pass

            # --- Split GP tracking ---
            split_tracking_enabled = (
                group_config_values.get((group_id, "split_gp_tracking")) == "1"
            )
            if split_tracking_enabled and (players_included or split_size) and not side_world:
                # A split really was about to run here: count it against the
                # source policy (per group, since split credit is per group)
                # before deciding whether the policy lets it through.
                try:
                    from utils import split_policy

                    split_policy.record_split_event(npc_id, npc_name, session=session)
                except Exception:
                    pass
                if not split_source_allowed:
                    print(f"[SplitPolicy] Skipped split for group {group_id}: {npc_name} "
                          f"(npc_id={npc_id}) is not a split-eligible source "
                          f"(drop_id={getattr(drop, 'drop_id', '?')})")
                else:
                    try:
                        credited = await _award_split_gp_credits(
                            session=session,
                            drop=drop,
                            group=group,
                            receiver_player_id=player_id,
                            players_included=players_included or [],
                            drop_value=drop_value,
                            world_type=world_type,
                            split_size=split_size,
                        )
                        if credited:
                            print(f"[SplitTracking] Split {drop_value} gp across {credited + 1} participants "
                                  f"for group {group_id} (drop_id={drop.drop_id}, receiver={player_id})")
                    except Exception as e:
                        print(f"[SplitTracking] Failed to apply split credits for group {group_id}: {e}")

            min_value_raw = group_config_values.get((group_id, f"{config_prefix}minimum_value_to_notify"))
            try:
                min_value_to_notify = int(min_value_raw) if min_value_raw is not None else 2500000
            except (TypeError, ValueError):
                min_value_to_notify = 2500000
            debug_print(f"Group {group_id} minimum value to notify: {min_value_to_notify}")

            send_stacks_value = group_config_values.get((group_id, f"{config_prefix}send_stacks_of_items"))
            send_stacks = str(send_stacks_value).lower() in ("1", "true") if send_stacks_value is not None else False
            debug_print(
                f"Group {group_id} config snapshot: minimum_value_to_notify_raw={min_value_raw}, "
                f"minimum_value_to_notify={min_value_to_notify}, send_stacks_of_items_raw={send_stacks_value}, "
                f"send_stacks_of_items={send_stacks}"
            )

            debug_print(
                f"Checking notification criteria - Raw value: {raw_drop_value}, Drop value: {drop_value}, Send stacks: {send_stacks}"
            )
            group_points_awarded = int(group_points_result.get("receiver_points_awarded", 0))
            group_has_awarded_points = int(group_points_result.get("total_points_awarded", 0)) > 0
            awarded_members = group_points_result.get("awarded_members", []) or []
            value_criteria_met = int(raw_drop_value) >= min_value_to_notify or (
                send_stacks == True and int(drop_value) > min_value_to_notify
            )
            notify_reason = "value" if value_criteria_met else None
            if notify_reason is None:
                # Always-announce list: leaders name items/NPCs that post
                # regardless of value (the "notable" zero-value kits and pieces
                # the plugin force-screenshots). Fail-closed: a lookup fault
                # leaves the drop behaving exactly as it does today.
                try:
                    from db.notification_always_list import always_announce_reason
                    always_hit = always_announce_reason(
                        session, group_id, item_name=item_name, npc_name=npc_name
                    )
                except Exception as e:
                    always_hit = None
                    print(f"[AlwaysList] Lookup failed for group {group_id}: {e}")
                if always_hit:
                    notify_reason = "always_list"
                    debug_print(f"Group {group_id}: {always_hit}")
            if notify_reason is None and group_has_awarded_points:
                # Points landed but nothing would have announced them: the
                # notify_points_awarded toggle (opt-in, default OFF) posts the
                # drop so a group that asked is never awarded points in the dark.
                from .common import points_notify_enabled
                if points_notify_enabled(session, group_id):
                    notify_reason = "points"
                    debug_print(
                        f"Group {group_id}: announcing below-threshold drop because "
                        f"{group_points_result.get('total_points_awarded', 0)} group points were awarded"
                    )
            if notify_reason is not None:
                if await screenshot_required(session, group_id):
                    # Treat video submissions as satisfying screenshot requirement
                    if not drop.image_url and not video_key:
                        notice = screenshot_gate_notice(session, player_id, group.group_name, f"{item_name} drop", value=int(raw_drop_value))
                        continue ## Skipping this group in the loop; as there is no image despite the group's requirement of one

                debug_print(f"Notification criteria met for group {group_id} (reason: {notify_reason})")
                # Global (site-wide) points are retired: nothing spends them,
                # and the award cost a commit + a balance SUM per notable drop.
                # Clan points come from the group engine above.
                notification_data = {
                    "drop_id": drop.drop_id,
                    "guid": guid,
                    "item_name": item_name,
                    "npc_name": npc_name,
                    "value": value,
                    "quantity": quantity,
                    "total_value": drop_value,
                    "kill_count": kill_count,
                    **display_kc_fields(drop_data),
                    "team_size": team_size,
                    "player_name": player_name,
                    "player_id": player_id,
                    "image_url": drop.image_url,
                    "video_key": video_key,
                    "attachment_type": attachment_type,
                    "points_awarded": group_points_awarded,
                    "has_awarded_points": group_has_awarded_points,
                    "group_points_awarded": group_points_awarded,
                    "group_points_receiver_total": int(group_points_result.get("receiver_current_points", 0)),
                    "group_points_member_count": len(awarded_members),
                    "group_points_members_awarded": awarded_members,
                    "notify_reason": notify_reason,
                    "world_type": world_type,
                    "plugin_version": plugin_version,
                    "item_id": item_id,
                }
                if bundle_id:
                    notification_data["bundle_id"] = bundle_id
                if group_id > 2:
                    sent_group_notifications.append(group.group_name)
                    debug_print(f"Added {group.group_name} to notification list")

                print(f"Creating group notification for {player_name} in group {group_id}")
                await create_notification(
                    "drop",
                    player_id,
                    notification_data,
                    group_id,
                    existing_session=session if use_external_session else None,
                )
            else:
                debug_print(
                    f"Notification criteria NOT met for group {group_id} - skipping"
                )
        # --- Personal submission DM (supporter perk) -----------------------
        # Queued ONCE per drop, OUTSIDE the group loop: the user's own
        # dm_min_value is the only value filter. Group notification criteria
        # (minimum_value_to_notify, screenshot requirements) must not gate a
        # personal DM — that coupling silently dropped DMs for low-value
        # drops. Entitlement + opt-in are checked in is_user_dm_enabled and
        # re-checked at send time.
        try:
            if player and player.user and is_user_dm_enabled(session, player.user_id, "dm_drops"):
                from db.models import UserConfiguration

                min_dm_raw = (
                    session.query(UserConfiguration.config_value)
                    .filter(
                        UserConfiguration.user_id == player.user_id,
                        UserConfiguration.config_key == "dm_min_value",
                    )
                    .scalar()
                )
                try:
                    min_dm_value = int(min_dm_raw) if min_dm_raw else 0
                except (TypeError, ValueError):
                    min_dm_value = 0
                if int(drop_value) >= min_dm_value:
                    debug_print(f"Creating personal DM notification for user {player.user_id}")
                    await create_notification(
                        "dm_drop",
                        player_id,
                        {
                            "drop_id": drop.drop_id,
                            "guid": guid,
                            "item_name": item_name,
                            "npc_name": npc_name,
                            "value": value,
                            "quantity": quantity,
                            "total_value": drop_value,
                            "kill_count": kill_count,
                            **display_kc_fields(drop_data),
                            "player_name": player_name,
                            "player_id": player_id,
                            "image_url": drop.image_url,
                            "video_key": video_key,
                            "attachment_type": attachment_type,
                            "world_type": world_type,
                            "plugin_version": plugin_version,
                        },
                        existing_session=session if use_external_session else None,
                    )
        except Exception as e:
            print(f"Couldn't queue personal DM notification: {e}")

        # KC milestones (1st kill / every Nth) — outside the notify-criteria
        # branch above on purpose: a below-minimum-value drop still carries the
        # kill count that crosses a milestone. Gates (main world, plugin path,
        # WOM-recognized boss) live in the helper; a failure here must never
        # cost the drop itself.
        if kill_count is not None:
            try:
                from .kc_milestones import handle_kill_count

                await handle_kill_count(
                    session,
                    player,
                    npc_id,
                    npc_name,
                    kill_count,
                    world_type=world_type,
                    from_plugin=envelope_from_plugin(drop_data),
                    image_url=drop.image_url or "",
                    plugin_version=plugin_version,
                    use_external_session=use_external_session,
                    player_groups=player_groups,
                )
            except Exception as e:
                # An infrastructure fault here has already killed the
                # transaction: swallowing it cannot save the drop, it only
                # turns a retryable envelope into dead-lettered poison.
                reraise_if_session_broken(e)
                print(f"[KcMilestones] Check failed for drop {getattr(drop, 'drop_id', '?')}: {e}")

        if not use_external_session:
            debug_print(f"Committing session (we own it)")
            session.commit()
        else:
            debug_print(f"Not committing session (external session)")

        debug_print(f"Drop processor completed for {player_name}")
        if sent_group_notifications != []:
            group_name = ", ".join(sent_group_notifications)
            debug_print(
                f"Returning success with group notifications: {group_name}"
            )
            debug_print(f"=== DROP PROCESSOR END (SUCCESS) ===")
            # A real notice (screenshot gate etc.) always goes out; only the
            # routine confirmation is optional.
            if notice == "":
                try:
                    if wants_drop_confirmation(session, drop_data, player_id):
                        notice = f"Drop processed - a message has been sent to {group_name} for you"
                except Exception as e:
                    print(f"[DropConfirm] pref check failed, sending confirmation: {e}")
                    notice = f"Drop processed - a message has been sent to {group_name} for you"
            return SubmissionResponse(
                success=True,
                message=f"Drop created successfully",
                notice=notice or None,
            )
        else:
            debug_print(f"Returning success without group notifications")
            debug_print(f"=== DROP PROCESSOR END (SUCCESS) ===")
            # A drop withheld from EVERY group lands here, so this is exactly
            # the case where the screenshot notice matters most - without it the
            # players the image gate actually stops are the only ones never told
            # why their drop went unposted.
            return SubmissionResponse(
                success=True,
                message=f"Drop created successfully",
                notice=notice if notice != "" else None,
            )

    except Exception as e:
        log_checkpoint("exception_handling")
        if not use_external_session:
            debug_print(f"Exception occurred, rolling back session: {e}")
            session.rollback()
        else:
            debug_print(f"Exception occurred with external session: {e}")
        debug_print(f"Error in drop_processor: {e}")
        debug_print(f"=== DROP PROCESSOR END (ERROR) ===")
        raise
    finally:
        total_elapsed = time.perf_counter() - start_time
        player_label = locals().get("player_name", "unknown") or "unknown"
        item_label = locals().get("item_name", "unknown") or "unknown"
        #print(f"[DropPerf] total processing time {total_elapsed:.3f}s for player {player_label} item {item_label}")


