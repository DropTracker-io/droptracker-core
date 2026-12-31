"""Personal Best (PB) submission processing.

A submission carries two times: the kill this message describes
(``current_time_ms``) and, when the game quoted one, the standing personal best
(``personal_best_ms``). Both are expected on the metric the game itself tracks
a PB on — the in-raid time for ToB/ToA, not the wall-clock "total completion
time" the raid also prints. Plugin versions below 5.4.1 sent the total for
those raids (ticket #361), which is always slower than the stored row, so no
ToB PB could be recognised; ``selectTimeLine`` in the plugin's ``PbHandler``
is what normalises that at the source.
"""

import asyncio
from datetime import datetime

from sqlalchemy.exc import IntegrityError

from .common import (
    is_side_world,
    get_world_model,
    SubmissionResponse,
    convert_to_ms,
    convert_from_ms,
    ensure_npc_id_for_player,
    apply_account_type,
    ensure_player_by_name_then_auth,
    get_player_groups_with_global,
    create_notification,
    get_player_boss_kills,
    is_user_dm_enabled,
    award_points_to_player,
    screenshot_gate_notice,
    screenshot_required,
    select_session_and_flag,
    ensure_can_create,
    debug_print,
    is_truthy_config,
    get_config_prefix,
    envelope_from_plugin,
    trusted_event_ids,
    trusted_group_ids,
    event_ts,
    SEASONAL_WORLD_TYPE,
    SeasonalPersonalBestEntry,
    reraise_if_session_broken,
)


def _pb_party(pb_data) -> list:
    """The kill's other players from the plugin's ``nearby_players``, in the
    same normalized shape drops send to the events queue ([] when absent)."""
    try:
        from .drop import _normalize_incoming_players

        return list(_normalize_incoming_players(pb_data.get("nearby_players")) or [])
    except Exception:
        return []


def _time_to_ms(value) -> int:
    """Milliseconds from a plugin time value: formatted ("1:23.40"), raw ms
    int (form API path), or garbage ("N/A" on untimed kills, None) → 0.
    convert_to_ms alone returns None on unparseable input and raises on
    non-strings, and its results were compared unguarded.

    The result is snapped onto the game's 600ms tick grid. A client with
    precise timing off prints whole seconds, so its times are a rounded
    version of the real duration and cannot be compared against a precise
    client's on the same board. Snapping is a fixed point on every
    tick-aligned value, so it only ever moves a time that is provably
    non-precise, and it only ever moves it *upwards* — a rounded display is
    credited with the slowest duration it could stand for, never the fastest
    (ticket #182). See ``utils.pb_time``.
    """
    from utils.pb_time import snap_to_tick

    if value is None:
        return 0
    if isinstance(value, (int, float)):
        return snap_to_tick(max(int(value), 0))
    ms = convert_to_ms(str(value))
    return snap_to_tick(max(int(ms), 0)) if ms else 0


def _model_for_loadout(session, player_id, sent):
    """The outfit fingerprint to render for this personal best, with provenance.

    The plugin sends the fingerprint of what the player looked like at the
    kill itself (``model_fingerprint``, 6.1+), which is exact. An older client
    sends none; then the outfit the server most recently received for the
    player stands in. The model is uploaded whenever the player stands still
    in new gear, so at the moment of a kill it is nearly always what they
    walked in wearing - but it is a stand-in, and is recorded as ``recent``
    rather than ``kill`` so the site can say so.
    """
    from services.loadout import resolve_model_fingerprint

    fingerprint, source = resolve_model_fingerprint(sent, None)
    if fingerprint is not None or player_id is None:
        return fingerprint, source

    from db.models import PlayerState

    row = (
        session.query(PlayerState.model_fingerprint)
        .filter(PlayerState.player_id == player_id)
        .first()
    )
    return resolve_model_fingerprint(None, row[0] if row else None)


def _store_loadout(session, pb_entry, equipment_raw, inventory_raw, kill_set_best,
                   pb_row_changed, model_fingerprint_raw=None, player_id=None):
    """Persist the gear/inventory captured at the kill, if any was sent.

    Only a kill that itself set the stored best (``kill_set_best``) may write
    a loadout: the plugin sends gear on every timed kill, and storing it
    unconditionally put whatever the player wore on their latest slow kill
    onto a PB set months earlier (bug #236: Ascension crossbows on a June
    Leviathan PB). A silent sync (``pb_row_changed`` without
    ``kill_set_best``: the game reported a faster standing best than we held)
    clears the stored loadout instead, since it described a time that no
    longer exists and this kill's gear is not the gear of the synced time.
    Any other kill leaves the loadout untouched.

    Wrapped in its own try/except and a SAVEPOINT: this is an additive nicety,
    so a malformed loadout must not roll back or fail the personal best it is
    attached to.

    The character model is recorded alongside (``_model_for_loadout``) - only
    when there is a loadout row to hang it on. A player who opted out of
    sending gear gets no row and therefore no model on the leaderboard either;
    the two are one consent.

    Returns the set of item ids the loadout references so the caller can make
    sure their icons exist. Worn gear is frequently an item nobody has ever
    submitted as a drop, so it is never reached by the icon fetch on the item
    lookup path (``data/submissions/common._ensure_item_icon``) — without this
    the website renders those slots as the placeholder GIF forever.
    """
    item_ids: set[int] = set()
    if not kill_set_best:
        if pb_row_changed and pb_entry.id:
            try:
                from db.models import PersonalBestLoadout

                with session.begin_nested():
                    (
                        session.query(PersonalBestLoadout)
                        .filter(PersonalBestLoadout.pb_id == pb_entry.id)
                        .delete()
                    )
            except Exception as e:
                debug_print(f"Could not clear stale PB loadout: {e}")
        return item_ids
    try:
        from services.loadout import parse_loadout, serialize_loadout

        equipment_entries = parse_loadout(equipment_raw)
        inventory_entries = parse_loadout(inventory_raw)
        item_ids = {e["item_id"] for e in equipment_entries + inventory_entries}

        equipment = serialize_loadout(equipment_entries)
        inventory = serialize_loadout(inventory_entries)

        from db.models import PersonalBestLoadout

        if equipment is None and inventory is None:
            # Nothing sent with a new best: whatever loadout we hold describes
            # a time that no longer exists - keeping it would attribute the
            # wrong gear to the new best. Drop it.
            if pb_entry.id:
                with session.begin_nested():
                    (
                        session.query(PersonalBestLoadout)
                        .filter(PersonalBestLoadout.pb_id == pb_entry.id)
                        .delete()
                    )
            return item_ids

        session.flush()  # ensure pb_entry.id exists
        fingerprint, source = _model_for_loadout(session, player_id, model_fingerprint_raw)
        with session.begin_nested():
            row = (
                session.query(PersonalBestLoadout)
                .filter(PersonalBestLoadout.pb_id == pb_entry.id)
                .first()
            )
            if row is None:
                session.add(
                    PersonalBestLoadout(
                        pb_id=pb_entry.id,
                        equipment=equipment,
                        inventory=inventory,
                        model_fingerprint=fingerprint,
                        model_source=source,
                    )
                )
            else:
                # A later, better time replaces the loadout that achieved it -
                # model included, even when the new kill has none: the old
                # outfit describes a time that no longer exists.
                row.equipment = equipment
                row.inventory = inventory
                row.model_fingerprint = fingerprint
                row.model_source = source
    except Exception as e:
        debug_print(f"Could not store PB loadout: {e}")
    return item_ids


def pb_post_filter(session, group_ids, *, npc_id, npc_name, team_size, player_id,
                   time_ms, old_time_ms):
    """``({group_id: reason}, speed tier)`` for a new PB (suggestion #239).

    A group in the dict withholds the post for that reason
    (``utils.pb_notify_filter``); the speed tier ("grandmaster", ...) is the
    hardest combat achievement speed target the time meets, for the message.
    The global rank is looked up at most once, each clan rank only for a group
    that asks for one, and a failed lookup counts as met (fail-open).
    """
    from utils.ca_speed import speed_tier
    from utils.pb_notify_filter import load_rules, withheld_reason
    from utils.pb_rank import clan_rank, pb_board_rank

    tier = speed_tier(npc_name, team_size, time_ms)
    rules = load_rules(session, group_ids)
    if not any(r.active for r in rules.values()):
        return {}, tier

    cache = {}

    def _lookup(key, fn):
        if key not in cache:
            try:
                cache[key] = fn()
            except Exception as e:
                reraise_if_session_broken(e)
                debug_print(f"PB rank lookup {key} failed: {e}")
                cache[key] = None
        return cache[key]

    def _global():
        ranked = pb_board_rank(session, npc_id, team_size, player_id, include_player=True)
        return ranked[0] if ranked else None

    withheld = {}
    for gid, group_rules in rules.items():
        reason = withheld_reason(
            group_rules, npc_name=npc_name, team_size=team_size, time_ms=time_ms,
            old_time_ms=old_time_ms,
            clan_rank=lambda gid=gid: _lookup(("clan", gid), lambda: clan_rank(
                session, gid, npc_id, team_size, player_id)),
            global_rank=lambda: _lookup("global", _global),
        )
        if reason:
            withheld[gid] = reason
    return withheld, tier


async def pb_processor(pb_data, external_session=None, world_type="main"):
    from .pb_lines import expand, has_lines

    if has_lines(pb_data):
        # Plugins since 6.2 forward the kill's chat lines instead of parsing
        # them; each kill they hold is processed as an ordinary kill time.
        response = None
        for kill in expand(pb_data):
            response = await pb_processor(kill, external_session, world_type)
        return response
    debug_print(f"=== PB PROCESSOR START (world_type={world_type}) ===")
    debug_print(f"Raw PB data: {pb_data}")
    debug_print(f"External session provided: {external_session is not None}")

    session, use_external_session = select_session_and_flag(external_session)
    debug_print(f"Using external session: {use_external_session}")
    config_prefix = get_config_prefix(world_type)
    # Seasonal or hardcore: mirror tables, main-only features skipped.
    side_world = is_side_world(world_type)
    player_name = pb_data["player_name"]
    account_hash = pb_data["acc_hash"]
    boss_name = pb_data.get("npc_name", pb_data.get("boss_name", None))
    raw_current = pb_data.get("current_time_ms", pb_data.get("kill_time", 0))
    raw_best = pb_data.get("personal_best_ms", pb_data.get("best_time", 0))
    current_ms = _time_to_ms(raw_current)
    pb_ms = _time_to_ms(raw_best)
    # Whether each time was measured (precise timing on) or is a whole-second
    # display we rounded up. 6.1.0+ plugins say so outright; older ones still
    # show it in the format. Stored on the row so boards can label and
    # tie-break it — see utils.pb_time.
    from utils.pb_time import time_is_precise

    precise_flag = pb_data.get("precise_timing")
    current_precise = time_is_precise(raw_current, precise_flag)
    best_precise = time_is_precise(raw_best, precise_flag)
    if pb_ms == 0 and current_ms == 0:
        return
    # Canonical team encoding ("Solo", "2", …, "11-15") — see suggestion #50 —
    # capped at the number of players the boss can actually be fought with, so a
    # contaminated client roster can't invent a 7-man Theatre of Blood board
    # (suggestion #140), and folded into the game's own bracket so a client that
    # truncated "16-23 players" to "16" lands on the same board as the clan-chat
    # and adventure-log copies of that raid (suggestion #153).
    from utils.npc_names import canonical_team_size

    team_size = canonical_team_size(boss_name, pb_data.get("team_size", 1))
    # The embed path delivers "true"/"false" strings; the form path booleans.
    is_personal_best = pb_data.get("is_new_pb", pb_data.get("is_pb", False))
    is_personal_best = str(is_personal_best).strip().lower() in ("true", "1", "yes")
    time_ms = (
        current_ms if current_ms < pb_ms and current_ms != 0 else (pb_ms if pb_ms != 0 else current_ms)
    )
    time_precise = current_precise if time_ms == current_ms else best_precise
    auth_key = pb_data.get("auth_key", "")
    attachment_url = pb_data.get("attachment_url", None)
    attachment_type = pb_data.get("attachment_type", None)
    downloaded = pb_data.get("downloaded", False)
    image_url = pb_data.get("image_url", None)
    used_api = pb_data.get("used_api", False)
    unique_id = pb_data.get("guid", None)
    video_key = pb_data.get("video_key")
    video_url = pb_data.get("video_url")
    plugin_version = pb_data.get("p_v", None)
    # Absolute boss KC the plugin reads off the kill message. Sent on EVERY
    # timed kill (PbHandler puts it on the embed whether or not it's a PB) but
    # discarded here until the KC-milestone feature needed it. 0 = unknown.
    from .kc_milestones import parse_kill_count
    kill_count = parse_kill_count(pb_data.get("killcount", pb_data.get("kill_count")))
    # Gear/inventory the plugin captured at the moment of the kill (P2.0).
    # Absent for older clients and for players who opted out.
    equipment_raw = pb_data.get("equipment", None)
    inventory_raw = pb_data.get("inventory", None)
    # Outfit fingerprint at the kill, keying the uploaded character model.
    # Absent from clients before 6.1; see _model_for_loadout for the fallback.
    model_fingerprint_raw = pb_data.get("model_fingerprint", None)

    notice = ""

    dedup_type = f"{world_type}_pb" if side_world else "pb"
    if not await ensure_can_create(session, unique_id, dedup_type):
        debug_print(
            f"Personal Best entry with Unique ID {unique_id} already exists in the database, aborting"
        )
        return

    player = None
    dl_path = None
    npc_name = boss_name
    npc_id, npc_name = await ensure_npc_id_for_player(
        session, npc_name, 0, player_name, use_external_session
    )
    if npc_id is None:
        return
    # Hard-block: some NPCs have no real personal best (the game exposes none, so
    # our tracking is bugged and produces junk). PB submissions for a runtime-
    # managed set of npc_ids are dropped here at the single intake chokepoint —
    # covering every path (webhook API, queue consumer, both bots) and both
    # world types. Managed by superadmins via utils/pb_blocklist.
    try:
        from utils import pb_blocklist

        if pb_blocklist.is_blocked(npc_id, session):
            debug_print(f"PB submission for blocked npc_id={npc_id} ({npc_name}) dropped")
            return
    except Exception:
        # Fail open: a blocklist read error must never break PB intake.
        pass
    # A partial time (one Colosseum wave, one Doom delve level) filed as the
    # whole run would top the board forever (bug #140).
    from utils.pb_floors import below_floor

    if below_floor(npc_name, time_ms):
        debug_print(f"PB {time_ms}ms for {npc_name} is faster than any whole run; dropped")
        return
    player, authed, user_exists = await ensure_player_by_name_then_auth(
        session, player_name, account_hash, auth_key, world_type=world_type
    )
    if not player:
        return
    player_id = player.player_id
    if not user_exists or not authed:
        return
    apply_account_type(player, pb_data.get("account_type"), world_type)

    # The Doom 1 - 8 total can't beat the player's own level bests added up;
    # one that does is a single level from a client that mis-named it.
    from utils.doom_delve import DOOM_NPC_ID

    if npc_id == DOOM_NPC_ID and not side_world:
        try:
            from db.models import PersonalBestEntry
            from utils.pb_floors import DOOM_LEVELS, below_level_sum

            level_bests = [
                best for (best,) in session.query(PersonalBestEntry.personal_best).filter(
                    PersonalBestEntry.player_id == player_id,
                    PersonalBestEntry.npc_id.between(DOOM_NPC_ID + 1, DOOM_NPC_ID + DOOM_LEVELS),
                ).all()
            ]
            if below_level_sum(time_ms, level_bests):
                debug_print(f"Doom 1-8 total {time_ms}ms beats player {player_id}'s level bests; dropped")
                return
        except Exception as e:
            # Fail open: this check must never break PB intake.
            reraise_if_session_broken(e)
            debug_print(f"Doom level-sum check failed for player {player_id}: {e}")

    # Doom of Mokhaiotl: every timed delve level is a completion, PB or not,
    # so it can raise the player's deepest delve (the Hall of Fame board).
    # A SAVEPOINT, so a failed write can never cost the PB itself.
    if not side_world:
        try:
            from utils.doom_delve import completed_level, record_completed

            completed = completed_level(npc_id, pb_data.get("delve_level"))
            if completed:
                with session.begin_nested():
                    record_completed(session, player_id, *completed)
        except Exception as e:
            debug_print(f"Deepest delve update failed for player {player_id}: {e}")

    # TEMP (2026-08) split-source observation: kill-time submissions carry the
    # authoritative ToB/ToA/CoX roster (unused elsewhere) plus the game's
    # team_size, both evidence for where split tracking belongs. Fail-open;
    # remove with services/split_observer.py once the source list is settled.
    try:
        if world_type == "main" and envelope_from_plugin(pb_data):
            from services.split_observer import record_kill_time
            record_kill_time(
                npc_id=npc_id,
                npc_name=npc_name,
                player_name=player_name,
                raw_nearby=pb_data.get("nearby_players"),
                team_size=team_size,
                plugin_version=plugin_version,
                guid=unique_id,
            )
    except Exception:
        pass

    from db import PersonalBestEntry

    pb_model = get_world_model(world_type, "personal_best", PersonalBestEntry)
    pb_entry = (
        session.query(pb_model)
        .filter(
            pb_model.player_id == player_id,
            pb_model.npc_id == npc_id,
            pb_model.team_size == team_size,
        )
        .first()
    )
    old_time = None

    if is_personal_best:
        if attachment_url and not downloaded:
            try:
                from .common import get_extension_from_content_type, download_player_image

                file_extension = get_extension_from_content_type(attachment_type)
                file_name = f"pb_{player_id}_{boss_name.replace(' ', '_')}_{int(datetime.now().timestamp())}"
                dl_path, external_url = await download_player_image(
                    submission_type="pb",
                    file_name=file_name,
                    player=player,
                    attachment_url=attachment_url,
                    file_extension=file_extension,
                    entry_id=pb_entry.id if pb_entry else 0,
                    entry_name=boss_name,
                )
                # dl_path is the local filesystem path; what gets stored on
                # the row (and shipped in notification embeds) must be the
                # public URL. Assigning through pb_entry here also crashed on
                # first-ever PBs (pb_entry is None until the row is created
                # below) — the non-API screenshot bug reported 2026-07-15.
                if external_url:
                    dl_path = external_url
            except Exception as e:
                from .common import app_logger

                app_logger.log(
                    log_type="error",
                    data=f"Couldn't download PB image: {e}",
                    app_name="core",
                    description="pb_processor",
                )
        elif downloaded:
            dl_path = image_url
    # This kill's own screenshot. The plugin also takes one of a kill that is
    # no personal best when a group announces its kill count (ticket #622); it
    # belongs to the milestone post, never to the stored best.
    kill_image = dl_path or (image_url if downloaded else None)
    # Whether the *stored* PB row changed — i.e. whether the Hall of Fame
    # leaderboard for this boss could now look different (a faster time, or a
    # brand-new team-size bracket). Drives the near-real-time HOF refresh below.
    pb_row_changed = False
    # Whether this kill's own time is now the stored best, so the gear it was
    # done in is the gear of the PB (see _store_loadout). Narrower than
    # pb_row_changed, which a silent sync also sets.
    kill_set_best = False
    # Whether THIS kill demonstrably set the best. A "Personal best: X"
    # segment (pb_ms) on the message means the game did NOT call this kill a
    # PB — a submission can pair a slower kill_time with a faster reported
    # best, and a stale stored row must not turn that into a fake
    # announcement. Only a kill faster than both the stored row and the
    # reported best earns a notification/points/ticker.
    #
    # Keep this even though plugin 5.4.1 fixed the ToB/ToA metric mix-up that
    # exposed it (ticket #361 — see the module docstring): clients below that
    # version still send wall-clock raid totals, and they must sync rather
    # than announce.
    beats_reported = pb_ms == 0 or (0 < current_ms < pb_ms)
    if pb_entry:
        # `current_ms == 0` means the kill had no timer ("N/A"), NOT an
        # infinitely fast kill — but `stored > 0` is true for every real row,
        # so an untimed kill used to pass this gate and overwrite a good time
        # with whatever the plugin currently believes its PB is, which can be
        # SLOWER than what we already hold.
        if current_ms > 0 and pb_entry.personal_best > current_ms and beats_reported:
            old_time = pb_entry.personal_best
            pb_entry.personal_best = time_ms
            pb_entry.new_pb = True
            pb_entry.kill_time = current_ms
            pb_entry.precise_timing = time_precise
            pb_entry.date_added = datetime.now()
            pb_entry.image_url = dl_path if dl_path else ""
            if video_url:
                pb_entry.video_url = video_url
            is_personal_best = True
            pb_row_changed = True
            kill_set_best = True
        else:
            is_personal_best = False
            # Every non-PB kill message still carries the game's standing PB
            # (pb_ms). When it is faster than the row, the row is stale — a
            # missed or clobbered earlier submission. Sync it down silently
            # so PBs self-heal on every kill (mirrors the adventure-log
            # convention): no notification, no points, no ticker — the HOF
            # refresh below still fires because the board changed.
            if 0 < pb_ms < pb_entry.personal_best:
                pb_entry.personal_best = pb_ms
                pb_entry.kill_time = pb_ms
                pb_entry.precise_timing = best_precise
                pb_entry.new_pb = False
                pb_entry.date_added = datetime.now()
                pb_row_changed = True
    else:
        # First row for this (player, npc, team size). time_ms is already
        # min(kill, reported best), so the create itself "syncs"; the
        # notification decision still requires the kill to have earned it.
        is_personal_best = is_personal_best and beats_reported
        pb_entry = pb_model(
            player_id=player_id,
            npc_id=npc_id,
            team_size=team_size,
            new_pb=is_personal_best,
            personal_best=time_ms,
            kill_time=current_ms,
            precise_timing=time_precise,
            date_added=datetime.now(),
            image_url=dl_path if dl_path else "",
            video_url=video_url,
            used_api=used_api,
            unique_id=unique_id,
        )
        # SAVEPOINT: web84a made unique_id UNIQUE here, so a replay of this
        # submission raises instead of inserting a second row. That is a no-op
        # SUCCESS — the PB is already recorded — and it must discard only this
        # row, not anything else staged on a caller-owned session.
        try:
            with session.begin_nested():
                session.add(pb_entry)
                session.flush()
            pb_row_changed = True
            # time_ms is the kill itself only when it beat the reported best;
            # a row created from a slower kill holds the game's standing best,
            # which some earlier, unseen kill set.
            kill_set_best = current_ms > 0 and beats_reported
        except IntegrityError:
            debug_print(
                f"PB entry with Unique ID {unique_id} already exists — replay, ignoring"
            )
            return

    # Attach the loadout once the PB row has an id. Best-effort by design: a
    # decorative extra must never cost the player their personal best.
    if pb_entry is not None and not side_world:
        loadout_item_ids = _store_loadout(
            session, pb_entry, equipment_raw, inventory_raw, kill_set_best,
            pb_row_changed, model_fingerprint_raw, player_id,
        )
        # Make sure the site can actually draw what we just stored. Costs one
        # stat() per id once the icons are cached, which is the normal case.
        if loadout_item_ids:
            try:
                from utils.item_images import ensure_item_images

                await ensure_item_images(loadout_item_ids)
            except Exception as e:
                debug_print(f"Could not ensure loadout item icons: {e}")

    if use_external_session:
        session.flush()
    else:
        session.commit()

    # Near-real-time Hall of Fame refresh (main-world only; the HOF reads
    # PersonalBestEntry, not the seasonal mirror). Best-effort cross-process
    # signal: the HOF bot drains this queue and edits just the affected boss
    # message within seconds instead of waiting for its periodic sweep.
    if pb_row_changed and not side_world:
        try:
            import json as _json
            from utils.redis import redis_client as _rc
            _rc.client.rpush(
                "hof:refresh:queue",
                _json.dumps({"player_id": int(player_id), "npc_id": int(npc_id)}),
            )
        except Exception:
            pass

    # Record badges (bug #250): re-check this boss's record now rather than
    # at the next hourly badge cycle. Only once the row is committed, since
    # the check runs on its own session; the cycle covers the rest.
    if pb_row_changed and not side_world and not use_external_session:
        try:
            from services.badges import refresh_boss_record

            await asyncio.to_thread(refresh_boss_record, npc_id, team_size)
        except Exception as e:
            debug_print(f"Record badge refresh failed: {e}")

    # Site-wide ticker (rt:feed): announce a stored new PB when it lands in
    # the top 25 of its (boss, team-size) board. Best-effort — the rank query
    # only runs on actual PB improvements, never the drop hot path.
    if pb_row_changed and is_personal_best and not side_world:
        try:
            from utils.pb_rank import pb_board_rank
            from services.realtime import publish_feed_personal_best

            ranked = pb_board_rank(session, npc_id, team_size, player_id)
            if ranked is not None and ranked[0] <= 25:
                publish_feed_personal_best(
                    player_id=player_id,
                    player_name=player.player_name or player_name,
                    npc_id=npc_id,
                    npc_name=npc_name,
                    time_ms=time_ms,
                    time_display=convert_from_ms(time_ms),
                    team_size=team_size,
                    rank=ranked[0],
                )
        except Exception as e:
            debug_print(f"Ticker PB publish failed: {e}")

    # Event engine hook (Task 17): gated, fire-and-forget LPUSH. EVERY kill
    # time (not just new PBs) is pushed so pb_target tasks match any
    # qualifying kill — but only a time this kill actually demonstrated: the
    # measured kill time, or the reported best when this kill just set it.
    # Never the standing PB on an untimed kill (it may predate the event).
    try:
        from services.event_engine import queue_submission
        if current_ms and current_ms > 0:
            _kill_ms = current_ms
        elif is_personal_best and pb_ms and pb_ms > 0:
            _kill_ms = pb_ms
        else:
            _kill_ms = None
        if _kill_ms:
            try:
                _kill_formatted = convert_from_ms(_kill_ms)
            except Exception:
                _kill_formatted = None
            queue_submission(
                "pb", player_id, unique_id,
                {
                    "npc_name": npc_name,
                    "time_ms": _kill_ms,
                    "team_size": team_size,
                    "kill_time_formatted": _kill_formatted,
                    "image_url": pb_entry.image_url,
                    "source_id": getattr(pb_entry, "id", None),
                    # Who else was in the kill (the plugin omits the field
                    # when nobody was). Group-content BotW races judge
                    # kill-time bonuses on it, the way drops are judged.
                    "party": _pb_party(pb_data),
                },
                world_type=world_type, player_name=player_name,
                # used_api means "came from the plugin" to the events engine
                # (API and Discord-webhook intake both count; mirrors drop.py).
                ts=event_ts(pb_data),
                used_api=envelope_from_plugin(pb_data),
                trusted_event_ids=trusted_event_ids(pb_data),
            )
    except Exception:
        pass

    # KC milestones (1st kill / every Nth): every timed kill carries an
    # absolute KC, so the watermark advances on ordinary kills too — that is
    # the whole reason this processor now reads the field. Gates (main world,
    # plugin path, WOM-recognized boss) live in the helper; a failure here
    # must never cost the PB itself.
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
                from_plugin=envelope_from_plugin(pb_data),
                image_url=kill_image or "",
                plugin_version=plugin_version,
                use_external_session=use_external_session,
            )
        except Exception as e:
            # See drop.py: a dead transaction cannot be salvaged by ignoring it.
            reraise_if_session_broken(e)
            print(f"[KcMilestones] Check failed for pb {getattr(pb_entry, 'id', '?')}: {e}")

    if is_personal_best:
        player_groups = get_player_groups_with_global(session, player)
        group_ids = [g.group_id for g in player_groups]
        pb_notify_configs = {}
        pb_withheld, pb_speed_tier = {}, None
        if group_ids:
            from utils import group_config as gc
            bulk = gc.get_bulk_effective(session, group_ids, [f"{config_prefix}notify_pbs"])
            pb_notify_configs = {gid: val for (gid, _key), val in bulk.items()}
            if not side_world:
                # Which PBs each group posts (suggestion #239). Recorded and
                # scored either way; this only decides the announcement.
                try:
                    pb_withheld, pb_speed_tier = pb_post_filter(
                        session, group_ids, npc_id=npc_id, npc_name=npc_name,
                        team_size=team_size, player_id=player_id,
                        time_ms=time_ms, old_time_ms=old_time,
                    )
                except Exception as e:
                    reraise_if_session_broken(e)
                    debug_print(f"PB post filter failed: {e}")

        # Per-group manual policy (suggestion #45): suppress this group's
        # notification for a manual submission it doesn't trust (non-drop
        # types have no leaderboard). block/authorized_only drop it; confirm
        # HOLDS it for review (manual_notification_split, manual_hold_review).
        manual_suppressed = set()
        manual_held = set()
        if pb_data.get("intake_source") == "manual" and not side_world:
            try:
                from .manual_policy import manual_notification_split
                manual_suppressed, manual_held = manual_notification_split(
                    session, player, group_ids,
                    trusted_group_ids=trusted_group_ids(pb_data),
                )
            except Exception as e:
                print(f"[ManualPolicy] pb suppression check failed: {e}")

        for group in player_groups:
            await asyncio.sleep(0)
            group_id = group.group_id
            if group_id in manual_suppressed:
                continue
            pb_notify_config = pb_notify_configs.get(group_id)
            group_points_result = {
                "receiver_points_awarded": 0,
                "receiver_current_points": 0,
                "total_points_awarded": 0,
                "awarded_members": [],
            }
            if side_world or group_id in manual_held:
                # A held manual entry earns no group points, like a held drop.
                # TODO: award group points for seasonal PBs once award_points_in_leagues
                # config key is supported. Check group config for "award_points_in_leagues"
                # before calling check_and_award_points with the seasonal entry_id.
                pass
            else:
                async def perform_point_check():
                    nonlocal group_points_result
                    from .common import check_group_point_system_active
                    if check_group_point_system_active(group_id, session):
                        from .point_awards import check_and_award_points
                        group_points_result = await check_and_award_points(
                            "pb",
                            group_id,
                            player_id,
                            1,
                            entry_id=getattr(pb_entry, "id", None),
                            submission_timestamp=pb_data.get("timestamp"),
                            external_session=session,
                        )
                    else:
                        pass
                try:
                    await perform_point_check()
                except Exception as e:
                    print(f"Couldn't perform check against group point awards... e: {e}")
                    pass
            notify_reason = "config" if is_truthy_config(pb_notify_configs.get(group_id)) else None
            if notify_reason == "config" and group_id in pb_withheld:
                debug_print(f"PB not posted for group {group_id}: {pb_withheld[group_id]}")
                notify_reason = None
            if notify_reason is None:
                # Always-announce list (bug #282): a listed NPC posts its new
                # PBs even with notify_pbs off or the group's PB filters
                # holding it back. Fail-closed, like the drop path.
                try:
                    from db.notification_always_list import always_announce_reason
                    always_hit = always_announce_reason(session, group_id, npc_name=npc_name)
                except Exception as e:
                    always_hit = None
                    print(f"[AlwaysList] PB lookup failed for group {group_id}: {e}")
                if always_hit:
                    notify_reason = "always_list"
                    debug_print(f"Group {group_id}: {always_hit}")
            if notify_reason is None and int(group_points_result.get("total_points_awarded", 0)) > 0:
                # notify_pbs is off (or the group's PB filters held it back) but points landed: the notify_points_awarded
                # toggle (opt-in, default OFF) announces the PB so points are never
                # awarded silently.
                from .common import points_notify_enabled
                if points_notify_enabled(session, group_id):
                    notify_reason = "points"
            if notify_reason is not None:
                if (await screenshot_required(session, group_id)):
                    # Treat video submissions as satisfying screenshot requirement
                    if not pb_entry.image_url and not video_key:
                        notice = screenshot_gate_notice(session, player_id, group.group_name, "personal best")
                        ## Continue past this group in the loop
                        continue
                notification_data = {
                    "player_name": player_name,
                    "player_id": player_id,
                    "pb_id": pb_entry.id,
                    "guid": unique_id,
                    "npc_id": npc_id,
                    "boss_name": boss_name,
                    "time_ms": time_ms,
                    "precise_timing": time_precise,
                    "old_time_ms": old_time,
                    "team_size": team_size,
                    "kill_time_ms": current_ms,
                    "kill_count": kill_count,
                    "image_url": pb_entry.image_url,
                    "video_key": video_key,
                    "group_points_awarded": int(group_points_result.get("receiver_points_awarded", 0)),
                    "group_points_receiver_total": int(group_points_result.get("receiver_current_points", 0)),
                    "group_points_member_count": len(group_points_result.get("awarded_members", []) or []),
                    "group_points_members_awarded": group_points_result.get("awarded_members", []) or [],
                    "notify_reason": notify_reason,
                    "speed_tier": pb_speed_tier,
                    "world_type": world_type,
                    "plugin_version": plugin_version,
                }
                await create_notification(
                    "pb",
                    player_id,
                    notification_data,
                    group_id,
                    existing_session=session if use_external_session else None,
                    held=group_id in manual_held,
                )

        # Personal submission DM (supporter perk): queued once per PB,
        # OUTSIDE the group loop — group notify/screenshot criteria must not
        # gate or duplicate a personal DM (same fix as drops, c258115).
        # Entitlement + opt-in are re-checked at send time.
        try:
            if player and player.user and is_user_dm_enabled(session, player.user_id, "dm_pbs"):
                await create_notification(
                    "dm_pb",
                    player_id,
                    {
                        "player_name": player_name,
                        "player_id": player_id,
                        "pb_id": pb_entry.id,
                        "guid": unique_id,
                        "boss_name": boss_name,
                        "time_ms": time_ms,
                        "kill_time_ms": current_ms,
                        "old_time_ms": old_time,
                        "team_size": team_size,
                        "image_url": pb_entry.image_url,
                        "video_key": video_key,
                        "world_type": world_type,
                        "plugin_version": plugin_version,
                    },
                    existing_session=session if use_external_session else None,
                )
        except Exception as e:
            print(f"Couldn't queue personal PB DM notification: {e}")
    debug_print(f"=== PB PROCESSOR END ===")
    return SubmissionResponse(success=True,
                            message="PB entry created/modified successfully.",
                            notice=notice)


