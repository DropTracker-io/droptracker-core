"""
Database Operations Module

This module provides comprehensive database operations for the DropTracker application.
It handles all database interactions including user management, drop tracking, group
operations, and data synchronization with external services.

Key Features:
- Drop insertion and validation
- User and group management
- Wise Old Man integration
- Redis caching operations
- Notification queue management
- Database session management

Classes:
    DatabaseOperations: Main class for all database operations

Author: DropTracker Team
"""

import json
from db import (
    GroupPatreon, GroupWomAssociation, NotifiedSubmission, Session, User, Group, Guild, Player, Drop, 
    UserConfiguration, session, XenforoSession, ItemList, GroupConfiguration, 
    GroupEmbed, Field as EmbField, NpcList, NotificationQueue, user_group_association, models
)
from dotenv import load_dotenv
from sqlalchemy.dialects import mysql 
from sqlalchemy import func, text
from sqlalchemy.orm import joinedload
import interactions
from interactions import Embed
import os
import time
import asyncio
from datetime import datetime, timedelta

# from db.xf.recent_submissions import create_xenforo_entry
# from utils.ranking.npc_ranker import check_npc_rank_change_from_drop
# from utils.ranking.rank_checker import check_rank_change_from_drop
from utils.embeds import get_global_drop_embed
from utils.app_emojis import emoji as app_emoji
from utils.download import download_player_image
from utils.format import better_spelling, normalize_player_display_equivalence
from utils.site_urls import player_link
from utils.wiseoldman import fetch_group_members, check_user_by_id, check_user_by_username, _group_member_count as _wom_group_member_count
from utils import group_config
from utils.redis import RedisClient, calculate_rank_amongst_groups, get_true_player_total
from utils.format import format_number, get_extension_from_content_type, parse_redis_data, parse_stored_sheet, replace_placeholders
#from utils.sheets.sheet_manager import SheetManager
#rom utils.semantic_check import check_drop as verify_item_real
#from db.item_validator import check_item_against_monster
import pymysql
from utils.redis import calculate_clan_overall_rank, calculate_global_overall_rank
from db.app_logger import AppLogger

load_dotenv()

insertion_lock = asyncio.Lock()

#sheets = SheetManager()

app_logger = AppLogger()

MAX_DROP_QUEUE_LENGTH = os.getenv("QUEUE_LENGTH")

redis_client = RedisClient()

global_footer = os.getenv('DISCORD_MESSAGE_FOOTER')

# Use a dictionary for efficient lookups
player_obj_cache = {}

class DatabaseOperations:
    """
    Main class for handling all database operations in the DropTracker system.
    
    This class provides methods for creating, updating, and managing database entities
    including users, players, groups, drops, and notifications. It also handles
    integration with external services like Wise Old Man and Redis caching.
    
    Attributes:
        drop_queue (list): Queue for batching drop insertions for performance
    """
    
    def __init__(self) -> None:
        """
        Initialize a new DatabaseOperations instance.
        
        Sets up the drop queue for batching database operations.
        """
        self.drop_queue = []
        pass

    async def create_drop_object(self, item_id, player_id, date_received, npc_id, value, quantity, image_url: str = "", authed: bool = False,
                                attachment_url: str = "", attachment_type: str = "", add_to_queue: bool = True, used_api: bool = False, unique_id: str = None, existing_session=None, model_class=None,
                                source: str = None, kill_count: int = None):
        """
        Create a drop object and optionally add it to the processing queue.
        
        This method creates a new Drop database entry with the provided information,
        handles image processing if attachments are provided, and can optionally
        add the drop to a queue for batch processing.
        
        Args:
            item_id (int): ID of the item that was dropped
            player_id (int): ID of the player who received the drop
            date_received (datetime|str): When the drop was received
            npc_id (int): ID of the NPC that dropped the item
            value (int): Grand Exchange value of the drop in GP
            quantity (int): Number of items dropped
            image_url (str, optional): URL to image of the drop. Defaults to "".
            authed (bool, optional): Whether the drop is authenticated. Defaults to False.
            attachment_url (str, optional): URL to attachment for processing. Defaults to "".
            attachment_type (str, optional): Type of attachment processing. Defaults to "".
            add_to_queue (bool, optional): Whether to add to processing queue. Defaults to True.
            used_api (bool, optional): Whether drop was submitted via API. Defaults to False.
            unique_id (str, optional): Unique identifier for deduplication. Defaults to None.
            existing_session (Session, optional): Database session to use. Defaults to None.
            kill_count (int, optional): Kill count at the time of the drop, already
                normalized by the caller (None when the plugin reported none).

        Returns:
            Drop: The created Drop object
            
        Note:
            If attachment_url is provided, the method will attempt to download and process
            the image. The method handles various attachment types including direct downloads
            and Discord attachments.
        """
        db_session = session
        use_external_session = existing_session is not None
        if use_external_session:
            db_session = existing_session
        #print("Create_drop_object called")
        if isinstance(date_received, datetime):
            # Keep datetime objects as datetime so in-memory consumers (Redis updates)
            # can safely use datetime methods before the outer transaction commits.
            date_received_value = date_received
        else:
            date_received_value = date_received
        if attachment_url and attachment_type:
            # Don't re-download if the image was already downloaded and processed
            if attachment_type == "downloaded":
                # Image was already downloaded, use the provided image_url directly
                # The image_url should already be set from the original download
                pass
            else:
                # Names only feed the download's file path, so they are read
                # here rather than on every drop.
                item = db_session.query(ItemList).filter(ItemList.item_id==item_id).first()
                item_name = item.item_name if item else "Unknown"
                npc = db_session.query(NpcList).filter(NpcList.npc_id==npc_id).first()
                npc_name = npc.npc_name if npc else "Unknown"
                # Download the image from the attachment URL
                player = db_session.query(Player).filter(Player.player_id == player_id).first()
                if not player:
                    #print(f"Player not found for drop {item_name} {npc_name} {player_id}")
                    return None
                try:
                    # Convert content type to proper file extension
                    file_extension = get_extension_from_content_type(attachment_type)
                    # Always self-host the screenshot, whatever the drop is
                    # worth — parity with the API path, which downloads every
                    # uploaded image at intake. The old dt_min_value_for_image
                    # gate left low-value non-API drops holding the raw (and
                    # expiring) Discord CDN URL, which the notification sender
                    # can't attach — screenshots silently vanished from those
                    # embeds (reported 2026-07-15).
                    download_path, image_url = await download_player_image("drop", item_name, player, attachment_url, file_extension, 0, item_name, npc_name)
                    if download_path is None or image_url is None:
                        # Download failed — keep the remote URL so the sender's
                        # remote-fetch fallback still has something to show.
                        image_url = attachment_url or ""
                except Exception as e:
                    #print(f"Error downloading player image for {item_name} from {npc_name}: {type(e).__name__}: {e}")
                    import traceback
                    traceback.print_exc()
                    image_url = ""
        else:
            image_url = image_url or ""
        # Initialize image URL with the provided one

        # Create the drop object using the provided model class (default: Drop)
        drop_model = model_class if model_class is not None else Drop
        newdrop = drop_model(item_id=item_id,
                    player_id=player_id,
                    date_added=date_received_value,
                    date_updated=date_received_value,
                    npc_id=npc_id,
                    value=value,
                    quantity=quantity,
                    authed=authed,
                    image_url=image_url,
                    used_api=used_api,
                    unique_id=unique_id)
        # Derive the partition from the row's OWN date rather than letting the
        # column default fire at INSERT time. They only differ when a row is
        # written late — and that is exactly the month-boundary case, where the
        # column default would file a 31st-of-the-month drop under the new
        # month while date_added says otherwise, leaving the two disagreeing.
        if hasattr(newdrop, "partition") and date_received_value is not None:
            newdrop.partition = (
                date_received_value.year * 100 + date_received_value.month
            )
        # Intake-path marker ('manual' for website submissions). Only the main
        # Drop model carries the column; seasonal manual drops can't occur
        # (the /manual-submit route is main-world only).
        if source and hasattr(drop_model, "source"):
            newdrop.source = source
        # Kill count at the time of the drop (web76a). Already normalized by the
        # caller — None when the plugin didn't report one. Same model guard as
        # `source`: only the main Drop model has the column.
        if kill_count is not None and hasattr(drop_model, "kill_count"):
            newdrop.kill_count = kill_count

        try:
            # Add the drop to the session and persist enough to generate drop_id.
            # If an external session is in use, keep transaction ownership with the caller.
            db_session.add(newdrop)
            if use_external_session:
                db_session.flush()
            else:
                db_session.commit()
        except Exception as e:
            db_session.rollback()
            print(f"Error committing new drop to the database: {e}")
            return None
        return newdrop

    async def create_user(self, auth_token, discord_id: str, username: str, ctx = None) -> User:
        """
        Create a new user in the database.
        
        Creates a new User entry with the provided Discord information and authentication token.
        The user can optionally be associated with an OSRS username.
        
        Args:
            auth_token (str): 16-character authentication token for API access
            discord_id (str): Discord user ID
            username (str): OSRS username (can be None)
            ctx (Context, optional): Discord command context for additional info. Defaults to None.
            
        Returns:
            User: The created User object
            
        Note:
            This method commits the database session automatically after creating the user.
        """
        new_user = User(discord_id=str(discord_id), auth_token=str(auth_token), username=str(username))
        try:
            session.add(new_user)
            session.commit()
            app_logger.log(log_type="new", data=f"{username} has been created with Discord ID {discord_id}", app_name="core", description="create_user")
            if ctx:
                return await ctx.send(f"Your Discord account has been successfully registered in the DropTracker database!\n" +
                                "You must now use `/claim-rsn` in order to claim ownership of your accounts.")
            default_config = session.query(UserConfiguration).filter(UserConfiguration.user_id == 1).all()
    ## grab the default configuration options from the database
            if new_user:
                user = new_user
            if not user:
                user = session.query(User).filter(User.discord_id == discord_id).first()

            new_config = []
            for option in default_config:
                option_value = option.config_value
                default_option = UserConfiguration(
                    user_id=user.user_id,
                    config_key=option.config_key,
                    config_value=option_value,
                    updated_at=datetime.now()
                )
                new_config.append(default_option)
            try:
                session.add_all(new_config)
                session.commit()
                return new_user
            except Exception as e:
                session.rollback()
            # The Registered / Unregistered roles follow claimed RSNs via the
            # webhook bot's role sync (services/discord_roles.py); nudge it.
            from services.discord_roles import request_sync
            request_sync()
            # xf_user = await xf_api.try_create_xf_user(discord_id=str(discord_id),
            #                                 username=username,
            #                                 auth_key=str(auth_token))
            # if xf_user:
            #     user.xf_user_id = xf_user['user_id']
        except Exception as e:
            session.rollback()
            app_logger.log(log_type="error", data=f"Couldn't create a new user with Discord ID {discord_id}: {e}", app_name="core", description="create_user")
            if ctx:
                return await ctx.send(f"`You don't have a valid account registered, " +
                            "and an error occurred trying to create one. \n" +
                            "Try again later, perhaps.`:" + e, ephemeral=True)
            if new_user:
                app_logger.log(log_type="new", data=f"{new_user.username} has been created with Discord ID {discord_id}", app_name="core", description="create_user")
                return new_user
            else:
                return None

    async def assign_rsn(user: User, player: Player):
        """
        Assign a player (RSN) to a user account.
        
        Creates the association between a Discord user and an OSRS player account.
        This allows the user to track drops and participate in group activities.
        
        Args:
            user (User): The User object to associate the player with
            player (Player): The Player object to associate with the user
            
        Note:
            This method commits the database session automatically after creating the association.
        """
        try:
            if not player.wom_id:
                return
            if player.user and player.user != user:
                """ 
                    Only allow the change if the player isn't already claimed.
                """
                app_logger.log(log_type="error", data=f"{user.username} tried to claim a rs account that was already associated with {player.user.username}'s account", app_name="core", description="assign_rsn")
                return False
            else:
                player.user = user
                session.commit()
                app_logger.log(log_type="access", data=f"{player.player_name} has been associated with {user.discord_id}", app_name="core", description="assign_rsn")
        except Exception as e:
            session.rollback()
            app_logger.log(log_type="error", data=f"Couldn't associate {player.player_name} with {user.discord_id}: {e}", app_name="core", description="assign_rsn")
            return False
        finally:
            return True
        
    async def get_group_embed(self, embed_type: str, group_id: int, locale: str = "en"):
        """
        Retrieve a custom embed configuration for a specific group and embed type.
        
        Gets the configured embed template for a group, which can be customized
        for different types of notifications and displays. Falls back to default
        group (ID 1) configuration if no custom embed is found.
        
        Note: It is expected that verification against whether the group can use custom 
        embeds has already been completed before calling this method.

        Args:
            embed_type (str): Type of embed ("lb", "drop", "ca", "clog", "pb")
                - "lb": Lootboard/leaderboard embeds
                - "drop": Drop notification embeds  
                - "ca": Combat achievement embeds
                - "clog": Collection log embeds
                - "pb": Personal best embeds
            group_id (int): ID of the group to get embed configuration for
            
        Returns:
            Embed: Discord embed object with the group's custom configuration,
                   or default embed if no custom configuration exists
                   
        Note:
            This method handles placeholder replacement and field configuration
            based on the group's embed settings stored in the database.
        """
        try:
            # Short-lived session: this is a pure read, and on the module-global
            # scoped session its autobegun transaction was never ended — in the
            # core bot it sat idle in innodb_trx between lootboard cycles.
            with Session() as db_session:
                stored_embed = db_session.query(GroupEmbed).filter(GroupEmbed.group_id == group_id,
                                                                GroupEmbed.embed_type == embed_type).first()
                if not stored_embed:
                    #print("No embed found for group", group_id, "and embed_type", embed_type)
                    stored_embed = db_session.query(GroupEmbed).filter(GroupEmbed.group_id == 1,
                                                                    GroupEmbed.embed_type == embed_type).first()
                if stored_embed:
                    # Only the template group's design is a default, so only its
                    # text is translated (by exact English, placeholders kept for
                    # replace_placeholders). A group's own design goes out as written.
                    from utils.i18n import tr_default

                    is_default = stored_embed.group_id == 1

                    def _t(text):
                        return tr_default(text, locale) if is_default and text else text

                    # `url` is what makes the title clickable — markdown in a
                    # title never renders. replace_placeholders resolves any
                    # placeholders in it and falls back to the wiki auto-link
                    # when it is NULL.
                    embed = Embed(title=_t(stored_embed.title),
                                  url=stored_embed.url or None,
                                  description=_t(stored_embed.description),
                                  color=stored_embed.color)
                    current_time = datetime.now()
                    if stored_embed.timestamp:
                        embed.timestamp = current_time.timestamp()

                    embed.set_thumbnail(url=stored_embed.thumbnail)
                    # The template's "Large image URL", usually {image_url}:
                    # replace_placeholders fills it and the sender points it at
                    # the uploaded screenshot, so it shows inside the embed.
                    # Never copied here before, so both did nothing (#289).
                    if stored_embed.image:
                        embed.set_image(url=stored_embed.image)
                    embed.set_footer(global_footer)
                    fields = db_session.query(EmbField).filter(EmbField.embed_id == stored_embed.embed_id).all()
                    current_time = datetime.now()
                    refresh_time = current_time + timedelta(minutes=10)
                    refresh_unix = int(refresh_time.timestamp())
                    if fields:
                        for field in fields:
                            field_name = str(field.field_name)
                            field_value = str(field.field_value)
                            field_name.replace("{next_refresh}", f"<t:{refresh_unix}:R>")
                            field_value.replace("{next_refresh}", f"<t:{refresh_unix}:R>")
                            embed.add_field(name=_t(field_name),
                                            value=_t(field.field_value),
                                            inline=field.inline)
                    return embed
                else:
                    print("No embed found")
                    return None
        except Exception as e:
            app_logger.log(log_type="error", data=f"An error occurred trying to create a {embed_type} embed for group {group_id}: {e}", app_name="core", description="get_group_embed")
    
    async def create_notification(self, notification_type, player_id, data, group_id=None):
        """
        Create a notification queue entry.
        
        Adds a new entry to the notification queue for a specific player and group.
        The notification can be for a drop, achievement, or other event.
        
        Args:
            notification_type (str): Type of notification ("drop", "achievement", "other")
            player_id (int): ID of the player to notify
            data (dict): Additional data for the notification (e.g. drop details)
            group_id (int, optional): ID of the group to notify. Defaults to None.
        """
        notification = NotificationQueue(
            notification_type=notification_type,
            player_id=player_id,
            data=json.dumps(data),
            group_id=group_id,
            status='pending'
        )
        session.add(notification)
        session.commit()
        return notification.id
    
    async def create_player(self, player_name, account_hash) -> Player:
        """
        Create a player without Discord-specific functionality.
        
        Creates a new Player entry in the database with the provided OSRS username
        and account hash. Checks if the player already exists based on WOM ID or account hash.
        
        Args:
            player_name (str): OSRS username
            account_hash (str): Unique hash identifier for the OSRS account

        Returns:
            Player: The created Player object

        Note:
            This method creates a new player entry in the database and adds it to the session.
            It also creates a new player notification entry.    
        """
        account_hash = str(account_hash)

        try:
            # WOM is authoritative for RSN -> WOM ID; always resolve identity via WOM first.
            wom_player, resolved_name, wom_player_id, log_slots = await check_user_by_username(player_name)

            if not wom_player or wom_player_id in (None, "", 0):
                return None

            try:
                expected_wom_id = int(wom_player_id)
            except (TypeError, ValueError):
                return None

            canonical_name = str(resolved_name or player_name)
            canonical_is_wom = bool(resolved_name)
            player = session.query(Player).filter(Player.wom_id == expected_wom_id).first()
            if not player:
                # Legacy fallback rows can still exist by hash/name; reconcile those.
                player = session.query(Player).filter(Player.account_hash == account_hash).first()
            if not player:
                player = session.query(Player).filter(
                    Player.player_name == player_name, Player.world == "main").first()

            if player is not None:
                changed = False
                old_name = player.player_name
                if int(player.wom_id or 0) != expected_wom_id:
                    player.wom_id = expected_wom_id
                    changed = True
                # A case-only correction ("deadcllck" -> "DEADCLlCK") must be
                # adopted; the folded comparison here used to call it "the same
                # name" and drop it (ticket #441). The rename NOTIFICATION below
                # deliberately keeps the folded comparison -- restoring a
                # spelling is not a rename and must not be announced as one.
                restored = better_spelling(
                    player.player_name, canonical_name, authoritative=canonical_is_wom)
                if restored is not None:
                    player.player_name = restored
                    changed = True
                if log_slots is not None and int(log_slots) >= 0 and int(player.log_slots or 0) != int(log_slots):
                    player.log_slots = int(log_slots)
                    changed = True
                wom_ehb = wom_player.get("ehb") if isinstance(wom_player, dict) else None
                if wom_ehb is not None and (player.ehb is None or float(player.ehb) != float(wom_ehb)):
                    player.ehb = float(wom_ehb)
                    changed = True
                if account_hash and not player.account_hash:
                    player.account_hash = account_hash
                    changed = True
                if changed:
                    session.commit()
                    if old_name and normalize_player_display_equivalence(old_name) != normalize_player_display_equivalence(player.player_name):
                        notification_data = {
                            "player_name": player.player_name,
                            "player_id": player.player_id,
                            "old_name": old_name,
                        }
                        await self.create_notification("name_change", player.player_id, notification_data)
            else:
                total_level = wom_player.get("total_level", 0) if isinstance(wom_player, dict) else 0

                new_player = Player(
                    wom_id=expected_wom_id,
                    player_name=canonical_name,
                    account_hash=account_hash,
                    total_level=total_level,
                    log_slots=log_slots if log_slots is not None else 0,
                    ehb=wom_player.get("ehb") if isinstance(wom_player, dict) else None,
                )
                session.add(new_player)
                session.commit()

                app_logger.log(
                    log_type="access",
                    data=f"{canonical_name} has been created with ID {new_player.player_id} (hash: {account_hash}) ",
                    app_name="core",
                    description="create_player",
                )

                # Create new player notification
                notification_data = {"player_name": canonical_name}
                await self.create_notification("new_player", new_player.player_id, notification_data)

                return new_player
        except Exception as e:
            app_logger.log(log_type="error", data=f"Error creating player: {e}", app_name="core", description="create_player")
            return None

        return player
    
    async def process_drop(self, drop_data, message_id=None, message_logger=None):
        """Process a drop submission and create notification entries if needed.
        
        Creates a new Drop entry in the database with the provided drop data.
        Processes the drop image if provided and creates notifications for the drop.
        
        Args:
            drop_data (dict): Drop data including item name, NPC name, value, quantity, etc.
            message_id (int, optional): Discord message ID. Defaults to None.
            message_logger (Logger, optional): Logger for message processing. Defaults to None.
        """
        # Extract drop data from the dictionary
        npc_name = drop_data.get('npc_name')
        item_name = drop_data.get('item_name')
        value = drop_data.get('value')
        item_id = drop_data.get('item_id')
        quantity = drop_data.get('quantity')
        auth_key = drop_data.get('auth_key')
        player_name = drop_data.get('player_name')
        account_hash = drop_data.get('account_hash')
        attachment_url = drop_data.get('attachment_url')
        attachment_type = drop_data.get('attachment_type')
        
        player_name = str(player_name).strip()
        account_hash = str(account_hash)
        
        # Get or create player
        player = session.query(Player).filter(Player.player_name.ilike(player_name)).first()
        if not player:
            player = await self.create_player(player_name, account_hash)
            if not player:
                return None
        
        player_id = player.player_id
        
        # Check NPC exists
        npc = session.query(NpcList).filter(NpcList.npc_name == npc_name).first()
        if not npc:
            # Create notification for new NPC
            notification_data = {
                'npc_name': npc_name,
                'player_name': player_name,
                'item_name': item_name,
                'value': value
            }
            
            await self.create_notification('new_npc', player_id, notification_data)
            return None
        
        npc_id = npc.npc_id
        
        # Check item exists
        item = session.query(ItemList).filter(ItemList.item_id == item_id).first()
        if not item:
            # Create notification for new item
            notification_data = {
                'item_name': item_name,
                'player_name': player_name,
                'item_id': item_id,
                'npc_name': npc_name,
                'value': value
            }
            
            await self.create_notification('new_item', player_id, notification_data)
            return None
        
        # Create the drop entry
        drop_value = int(value) * int(quantity)
        
        # Create the drop in the database
        drop = Drop(
            player_id=player_id,
            npc_id=npc_id,
            npc_name=npc_name,
            item_id=item_id,
            item_name=item_name,
            value=value,
            quantity=quantity,
            date_added=datetime.now()
        )
        
        session.add(drop)
        session.commit()
        
        # Process image if provided
        if attachment_url and attachment_type:
            try:
                # Set up the file extension and file name
                print(f"Debug - attachment_type: '{attachment_type}'")
                file_extension = get_extension_from_content_type(attachment_type)
                print(f"Debug - file_extension after conversion: '{file_extension}'")
                file_name = f"{item_id}_{npc_id}_{drop.drop_id}"
                
                if (value * quantity) > 50000:
                    dl_path, external_url = await download_player_image(
                        submission_type="drop",
                        file_name=str(file_name),
                        player=player,
                        attachment_url=str(attachment_url),
                        file_extension=str(file_extension),
                        entry_id=str(drop.drop_id),
                        entry_name=str(item_id),
                        npc_name=str(npc_id)
                    )
                
                    # Update the image URL in the drop entry
                    drop.image_url = external_url
                    session.commit()
            except Exception as e:
                app_logger.log(log_type="error", data=f"Couldn't download image: {e}", app_name="core", description="process_drop")
        
        # Get player groups
        player_groups = session.query(Group).join(
            user_group_association,
            (user_group_association.c.group_id == Group.group_id) &
            (user_group_association.c.player_id == player_id)
        ).all()
        
        # Create notifications for each group if the drop meets criteria
        for group in player_groups:
            group_id = group.group_id
            
            # Skip global group (ID 2)
            if group_id == 2:
                continue
                
            # Check if drop meets minimum value for notification
            min_value_config = session.query(GroupConfiguration).filter(
                GroupConfiguration.group_id == group_id,
                GroupConfiguration.config_key == 'min_value_to_notify'
            ).first()
            should_send_stacks = session.query(GroupConfiguration).filter(
                GroupConfiguration.group_id == group_id,
                GroupConfiguration.config_key == 'send_stacks_of_items'
            ).first()
            send_stacks = False
            if should_send_stacks:
                if should_send_stacks.config_value == '1' or should_send_stacks.config_value == 'true':
                    send_stacks = True
            
            min_value_to_notify = 1000000  # Default
            if min_value_config:
                min_value_to_notify = int(min_value_config.config_value)
            
            if int(value) >= min_value_to_notify or (send_stacks == True and int(drop_value) > min_value_to_notify):
                notification_data = {
                    'drop_id': drop.drop_id,
                    'item_name': item_name,
                    'npc_name': npc_name,
                    'value': value,
                    'quantity': quantity,
                    'total_value': drop_value,
                    'player_name': player_name,
                    'player_id': player_id,
                    'image_url': drop.image_url,
                    'attachment_type': attachment_type
                }
                
                await self.create_notification('drop', player_id, notification_data, group_id)
        
        return drop

def resolve_player_for_display(db_session, player_name: str, player_id = None):
    """Find the Player row behind a notification payload's (name, id) pair.

    Resolution order is id, exact name, then OSRS display equivalence. The last
    step matters: the RuneLite plugin submits the RSN exactly as the game
    spells it (``Beast_Owned``) while we store WOM's canonical form, which
    folds ``_`` and ``-`` to spaces (``Beast Owned``). ``utf8mb4_general_ci``
    does not treat those as equal, so a strict name match misses for every
    player whose RSN contains an underscore or a hyphen.

    Returns None when nothing matches -- callers must not assume a row.
    """
    if player_id is not None:
        try:
            pid = int(player_id)
        except (TypeError, ValueError):
            pid = None
        if pid is not None:
            player = db_session.query(Player).filter(Player.player_id == pid).first()
            if player:
                return player

    if not player_name:
        return None

    player = db_session.query(Player).filter(Player.player_name == player_name).first()
    if player:
        return player

    # WOM's spelling is the folded one, so try it directly before falling back
    # to the scan below -- this hits the index and catches every case we have
    # actually observed.
    folded = str(player_name).replace("_", " ").replace("-", " ")
    if folded != player_name:
        player = db_session.query(Player).filter(Player.player_name == folded).first()
        if player:
            return player

    # Last resort, and the only branch that also covers the reverse direction
    # (a stored ``Itz_Baal`` from WOM group import vs a submitted ``Itz Baal``).
    #
    # Matched against the generated ``player_name_norm`` column (web100a), not
    # by wrapping ``player_name`` in the same functions: that form could not
    # use an index and scanned all ~22k rows every time, which is the single
    # hottest query in the fleet -- 64% of the webhook consumer's wall-clock,
    # because this branch is reached for every name that resolves to nothing
    # (every unregistered raid participant) once per group.
    #
    # ``order_by(player_id)`` is load-bearing rather than cosmetic. There are
    # ~23 sets of duplicate rows that normalize to the same key (the wom_temp
    # identity ghosts, e.g. two ``Brondt``). They were already ambiguous here,
    # but the winner used to fall out of scan order; pinning it to the lowest
    # id makes the choice stable across restarts and index changes, and picks
    # the original account over the later stub.
    normalized = normalize_player_display_equivalence(player_name)
    if not normalized:
        return None
    return (
        db_session.query(Player)
        .filter(Player.player_name_norm == normalized)
        .order_by(Player.player_id)
        .first()
    )


def resolve_upload_player(db_session, processed_data: dict):
    """Find the Player row an intake transport should file a screenshot under.

    Both API transports (``api/routes/webhook.py`` and
    ``workers/webhook_consumer.py``) save the uploaded screenshot BEFORE the
    processor runs, so they have to resolve the player themselves -- and they
    did it with ``Player.player_name == <submitted name>``. That misses for
    every player whose stored spelling differs from the game's: WOM group
    import keeps WOM's ``displayName`` (``ZE_ET``, ``Aff_ma_tits``) where the
    plugin sends ``ZE ET``; the submission path stores WOM's folded username
    (``Beast Owned``) where the plugin sends ``Beast_Owned``; and an RSN change
    the hourly sync has not caught yet matches nothing at all. On a miss the
    transport skipped the save, unlinked the temp file, and let the row and the
    notification go out without a picture. For a group with
    ``only_send_messages_with_images`` that meant no post at all, plus a
    "please enable screenshots" notice to a plugin that had them on. In the
    week to 2026-09-08 about fifteen players lost every screenshot this way
    (ticket #430); the processor itself was never affected, since it resolves
    by account hash.

    Resolution order: ``acc_hash`` -- the one key that cannot be spelled two
    ways -- then the display-equivalence walk in
    :func:`resolve_player_for_display`. ``download_image`` files the upload
    under ``wom_id`` and silently returns None without one, so when the two
    keys land on different rows (the wom_temp identity ghosts) a row that has
    a wom_id wins. Returns None when nothing matches; callers must not assume
    a row, and should log the miss -- silence is what hid this for months.
    """
    player_name = processed_data.get("player") or processed_data.get("player_name")
    account_hash = processed_data.get("acc_hash") or processed_data.get("account_hash")

    candidates = []
    if account_hash not in (None, ""):
        by_hash = (
            db_session.query(Player)
            .filter(Player.account_hash == str(account_hash))
            .order_by(Player.player_id)
            .first()
        )
        if by_hash is not None:
            candidates.append(by_hash)

    by_name = resolve_player_for_display(db_session, player_name) if player_name else None
    if by_name is not None and all(c.player_id != by_name.player_id for c in candidates):
        candidates.append(by_name)

    for candidate in candidates:
        if getattr(candidate, "wom_id", None):
            return candidate
    return candidates[0] if candidates else None


def get_formatted_name(player_name:str, group_id: int, existing_session = None, player_id = None):
    """Get a formatted name for a player.

    Formats a player's name with a link to their profile and handles pinging in Discord.

    Args:
        player_name (str): OSRS username
        group_id (int): ID of the group to get the formatted name for
        existing_session (Session, optional): Database session to use. Defaults to None.
        player_id (int, optional): Authoritative player id when the caller has
            one. Every notification payload carries it alongside the name, and
            it is the only identifier that cannot be spelled two ways.
    Returns:
        str: The Discord-formatted name with ping-privacy considerations

    Note:
        This method handles pinging in Discord based on the user's settings.

        Never raises on an unknown player. It used to dereference the result of
        a strict name lookup, so every notification for an underscore- or
        hyphen-named RSN died with an AttributeError -- which
        notification_service classifies as non-transient, marking the row
        `failed` and dropping the message for good.
    """
    # Use the caller's session when given; otherwise a short-lived one. The old
    # fallback was the module-global scoped session, whose read transaction
    # nothing ever ended (lifetime idle-transaction class, cc38b09).
    use_existing_session = existing_session is not None
    db_session = existing_session if use_existing_session else Session()
    try:
        player = resolve_player_for_display(db_session, player_name, player_id)
        if player is None:
            return str(player_name or "Unknown")
        formatted_name = player_link(player.player_name, player.player_id)
        url_name = formatted_name
        if player.user:
            user: User = db_session.query(User).filter(User.user_id == player.user.user_id).first()
            if user and not user.never_ping:
                if group_id == 2 and user.global_ping:
                    formatted_name = f"<@{user.discord_id}> ({url_name})"
                elif group_id != 2 and user.group_ping:
                    formatted_name = f"<@{user.discord_id}> ({url_name})"
        return formatted_name
    finally:
        if not use_existing_session:
            db_session.close()
    

async def notify_group(bot: interactions.Client, type: str, group: Group, member: Player):
    configured_channel = session.query(GroupConfiguration).filter(GroupConfiguration.group_id == group.group_id, GroupConfiguration.config_key == "channel_id_to_send_logs").first()
    if configured_channel and configured_channel.config_value and configured_channel.config_value != "":
        channel_id = configured_channel.config_value
    else:
        return
    group_db_id, member_id = group.group_id, member.player_id
    try:
        channel = await bot.fetch_channel(channel_id=channel_id)
    except Exception as e:
        print(f"Channel not found for ID: {channel_id}")
        return
    # The await above lets other coroutines run, and one of them may have torn
    # the shared session down: read the rows again rather than off dead handles.
    group = session.query(Group).filter(Group.group_id == group_db_id).first()
    member = session.query(Player).filter(Player.player_id == member_id).first()
    if group is None or member is None:
        return
    if type == "player_removed":
        if channel:
            if member.user:
                uid = f"<@{member.user.discord_id}>"
            else:
                uid = f"ID: `{member.player_id}`"
            embed = Embed(title=f"{app_emoji('leave')} Member Removed",
                          description=f"{member.player_name} ({uid}) has been removed from your group during to a WiseOldMan refresh.",
                          color=0x00ff00)
            embed.add_field(name="Total members:",
                            value=f"{group.get_player_count(session)}", inline=True)
            embed.set_footer(global_footer)
            await channel.send(embed=embed)
        else:
            print(f"Channel not found for ID: {channel_id}")
    elif type == "player_added":
        if channel:
            if member.user:
                uid = f"<@{member.user.discord_id}>"
            else:
                uid = f"ID: `{member.player_id}`"   
            embed = Embed(title=f"{app_emoji('join')} Member Added",
                          description=f"{member.player_name} ({uid}) has been added to your group during a WiseOldMan refresh.",
                          color=0x00ff00)
            # COUNT(*) over user_group_association counted the group's linked
            # Discord users as extra members (the table holds a row per player
            # AND a row per user), overstating 299 groups. get_player_count
            # filters to player rows.
            embed.add_field(name="Total members:",
                            value=f"{group.get_player_count(session)}", inline=True)
            embed.set_footer(global_footer)
            await channel.send(embed=embed)
        else:
            print(f"Channel not found for ID: {channel_id}")

# Set by `_sync_group_from_wom` on every successful roster reconcile — the
# hourly automatic pass included. Read by the group diagnostics endpoint.
WOM_MEMBER_SYNC_STAMP_KEY = "last_wom_member_sync"


def _stamp_member_sync(wom_id, ok: bool) -> None:
    """Record a sync attempt for the per-group schedule (services/group_sync_gate).

    Written for EVERY caller, so a manual sync also resets the group's
    scheduled clock. Best-effort: an unwritten stamp only means the group is
    synced again sooner.
    """
    try:
        from services.group_sync_gate import SYNC_FAIL_HASH, SYNC_OK_HASH

        redis_client.client.hset(SYNC_OK_HASH if ok else SYNC_FAIL_HASH, str(int(wom_id)), int(time.time()))
        if ok:
            redis_client.client.hdel(SYNC_FAIL_HASH, str(int(wom_id)))
    except Exception:
        pass


def _rank_role_wom_ids(wom_by_group: dict) -> set:
    """WOM ids of the groups with clan rank → Discord role sync on. They sync
    on a shorter interval because their ranks come from this sync. Empty on
    any error: they then keep their normal interval."""
    try:
        from services.rank_roles import enabled_group_ids

        return {wom_by_group[gid] for gid in enabled_group_ids() if gid in wom_by_group}
    except Exception:
        return set()


def _request_rank_role_pass(group_db_id: int) -> None:
    """Fresh ranks and roster just landed: ask the core bot for a rank-role
    pass now rather than at its next 30-minute check. Only for groups that
    have the sync on. Best-effort."""
    try:
        from services import rank_roles

        if group_db_id in rank_roles.enabled_group_ids():
            rank_roles.request_sync(group_db_id)
    except Exception:
        pass


def _scheduled_sync_due(wom_ids: list) -> list:
    """The WOM group ids whose scheduled sync is due this round.

    12 hours between syncs, 6 for a group on a paid tier. Fails open: if the
    schedule cannot be read, every group syncs, as it did before 2026-11-11.
    """
    try:
        from db.entitlements import effective_group_tiers
        from services.group_sync_gate import SYNC_FAIL_HASH, SYNC_OK_HASH, due_wom_ids

        rows = session.query(Group.group_id, Group.wom_id).filter(Group.wom_id != None).all()
        wom_by_group = {int(gid): str(wom) for gid, wom in rows}
        paid = {wom_by_group[int(gid)] for gid in effective_group_tiers(session, list(wom_by_group))
                if int(gid) in wom_by_group}
        ranked = _rank_role_wom_ids(wom_by_group)
        due = due_wom_ids(
            wom_ids, paid,
            redis_client.client.hgetall(SYNC_OK_HASH),
            redis_client.client.hgetall(SYNC_FAIL_HASH),
            time.time(),
            ranked,
        )
        app_logger.log(log_type="access",
                       data=(f"Scheduled WOM member sync: {len(due)} of {len(wom_ids)} groups due "
                             f"({len(paid)} on a paid tier, {len(ranked)} syncing rank roles)"),
                       app_name="core", description="update_group_members")
        return due
    except Exception as e:
        app_logger.log(log_type="error", data=f"Couldn't read the member-sync schedule, syncing every group: {e}",
                       app_name="core", description="update_group_members")
        return wom_ids


async def _sync_group_from_wom(group: Group, wom_id: int, on_add=None, on_remove=None) -> dict:
    """
    Core logic for syncing a single group's membership from the WOM API.

    on_add(member) and on_remove(member) are optional async callbacks
    invoked after a player is added/removed from the group.

    Returns a dict with keys:
        added (int): number of players added
        removed (int): number of players removed
        skipped_removals (bool): True when removal pass was skipped due to incomplete WOM response
    """
    # The core bot shares ONE thread-local scoped session across every
    # coroutine, so any task that ends its unit of work with
    # session.remove()/close() detaches the ORM objects every OTHER in-flight
    # coroutine is holding. This function holds `group` across the WOM call and
    # across every Discord send, and a detached lazy='dynamic' collection
    # yields NOTHING instead of raising (SAWarning only) — `group.players` came
    # back empty mid-sync and every existing member was re-announced as a new
    # join (42 bursts across 38 groups, 2026-09-04..12). The callers that did
    # that are fixed, but this function must not depend on it: work from the
    # plain int id and re-resolve the ORM object at each use.
    group_db_id = int(group.group_id)
    group_name = group.group_name

    live = {"group": group}

    def _live_group() -> Group:
        """The Group bound to the CURRENT scoped session (see above).

        Cached, because the add pass can run hundreds of times and the handle
        only goes stale when a teardown actually happens.
        """
        from sqlalchemy.orm import object_session

        held = live["group"]
        if object_session(held) is not None:
            return held
        fresh = session.query(Group).filter(Group.group_id == group_db_id).first()
        if fresh is not None:
            live["group"] = fresh
            return fresh
        return held

    def _member_player_ids() -> set:
        """player_ids currently associated with this group.

        Read straight from the association table rather than through
        `group.players`, so a detached instance can never make the roster look
        empty. Also skips the user rows the table carries alongside players.
        """
        return {
            row[0] for row in session.query(user_group_association.c.player_id)
            .filter(user_group_association.c.group_id == group_db_id,
                    user_group_association.c.player_id != None)
            .all()
        }

    def _player(player_id):
        return session.query(Player).filter(Player.player_id == player_id).first()

    def _member_wom_ids() -> list:
        """``(player_id, wom_id)`` of the group's players, in one query."""
        return (session.query(Player.player_id, Player.wom_id)
                .join(user_group_association,
                      user_group_association.c.player_id == Player.player_id)
                .filter(user_group_association.c.group_id == group_db_id)
                .all())

    provision_cfg = session.query(GroupConfiguration).filter(
        GroupConfiguration.group_id == group_db_id,
        GroupConfiguration.config_key == "auto_provision_members",
    ).first()
    # Boolean configs are stored as "1"/"0" (web_api/config_registry.coerce_to_storage),
    # not "true"/"false" — use the shared truthy check so this actually reads the value.
    provision_missing = provision_cfg is not None and group_config.is_truthy(provision_cfg.config_value)

    group_wom_ids = await fetch_group_members(wom_id, force_refresh=True, provision_missing=provision_missing)
    if not group_wom_ids:
        print(f"Failed to fetch member list for group {group_name} (WOM ID: {wom_id})")
        _stamp_member_sync(wom_id, ok=False)
        return {"added": 0, "removed": 0, "skipped_removals": False, "fetched": False}

    # Safety check: if WOM's own reported member_count differs from the number of
    # memberships returned in the same response, the list is incomplete (e.g. due to
    # a transient API issue or an undocumented pagination cap). Removing members based
    # on an incomplete list would incorrectly evict valid members, so we skip the
    # removal pass in that case and only process additions.
    wom_expected_count = _wom_group_member_count.get(wom_id)
    returned_count = len(group_wom_ids)
    skip_removals = False
    if wom_expected_count is not None and returned_count < wom_expected_count:
        skip_removals = True
        app_logger.log(
            log_type="warning",
            data=(
                f"WOM returned {returned_count} members for {group_name} "
                f"(wom_id={wom_id}) but member_count in the response was {wom_expected_count}. "
                f"Skipping removal pass to avoid evicting valid members from an incomplete list."
            ),
            app_name="core",
            description="sync_group_from_wom",
        )

    # Ensure GroupWomAssociation rows exist for every WOM member
    for player_wom_id in group_wom_ids:
        try:
            stored = session.query(GroupWomAssociation).filter(
                GroupWomAssociation.player_wom_id == player_wom_id,
                GroupWomAssociation.group_dt_id == group_db_id
            ).first()
            if not stored:
                session.add(GroupWomAssociation(player_wom_id=player_wom_id, group_dt_id=group_db_id))
        except Exception as e:
            print(f"Couldn't add GroupWomAssociation for {player_wom_id} to {group_name}")

    group_wom_id_set = set(group_wom_ids)
    # Ids, not Player rows: every announcement below awaits Discord, and another
    # coroutine's teardown during one detaches any row held across it. Reading
    # the next row then raised, and the sync stopped after its removals with
    # nobody added (AstralStar, 2027-01-01). Each player is loaded when used.
    roster_player_ids = [
        row[0] for row in session.query(Player.player_id)
        .filter(Player.wom_id.in_(group_wom_ids)).all()
    ]

    removed_count = 0
    added_count = 0

    # Remove members no longer in the WOM group (skipped when the API returned a
    # partial/incomplete member list — see skip_removals flag above).
    if not skip_removals:
        for member_id, member_wom_id in _member_wom_ids():
            if member_wom_id and member_wom_id not in group_wom_id_set:
                member = _player(member_id)
                if member is None or not member.remove_group(_live_group()):
                    continue
                app_logger.log(
                    log_type="access",
                    data=(
                        f"{member.player_name} has been removed from {group_name}\n"
                        f"Their DropTracker WOM ID is {member.wom_id}\n"
                        f"WOM group {wom_id} returned {returned_count} of {wom_expected_count or '?'} "
                        f"expected members; wom_id {member.wom_id} was not present in the returned list."
                    ),
                    app_name="core",
                    description="sync_group_from_wom",
                )
                removed_count += 1
                if on_remove:
                    await on_remove(member)

    # Add new members to the group
    current_player_ids = _member_player_ids()
    for member_id in roster_player_ids:
        if member_id not in current_player_ids:
            member = _player(member_id)
            if member is None:
                continue
            live_group = _live_group()
            # add_group links the member's user too, unless the player opted
            # out of this group (ticket #571), in which case it writes nothing
            # and returns False. Do not add the user here first: that bypassed
            # the opt-out and left the user "in" a clan they had left.
            # Only announce a join that actually created a membership row.
            # add_group re-checks the association itself, so a stale
            # `current_player_ids` used to produce a "Member Added" embed with
            # no write behind it — the spam the clans saw. Belt and braces
            # with the detachment fix above.
            joined = member.add_group(live_group)
            if not joined:
                continue
            member = _player(member_id)
            current_player_ids.add(member_id)
            added_count += 1
            if on_add:
                await on_add(member)

    # Join dates: ours from the insert, moved back to WOM's where WOM saw the
    # member first (db/member_join_dates.py). Never worth failing a sync for.
    try:
        from db.member_join_dates import apply_wom_join_dates
        from utils.wiseoldman import _group_member_joined

        apply_wom_join_dates(session, group_db_id, _group_member_joined.pop(wom_id, None) or {})
    except Exception as e:
        print(f"Couldn't update join dates for {group_name}: {e}")

    _live_group().date_updated = func.now()
    # Stamp when the roster was last reconciled with WOM. Deliberately NOT the
    # `last_wom_sync` cooldown key: this runs on the hourly pass for every
    # group, so writing that one would keep the manual "Sync from WOM" button
    # permanently rate-limited. The admin diagnostics panel reads this marker —
    # before it existed the panel read a Redis key nothing wrote and every
    # group reported "Members synced: never".
    try:
        stamp = session.query(GroupConfiguration).filter(
            GroupConfiguration.group_id == group_db_id,
            GroupConfiguration.config_key == WOM_MEMBER_SYNC_STAMP_KEY,
        ).order_by(GroupConfiguration.id).first()
        now_iso = datetime.now().isoformat()
        if stamp:
            stamp.config_value = now_iso
        else:
            session.add(GroupConfiguration(
                group_id=group_db_id,
                config_key=WOM_MEMBER_SYNC_STAMP_KEY,
                config_value=now_iso,
            ))
    except Exception:
        pass  # A missing timestamp only degrades diagnostics; never fail a sync for it.
    try:
        session.commit()
    except Exception as e:
        app_logger.log(
            log_type="error",
            data=(
                f"Failed final commit while syncing group {group_name} "
                f"(wom_id={wom_id}): {e}"
            ),
            app_name="core",
            description="sync_group_from_wom",
        )
        session.rollback()

    # Stamped last: a sync that dies half way is not a sync, and stamping it on
    # arrival made the clan wait a full interval for the members it never added.
    _stamp_member_sync(wom_id, ok=True)
    _request_rank_role_pass(group_db_id)
    return {"added": added_count, "removed": removed_count, "skipped_removals": skip_removals, "fetched": True}


def _sync_badge_groups():
    """Groups whose members come from a badge, not WOM (db/badge_groups.py).

    Nothing to do unless BADGE_GROUPS is set, which only the dev instance does
    (its Bug Testers group). Ends its own transaction, like _sync_global_group.
    """
    try:
        from db.badge_groups import configured_badge_groups, sync_configured

        if not configured_badge_groups():
            return
        for group_id, (added, removed) in sync_configured(session).items():
            if added or removed:
                app_logger.log(
                    log_type="access",
                    data=f"Badge group {group_id}: +{added} / -{removed} members",
                    app_name="core",
                    description="sync_badge_groups",
                )
    except Exception as e:
        session.rollback()
        app_logger.log(log_type="error", data=f"Badge group sync failed: {e}",
                       app_name="core", description="sync_badge_groups")


def _sync_global_group():
    """Ensure every player is a member of the global group (group_id=2).

    Always ends the transaction it (auto)begins on the shared session: this is
    the last step of every WOM membership sync, and the no-change path used to
    return with an open read transaction that idled until the next sync.
    """
    global_group = session.query(Group).filter(Group.group_id == 2).first()
    if not global_group:
        session.rollback()
        return
    existing_player_ids = {row.player_id for row in session.query(
        user_group_association.c.player_id
    ).filter(user_group_association.c.group_id == 2).all()}
    all_player_ids = {row.player_id for row in session.query(Player.player_id).all()}
    missing_ids = all_player_ids - existing_player_ids
    if missing_ids:
        for player in session.query(Player).filter(Player.player_id.in_(missing_ids)).all():
            player.add_group(global_group)
        try:
            session.commit()
        except Exception as e:
            session.rollback()
    else:
        # Nothing to write — end the read-only transaction instead of leaving
        # it idle on the scoped session.
        session.rollback()


async def update_group_members(bot: interactions.Client, forced_id: int = None):
    app_logger.log(log_type="access", data="Updating group member association tables...", app_name="core", description="update_group_members")
    if forced_id:
        group_ids = [forced_id]
    else:
        group_ids = _scheduled_sync_due(session.scalars(session.query(Group.wom_id)).all())

    for wom_id in group_ids:
        try:
            wom_id = int(wom_id)
        except (ValueError, TypeError):
            continue
        group: Group = session.query(Group).filter(Group.wom_id == wom_id).first()
        if not group:
            print("Group not found for wom_id", wom_id)
            continue
        # Read the name now: `group` is held across the sync's awaits, and a
        # concurrent session teardown leaves it detached — reading a lazy
        # attribute off it inside an `except` would then raise over the top of
        # the error we were trying to report.
        group_name = group.group_name
        group_db_id = int(group.group_id)

        def _bound_group(gid=group_db_id):
            # Loaded per announcement, for the same reason the name is read above.
            return session.query(Group).filter(Group.group_id == gid).first()

        async def _on_remove(member):
            member_name = member.player_name  # the handler below may find it detached
            try:
                await notify_group(bot, "player_removed", _bound_group(), member)
            except Exception as e:
                app_logger.log(log_type="error",
                               data=f"Couldn't notify {group_name} that {member_name} has been removed: {e}",
                               app_name="core", description="update_group_members")

        async def _on_add(member):
            try:
                await notify_group(bot, "player_added", _bound_group(), member)
            except Exception:
                pass

        try:
            await _sync_group_from_wom(group, wom_id, on_add=_on_add, on_remove=_on_remove)
        except Exception as e:
            session.rollback()
            _stamp_member_sync(wom_id, ok=False)  # retried in hours, not a full interval
            app_logger.log(
                log_type="error",
                data=(
                    f"Group membership sync failed for {group_name} "
                    f"(wom_id={wom_id}): {e}"
                ),
                app_name="core",
                description="update_group_members",
            )
            continue

    _sync_global_group()
    _sync_badge_groups()


#: Above this many WOM ids, one walk of the whole (unique) wom_id index is
#: cheaper than IN lookups — the global board passes every player's id.
_ASSOCIATE_IN_MAX = 5000
_ASSOCIATE_IN_CHUNK = 1000


def _wom_id_lookup_keys(player_wom_ids) -> list:
    """The ids that can equal an integer ``wom_id``, as ints, sorted.

    Mirrors the Python ``in`` test the full-table path does: ``"123"`` never
    equals ``123``, ``123.0`` does, and ``True`` is ``1``.
    """
    keys = set()
    for value in player_wom_ids:
        if isinstance(value, int):
            keys.add(int(value))
        elif isinstance(value, float) and value.is_integer():
            keys.add(int(value))
    return sorted(keys)


async def associate_player_ids(player_wom_ids, before_date: datetime = None, session_to_use = None):
    """Player ids for the given WOM ids, in ``wom_id`` order.

    A clan-sized list is looked up through the unique ``wom_id`` index. This
    used to load every player row (~41k) and filter in Python on every call,
    which was a third of the lootboard generator's CPU and ran on the
    notification path too. Lists larger than ``_ASSOCIATE_IN_MAX`` still take
    the single index walk. Both paths return the same rows in the same order:
    the old unordered query was served by the ``wom_id`` index.
    """
    if player_wom_ids is None:
        return []
    # Short-lived fallback session: the module-global scoped session left this
    # pure read's transaction open forever (lifetime idle-transaction class).
    own_session = session_to_use is None
    db_session = Session() if own_session else session_to_use
    try:
        base = db_session.query(Player.wom_id, Player.player_id)
        if before_date:
            base = base.filter(Player.date_added < before_date)
        if not isinstance(player_wom_ids, (list, tuple, set, frozenset)):
            player_wom_ids = list(player_wom_ids)
        if len(player_wom_ids) <= _ASSOCIATE_IN_MAX:
            keys = _wom_id_lookup_keys(player_wom_ids)
            matched = []
            for i in range(0, len(keys), _ASSOCIATE_IN_CHUNK):
                chunk = keys[i:i + _ASSOCIATE_IN_CHUNK]
                rows = (
                    base.filter(Player.wom_id.in_(chunk))
                    .order_by(Player.wom_id)
                    .all()
                )
                matched.extend(r.player_id for r in rows if r.player_id is not None)
            return matched
        all_players = base.order_by(Player.wom_id).all()
    finally:
        if own_session:
            db_session.close()
    all_players = [player for player in all_players if player.player_id != None and player.wom_id != None]
    # Create a mapping of WOM ID to Player ID
    db_wom_to_ids = [{"wom": player.wom_id, "id": player.player_id} for player in all_players]

    # Filter out the Player IDs where the WOM ID matches any of the given `player_wom_ids`.
    # A set, not the caller's list: `in` on a list made this every player
    # times every member -- ~730M comparisons for the global board.
    wanted_wom_ids = set(player_wom_ids)
    matched_ids = [player['id'] for player in db_wom_to_ids if player['wom'] in wanted_wom_ids]

    return matched_ids

def get_point_divisor():
    """
    Fetch the points divisor from XenForo options. Uses a safe, parameterized
    query and handles MariaDB/MySQL return types robustly.
    """
    return get_xf_option("dt_points_gp_per_point")

def get_xf_option(option_id: str):
    ## Assumes that the option will be stored under the standard table
    # Short-lived session: a read on the module-global scoped session would
    # leave its autobegun transaction open until some unrelated commit.
    with Session() as db_session:
        result = db_session.execute(
            text("SELECT option_value FROM xenforo.xf_option WHERE option_id = :option_id LIMIT 1"),
            {"option_id": option_id}
        ).scalar()
    if result is None:
        print(f"No option found for {option_id}, using default of 1000000")
        return 1000000
    try:
        if isinstance(result, (bytes, bytearray)):
            value_str = result.decode("utf-8", errors="ignore").strip()
        else:
            value_str = str(result).strip()
        lower_val = value_str.lower()
        if lower_val in ("true", "yes", "on"):
            return 1
        if lower_val in ("false", "no", "off"):
            return 0
        try:
            return int(value_str)
        except ValueError:
            return int(float(value_str))
    except Exception:
        return 1000000


async def update_group_members_silent(forced_id: int = None):
    """
    Updates group member association tables silently without sending any Discord notifications.
    """
    app_logger.log(log_type="access", data="Updating group member association tables (silent mode)...", app_name="core", description="update_group_members_silent")
    if forced_id:
        group_ids = [forced_id]
    else:
        group_ids = session.scalars(session.query(Group.wom_id)).all()

    for wom_id in group_ids:
        try:
            wom_id = int(wom_id)
        except (ValueError, TypeError):
            continue
        group: Group = session.query(Group).filter(Group.wom_id == wom_id).first()
        if not group:
            print("Group not found for wom_id", wom_id)
            continue
        group_name = group.group_name  # see update_group_members
        try:
            await _sync_group_from_wom(group, wom_id)
        except Exception as e:
            session.rollback()
            app_logger.log(
                log_type="error",
                data=(
                    f"Silent group membership sync failed for {group_name} "
                    f"(wom_id={wom_id}): {e}"
                ),
                app_name="core",
                description="update_group_members_silent",
            )
            continue

    _sync_global_group()
    _sync_badge_groups()


# One manual refresh per group per 24 hours (was 1 hour until 2026-11-11, when
# the scheduled sync moved to 12h/6h and WiseOldMan asked us to cut volume).
_WOM_SYNC_COOLDOWN_SECONDS = int(os.getenv("WOM_MANUAL_SYNC_COOLDOWN_SECONDS", "86400"))


class WomRosterUnavailable(RuntimeError):
    """WOM returned no roster, so no sync happened and no cooldown was spent."""


def manual_wom_sync_cooldown_remaining(group_db_id: int) -> int:
    """Seconds until this group may run a manual WOM sync again (0 = now).

    Read-only; for surfaces that ask the admin to confirm before spending the
    daily refresh. sync_group_from_wom_with_stats remains the enforcement.
    """
    try:
        cfg = session.query(GroupConfiguration).filter(
            GroupConfiguration.group_id == int(group_db_id),
            GroupConfiguration.config_key == "last_wom_sync",
        ).first()
        value = cfg.config_value if cfg else None
        session.rollback()
        if not value:
            return 0
        elapsed = (datetime.utcnow() - datetime.fromisoformat(value)).total_seconds()
        return max(0, int(_WOM_SYNC_COOLDOWN_SECONDS - elapsed))
    except Exception:
        try:
            session.rollback()
        except Exception:
            pass
        return 0


async def sync_group_from_wom_with_stats(wom_id: int) -> dict:
    """
    Sync a single group from WOM and return a detailed result dict.

    Enforces a 24-hour per-group cooldown tracked via GroupConfiguration
    (key: ``last_wom_sync``).  Callers should check the ``on_cooldown``
    key before using the rest of the result.

    Returns a dict with keys:
        on_cooldown (bool): True when the request was rejected due to cooldown.
        cooldown_remaining_seconds (int): Seconds until the cooldown expires
            (only present when ``on_cooldown`` is True).
        group_name (str): Human-readable group name.
        group_id (int): DropTracker group primary key.
        wom_id (int): Wise Old Man group ID.
        added (list[str]): Names of players added during this sync.
        removed (list[str]): Names of players removed during this sync.
        total_members (int): Group member count after the sync.
        skipped_removals (bool): True when the removal pass was skipped
            because WOM returned an incomplete member list.
        duration_seconds (float): Wall-clock time taken for the sync
            (absent on the cooldown path — no sync ran to time).

    The cooldown path returns every other key above, so callers can render a
    result without special-casing the shape; ``added``/``removed`` are empty
    and ``total_members`` is the group's current count.
    """
    group: Group = session.query(Group).filter(Group.wom_id == wom_id).first()
    if not group:
        raise ValueError(f"No DropTracker group found with WOM ID {wom_id}")
    group_db_id = int(group.group_id)

    # --- Cooldown check ---
    cooldown_cfg = session.query(GroupConfiguration).filter(
        GroupConfiguration.group_id == group_db_id,
        GroupConfiguration.config_key == "last_wom_sync",
    ).first()

    if cooldown_cfg and cooldown_cfg.config_value:
        try:
            last_sync = datetime.fromisoformat(cooldown_cfg.config_value)
            elapsed = (datetime.utcnow() - last_sync).total_seconds()
            if elapsed < _WOM_SYNC_COOLDOWN_SECONDS:
                # Same key set as the success path (minus duration): callers
                # render these fields regardless of the branch they took, and
                # omitting total_members here made a cooldown look like a group
                # that had just lost every member ("+0 / -0 (0 total)").
                result = {
                    "on_cooldown": True,
                    "cooldown_remaining_seconds": int(_WOM_SYNC_COOLDOWN_SECONDS - elapsed),
                    "group_name": group.group_name,
                    "group_id": group.group_id,
                    "wom_id": wom_id,
                    "added": [],
                    "removed": [],
                    "total_members": group.get_player_count(session),
                    "skipped_removals": False,
                }
                # Pure-read early exit — end the transaction the lookups above
                # autobegan on the scoped session.
                session.rollback()
                return result
        except (ValueError, TypeError):
            pass  # Malformed timestamp — treat as no cooldown

    # --- Sync ---
    added_names: list = []
    removed_names: list = []

    async def _on_add(member):
        added_names.append(member.player_name)

    async def _on_remove(member):
        removed_names.append(member.player_name)

    started_at = datetime.utcnow()
    try:
        stats = await _sync_group_from_wom(group, wom_id, on_add=_on_add, on_remove=_on_remove)
        _sync_global_group()
    except Exception as e:
        session.rollback()
        raise

    duration = (datetime.utcnow() - started_at).total_seconds()

    if stats.get("fetched") is False:
        # Nothing came back from WOM, so nothing was synced. With one manual
        # refresh a day, an outage on their side must not use it up.
        session.rollback()
        raise WomRosterUnavailable(
            "WiseOldMan didn't return the member list, so nothing was synced. "
            "Your daily refresh has not been used; try again shortly."
        )

    # --- Update cooldown timestamp ---
    now_iso = datetime.utcnow().isoformat()
    if cooldown_cfg:
        cooldown_cfg.config_value = now_iso
    else:
        session.add(GroupConfiguration(
            group_id=group_db_id,
            config_key="last_wom_sync",
            config_value=now_iso,
        ))
    try:
        session.commit()
    except Exception:
        session.rollback()

    # Re-resolve before refreshing: `group` was held across the sync's awaits,
    # and a concurrent session teardown leaves it detached — session.refresh()
    # on a detached instance raises. See _sync_group_from_wom's header note.
    from sqlalchemy.orm import object_session

    if object_session(group) is None:
        group = session.query(Group).filter(Group.group_id == group_db_id).first() or group
    if object_session(group) is not None:
        session.refresh(group)
    total_members = group.get_player_count(session)

    result = {
        "on_cooldown": False,
        "group_name": group.group_name,
        "group_id": group_db_id,
        "wom_id": wom_id,
        "added": added_names,
        "removed": removed_names,
        "total_members": total_members,
        "skipped_removals": stats.get("skipped_removals", False),
        "duration_seconds": round(duration, 2),
    }
    # The refresh/count above re-opened a read transaction after the final
    # commit; end it so it can't idle on the scoped session.
    session.rollback()
    return result
