"""Lay out a staff-run event server and register it (web184a).

The DropTracker Invitational first: a small, permanent layout for global clan
events. Clan roles and private team channels are NOT made here; the event's
team Discord sync makes those once a global event is pointed at the server
from /admin/event-servers.

    INFO         #welcome, #news                       (read only)
    EVENT        #announcements, #standings, #drop-feed (read only), #event-chat
    CLAN CHANNELS                                       (hidden; the bot fills it per clan)
    COMMUNITY    #general, #help                        (the default "Text Channels", renamed)
    VOICE        General                                (the default "Voice Channels", renamed)
    STAFF        #staff-chat, #event-admin              (Event Staff + bots only)

Plus an "Event Staff" role. Safe to re-run: it finds what exists by name and
only adds what's missing; permission overwrites are re-applied every run. The
bot can only grant or remove permissions it holds itself, so any bit it lacks
is left out and reported.

Messages are separate steps, because the owner reposts the text ones by hand:
    --post welcome-text   the welcome + rules text in a code block, in #welcome
    --post help-text      the #help note in a code block
    --post role-button    the "Get my clan role" embed + buttons, in #welcome
    --post register-button  the "Register my group" embed + button, in #register-my-group

    python -m scripts.setup_event_server                 # dry run
    python -m scripts.setup_event_server --apply
    python -m scripts.setup_event_server --apply --post welcome-text --post help-text
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
load_dotenv(PROJECT_ROOT / ".env")

from interactions.api.http.http_client import HTTPClient  # noqa: E402
from interactions.api.http.route import Route  # noqa: E402

GUILD_ID = "1583552004687400964"
SERVER_NAME = "DropTracker Invitational"
REASON = "DropTracker Invitational setup"
STAFF_ROLE = "Event Staff"

VIEW, SEND, REACT = 1 << 10, 1 << 11, 1 << 6
EMBED, ATTACH, HISTORY = 1 << 14, 1 << 15, 1 << 16
MANAGE_CHANNELS, MANAGE_MESSAGES, MANAGE_ROLES = 1 << 4, 1 << 13, 1 << 28
CREATE_PUBLIC, CREATE_PRIVATE, SEND_THREADS = 1 << 35, 1 << 36, 1 << 38
CONNECT, SPEAK, ADMIN = 1 << 20, 1 << 21, 1 << 3
MANAGE_THREADS = 1 << 34

POSTING = VIEW | SEND | EMBED | ATTACH | HISTORY
READ_ONLY_DENY = SEND | CREATE_PUBLIC | CREATE_PRIVATE | SEND_THREADS
BOT_ALLOW = POSTING | MANAGE_MESSAGES

# (category, [(channel, kind_key, read_only, topic)]); kind_key is the
# services/event_servers.CHANNEL_KEYS slot the channel fills (or None).
# read_only "threads": nobody posts in the channel itself, but people can talk
# in the private threads the bot opens there (registration requests).
LAYOUT = [
    ("Info", "public", [
        ("welcome", "welcome", True, "Start here: rules and your clan role"),
        ("news", "news", True, "News from the DropTracker team"),
        ("register-my-group", "register", "threads", "Clan leaders: ask for your clan to join the event"),
    ]),
    ("Event", "public", [
        ("announcements", "announcements", True, "Event updates from the bot"),
        ("standings", "leaderboard", True, "Live standings for the current event"),
        ("drop-feed", "completions", True, "Every drop that counts for the event"),
        ("event-chat", None, False, "Talk about the event"),
    ]),
    ("Clan Channels", "hidden", []),
    ("Community", "public", [
        ("general", None, False, None),
        ("help", None, False, "Questions about the event, signing up or the plugin"),
    ]),
    ("Voice", "public", []),
    ("Staff", "staff", [
        ("staff-chat", None, False, None),
        ("event-admin", "admin", False, "Bot messages for staff: reviews and sync problems"),
    ]),
]
RENAME_DEFAULTS = {"text channels": "Community", "voice channels": "Voice"}

WELCOME_TEXT = """\
**Welcome to the DropTracker Invitational**

This is where we run the big clan vs clan events. Every clan taking part gets its own role and a private channel here, so you can plan with your team and keep an eye on the standings.

**Getting set up**
1. Sign in at <https://www.droptracker.io> with Discord and add your RuneScape account, if you haven't already.
2. Sign up for the event through your clan. Your clan's event managers look after the roster.
3. Press **Get my clan role** below. You'll get your clan's role and your team channel.

Joined before your clan's roster is ready? No problem. The role comes through on its own once you're on it, or you can press the button again.

**Rules**
- Be decent to each other. Banter is fine, harassment isn't.
- No botting, cheating, RWT or anything else against Jagex's rules. Drops from any of it are removed, and a team can be removed from the event.
- Only drops tracked by the DropTracker plugin count. Staff may ask for proof of anything that looks off.
- No advertising or recruiting outside your own team channel.
- Staff have the final say on scoring."""

HELP_TEXT = """\
Questions about the event, signing up or the plugin go here, and staff will get back to you.

Before asking, check that:
- your Discord is linked at <https://www.droptracker.io>
- your RuneScape account is added to your profile
- the DropTracker plugin is installed and switched on in RuneLite"""

ROLE_EMBED = {
    "title": "Get your clan role",
    "description": ("Once your clan has put you on its event roster, press the button to get your "
                    "clan's role and your team channel.\n\nNot linked yet? Sign in at droptracker.io "
                    "with Discord and add your RuneScape account first."),
    "color": 0xD4A63A,
}


REGISTER_EMBED = {
    "title": "Register your clan",
    "description": ("Clan owners and admins: press the button to ask for your clan to join the event. "
                    "You'll get a private thread with the event staff, where we can talk it through "
                    "and get you approved.\n\nYour clan needs to be on DropTracker and your Discord "
                    "linked at droptracker.io first."),
    "color": 0xD4A63A,
}


def _code_block(text: str) -> str:
    return f"```\n{text}\n```"


async def _bot_permissions(http, guild_id, bot_id, roles) -> int:
    member = await http.get_member(guild_id, bot_id)
    by_id = {str(r["id"]): r for r in roles}
    perms = int(by_id[guild_id]["permissions"])
    for rid in member.get("roles", []):
        perms |= int(by_id.get(str(rid), {}).get("permissions", 0))
    return perms


def _overwrites(scope, read_only, everyone, staff_id, bot_role_id, bot_perms) -> list:
    """Desired overwrites for one channel, trimmed to what the bot may set."""
    allowed = (1 << 53) - 1 if bot_perms & ADMIN else bot_perms
    out = []

    def add(target, kind, allow=0, deny=0):
        allow, deny = allow & allowed, deny & allowed
        if allow or deny:
            out.append({"id": target, "type": kind, "allow": str(allow), "deny": str(deny)})

    if scope in ("hidden", "staff"):
        add(everyone, 0, deny=VIEW)
    elif read_only == "threads":
        add(everyone, 0, allow=SEND_THREADS, deny=SEND | CREATE_PUBLIC | CREATE_PRIVATE)
        add(staff_id, 0, allow=POSTING | SEND_THREADS | MANAGE_THREADS)
    elif read_only:
        add(everyone, 0, deny=READ_ONLY_DENY)
    if scope == "staff" or (scope == "public" and read_only is True):
        add(staff_id, 0, allow=POSTING)
    if bot_role_id:
        extra = MANAGE_CHANNELS | MANAGE_ROLES if scope == "hidden" else 0
        add(bot_role_id, 0, allow=BOT_ALLOW | extra | (CONNECT | SPEAK if scope == "hidden" else 0))
    return out


async def run(apply: bool, posts: list) -> int:
    token = os.getenv("BOT_TOKEN")
    if not token:
        print("error: BOT_TOKEN not set", file=sys.stderr)
        return 2
    http = HTTPClient()
    bot_id = str((await http.login(token))["id"])
    mode = "APPLY" if apply else "DRY RUN"
    try:
        roles = await http.get_roles(GUILD_ID)
        bot_perms = await _bot_permissions(http, GUILD_ID, bot_id, roles)
        bot_role = next((r for r in roles if (r.get("tags") or {}).get("bot_id") == bot_id), None)
        print(f"[{mode}] {SERVER_NAME} ({GUILD_ID})")
        missing = [n for n, b in (("Manage Roles", MANAGE_ROLES), ("Manage Channels", MANAGE_CHANNELS))
                   if not (bot_perms & (b | ADMIN))]
        if missing:
            print(f"error: the bot's role is missing {', '.join(missing)} in this server", file=sys.stderr)
            return 2
        if not bot_perms & ADMIN:
            lacking = [n for n, b in (("Create Public Threads", CREATE_PUBLIC), ("Create Private Threads", CREATE_PRIVATE),
                                      ("Send Messages in Threads", SEND_THREADS), ("Connect", CONNECT), ("Speak", SPEAK))
                       if not bot_perms & b]
            if lacking:
                print(f"note: the bot lacks {', '.join(lacking)}, so those bits are left out of the overwrites")

        staff = next((r for r in roles if r["name"] == STAFF_ROLE), None)
        if staff is None:
            print(f"  create role {STAFF_ROLE!r}")
            if apply:
                staff = await http.create_guild_role(GUILD_ID, {
                    "name": STAFF_ROLE, "permissions": "0", "hoist": True, "mentionable": False,
                    "color": 0xD4A63A}, reason=REASON)
        staff_id = str(staff["id"]) if staff else "0"

        channels = await http.get_guild_channels(GUILD_ID)
        cats = {c["name"].lower(): c for c in channels if c["type"] == 4}
        for old, new in RENAME_DEFAULTS.items():
            if old in cats and new.lower() not in cats:
                print(f"  rename category {cats[old]['name']!r} -> {new!r}")
                if apply:
                    await http.modify_channel(cats[old]["id"], {"name": new}, reason=REASON)
                cats[new.lower()] = cats.pop(old)

        slots, order = {}, []
        for position, (cat_name, scope, items) in enumerate(LAYOUT):
            cat = cats.get(cat_name.lower())
            cat_ow = _overwrites(scope, False, GUILD_ID, staff_id, bot_role and str(bot_role["id"]), bot_perms)
            if cat is None:
                print(f"  create category {cat_name!r}")
                cat = (await http.create_guild_channel(GUILD_ID, cat_name, 4, permission_overwrites=cat_ow,
                                                       reason=REASON)) if apply else {"id": f"<{cat_name}>"}
            elif apply:
                await http.modify_channel(cat["id"], {"permission_overwrites": cat_ow}, reason=REASON)
            order.append({"id": cat["id"], "position": position})
            if cat_name == "Clan Channels":
                slots["team_category"] = cat["id"]
            for pos, (name, slot, read_only, topic) in enumerate(items):
                ow = _overwrites(scope, read_only, GUILD_ID, staff_id, bot_role and str(bot_role["id"]), bot_perms)
                found = next((c for c in channels if c["name"] == name and c["type"] in (0, 5)), None)
                if found is None:
                    print(f"  create #{name} in {cat_name}{' (read only)' if read_only else ''}")
                    if apply:
                        found = await http.create_guild_channel(GUILD_ID, name, 0, topic=topic, parent_id=cat["id"],
                                                                position=pos, permission_overwrites=ow, reason=REASON)
                elif apply:
                    data = {"parent_id": cat["id"], "position": pos, "permission_overwrites": ow}
                    if topic:
                        data["topic"] = topic
                    await http.modify_channel(found["id"], data, reason=REASON)
                if found and slot:
                    slots[slot] = str(found["id"])
        if apply:
            await http.request(Route("PATCH", "/guilds/{guild_id}/channels", guild_id=GUILD_ID), payload=order,
                               reason=REASON)

        print("  slots: " + json.dumps(slots))
        if apply:
            _register(slots, staff_id if staff else None)
            try:
                from services.channel_cache import request_channel_refresh
                from utils.redis import redis_client

                request_channel_refresh(redis_client.client, GUILD_ID)
            except Exception as exc:
                print(f"note: channel cache refresh not queued: {exc}")

        for post in posts:
            target = {"welcome-text": "welcome", "help-text": "help", "role-button": "welcome",
                      "register-button": "register-my-group"}[post]
            slot = {"register-my-group": "register"}.get(target, target)
            channel_id = slots.get(slot) or next(
                (str(c["id"]) for c in await http.get_guild_channels(GUILD_ID) if c["name"] == target), None)
            print(f"  post {post} in #{target}")
            if not apply or channel_id is None:
                continue
            if post == "role-button":
                payload = {"embeds": [ROLE_EMBED], "components": [{"type": 1, "components": [
                    {"type": 2, "style": 1, "label": "Get my clan role", "custom_id": "evsrv:role"},
                    {"type": 2, "style": 5, "label": "droptracker.io", "url": "https://www.droptracker.io"},
                ]}]}
            elif post == "register-button":
                payload = {"embeds": [REGISTER_EMBED], "components": [{"type": 1, "components": [
                    {"type": 2, "style": 1, "label": "Register my group", "custom_id": "evreg:start"},
                    {"type": 2, "style": 5, "label": "Set up a clan",
                     "url": "https://www.droptracker.io/groups/new"},
                ]}]}
            else:
                payload = {"content": _code_block(WELCOME_TEXT if post == "welcome-text" else HELP_TEXT),
                           "allowed_mentions": {"parse": []}}
            await http.create_message(payload, channel_id)
        return 0
    finally:
        await http.close()


def _register(slots: dict, staff_role_id: str | None) -> None:
    from db.models.base import Session
    from db.models.event_server import EventServer

    s = Session()
    try:
        row = s.get(EventServer, GUILD_ID)
        if row is None:
            row = EventServer(guild_id=GUILD_ID, name=SERVER_NAME, team_voice=False)
            s.add(row)
        row.channels = json.dumps(slots)
        if staff_role_id:
            row.staff_role_id = staff_role_id
        s.commit()
        print(f"  registered {SERVER_NAME} as an event server")
    finally:
        s.close()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--post", action="append", default=[], choices=["welcome-text", "help-text", "role-button", "register-button"])
    args = ap.parse_args()
    return asyncio.run(run(args.apply, args.post))


if __name__ == "__main__":
    sys.exit(main())
