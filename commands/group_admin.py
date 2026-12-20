"""
Group Admin Commands Module

Contains slash commands for authorized group admins to manually adjust
group-specific points for their members, with full audit logging.

Authorization requires one of:
  - Discord ADMINISTRATOR permission in the guild
  - Discord ID listed in the group's `authed_users` GroupConfiguration entry

The confirmation of an adjustment is posted for the whole channel unless the
group turned on private points replies (`points_ephemeral_messages`, see
`utils/group_config.points_replies_ephemeral`). Refusals and errors are always
private: they record nothing that happened.

Classes:
    GroupAdminCommands: Extension containing group admin point management commands

Author: joelhalen
"""

import json
import time
from datetime import datetime

from interactions import (
    AutocompleteContext, SlashContext, Embed, OptionType,
    Extension, slash_command, slash_option,
)
from sqlalchemy import desc

from db.models import (
    session, User, Group, Guild, Player, PlayerPoints, Log,
)
from utils import group_config
from utils.format import find_player_by_rsn, pick_player_by_rsn, rsn_contains
from utils.i18n import ctx_locale, group_locale, ldesc, tr

from .utils import has_group_permission

# entry_type sentinel that marks a PlayerPoints row as an admin manual adjustment
ADMIN_MANUAL_ENTRY_TYPE = 99


class GroupAdminCommands(Extension):
    """
    Extension containing group admin commands for managing member points.

    Commands require the invoking user to be a Discord guild administrator or
    to appear in the group's ``authed_users`` GroupConfiguration list.
    """

    def __init__(self, bot):
        self.bot = bot

    def _refresh_session(self):
        """Drop stale ORM state before handling a new interaction.

        ``expire_all()``, never ``session.remove()`` -- the scoped session is
        shared by every coroutine in this bot, and tearing it down detaches
        objects other tasks hold across an await (see
        ``commands/user.py._refresh_session`` for the incident this caused).
        The autocompletes here run this once per keystroke.
        """
        session.expire_all()

    def _get_group_for_guild(self, guild_id):
        if not guild_id:
            return None
        guild = session.query(Guild).filter(Guild.guild_id == str(guild_id)).first()
        if not guild or not guild.group_id:
            return None
        return session.query(Group).filter(Group.group_id == guild.group_id).first()

    def _player_in_group(self, player: Player, group: Group) -> bool:
        return group in player.groups

    def _resolve_target(self, group: Group, typed: str):
        """(player, in_group) for an RSN an admin typed.

        The group's own member wins, so a wom_temp stub on the roster is picked
        over a same-named account outside it; otherwise any tracked player, so
        the reply can say "not a member" rather than "not found". Both steps
        treat '-', '_' and ' ' as one character, as the game does.
        """
        member = pick_player_by_rsn(group.get_players(), typed)
        if member is not None:
            return member, True
        target = find_player_by_rsn(session, Player, typed)
        return target, bool(target is not None and self._player_in_group(target, group))

    def _write_audit_log(
        self,
        action: str,
        actor_discord_id,
        actor_user_id,
        player_name: str,
        player_id: int,
        group_name: str,
        group_id: int,
        amount: int,
        reason: str,
        entry_id: int,
    ):
        details = json.dumps({
            "action": action,
            "actor_discord_id": str(actor_discord_id),
            "actor_user_id": actor_user_id,
            "player_name": player_name,
            "player_id": player_id,
            "group_name": group_name,
            "group_id": group_id,
            "amount": amount,
            "reason": reason,
            "entry_id": entry_id,
        })
        log_entry = Log(
            level="INFO",
            source="group_admin_points",
            message=(
                f"{action.upper()}: <@{actor_discord_id}> adjusted "
                f"{player_name}'s points by {amount:+d} in {group_name} "
                f"(reason: {reason})"
            ),
            details=details,
            timestamp=int(time.time()),
        )
        session.add(log_entry)

    # ------------------------------------------------------------------
    # /add-group-points
    # ------------------------------------------------------------------

    @slash_command(
        name="add-group-points",
        description=ldesc("Add points to a group member's balance (group admins only)"),
    )
    @slash_option(
        name="player",
        description=ldesc("RuneScape account name of the group member"),
        opt_type=OptionType.STRING,
        required=True,
        autocomplete=True,
    )
    @slash_option(
        name="amount",
        description=ldesc("Number of points to add (1 – 1,000,000)"),
        opt_type=OptionType.INTEGER,
        required=True,
        min_value=1,
        max_value=1_000_000,
    )
    @slash_option(
        name="reason",
        description=ldesc("Reason for this manual adjustment (3 – 120 characters)"),
        opt_type=OptionType.STRING,
        required=True,
        min_length=3,
        max_length=120,
    )
    async def add_group_points_cmd(
        self, ctx: SlashContext, player: str, amount: int, reason: str
    ):
        self._refresh_session()
        loc = ctx_locale(ctx)

        if not ctx.guild_id:
            return await ctx.send(
                tr("This command must be used inside your group's Discord server.", loc),
                ephemeral=True,
            )

        group = self._get_group_for_guild(ctx.guild_id)
        if not group:
            return await ctx.send(
                tr("This Discord server is not linked to a DropTracker group.", loc),
                ephemeral=True,
            )

        actor = session.query(User).filter(
            User.discord_id == str(ctx.author.id)
        ).first()
        # suggestion #275: the points.manage permission, not the flat admin list.
        if not await has_group_permission(ctx, group, "points.manage"):
            return await ctx.send(
                tr("You are not authorized to manage points for this group.", loc),
                ephemeral=True,
            )

        target, in_group = self._resolve_target(group, player)
        if not target:
            return await ctx.send(
                tr("No player named `{player}` was found in the database.", loc, player=player),
                ephemeral=True,
            )

        if not in_group:
            return await ctx.send(
                tr("`{player}` is not a member of **{group}**.", loc,
                   player=target.player_name, group=group.group_name),
                ephemeral=True,
            )

        try:
            entry = PlayerPoints(
                player_id=target.player_id,
                group_id=group.group_id,
                amount=amount,
                reason=f"[Admin] {reason}"[:125],
                entry_type=ADMIN_MANUAL_ENTRY_TYPE,
            )
            session.add(entry)
            session.flush()  # populate entry.id before writing audit log

            self._write_audit_log(
                action="add",
                actor_discord_id=ctx.author.id,
                actor_user_id=actor.user_id if actor else None,
                player_name=target.player_name,
                player_id=target.player_id,
                group_name=group.group_name,
                group_id=group.group_id,
                amount=amount,
                reason=reason,
                entry_id=entry.id,
            )
            session.commit()
        except Exception as e:
            session.rollback()
            print(f"Failed to add points for player {target.player_id} in group {group.group_id}: {e}")
            return await ctx.send(tr("Failed to add points — please try again in a few minutes.", loc), ephemeral=True)

        # Public unless the group made points replies private: then the
        # channel reads it in the group's language, else only the admin does.
        if not group_config.points_replies_ephemeral(session, group.group_id):
            loc = group_locale(session, group.group_id)
        embed = Embed(
            title=tr("Points Added", loc),
            description=tr(
                "Added **{amount}** point(s) to `{player}` in **{group}**.", loc,
                amount=f"{amount:,}", player=target.player_name, group=group.group_name,
            ),
            color=0x2ECC71,
        )
        embed.add_field(name=tr("Reason", loc), value=reason, inline=False)
        embed.add_field(name=tr("Entry ID", loc), value=f"`#{entry.id}`", inline=True)
        embed.add_field(name=tr("Performed by", loc), value=f"<@{ctx.author.id}>", inline=True)
        embed.set_footer(text=tr("This adjustment has been recorded in the audit log.", loc))
        await ctx.send(
            embed=embed,
            ephemeral=group_config.points_replies_ephemeral(session, group.group_id),
        )

    @add_group_points_cmd.autocomplete("player")
    async def add_group_points_autocomplete(self, ctx: AutocompleteContext):
        self._refresh_session()
        group = self._get_group_for_guild(ctx.guild_id)
        if not group:
            return await ctx.send(choices=[])

        query = (ctx.input_text or "").strip()
        players = group.get_players()
        if query:
            players = [p for p in players if rsn_contains(p.player_name, query)]

        await ctx.send(choices=[
            {"name": p.player_name, "value": p.player_name}
            for p in players[:25]
        ])

    # ------------------------------------------------------------------
    # /remove-group-points
    # ------------------------------------------------------------------

    @slash_command(
        name="remove-group-points",
        description=ldesc("Remove points from a group member's balance (group admins only)"),
    )
    @slash_option(
        name="player",
        description=ldesc("RuneScape account name of the group member"),
        opt_type=OptionType.STRING,
        required=True,
        autocomplete=True,
    )
    @slash_option(
        name="amount",
        description=ldesc("Number of points to remove (1 – 1,000,000)"),
        opt_type=OptionType.INTEGER,
        required=True,
        min_value=1,
        max_value=1_000_000,
    )
    @slash_option(
        name="reason",
        description=ldesc("Reason for this manual adjustment (3 – 120 characters)"),
        opt_type=OptionType.STRING,
        required=True,
        min_length=3,
        max_length=120,
    )
    async def remove_group_points_cmd(
        self, ctx: SlashContext, player: str, amount: int, reason: str
    ):
        self._refresh_session()
        loc = ctx_locale(ctx)

        if not ctx.guild_id:
            return await ctx.send(
                tr("This command must be used inside your group's Discord server.", loc),
                ephemeral=True,
            )

        group = self._get_group_for_guild(ctx.guild_id)
        if not group:
            return await ctx.send(
                tr("This Discord server is not linked to a DropTracker group.", loc),
                ephemeral=True,
            )

        actor = session.query(User).filter(
            User.discord_id == str(ctx.author.id)
        ).first()
        # suggestion #275: the points.manage permission, not the flat admin list.
        if not await has_group_permission(ctx, group, "points.manage"):
            return await ctx.send(
                tr("You are not authorized to manage points for this group.", loc),
                ephemeral=True,
            )

        target, in_group = self._resolve_target(group, player)
        if not target:
            return await ctx.send(
                tr("No player named `{player}` was found in the database.", loc, player=player),
                ephemeral=True,
            )

        if not in_group:
            return await ctx.send(
                tr("`{player}` is not a member of **{group}**.", loc,
                   player=target.player_name, group=group.group_name),
                ephemeral=True,
            )

        try:
            entry = PlayerPoints(
                player_id=target.player_id,
                group_id=group.group_id,
                amount=-amount,
                reason=f"[Admin] {reason}"[:125],
                entry_type=ADMIN_MANUAL_ENTRY_TYPE,
            )
            session.add(entry)
            session.flush()

            self._write_audit_log(
                action="remove",
                actor_discord_id=ctx.author.id,
                actor_user_id=actor.user_id if actor else None,
                player_name=target.player_name,
                player_id=target.player_id,
                group_name=group.group_name,
                group_id=group.group_id,
                amount=-amount,
                reason=reason,
                entry_id=entry.id,
            )
            session.commit()
        except Exception as e:
            session.rollback()
            print(f"Failed to remove points for player {target.player_id} in group {group.group_id}: {e}")
            return await ctx.send(tr("Failed to remove points — please try again in a few minutes.", loc), ephemeral=True)

        if not group_config.points_replies_ephemeral(session, group.group_id):
            loc = group_locale(session, group.group_id)
        embed = Embed(
            title=tr("Points Removed", loc),
            description=tr(
                "Removed **{amount}** point(s) from `{player}` in **{group}**.", loc,
                amount=f"{amount:,}", player=target.player_name, group=group.group_name,
            ),
            color=0xE74C3C,
        )
        embed.add_field(name=tr("Reason", loc), value=reason, inline=False)
        embed.add_field(name=tr("Entry ID", loc), value=f"`#{entry.id}`", inline=True)
        embed.add_field(name=tr("Performed by", loc), value=f"<@{ctx.author.id}>", inline=True)
        embed.set_footer(text=tr("This adjustment has been recorded in the audit log.", loc))
        await ctx.send(
            embed=embed,
            ephemeral=group_config.points_replies_ephemeral(session, group.group_id),
        )

    @remove_group_points_cmd.autocomplete("player")
    async def remove_group_points_autocomplete(self, ctx: AutocompleteContext):
        self._refresh_session()
        group = self._get_group_for_guild(ctx.guild_id)
        if not group:
            return await ctx.send(choices=[])

        query = (ctx.input_text or "").strip()
        players = group.get_players()
        if query:
            players = [p for p in players if rsn_contains(p.player_name, query)]

        await ctx.send(choices=[
            {"name": p.player_name, "value": p.player_name}
            for p in players[:25]
        ])

    # ------------------------------------------------------------------
    # /group-points-audit
    # ------------------------------------------------------------------

    @slash_command(
        name="group-points-audit",
        description=ldesc("View recent manual point adjustments for this group (group admins only)"),
    )
    @slash_option(
        name="player",
        description=ldesc("Filter by a specific group member (optional)"),
        opt_type=OptionType.STRING,
        required=False,
        autocomplete=True,
    )
    async def group_points_audit_cmd(self, ctx: SlashContext, player: str = None):
        self._refresh_session()
        loc = ctx_locale(ctx)

        if not ctx.guild_id:
            return await ctx.send(
                tr("This command must be used inside your group's Discord server.", loc),
                ephemeral=True,
            )

        group = self._get_group_for_guild(ctx.guild_id)
        if not group:
            return await ctx.send(
                tr("This Discord server is not linked to a DropTracker group.", loc),
                ephemeral=True,
            )

        actor = session.query(User).filter(
            User.discord_id == str(ctx.author.id)
        ).first()
        # suggestion #275: the points.manage permission, not the flat admin list.
        if not await has_group_permission(ctx, group, "points.manage"):
            return await ctx.send(
                tr("You are not authorized to view the audit log for this group.", loc),
                ephemeral=True,
            )

        # Build query for manual adjustments on this group
        query = (
            session.query(PlayerPoints, Player)
            .join(Player, Player.player_id == PlayerPoints.player_id)
            .filter(
                PlayerPoints.group_id == group.group_id,
                PlayerPoints.entry_type == ADMIN_MANUAL_ENTRY_TYPE,
            )
        )

        if player:
            target, _in_group = self._resolve_target(group, player)
            if not target:
                # Used to fall through unfiltered: every adjustment in the
                # group, under a title naming the player that was asked for.
                return await ctx.send(
                    tr("No player named `{player}` was found in the database.", loc, player=player),
                    ephemeral=True,
                )
            query = query.filter(PlayerPoints.player_id == target.player_id)

        rows = query.order_by(desc(PlayerPoints.date_added)).limit(15).all()

        if not rows:
            if player:
                none_found = tr("No manual point adjustments found for `{player}` in **{group}**.", loc,
                                player=player, group=group.group_name)
            else:
                none_found = tr("No manual point adjustments found in **{group}**.", loc,
                                group=group.group_name)
            return await ctx.send(none_found, ephemeral=True)

        lines = []
        for pp, pl in rows:
            sign = "+" if pp.amount >= 0 else ""
            ts = int(pp.date_added.timestamp()) if pp.date_added else 0
            display_reason = pp.reason or "—"
            if display_reason.startswith("[Admin] "):
                display_reason = display_reason[len("[Admin] "):]
            lines.append(
                f"`#{pp.id}` <t:{ts}:f> — **{pl.player_name}** "
                + tr("{amount} pts", loc, amount=f"{sign}{pp.amount:,}") + "\n"
                f"> {display_reason}"
            )

        filter_note = f" — `{player}`" if player else ""
        embed = Embed(
            title=tr("Manual Point Adjustments — {group}", loc, group=group.group_name) + filter_note,
            description="\n".join(lines),
            color=0x3498DB,
        )
        embed.set_footer(
            text=tr("Showing up to 15 most recent entries.", loc) + f" entry_type={ADMIN_MANUAL_ENTRY_TYPE}"
        )
        await ctx.send(embed=embed, ephemeral=True)

    @group_points_audit_cmd.autocomplete("player")
    async def group_points_audit_autocomplete(self, ctx: AutocompleteContext):
        self._refresh_session()
        group = self._get_group_for_guild(ctx.guild_id)
        if not group:
            return await ctx.send(choices=[])

        query = (ctx.input_text or "").strip()
        players = group.get_players()
        if query:
            players = [p for p in players if rsn_contains(p.player_name, query)]

        await ctx.send(choices=[
            {"name": p.player_name, "value": p.player_name}
            for p in players[:25]
        ])
