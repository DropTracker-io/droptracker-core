"""
Command Utilities Module

Contains utility functions and helpers used by various command modules.
Includes authentication helpers, user creation functions, and common utilities.

Functions:
    try_create_user: Create a new user in the database
    is_admin: Check if user has administrator permissions
    is_user_authorized: Check if user is authorized for a specific group
    get_external_latency: Get external network latency

Author: joelhalen
"""

import json
import subprocess
from datetime import datetime
from interactions import SlashContext, Embed, BaseContext
from sqlalchemy.exc import IntegrityError
from db.models import Session, User, Group, Guild, UserConfiguration, session
from services.points import award_points_to_player
from utils.format import get_command_id
from utils.i18n import ctx_locale, group_locale, tr


async def try_create_user(discord_id: str = None, username: str = None, ctx: SlashContext = None):
    """
    Create a new user in the database with default configurations.
    
    Creates a User entry with associated UserConfiguration entries based on
    default settings. Also handles group association if the user is in a
    registered Discord server.
    
    Args:
        discord_id (str, optional): Discord user ID. Defaults to None.
        username (str, optional): Discord username. Defaults to None.
        ctx (SlashContext, optional): Slash command context. Defaults to None.
        
    Returns:
        bool: True if user creation was successful
        
    Note:
        If ctx is provided, discord_id and username will be extracted from it.
        The Registered role on the main server follows claimed RSNs through
        the role sync (services/discord_roles.py); this only asks it for a pass.
    """
    if discord_id == None and username == None:
        if ctx:
            username = ctx.user.username
            discord_id = ctx.user.id
            if len(username) > 20:
                username = username[:20] # truncuate name to 20 characters for database limits
    discord_id = str(discord_id)
    # Re-check here rather than trusting the caller: callers race each other
    # (other commands, tickets, web OAuth login) and this shared session's
    # REPEATABLE READ snapshot can predate a row another process just made.
    user = session.query(User).filter(User.discord_id == discord_id).first()
    new_user = None
    if user is None:
        try:
            group = None
            if ctx:
                if ctx.guild_id:
                    guild_ob = session.query(Guild).filter(Guild.guild_id == ctx.guild_id).first()
                    if guild_ob:
                        group = session.query(Group).filter(Group.group_id == guild_ob.group_id).first()
            if group:
                new_user: User = User(auth_token="", discord_id=discord_id, username=str(username), groups=[group])
            else:
                new_user: User = User(auth_token="", discord_id=discord_id, username=str(username))
            session.add(new_user)
            session.commit()
        except IntegrityError:
            # Lost the race — users.discord_id is unique, so another path just
            # created this user. Roll back (also refreshes the snapshot) and
            # use the winner's row.
            session.rollback()
            new_user = None
            user = session.query(User).filter(User.discord_id == discord_id).first()
        except Exception as e:
            session.rollback()
            print("An error occured trying to add a new user to the database:", e)
            if ctx:
                # Answer through the interaction (always deliverable) — a DM here
                # 403s for users with no mutual guild / DMs disabled.
                return await ctx.send(tr("An error occurred attempting to register your account in the database.\n"
                                         "Please reach out for help: {link}", ctx_locale(ctx),
                                         link="https://discord.gg/droptracker"), ephemeral=True)
    if new_user:
        user = new_user
    if not user:
        user = session.query(User).filter(User.discord_id == discord_id).first()

    # Seed the default configuration rows (cloned from template user 1), but
    # only when this user has none — re-seeding an existing user duplicates
    # every row.
    has_config = session.query(UserConfiguration).filter(
        UserConfiguration.user_id == user.user_id).first()
    if not has_config:
        default_config = session.query(UserConfiguration).filter(UserConfiguration.user_id == 1).all()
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
        except Exception as e:
            session.rollback()
    # The Registered / Unregistered roles follow claimed RSNs via the
    # webhook bot's role sync (services/discord_roles.py); nudge it.
    from services.discord_roles import request_sync
    request_sync()
    
    session.commit()
    if ctx:
        loc = ctx_locale(ctx)
        claim_rsn_cmd_id = await get_command_id(ctx.bot, 'claim-rsn')
        cmd_id = str(claim_rsn_cmd_id)
        if str(ctx.command_id) != cmd_id:
            reg_embed=Embed(title=tr("Account Registered", loc),
                                 description=tr("Your account has been created. (DT ID: `{id}`)", loc, id=user.user_id))
            reg_embed.add_field(name=tr("Please claim your accounts!", loc),
                                value=tr("The next thing you should do is use {command} "
                                         "for each of your in-game names, so you can associate them with your Discord account.",
                                         loc, command=f"</claim-rsn:{await get_command_id(ctx.bot, 'claim-rsn')}>"),
                                inline=False)
            reg_embed.add_field(name=tr("Change your configuration settings:", loc),
                                value=tr("Feel free to visit the website to configure privacy settings related to your drops & more", loc),
                                inline=False)
            await ctx.send(embed=reg_embed,ephemeral=True)
            # This one is public: the server's language when it is a clan's.
            public_loc = loc
            if ctx.guild_id:
                guild_row = session.query(Guild).filter(Guild.guild_id == str(ctx.guild_id)).first()
                if guild_row and guild_row.group_id:
                    public_loc = group_locale(session, guild_row.group_id)
            reg_embed=Embed(title=tr("Account Registered", public_loc),
                                 description=tr("Your account has been created. (DT ID: `{id}`)", public_loc, id=user.user_id))
            reg_embed.add_field(name=tr("Change your configuration settings:", public_loc),
                                value=tr("Feel free to [sign in on the website](https://www.droptracker.io/) to configure your user settings.", public_loc),
                                inline=False)
            return await ctx.send(embed=reg_embed)
        else:
            reg_embed=Embed(title=tr("Account Registered", loc),
                                 description=tr("Your account has been created. (DT ID: `{id}`)", loc, id=user.user_id))
            reg_embed.add_field(name=tr("Change your configuration settings:", loc),
                                value=tr("Feel free to [sign in on the website](https://www.droptracker.io/) to configure your user settings.", loc),
                                inline=False)
            # Best-effort DM: Discord refuses it (403 "no mutual guilds") for
            # user-installed/app-only contexts and users with DMs off — that
            # must never kill the command that triggered registration (it was
            # crashing /claim-rsn before the user's claim went through). Fall
            # back to an ephemeral interaction response, and never raise: the
            # caller's own flow (e.g. the claim result) is the real answer.
            try:
                await ctx.author.send(embed=reg_embed)
            except Exception:
                try:
                    await ctx.send(embed=reg_embed, ephemeral=True)
                except Exception as e:
                    print("Couldn't deliver the registration notice:", e)
            return True


async def is_admin(ctx: BaseContext):
    """
    Check if the user has administrator permissions in the current guild.

    Uses ctx.author_permissions (populated from the interaction payload) rather
    than ctx.author.guild_permissions, which is not available in interactions v5
    when the member object is not fully cached.

    Args:
        ctx (BaseContext): The command context

    Returns:
        bool: True if user has administrator permissions, False otherwise
    """
    try:
        # author_permissions is the correct interactions v5 API for slash contexts
        perms = getattr(ctx, 'author_permissions', None)
        if perms is not None and int(perms) & 0x00000008:
            return True
    except (AttributeError, TypeError):
        pass
    return False


async def can_manage_server(ctx: BaseContext):
    """True for Manage Server (or Administrator) in the current guild: the
    bar the website wizard and ``/group-setup`` use to create a group."""
    try:
        perms = getattr(ctx, 'author_permissions', None)
        if perms is not None and int(perms) & (0x00000008 | 0x00000020):
            return True
    except (AttributeError, TypeError):
        pass
    return False


def is_user_authorized(user_id, group: Group):
    """
    Check if a user is authorized to perform actions for a specific group.
    
    Checks the group's configuration to see if the user is in the list of
    authorized users for administrative actions.
    
    Args:
        user_id (int): The user's database ID
        group (Group): The Group object to check authorization for
        
    Returns:
        bool: True if user is authorized, False otherwise
    """
    # Check if the user is an admin or an authorized user for this group
    from db.models import GroupConfiguration
    group_config = session.query(GroupConfiguration).filter(GroupConfiguration.group_id == group.group_id).all()
    # Transform group_config into a dictionary for easy access.
    # Long lists spill from config_value (255 chars) into long_value — the web
    # "Authorized users" editor writes whichever fits, so read both.
    config = {
        conf.config_key: (conf.config_value or getattr(conf, "long_value", None))
        for conf in group_config
    }
    authed_user = False
    user_data: User = session.query(User).filter(User.user_id == user_id).first()
    if user_data:
        discord_id = user_data.discord_id
    else:
        return False
    if config.get("authed_users"):
        authed_users = config["authed_users"]
        if isinstance(authed_users, int):
            authed_users = f"{authed_users}"  # Get the list of authorized user IDs
        try:
            authed_users = json.loads(authed_users)
        except (TypeError, ValueError):
            return False
        # Loop over authed_users and check if the current user is authorized
        for authed_id in authed_users:
            if str(authed_id) == str(discord_id):  # Compare the authed_id with the current user's ID
                authed_user = True
                return True  # Exit the loop once the user is found
    return authed_user



def member_role_ids(member) -> list:
    """The Discord role ids an interaction's member holds, as strings.

    Read from ``_role_ids`` (straight off the interaction payload) rather than
    ``roles``, which resolves through the cache and drops roles it hasn't seen.
    """
    ids = getattr(member, "_role_ids", None)
    if ids is None:
        try:
            ids = [r.id for r in (getattr(member, "roles", None) or [])]
        except Exception:
            ids = []
    return [str(i) for i in ids if i]


def bot_group_permissions(discord_id, group_id: int, discord_role_ids=()) -> frozenset:
    """``db.group_roles.bot_permissions`` in its own short session."""
    from db import group_roles as gr

    s = Session()
    try:
        return gr.bot_permissions(s, int(group_id), discord_id, discord_role_ids)
    finally:
        s.close()


async def has_group_permission(ctx: BaseContext, group, perm: str) -> bool:
    """May the person running this command use ``perm`` in ``group``?

    Discord Administrator in the server always may. Otherwise the group's
    roles decide (suggestion #275, phase 4): owner, Admin (the legacy
    ``authed_users`` list), any role carrying ``perm``, and Discord roles the
    group linked to a site role.
    """
    if await is_admin(ctx):
        return True
    if group is None:
        return False
    author = getattr(ctx, "author", None)
    discord_id = getattr(author, "id", None)
    if discord_id is None:
        return False
    group_id = getattr(group, "group_id", group)
    import asyncio

    # A DB round trip: off the event loop, or a slow query stalls the gateway.
    perms = await asyncio.to_thread(bot_group_permissions, discord_id, group_id, member_role_ids(author))
    return perm in perms


async def get_external_latency():
    """
    Get external network latency by pinging amazon.com.
    
    Performs a single ping to amazon.com and extracts the latency value
    from the output. Used for network diagnostics.
    
    Returns:
        str: Latency in milliseconds, or "N/A" if ping fails
    """
    host = "amazon.com"
    ping_command = ["ping", "-c", "1", host]

    try:
        output = subprocess.check_output(ping_command, stderr=subprocess.STDOUT, universal_newlines=True)
        if "time=" in output:
            ext_latency_ms = output.split("time=")[-1].split(" ")[0]
            return ext_latency_ms
    except subprocess.CalledProcessError:
        return "N/A"  

    return "N/A"
