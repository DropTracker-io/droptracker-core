"""Combat Achievements submissions processor."""

from datetime import datetime

from sqlalchemy.exc import IntegrityError

from .common import (
    is_side_world,
    get_world_model,
    SubmissionResponse,
    apply_account_type,
    ensure_player_by_name_then_auth,
    ensure_can_create,
    is_user_dm_enabled,
    screenshot_gate_notice,
    screenshot_required,
    select_session_and_flag,
    create_notification,
    get_player_groups_with_global,
    award_points_to_player,
    debug_print,
    get_config_prefix,
    envelope_from_plugin,
    trusted_event_ids,
    trusted_group_ids,
    event_ts,
    received_at,
    reraise_if_session_broken,
    SEASONAL_WORLD_TYPE,
    SeasonalCombatAchievementEntry,
    redis_client,
)
from utils.ca_tasks import note_unverified, resolve_task_name


def _record_game_total(session, player_id, points_total, ca_data):
    """Keep the player's stored combat achievement points current from the
    game's own total.

    Every plugin completion carries varbit 14815 — the total *after* the task
    just completed, read at tick end — so this is the freshest reading there
    is, and it arrives far more often than an account sync. Plugin traffic
    only: manual submissions send 0 because they have no varbit to read. (The
    caller also skips League worlds, whose totals belong to another account.)

    Dated by when the server accepted the submission, with no lag cap, so a
    replayed old submission sorts as old and cannot lower a newer total.

    Must not be followed by an await before the caller's commit: the row lock
    it takes lasts until that commit (see db/ca_points.py).
    """
    from db.ca_points import SOURCE_GAME, record_ca_points, valid_points

    points = valid_points(points_total)
    if not points or not envelope_from_plugin(ca_data):
        return
    try:
        record_ca_points(
            session, player_id, points, SOURCE_GAME,
            received_at(ca_data, max_lag=None),
        )
    except Exception as exc:
        # A fault here must not cost the completion itself — unless the
        # session is broken, in which case the row was never going to commit
        # and the consumer's retry is the only thing that can save it.
        reraise_if_session_broken(exc)
        debug_print(f"Couldn't record the CA points total for player {player_id}: {exc}")


async def ca_processor(ca_data, external_session=None, world_type="main"):
    debug_print(f"=== CA PROCESSOR START (world_type={world_type}) ===")
    debug_print(f"Raw CA data: {ca_data}")
    debug_print(f"External session provided: {external_session is not None}")

    config_prefix = get_config_prefix(world_type)
    # Seasonal or hardcore: mirror tables, main-only features skipped.
    side_world = is_side_world(world_type)
    has_xf_entry = False
    session, use_external_session = select_session_and_flag(external_session)
    debug_print(f"Using external session: {use_external_session}")
    player_name = ca_data["player_name"]
    account_hash = ca_data["acc_hash"]
    points_awarded = ca_data["points"]
    points_total = ca_data["total_points"]
    completed_tier = ca_data.get("completed", None)
    raw_task_name = ca_data.get("task", None)
    tier = ca_data["tier"]
    auth_key = ca_data.get("auth_key", "")
    attachment_url = ca_data.get("attachment_url", None)
    attachment_type = ca_data.get("attachment_type", None)
    downloaded = ca_data.get("downloaded", False)
    image_url = ca_data.get("image_url", None)
    used_api = ca_data.get("used_api", False)
    unique_id = ca_data.get("guid", None)
    video_key = ca_data.get("video_key")
    video_url = ca_data.get("video_url")
    plugin_version = ca_data.get("p_v", None)
    notice = ""

    debug_print(
        f"Extracted CA data - Player: {player_name}, Task: {raw_task_name}, Tier: {tier}"
    )
    debug_print(
        f"Points awarded: {points_awarded}, Total points: {points_total}, Completed tier: {completed_tier}"
    )
    debug_print(
        f"Account hash: {account_hash[:8]}... (truncated), Used API: {used_api}"
    )

    player, authed, user_exists = await ensure_player_by_name_then_auth(
        session, player_name, account_hash, auth_key, world_type=world_type
    )
    if not player:
        debug_print("Player still not found in the database, aborting")
        return
    player_id = player.player_id
    if not user_exists or not authed:
        debug_print("User failed auth check")
        return
    apply_account_type(player, ca_data.get("account_type"), world_type)

    dedup_type = f"{world_type}_ca" if side_world else "ca"
    if not await ensure_can_create(session, unique_id, dedup_type):
        debug_print(
            f"Combat Achievement entry with Unique ID {unique_id} already exists in the database, aborting"
        )
        return
    # The task name is this submission's identity — the "already completed?"
    # lookup just below matches on it — so it is folded to a canonical form
    # first. Jagex wraps the name in client markup (``@ach_comp@`` since
    # 2026-08-26), and an unstripped token makes every completion look new: a
    # duplicate row, a duplicate notification, a broken wiki link in the embed.
    # Resolution never rejects; see utils/ca_tasks.py.
    #
    # Deliberately AFTER the auth and duplicate checks. /webhook enqueues in
    # queue mode without authenticating, so everything above this line is the
    # only thing standing between an anonymous poster and the catalog lookup
    # and the unverified-name counter.
    resolved = await resolve_task_name(
        raw_task_name, session=session, cache=getattr(redis_client, "client", None)
    )
    task_name = resolved.name
    if not task_name:
        # Nothing but markup or whitespace was submitted. There is no task here
        # to record, and storing the raw string would put the markup back.
        debug_print(f"CA submission has no usable task name ({raw_task_name!r}), aborting")
        return
    if resolved.cleaned:
        debug_print(f"Cleaned CA task name: {raw_task_name!r} -> {task_name!r}")
    if not resolved.verified:
        # Recorded, not rejected: the registry lags every game update, so an
        # unknown name is far more often new content than it is junk.
        note_unverified(getattr(redis_client, "client", None), task_name)
        debug_print(f"CA task in neither the catalog nor the wiki: {task_name!r}")

    from db import CombatAchievementEntry

    ca_model = get_world_model(world_type, "combat_achievement", CombatAchievementEntry)
    ca_entry = (
        session.query(ca_model)
        .filter(
            ca_model.player_id == player_id,
            ca_model.task_name == task_name,
        )
        .first()
    )
    is_new_ca = False

    if not ca_entry:
        debug_print(
            "CA entry not found in the database, creating new entry - Task tier: "
            + str(tier)
        )
        dl_path = ""
        ca_entry = ca_model(
            player_id=player_id,
            task_name=task_name,
            date_added=datetime.now(),
            image_url=dl_path,
            video_url=video_url,
            used_api=used_api,
            unique_id=unique_id,
        )
        # SAVEPOINT: web84a made unique_id UNIQUE here, so a replay of this
        # submission raises instead of inserting a second row. That is a no-op
        # SUCCESS — the task is already recorded — and it must discard only
        # this row, not anything else staged on a caller-owned session. The
        # flush also assigns ca_entry.id up front, which the image download
        # below reads (it previously relied on an autoflush further down).
        try:
            with session.begin_nested():
                session.add(ca_entry)
                session.flush()
        except IntegrityError:
            debug_print(
                f"CA entry with Unique ID {unique_id} already exists — replay, ignoring"
            )
            return
        is_new_ca = True
    # A repeat: the player already had this achievement stored and completed it
    # again (task repeat is an in-game setting). It credits event tasks, so its
    # own screenshot is kept as that proof; the stored completion, points and
    # notifications stay with the first one. The stored row's own guid coming
    # back is a replay, not a repeat.
    is_repeat = (not is_new_ca and not side_world
                 and not (unique_id and ca_entry.unique_id == unique_id))
    proof_url = None
    if is_new_ca or is_repeat:
        if attachment_url and not downloaded:
            try:
                from .common import get_extension_from_content_type, download_player_image

                file_extension = get_extension_from_content_type(attachment_type)
                file_name = f"ca_{player_id}_{task_name.replace(' ', '_')}_{int(datetime.now().timestamp())}"
                player = session.query(type(player)).filter(type(player).player_id == player_id).first()
                if not player:
                    debug_print("Player not found in database, aborting")
                    return
                dl_path, external_url = await download_player_image(
                    submission_type="ca",
                    file_name=file_name,
                    player=player,
                    attachment_url=attachment_url,
                    file_extension=file_extension,
                    entry_id=ca_entry.id,
                    entry_name=task_name,
                )
                if external_url:
                    proof_url = external_url
            except Exception as e:
                from .common import app_logger

                app_logger.log(
                    log_type="error",
                    data=f"Couldn't download CA image: {e}",
                    app_name="core",
                    description="ca_processor",
                )
        elif downloaded:
            proof_url = image_url
    if is_new_ca:
        if proof_url or downloaded:
            ca_entry.image_url = proof_url
        if video_url:
            ca_entry.video_url = video_url
    if not side_world:
        # Immediately before the commit, with no await between: the points
        # row lock is held until the commit releases it.
        _record_game_total(session, player_id, points_total, ca_data)
    session.commit()
    debug_print("Committed the CA entry" if is_new_ca else "CA was already stored")

    # Event engine hook (Task 17): gated, fire-and-forget LPUSH. Repeat
    # completions INCLUDED: a player who had the achievement before the event
    # would otherwise be locked out of a task asking for it. The engine keeps
    # one achievement from being farmed on a list task (_ca_list_repeat).
    # Never fails the submission.
    if is_new_ca or is_repeat:
        try:
            from services.event_engine import queue_submission
            queue_submission(
                "ca", player_id, unique_id,
                {
                    "task_name": task_name,
                    "tier": tier,
                    "image_url": ca_entry.image_url if is_new_ca else proof_url,
                    # The stored row is the FIRST completion, so a repeat has
                    # none of its own (same as a duplicate pet).
                    "source_id": getattr(ca_entry, "id", None) if is_new_ca else None,
                    "is_new_ca": is_new_ca,
                },
                world_type=world_type, player_name=player_name,
                # used_api means "came from the plugin" to the events engine
                # (API and Discord-webhook intake both count; mirrors drop.py).
                ts=event_ts(ca_data),
                used_api=envelope_from_plugin(ca_data),
                trusted_event_ids=trusted_event_ids(ca_data),
            )
        except Exception:
            pass

    ca_tier = ""
    match str(tier).strip().lower():
        case "easy":
            points = 1
            ca_tier = "easy_ca"
        case "medium":
            points = 2
            ca_tier = "medium_ca"
        case "hard":
            points = 3
            ca_tier = "hard_ca"
        case "elite":
            points = 4
            ca_tier = "elite_ca"
        case "master":
            points = 5
            ca_tier = "master_ca"
        case "grandmaster":
            points = 6
            ca_tier = "grandmaster_ca"
        case _:
            points = 1
    if is_new_ca:
        debug_print("New CA entry, creating notification")
        # Suggestion #269: name the reward tier this task unlocked. The plugin
        # never sends "completed", so it is worked out from the game's own
        # total (after the task) less the task's points. A manual submission's
        # total is whatever the submitter typed, so it never unlocks a tier.
        if ca_data.get("intake_source") == "manual":
            completed_tier = None
        elif not completed_tier:
            try:
                from services.ca_tiers import get_tier_thresholds, unlocked_tier
                completed_tier = unlocked_tier(
                    points_total, points_awarded, await get_tier_thresholds()
                )
            except Exception as e:
                debug_print(f"CA tier unlock check failed: {e}")
                completed_tier = None
        player_groups = get_player_groups_with_global(session, player)
        # Per-group manual policy (suggestion #45): suppress this group's
        # notification for a manual submission it doesn't trust (non-drop
        # types have no leaderboard). block/authorized_only drop it; confirm
        # HOLDS it for review (manual_notification_split, manual_hold_review).
        manual_suppressed = set()
        manual_held = set()
        if ca_data.get("intake_source") == "manual" and not side_world:
            try:
                from .manual_policy import manual_notification_split
                manual_suppressed, manual_held = manual_notification_split(
                    session, player, [g.group_id for g in player_groups],
                    trusted_group_ids=trusted_group_ids(ca_data),
                )
            except Exception as e:
                print(f"[ManualPolicy] ca suppression check failed: {e}")
        for group in player_groups:
            debug_print("Checking group: " + str(group))
            group_id = group.group_id
            if group_id in manual_suppressed:
                continue
            group_points_result = {
                "receiver_points_awarded": 0,
                "receiver_current_points": 0,
                "total_points_awarded": 0,
                "awarded_members": [],
            }
            if side_world or group_id in manual_held:
                # A held manual entry earns no group points, like a held drop.
                # TODO: award group points for seasonal CAs once award_points_in_leagues
                # config key is supported.
                pass
            else:
                try:
                    from .common import check_group_point_system_active
                    if check_group_point_system_active(group_id, session):
                        from .point_awards import check_and_award_points
                        group_points_result = await check_and_award_points(
                            ca_tier,
                            group_id,
                            player_id,
                            1,
                            entry_id=getattr(ca_entry, "id", None),
                            submission_timestamp=ca_data.get("timestamp"),
                            external_session=session,
                        )
                except Exception as e:
                    print(f"Couldn't perform check against group point awards... e: {e}")
            from utils import group_config as gc
            ca_notify_val = gc.get_effective(session, group_id, f"{config_prefix}notify_cas")
            debug_print("CA notify config: " + str(ca_notify_val))
            tier_notify_ok = False
            if gc.is_truthy(ca_notify_val):
                min_tier_raw = gc.get_effective(session, group_id, f"{config_prefix}min_ca_tier_to_notify")
                # Wrap in a 1-tuple to preserve the existing min_tier[0] access pattern below
                min_tier = (min_tier_raw,) if min_tier_raw is not None else None
                tier_order = ["easy", "medium", "hard", "elite", "master", "grandmaster"]
                if min_tier != "disabled" or group_id == 2:
                    if (min_tier and min_tier[0].lower() in tier_order) or group_id == 2:
                        min_tier_value = min_tier[0].lower()
                        min_tier_index = tier_order.index(min_tier_value)
                        task_tier_index = tier_order.index(tier.lower()) if tier.lower() in tier_order else -1
                        if task_tier_index < min_tier_index:
                            debug_print(
                                f"Skipping {task_name} ({tier}) as it's below minimum tier {min_tier_value} for group {group_id}"
                            )
                        else:
                            debug_print("Tier meets minimum notification tier")
                            tier_notify_ok = True
            # Suggestion #269: "tier unlocks only" posts the task that reaches
            # a reward tier, and the minimum tier then applies to that tier.
            from utils.ca_notify import notify_mode as _ca_notify_mode, tier_unlock_wanted
            if _ca_notify_mode(gc.get_effective(session, group_id, "ca_notify_mode")) == "tier_unlocks":
                tier_notify_ok = gc.is_truthy(ca_notify_val) and tier_unlock_wanted(
                    completed_tier,
                    gc.get_effective(session, group_id, f"{config_prefix}min_ca_tier_to_notify"),
                )
                if not tier_notify_ok:
                    debug_print(f"Group {group_id} posts CA tier unlocks only; {task_name} is not one it wants")
            notify_reason = "config" if tier_notify_ok else None
            if notify_reason is None and int(group_points_result.get("total_points_awarded", 0)) > 0:
                # Notifications are off (or the tier is below the minimum) but
                # points landed: the notify_points_awarded toggle (opt-in, default OFF)
                # announces the completion so points are never awarded silently.
                from .common import points_notify_enabled
                if points_notify_enabled(session, group_id):
                    notify_reason = "points"
            if notify_reason is not None:
                if await screenshot_required(session, group_id):
                    # Treat video submissions as satisfying screenshot requirement
                    if not ca_entry.image_url and not video_key:
                        notice = screenshot_gate_notice(session, player_id, group.group_name, "combat achievement")
                        continue ## Skip this group inside the loop
                notification_data = {
                    "player_name": player_name,
                    "player_id": player_id,
                    "guid": unique_id,
                    "task_name": task_name,
                    "tier": tier,
                    "points_awarded": points_awarded,
                    "points_total": points_total,
                    "completed_tier": completed_tier,
                    "image_url": ca_entry.image_url,
                    "video_key": video_key,
                    "group_points_awarded": int(group_points_result.get("receiver_points_awarded", 0)),
                    "group_points_receiver_total": int(group_points_result.get("receiver_current_points", 0)),
                    "group_points_member_count": len(group_points_result.get("awarded_members", []) or []),
                    "group_points_members_awarded": group_points_result.get("awarded_members", []) or [],
                    "notify_reason": notify_reason,
                    "world_type": world_type,
                    "plugin_version": plugin_version,
                }
                await create_notification(
                    "ca",
                    player_id,
                    notification_data,
                    group_id,
                    existing_session=session if use_external_session else None,
                    held=group_id in manual_held,
                )
        # Personal submission DM (supporter perk): queued once per new CA,
        # OUTSIDE the group loop — group notify/tier/screenshot criteria must
        # not gate or duplicate a personal DM (same fix as drops, c258115).
        # Entitlement + opt-in are re-checked at send time.
        try:
            if player and player.user and is_user_dm_enabled(session, player.user_id, "dm_cas"):
                await create_notification(
                    "dm_ca",
                    player_id,
                    {
                        "player_name": player_name,
                        "player_id": player_id,
                        "guid": unique_id,
                        "task_name": task_name,
                        "tier": tier,
                        "points_awarded": points_awarded,
                        "points_total": points_total,
                        "completed_tier": completed_tier,
                        "image_url": ca_entry.image_url,
                        "video_key": video_key,
                        "world_type": world_type,
                        "plugin_version": plugin_version,
                    },
                    existing_session=session if use_external_session else None,
                )
        except Exception as e:
            print(f"Couldn't queue personal CA DM notification: {e}")
    debug_print(f"=== CA PROCESSOR END ===")
    return SubmissionResponse(success=True,
                              message="Combat Achievement proccessed successfully.",
                              notice=notice if notice else "")


