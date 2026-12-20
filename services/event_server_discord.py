"""Buttons in an event server (services/event_servers.py).

"Get my clan role" (``evsrv:role``): team roles there follow the event rosters
on their own, but the core bot can't hear a member join (no GUILD_MEMBERS
intent), so someone who joins after the sync waits on the absentee retry (15
minutes to hours). This button hands the roles out at once: it looks up the
clicker's accounts, finds the teams in this server whose roster holds one of
them, adds the roles, and flags those rows so the reconciler records the member
as handled.

"Register my group" (``evreg:*``, web185a): a clan leader asks to join the
event running in the server. It opens a private thread with the event staff
holding a card with Approve / Decline; approving puts the clan on the event
(services/event_registration.py).
"""
import asyncio
import logging

from interactions import Extension, Permissions, StringSelectMenu, StringSelectOption, listen
from interactions.api.events import Component

from services import event_registration as er
from services import event_servers as es

log = logging.getLogger("interactions")

# Open request threads: evreg:open:{event_id}:{group_id} -> thread id, so a
# second press finds the conversation already going instead of starting another.
_OPEN_KEY = "evreg:open:{}:{}"
_OPEN_TTL = 30 * 24 * 3600
_PRIVATE_THREAD = 12
_WEEK_MINUTES = 10080


def _session():
    from db.models.base import Session

    return Session()


def _redis():
    try:
        from utils.redis import redis_client

        return redis_client.client
    except Exception:
        return None


# --------------------------------------------------------------------------- #
# Get my clan role
# --------------------------------------------------------------------------- #
def _lookup(guild_id: str, discord_id: str) -> dict:
    s = _session()
    try:
        return es.roles_for_member(s, guild_id, discord_id)
    finally:
        s.close()


def _mark_handled(row_ids: list, discord_id: str) -> None:
    """Drop the member from each row's absentee list and flag the row, so the
    next reconcile pass writes them into member_state like any other member."""
    from db import EventTeamDiscord
    from services.event_team_discord_bot import _absent_key

    conn = _redis()
    try:
        for rid in row_ids:
            conn.hdel(_absent_key(rid), str(discord_id))
    except Exception as exc:
        print(f"[event-server] absentee clear failed: {exc}")
    s = _session()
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


# --------------------------------------------------------------------------- #
# Register my group
# --------------------------------------------------------------------------- #
def _registration_options(guild_id: str, discord_id: str) -> dict:
    """What a press of "Register my group" can lead to.

    ``{"reply": str}`` when there is nothing to pick, else
    ``{"choices": [(event_id, event_name, group_id, group_name)]}``."""
    s = _session()
    try:
        events = er.open_events(s, guild_id)
        if not events:
            return {"reply": "Registration isn't open right now. Keep an eye on the news channel."}
        user = er.linked_user(s, discord_id)
        if user is None:
            return {"reply": ("Your Discord isn't linked to DropTracker yet. Sign in at "
                              "<https://www.droptracker.io> with Discord, then press the button again.")}
        groups = er.leader_groups(s, user)
        if not groups:
            return {"reply": ("Only a clan's owner or admins on DropTracker can register it. If your clan "
                              "isn't on DropTracker yet, set it up at <https://www.droptracker.io/groups/new> "
                              "first. Otherwise ask whoever runs it to press this button.")}
        choices, already = [], []
        for ev in events:
            for gid, gname in groups:
                row = er.participation(s, ev.id, gid)
                if row is not None and row.status == "accepted":
                    already.append(f"**{gname}** is already in **{ev.name}**.")
                else:
                    choices.append((ev.id, ev.name, gid, gname))
        if not choices:
            return {"reply": "\n".join(already[:10])}
        return {"choices": choices[:25]}
    finally:
        s.close()


def _request_context(guild_id: str, event_id: int, group_id: int, discord_id: str) -> dict:
    """Re-check one (event, clan) pick and gather what the thread needs."""
    from db.models.event_server import EventServer

    s = _session()
    try:
        ev = next((e for e in er.open_events(s, guild_id) if e.id == event_id), None)
        if ev is None:
            return {"reply": "That event isn't taking clans any more."}
        user = er.linked_user(s, discord_id)
        if user is None or group_id not in {gid for gid, _ in er.leader_groups(s, user)}:
            return {"reply": "Only that clan's owner or admins can register it."}
        row = er.participation(s, event_id, group_id)
        gname = er.group_name(s, group_id)
        if row is not None and row.status == "accepted":
            return {"reply": f"**{gname}** is already in **{ev.name}**."}
        if row is not None and row.status == "invited":
            from utils.site_urls import WEBSITE_URL

            return {"reply": (f"**{gname}** already has an invite to **{ev.name}**. Accept it here: "
                              f"<{WEBSITE_URL}/groups/{group_id}/events/invitations/{event_id}>")}
        server = s.get(EventServer, str(guild_id))
        return {"event_name": ev.name, "group_name": gname,
                "staff_role_id": getattr(server, "staff_role_id", None)}
    finally:
        s.close()


def _staff_user_id(guild_id: str, member) -> tuple[bool, int | None]:
    """(may decide?, site user id). Event staff role, Discord admins, or site staff."""
    from db.models.event_server import EventServer

    s = _session()
    try:
        user = er.linked_user(s, member.id)
        server = s.get(EventServer, str(guild_id))
        role_id = getattr(server, "staff_role_id", None)
        allowed = bool(
            (role_id and member.has_role(int(role_id)))
            or member.has_permission(Permissions.ADMINISTRATOR)
            or (user is not None and getattr(user, "is_superadmin", False))
        )
        return allowed, (user.user_id if user is not None else None)
    finally:
        s.close()


def _decide(event_id: int, group_id: int, approve: bool, actor_user_id) -> dict:
    s = _session()
    try:
        from db import Event

        ev = s.query(Event).filter(Event.id == event_id).first()
        gname = er.group_name(s, group_id)
        if ev is None:
            return {"error": "That event no longer exists."}
        if not approve:
            return {"result": "declined", "event_name": ev.name, "group_name": gname}
        if ev.status not in er.OPEN_EVENT_STATUSES:
            return {"error": "That event isn't taking clans any more."}
        result = er.approve(s, ev, group_id, actor_user_id)
        return {"result": result, "event_name": ev.name, "group_name": gname}
    except Exception:
        s.rollback()
        raise
    finally:
        s.close()


class EventServerButtons(Extension):
    def __init__(self, bot):
        self.bot = bot

    @listen(Component)
    async def on_event_server_component(self, event: Component):
        ctx = event.ctx
        custom_id = getattr(ctx, "custom_id", "") or ""
        if custom_id == es.ROLE_BUTTON_ID:
            handler = self._role_button
        elif custom_id == er.REGISTER_BUTTON_ID:
            handler = self._register_button
        elif custom_id == er.PICK_ID:
            handler = self._register_pick
        elif custom_id.startswith((er.APPROVE_PREFIX, er.DECLINE_PREFIX)):
            handler = self._decision
        else:
            return
        try:
            await ctx.defer(ephemeral=True)
            await handler(ctx)
        except Exception:
            log.exception("event server button %s failed", custom_id)
            try:
                await ctx.send("Something went wrong. Please try again in a minute.", ephemeral=True)
            except Exception:
                pass

    # -- Get my clan role ---------------------------------------------------- #
    async def _role_button(self, ctx):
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

    # -- Register my group --------------------------------------------------- #
    async def _register_button(self, ctx):
        opts = await asyncio.to_thread(_registration_options, str(ctx.guild_id), str(ctx.author.id))
        if "reply" in opts:
            await ctx.send(opts["reply"], ephemeral=True)
            return
        choices = opts["choices"]
        if len(choices) == 1:
            ev_id, _, gid, _ = choices[0]
            await self._open_request(ctx, ev_id, gid)
            return
        several_events = len({c[0] for c in choices}) > 1
        menu = StringSelectMenu(
            *[StringSelectOption(
                label=(f"{gname} · {ename}" if several_events else gname)[:100],
                value=f"{ev_id}:{gid}") for ev_id, ename, gid, gname in choices],
            custom_id=er.PICK_ID, placeholder="Which clan?")
        await ctx.send("Which clan are you registering?", components=[menu], ephemeral=True)

    async def _register_pick(self, ctx):
        raw = (getattr(ctx, "values", None) or [""])[0]
        ev_s, _, gid_s = raw.partition(":")
        if not (ev_s.isdigit() and gid_s.isdigit()):
            await ctx.send("That choice didn't come through. Press the button again.", ephemeral=True)
            return
        await self._open_request(ctx, int(ev_s), int(gid_s))

    async def _open_request(self, ctx, event_id: int, group_id: int):
        guild_id, user_id = str(ctx.guild_id), str(ctx.author.id)
        info = await asyncio.to_thread(_request_context, guild_id, event_id, group_id, user_id)
        if "reply" in info:
            await ctx.send(info["reply"], ephemeral=True)
            return
        http = self.bot.http
        conn = _redis()
        key = _OPEN_KEY.format(event_id, group_id)
        existing = conn.get(key) if conn is not None else None
        if existing:
            existing = existing.decode() if isinstance(existing, bytes) else str(existing)
            try:
                thread = await http.get_channel(existing)
                if not (thread.get("thread_metadata") or {}).get("locked"):
                    await http.add_thread_member(existing, user_id)
                    await ctx.send(f"There's already a request open for **{info['group_name']}**: <#{existing}>",
                                   ephemeral=True)
                    return
            except Exception:
                pass  # thread gone: start a new one

        thread = await http.create_thread(
            ctx.channel_id, er.thread_name(info["group_name"]), _WEEK_MINUTES,
            thread_type=_PRIVATE_THREAD, invitable=False,
            reason=f"Registration request for group {group_id}")
        thread_id = str(thread["id"])
        await http.add_thread_member(thread_id, user_id)
        payload = er.request_card(group=info["group_name"], group_id=group_id, event=info["event_name"],
                                  event_id=event_id, requester_id=user_id)
        staff = info.get("staff_role_id")
        payload["content"] = f"<@{user_id}>" + (f" <@&{staff}>" if staff else "")
        payload["allowed_mentions"] = {"users": [user_id], "roles": [str(staff)] if staff else []}
        await http.create_message(payload, thread_id)
        await http.create_message({
            "content": "Thanks for registering. Staff will reply here. Feel free to add anything about your clan.",
            "allowed_mentions": {"parse": []},
        }, thread_id)
        if conn is not None:
            conn.set(key, thread_id, ex=_OPEN_TTL)
        await ctx.send(f"Your request is in <#{thread_id}>. Staff will reply there.", ephemeral=True)

    async def _decision(self, ctx):
        parsed = er.parse_decision(ctx.custom_id)
        if parsed is None:
            return
        approve, event_id, group_id, requester_id = parsed
        allowed, actor_user_id = await asyncio.to_thread(_staff_user_id, str(ctx.guild_id), ctx.author)
        if not allowed:
            await ctx.send("Only event staff can do that.", ephemeral=True)
            return
        res = await asyncio.to_thread(_decide, event_id, group_id, approve, actor_user_id)
        if "error" in res:
            await ctx.send(res["error"], ephemeral=True)
            return
        staff = f"<@{ctx.author.id}>"
        outcome = {"approved": f"Approved by {staff}.",
                   "already": f"Already in the event (checked by {staff}).",
                   "declined": f"Declined by {staff}."}[res["result"]]
        card = er.request_card(group=res["group_name"], group_id=group_id, event=res["event_name"],
                               event_id=event_id, requester_id=requester_id, outcome=outcome)
        await self.bot.http.edit_message(card, ctx.channel_id, ctx.message.id)
        conn = _redis()
        if conn is not None:
            conn.delete(_OPEN_KEY.format(event_id, group_id))
        if res["result"] == "approved":
            from utils.site_urls import WEBSITE_URL

            await self.bot.http.create_message({
                "content": (f"<@{requester_id}> you're in. **{res['group_name']}** is now part of "
                            f"**{res['event_name']}**. Your clan's admins can add players to your team here: "
                            f"<{WEBSITE_URL}/groups/{group_id}/events/{event_id}>\n\nOnce you're on the roster, your clan "
                            f"role and team channel here come through on their own."),
                "allowed_mentions": {"users": [str(requester_id)]},
            }, ctx.channel_id)
        await ctx.send("Done.", ephemeral=True)
