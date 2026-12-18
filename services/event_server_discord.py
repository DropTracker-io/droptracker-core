"""The "Get my clan role" button in an event server (services/event_servers.py).

Team roles there follow the event rosters on their own, but the core bot can't
hear a member join (no GUILD_MEMBERS intent), so someone who joins after the
sync waits on the absentee retry (15 minutes to hours). This button hands the
roles out at once: it looks up the clicker's accounts, finds the teams in this
server whose roster holds one of them, adds the roles, and flags those rows so
the reconciler records the member as handled.
"""
import asyncio
import logging

from interactions import Extension, listen
from interactions.api.events import Component

from services import event_servers as es

log = logging.getLogger("interactions")


def _lookup(guild_id: str, discord_id: str) -> dict:
    from db.models.base import Session

    s = Session()
    try:
        return es.roles_for_member(s, guild_id, discord_id)
    finally:
        s.close()


def _mark_handled(row_ids: list, discord_id: str) -> None:
    """Drop the member from each row's absentee list and flag the row, so the
    next reconcile pass writes them into member_state like any other member."""
    from db import EventTeamDiscord
    from db.models.base import Session
    from services.event_team_discord_bot import _absent_key

    try:
        from utils.redis import redis_client

        for rid in row_ids:
            redis_client.client.hdel(_absent_key(rid), str(discord_id))
    except Exception as exc:
        print(f"[event-server] absentee clear failed: {exc}")
    s = Session()
    try:
        (s.query(EventTeamDiscord)
         .filter(EventTeamDiscord.id.in_(row_ids))
         .update({EventTeamDiscord.members_dirty: True}, synchronize_session=False))
        s.commit()
    except Exception as exc:
        s.rollback()
        print(f"[event-server] members_dirty flag failed: {exc}")
    finally:
        s.close()


class EventServerButtons(Extension):
    def __init__(self, bot):
        self.bot = bot

    @listen(Component)
    async def on_event_server_component(self, event: Component):
        ctx = event.ctx
        if (getattr(ctx, "custom_id", "") or "") != es.ROLE_BUTTON_ID:
            return
        try:
            await ctx.defer(ephemeral=True)
            guild_id, user_id = str(ctx.guild_id), str(ctx.author.id)
            result = await asyncio.to_thread(_lookup, guild_id, user_id)
            failed = []
            for grant in result["grants"]:
                try:
                    await self.bot.http.add_guild_member_role(
                        guild_id, user_id, grant["role_id"], reason="Event server role button")
                except Exception as exc:
                    log.warning("[event-server] role %s for %s failed: %s", grant["role_id"], user_id, exc)
                    failed.append(grant["role_id"])
            done = [g["row_id"] for g in result["grants"] if g["role_id"] not in failed]
            if done:
                await asyncio.to_thread(_mark_handled, done, user_id)
            await ctx.send(es.reply_for(result, failed), ephemeral=True)
        except Exception:
            log.exception("event server role button failed")
            try:
                await ctx.send("Something went wrong. Please try again in a minute.", ephemeral=True)
            except Exception:
                pass
