"""
User Commands Module

Contains all user-level Discord slash commands that don't require special permissions.
These commands are available to all users and handle personal settings, account management,
and basic bot interactions.

Classes:
    UserCommands: Extension containing user-level slash commands

Author: joelhalen
"""

import json
from datetime import datetime
from secrets import token_hex
from data.submissions import try_create_player
import asyncio
from interactions import AutocompleteContext, SlashContext, Embed, OptionType, Extension, SlashCommandChoice, slash_command, slash_option
from db.models import Session, User, Group, Guild, Player, UserConfiguration, session
from db.player_claims import claim_player, unclaim_player, _main_account_changed
from services.components import build_help_components
from services.points import award_points_to_player
from utils.format import format_time_since_update, get_command_id, pick_player_by_rsn
from utils.site_urls import player_url
from utils.app_emojis import emoji as app_emoji
from utils.wiseoldman import check_user_by_username
from utils.i18n import (
    LANGUAGE_KEY, LOCALE_NAMES, LOCALES, ctx_locale, forget_user_locale, group_locale,
    ldesc, normalize_locale, tr,
)
from .utils import try_create_user, has_group_permission


def _set_user_config(user_id, config_key, value):
    """Write one user_configurations value (update the row, or add it)."""
    config_entry = session.query(UserConfiguration).filter(
        UserConfiguration.user_id == user_id,
        UserConfiguration.config_key == config_key
    ).first()
    if config_entry:
        config_entry.config_value = value
    else:
        session.add(UserConfiguration(
            user_id=user_id,
            config_key=config_key,
            config_value=value
        ))


def _time_since_iso(claimed_at):
    """ISO timestamp (service result) -> the command's relative-time phrase."""
    if not claimed_at:
        return ""
    try:
        return format_time_since_update(datetime.fromisoformat(claimed_at))
    except Exception:
        return ""


class UserCommands(Extension):
    """
    Extension containing user-level Discord slash commands.
    
    This extension provides commands that regular users can execute to manage
    their accounts, configure settings, and interact with the DropTracker system.
    """
    
    def __init__(self, bot):
        """
        Initialize the UserCommands extension.
        
        Args:
            bot: The Discord bot instance
        """
        self.bot = bot
        self.message_handler = bot.get_ext("services.message_handler")

    def _refresh_session(self):
        """
        Drop stale ORM state before handling a new interaction.

        This used to call ``session.remove()``. The scoped session is
        THREAD-local, not task-local, so that tore down the Session every other
        coroutine in this bot shared — detaching objects they were holding
        across an await. A detached ``lazy='dynamic'`` collection yields NOTHING
        rather than raising, which is how one slash command mid-sync could make
        the hourly WOM roster read come back empty and re-announce every
        existing clan member as a new join (2026-09-12).

        ``expire_all()`` achieves the same goal safely: every loaded attribute
        is re-read on next access, nothing is detached, and no other task's
        pending work is discarded. The engine runs READ COMMITTED (see
        ``db/models/base.py``), so a re-read genuinely sees other processes'
        commits — an open snapshot cannot hold it stale.
        """
        session.expire_all()


    def _get_group_for_guild(self, guild_id):
        if not guild_id:
            return None
        guild = session.query(Guild).filter(Guild.guild_id == str(guild_id)).first()
        if not guild or not guild.group_id:
            return None
        return session.query(Group).filter(Group.group_id == guild.group_id).first()


    @slash_command(
        name="loot-rush",
        description=ldesc("Show this clan's Loot Rush or Jackpot standings"),
    )
    @slash_option(
        name="event_id", description=ldesc("Event ID from the website, including past events. Defaults to the latest active race."),
        opt_type=OptionType.INTEGER, required=False, min_value=1, max_value=2147483647,
    )
    @slash_option(
        name="page", description=ldesc("Standings page, starting at 1"),
        opt_type=OptionType.INTEGER, required=False, min_value=1, max_value=2147483647,
    )
    async def loot_rush_cmd(self, ctx: SlashContext, event_id: int = None, page: int = 1):
        from services.loot_rush_discord import load_command

        loc = ctx_locale(ctx)
        if not ctx.guild_id:
            return await ctx.send(tr("Use this command inside your clan's Discord server.", loc),
                                  ephemeral=True)
        await ctx.defer(ephemeral=True)
        try:
            view = await asyncio.to_thread(load_command, ctx.guild_id, ctx.author.id,
                                           event_id, page, loc)
        except Exception:
            import logging

            logging.getLogger(__name__).exception("Loot Rush standings lookup failed")
            return await ctx.send(tr("Standings unavailable. Please try again later.", loc),
                                  ephemeral=True)
        if view is None:
            return await ctx.send(tr("No visible Loot Rush standings for that event or page.", loc),
                                  ephemeral=True)
        await ctx.send(embeds=[Embed(**view, color=0xD4A017)], ephemeral=True)

    @slash_command(name="help",
                   description=ldesc("View helpful commands/links for the DropTracker"))
    async def help(self, ctx: SlashContext):
        """
        Display help information and useful links for the DropTracker.
        
        Shows a comprehensive help interface with buttons and links to
        various DropTracker resources and commands.
        
        Args:
            ctx (SlashContext): The slash command context
        """
        self._refresh_session()
        user = session.query(User).filter_by(discord_id=ctx.user.id).first()
        if not user:
            await try_create_user(ctx=ctx)
        user = session.query(User).filter(User.discord_id == ctx.author.id).first()
        return await ctx.send(components=await build_help_components(self.bot, loc=ctx_locale(ctx)), ephemeral=True)

    @slash_command(name="dm-settings",
                   description=ldesc("View or change your direct message settings"))
    @slash_option(name="dm_type",
                  description=ldesc("Select which type of direct message setting you want to edit"),
                  required=True,
                  opt_type=OptionType.STRING,
                  autocomplete=True)
    @slash_option(name="toggle",
                  description=ldesc("Select whether you want to enable or disable the direct message setting"),
                  required=True,
                  opt_type=OptionType.STRING,
                  autocomplete=True)
    async def dm_settings_cmd(self, ctx: SlashContext, dm_type: str, toggle: str):
        """
        Configure direct message notification settings.

        Only settings the backend actually acts on are offered. Legacy
        "updates"/"points" toggles were removed 2026-07-07 — nothing ever sent
        those DMs (user_configurations rows they wrote were never read).

        Args:
            ctx (SlashContext): The slash command context
            dm_type (str): Type of DM setting ("account_changes")
            toggle (str): Whether to "enable" or "disable" the setting
        """
        self._refresh_session()
        loc = ctx_locale(ctx)

        def set_dm_config(user, config_keys, value):
            """Helper to set one or more config values for a user."""
            for config_key in config_keys:
                _set_user_config(user.user_id, config_key, value)

        user = session.query(User).filter_by(discord_id=str(ctx.user.id)).first()
        if not user:
            await try_create_user(ctx=ctx)
            user = session.query(User).filter(User.discord_id == str(ctx.user.id)).first()

        # Determine which config keys to update
        if dm_type == "account_changes":
            config_keys = ["dm_account_changes"]
            desc_ext = tr("- Account name changes", loc)
        else:
            embed = Embed(
                title=tr("Unknown setting", loc),
                description=tr("Pick a setting from the list. (You can also manage this at https://www.droptracker.io/settings)", loc)
            )
            await ctx.send(embed=embed, ephemeral=True)
            return

        value = "true" if toggle == "enable" else "false"
        set_dm_config(user, config_keys, value)
        session.commit()

        if toggle == "enable":
            embed = Embed(
                title=tr("Success!", loc),
                description=tr("You have enabled direct-message notifications from me for:\n{settings}", loc,
                               settings=desc_ext)
            )
        else:
            embed = Embed(
                title=tr("Success!", loc),
                description=tr("You have disabled direct-message notifications from me for:\n{settings}", loc,
                               settings=desc_ext)
            )
        await ctx.send(embed=embed, ephemeral=True)

    @dm_settings_cmd.autocomplete("dm_type")
    async def dm_settings_autocomplete_dm_type(self, ctx: AutocompleteContext):
        """Provide autocomplete options for DM settings type."""
        loc = ctx_locale(ctx)
        await ctx.send(
            choices=[
                {"name": tr("Account name changes", loc), "value": "account_changes"},
            ]
        )

    @dm_settings_cmd.autocomplete("toggle")
    async def dm_settings_autocomplete_toggle(self, ctx: AutocompleteContext):
        """Provide autocomplete options for enable/disable toggle."""
        loc = ctx_locale(ctx)
        await ctx.send(
            choices=[
                {"name": tr("Enable", loc), "value": "enable"},
                {"name": tr("Disable", loc), "value": "disable"}
            ]
        )
    
    @slash_command(name="language",
                   description=ldesc("Choose the language the bot uses when it replies to you or DMs you"))
    @slash_option(name="language",
                  description=ldesc("The language you want the bot to use with you"),
                  required=True,
                  opt_type=OptionType.STRING,
                  choices=[SlashCommandChoice(name=LOCALE_NAMES[code], value=code) for code in LOCALES])
    async def language_cmd(self, ctx: SlashContext, language: str):
        """
        Store the language the bot uses for this user's replies and DMs.

        Same ``user_configurations`` key (``language``) as the website's
        language switch, so either one changes both. Posts in a clan's
        channels follow the clan's own setting, not this.
        """
        self._refresh_session()
        choice = normalize_locale(language)
        user = session.query(User).filter_by(discord_id=str(ctx.user.id)).first()
        if not user:
            await try_create_user(ctx=ctx)
            user = session.query(User).filter_by(discord_id=str(ctx.user.id)).first()
        if not user:
            return await ctx.send(
                tr("Unable to resolve your DropTracker account. Please try again later.", ctx_locale(ctx)),
                ephemeral=True,
            )

        _set_user_config(user.user_id, LANGUAGE_KEY, choice)
        session.commit()
        forget_user_locale(ctx.author.id)

        embed = Embed(
            title=tr("Language updated", choice),
            description=tr(
                "I'll reply to you and send you DMs in **{language}** from now on. "
                "Posts in a clan's channels follow that clan's own language setting.",
                choice, language=LOCALE_NAMES[choice],
            ),
        )
        await ctx.send(embed=embed, ephemeral=True)

    @slash_command(name="pingme",
                   description=ldesc("Toggle whether or not you want to be pinged when your submissions are sent to Discord"))
    @slash_option(name="type",
                  description=ldesc("Select whether you want to toggle global, or clan-specific pings."),
                  required=True,
                  opt_type=OptionType.STRING,
                  autocomplete=True)
    async def pingme_cmd(self, ctx: SlashContext, type: str):
        """
        Configure ping settings for submission notifications.
        
        Allows users to control when they get pinged by the bot for their
        submissions in different contexts (global, group, or nowhere).
        
        Args:
            ctx (SlashContext): The slash command context
            type (str): Ping type ("global", "group", "everywhere")
        """
        self._refresh_session()
        loc = ctx_locale(ctx)
        user = session.query(User).filter_by(discord_id=str(ctx.user.id)).first()
        if not user:
            await try_create_user(ctx=ctx)
            user = session.query(User).filter(User.discord_id == ctx.author.id).first()
            
        if type == "global":
            user.global_ping = not user.global_ping
            session.commit()
            if user.global_ping:
                embed = Embed(title=tr("Success!", loc),
                              description=tr("You will now be pinged when your submissions are sent to Discord.", loc))
                await ctx.send(embed=embed, ephemeral=True)
            else:
                embed = Embed(title=tr("Success!", loc),
                              description=tr("You will **no longer** be pinged when your submissions are sent to Discord.", loc))
                await ctx.send(embed=embed, ephemeral=True)
        elif type == "group":
            user.group_ping = not user.group_ping
            session.commit()
            if user.group_ping:
                embed = Embed(title=tr("Success!", loc),
                              description=tr("You will now be pinged when your submissions are sent to Discord.", loc))
                await ctx.send(embed=embed, ephemeral=True)
            else:
                embed = Embed(title=tr("Success!", loc),
                              description=tr("You will **no longer** be pinged when your submissions are sent to Discord.", loc))
                await ctx.send(embed=embed, ephemeral=True)
        elif type == "everywhere":
            user.never_ping = not user.never_ping
            session.commit()
            if user.never_ping:
                embed = Embed(title=tr("Success!", loc),
                              description=tr("You will **no longer** be pinged `anywhere` when your submissions are sent to Discord.", loc))
                await ctx.send(embed=embed, ephemeral=True)
            else:
                embed = Embed(title=tr("Success!", loc),
                              description=tr("You **will now be pinged** `anywhere` when your submissions are sent to Discord.", loc))
                await ctx.send(embed=embed, ephemeral=True)

    @pingme_cmd.autocomplete("type")
    async def pingme_autocomplete_type(self, ctx: AutocompleteContext):
        """Provide autocomplete options for ping types."""
        loc = ctx_locale(ctx)
        await ctx.send(
            choices=[
                {"name": tr("Globally", loc), "value": "global"},
                {"name": tr("In my group", loc), "value": "group"},
                {"name": tr("Everywhere", loc), "value": "everywhere"}
            ]
        )
    
    @slash_command(name="hideme",
                   description=ldesc("Toggle whether or not you will appear anywhere in the global discord server / side panel / etc."))
    @slash_option(name="account",
                  description=ldesc("Select which of your accounts you want to hide from our global listings (all for all)."),
                  required=True,
                  opt_type=OptionType.STRING,
                  autocomplete=True)
    async def hideme_cmd(self, ctx: SlashContext, account: str):
        """
        Configure visibility settings for accounts in public listings.
        
        Allows users to hide their accounts from global leaderboards and
        public displays while still participating in group activities.
        
        Args:
            ctx (SlashContext): The slash command context
            account (str): Account name to hide, or "all" for all accounts
        """
        self._refresh_session()
        loc = ctx_locale(ctx)
        user = session.query(User).filter_by(discord_id=str(ctx.user.id)).first()
        if not user:
            await try_create_user(ctx=ctx)
            user = session.query(User).filter_by(discord_id=str(ctx.user.id)).first()
        if not user:
            return await ctx.send(tr("Unable to resolve your DropTracker account. Please try again later.", loc), ephemeral=True)

        if account == "all":
            user.hidden = not user.hidden
            session.commit()
            _main_account_changed(user.user_id)
            if user.hidden:
                embed = Embed(title=tr("Success!", loc),
                              description=tr("All of your accounts will **no longer** be visible in our global listings.\nYou can also manage this from the website account settings page.", loc))
                return await ctx.send(embed=embed, ephemeral=True)
            else:
                embed = Embed(title=tr("Success!", loc),
                              description=tr("All of your accounts will now **be visible** in our global listings.\nYou can also manage this from the website account settings page.", loc))
                return await ctx.send(embed=embed, ephemeral=True)
        else:
            # Only among the caller's own accounts: autocomplete offers just
            # those, but Discord accepts any typed value, and a global name
            # lookup let anyone hide or unhide someone else's account.
            owned = session.query(Player).filter(Player.user_id == user.user_id).all()
            player = pick_player_by_rsn(owned, account)
            if not player:
                return await ctx.send(tr("You don't have any accounts by that name.", loc), ephemeral=True)
            player.hidden = not player.hidden
            session.commit()
            _main_account_changed(user.user_id)
            if player.hidden:
                embed = Embed(title=tr("Success!", loc),
                              description=tr("Your account, `{player}` will **no longer** be visible in our global listings.\nYou can also change this from your website account page.", loc,
                                             player=player.player_name))
                return await ctx.send(embed=embed, ephemeral=True)
            else:
                embed = Embed(title=tr("Success!", loc),
                              description=tr("Your account, `{player}` will now **be visible** in our global listings.\nYou can also change this from your website account page.", loc,
                                             player=player.player_name))
                return await ctx.send(embed=embed, ephemeral=True)

    @hideme_cmd.autocomplete("account")
    async def hideme_autocomplete_account(self, ctx: AutocompleteContext):
        """Provide autocomplete options for user accounts."""
        self._refresh_session()
        all_accounts = tr("All accounts", ctx_locale(ctx))
        user = session.query(User).filter_by(discord_id=str(ctx.user.id)).first()
        
        if not user:
            # User not found in database
            return await ctx.send(
                choices=[{"name": all_accounts, "value": "all"}]
            )
        
        # Query for the user's accounts
        accounts = session.query(Player).filter_by(user_id=user.user_id).all()
        
        # Always include "All accounts" option
        choices = [{"name": all_accounts, "value": "all"}]
        
        # Add player accounts if they exist
        if accounts:
            choices.extend([
                {"name": account.player_name, "value": account.player_name}
                for account in accounts
            ])
        
        return await ctx.send(choices=choices)
            
    @slash_command(name="accounts",
                   description=ldesc("View your currently claimed RuneScape character names, if you have any"))
    @slash_option(name="main",
                  description=ldesc("Pick your main account. Used for your Discord nickname and voice time points."),
                  required=False,
                  opt_type=OptionType.STRING,
                  autocomplete=True)
    async def user_accounts_cmd(self, ctx: SlashContext, main: str = None):
        """
        Display all accounts claimed by the user.
        
        Shows a list of all OSRS accounts associated with the user's Discord account,
        including their IDs and last update times.
        
        Args:
            ctx (SlashContext): The slash command context
        """
        self._refresh_session()
        loc = ctx_locale(ctx)
        user = session.query(User).filter_by(discord_id=str(ctx.user.id)).first()
        if not user:
            await try_create_user(ctx=ctx)
            user = session.query(User).filter(User.discord_id == ctx.author.id).first()
            
        main_note = None
        if main:
            main_note = await asyncio.to_thread(_pick_main_account, user.user_id, main, loc)
        accounts = session.query(Player).filter_by(user_id=user.user_id)
        account_names = ""
        count = 0
        if accounts:
            for account in accounts:
                count += 1
                last_updated_unix = format_time_since_update(account.date_updated)
                account_names += tr("`{name}` (id: {id})\n> Last updated: {when}", loc,
                                    name=account.player_name.strip(), id=account.player_id,
                                    when=last_updated_unix) + "\n"
                
        account_emb = Embed(title=tr("Your Registered Accounts:", loc),
                            description=account_names + tr("(total: `{count}`)", loc, count=count))
        claim_rsn_id = await get_command_id(self.bot, "claim-rsn")
        if claim_rsn_id and claim_rsn_id != "`command not yet added`":
            claim_rsn_mention = f"</claim-rsn:{claim_rsn_id}>"
        else:
            claim_rsn_mention = "`/claim-rsn`"
        account_emb.add_field(name="/claim-rsn",value=tr("To claim another, you can use the {command} command.", loc, command=claim_rsn_mention), inline=False)
        account_emb.add_field(name="/unclaim-rsn", value=tr("To remove an account, use the `/unclaim-rsn` command.", loc), inline=False)
        if main_note:
            account_emb.add_field(name=tr("Main account", loc), value=main_note, inline=False)
        account_emb.set_footer(text="https://www.droptracker.io/")
        await ctx.send(embed=account_emb, ephemeral=True)

    @user_accounts_cmd.autocomplete("main")
    async def accounts_main_autocomplete(self, ctx: AutocompleteContext):
        loc = ctx_locale(ctx)
        choices = await asyncio.to_thread(_main_account_choices, str(ctx.user.id), loc)
        return await ctx.send(choices=choices[:25])
    
    @slash_command(name="claim-rsn",
                    description=ldesc("Claim ownership of your RuneScape account names in the DropTracker database"))
    @slash_option(name="rsn",
                  opt_type=OptionType.STRING,
                  description=ldesc("Please type the in-game-name of the account you want to claim, **exactly as it appears**!"),
                  required=True)
    async def claim_rsn_command(self, ctx: SlashContext, rsn: str):
        """
        Claim ownership of a RuneScape account.
        
        Associates an OSRS account with the user's Discord account, allowing
        them to receive notifications and participate in group activities.
        
        Args:
            ctx (SlashContext): The slash command context
            rsn (str): The RuneScape username to claim
        """
        self._refresh_session()
        loc = ctx_locale(ctx)
        user = session.query(User).filter_by(discord_id=str(ctx.user.id)).first()
        if not user:
            # Bot-side creation keeps the DM flow; the shared service would
            # only do the DB portion.
            await try_create_user(ctx=ctx)

        # Shared mutation logic (also behind the website/Activity claim flow).
        result = claim_player(
            rsn,
            discord_id=str(ctx.user.id),
            username=ctx.user.username,
            guild_id=ctx.guild.id if ctx.guild else None,
        )
        status = result["status"]

        if status == "not_found":
            embed = Embed(title=tr("Player not found!", loc),
                          description=tr(
                              "`{rsn}` was not yet found in our database.\n"
                              "A player must have first used our plugin to be claimed on Discord.\n"
                              "To fix:\n"
                              "1. Install the [DropTracker Plugin](https://www.droptracker.io/runelite) on RuneLite\n"
                              "2. Receive some loot, or another achievement in-game with the plugin enabled\n"
                              "3. Then, try using {command} again!\n\n"
                              "-# P.S.: Turn on **Use API** (plugin settings, under Advanced) for the most reliable tracking. "
                              "[Why?](https://www.droptracker.io/docs/runelite-plugin#api-connections-recommended)",
                              loc, rsn=rsn,
                              command=f"</claim-rsn:{await get_command_id(self.bot, 'claim-rsn')}>",
                          ))
            return await ctx.send(embeds=embed,ephemeral=True)
        joined_time = _time_since_iso(result.get("claimed_at"))
        if status == "claimed_by_other":
            owner_discord_id = result.get("owner_discord_id")
            await ctx.send(tr("Uh-oh!\n"
                              "It looks like somebody else may have claimed your account {when}!\n"
                              "{owner} (discord id: {owner_id}) currently owns it in our database.\n"
                              "If this is some type of mistake, please reach out in our discord server:\n"
                              "https://discord.gg/droptracker",
                              loc, when=joined_time, owner=f"<@{owner_discord_id}>", owner_id=owner_discord_id),
                        ephemeral=True)
        elif status == "already_yours":
            # Users re-run this command to fix "my drops aren't showing up in
            # our clan channel". claim_player attaches the guild's group when
            # that sticks; when the group is WOM-backed it deliberately does
            # not, because its roster owns the membership — say so, since
            # re-claiming will never fix it (support ticket 413).
            player_name = result.get("player_name")
            group_status = result.get("group_status")
            group_name = result.get("group_name")
            is_real_group = result.get("group_id") not in (None, 2)
            embed = Embed(
                title=tr("Already claimed", loc),
                # joined_time is a Discord <t:..:R> stamp -> "2 months ago".
                description=tr("**{player}** has been linked to your Discord account {when}.", loc,
                               player=player_name, when=joined_time)
                if joined_time
                else tr("**{player}** is already linked to your Discord account.", loc, player=player_name),
            )
            if group_status == "attached" and is_real_group:
                embed.add_field(
                    name=tr("Group", loc),
                    value=tr("You've now also been added to **{group}**.", loc, group=group_name),
                    inline=False,
                )
            elif group_status == "wom_managed":
                wom_id = result.get("group_wom_id")
                wom_url = f"https://wiseoldman.net/groups/{wom_id}"
                embed.add_field(
                    name=tr("Not seeing your drops in {group}?", loc, group=group_name),
                    value=tr(
                        "**{group}** builds its member list from its "
                        "[Wise Old Man group]({wom_url}) — not from claiming. "
                        "Claiming links `{player}` to you and tracks it on the website; "
                        "posting in this server's channels needs the account on that roster.\n\n"
                        "Ask a clan leader to add `{player}` on "
                        "[wiseoldman.net]({wom_url}). The member list refreshes every "
                        "12 hours (6 for subscribed groups), or straight away if a leader "
                        "runs `/sync-wom` (once a day).",
                        loc, group=group_name, wom_url=wom_url, player=player_name,
                    ),
                    inline=False,
                )
            elif group_status == "opted_out" and is_real_group:
                embed.add_field(
                    name=tr("Group", loc),
                    value=tr(
                        "You left **{group}** on the website, so `{player}` stays out "
                        "of it. To rejoin, open your account settings on "
                        "droptracker.io: https://www.droptracker.io/settings",
                        loc, group=group_name, player=player_name,
                    ),
                    inline=False,
                )
            elif group_status == "in_group" and is_real_group:
                embed.add_field(
                    name=tr("Group", loc),
                    value=tr(
                        "You're already a member of **{group}**, so new drops "
                        "should post in this server. If they aren't, open a ticket "
                        "in our Discord and we'll take a look.",
                        loc, group=group_name,
                    ),
                    inline=False,
                )
            embed.add_field(
                name=tr("Something not seem right?", loc),
                value=tr("Please reach out in our discord server:\nhttps://discord.gg/droptracker", loc),
                inline=False,
            )
            embed.set_footer(text=tr("Powered by the DropTracker | https://www.droptracker.io/", loc))
            await ctx.send(embed=embed, ephemeral=True)
        elif status == "claimed":
            embed = Embed(title=tr("Success!", loc),
                          description=tr("Your in-game name has been successfully associated with your Discord account.\n"
                                         "That's it!", loc))
            if result.get("group_id") and result["group_id"] != 2:
                embed.add_field(name=tr("Group", loc),
                                value=tr("You've been added to **{group}**.", loc, group=result.get('group_name')),
                                inline=False)
            embed.add_field(name=tr("What's next?", loc), value=tr(
                "**Configure your account settings**\n"
                "You can visit [our website](https://www.droptracker.io/), and sign-in with your Discord account to access privacy and visibility settings for your characters.\n"
                "**Do you have {emoji} 83 Construction?**\n"
                "> You can visit your Adventure Log (Achievement Gallery room of your own POH) to load all of your existing personal bests into our database instantly.\n"
                "**Open your Collection Log**\n"
                "> Upload all (un)locked Collection Log slots instantly--just open the interface with our plugin enabled, then visit [your profile]({profile_url})!",
                loc, emoji=app_emoji('construction'), profile_url=player_url(result.get('player_id')),
            ), inline=False)
            embed.set_thumbnail(url="https://www.droptracker.io/img/droptracker-small.gif")
            embed.set_footer(text=tr("Powered by the DropTracker | https://www.droptracker.io/", loc))
            await ctx.send(embed=embed, ephemeral=True)
        else:
            await ctx.send(tr("An error occurred claiming your account.\n"
                              "Try again later, or reach out in our Discord server", loc),
                           ephemeral=True)

    @slash_command(name="unclaim-rsn",
                    description=ldesc("Remove a RuneScape account name from your Discord account"))
    @slash_option(name="rsn",
                  opt_type=OptionType.STRING,
                  description=ldesc("The in-game name of the account you want to unclaim"),
                  required=True,
                  autocomplete=True)
    async def unclaim_rsn_command(self, ctx: SlashContext, rsn: str):
        """
        Unclaim a RuneScape account from the user's Discord account.

        Removes the association between an OSRS account and the user's Discord
        account, and removes the player from any groups they were added to via
        claiming.

        Args:
            ctx (SlashContext): The slash command context
            rsn (str): The RuneScape username to unclaim
        """
        self._refresh_session()
        loc = ctx_locale(ctx)
        user = session.query(User).filter_by(discord_id=str(ctx.user.id)).first()

        if not user:
            return await ctx.send(tr("You don't have any accounts associated with your Discord account.", loc),
                                  ephemeral=True)

        # Shared mutation logic (also behind the website unclaim endpoint).
        result = unclaim_player(discord_id=str(ctx.user.id), rsn=rsn)
        status = result["status"]

        if status == "not_found":
            return await ctx.send(
                tr("`{rsn}` was not found in our database.", loc, rsn=rsn),
                ephemeral=True
            )

        if status == "not_yours":
            return await ctx.send(
                tr("`{player}` is not currently claimed by your Discord account.", loc, player=result.get('player_name')),
                ephemeral=True
            )

        if status != "unclaimed":
            return await ctx.send(
                tr("An error occurred while unclaiming your account. Please try again later.", loc),
                ephemeral=True
            )

        embed = Embed(
            title=tr("Account unclaimed", loc),
            description=tr("`{player}` has been removed from your Discord account.\n"
                           "You can re-claim it at any time using {command}.", loc,
                           player=result.get('player_name'),
                           command=f"</claim-rsn:{await get_command_id(self.bot, 'claim-rsn')}>")
        )
        embed.set_footer(text=tr("Powered by the DropTracker | https://www.droptracker.io/", loc))
        await ctx.send(embed=embed, ephemeral=True)

    @unclaim_rsn_command.autocomplete("rsn")
    async def unclaim_rsn_autocomplete(self, ctx: AutocompleteContext):
        """Provide autocomplete options from the user's currently claimed accounts."""
        self._refresh_session()
        user = session.query(User).filter_by(discord_id=str(ctx.user.id)).first()

        if not user:
            return await ctx.send(choices=[])

        accounts = session.query(Player).filter_by(user_id=user.user_id).all()

        if not accounts:
            return await ctx.send(choices=[])

        return await ctx.send(choices=[
            {"name": account.player_name, "value": account.player_name}
            for account in accounts
        ])

    @slash_command(
        name="sync-wom",
        description=ldesc("Refresh this group's member list from WiseOldMan now (once every 24 hours)"),
    )
    async def sync_wom_cmd(self, ctx: SlashContext):
        """
        Trigger a WiseOldMan membership sync for the group linked to this Discord server.

        Available to guild administrators and users listed in the group's ``authed_users``
        configuration.  One manual refresh per group per 24 hours (the scheduled sync runs
        every 12 hours, 6 for subscribed groups), so the admin confirms before spending it.
        The response is deferred so the interaction won't time out during a long sync.
        """
        self._refresh_session()
        loc = ctx_locale(ctx)

        if not ctx.guild_id:
            return await ctx.send(
                tr("This command must be used inside your group's Discord server.", loc),
                ephemeral=True,
            )

        guild = session.query(Guild).filter(Guild.guild_id == str(ctx.guild_id)).first()
        if not guild or not guild.group_id:
            return await ctx.send(
                tr("This Discord server is not linked to a DropTracker group.", loc),
                ephemeral=True,
            )

        group = session.query(Group).filter(Group.group_id == guild.group_id).first()
        if not group or not group.wom_id:
            return await ctx.send(
                tr("The linked group has no WOM ID configured.", loc),
                ephemeral=True,
            )

        # Authorization: guild administrator, or a group role with members.manage
        # (suggestion #275; this was the flat authed_users list).
        if not await has_group_permission(ctx, group, "members.manage"):
            return await ctx.send(
                tr("You are not authorized to request a WOM sync for this group.", loc),
                ephemeral=True,
            )

        await ctx.defer(ephemeral=True)

        from interactions import ActionRow, Button, ButtonStyle
        from db.ops import (
            WomRosterUnavailable,
            manual_wom_sync_cooldown_remaining,
            sync_group_from_wom_with_stats,
        )

        group_name = group.group_name
        wom_group_id = int(group.wom_id)

        def _cooldown_embed(remaining: int) -> Embed:
            hours, rem = divmod(int(remaining), 3600)
            minutes = max(1, rem // 60)
            time_str = f"{hours}h {minutes}m" if hours else f"{minutes}m"
            return Embed(
                title=tr("Manual refresh already used", loc),
                description=tr(
                    "**{group}** has used its manual refresh for today.\n"
                    "You can refresh again in **{time}**. The member list still "
                    "updates automatically in the meantime.",
                    loc, group=group_name, time=time_str,
                ),
                color=0xE67E22,
            )

        remaining = manual_wom_sync_cooldown_remaining(int(group.group_id))
        if remaining > 0:
            return await ctx.send(embed=_cooldown_embed(remaining), ephemeral=True)

        # One manual refresh a day, so make sure the admin means it.
        token = f"womsync:{ctx.id}"
        row = ActionRow(
            Button(style=ButtonStyle.GREEN, label=tr("Refresh now", loc), custom_id=f"{token}:go"),
            Button(style=ButtonStyle.GREY, label=tr("Cancel", loc), custom_id=f"{token}:cancel"),
        )
        prompt = await ctx.send(
            embed=Embed(
                title=tr("Refresh members from WiseOldMan?", loc),
                description=tr(
                    "**{group}**'s member list updates automatically (every 12 hours, "
                    "or every 6 for subscribed groups).\n\n"
                    "You can request an instant refresh **once every 24 hours**. "
                    "Use it now?",
                    loc, group=group_name,
                ),
                color=0x3498DB,
            ),
            components=[row],
            ephemeral=True,
        )
        try:
            pressed = await self.bot.wait_for_component(messages=prompt, components=row, timeout=60)
        except asyncio.TimeoutError:
            return await ctx.edit(
                prompt, content=tr("No refresh was run, and your daily refresh is still available.", loc),
                embeds=[], components=[],
            )
        btn_ctx = pressed.ctx
        if btn_ctx.custom_id.endswith(":cancel"):
            return await btn_ctx.edit_origin(
                content=tr("Cancelled. Your daily refresh is still available.", loc), embeds=[], components=[],
            )
        await btn_ctx.edit_origin(
            content=tr("Refreshing from WiseOldMan…", loc), embeds=[], components=[],
        )

        try:
            result = await sync_group_from_wom_with_stats(wom_id=wom_group_id)
        except WomRosterUnavailable as e:
            return await ctx.send(str(e), ephemeral=True)
        except Exception as e:
            print(f"WOM sync failed for WOM group {wom_group_id}: {e}")
            return await ctx.send(
                tr("WOM sync failed — please try again in a few minutes. "
                   "Your daily refresh has not been used.", loc),
                ephemeral=True,
            )

        if result["on_cooldown"]:
            return await ctx.send(
                embed=_cooldown_embed(result["cooldown_remaining_seconds"]), ephemeral=True)

        added = result["added"]
        removed = result["removed"]

        def _player_list(names, max_shown=15):
            if not names:
                return tr("None", loc)
            shown = names[:max_shown]
            extra = len(names) - max_shown
            text = ", ".join(f"`{n}`" for n in shown)
            if extra > 0:
                text += " " + tr("*(+{count} more)*", loc, count=extra)
            return text

        embed = Embed(
            title=tr("WOM Sync Complete", loc),
            description=tr("Membership sync with WiseOldMan finished for **{group}**.", loc,
                           group=result['group_name']),
            color=0x2ECC71,
        )
        embed.add_field(name=tr("Total Members", loc), value=str(result["total_members"]), inline=True)
        embed.add_field(name=tr("Added", loc), value=str(len(added)), inline=True)
        embed.add_field(name=tr("Removed", loc), value=str(len(removed)), inline=True)

        if added:
            embed.add_field(name=tr("New Members", loc), value=_player_list(added), inline=False)
        if removed:
            embed.add_field(name=tr("Removed Members", loc), value=_player_list(removed), inline=False)

        if result["skipped_removals"]:
            embed.add_field(
                name=tr("Warning: Removal Pass Skipped", loc),
                value=tr(
                    "WOM returned an incomplete member list — no members were removed "
                    "this cycle to prevent incorrectly evicting valid members.", loc,
                ),
                inline=False,
            )

        embed.set_footer(
            text=tr("WOM ID: {wom_id} • Duration: {seconds}s", loc, wom_id=result['wom_id'],
                    seconds=f"{result['duration_seconds']:.1f}")
        )
        await ctx.send(embed=embed, ephemeral=True)
    @slash_command(name="clan-log",
                   description=ldesc("See which boss uniques your clan has obtained, and what's still missing"))
    @slash_option(name="period",
                  description=ldesc("all, a year like 2026, or a month like 2026-08 (default: your clan's setting)"),
                  required=False,
                  opt_type=OptionType.STRING)
    async def clan_log_cmd(self, ctx: SlashContext, period: str = ""):
        """Post the clan's unique-completion card.

        Public rather than ephemeral: a completion board is something a clan
        shows each other, and the reason the standing-message config exists at
        all is that people want it visible. The card is rendered from the
        stored board, so this costs a screenshot at worst and a Redis hit at
        best — never a recompute.
        """
        self._refresh_session()
        loc = ctx_locale(ctx)

        from interactions import ActionRow, Button, ButtonStyle
        from services.clan_log import is_valid_period
        from services.clan_log_discord import (
            board_url, build_card_payload, standing_period_for,
        )

        period = (period or "").strip()
        if period and not is_valid_period(period):
            return await ctx.send(
                tr("That period doesn't look right — use `all`, a year like `2026`, "
                   "or a month like `2026-08`.", loc),
                ephemeral=True,
            )

        group = self._get_group_for_guild(ctx.guild_id)
        if not group:
            return await ctx.send(
                tr("This Discord server isn't linked to a DropTracker clan yet.", loc),
                ephemeral=True,
            )

        # No period asked for: show the window the clan picked for its
        # standing message (clan_log_period), all-time unless they changed it.
        if not period:
            period = standing_period_for(session, group.group_id)

        # Rendering the card is a headless screenshot; Discord's 3s window is
        # not enough on a cold cache.
        await ctx.defer()
        # Past the (public) defer, everything lands in the channel.
        public_loc = group_locale(session, group.group_id)

        text, file, _state_hash = await build_card_payload(session, group.group_id, period,
                                                             loc=public_loc)
        if text is None:
            return await ctx.send(
                tr("This clan doesn't have a Clan Log yet — it's built the first time "
                   "we sweep your drops. Ask an admin to enable it, or check back shortly.", public_loc),
                ephemeral=True,
            )

        components = ActionRow(
            Button(label=tr("Open the full board", public_loc), style=ButtonStyle.URL,
                   url=board_url(group.group_id, period))
        )
        if file is not None:
            return await ctx.send(content=text, files=file, components=components)
        return await ctx.send(content=text, components=components)

    @slash_command(name="clan-stats",
                   description=ldesc("Your clan's stats and standout members for a month, a year or all time"))
    @slash_option(name="period",
                  description=ldesc("a month like 2026-10, a year like 2026, or all (default: this month)"),
                  required=False,
                  opt_type=OptionType.STRING)
    async def clan_stats_cmd(self, ctx: SlashContext, period: str = ""):
        """Post the clan's stats card (suggestion #224).

        Public, like /clan-log: standouts are something a clan shows each
        other. The payload is the website's stats page, cached server-side,
        so a repeat costs a Redis read; the first view of a month can take a
        few seconds, hence the defer.
        """
        self._refresh_session()
        loc = ctx_locale(ctx)

        from interactions import ActionRow, Button, ButtonStyle
        from services.group_stats import get_group_stats, parse_period
        from services.group_stats_discord import build_embed, stats_url

        period = (period or "").strip().lower()
        window = parse_period(period or None)
        if window is None:
            return await ctx.send(
                tr("That period doesn't look right. Use a month like `2026-10`, "
                   "a year like `2026`, or `all`.", loc),
                ephemeral=True,
            )

        group = self._get_group_for_guild(ctx.guild_id)
        if not group:
            return await ctx.send(
                tr("This Discord server isn't linked to a DropTracker clan yet.", loc),
                ephemeral=True,
            )

        await ctx.defer()
        public_loc = group_locale(session, group.group_id)
        payload = await get_group_stats(group.group_id, window.period)
        card = build_embed(payload, public_loc) if payload else None
        if card is None:
            return await ctx.send(tr("No stats for that period yet.", public_loc), ephemeral=True)

        embed = Embed(title=card["title"], url=card["url"],
                      description=card["description"], color=card["color"])
        for field in card["fields"]:
            embed.add_field(name=field["name"], value=field["value"], inline=field["inline"])
        embed.set_footer(text=card["footer"]["text"])
        components = ActionRow(
            Button(label=tr("Open the full breakdown", public_loc), style=ButtonStyle.URL,
                   url=stats_url(group.group_id, window.period))
        )
        return await ctx.send(embed=embed, components=components)


# --------------------------------------------------------------------------- #
# Main account pick (dev-tracker #47 t504). Own private sessions, run in a
# thread: never the shared scoped session, never on the event loop.
# --------------------------------------------------------------------------- #
_AUTO_MAIN = "__auto__"


def _main_account_choices(discord_id: str, loc) -> list:
    from db.models.base import Session as _Session

    with _Session() as s:
        user = s.query(User).filter(User.discord_id == str(discord_id)).first()
        if user is None:
            return []
        players = (s.query(Player).filter(Player.user_id == user.user_id)
                   .order_by(Player.player_name.asc()).all())
        choices = [{"name": tr("Automatic (most recently played)", loc), "value": _AUTO_MAIN}]
        hide_all = bool(user.hidden)
        choices += [{"name": p.player_name, "value": str(p.player_id)}
                    for p in players if not p.hidden and not hide_all
                    and (getattr(p, "world", None) or "main") != "hardcore"]
        return choices


def _pick_main_account(user_id: int, value: str, loc) -> str:
    from db.main_accounts import set_choice, user_changed
    from db.models.base import Session as _Session

    with _Session() as s:
        player_id = None
        if value != _AUTO_MAIN:
            player = None
            if str(value).isdigit():
                player = s.query(Player).filter(Player.player_id == int(value),
                                                Player.user_id == user_id).first()
            if player is None:
                owned = s.query(Player).filter(Player.user_id == user_id).all()
                player = pick_player_by_rsn(owned, value)
            if player is None:
                return tr("You don't have any accounts by that name.", loc)
            player_id = player.player_id
        result = set_choice(s, user_id, player_id)
        if result == "hidden":
            return tr("Hidden accounts can't be your main account.", loc)
        if result != "ok":
            return tr("You don't have any accounts by that name.", loc)
        s.commit()
        user_changed(user_id)
        if player_id is None:
            return tr("Your main account is now picked automatically: the one you played most recently in each clan.", loc)
        name = s.query(Player.player_name).filter(Player.player_id == player_id).scalar()
        return tr("`{name}` is now your main account. It is used for your Discord nickname and voice time points.",
                  loc, name=name)

