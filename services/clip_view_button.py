"""The button that swaps a notification's screenshot and video.

``utils.clip_card`` puts it there. Everything needed is in the message that
comes with the click, so a post keeps working for as long as it exists. The
swap changes the post itself: everyone in the channel sees it.
"""
from __future__ import annotations

import logging

from interactions import Extension, listen
from interactions.api.events import RawGatewayEvent

from utils import clip_card
from utils.i18n import tr

log = logging.getLogger("clip_view_button")

_COMPONENT = 3
_REPLY, _UPDATE = 4, 7
_EPHEMERAL = 64


def answer(data: dict) -> dict | None:
    """The response to a click, or None if it was on some other button."""
    if data.get("type") != _COMPONENT:
        return None
    locale = clip_card.button_locale((data.get("data") or {}).get("custom_id"))
    if locale is None:
        return None
    try:
        edit = clip_card.swapped(data.get("message") or {}, locale)
    except Exception:
        log.exception("[ClipView] could not swap")
        edit = None
    if edit is None:
        return {"type": _REPLY, "data": {
            "content": tr("The other one is no longer available.", locale), "flags": _EPHEMERAL}}
    return {"type": _UPDATE, "data": edit}


class ClipViewButton(Extension):
    def __init__(self, bot):
        self.bot = bot

    @listen("raw_interaction_create")
    async def on_raw_clip_view(self, event: RawGatewayEvent) -> None:
        data = event.data or {}
        response = answer(data)
        if response is None:
            return
        try:
            await self.bot.http.post_initial_response(response, data["id"], data["token"])
        except Exception:
            log.exception("[ClipView] click failed")


def setup(bot) -> None:
    ClipViewButton(bot)
