"""Pet submissions processor."""

from datetime import datetime, timedelta

from sqlalchemy.exc import IntegrityError

from utils.display_kc import display_kc_fields

from .common import (
    is_side_world,
    get_world_model,
    SubmissionResponse,
    apply_account_type,
    ensure_player_by_name_then_auth,
    ensure_item_by_name,
    ensure_npc_id_for_player,
    get_player_groups_with_global,
    is_user_dm_enabled,
    create_notification,
    screenshot_gate_notice,
    screenshot_required,
    select_session_and_flag,
    ensure_can_create,
    debug_print,
    award_points_to_player,
    get_config_prefix,
    envelope_from_plugin,
    trusted_event_ids,
    trusted_group_ids,
    event_ts,
    SEASONAL_WORLD_TYPE,
    SeasonalPlayerPet,
)


def pet_from_candidates(pet_name, candidates):
    """The pet's name, taken from the plugin's candidates when it sent none.

    A plugin without the manifest (Use API off, the default) can't tell a
    pet's "Untradeable drop" line from a clue scroll's in the same tick, so
    from 6.1.24 it sends every item line it saw as ``pet_candidates``
    ("A|B") with ``pet_name`` "Unknown Pet". The first one that is a pet wins.
    """
    from utils.osrs_pets import canonical_pet_name

    if canonical_pet_name(pet_name) or not candidates:
        return pet_name
    for candidate in str(candidates).split("|"):
        known = canonical_pet_name(candidate.strip())
        if known:
            return known
    return pet_name


#: How long after a "New item added to your collection log" row the pet
#: submission for the same item may still arrive (the plugin waits a few
#: ticks for the clan broadcast before it sends the pet).
_NEW_SLOT_LOOKBACK = timedelta(minutes=2)


#: How long to wait, once, for the collection log row when a pet arrives
#: with a name that is not a pet and no recent row names one yet. The two
#: submissions race through separate queue workers.
_CLOG_RACE_WAIT_SECONDS = 3


def pick_recent_pet(item_names) -> str | None:
    """The first name in ``item_names`` (newest first) that is a known pet,
    in its canonical spelling, or None."""
    from utils.osrs_pets import canonical_pet_name

    for name in item_names or ():
        known = canonical_pet_name((name or "").strip())
        if known:
            return known
    return None


def _recent_clog_item_names(session, player_id, world_type) -> list:
    """Item names of the player's collection log rows from the last
    :data:`_NEW_SLOT_LOOKBACK`, newest first. Never raises."""
    try:
        from db.models import CollectionLogEntry, ItemList

        clog_model = get_world_model(world_type, "collection_log", CollectionLogEntry)
        rows = (
            session.query(ItemList.item_name)
            .join(clog_model, clog_model.item_id == ItemList.item_id)
            .filter(
                clog_model.player_id == player_id,
                clog_model.date_added >= datetime.now() - _NEW_SLOT_LOOKBACK,
            )
            .order_by(clog_model.date_added.desc())
            .limit(10)
            .all()
        )
        return [r[0] for r in rows]
    except Exception as e:
        debug_print(f"recent collection log lookup for pet failed: {e}")
        return []


async def resolve_misnamed_pet(session, pet_name, player_id, world_type, wait=True):
    """Correct a plugin pet whose name is not a pet.

    Without the manifest (Use API off) the plugin treats every "New item added
    to your collection log" line as a possible pet and keeps the name until the
    next pet roll, so a pet could arrive named after an earlier collection log
    item ("Jar of sand" for a Kalphite Princess). The game also logs the pet
    itself, so the newest pet in the player's recent collection log rows is the
    real one. Returns ``pet_name`` unchanged when it is already a pet or no
    recent row names one."""
    import asyncio

    from utils.osrs_pets import canonical_pet_name

    if canonical_pet_name(pet_name) or player_id is None:
        return pet_name
    found = pick_recent_pet(_recent_clog_item_names(session, player_id, world_type))
    if found is None and wait:
        await asyncio.sleep(_CLOG_RACE_WAIT_SECONDS)
        try:
            session.expire_all()
        except Exception:
            pass
        found = pick_recent_pet(_recent_clog_item_names(session, player_id, world_type))
    if found:
        debug_print(f"Pet named {pet_name!r} is not a pet; using {found!r} from the collection log")
        return found
    return pet_name


def _new_to_collection_log(session, pet_data, player_id, pet_item_id, world_type) -> bool:
    """Whether the game said "New item added to your collection log" for this
    pet (bug #244): the plugin's own field (6.1.25+), else the marker the
    collection log processor left, else that processor's fresh row."""
    from utils.pet_notifications import flag_is_true, new_clog_slot_seen

    if flag_is_true(pet_data.get("collection_log_new")):
        return True
    if not pet_item_id or player_id is None:
        return False
    if new_clog_slot_seen(player_id, pet_item_id):
        return True
    try:
        from db.models import CollectionLogEntry

        clog_model = get_world_model(world_type, "collection_log", CollectionLogEntry)
        row = (
            session.query(clog_model.player_id)
            .filter(
                clog_model.player_id == player_id,
                clog_model.item_id == pet_item_id,
                clog_model.date_added >= datetime.now() - _NEW_SLOT_LOOKBACK,
            )
            .first()
        )
        return row is not None
    except Exception as e:
        debug_print(f"collection log lookup for pet failed: {e}")
        return False


async def pet_processor(pet_data, external_session=None, world_type="main"):
    debug_print(f"=== PET PROCESSOR START (world_type={world_type}) ===")
    debug_print(f"Raw pet data: {pet_data}")
    debug_print(f"External session provided: {external_session is not None}")

    config_prefix = get_config_prefix(world_type)
    # Seasonal or hardcore: mirror tables, main-only features skipped.
    side_world = is_side_world(world_type)
    session, use_external_session = select_session_and_flag(external_session)
    debug_print(f"Using external session: {use_external_session}")

    player_name = pet_data.get("player_name", pet_data.get("player", None))
    if not player_name:
        debug_print("No player name found, aborting")
        return
    account_hash = pet_data.get("acc_hash", pet_data.get("account_hash", None))
    if not account_hash:
        debug_print("No account hash found, aborting")
        return
    pet_name = pet_data.get("pet_name", None)
    if not pet_name:
        debug_print("No pet name found, aborting")
        return
    pet_name = pet_from_candidates(pet_name, pet_data.get("pet_candidates"))

    auth_key = pet_data.get("auth_key", "")
    attachment_url = pet_data.get("attachment_url", None)
    attachment_type = pet_data.get("attachment_type", None)
    downloaded = pet_data.get("downloaded", False)
    image_url = pet_data.get("image_url", None)
    used_api = pet_data.get("used_api", False)
    source = pet_data.get("source", None)
    killcount = pet_data.get("killcount", None)
    milestone = pet_data.get("milestone", None)
    duplicate = pet_data.get("duplicate", False)
    replayed = False
    previously_owned = pet_data.get("previously_owned", None)
    game_message = pet_data.get("game_message", None)
    unique_id = pet_data.get("guid", None)
    video_key = pet_data.get("video_key")
    plugin_version = pet_data.get("p_v", None)
    notice = ""
    dedup_type = f"{world_type}_pet" if side_world else "pet"
    if not await ensure_can_create(session, unique_id, dedup_type):
        print(
            f"Pet entry with Unique ID {unique_id} already exists in the database, aborting"
        )
        return
    debug_print(
        f"Extracted pet data - Player: {player_name}, Pet: {pet_name}, Source: {source}"
    )
    debug_print(f"Account hash: {account_hash[:8]}... (truncated), Duplicate: {duplicate}")
    debug_print(f"Attachment URL: {attachment_url}, Type: {attachment_type}, Downloaded: {downloaded}")

    player, authed, user_exists = await ensure_player_by_name_then_auth(
        session, player_name, account_hash, auth_key, world_type=world_type
    )
    if not player:
        debug_print("Player not found in the database, aborting")
        return
    player_id = player.player_id
    if not user_exists or not authed:
        debug_print("User failed auth check")
        return
    apply_account_type(player, pet_data.get("account_type"), world_type)

    if pet_data.get("intake_source") != "manual":
        pet_name = await resolve_misnamed_pet(session, pet_name, player_id, world_type)

    pet_item = await ensure_item_by_name(session, pet_name)
    if not pet_item:
        debug_print(f"Pet item {pet_name} not found in database")
        pet_item_id = None
    else:
        pet_item_id = pet_item.item_id
        debug_print(f"Pet item validated - ID: {pet_item_id}, Name: {pet_name}")
    if pet_item_id is None and pet_data.get("intake_source") == "manual":
        # Nothing can be recorded without the item (no player_pets row, no
        # duplicate check), so a typed name we can't place is refused rather
        # than announced and reported as a success (ticket 505). Plugin pets
        # carry the game's own name and still go through.
        return SubmissionResponse(
            success=False,
            message=f"We don't know a pet called \"{pet_name}\". Use its in-game name, "
                    "like Smol heredit or Pet chaos elemental.",
            notice="",
        )

    npc_id = None
    npc_name = source
    if source:
        npc_id, npc_name = await ensure_npc_id_for_player(
            session, source, player_id, player_name, use_external_session
        )
        debug_print(f"NPC resolved - ID: {npc_id}, Name: {npc_name}")
    else:
        # Skilling pets carry no NPC/boss source and the plugin doesn't send one.
        # Attribute the skill as the source for display, but do NOT run it through
        # NPC resolution — a skill is not an npc_list entry (would mint a bogus row
        # and queue a "new_npc" notification).
        from utils.osrs_pets import skilling_pet_source

        skill_source = skilling_pet_source(pet_name)
        if skill_source:
            source = skill_source
            npc_name = skill_source
            debug_print(f"Skilling pet source attributed: {source}")

    from db import PlayerPet

    pet_model = get_world_model(world_type, "pet", PlayerPet)
    existing_pet = None
    new_pet = None
    if pet_item_id:
        existing_pet = (
            session.query(pet_model)
            .filter(pet_model.player_id == player_id, pet_model.item_id == pet_item_id)
            .first()
        )

    is_new_pet = existing_pet is None
    dl_path = ""
    if is_new_pet and pet_item_id:
        debug_print(f"Creating new pet entry for {player_name}: {pet_name}")
        try:
            new_pet = pet_model(player_id=player_id, item_id=pet_item_id, pet_name=pet_name, unique_id=unique_id, date_added=datetime.now())
            # SAVEPOINT, not a bare add: a unique-violation on unique_id must
            # discard only this row, not whatever else the caller has staged
            # on a shared session. Same shape as services/badges.py.
            with session.begin_nested():
                session.add(new_pet)
                session.flush()
            session.commit()
            debug_print(f"Pet entry created successfully")
        except IntegrityError:
            # web84a's UNIQUE index caught a replay of this exact submission —
            # the row already exists, so this is a no-op SUCCESS, not an error.
            # Treated as "not new" so it doesn't notify a second time.
            debug_print(f"Pet entry for unique_id {unique_id} already exists — replay, ignoring")
            is_new_pet = False
            new_pet = None
            replayed = True
        except Exception as e:
            debug_print(f"Error creating pet entry: {e}")
            if not use_external_session:
                session.rollback()
            return
    elif existing_pet:
        debug_print(f"Pet {pet_name} already exists for player {player_name}")

    # Every pet roll's screenshot is kept, duplicates included: a duplicate
    # still credits event tasks (see the event hook below) and still posts,
    # so it needs its proof as much as a first copy does. A replay of a
    # submission already stored keeps the first copy's image instead.
    if attachment_url and not downloaded and not replayed:
        try:
            from .common import get_extension_from_content_type, download_player_image

            file_extension = get_extension_from_content_type(attachment_type)
            file_name = f"pet_{player_id}_{pet_name.replace(' ', '_')}_{int(datetime.now().timestamp())}"
            dl_path, external_url = await download_player_image(
                submission_type="pet",
                file_name=file_name,
                player=player,
                attachment_url=attachment_url,
                file_extension=file_extension,
                entry_id=getattr(new_pet or existing_pet, "id", None) or 0,
                entry_name=pet_name,
            )
            if external_url:
                dl_path = external_url
        except Exception as e:
            from .common import app_logger

            app_logger.log(
                log_type="error",
                data=f"Couldn't download pet image: {e}",
                app_name="core",
                description="pet_processor",
            )
    elif downloaded:
        dl_path = image_url
    if is_new_pet and not side_world:
        # Site-wide ticker (rt:feed): pets are rare enough to always announce.
        try:
            from services.realtime import publish_feed_pet

            publish_feed_pet(
                player_id=player_id,
                player_name=player.player_name or player_name,
                pet_name=pet_name,
                item_id=pet_item_id,
                npc_name=npc_name,
            )
        except Exception as e:
            debug_print(f"Ticker pet publish failed: {e}")

    if not side_world:
        # Event engine hook: fire-and-forget LPUSH — DUPLICATES INCLUDED.
        # `is_new_pet` answers "has DropTracker seen this pet for this player
        # before", NOT "did a pet drop just happen", and only the latter can
        # decide event credit. An item_collection task listing a pet in
        # `config.pet_items` genuinely needs the duplicate: a "5 of these 4
        # items" tile is unsatisfiable without one, and a pet-flagged name is
        # refused from drop/clog envelopes, so this is its ONLY credit path.
        # The flag rides along instead and the MATCHER decides per task type
        # (pet_collection / loot_sweep reject duplicates — match_task).
        # Never fails the submission.
        try:
            from services.event_engine import queue_submission
            queue_submission(
                "pet", player_id, unique_id,
                {
                    "pet_name": pet_name,
                    "item_id": pet_item_id,
                    "item_name": pet_name,
                    "npc_name": npc_name,
                    "killcount": killcount,
                    # None on a duplicate — no player_pets row is written for
                    # one. submission_guid is what dedupes the ledger anyway.
                    "source_id": getattr(new_pet, "id", None),
                    # DB-derived bool. Deliberately not the payload's
                    # `duplicate`, which arrives from the webhook as the STRING
                    # "true"/"false" (both truthy).
                    "is_new_pet": is_new_pet,
                    # Proof for the completion this credits (event_engine
                    # reads data.image_url) — duplicates included.
                    "image_url": dl_path or None,
                },
                world_type=world_type, player_name=player_name,
                # used_api means "came from the plugin" to the events engine
                # (API and Discord-webhook intake both count; mirrors drop.py).
                ts=event_ts(pet_data),
                used_api=envelope_from_plugin(pet_data),
                trusted_event_ids=trusted_event_ids(pet_data),
            )
        except Exception:
            pass

    # Every pet drop is a notification candidate; whether a DUPLICATE is
    # announced is each group's call (notify_pet_duplicates, below).
    if replayed:
        return SubmissionResponse(success=True, message="Pet already processed.", notice="")
    from utils.pet_notifications import flag_is_true, group_announces_duplicate, is_duplicate
    # Only a roll the game or DropTracker calls a duplicate needs the check.
    new_to_log = (flag_is_true(duplicate) or not is_new_pet) and _new_to_collection_log(
        session, pet_data, player_id, pet_item_id, world_type
    )
    pet_is_duplicate = is_duplicate(is_new_pet, pet_data.get("duplicate"), new_to_log)
    if new_to_log and flag_is_true(duplicate):
        # Bug #244: a follower out plus a full inventory sends a NEW pet to
        # Probita, and the game prints the duplicate line for it. The plugin
        # read that line as a duplicate; the pet's new collection log slot
        # says otherwise, so the announcement reads as a new pet.
        debug_print(f"Pet {pet_name}: duplicate line but a new collection log slot, announcing as new")
        duplicate = False
        previously_owned = False
        game_message = "has a funny feeling like they're being followed"
    debug_print(f"Creating notifications for pet submission")
    player_groups = get_player_groups_with_global(session, player)
    # Per-group manual policy (suggestion #45): suppress this group's
    # notification for a manual submission it doesn't trust. NB pet_data
    # ["source"] is the pet's NPC — the intake marker is "intake_source".
    manual_suppressed = set()
    manual_held = set()
    if pet_data.get("intake_source") == "manual" and not side_world:
        try:
            from .manual_policy import manual_notification_split
            manual_suppressed, manual_held = manual_notification_split(
                session, player, [g.group_id for g in player_groups],
                trusted_group_ids=trusted_group_ids(pet_data),
            )
        except Exception as e:
            print(f"[ManualPolicy] pet suppression check failed: {e}")
    for group in player_groups:
        debug_print(f"Checking group: {group.group_name}")
        group_id = group.group_id
        if group_id in manual_suppressed:
            continue
        from utils import group_config as gc
        pet_notify_val = gc.get_effective(session, group_id, f"{config_prefix}notify_pets")
        group_points_result = {
            "receiver_points_awarded": 0,
            "receiver_current_points": 0,
            "total_points_awarded": 0,
            "awarded_members": [],
        }
        if side_world or group_id in manual_held:
            # A held manual entry earns no group points, like a held drop.
            # TODO: award group points for seasonal pets once award_points_in_leagues
            # config key is supported.
            pass
        else:
            async def perform_point_check():
                nonlocal group_points_result
                from .common import check_group_point_system_active
                if check_group_point_system_active(group_id, session):
                    from .point_awards import check_and_award_points
                    pet_entry_id = None
                    if new_pet is not None:
                        pet_entry_id = getattr(new_pet, "id", None)
                    elif existing_pet is not None:
                        pet_entry_id = getattr(existing_pet, "id", None)

                    # A member earns a pet's new-pet points once per
                    # group; later copies pay only if the group's
                    # duplicate setting covers this pet (pet_points.py).
                    from .pet_points import (
                        DUPLICATE_ENTRY_TYPE, DUPLICATE_REASON, plan_live_pet,
                    )
                    plan = plan_live_pet(session, group_id, player_id, pet_name, pet_item_id)
                    if not plan.award:
                        debug_print(f"Group {group_id}: duplicate {pet_name} pays no points")
                        return
                    dupe_kwargs = {}
                    if plan.duplicate:
                        dupe_kwargs = {
                            "ledger_reason": DUPLICATE_REASON,
                            "entry_type": DUPLICATE_ENTRY_TYPE,
                            "fixed_award": plan.duplicate_award,
                        }
                    group_points_result = await check_and_award_points(
                        "pet",
                        group_id,
                        player_id,
                        1,
                        item_id=pet_item_id,
                        npc_id=npc_id,
                        entry_id=pet_entry_id,
                        submission_timestamp=pet_data.get("timestamp"),
                        external_session=session,
                        **dupe_kwargs,
                    )
                else:
                    pass
            try:
                await perform_point_check()
            except Exception as e:
                print(f"Couldn't perform check against group point awards... e: {e}")
                pass
        debug_print(f"Pet notify config for group {group_id}: {pet_notify_val}")
        if await screenshot_required(session, group_id):
            # Treat video submissions as satisfying screenshot requirement
            if not dl_path and not video_key:
                notice = screenshot_gate_notice(session, player_id, group.group_name, "pet")
                continue
        notify_reason = "config" if gc.is_truthy(pet_notify_val) else None
        if (notify_reason is not None and pet_is_duplicate
                and not group_announces_duplicate(session, group_id, pet_name, config_prefix)):
            debug_print(f"Group {group_id}: duplicate {pet_name} not announced")
            notify_reason = None
        if notify_reason is None and int(group_points_result.get("total_points_awarded", 0)) > 0:
            # notify_pets is off but points landed: the notify_points_awarded
            # toggle (opt-in, default OFF) announces the pet so points are never
            # awarded silently.
            from .common import points_notify_enabled
            if points_notify_enabled(session, group_id):
                notify_reason = "points"
        if notify_reason is not None:
            debug_print(f"Group {group_id} pet notification firing (reason: {notify_reason})")
            awarded_members = group_points_result.get("awarded_members", []) or []
            notification_data = {
                "group_id": group_id,
                "player_name": player_name,
                "player_id": player_id,
                "guid": unique_id,
                "pet_name": pet_name,
                "source": source,
                "npc_name": npc_name,
                "killcount": killcount,
                **display_kc_fields(pet_data),
                "milestone": milestone,
                "duplicate": duplicate,
                "previously_owned": previously_owned,
                "game_message": game_message,
                "image_url": dl_path,
                "video_key": video_key,
                "item_id": pet_item_id,
                "npc_id": npc_id,
                "is_new_pet": is_new_pet,
                "is_duplicate": pet_is_duplicate,
                "group_points_awarded": int(group_points_result.get("receiver_points_awarded", 0)),
                "group_points_receiver_total": int(group_points_result.get("receiver_current_points", 0)),
                "group_points_member_count": len(awarded_members),
                "group_points_members_awarded": awarded_members,
                "notify_reason": notify_reason,
                "world_type": world_type,
                "plugin_version": plugin_version,
            }
            await create_notification(
                "pet",
                player_id,
                notification_data,
                group_id,
                existing_session=session if use_external_session else None,
                held=group_id in manual_held,
            )
            debug_print(f"Created pet notification for group {group_id}")

    # Personal submission DM (supporter perk): queued once per pet,
    # OUTSIDE the group loop — group notify/screenshot criteria must not
    # gate or duplicate a personal DM (same fix as drops, c258115).
    # Entitlement + opt-in are re-checked at send time.
    try:
        if player and player.user and is_user_dm_enabled(session, player.user_id, "dm_pets"):
            await create_notification(
                "dm_pet",
                player_id,
                {
                    "player_name": player_name,
                    "player_id": player_id,
                    "guid": unique_id,
                    "pet_name": pet_name,
                    "source": source,
                    "npc_name": npc_name,
                    "killcount": killcount,
                    **display_kc_fields(pet_data),
                    "milestone": milestone,
                    "duplicate": duplicate,
                    "image_url": dl_path,
                    "video_key": video_key,
                    "world_type": world_type,
                    "plugin_version": plugin_version,
                },
                existing_session=session if use_external_session else None,
            )
    except Exception as e:
        print(f"Couldn't queue personal pet DM notification: {e}")

    debug_print(f"=== PET PROCESSOR END ===")
    return SubmissionResponse(success=True,
                            message="Pet processed successfully.",
                            notice=notice if notice else "")
    # return existing_pet if existing_pet else (new_pet if is_new_pet and pet_item_id else None)


