"""Player death submissions processor."""

import asyncio

from db import PlayerDeath
from db.death_filter import parse_flag
from db.models import Group
from utils import region_names
from utils import death_regions
from utils.death_regions import is_safe_region

from .common import (
    is_side_world,
    SubmissionResponse,
    attach_webhook_screenshot,
    ensure_player_by_name_then_auth,
    get_player_groups_with_global,
    is_user_dm_enabled,
    create_notification,
    screenshot_gate_notice,
    screenshot_required,
    select_session_and_flag,
    ensure_can_create,
    debug_print,
    get_config_prefix,
    SEASONAL_WORLD_TYPE,
)


def _safe_int(value):
    if value in (None, ""):
        return None
    try:
        return int(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def _safe_str(value, limit):
    """A trimmed display string, or ``None``.

    ``addFields`` on the plugin side writes the literal ``"N/A"`` for anything
    it had no value for, so that string means "absent", not a real name.
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text or text.upper() == "N/A":
        return None
    return text[:limit]


def expand_death_facts(death_data):
    """``is_safe_death`` and the value fields, computed here for a client that
    sent the raw facts (plugin 6.2+; utils/death_regions.classify_safe and
    utils/death_valuation port its DeathRegions and DeathValuation). Strings,
    as the older plugin sent them. A submission that already carries the
    verdict, or has none of the facts, is returned unchanged."""
    if not isinstance(death_data, dict) or "is_safe_death" in death_data:
        return death_data
    if "carried_inv" not in death_data and "carried_worn" not in death_data:
        return death_data
    from utils import death_valuation
    from utils.death_regions import classify_safe, keeps_items

    out = dict(death_data)
    region_id = death_data.get("region_id")
    pest_control = parse_flag(death_data.get("pest_control")) is True
    # An unknown location is treated as dangerous, as the plugin did.
    safe = region_id not in (None, "", "N/A") and classify_safe(
        region_id, death_data.get("account_type_id"), pest_control)
    out["is_safe_death"] = "true" if safe else "false"
    # A hardcore raid death costs the status, not the gear: price it as kept.
    keeps = keeps_items(region_id, pest_control)
    items = death_valuation.parse_items(death_data.get("carried_inv"), death_data.get("carried_worn"))
    keep = death_valuation.keep_count(death_data.get("account_type_id"),
                                      parse_flag(death_data.get("skulled")) is True,
                                      parse_flag(death_data.get("protect_item")) is True)
    lost, kept, stacks = death_valuation.value(items, keeps, keep)
    out["value_lost"], out["value_kept"], out["items_lost"] = str(lost), str(kept), str(stacks)
    return out


def death_rule_fields(death_data, region_id, is_safe_death):
    """What the group's death switches are decided on (db/death_filter.py):
    the sort of safe death, and whether it cost a hardcore account.
    ``costs_hardcore`` is ``None`` when the plugin did not say what the
    account is; the filter then reads it from the safe/dangerous verdict."""
    pest_control = parse_flag(death_data.get("pest_control")) is True
    npc_ids = [death_data.get("killer_npc_id"),
               *str(death_data.get("raid_npcs") or "").split(",")]
    kind = death_regions.safe_kind(
        region_id, pest_control, npc_ids, death_data.get("toa_raid_level"))
    if kind is None and is_safe_death:
        kind = death_regions.KIND_OTHER
    account_type = _safe_int(death_data.get("account_type_id"))
    return {
        "death_kind": kind,
        "costs_hardcore": None if account_type is None else
        death_regions.costs_hardcore(region_id, account_type, pest_control),
    }


async def death_processor(death_data, external_session=None, world_type="main"):
    """
    Process player death submissions.

    Expected death-specific keys (sent by the client/plugin):
      - source (killer NPC/player name; aliases: killer, npc_name)
      - region_id, region_name, region_type, location
      - killer_type ("npc" | "player" | "unknown"), is_pvp
      - is_safe_death (whether the location costs items; plugin 6.0+)
      - value_lost, value_kept, items_lost (plugin 6.0.4+)
      - killer_npc_id, raid_npcs, toa_raid_level (which raid mode it was)
      - timestamp (unix seconds)

    Everything above arrives as a STRING: the plugin builds embed fields with
    ``String.valueOf``, so ``is_safe_death`` is ``"true"``, not ``True``, and a
    field it had no value for is the literal ``"N/A"``. Parse, never trust the
    type — and keep "absent" distinct from "false", because the two mean very
    different things to the safe-death filter.

    Standard submission keys:
      - player_name, acc_hash, auth_key, guid
      - image_url / image_path (optional)
      - video_key / video_url (optional; supported for consistency)

    From plugin 6.2 the client sends the facts instead of its verdicts
    (``carried_inv`` / ``carried_worn``, ``account_type_id``, ``skulled``,
    ``protect_item``, ``pest_control``); :func:`expand_death_facts` turns
    them into the fields above before anything reads them.
    """
    death_data = expand_death_facts(death_data)
    debug_print(f"=== DEATH PROCESSOR START (world_type={world_type}) ===")
    debug_print(f"[DEATH] Raw death data: {death_data}")

    config_prefix = get_config_prefix(world_type)
    # Seasonal or hardcore: mirror tables, main-only features skipped.
    side_world = is_side_world(world_type)
    session, use_external_session = select_session_and_flag(external_session)

    player_name = death_data.get("player_name") or death_data.get("player")
    account_hash = death_data.get("acc_hash") or death_data.get("account_hash")
    auth_key = death_data.get("auth_key", "")
    unique_id = death_data.get("guid")

    image_url = death_data.get("image_url") or death_data.get("image_path") or ""
    video_key = death_data.get("video_key")
    video_url = death_data.get("video_url")
    plugin_version = death_data.get("p_v", None)

    source = death_data.get("source") or death_data.get("killer") or death_data.get("npc_name") or ""
    region_id = _safe_int(death_data.get("region_id"))
    location = death_data.get("location") or ""
    timestamp = death_data.get("timestamp")

    # Everything the plugin knows about the death beyond who and where. These
    # travelled in the payload long before anything read them; they are parsed
    # here so the row records them AND so they reach `notification_data` below,
    # which is the only thing the send-side filters can see.
    region_name = _safe_str(death_data.get("region_name"), 125) or _safe_str(location, 125)
    # The plugin names DT2 boss arenas after the boss ("Location: Duke
    # Sucellus"). Correct both fields here, once, so the row, every group's
    # post and the member's DM agree. region_id is untouched, so the region
    # blacklist still resolves it to the arena's own name.
    corrected_location = region_names.location_for(region_id)
    if corrected_location:
        location = corrected_location
        region_name = corrected_location
    elif not region_name:
        # The plugin only knows RuneLite's names; the server's list also covers
        # the Wilderness and newer content (utils/region_names.py).
        region_name = _safe_str(region_names.name_for(region_id), 125)
        if not _safe_str(location, 255):
            location = region_name or ""
    region_type = _safe_str(death_data.get("region_type"), 32)
    killer_type = _safe_str(death_data.get("killer_type"), 16)
    is_pvp = parse_flag(death_data.get("is_pvp"))
    # Sent by the plugin since the killer-attribution rework (6.0.3); only the
    # {killer_combat_level} message placeholder reads it. Not stored on the row.
    killer_combat_level = _safe_int(death_data.get("killer_combat_level"))

    # `is_safe_death` is the client's own verdict (6.0+); it is authoritative
    # because only the client can see account type and Pest Control state. When
    # it is missing the server classifies the region alone — see db.death_filter.
    is_safe_death = parse_flag(death_data.get("is_safe_death"))
    if is_safe_death is None and region_id is not None:
        is_safe_death = is_safe_region(region_id)

    # What the death actually cost (plugin 6.0.4+). Absent from older clients,
    # so `None` means "unknown", never "died with nothing".
    value_lost = _safe_int(death_data.get("value_lost"))
    value_kept = _safe_int(death_data.get("value_kept"))
    items_lost = _safe_int(death_data.get("items_lost"))

    debug_print(
        f"[DEATH] source={source} unique_id={unique_id} timestamp={timestamp} "
        f"safe={is_safe_death} value_lost={value_lost}"
    )

    rule_fields = death_rule_fields(death_data, region_id, is_safe_death)

    notice = ""

    if not player_name or not account_hash:
        return SubmissionResponse(success=False, message="Missing player_name or acc_hash.")
    dedup_type = f"{world_type}_death" if side_world else "death"
    if unique_id and not await ensure_can_create(session, unique_id, dedup_type):
        return SubmissionResponse(success=True, message="Death already processed (duplicate guid).")

    # Authenticate player
    player, authed, user_exists = await ensure_player_by_name_then_auth(
        session, player_name, account_hash, auth_key, world_type=world_type
    )
    if not player:
        return SubmissionResponse(success=False, message="Player not found or could not be created.")
    if not user_exists or not authed:
        return SubmissionResponse(success=False, message="Player authentication failed.")

    player_id = player.player_id
    death_entry = PlayerDeath(
        player_id=player_id,
        source=source or None,
        region_id=region_id,
        location=location or None,
        region_name=region_name,
        killer_type=killer_type,
        is_pvp=is_pvp,
        is_safe_death=is_safe_death,
        value_lost=value_lost,
        world_type=world_type,
        image_url=image_url or None,
        video_url=video_url,
        used_api=bool(death_data.get("used_api", False)),
        unique_id=unique_id,
    )
    session.add(death_entry)
    if use_external_session:
        session.flush()
    else:
        session.commit()
        session.refresh(death_entry)

    # Discord-webhook transport: the screenshot arrives as a CDN link, not as a
    # saved file. Resolve it here, before the loop, so the image reaches the
    # notification payload and the screenshot-required gate below — not just
    # the stored row.
    if not image_url:
        image_url = await attach_webhook_screenshot(
            session,
            player,
            death_entry,
            death_data,
            submission_type="death",
            entry_name=source or "death",
            subfolder=source,
            use_external_session=use_external_session,
        )

    # Group notifications
    player_groups = get_player_groups_with_global(session, player)
    if 2 not in [group.group_id for group in player_groups]:
        global_group = session.query(Group).filter(Group.group_id == 2).first()
        if global_group:
            player_groups.append(global_group)
    for group in player_groups:
        print(f"Checking group for death notifications: {group.group_name}")
        await asyncio.sleep(0)
        group_id = group.group_id

        from utils import group_config as gc
        if not gc.is_truthy(gc.get(session, group_id, f"{config_prefix}notify_deaths")):
            print(f"Death notifications are disabled for group {group.group_name}")
            continue

        # Screenshot requirement (treat video submissions as satisfying it too)
        if await screenshot_required(session, group_id):
            if not image_url and not video_key and not video_url:
                notice = screenshot_gate_notice(session, player_id, group.group_name, "death")
                print(f"Death submission did not include a screenshot (required for {group.group_name}).")
                continue

        notification_data = {
            "group_id": group_id,
            "player_name": player_name,
            "player_id": player_id,
            "death_id": death_entry.id,
            "guid": unique_id,
            "source": source,
            "region_id": region_id,
            "location": location,
            "timestamp": timestamp,
            "image_url": image_url or "",
            "video_key": video_key,
            "video_url": video_url,
            "world_type": world_type,
            "plugin_version": plugin_version,
            # Carried so the SEND-side gates can re-decide. A queued row is all
            # notification_service ever sees, so a key left out here is a filter
            # that silently cannot run — the same way dropping the envelope's
            # `_received_at` made the month-boundary fix inert.
            "region_name": region_name,
            "region_type": region_type,
            "killer_type": killer_type,
            "killer_combat_level": killer_combat_level,
            "is_pvp": is_pvp,
            "is_safe_death": is_safe_death,
            "value_lost": value_lost,
            "value_kept": value_kept,
            "items_lost": items_lost,
            **rule_fields,
        }
        print(f"Notification data: {notification_data}")

        await create_notification(
            "death",
            player_id,
            notification_data,
            group_id,
            existing_session=session if use_external_session else None,
        )

    # A death to another player also counts on the PvP standings, and posts
    # to the PvP channel for groups that turned pvp_notify_deaths on. Separate
    # from the loop above: a group can want PvP deaths without all deaths.
    if not side_world:
        try:
            from .pvp import is_pvp_death, record_pvp_death

            if is_pvp_death(killer_type, region_id, world_type):
                await record_pvp_death(
                    session, player, death_entry, player_groups,
                    {
                        "guid": unique_id,
                        "player_name": player_name,
                        "source": source,
                        "killer_combat_level": killer_combat_level,
                        "location": location,
                        "region_id": region_id,
                        "value_lost": value_lost,
                        "image_url": image_url or "",
                        "video_key": video_key,
                        "plugin_version": plugin_version,
                    },
                    use_external_session=use_external_session,
                )
        except Exception as e:
            # A broken transaction cannot be saved by swallowing the error.
            from .common import reraise_if_session_broken

            reraise_if_session_broken(e)
            print(f"[PvP] Couldn't record PvP death {getattr(death_entry, 'id', '?')}: {e}")

    # Personal submission DM (supporter perk): queued once per death,
    # OUTSIDE the group loop — group notify/screenshot criteria must not
    # gate or duplicate a personal DM (same fix as drops, c258115).
    # Entitlement + opt-in are re-checked at send time.
    try:
        if player and player.user and is_user_dm_enabled(session, player.user_id, "dm_deaths"):
            await create_notification(
                "dm_death",
                player_id,
                {
                    "player_name": player_name,
                    "player_id": player_id,
                    "death_id": death_entry.id,
                    "guid": unique_id,
                    "source": source,
                    "location": location,
                    "image_url": image_url or "",
                    "video_key": video_key,
                    "world_type": world_type,
                    "plugin_version": plugin_version,
                    # Not filtered on (a group's settings never reach a member's
                    # own DM), but worth showing them what it cost.
                    "region_name": region_name,
                    "is_safe_death": is_safe_death,
                    "value_lost": value_lost,
                    # The member's own death message is used in their DM too,
                    # and may name either of these.
                    "value_kept": value_kept,
                    "killer_combat_level": killer_combat_level,
                },
                existing_session=session if use_external_session else None,
            )
    except Exception as e:
        print(f"Couldn't queue personal death DM notification: {e}")

    debug_print(f"[DEATH] === DEATH PROCESSOR END ===")
    return SubmissionResponse(success=True, message="Death recorded.", notice=notice or None)
