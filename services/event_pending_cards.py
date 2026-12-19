"""Keeping "Completion awaiting review" cards in step with a late screenshot.

An ``event_pending`` card (services/notification_service.py) shows the
submission screenshot as its thumbnail (``{proof_url}`` in
services/event_message_layouts.py). A manual submission often has no
screenshot yet when the card posts; the player adds one afterwards with
``/submit proof`` or a DM upload (``data/submissions/manual_proof.attach_proof_url``).
That only wrote the database row, so the website's review queue showed the
image while the Discord card never did.

Two halves fix that:

- :func:`record_card`: the sender remembers every posted card (channel,
  message, and what it rendered from) in Redis, keyed by completion id.
- :func:`refresh_cards`: after a late screenshot lands, re-render those cards
  from the same inputs with the new ``proof_url`` and edit them in place.

Redis, not a table: a screenshot can only be attached to a submission from the
last hour (``PROOF_ATTACH_LOOKBACK_SECONDS``), so the entries are short-lived
by nature. Everything here is best-effort: bookkeeping or an edit that fails
never touches the notification's own status or the player's reply.
"""
from __future__ import annotations

import json
import logging

log = logging.getLogger("event_pending_cards")

CARD_KEY = "events:pending_card:{completion_id}"
# Well past the one-hour attach window, so a queue backlog can't outlive it.
CARD_TTL_SECONDS = 3 * 24 * 3600
# A multi-clan event posts one card per destination; more than this is a bug.
MAX_CARDS_PER_COMPLETION = 10

KIND_COMPONENTS = "components"
KIND_EMBED = "embed"


def card_key(completion_id) -> str:
    return CARD_KEY.format(completion_id=int(completion_id))


def _redis_conn(conn=None):
    if conn is not None:
        return conn
    try:
        from utils.redis import redis_client

        return getattr(redis_client, "client", None)
    except Exception:
        return None


def record_card(completion_id, channel_id, message_id, *, kind: str, data: dict,
                locale=None, ping_text=None, allow_launch: bool = True,
                conn=None) -> bool:
    """Remember one posted card. Returns whether it was stored."""
    conn = _redis_conn(conn)
    try:
        cid = int(completion_id)
    except (TypeError, ValueError):
        return False
    if conn is None or not channel_id or not message_id:
        return False
    entry = {
        "channel_id": str(channel_id),
        "message_id": str(message_id),
        "kind": kind,
        "locale": locale,
        "ping_text": ping_text,
        "allow_launch": bool(allow_launch),
        "data": data,
    }
    try:
        key = card_key(cid)
        conn.rpush(key, json.dumps(entry, default=str))
        conn.ltrim(key, -MAX_CARDS_PER_COMPLETION, -1)
        conn.expire(key, CARD_TTL_SECONDS)
        return True
    except Exception:
        log.warning("[PendingCards] could not record card for completion %s", cid,
                    exc_info=True)
        return False


def load_cards(completion_id, conn=None) -> list:
    """The cards recorded for one completion (oldest first)."""
    conn = _redis_conn(conn)
    if conn is None:
        return []
    try:
        raw = conn.lrange(card_key(completion_id), 0, -1) or []
    except Exception:
        return []
    cards = []
    for item in raw:
        try:
            if isinstance(item, bytes):
                item = item.decode()
            entry = json.loads(item)
        except Exception:
            continue
        if isinstance(entry, dict) and entry.get("channel_id") and entry.get("message_id"):
            cards.append(entry)
    return cards


def card_data_with_proof(data: dict, proof_url: str) -> dict:
    """The stored render input with the screenshot filled in."""
    out = dict(data or {})
    out["proof_url"] = proof_url
    return out


def review_button_rows(completion_id, loc, group_id):
    """The Approve / Reject row an ``event_pending`` card carries (suggestion
    #198). Staff-hosted events (no group) review on the site only. The sender
    and the refresh both build it here so an edit keeps the same buttons."""
    import interactions

    from utils.i18n import tr

    if not group_id:
        return []
    cid = int(completion_id)
    return [interactions.ActionRow(
        interactions.Button(style=interactions.ButtonStyle.GREEN,
                            label=tr("Approve", loc), custom_id=f"dtrv:e:a:{cid}"),
        interactions.Button(style=interactions.ButtonStyle.RED,
                            label=tr("Reject", loc), custom_id=f"dtrv:e:r:{cid}"),
    )]


async def _edit_card(bot, session, event, completion_id, card: dict, proof_url: str) -> bool:
    from services.discord_relay import fetch_channel as relay_fetch_channel

    channel = await relay_fetch_channel(bot, card["channel_id"], feature="events",
                                        ref=f"event_pending:{completion_id}")
    if channel is None:
        return False
    try:
        message = await channel.fetch_message(message_id=card["message_id"])
    except Exception:
        message = None
    if message is None:
        return False  # deleted, or already gone from the channel

    data = card_data_with_proof(card.get("data") or {}, proof_url)
    loc = card.get("locale") or None
    rows = review_button_rows(completion_id, loc or "en", event.group_id)
    if card.get("kind") == KIND_EMBED:
        from utils.embeds import build_event_embed

        embed = build_event_embed("event_pending", data, standings=None,
                                  image_attachment_ref=None, loc=loc or "en")
        await message.edit(embed=embed, components=rows)
        return True

    from services.event_message_layouts import notification_context, render_event_components

    components = render_event_components(
        session, event.group_id, "event_pending",
        notification_context("event_pending", data, locale=loc),
        ping_text=card.get("ping_text"),
        extra_rows=rows,
        allow_launch=bool(card.get("allow_launch", True)),
        locale=loc,
    )
    await message.edit(components=components)
    return True


async def refresh_cards(bot, session, completion_ids, conn=None) -> int:
    """Re-render the recorded cards of every completion in ``completion_ids``
    that is still pending and now has a screenshot. Returns how many messages
    were edited. Never raises."""
    from db.models import Event, EventCompletion

    edited = 0
    for completion_id in completion_ids or []:
        try:
            cards = load_cards(completion_id, conn)
            if not cards:
                continue
            comp = session.query(EventCompletion).filter(
                EventCompletion.id == int(completion_id)).first()
            # A decided card has already been rewritten by the review buttons
            # (services/review_buttons_discord.py); leave it alone.
            if comp is None or comp.status != "pending" or not comp.proof_url:
                continue
            event = session.query(Event).filter(Event.id == comp.event_id).first()
            if event is None:
                continue
            for card in cards:
                try:
                    if await _edit_card(bot, session, event, comp.id, card, comp.proof_url):
                        edited += 1
                except Exception:
                    log.warning("[PendingCards] could not edit card %s for completion %s",
                                card.get("message_id"), completion_id, exc_info=True)
        except Exception:
            log.warning("[PendingCards] refresh failed for completion %s", completion_id,
                        exc_info=True)
    return edited
