"""A clan's Submit cards (web194a, suggestion #307).

Each row is one card the core bot keeps in a Discord channel: a title, a
message and the Submit button (``services/submit_panel_discord.py``). A clan
has as many as it likes up to ``MAX_SUBMIT_CARDS``, free on every plan. The
wording is the clan's own; a card never limits what can be submitted.

``posted_*`` is the bot's bookkeeping. Deleting a card sets ``deleted_at``:
the web API has no Discord connection, so the bot removes the message and
then the row.
"""
from __future__ import annotations

from sqlalchemy import Column, DateTime, ForeignKey, Index, Integer, String, func

from .base import Base

MAX_SUBMIT_CARDS = 10


class GroupSubmitCard(Base):
    __tablename__ = "group_submit_cards"
    __table_args__ = (
        Index("ix_group_submit_cards_group", "group_id"),
        {"extend_existing": True},
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    group_id = Column(Integer, ForeignKey("groups.group_id", ondelete="CASCADE"), nullable=False)
    channel_id = Column(String(32), nullable=False)
    # Empty = the default wording, in the group's language.
    title = Column(String(100), nullable=False, default="", server_default="")
    message = Column(String(1000), nullable=False, default="", server_default="")
    button_label = Column(String(80), nullable=False, default="", server_default="")
    # "#rrggbb", or empty for no accent.
    color = Column(String(7), nullable=False, default="", server_default="")
    posted_channel_id = Column(String(32), nullable=True)
    posted_message_id = Column(String(32), nullable=True)
    # Fingerprint of what the posted message shows; a change edits it.
    posted_variant = Column(String(32), nullable=True)
    deleted_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=func.now(), nullable=False)
    updated_at = Column(DateTime, default=func.now(), onupdate=func.now(), nullable=False)
