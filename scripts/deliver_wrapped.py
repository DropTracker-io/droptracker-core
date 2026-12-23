"""Send Wrapped through Discord (via the outbox).

Who gets what (owner's rules, 2026-12-21):

* **Players**: a registered account (claimed by a site user with a Discord id)
  gets a DM only when that user receives monthly recap DMs
  (``dm_monthly_recap`` on), and for the accounts their recap settings choose
  (``recap_accounts``: their biggest year by default, every account, or the
  ones they named). Hidden players and hidden users get nothing.
* **Clans**: a DM to the clan's owner (``group_admins`` role ``owner``), and a
  post in the channel the clan uses for monthly recaps (``recaps_enabled`` on,
  ``channel_id_to_post_recaps``, else the lootboard channel, exactly as the
  monthly post picks it).

Sending starts once the year is public (``wrapped:public:{year}``, the switch
the site reads); before that ``--apply`` refuses. A recipient waits while its
story still has a GIF or video queued or rendering, so nobody gets a message
whose media lands later. Each send is recorded in Redis per recipient and is
never repeated, so every run picks up whoever has become ready since.

``droptracker-wrapped-delivery.timer`` runs ``--apply --unattended`` every 15
minutes; each run queues at most ``--limit`` messages (default 300 unattended)
so the outbox drains them at a steady pace.

Dry run by default: lists who would get what, and who is still waiting.

    python -m scripts.deliver_wrapped                    # who, no sends
    python -m scripts.deliver_wrapped --group 7          # one clan
    python -m scripts.deliver_wrapped --apply            # send what is ready
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass
from datetime import date
from typing import Iterable, Optional

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import bindparam, text  # noqa: E402

GOLD = 0xD4AF37
GLOBAL_GROUP_ID = 2          # the site-wide story, never delivered as a clan
SENT_TTL = 400 * 86400


def _short(n: float) -> str:
    for size, suffix in ((1e9, "B"), (1e6, "M"), (1e3, "K")):
        if abs(n) >= size:
            return f"{n / size:.2f}".rstrip("0").rstrip(".") + suffix
    return f"{int(n):,}"


# --------------------------------------------------------------------------- #
# Messages (pure)
# --------------------------------------------------------------------------- #

def build_message(payload: dict, site: str) -> dict:
    """A player's DM: a short card that sends them to the story."""
    year = payload["year"]
    subject = payload.get("subject") or {}
    pid = subject.get("id")
    name = subject.get("name") or "Adventurer"
    facts = payload.get("facts") or {}
    loot = facts.get("loot") or {}
    rank = facts.get("rank") or {}
    persona = facts.get("persona") or {}
    media = payload.get("media") or {}

    lines = [f"**{_short(loot.get('total') or 0)} GP** looted across "
             f"{int(loot.get('drops') or 0):,} drops."]
    if rank.get("top_percent") is not None:
        lines.append(f"Top {rank['top_percent']}% of DropTracker players.")
    if persona.get("title"):
        lines.append(f"This year you were **{persona['title']}**.")
    lines.append("Your full year in loot, luck and grind is ready.")

    story_url = f"{site.rstrip('/')}/wrapped/{year}/{pid}"
    embed = {
        "title": f"{name}, your {year} DropTracker Wrapped",
        "description": "\n".join(lines),
        "url": story_url,
        "color": GOLD,
    }
    gif = (media.get("gif") or {}).get("url")
    if gif:
        embed["image"] = {"url": gif}
    components = [{"label": "Open your Wrapped", "url": story_url}]
    video = (media.get("video") or {}).get("url")
    if video:
        components.append({"label": "Watch the video", "url": video})
    return {"content": None, "embed": embed, "components": components}


def build_clan_message(payload: dict, site: str, *, to_owner: bool) -> dict:
    """A clan's card, for its owner's DM or its recap channel. The video link
    goes in the message text so Discord plays it inline."""
    year = payload["year"]
    subject = payload.get("subject") or {}
    gid = subject.get("id")
    name = subject.get("name") or "Your clan"
    facts = payload.get("facts") or {}
    loot = facts.get("loot") or {}
    clan = facts.get("clan") or {}
    rank = facts.get("rank") or {}
    persona = facts.get("persona") or {}
    media = payload.get("media") or {}

    lines = [f"**{_short(loot.get('total') or 0)} GP** looted across "
             f"{int(loot.get('drops') or 0):,} drops"
             + (f" by {int(clan['members_active']):,} members." if clan.get("members_active")
                else ".")]
    if rank.get("position") and rank.get("of"):
        lines.append(f"#{rank['position']} of {rank['of']} clans on The DropTracker.")
    if persona.get("title"):
        lines.append(f"This year {name} was **{persona['title']}**.")
    lines.append("Your clan's story is ready." if to_owner
                 else "The whole year, together, in one story.")

    story_url = f"{site.rstrip('/')}/wrapped/{year}/groups/{gid}"
    embed = {
        "title": f"{name}: {year} DropTracker Wrapped",
        "description": "\n".join(lines),
        "url": story_url,
        "color": GOLD,
    }
    if clan.get("icon_url"):
        embed["thumbnail"] = {"url": clan["icon_url"]}
    gif = (media.get("gif") or {}).get("url")
    if gif:
        embed["image"] = {"url": gif}
    components = [{"label": "Open the Wrapped", "url": story_url}]
    if to_owner:
        components.append({"label": "Edit the design",
                           "url": f"{site.rstrip('/')}/groups/{gid}/wrapped"})
    video = (media.get("video") or {}).get("url")
    return {"content": video or None, "embed": embed, "components": components}


def media_pending(status: dict) -> bool:
    """True while any render of the story is still queued or rendering
    (``wrapped_media.status`` shape). Done, failed or never asked for = ready."""
    return any((v or {}).get("status") in ("queued", "rendering") for v in (status or {}).values())


UNATTENDED_LIMIT = 300


# --------------------------------------------------------------------------- #
# Who (pure where it can be)
# --------------------------------------------------------------------------- #

@dataclass
class Send:
    kind: str            # "dm" | "message"
    to: str              # Discord user id (dm) or channel id (message)
    label: str           # who, for the log and the test footer
    sent_key: str        # Redis key that records a live send
    message: dict
    ref_type: str
    ref_id: int

    @property
    def subject(self):
        """The story's media subject: a player id, or "g{group_id}"."""
        return self.ref_id if self.ref_type == "wrapped" else f"g{self.ref_id}"


def choose_player_accounts(users: dict, prefs: dict) -> list[tuple[int, int, str]]:
    """``[(user_id, player_id, discord_id)]`` to DM.

    ``users`` is ``{user_id: {"discord_id", "accounts": {player_id: year_loot}}}``
    (accounts with a stored story only); ``prefs`` is recap_delivery's
    ``{user_id: (opted_in, tz, accounts_pref)}``. Only users who get monthly
    recap DMs are chosen, and their account choice is honoured."""
    from services.recap_delivery import select_recap_accounts

    out = []
    for uid, entry in users.items():
        opted_in, _tz, pref = prefs.get(uid, (False, None, ""))
        if not opted_in:
            continue
        for pid in select_recap_accounts(pref, entry["accounts"].items(), allow_multi=True):
            out.append((uid, pid, entry["discord_id"]))
    return out


def clan_channel(cfg_value) -> Optional[str]:
    """The monthly recap's channel rule: on, then the recap channel or the
    lootboard channel. ``cfg_value(key)`` reads one group config key."""
    from services.recap_delivery import CFG_CHANNEL, CFG_ENABLED, CFG_LOOTBOARD_CHANNEL
    from utils import group_config as gc

    if not gc.is_truthy(cfg_value(CFG_ENABLED)):
        return None
    for key in (CFG_CHANNEL, CFG_LOOTBOARD_CHANNEL):
        raw = (cfg_value(key) or "").strip()
        if raw and raw != "0" and raw.isdigit():   # '0' is the legacy "unset"
            return raw
    return None


def _real_discord_id(v) -> Optional[str]:
    v = str(v or "").strip()
    return v if v and v != "0" and v.isdigit() else None


def player_sends(s, year: int, site: str, only: list[int]) -> list[Send]:
    from services.recap_delivery import _user_prefs
    from services.wrapped import SCOPE_WRAPPED
    from web_api.common import hidden_player_ids

    q = ("SELECT r.subject_id, r.payload, u.user_id, u.discord_id FROM recap_snapshots r "
         "JOIN players p ON p.player_id = r.subject_id "
         "JOIN users u ON u.user_id = p.user_id "
         "WHERE r.scope = :scope AND r.period = :period "
         "  AND COALESCE(p.hidden, 0) = 0 AND COALESCE(u.hidden, 0) = 0")
    params = {"scope": SCOPE_WRAPPED, "period": str(year)}
    stmt = text(q)
    if only:
        stmt = text(q + " AND r.subject_id IN :ids").bindparams(bindparam("ids", expanding=True))
        params["ids"] = only
    hidden = set(hidden_player_ids())   # raises rather than send for a hidden player
    users: dict[int, dict] = {}
    payloads: dict[int, dict] = {}
    for pid, blob, uid, discord_id in s.execute(stmt, params).fetchall():
        did = _real_discord_id(discord_id)
        if did is None or int(pid) in hidden:
            continue
        payload = json.loads(blob)
        payloads[int(pid)] = payload
        e = users.setdefault(int(uid), {"discord_id": did, "accounts": {}})
        e["accounts"][int(pid)] = int(((payload.get("facts") or {}).get("loot") or {}).get("total") or 0)
    prefs = _user_prefs(s, list(users))
    out = []
    for uid, pid, did in choose_player_accounts(users, prefs):
        p = payloads[pid]
        out.append(Send("dm", did, f"user {uid} (player {pid} {p['subject'].get('name')})",
                        f"wrapped:delivered:{year}:{pid}", build_message(p, site), "wrapped", pid))
    return out


def clan_sends(s, year: int, site: str, only: list[int]) -> list[Send]:
    from services.recap_delivery import CFG_CHANNEL, CFG_ENABLED, CFG_LOOTBOARD_CHANNEL
    from services.wrapped_group import SCOPE_GROUP_WRAPPED, load_group_wrapped
    from utils import group_config as gc

    q = ("SELECT r.subject_id FROM recap_snapshots r WHERE r.scope = :scope "
         "AND r.period = :period AND r.subject_id <> :g2")
    params = {"scope": SCOPE_GROUP_WRAPPED, "period": str(year), "g2": GLOBAL_GROUP_ID}
    stmt = text(q)
    if only:
        stmt = text(q + " AND r.subject_id IN :ids").bindparams(bindparam("ids", expanding=True))
        params["ids"] = only
    gids = [int(r[0]) for r in s.execute(stmt, params).fetchall()]
    if not gids:
        return []
    cfg = gc.get_bulk(s, gids, [CFG_ENABLED, CFG_CHANNEL, CFG_LOOTBOARD_CHANNEL])
    owners = {int(g): _real_discord_id(d) for g, d in s.execute(
        text("SELECT ga.group_id, u.discord_id FROM group_admins ga "
             "JOIN users u ON u.user_id = ga.user_id "
             "WHERE ga.role = 'owner' AND ga.group_id IN :ids")
        .bindparams(bindparam("ids", expanding=True)), {"ids": gids}).fetchall()}
    out = []
    for gid in gids:
        payload = load_group_wrapped(s, gid, year)
        if payload is None:
            continue
        name = (payload.get("subject") or {}).get("name") or f"group {gid}"
        owner = owners.get(gid)
        if owner:
            out.append(Send("dm", owner, f"owner of {name} ({gid})",
                            f"wrapped:delivered:{year}:g{gid}:owner",
                            build_clan_message(payload, site, to_owner=True), "wrapped_group", gid))
        channel = clan_channel(lambda key, g=gid: cfg.get((g, key)))
        if channel:
            out.append(Send("message", channel, f"{name} ({gid}) recap channel {channel}",
                            f"wrapped:delivered:{year}:g{gid}:channel",
                            build_clan_message(payload, site, to_owner=False), "wrapped_group", gid))
    return out


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #

def main(argv=None) -> int:
    from db import Session
    from services import discord_outbox
    from services import wrapped_media as wm
    from utils.site_urls import WEBSITE_URL
    from web_api.common import _rc

    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--year", type=int, default=date.today().year)
    ap.add_argument("--player", type=int, action="append", default=[])
    ap.add_argument("--group", type=int, action="append", default=[])
    ap.add_argument("--only", choices=("players", "clans"), default=None)
    ap.add_argument("--limit", type=int, default=None, help="messages queued this run")
    ap.add_argument("--unattended", action="store_true",
                    help="timer mode: exit 2 while the year is not public; default --limit 300")
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args(argv)

    conn = _rc()
    public = (conn.get(f"wrapped:public:{args.year}") or b"") in (b"1", "1")
    if args.apply and not public:
        print(f"not sending: Wrapped {args.year} is not public (wrapped:public:{args.year})")
        return 2
    limit = args.limit or (UNATTENDED_LIMIT if args.unattended else None)

    # Naming only players (or only clans) means just those.
    want_players = args.only != "clans" and not (args.group and not args.player)
    want_clans = args.only != "players" and not (args.player and not args.group)

    s = Session()
    try:
        sends: list[Send] = []
        if want_players:
            sends += player_sends(s, args.year, WEBSITE_URL, args.player)
        if want_clans:
            sends += clan_sends(s, args.year, WEBSITE_URL, args.group)

        tally = {"dm": 0, "message": 0, "already_sent": 0, "waiting_on_media": 0, "over_limit": 0}
        for send in sends:
            if conn.get(send.sent_key):
                tally["already_sent"] += 1
                continue
            if media_pending(wm.status(conn, args.year, send.subject)):
                tally["waiting_on_media"] += 1
                continue
            if limit and tally["dm"] + tally["message"] >= limit:
                tally["over_limit"] += 1
                continue
            msg = send.message
            if not args.unattended:
                print(f"  {send.kind:7} {send.label} -> {send.to}: {msg['embed']['title']}")
            if args.apply:
                discord_outbox.enqueue(s, channel_id=send.to, kind=send.kind,
                                       content=msg.get("content"), embed=msg["embed"],
                                       components=msg["components"], ref_type=send.ref_type,
                                       ref_id=send.ref_id, commit=True)
                conn.set(send.sent_key, "1", ex=SENT_TTL)
            tally[send.kind] += 1
        print(f"{'SENT' if args.apply else 'DRY RUN'}: {tally['dm']} DMs + {tally['message']} "
              f"channel posts {'queued' if args.apply else 'would be queued'}; "
              f"{tally['waiting_on_media']} waiting on media, {tally['over_limit']} left for "
              f"the next run, {tally['already_sent']} already sent"
              f"{'' if public else f' (year not public yet: --apply refuses)'}")
    finally:
        s.rollback()
        s.close()
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
