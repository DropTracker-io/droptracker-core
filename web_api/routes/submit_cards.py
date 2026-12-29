"""A clan's Submit cards (suggestion #307): up to ten, free on every plan.

  GET    /api/v1/groups/{id}/submit-cards            (settings.edit)
  POST   /api/v1/groups/{id}/submit-cards            {channel_id, title?, message?, button_label?, color?}
  PATCH  /api/v1/groups/{id}/submit-cards/{card_id}  any of the same
  DELETE /api/v1/groups/{id}/submit-cards/{card_id}

Every handler answers with the whole list. The core bot posts, moves, edits
and removes the messages from these rows within a minute
(``services/submit_panel_discord.reconcile_all``).
"""
from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime

from quart import Blueprint, jsonify

from db import AuditLog
from db.models import Group, GroupSubmitCard
from db.models.submit_card import MAX_SUBMIT_CARDS
from web_api.common import abort_problem, db_session, private_no_store
from web_api.config_registry import parse_channel_ref
from web_api.deps import (
    assert_group_permission,
    current_user_id,
    json_body,
    load_user,
    manageable_guild_ids,
)

submit_cards_bp = Blueprint("v1_submit_cards", __name__)

#: Text field -> its longest value (the columns' sizes; Discord allows an
#: 80 character button label).
TEXT_LIMITS = {"title": 100, "message": 1000, "button_label": 80}
_COLOR = re.compile(r"#[0-9a-fA-F]{6}")


def clean_fields(body: dict, *, creating: bool) -> dict:
    """The validated columns in ``body``. Raises a 422 problem."""
    if not isinstance(body, dict):
        abort_problem(422, "Invalid card", "Send the card as a JSON object.")
    out = {}
    if creating or "channel_id" in body:
        channel = parse_channel_ref(body.get("channel_id"))
        if not channel:
            abort_problem(422, "Pick a channel", "Choose the channel to post the card in.")
        out["channel_id"] = str(channel)
    for key, limit in TEXT_LIMITS.items():
        if key not in body:
            continue
        value = body[key]
        if value is not None and not isinstance(value, str):
            abort_problem(422, "Invalid card", f"'{key}' must be text.")
        value = (value or "").strip()
        if key != "message":
            value = " ".join(value.split())  # one line: a heading and a button
        if len(value) > limit:
            abort_problem(422, "Text too long", f"'{key}' can be at most {limit} characters.")
        out[key] = value
    if "color" in body:
        color = body["color"] or ""
        if not isinstance(color, str) or (color and not _COLOR.fullmatch(color)):
            abort_problem(422, "Invalid color", "'color' must look like #c8aa6e.")
        out["color"] = color.lower()
    return out


def _live(s, group_id: int):
    return (s.query(GroupSubmitCard)
            .filter(GroupSubmitCard.group_id == group_id, GroupSubmitCard.deleted_at.is_(None))
            .order_by(GroupSubmitCard.id).all())


def _serialize(card) -> dict:
    return {
        "id": int(card.id),
        "channel_id": card.channel_id,
        "title": card.title or "",
        "message": card.message or "",
        "button_label": card.button_label or "",
        "color": card.color or "",
        "posted": bool(card.posted_message_id) and card.posted_channel_id == card.channel_id,
    }


def _payload(s, group_id: int) -> dict:
    return {"cards": [_serialize(c) for c in _live(s, group_id)], "limit": MAX_SUBMIT_CARDS}


def _check_channel(s, group, channel_id: str) -> None:
    """Refuse a channel that is in none of the clan's servers, when the bot's
    channel list says so. No list yet = accepted, as for channel settings."""
    from db import Guild
    from web_api.routes.group_setup import _channel_cache, _redis

    guild_ids = {str(r.guild_id) for r in s.query(Guild.guild_id).filter(Guild.group_id == group.group_id)}
    if group.guild_id:
        guild_ids.add(str(group.guild_id))
    conn = _redis()
    lists = [_channel_cache(conn, g) for g in guild_ids]
    if lists and all(c is not None for c in lists) and not any(str(channel_id) in c for c in lists):
        abort_problem(422, "Not your channel", "That channel isn't in your clan's Discord server.")


def _audit(s, user_id, group_id, action, card_id, before, after) -> None:
    s.add(AuditLog(actor_user_id=user_id, group_id=group_id, action=action,
                   target=f"group_submit_cards.{card_id}",
                   before=json.dumps(before) if before else None,
                   after=json.dumps(after) if after else None))


async def _handle(group_id: int, work):
    user_id = current_user_id()

    def _run():
        with db_session() as s:
            user = load_user(s, user_id)
            assert_group_permission(s, user_id, group_id, "settings.edit",
                                    manageable_guild_ids(user_id), user=user)
            if work is not None:
                # The row lock makes the ten-card limit hold for two saves at once.
                group = (s.query(Group).filter(Group.group_id == group_id)
                         .populate_existing().with_for_update().first())
                if group is None:
                    abort_problem(404, "Group not found", f"No group with id {group_id}.")
                work(s, group, user_id)
                s.commit()
            return _payload(s, group_id)

    return private_no_store(jsonify(await asyncio.to_thread(_run)))


def _card_or_404(s, group_id: int, card_id: int):
    card = next((c for c in _live(s, group_id) if c.id == card_id), None)
    if card is None:
        abort_problem(404, "Card not found", "That Submit card no longer exists.")
    return card


@submit_cards_bp.get("/groups/<int:group_id>/submit-cards")
async def list_submit_cards(group_id: int):
    return await _handle(group_id, None)


@submit_cards_bp.post("/groups/<int:group_id>/submit-cards")
async def add_submit_card(group_id: int):
    fields = clean_fields(await json_body(), creating=True)

    def _add(s, group, user_id):
        if len(_live(s, group_id)) >= MAX_SUBMIT_CARDS:
            abort_problem(409, "Card limit reached",
                          f"A clan can have up to {MAX_SUBMIT_CARDS} Submit cards.")
        _check_channel(s, group, fields["channel_id"])
        card = GroupSubmitCard(group_id=group_id, **fields)
        s.add(card)
        s.flush()
        _audit(s, user_id, group_id, "submit_card.create", card.id, None, fields)

    return await _handle(group_id, _add)


@submit_cards_bp.patch("/groups/<int:group_id>/submit-cards/<int:card_id>")
async def edit_submit_card(group_id: int, card_id: int):
    fields = clean_fields(await json_body(), creating=False)

    def _edit(s, group, user_id):
        card = _card_or_404(s, group_id, card_id)
        changed = {k: v for k, v in fields.items() if (getattr(card, k) or "") != v}
        if not changed:
            return
        if "channel_id" in changed:
            _check_channel(s, group, changed["channel_id"])
        before = {k: getattr(card, k) for k in changed}
        for k, v in changed.items():
            setattr(card, k, v)
        _audit(s, user_id, group_id, "submit_card.update", card_id, before, changed)

    return await _handle(group_id, _edit)


@submit_cards_bp.delete("/groups/<int:group_id>/submit-cards/<int:card_id>")
async def delete_submit_card(group_id: int, card_id: int):
    def _delete(s, _group, user_id):
        card = _card_or_404(s, group_id, card_id)
        card.deleted_at = datetime.utcnow()  # the bot removes the message, then the row
        _audit(s, user_id, group_id, "submit_card.delete", card_id,
               {"channel_id": card.channel_id, "title": card.title}, None)

    return await _handle(group_id, _delete)
