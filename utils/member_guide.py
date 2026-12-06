"""The "how to join in" guide a clan posts for its members.

One wording for every place it is posted: the website's setup wizard (through
the Discord outbox, as an embed), the ``/group-setup`` finish step and the
``/send_player_faq`` command (Components V2, with live command mentions).
Pure: no interactions import, so the Web API can build it.
"""
from __future__ import annotations

from typing import Callable, Dict, List, Optional, Tuple

from utils.i18n import msg, tr
from utils.site_urls import WEBSITE_URL

PLUGIN_URL = f"{WEBSITE_URL}/runelite"
REGISTER_URL = f"{WEBSITE_URL}/register"
DOCS_URL = f"{WEBSITE_URL}/docs/getting-started"

#: English; show it with ``tr(TITLE, loc)`` (posted in a clan channel: group language).
TITLE = msg("Getting started with The DropTracker")


def _plain(name: str) -> str:
    return f"`/{name}`"


def sections(mention: Optional[Callable[[str], str]] = None,
             loc: str = "en") -> List[Tuple[str, str]]:
    """[(heading, markdown body)]. ``mention(name)`` renders a slash command
    (a live ``</name:id>`` in the bot); plain code text otherwise. ``loc``:
    the clan's language (the guide is posted in its channel)."""
    m = mention or _plain
    return [
        (tr("1. Install the plugin", loc),
         tr("Search **DropTracker** in the [RuneLite Plugin Hub]({url}). "
            "Tracking starts as soon as it's on.", loc, url=PLUGIN_URL)),
        (tr("2. Optional: turn on \"Use API\"", loc),
         tr("In the plugin's settings, under **Advanced**. It adds live boards, lookups and "
            "in-game event updates to the plugin.", loc)),
        (tr("3. Link your account", loc),
         tr("[Sign in on the website]({url}) or use {claim} here. "
            "Your drops then ping you and show on your profile.", loc,
            url=REGISTER_URL, claim=m('claim-rsn'))),
        (tr("4. Be in the clan's Wise Old Man group", loc),
         tr("That's how your drops count for the clan. Ask a leader if you're missing.", loc)),
        (tr("Good to know", loc),
         tr("{pingme} and {hideme} control pings and privacy. "
            "Missed a drop? Use {submit}. Your points: {points}.", loc,
            pingme=m('pingme'), hideme=m('hideme'), submit=m('submit drop'), points=m('my-points'))),
    ]


def intro(group_name: Optional[str], loc: str = "en") -> str:
    if group_name:
        return tr("**{group}** uses The DropTracker to post drops, personal bests, collection "
                  "logs, pets and events. Here's how to join in.", loc, group=group_name)
    return tr("This clan uses The DropTracker to post drops, personal bests, collection "
              "logs, pets and events. Here's how to join in.", loc)


def guide_embed(group_name: Optional[str], loc: str = "en") -> Dict:
    """Discord embed dict (for ``discord_outbox.enqueue(embed=...)``)."""
    return {
        "title": tr(TITLE, loc),
        "description": intro(group_name, loc),
        "color": 0xC9A14A,
        "fields": [{"name": h, "value": b, "inline": False} for h, b in sections(loc=loc)],
        "footer": {"text": "The DropTracker | droptracker.io"},
    }


def guide_buttons(group_id: Optional[int], loc: str = "en") -> List[Dict[str, str]]:
    """Link buttons (outbox ``components`` format)."""
    out = [
        {"label": tr("Get the plugin", loc), "url": PLUGIN_URL},
        {"label": tr("Link your account", loc), "url": REGISTER_URL},
    ]
    if group_id:
        out.append({"label": tr("Our clan page", loc), "url": f"{WEBSITE_URL}/groups/{group_id}"})
    return out
