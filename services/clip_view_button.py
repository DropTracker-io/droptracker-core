"""The button that swaps a notification's screenshot and video.

``utils.clip_card`` puts it there. Everything needed is in the post itself, so
it keeps working for as long as the post exists. The swap changes the post:
everyone in the channel sees it.
"""
from __future__ import annotations

import logging

from interactions import Extension, listen
from interactions.api.events import RawGatewayEvent

from utils import clip_card
from utils.i18n import tr

log = logging.getLogger("clip_view_button")

_COMPONENT = 3
_LATER = {"type": 6}  # Answered in time; the post is changed afterwards.
_EPHEMERAL = 64


async def swap(http, app_id, token: str) -> bool:
    """Show the other one. False if Discord no longer has it.

    The post is read again: the copy that comes with the click is shared with
    the library, which has turned its components into objects of its own by now.
    """
    for edit in clip_card.swapped(await http.get_interaction_message(app_id, token)):
        try:
            await http.edit_interaction_message(edit, app_id, token)
            return True
        except Exception as exc:
            if getattr(exc, "status", None) != 400:
                raise
            log.warning("[ClipView] Discord refused a swap: %s", exc)
    return False


async def answer(http, app_id, data: dict) -> None:
    """Handle a click. Does nothing if it was on some other button."""
    if data.get("type") != _COMPONENT:
        return
    locale = clip_card.button_locale((data.get("data") or {}).get("custom_id"))
    if locale is None:
        return
    token = data["token"]
    await http.post_initial_response(_LATER, data["id"], token)
    try:
        if await swap(http, app_id, token):
            return
        text = tr("The other one is no longer available.", locale)
    except Exception:
        log.exception("[ClipView] could not swap")
        text = tr("An error occurred processing your request. Please try again.", locale)
    await http.post_followup({"content": text, "flags": _EPHEMERAL}, app_id, token)


class ClipViewButton(Extension):
    def __init__(self, bot):
        self.bot = bot

    @listen("raw_interaction_create")
    async def on_raw_clip_view(self, event: RawGatewayEvent) -> None:
        try:
            await answer(self.bot.http, self.bot.app.id, event.data or {})
        except Exception:
            log.exception("[ClipView] click failed")


def setup(bot) -> None:
    ClipViewButton(bot)
