import asyncio
import csv
import calendar
import json
import os
import time
import traceback
from datetime import datetime, timedelta
from typing import Dict, List, Tuple

from sqlalchemy import and_, select
from db.models import Drop, Guild, IgnoredPlayer, LootboardStyle, Player, ItemList, Session, session, Group, GroupConfiguration, NpcList
from db import models
from io import BytesIO

import aiohttp
import interactions
from PIL import Image, ImageFont, ImageDraw

from utils.redis import RedisClient
from utils.wiseoldman import fetch_group_members
from db.ops import DatabaseOperations, associate_player_ids

from utils.format import format_number
from utils.i18n import group_locale, msg, tr
from utils.seasonal_boards import seasonal_style
from utils.dynamic_handling import get_value_color, get_dynamic_color, get_coin_image_id, get_stacked_display_id

redis_client = RedisClient()
db = DatabaseOperations()
yellow = (255, 255, 0)
black = (0, 0, 0)
font_size = 26

rs_font_path = "static/assets/fonts/runescape_uf.ttf"
tracker_fontpath = 'static/assets/fonts/droptrackerfont.ttf'
main_font = ImageFont.truetype(rs_font_path, font_size)

#: Month names drawn into board headers (translated per group language).
MONTH_NAMES = [
    msg("January"), msg("February"), msg("March"), msg("April"), msg("May"), msg("June"),
    msg("July"), msg("August"), msg("September"), msg("October"), msg("November"), msg("December"),
]


def header_date_display(partition, loc: str = "en") -> str:
    """The date shown in a board header: "March 04, 2025" for a daily
    partition, the current month's name otherwise, in the board's language."""
    is_daily = partition and '-' in str(partition)
    if is_daily:
        try:
            date_obj = datetime.strptime(partition, '%Y-%m-%d')
            return tr("{month} {day}, {year}", loc, month=tr(MONTH_NAMES[date_obj.month - 1], loc),
                      day=date_obj.strftime('%d'), year=date_obj.year)
        except Exception:
            return partition
    return tr(MONTH_NAMES[datetime.now().month - 1], loc)


def header_font_for(draw, text: str, max_width: int, font=None, size: int = None):
    """The header font, shrunk only when the line would run off the image
    (a long group name, or a translation longer than the English)."""
    font = font or main_font
    size = size or font_size
    bbox = draw.textbbox((0, 0), text, font=font)
    while size > 12 and (bbox[2] - bbox[0]) > max_width:
        size -= 1
        font = ImageFont.truetype(rs_font_path, size)
        bbox = draw.textbbox((0, 0), text, font=font)
    return font

def config_truthy(value, default=False):
    """Coerce a group_configurations text value to bool.

    The web config editor stores booleans as "1"/"0"; legacy rows may hold
    "true"/"false". Treat missing/empty as the caller's default.
    """
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def config_int(value, default=0):
    """Coerce a group_configurations text value to int.

    Rows can hold "" (a cleared field in the web editor) or junk; missing,
    empty and unparsable values all fall back to the caller's default.
    """
    if value is None or value == "":
        return default
    try:
        return int(str(value).strip())
    except (ValueError, TypeError):
        return default


def get_db_session():
    """Get a fresh session using the existing session factory"""
    return Session()

async def get_drops_for_group_optimized(player_ids: List[int], partition: str, group_id: int = None) -> Tuple[Dict, Dict, List, int]:
    """
    Optimized version of get_drops_for_group using suggested improvements
    """
    verbose = False
    from collections import defaultdict
    import heapq
    
    overall_start = time.time()
    
    # Use defaultdict to avoid key existence checks
    group_items = defaultdict(lambda: [0, 0])  # [quantity, total_value]
    player_totals = defaultdict(int)
    recent_drops_heap = []  # Min heap for top 100 drops by date
    total_loot = 0
    
    # Counter for heap tie-breaking when timestamps are equal
    drop_counter = 0
    
    # Partition processing
    is_daily = len(str(partition)) > 6 or '-' in str(partition)
    partition_int = int(partition.replace('-', '')) if is_daily and '-' in str(partition) else int(partition)
    
    if verbose:
        print(f"\n[OPTIMIZED] Processing {len(player_ids)} players with partition {partition_int}")
    
    with get_db_session() as session:
        # Single query for all players
        query_start = time.time()

        # Per-group manual-submission exclusions (drop_group_moderation):
        # drops a group's manual_submission_policy withheld must not appear on
        # ITS board (they still count globally / for other groups).
        excluded_drop_ids = set()
        if group_id:
            try:
                from services.drop_moderation import excluded_drop_ids_for_group
                excluded_drop_ids = excluded_drop_ids_for_group(session, int(group_id))
            except Exception as e:
                print(f"Couldn't load manual-policy exclusions for group {group_id}: {e}")

        # Fetch all drops in one query
        drops_query = select(
            Drop.drop_id,
            Drop.player_id,
            Drop.item_id,
            Drop.quantity,
            Drop.value,
            Drop.date_added,
            Drop.npc_id
        ).where(
            and_(
                Drop.player_id.in_(player_ids),
                Drop.partition == partition_int,
                Drop.value.isnot(None),
                Drop.quantity.isnot(None),
                Drop.item_id.isnot(None),
                # Hidden drops are removed everywhere else — force_update_player
                # rebuilds Redis with `Drop.hidden != True`, so the website stops
                # showing them immediately. This board reads the drops table
                # directly, so without this it kept rendering deleted loot in the
                # item grid, the player leaderboard and the header total for as
                # long as the partition lasted.
                Drop.hidden != True,  # noqa: E712
            )
        )
        if excluded_drop_ids:
            drops_query = drops_query.where(Drop.drop_id.notin_(excluded_drop_ids))
        
        result = session.execute(drops_query)
        all_drops = result.fetchall()
        
        query_time = time.time() - query_start
        # Process drops
        process_start = time.time()
        if group_id:
            group_minimum_value = 500000
            try:
                group_minimum_value_raw = session.query(GroupConfiguration).filter(GroupConfiguration.group_id == group_id,
                                                                               GroupConfiguration.config_key == "minimum_value_to_notify").first().config_value
                group_minimum_value = int(group_minimum_value_raw)
            except:
                pass
            try:
                only_include_items_over_minimum = session.query(GroupConfiguration).filter(GroupConfiguration.group_id == group_id,
                                                                               GroupConfiguration.config_key == "only_include_items_over_minimum").first().config_value
                only_include_items_over_minimum = bool(only_include_items_over_minimum)
            except:
                only_include_items_over_minimum = False
        else:
            group_minimum_value = 500000
        for drop in all_drops:
            drop_id, player_id, item_id, quantity, value, date_added, npc_id = drop
            
            item_total_value = quantity * value
            
            # Check if we should only include items over minimum value
            if only_include_items_over_minimum and value < group_minimum_value:
                # Skip this item entirely if it's below minimum value
                continue
            
            # Update group items (using defaultdict)
            group_items[str(item_id)][0] += quantity
            group_items[str(item_id)][1] += item_total_value
            
            # Update player totals (using defaultdict)
            player_totals[player_id] += item_total_value
            
            # Track recent high-value drops using heap
            if value >= group_minimum_value:
                date_str = date_added.isoformat() if isinstance(date_added, datetime) else str(date_added)
                
                # For daily partitions, filter by date
                if not is_daily or not '-' in str(partition) or date_added.strftime('%Y-%m-%d') == partition:
                    # Use negative drop_id for max heap behavior (highest drop_id first)
                    heap_key = -drop_id  # Negative for max heap behavior
                    
                    drop_data = {
                        'drop_id': drop_id,
                        'item_id': item_id,
                        'player_id': player_id,
                        'value': value,
                        'quantity': quantity,
                        'date_added': date_str,
                        'npc_id': npc_id
                    }
                    
                    # Increment counter for tie-breaking
                    drop_counter += 1
                    
                    # Push all items to the heap regardless of its size; so we don't lose anything--we can sort later
                    heapq.heappush(recent_drops_heap, (heap_key, drop_counter, drop_data))
        
        process_time = time.time() - process_start
        
        # Convert defaultdicts to regular dicts with proper format
        format_start = time.time()
        group_items_formatted = {
            item_id: f"{values[0]},{values[1]}"
            for item_id, values in group_items.items()
        }
        player_totals_dict = dict(player_totals)
        total_loot = sum(player_totals.values())
        
        # Extract recent drops from heap and sort by drop_id descending (most recent first)
        # Extract the drop_data (3rd element) from each tuple and sort by drop_id descending
        recent_drops = [drop[2] for drop in sorted(recent_drops_heap)]
        
        format_time = time.time() - format_start
    
    overall_time = time.time() - overall_start
    
    
    return group_items_formatted, player_totals_dict, recent_drops, total_loot

_BOARD_PREFETCH_CHUNK = 500


def _prefetch_monthly_player_keys(player_ids, partition) -> dict:
    """The three monthly per-player keys get_drops_for_group reads, for every
    player in ``player_ids``, in one pipelined round trip. Keyed by Redis key;
    values are exactly what the single-command calls return."""
    keys = []
    pipe = redis_client.client.pipeline(transaction=False)
    for player_id in player_ids:
        items_key = f"player:{player_id}:{partition}:total_items"
        loot_key = f"player:{player_id}:{partition}:total_loot"
        recent_key = f"player:{player_id}:{partition}:recent_items"
        pipe.hgetall(items_key)
        pipe.get(loot_key)
        pipe.lrange(recent_key, 0, -1)
        keys.extend((items_key, loot_key, recent_key))
    return dict(zip(keys, pipe.execute()))


async def get_drops_for_group(player_ids, partition: str, only_include_items_over_minimum: bool = False, group_minimum_value: int = 500000,
                              group_id: int = None):
    """ Returns the drops stored in redis cache
        for the specific list of player_ids

        ``group_id``: when given, drops excluded from that group by
        manual_submission_policy (drop_group_moderation) are backed out of the
        aggregates — the per-player Redis caches are player-scoped/global, so
        they still contain drops individual groups have excluded.
    """
    group_items = {}
    recent_drops = []
    total_loot = 0
    player_totals = {}
    
    # Determine if we're using a daily partition (contains a dash) or monthly partition

    prefetched = {}

    def _hgetall(key):
        return prefetched[key] if key in prefetched else redis_client.client.hgetall(key)

    def _get(key):
        return prefetched[key] if key in prefetched else redis_client.client.get(key)

    def _lrange(key):
        return prefetched[key] if key in prefetched else redis_client.client.lrange(key, 0, -1)

    async def process_player(player_id):
        nonlocal total_loot
        player_total = 0
        player_total_included = 0
        
        # Use different key format based on partition type
        if len(str(partition)) > 6:
            ## Anything with a partition greater than 6 digits is a special type...
            ## A "Daily" partition would come in as 20250327
            ## An "hourly" partition would come in as 2025032712 (12th hour of the 27th of March 2025)
            ## A "minute" partition would come in as 202503271234 (12:34th minute of the 27th of March 2025)
            ## Here, we split them into year, month, day
            ## We are using something more specific than the daily partitions...
            pass
        else:
            # Monthly format: player:123:202503:total_items
            total_items_key = f"player:{player_id}:{partition}:total_items"
            recent_items_key = f"player:{player_id}:{partition}:recent_items"
            loot_key = f"player:{player_id}:{partition}:total_loot"

        # Get total items
        total_items = _hgetall(total_items_key)
        
        for key, value in total_items.items():
            key = key.decode('utf-8')
            value = value.decode('utf-8')
            try:
                # Handle new 5-field format: quantity,total_value,drop_count,first_drop,last_drop
                parts = value.split(',')
                if len(parts) >= 2:
                    quantity = int(parts[0])
                    total_value = int(parts[1])
                    # If filtering is enabled, exclude items whose per-item value is below the minimum
                    if only_include_items_over_minimum:
                        if quantity <= 0:
                            continue
                        per_item_value = total_value // quantity
                        if per_item_value < int(group_minimum_value):
                            continue
                    # Ignore additional fields (drop_count, first_drop, last_drop) for board generation
                else:
                    continue
            except ValueError:
                continue
            
            if key in group_items:
                existing_quantity, existing_value = map(int, group_items[key].split(','))
                new_quantity = existing_quantity + quantity
                new_total_value = existing_value + total_value
                group_items[key] = f"{new_quantity},{new_total_value}"
            else:
                group_items[key] = f"{quantity},{total_value}"
            
            if only_include_items_over_minimum:
                player_total_included += total_value
                
        player_total = _get(loot_key)
        if player_total:
            player_total = int(player_total.decode('utf-8'))
        else:
            player_total = 0
        
        # If filtering is enabled, override the player's total to include only allowed items
        if only_include_items_over_minimum:
            player_total = player_total_included
            
        # Get recent items and ensure uniqueness
        if len(str(partition)) > 6:
            # Get all recent items first
            all_recent_items = [json.loads(item.decode('utf-8')) for item in _lrange(recent_items_key)]
            # Filter to only include items from the specified day
            target_date = partition  # Format: 2025-03-04
            recent_items = list({item['date_added']: item for item in all_recent_items 
                               if item['date_added'].startswith(target_date)}.values())
        else:
            recent_items = list({json.loads(item.decode('utf-8'))['date_added']: json.loads(item.decode('utf-8')) 
                            for item in _lrange(recent_items_key)}.values())
        
        return player_id, player_total, recent_items

    # process_player never awaits, so gather ran the players one after another
    # with three Redis round trips each -- ~81k for the global board. Their
    # keys are now fetched one pipelined chunk at a time, then processed in the
    # same order from the chunk's results.
    results = []
    ordered_ids = list(player_ids)
    for start in range(0, len(ordered_ids), _BOARD_PREFETCH_CHUNK):
        chunk = ordered_ids[start:start + _BOARD_PREFETCH_CHUNK]
        prefetched.clear()
        if len(str(partition)) <= 6:
            prefetched.update(_prefetch_monthly_player_keys(chunk, partition))
        results.extend(await asyncio.gather(*[process_player(player_id) for player_id in chunk]))
    prefetched.clear()

    for player_id, player_total, player_recent_items in results:
        player_totals[player_id] = player_total
        total_loot += player_total
        recent_drops.extend(player_recent_items)

    # Back out this group's manual-policy exclusions: the Redis player caches
    # are global (player-scoped), so drops other groups may count but THIS
    # group excluded are still in them.
    if group_id:
        try:
            from services.drop_moderation import group_excluded_drops
            with get_db_session() as _mod_session:
                excluded = group_excluded_drops(_mod_session, int(group_id), player_ids, partition)
        except Exception as e:
            print(f"Couldn't load manual-policy exclusions for group {group_id}: {e}")
            excluded = []
        if excluded:
            excluded_ids = {e["drop_id"] for e in excluded}
            for e in excluded:
                # Items below the board minimum were never aggregated when the
                # over-minimum filter is on — don't subtract them twice.
                if only_include_items_over_minimum and e["per_item_value"] < int(group_minimum_value):
                    continue
                item_key = str(e["item_id"])
                if item_key in group_items:
                    try:
                        qty, val = map(int, group_items[item_key].split(","))
                        qty -= e["quantity"]
                        val -= e["total_value"]
                        if qty > 0 and val > 0:
                            group_items[item_key] = f"{qty},{val}"
                        else:
                            del group_items[item_key]
                    except (ValueError, KeyError):
                        pass
                pid = e["player_id"]
                if pid in player_totals:
                    player_totals[pid] = max(player_totals[pid] - e["total_value"], 0)
                total_loot = max(total_loot - e["total_value"], 0)
            recent_drops = [d for d in recent_drops if d.get("drop_id") not in excluded_ids]

    # Apply split GP tracking, so the board's leaderboard panel agrees with the
    # website's group leaderboard. The per-player Redis totals this panel is
    # built from are GLOBAL and split-unaware: a split receiver showed the whole
    # drop here while the site showed only their share, and the participants'
    # credits were missing altogether. services/split_credits.py owns the
    # arithmetic so the two surfaces can't drift again.
    if group_id:
        try:
            from services.split_credits import group_has_split_tracking, group_split_deltas

            with get_db_session() as _split_session:
                if group_has_split_tracking(_split_session, int(group_id)):
                    deltas = group_split_deltas(
                        _split_session, int(group_id), player_ids, partition
                    )
                    for pid, delta in deltas.items():
                        if pid in player_totals:
                            adjusted = max(player_totals[pid] + delta, 0)
                            total_loot += adjusted - player_totals[pid]
                            player_totals[pid] = adjusted
        except Exception as e:
            print(f"Couldn't apply split credits for group {group_id}: {e}")

    # Ensure recent drops are in chronological order (newest first)
    try:
        recent_drops.sort(key=lambda x: x.get('date_added', ''), reverse=True)
    except Exception:
        pass

    return group_items, player_totals, recent_drops, total_loot


async def get_generated_board_path(group_id: int = 0, wom_group_id: int = 0, partition: str = None):
    """
    Get the path to the generated board image.
    Used for the Discord bot to send/update lootboard images, since the generation method is called every 2 minutes by external processes.
    """
    current_date = datetime.now()
    ydmpart = int(current_date.strftime('%d%m%Y'))
    file_path = f"/store/droptracker/disc/static/assets/img/clans/{group_id}/lb/lootboard.png"
    return file_path

async def generate_server_board(group_id: int = 0, wom_group_id: int = 0, partition: str = None, session_to_use = None):
    """
        :param: bot: Instance of the interactions.Client bot object
        :param: group_id: DropTracker GroupID. 0 expects a wom_group_id
        :param: wom_group_id: WiseOldMan groupID. 0 expects a group_id
        :param: partition: The partition to search drops for (202408 for August 2024 or 2025-03-04 for daily)
        Providing neither option (group_id, wom_group_id) uses global drops.
    """
    # Set default partition if none provided
    if session_to_use is not None:
        session = session_to_use
    else:
        session = models.session
    if partition is None:
        partition = datetime.now().year * 100 + datetime.now().month
    
    # Determine if we're using a daily partition
    if len(str(partition)) > 6:
        ## Our normal partitioning always uses 6 digits -- YYYYMM
        is_daily = True
    else:
        is_daily = False
    
    group = None
    if group_id != 0: ## we prioritize group_id here
        group = session.query(Group).filter(Group.group_id == group_id).first()
    elif wom_group_id != 0:
        group = session.query(Group).filter(Group.wom_id == wom_group_id).first()
    
    if (group_id != 0 or wom_group_id != 0) and not group:
        print("Cannot generate a lootboard, no group data was properly parsed..")
    elif (group_id == 0 and wom_group_id == 0):
        group_id = 1
    else:
        group_id = group.group_id
    
    group_config = session.query(GroupConfiguration).filter(GroupConfiguration.group_id == group_id).all()
    # Transform group_config into a dictionary for easy access
    config = {conf.config_key: conf.config_value for conf in group_config}

    #loot_board_style = 1  # TODO: Implement other boards eventually
    loot_board_style = config.get('loot_board_type', 1)
    if loot_board_style == 0 or loot_board_style == "":
        loot_board_style = 1
    minimum_value = config.get('minimum_value_to_notify', 2500000)
    player_wom_ids = []
    # Load background image based on the board style
    loot_board_style = int(loot_board_style)
    target_board = session.query(LootboardStyle).filter(LootboardStyle.id == loot_board_style).first()
    if not target_board:
        target_board = session.query(LootboardStyle).filter(LootboardStyle.id == 1).first()
    local_url = target_board.local_url
    if not target_board:
        local_url = "/store/droptracker/disc/lootboard/themes/bank-new-clean-dark.png"

    bg_img, draw = load_background_image(local_url)

    # Compute the dynamic text color based on the background image. (- added BY Smoke [https://github.com/Varietyz/])
    # Canonical key is use_dynamic_colors (what the web config editor writes);
    # use_dynamic_lootboard_colors is the legacy key this file used to read.
    use_dynamic_colors = config_truthy(
        config.get('use_dynamic_colors', config.get('use_dynamic_lootboard_colors')),
        default=True,
    )
    use_gp_colors = config_truthy(config.get('use_gp_colors'), default=True)
    #print(f"Dynamic color selected: {dynamic_color}")
    
    #f"Group ID: {group_id}")
    if group_id != 2:
        if wom_group_id == 0:
            wom_group_id = group.wom_id
        elif wom_group_id != 0:
    # Fetch player WOM IDs and associated Player IDs
            player_wom_ids = await fetch_group_members(wom_group_id, session_to_use=session)
        else:
            player_wom_ids = []
            raw_wom_ids = session.query(Player.wom_id).all() ## get all users if no wom_group_id is found
            for player in raw_wom_ids:
                player_wom_ids.append(player[0])
    else:
        #print("Group ID is 2...")
        player_wom_ids = []
        all_players = session.query(Player.wom_id).all()
        #print(f"Got all players: {len(all_players)}")
        for p in all_players:
            player_wom_ids.append(p.wom_id)
    player_ids = await associate_player_ids(player_wom_ids, session_to_use=session)
    # Get the drops, recent drops, and total loot for the group
    #print("Processed player_ids")
    group_items, player_totals, recent_drops, total_loot = await get_drops_for_group_optimized(player_ids, partition, int(group.group_id))
    print("Got recent drops:", len(recent_drops))
    redis_client.client.zadd(f'gleaderboard:{partition}', {group.group_id: total_loot})
    _ensure_public_dir(f"/store/droptracker/disc/static/assets/img/clans/{group_id}")
    with open(f"/store/droptracker/disc/static/assets/img/clans/{group_id}/recent_drops.json", "w") as f:
        json.dump(recent_drops, f, indent=4)
    # Draw elements on the background image (added dynamic_coloring - added BY Smoke [https://github.com/Varietyz/])
    bg_img = await draw_drops_on_image(bg_img, draw, group_items, group_id, dynamic_colors=use_dynamic_colors, use_gp=use_gp_colors)  # Pass `group_items` here
    board_loc = group_locale(session, group_id)  # the whole server reads the board
    bg_img = await draw_headers(group_id, total_loot, bg_img, draw, partition, dynamic_colors=use_dynamic_colors, use_gp=use_gp_colors, loc=board_loc)  # Draw headers
    bg_img = await draw_recent_drops(bg_img, draw, recent_drops, min_value=minimum_value, dynamic_colors=use_dynamic_colors, use_gp=use_gp_colors)  # Draw recent drops, with a minimum value
    bg_img = await draw_leaderboard(bg_img, draw, player_totals, dynamic_colors=use_dynamic_colors, use_gp=use_gp_colors, loc=board_loc)  # Draw leaderboard
    save_image(bg_img, group_id, partition)  # Save the generated image
    #print("Saved the new image.")
    
    # When saving the image, use a different naming convention for daily partitions 
    if is_daily:
        # For daily partitions, use the date directly
        file_path = f"/store/droptracker/disc/static/assets/img/clans/{group_id}/lb/daily_{partition.replace('-', '')}.png"
    else:
        # For monthly partitions, use the existing format
        current_date = datetime.now()
        ydmpart = int(current_date.strftime('%d%m%Y'))
        file_path = f"/store/droptracker/disc/static/assets/img/clans/{group_id}/lb/lootboard.png"
    
    return file_path



async def generate_server_board_temporary(group_id: int = 0, wom_group_id: int = 0, partition: str = None, session_to_use = None):
    """
        :param: bot: Instance of the interactions.Client bot object
        :param: group_id: DropTracker GroupID. 0 expects a wom_group_id
        :param: wom_group_id: WiseOldMan groupID. 0 expects a group_id
        :param: partition: The partition to search drops for (202408 for August 2024 or 2025-03-04 for daily)
        Providing neither option (group_id, wom_group_id) uses global drops.
    """
    # Set default partition if none provided
    if session_to_use is not None:
        session = session_to_use
    else:
        session = models.session
    if partition is None:
        partition = datetime.now().year * 100 + datetime.now().month
    
    # Determine if we're using a daily partition
    if len(str(partition)) > 6:
        ## Our normal partitioning always uses 6 digits -- YYYYMM
        is_daily = True
    else:
        is_daily = False
    
    group = None
    if group_id != 0: ## we prioritize group_id here
        group = session.query(Group).filter(Group.group_id == group_id).first()
    elif wom_group_id != 0:
        group = session.query(Group).filter(Group.wom_id == wom_group_id).first()
    
    if (group_id != 0 or wom_group_id != 0) and not group:
        print("Cannot generate a lootboard, no group data was properly parsed..")
    elif (group_id == 0 and wom_group_id == 0):
        group_id = 1
    else:
        group_id = group.group_id
    
    group_config = session.query(GroupConfiguration).filter(GroupConfiguration.group_id == group_id).all()
    # Transform group_config into a dictionary for easy access
    config = {conf.config_key: conf.config_value for conf in group_config}

    #loot_board_style = 1  # TODO: Implement other boards eventually
    loot_board_style = config.get('loot_board_type', 1)
    if loot_board_style == 0 or loot_board_style == "":
        loot_board_style = 1
    minimum_value = config.get('minimum_value_to_notify', 2500000)
    player_wom_ids = []
    # Load background image based on the board style
    loot_board_style = int(loot_board_style)
    target_board = session.query(LootboardStyle).filter(LootboardStyle.id == loot_board_style).first()
    if not target_board:
        target_board = session.query(LootboardStyle).filter(LootboardStyle.id == 1).first()
    # Holiday art for groups that opted in (seasonal_boards), only while a
    # season is running; the group's own style is untouched.
    target_board = seasonal_style(session, config) or target_board
    local_url = target_board.local_url
    if not target_board:
        local_url = "/store/droptracker/disc/lootboard/themes/bank-new-clean-dark.png"

    bg_img, draw = load_background_image(local_url)

    # Compute the dynamic text color based on the background image. (- added BY Smoke [https://github.com/Varietyz/])
    # Canonical key is use_dynamic_colors (what the web config editor writes);
    # use_dynamic_lootboard_colors is the legacy key this file used to read.
    use_dynamic_colors = config_truthy(
        config.get('use_dynamic_colors', config.get('use_dynamic_lootboard_colors')),
        default=True,
    )
    use_gp_colors = config_truthy(config.get('use_gp_colors'), default=True)
    #print(f"Dynamic color selected: {dynamic_color}")
    if wom_group_id == 0:
        try:
            wom_group_id = group.wom_id
        except Exception as e:
            print(f"Error getting wom_group_id: {e}")
            wom_group_id = 0
    #f"Group ID: {group_id}")
    if group_id != 2 and not wom_group_id:
        # No WOM group (a badge group, db/badge_groups.py): its stored members.
        from db.badge_groups import member_player_ids
        player_ids = sorted(member_player_ids(session, group_id))
    else:
        if group_id != 2:
            # Fetch player WOM IDs and associated Player IDs
            player_wom_ids = await fetch_group_members(wom_group_id, session_to_use=session)
        else:
            #print("Group ID is 2...")
            player_wom_ids = []
            all_players = session.query(Player.wom_id).all()
            #print(f"Got all players: {len(all_players)}")
            for p in all_players:
                player_wom_ids.append(p.wom_id)
        player_ids = await associate_player_ids(player_wom_ids, session_to_use=session)
    ignored_players_existing = session.query(IgnoredPlayer).filter(IgnoredPlayer.group_id == group_id).all()
    if ignored_players_existing:
        ignored_players = [player.player_id for player in ignored_players_existing]
    else:
        ignored_players = []
    if len(ignored_players) > 0:
        #print(f"Excluding {len(ignored_players)} ignored players from the lootboard generation for group {group_id}")
        player_ids = [player_id for player_id in player_ids if player_id not in ignored_players]
    #print("Got a total of ", len(player_ids), "players for group ", group_id)
    # Get the drops, recent drops, and total loot for the group
    #print("Processed player_ids")
    # Respect group config: optionally filter items and totals by minimum value
    only_include_items_over_minimum_val = config.get('only_include_items_over_minimum', False) if 'config' in locals() else False
    only_include_items_over_minimum_flag = str(only_include_items_over_minimum_val).lower() in ("1", "true", "yes", "on")
    try:
        group_min_value_cfg = int(config.get('minimum_value_to_notify', 500000)) if 'config' in locals() else 500000
    except Exception:
        group_min_value_cfg = 500000
    group_items, player_totals, recent_drops, total_loot = await get_drops_for_group(
        player_ids,
        partition,
        only_include_items_over_minimum=only_include_items_over_minimum_flag,
        group_minimum_value=group_min_value_cfg,
        group_id=int(group.group_id),
    )
    #print("Got recent drops:", len(recent_drops))
    redis_client.client.zadd(f'gleaderboard:{partition}', {group.group_id: total_loot})
    _ensure_public_dir(f"/store/droptracker/disc/static/assets/img/clans/{group_id}")
    with open(f"/store/droptracker/disc/static/assets/img/clans/{group_id}/recent_drops.json", "w") as f:
        json.dump(recent_drops, f, indent=4)
    # Draw elements on the background image (added dynamic_coloring - added BY Smoke [https://github.com/Varietyz/])
    bg_img = await draw_drops_on_image(bg_img, draw, group_items, group_id, dynamic_colors=use_dynamic_colors, use_gp=use_gp_colors)  # Pass `group_items` here
    board_loc = group_locale(session, group_id)  # the whole server reads the board
    bg_img = await draw_headers(group_id, total_loot, bg_img, draw, partition, dynamic_colors=use_dynamic_colors, use_gp=use_gp_colors, loc=board_loc)  # Draw headers
    bg_img = await draw_recent_drops(bg_img, draw, recent_drops, min_value=minimum_value, dynamic_colors=use_dynamic_colors, use_gp=use_gp_colors)  # Draw recent drops, with a minimum value
    bg_img = await draw_leaderboard(bg_img, draw, player_totals, dynamic_colors=use_dynamic_colors, use_gp=use_gp_colors, loc=board_loc)  # Draw leaderboard
    save_path = save_image(bg_img, group_id, partition)  # Save the generated image
    #print("Saved the new image.")
    
    # When saving the image, use a different naming convention for daily partitions
    if is_daily:
        # For daily partitions, use the date directly
        file_path = f"/store/droptracker/disc/static/assets/img/clans/{group_id}/lb/daily_{partition.replace('-', '')}.png"
    else:
        # For monthly partitions, use the existing format
        current_date = datetime.now()
        ydmpart = int(current_date.strftime('%d%m%Y'))
        file_path = f"/store/droptracker/disc/static/assets/img/lootboard_temp.png"
    
    return save_path



def get_year_month_string():
    return datetime.now().strftime('%Y-%m')


async def draw_headers(group_id, total_loot, bg_img, draw, partition=None, *, dynamic_colors, use_gp, loc=None):
    """
    Draw headers on the image, including the title and total loot value.
    The total loot value is displayed using a dynamic color based on its numeric value.

    The header is in the group's language (``loc``; looked up from the group
    when not given), since the whole server reads the board.
    """
    if loc is None:
        try:
            loc = group_locale(session, int(group_id))
        except Exception:
            loc = "en"
    date_display = header_date_display(partition, loc)
    
    # Format total loot for display and compute dynamic color using the numeric value.
    this_month_str = format_number(total_loot)
    value_text_color = get_value_color(total_loot) # (- added BY Smoke [https://github.com/Varietyz/])
    
    # Build the header prefix.
    if int(group_id) == 2:
        prefix = tr("Tracked Drops - All Players ({date}) - ", loc, date=date_display)
    else:
        group = session.query(Group).filter(Group.group_id == group_id).first()
        server_name = group.group_name
        prefix = tr("{server}'s Tracked Drops for {date} - ", loc, server=server_name, date=date_display)
    
    bg_img_w, _ = bg_img.size
    # Shrinks only when the line would not fit the image.
    header_font = header_font_for(draw, prefix + this_month_str, bg_img_w - 20)

    # Calculate widths for centering the entire header.
    prefix_bbox = draw.textbbox((0, 0), prefix, font=header_font)
    prefix_width = prefix_bbox[2] - prefix_bbox[0]
    value_bbox = draw.textbbox((0, 0), this_month_str, font=header_font)
    value_width = value_bbox[2] - value_bbox[0]
    total_width = prefix_width + value_width

    head_loc_x = int((bg_img_w - total_width) / 2)
    head_loc_y = 20  # Adjust this if needed.
    if dynamic_colors:
        text_color = get_dynamic_color(bg_img)
    else:
        text_color = yellow
    # Draw the prefix with a fixed text color (e.g. yellow) and a thicker stroke. (color adjustments - added BY Smoke [https://github.com/Varietyz/])
    draw.text((head_loc_x, head_loc_y), prefix, font=header_font,
              fill=text_color, stroke_width=2, stroke_fill=black)
    # Draw the total loot value using the dynamic value_text_color.
    draw.text((head_loc_x + prefix_width, head_loc_y), this_month_str, font=header_font,
              fill=value_text_color, stroke_width=1, stroke_fill=black)
    return bg_img



def load_background_image(filepath):
    bg_img = Image.open(filepath)
    draw = ImageDraw.Draw(bg_img)
    return bg_img, draw


async def draw_leaderboard(bg_img, draw, player_totals, *, dynamic_colors, use_gp, session_to_use = None, loc: str = "en"):
    """
    Draws the leaderboard for players with their total loot values.
    
    :param bg_img: The background image to draw the leaderboard on.
    :param draw: The ImageDraw object used to draw the text.
    :param player_totals: Dictionary of player names and their total loot value.
    :return: Updated background image with the leaderboard drawn on it.
    """
    if session_to_use is not None:
        session = session_to_use
    else:
        session = models.session
    # Sort players by total loot value in descending order, taking the top 12
    top_players = sorted(player_totals.items(), key=lambda x: x[1], reverse=True)[:12]
    
    # Define text positioning
    name_x = 141
    name_y = 228
    pet_font = ImageFont.truetype(rs_font_path, 15)
    first_name = True

    for i, (player, total) in enumerate(top_players):
        # Format player loot totals
        # total_value = int(total)
        total_loot_display = format_number(total)

        # Create rank, name, and loot text
        rank_num_text = f'{i + 1}'
        player_obj = session.query(Player.player_name).filter(Player.player_id == player).first()
        if not player_obj:
            #print("Player with ID", player, " not found.")
            player_rsn = tr("Name not found....", loc)
        else:
            player_rsn = player_obj.player_name
        rsn_text = f'{player_rsn}'
        gp_text = f'{total_loot_display}'

        # Determine positions for rank, name, and total loot text
        rank_x, rank_y = (name_x - 104), name_y
        quant_x, quant_y = (name_x + 106), name_y

        # Calculate center for loot (gp_text) and rank_num_text
        quant_bbox = draw.textbbox((0, 0), gp_text, font=pet_font)
        center_q_x = quant_x - (quant_bbox[2] - quant_bbox[0]) / 2

        rsn_bbox = draw.textbbox((0, 0), rsn_text, font=pet_font)
        center_x = name_x - (rsn_bbox[2] - rsn_bbox[0]) / 2

        rank_bbox = draw.textbbox((0, 0), rank_num_text, font=pet_font)
        rank_mid_x = rank_x - (rank_bbox[2] - rank_bbox[0]) / 2

        # Draw text for rank, name, and total loot (colors - added BY Smoke [https://github.com/Varietyz/])
        if dynamic_colors:
            text_color = get_dynamic_color(bg_img)
        else:
            text_color = yellow
        draw.text((center_x, name_y), rsn_text, font=pet_font, fill=text_color, stroke_width=1, stroke_fill=black)
        draw.text((rank_mid_x, rank_y), rank_num_text, font=pet_font, fill=text_color, stroke_width=1, stroke_fill=black)
        draw.text((center_q_x, quant_y), gp_text, font=pet_font, fill=text_color, stroke_width=1, stroke_fill=black)

        # Update Y position for the next player
        if not first_name:
            name_y += 22
        else:
            name_y += 22
            first_name = False

    return bg_img

async def draw_drops_on_image(bg_img, draw, group_items, group_id, *, dynamic_colors=False, use_gp=False):
    """
    Draws the items on the image based on the quantities provided in group_items.
    
    :param bg_img: The background image to draw on.
    :param draw: The ImageDraw object to draw with.
    :param group_items: Dictionary of item_id and corresponding quantities/values.
    :param group_id: The group ID to determine specific placement rules if needed.
    :return: Updated background image with item images and quantities.
    """
    locations = {}
    small_font = ImageFont.truetype(rs_font_path, 16)
    amt_font = ImageFont.truetype(rs_font_path, 18)

    # Load item positions from the CSV file
    with open("data/item-mapping.csv", 'r') as csvfile:
        reader = csv.DictReader(csvfile)
        for i, row in enumerate(reader):
            locations[i] = row

    # Sort items by value and limit to top 32
    sorted_items = sorted(group_items.items(), key=lambda x: int(x[1]) if isinstance(x[1], int) else int(x[1].split(',')[1]), reverse=True)[:32]

    for i, (item_id, totals) in enumerate(sorted_items):
        try:
            quantity, total_value = map(int, totals.split(','))
        except ValueError as e:
            #print(f"Error processing item {item_id}: {e}")
            #print(f"Raw data: {totals}")
            continue  # Skip this item and move to the next one

        # print("Item:", sorted_items[i])
        # Get the item's position from the CSV file
        current_pos_x = int(locations[i]['x'])
        current_pos_y = int(locations[i]['y'])
        img_coords = (current_pos_x - 5, current_pos_y - 12)

        # Load the item image based on the item_id ( Coin dynamic loading based on value - added BY Smoke [https://github.com/Varietyz/])
        if int(item_id) == 995:
            coin_img_id = get_coin_image_id(quantity)
            item_img = await load_image_from_id(coin_img_id)
        else:
            item_img = await load_image_from_id(int(item_id))
        if not item_img:
            continue  # Skip if no image found

        # Resize and paste the item image onto the background
        scale_factor = 1.3
        new_width = round(item_img.width * scale_factor)
        new_height = round(item_img.height * scale_factor)
        item_img_resized = item_img.resize((new_width, new_height), Image.Resampling.LANCZOS)
        fixed_img = center_image(item_img_resized, 75, 60)
        bg_img.paste(fixed_img, img_coords, fixed_img)

        value_str = format_number(total_value)
        quantity_str = format_number(quantity)
        ctr_x = current_pos_x + 1
        ctr_y = current_pos_y - 10
        
        if dynamic_colors:
            text_color = get_dynamic_color(bg_img)
        else:
            text_color = yellow
        if use_gp:
            value_text_color = get_value_color(total_value)
        else:
            value_text_color = text_color
        # For coins, since the amount is redundant (equal to the value), display only the value. (- added BY Smoke [https://github.com/Varietyz/])
        if int(item_id) == 995:
            # Use the value-based color instead of the overall dynamic color.
            draw.text((ctr_x, ctr_y + 47), value_str, font=small_font, fill=value_text_color, stroke_width=1, stroke_fill=black)
        else:
            draw.text((ctr_x, ctr_y + 47), value_str, font=small_font, fill=value_text_color, stroke_width=1, stroke_fill=black)
            draw.text((ctr_x, ctr_y + 4), quantity_str, font=amt_font, fill=text_color, stroke_width=1, stroke_fill=black)

    return bg_img


async def draw_recent_drops(bg_img, draw, recent_drops, min_value, *, dynamic_colors, use_gp):
    """
    Draw recent drops on the image, filtering based on a minimum value.
    
    :param bg_img: Background image to draw on.
    :param draw: ImageDraw object to draw elements.
    :param recent_drops: List of recent drops to process.
    :param min_value: The minimum value of drops to be displayed.
    """
    # print("Recent drops:", recent_drops)
    try:
        min_value = int(min_value)
    except TypeError:
        min_value = 2500000
    # Filter the drops based on their value, keeping only those above the specified min_value
    filtered_recents = [drop for drop in recent_drops if drop['value'] >= min_value]
    
    # Drops are already sorted by date from get_drops_for_group_optimized, just limit to 12
    sorted_recents = filtered_recents[:12]
    
    small_font = ImageFont.truetype(rs_font_path, 18)
    recent_locations = {}
    
    # Load locations for placing recent items on the board
    with open("data/recent-mapping.csv", 'r') as csvfile:
        reader = csv.DictReader(csvfile)
        for i, row in enumerate(reader):
            recent_locations[i] = row
    
    # Loop through the sorted recent drops and display them
    user_names = {}
    for i, data in enumerate(sorted_recents):
        if "drop_id" not in data:
            continue
        drop = session.query(Drop).filter(Drop.drop_id == data["drop_id"]).first()
        if not drop:
            continue
        player_id = drop.player_id
        player = session.query(Player).filter(Player.player_id == player_id).first()
        if not player:
            user_id = "Unknown"
            user_names[user_id] = "Unknown"
        else:
            user_id = player.player_id
            user_names[user_id] = player.player_name
        # Check if user_id is already cached in the user_names dictionary
        
        username = user_names[user_id]
        date_string = data["date_added"]
        try:
            # Try with microseconds
            date_obj = datetime.strptime(date_string, '%Y-%m-%dT%H:%M:%S.%f')
        except ValueError:
            try:
                # Try ISO format without microseconds
                date_obj = datetime.strptime(date_string, '%Y-%m-%dT%H:%M:%S')
            except ValueError:
                # Fallback to without microseconds and with space
                date_obj = datetime.strptime(date_string, '%Y-%m-%d %H:%M:%S')
        
        # Get the item image based on the item name or ID (Dynamic coins id based on value - added BY Smoke [https://github.com/Varietyz/])
        item_id = data["item_id"]
        if int(item_id) == 995:
            try:
                coin_quantity = int(data["value"])
            except Exception:
                coin_quantity = 1
            coin_img_id = get_coin_image_id(coin_quantity)
            item_img = await load_image_from_id(coin_img_id)
        else:
            item_img = await load_image_from_id(item_id)
        if not item_img:
            continue
        
        # Get the x, y coordinates for the item based on recent_locations
        current_pos_x = int(recent_locations[i]['x'])
        current_pos_y = int(recent_locations[i]['y'])
        
        # Resize and paste the item image onto the background
        scale_factor = 1.3
        new_width = round(item_img.width * scale_factor)
        new_height = round(item_img.height * scale_factor)
        item_img_resized = item_img.resize((new_width, new_height), Image.Resampling.LANCZOS)
        fixed_item_img = center_image(item_img_resized, 75, 60)
        img_coords = (current_pos_x - 5, current_pos_y - 12)
        bg_img.paste(fixed_item_img, img_coords, fixed_item_img)
        
        # Draw text for username and time since the drop
        center_x = (current_pos_x + 1)
        center_y = (current_pos_y - 10)
        current_time = datetime.now()
        time_since = current_time - date_obj
        days, hours, minutes = time_since.days, time_since.seconds // 3600, (time_since.seconds // 60) % 60
        
        if days > 0:
            time_since_disp = f"({days}d {hours}h)"
        elif hours > 0:
            time_since_disp = f"({hours}h {minutes}m)"
        else:
            time_since_disp = f"({minutes}m)"
            
        # coloring (- added BY Smoke [https://github.com/Varietyz/])
        if dynamic_colors:
            text_color = get_dynamic_color(bg_img)
        else:
            text_color = yellow
        draw.text((center_x + 5, center_y), username, font=small_font, fill=text_color, stroke_width=1, stroke_fill=black)
        draw.text((current_pos_x, current_pos_y + 35), time_since_disp, font=small_font, fill=text_color, stroke_width=1, stroke_fill=black)
    return bg_img

def center_image(image, width, height):
    # Create a new image with the desired dimensions and a transparent background
    centered_image = Image.new('RGBA', (width, height), (0, 0, 0, 0))
    # Calculate the position where the original image should be pasted to be centered
    paste_x = (width - image.width) // 2
    paste_y = (height - image.height) // 2
    # Paste the original image onto the new image at the calculated position
    centered_image.paste(image, (paste_x, paste_y))
    return centered_image


def _ensure_public_dir(path: str) -> None:
    """makedirs(path) and make it writable by every DropTracker service account.

    The lootboard tree under static/assets/img/clans is written by two different
    Unix users: the board generators and Discord bots run as `user`, while the
    web API spawns the custom-timeframe generator (timeframe_board_cli.py) as
    `debian`. A directory created 0755 by one account can't be written by the
    other, so the timeframe board failed for any group whose asset dirs were
    first created by the bots (the vast majority — the `clans/` parent is already
    0777, the established convention here). We chmod every component from `path`
    up to (but not including) `clans/` to 0777 so either account can write.
    Best-effort: chmod on a dir owned by the *other* account raises EPERM, but in
    that case it was already made 0777 when that account created it.
    """
    os.makedirs(path, exist_ok=True)
    idx = path.find("/clans/")
    if idx == -1:
        return
    clans_root = path[: idx + len("/clans")]
    cur = path
    while cur.startswith(clans_root + os.sep):
        try:
            os.chmod(cur, 0o777)
        except OSError:
            pass  # not the owner — already 0777 from whoever created it
        cur = os.path.dirname(cur)


def _save_public_image(image, file_path: str, *args, **kwargs) -> str:
    """image.save(file_path) leaving the result writable by every service account.

    Companion to _ensure_public_dir: making the *directory* 0777 lets either
    account create a file there, but not overwrite one the other account already
    created — a 0644 PNG written by the bots (as `user`) is unwritable by the web
    API's timeframe generator (as `debian`), which failed with EPERM on the
    second render of any given range. So write to a temp file in the same
    directory, chmod it 0666, and rename it over the target: the rename needs
    only the 0777 parent (no sticky bit), not write access to the old file.

    The rename also means a reader never sees a half-written PNG (the core
    bot posts a board seconds after it is drawn).
    """
    directory, name = os.path.split(file_path)
    stem, ext = os.path.splitext(name)
    # Keep the extension: PIL picks the format from it when none is passed.
    tmp_path = os.path.join(directory, f".{stem}.{os.getpid()}.tmp{ext}")
    try:
        image.save(tmp_path, *args, **kwargs)
        try:
            os.chmod(tmp_path, 0o666)
        except OSError:
            pass
        os.replace(tmp_path, file_path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    return file_path


def save_image(image, server_id, partition):
    """
    Save the generated lootboard image
    
    Args:
        image: The PIL Image object to save
        server_id: The group/server ID
        partition: The partition string - can be:
            - YYYYMM (monthly, e.g., "202601")
            - YYYY-MM-DD (daily, e.g., "2026-01-05")
            - YYYYMMDDHHMM-YYYYMMDDHHMM (timeframe, e.g., "202512220734-202601190734")
            - Timeframe with NPC filter: YYYYMMDDHHMM-YYYYMMDDHHMM-npcXXX
    """
    base_path = f"/store/droptracker/disc/static/assets/img/clans/{server_id}/lb"
    _ensure_public_dir(base_path)
    
    partition_str = str(partition)
    
    # Check if this is a timeframe partition (format: YYYYMMDDHHMM-YYYYMMDDHHMM or with -npcXXX suffix)
    # Timeframe partitions have a dash but the parts before/after are long numeric strings (12 digits each)
    if '-' in partition_str:
        parts = partition_str.split('-')
        # Check if first part is a 12-digit timestamp (YYYYMMDDHHMM)
        if len(parts) >= 2 and len(parts[0]) == 12 and parts[0].isdigit():
            # This is a timeframe partition
            start_ts = parts[0]
            end_ts = parts[1] if len(parts[1]) == 12 and parts[1].isdigit() else parts[1]
            npc_suffix = ""
            if len(parts) > 2:
                npc_suffix = f"_{parts[2]}"  # e.g., "_npc123"
            
            # Parse start timestamp for directory organization
            try:
                start_year = int(start_ts[:4])
                start_month = int(start_ts[4:6])
                start_day = int(start_ts[6:8])
                start_hour = int(start_ts[8:10])
                start_min = int(start_ts[10:12])
                
                end_year = int(end_ts[:4])
                end_month = int(end_ts[4:6])
                end_day = int(end_ts[6:8])
                end_hour = int(end_ts[8:10])
                end_min = int(end_ts[10:12])
            except (ValueError, IndexError):
                # Fallback: just save with the raw partition string
                file_path = f"{base_path}/timeframe_{partition_str.replace('-', '_')}.png"
                _save_public_image(image, file_path)
                return file_path
            
            # Create timeframes directory
            timeframe_dir = f"{base_path}/timeframes"
            _ensure_public_dir(timeframe_dir)
            
            # Create a readable filename
            # Format: YYYY-MM-DD_HHMM_to_YYYY-MM-DD_HHMM[_npcXXX].png
            start_str = f"{start_year}-{start_month:02d}-{start_day:02d}_{start_hour:02d}{start_min:02d}"
            end_str = f"{end_year}-{end_month:02d}-{end_day:02d}_{end_hour:02d}{end_min:02d}"
            file_name = f"{start_str}_to_{end_str}{npc_suffix}.png"
            file_path = f"{timeframe_dir}/{file_name}"
            _save_public_image(image, file_path)
            
            print(f"Saved timeframe lootboard to: {file_path}")
            return file_path
        
        # Check if it's a daily partition (YYYY-MM-DD format, 4-2-2 digits)
        elif len(parts) == 3 and len(parts[0]) == 4 and len(parts[1]) == 2 and len(parts[2]) == 2:
            # For daily partitions (YYYY-MM-DD format)
            try:
                year = int(parts[0])
                month = int(parts[1])
                day = int(parts[2])
            except ValueError:
                # Fallback
                file_path = f"{base_path}/daily_{partition_str.replace('-', '')}.png"
                _save_public_image(image, file_path)
                return file_path
            
            # Get month name (e.g., "August")
            month_name = calendar.month_name[month]
            
            # Create directory structure: /clans/{server_id}/lb/{month_name}/
            month_dir = f"{base_path}/{month_name}"
            _ensure_public_dir(month_dir)
            
            # Save as {day}.png in the month directory
            file_path = f"{month_dir}/{day}.png"
            _save_public_image(image, file_path)
            
            # Also save with year for uniqueness if needed (e.g., {year}_{day}.png)
            year_file_path = f"{month_dir}/{year}_{day}.png"
            _save_public_image(image, year_file_path)
            
            # Check if this is today's date
            current_date = datetime.now().strftime('%Y-%m-%d')
            if partition_str == current_date:
                # Also save as the default lootboard.png if it's today
                _save_public_image(image, f"{base_path}/lootboard.png")
            
            return file_path
        else:
            # Unknown format with dash - save with sanitized filename
            safe_partition = partition_str.replace('-', '_').replace(':', '_')
            file_path = f"{base_path}/custom_{safe_partition}.png"
            _save_public_image(image, file_path)
            return file_path
    else:
        # For monthly partitions (YYYYMM format) or other numeric formats
        try:
            year = int(partition_str[:4])
            month = int(partition_str[4:6])
            
            if month < 1 or month > 12:
                raise ValueError(f"Invalid month: {month}")
        except (ValueError, IndexError):
            # Fallback for unrecognized format
            file_path = f"{base_path}/board_{partition_str}.png"
            _save_public_image(image, file_path)
            return file_path
        
        # Get month name
        month_name = calendar.month_name[month]
        
        # Create directory structure
        month_dir = f"{base_path}/{month_name}"
        _ensure_public_dir(month_dir)
        
        # Save as monthly summary (e.g., "monthly.png" or "{year}_monthly.png")
        file_path = f"{month_dir}/{year}_monthly.png"
        _save_public_image(image, file_path)
        
        # Also save as just "monthly.png" for the current view
        monthly_path = f"{month_dir}/monthly.png"
        _save_public_image(image, monthly_path)
        
        # Check if this is the current month
        current_date = datetime.now()
        current_month_partition = current_date.year * 100 + current_date.month
        try:
            if int(partition_str) == current_month_partition:
                # Save as the default lootboard.png
                current_date_str = current_date.strftime('%d-%m-%Y')
                _save_public_image(image, f"{base_path}/lootboard.png")
                _save_public_image(image, f"{base_path}/{current_date_str}.png")
        except ValueError:
            pass
        
        return file_path


async def load_image_from_id(item_id):
    if item_id == "None" or item_id is None:
        return None
    try:
        base_id = int(item_id)
    except (TypeError, ValueError):
        return None
    # Stackable items (Zulrah's scales, arrows, bolts, seeds, …) are stored as
    # their single-unit id but look best as the largest-stack pile icon
    # (suggestion #44). Coins are already resolved by quantity at the call site
    # and pass through unchanged. Fall back to the base id's icon if the stack
    # variant can't be loaded, so we never regress a rendered item to a blank slot.
    display_id = get_stacked_display_id(base_id, session)
    candidates = [display_id] if display_id == base_id else [display_id, base_id]
    loop = asyncio.get_event_loop()
    for candidate in candidates:
        file_path = f"/store/droptracker/disc/static/assets/img/itemdb/{candidate}.png"
        if not os.path.exists(file_path):
            try:
                image_path = await load_rl_cache_img(candidate)
                if image_path:
                    file_path = image_path
            except Exception as e:
                print(f"Error loading image for item ID {candidate}: {e}")
        try:
            # Run the blocking Image.open operation in a thread pool
            image = await loop.run_in_executor(None, Image.open, file_path)
            return image
        except Exception as e:
            print(f"The following file path: {file_path} produced an error: {e}")
    return None


async def load_rl_cache_img(item_id):
    url = f"https://static.runelite.net/cache/item/icon/{item_id}.png"
    print("Attempting to download a new image for item ID", item_id)
    try:
        ## save it here
        async with aiohttp.ClientSession() as session:
            async with session.get(url) as response:
                # Ensure the request was successful
                if response.status != 200:
                    print(f"Failed to fetch image for item ID {item_id}. HTTP status: {response.status}")
                    return None

                # Read the response content
                image_data = await response.read()

                # Load the image data into a PIL Image object
                image = Image.open(BytesIO(image_data))
                file_path = f"/store/droptracker/disc/static/assets/img/itemdb/{item_id}.png"
                # print("Saving")
                image.save(file_path, "PNG")
                print(f"Saved image to {file_path}")
                return file_path

    except Exception as e:
        print("Unable to load the item.")
    finally:
        await aiohttp.ClientSession().close()


def get_hourly_partitions_from_day(year, month, day):
    ## A partition for a day would contain all 24 hours:
    ## Using March 27th, 2025 as an example:
    ## 2025032700 - 2025032723
    ## And also include the last 59 minutes of the day:
    ## 202503272301 - 202503272359
    partitions = []
    for hour in range(24):
        partitions.append(f"{year}{month}{day}{hour:02d}")
        if hour == 23:  
            for minute in range(60):
                if minute == 0:
                    continue
                partitions.append(f"{year}{month}{day}{hour:02d}{minute:02d}")
    return partitions


async def get_drops_for_timeframe_from_db(
    player_ids: List[int], 
    start_time: datetime, 
    end_time: datetime, 
    group_id: int = None,
    npc_id: int = None
) -> Tuple[Dict, Dict, List, int]:
    """
    Query drops directly from the database for a specific timeframe.
    This bypasses Redis and provides accurate results for custom date ranges.
    
    :param player_ids: List of player IDs to include
    :param start_time: Start datetime (inclusive)
    :param end_time: End datetime (inclusive)
    :param group_id: Optional group ID for minimum value config
    :param npc_id: Optional NPC ID to filter by
    :return: Tuple of (group_items, player_totals, recent_drops, total_loot)
    """
    from collections import defaultdict
    import heapq
    
    # Use defaultdict to avoid key existence checks
    group_items = defaultdict(lambda: [0, 0])  # [quantity, total_value]
    player_totals = defaultdict(int)
    recent_drops_heap = []
    total_loot = 0
    drop_counter = 0
    
    # Get group minimum value config
    group_minimum_value = 500000
    only_include_items_over_minimum = False
    
    with get_db_session() as db_session:
        if group_id:
            try:
                config = db_session.query(GroupConfiguration).filter(
                    GroupConfiguration.group_id == group_id,
                    GroupConfiguration.config_key == "minimum_value_to_notify"
                ).first()
                if config:
                    group_minimum_value = int(config.config_value)
            except:
                pass
            
            try:
                config = db_session.query(GroupConfiguration).filter(
                    GroupConfiguration.group_id == group_id,
                    GroupConfiguration.config_key == "only_include_items_over_minimum"
                ).first()
                if config:
                    only_include_items_over_minimum = str(config.config_value).lower() in ("1", "true", "yes", "on")
            except:
                pass
        
        # Build the query with date range filter
        query = select(
            Drop.drop_id,
            Drop.player_id,
            Drop.item_id,
            Drop.quantity,
            Drop.value,
            Drop.date_added,
            Drop.npc_id
        ).where(
            and_(
                Drop.player_id.in_(player_ids),
                Drop.date_added >= start_time,
                Drop.date_added <= end_time,
                Drop.value.isnot(None),
                Drop.quantity.isnot(None),
                Drop.item_id.isnot(None),
                Drop.hidden != True,  # noqa: E712 — see get_drops_for_group_optimized
            )
        )
        
        # Add NPC filter if specified
        if npc_id:
            query = query.where(Drop.npc_id == npc_id)
        
        result = db_session.execute(query)
        all_drops = result.fetchall()
        
        print(f"[TimeframeDB] Found {len(all_drops)} drops between {start_time} and {end_time}")
        
        for drop in all_drops:
            drop_id, player_id, item_id, quantity, value, date_added, drop_npc_id = drop
            
            item_total_value = quantity * value
            
            # Check if we should only include items over minimum value
            if only_include_items_over_minimum and value < group_minimum_value:
                continue
            
            # Update group items
            group_items[str(item_id)][0] += quantity
            group_items[str(item_id)][1] += item_total_value
            
            # Update player totals
            player_totals[player_id] += item_total_value
            
            # Track recent high-value drops using heap
            if value >= group_minimum_value:
                date_str = date_added.isoformat() if isinstance(date_added, datetime) else str(date_added)
                
                # Use negative drop_id for max heap behavior (highest drop_id = most recent first)
                heap_key = -drop_id
                
                drop_data = {
                    'drop_id': drop_id,
                    'item_id': item_id,
                    'player_id': player_id,
                    'value': value,
                    'quantity': quantity,
                    'date_added': date_str,
                    'npc_id': drop_npc_id
                }
                
                drop_counter += 1
                heapq.heappush(recent_drops_heap, (heap_key, drop_counter, drop_data))
        
        # Convert defaultdicts to regular dicts with proper format
        group_items_formatted = {
            item_id: f"{values[0]},{values[1]}"
            for item_id, values in group_items.items()
        }
        player_totals_dict = dict(player_totals)
        total_loot = sum(player_totals.values())
        
        # Extract recent drops from heap (sorted by drop_id descending = most recent first)
        recent_drops = [drop[2] for drop in sorted(recent_drops_heap)]
    
    print(f"[TimeframeDB] Total loot: {total_loot:,}, unique items: {len(group_items_formatted)}, players with loot: {len(player_totals_dict)}")
    
    return group_items_formatted, player_totals_dict, recent_drops, total_loot


async def generate_timeframe_board(group_id: int = 0, wom_group_id: int = 0, 
                                  start_time: datetime = None, end_time: datetime = None, npc_id: int = None):
    """
    Generate a loot board for a specific timeframe and optionally for a specific NPC.
    Uses direct database queries for accurate timeframe results.
    
    :param bot: Instance of the interactions.Client bot object
    :param group_id: DropTracker GroupID. 0 expects a wom_group_id
    :param wom_group_id: WiseOldMan groupID. 0 expects a group_id
    :param start_time: Start datetime for the timeframe (inclusive)
    :param end_time: End datetime for the timeframe (inclusive)
    :param npc_id: Optional NPC ID to filter drops by
    :return: Path to the generated image
    """
    # Set default times if not provided
    if group_id == 1:
        group_id = 2
    if start_time is None:
        # Default to start of current day
        start_time = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    
    if end_time is None:
        # Default to current time
        end_time = datetime.now()
    
    # Get group information
    group = None
    if group_id != 0:  # We prioritize group_id here
        group = session.query(Group).filter(Group.group_id == group_id).first()
    elif wom_group_id != 0:
        group = session.query(Group).filter(Group.wom_id == wom_group_id).first()
    if (group_id != 0 or wom_group_id != 0) and not group:
        print("Cannot generate a lootboard, no group data was properly parsed..")
        return None
    elif (group_id == 0 and wom_group_id == 0):
        group_id = 1
    else:
        group_id = group.group_id
    
    # Get group configuration
    group_config = session.query(GroupConfiguration).filter(GroupConfiguration.group_id == group_id).all()
    config = {conf.config_key: conf.config_value for conf in group_config}
    
    # Get lootboard style and minimum value ("" and the legacy 0 sentinel both
    # mean "unset", matching the main board path above)
    loot_board_style = config_int(config.get('loot_board_type'), 1) or 1
    minimum_value = config_int(config.get('minimum_value_to_notify'), 2500000)
    
    # Load background image
    target_board = session.query(LootboardStyle).filter(LootboardStyle.id == loot_board_style).first()
    target_board = seasonal_style(session, config) or target_board
    local_url = target_board.local_url if target_board else "/store/droptracker/disc/lootboard/themes/bank-new-clean-dark.png"
    bg_img, draw = load_background_image(local_url)
    
    # Get dynamic color settings
    # Canonical key is use_dynamic_colors (what the web config editor writes);
    # use_dynamic_lootboard_colors is the legacy key this file used to read.
    use_dynamic_colors = config_truthy(
        config.get('use_dynamic_colors', config.get('use_dynamic_lootboard_colors')),
        default=True,
    )
    use_gp_colors = config_truthy(config.get('use_gp_colors'), default=True)
    
    # Member resolution comes from the group-association table (the same rule
    # the leaderboards apply) — the old WOM API round-trip added seconds of
    # latency and external API load for data we already have locally.
    from lootboard import timeframe as tf

    board_session = get_db_session()
    try:
        player_ids = tf.resolve_group_member_ids(board_session, group_id)
    finally:
        board_session.close()

    print(f"[TimeframeBoard] Generating board for {len(player_ids)} players from {start_time} to {end_time}")

    # Tiered data source: Redis daily hashes for recent day-aligned ranges
    # (~ms), the hourly rollup for older ranges (~50ms), and the raw drops
    # scan only for NPC-filtered requests (no aggregate carries an npc
    # dimension per item). classify_range raises ValueError with a
    # user-presentable message for impossible ranges.
    day_aligned = (
        (start_time.hour, start_time.minute, start_time.second) == (0, 0, 0)
        and (end_time.hour, end_time.minute, end_time.second) in ((0, 0, 0), (23, 59, 59))
    )
    if npc_id:
        group_items, player_totals, recent_drops, total_loot = await get_drops_for_timeframe_from_db(
            player_ids, start_time, end_time, group_id, npc_id
        )
    else:
        plan = tf.classify_range(start_time.date(), end_time.date())
        if plan.mode == "redis" and day_aligned:
            days = tf.daily_tokens(plan.start_day, plan.end_day)
            group_items, player_totals, recent_drops, total_loot = tf.fetch_timeframe_from_redis(
                redis_client.client, player_ids, days
            )
            print(f"[TimeframeBoard] Redis fast path: {len(days)} day(s), {len(group_items)} items")
        else:
            board_session = get_db_session()
            try:
                missing = tf.missing_rollup_partitions(
                    board_session, tf.month_partitions(plan.start_day, plan.end_day)
                )
                if missing:
                    raise ValueError(
                        "Loot data for "
                        + ", ".join(f"{p // 100}-{p % 100:02d}" for p in missing)
                        + " is still being backfilled — try a more recent range."
                    )
                group_items, player_totals, recent_drops, total_loot = tf.fetch_timeframe_from_hourly(
                    board_session, player_ids, plan.start_day, plan.end_day
                )
            finally:
                board_session.close()
            print(f"[TimeframeBoard] Hourly rollup path: {len(group_items)} items")

    print(f"[TimeframeBoard] Got {len(recent_drops)} recent drops, total loot: {total_loot:,}")
    
    # Save recent drops JSON
    try:
        _ensure_public_dir(f"/store/droptracker/disc/static/assets/img/clans/{group_id}")
        with open(f"/store/droptracker/disc/static/assets/img/clans/{group_id}/recent_drops.json", "w") as f:
            json.dump(recent_drops, f)
    except Exception as e:
        print(f"Warning: Could not save recent_drops.json: {e}")
    
    # Draw elements on the background image
    bg_img = await draw_drops_on_image(bg_img, draw, group_items, group_id, dynamic_colors=use_dynamic_colors, use_gp=use_gp_colors)
    
    # Create a timeframe string for the header (the group's language: the
    # whole server reads the board).
    try:
        board_loc = group_locale(session, int(group_id))
    except Exception:
        board_loc = "en"
    if npc_id:
        npc = session.query(NpcList).filter(NpcList.npc_id == npc_id).first()
        npc_name = npc.npc_name if npc else f"Unknown NPC ({npc_id})"
        timeframe_str = tr("{start} to {end} - {npc}", board_loc,
                           start=start_time.strftime('%Y-%m-%d %H:%M'),
                           end=end_time.strftime('%Y-%m-%d %H:%M'), npc=npc_name)
    else:
        timeframe_str = tr("{start} to {end}", board_loc,
                           start=start_time.strftime('%Y-%m-%d %H:%M'),
                           end=end_time.strftime('%Y-%m-%d %H:%M'))
    
    # Draw headers with custom timeframe string
    bg_img = await draw_headers(group_id, total_loot, bg_img, draw, timeframe_str, 
                               dynamic_colors=use_dynamic_colors, use_gp=use_gp_colors, loc=board_loc)
    
    # Draw recent drops and leaderboard
    bg_img = await draw_recent_drops(bg_img, draw, recent_drops, min_value=minimum_value, 
                                    dynamic_colors=use_dynamic_colors, use_gp=use_gp_colors)
    bg_img = await draw_leaderboard(bg_img, draw, player_totals, dynamic_colors=use_dynamic_colors, use_gp=use_gp_colors,
                                    loc=board_loc)
    
    # Save the image with a custom filename
    timeframe_id = f"{start_time.strftime('%Y%m%d%H%M')}-{end_time.strftime('%Y%m%d%H%M')}"
    if npc_id:
        timeframe_id += f"-npc{npc_id}"
    
    image_path = save_image(bg_img, group_id, timeframe_id)
    return image_path

def generate_time_partitions(start_time, end_time, granularity):
    """
    Generate a list of time partition strings between start_time and end_time
    based on the specified granularity.
    """
    partitions = []
    current_time = start_time
    
    if granularity == "monthly":
        # Generate monthly partitions (YYYYMM)
        while current_time <= end_time:
            partition = current_time.strftime('%Y%m')
            if partition not in partitions:
                partitions.append(partition)
            # Move to next month
            if current_time.month == 12:
                current_time = current_time.replace(year=current_time.year + 1, month=1)
            else:
                current_time = current_time.replace(month=current_time.month + 1)
    
    elif granularity == "daily":
        # Generate daily partitions (YYYYMMDD)
        while current_time <= end_time:
            partition = current_time.strftime('%Y%m%d')
            if partition not in partitions:
                partitions.append(partition)
            # Move to next day
            current_time = current_time + timedelta(days=1)
    
    elif granularity == "hourly":
        # Generate hourly partitions (YYYYMMDDHH)
        while current_time <= end_time:
            partition = current_time.strftime('%Y%m%d%H')
            if partition not in partitions:
                partitions.append(partition)
            # Move to next hour
            current_time = current_time + timedelta(hours=1)
    
    else:  # minute
        # Generate minute partitions (YYYYMMDDHHMM)
        while current_time <= end_time:
            partition = current_time.strftime('%Y%m%d%H%M')
            if partition not in partitions:
                partitions.append(partition)
            # Move to next minute
            current_time = current_time + timedelta(minutes=1)
    
    return partitions

async def get_drops_for_timeframe(player_ids, time_partitions, granularity, npc_id=None):
    """
    Returns the drops stored in redis cache for the specific list of player_ids
    across multiple time partitions, optionally filtered by NPC.
    """
    group_items = {}
    recent_drops = []
    total_loot = 0
    player_totals = {}
    
    # Determine Redis key prefix based on granularity
    if granularity == "monthly":
        prefix = ""  # Monthly has no prefix
    elif granularity == "daily":
        prefix = "daily"
    elif granularity == "hourly":
        prefix = "hourly"
    else:
        prefix = "minute"
    
    async def process_player(player_id):
        nonlocal total_loot
        player_total = 0
        for partition in time_partitions:
            # Construct Redis keys based on granularity
            if prefix:
                total_items_key = f"player:{player_id}:{prefix}:{partition}:items"
                recent_items_key = f"player:{player_id}:{prefix}:{partition}:recent_items"
                loot_key = f"player:{player_id}:{prefix}:{partition}:total_loot"
                
                # If filtering by NPC, use the NPC-specific keys
                if npc_id:
                    total_items_key = f"player:{player_id}:{prefix}:{partition}:npc_items:{npc_id}"
            else:
                # Monthly format
                total_items_key = f"player:{player_id}:{partition}:total_items"
                recent_items_key = f"player:{player_id}:{partition}:recent_items"
                loot_key = f"player:{player_id}:{partition}:total_loot"
                
                # If filtering by NPC, we need to check NPC totals
                if npc_id:
                    npc_key = f"player:{player_id}:{partition}:npc_totals"
                    npc_value = redis_client.client.hget(npc_key, str(npc_id))
                    if npc_value:
                        player_total += int(npc_value.decode('utf-8'))
                    continue  # Skip item processing for monthly NPC filtering
            
            # Get total items
            total_items = redis_client.client.hgetall(total_items_key)
            
            for key, value in total_items.items():
                key = key.decode('utf-8')
                value = value.decode('utf-8')
                try:
                    quantity, total_value = map(int, value.split(','))
                except ValueError:
                    continue
                
                if key in group_items:
                    existing_quantity, existing_value = map(int, group_items[key].split(','))
                    new_quantity = existing_quantity + quantity
                    new_total_value = existing_value + total_value
                    group_items[key] = f"{new_quantity},{new_total_value}"
                else:
                    group_items[key] = f"{quantity},{total_value}"
            
            # Get player total for this partition
            if not npc_id or prefix:  # Skip for monthly NPC filtering
                partition_total = redis_client.client.get(loot_key)
                if partition_total:
                    partition_total = int(partition_total.decode('utf-8'))
                    if npc_id and prefix:
                        # For time-based NPC filtering, we need to check if this total is for our NPC
                        npc_key = f"player:{player_id}:{prefix}:{partition}:npcs"
                        npc_value = redis_client.client.hget(npc_key, str(npc_id))
                        if npc_value:
                            player_total += int(npc_value.decode('utf-8'))
                    else:
                        player_total += partition_total
            
            # Get recent items
            if not npc_id:  # Only process recent items if not filtering by NPC
                recent_items_raw = redis_client.client.lrange(recent_items_key, 0, -1)
                for item in recent_items_raw:
                    item_data = json.loads(item.decode('utf-8'))
                    # Add to recent drops if not already present
                    if not any(drop['drop_id'] == item_data['drop_id'] for drop in recent_drops):
                        recent_drops.append(item_data)
                        
        if player_total > 0:
            print(f"Player {player_id} total:", player_total)
        return player_id, player_total, []  # Empty list for recent items as we process them separately
    
    # Process all players concurrently
    tasks = [process_player(player_id) for player_id in player_ids]
    results = await asyncio.gather(*tasks)
    
    # Process results
    for player_id, player_total, _ in results:
        if player_total > 0:
            player_totals[player_id] = player_total
            total_loot += player_total
    
    # Sort recent drops by date (newest first)
    recent_drops.sort(key=lambda x: x['date_added'], reverse=True)
    
    # Limit to most recent 10 drops
    recent_drops = recent_drops[:10]
    
    return group_items, player_totals, recent_drops, total_loot
