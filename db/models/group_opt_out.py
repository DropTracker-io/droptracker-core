"""A player's standing request to NOT be a member of a group (ticket #571).

Group membership is written by several paths that have no idea what the player
wants: the Wise Old Man roster sync adds everyone on the clan's WOM group,
re-claiming an RSN in a clan's Discord attaches that clan, and so on. A player
who left the clan (or never wanted it tracking them) had no way out while the
clan's WOM group still listed them.

One row here means "never put this player in this group". Every membership
write goes through :meth:`db.models.player.Player.add_group`, which refuses
while a row exists; the rules live in :mod:`db.group_opt_outs`. Only the
player's own Discord user creates or clears a row, from the website.
"""
from __future__ import annotations

from sqlalchemy import Column, DateTime, ForeignKey, Integer, UniqueConstraint, func

from .base import Base


class PlayerGroupOptOut(Base):
    __tablename__ = "player_group_opt_outs"
    __table_args__ = (
        UniqueConstraint("player_id", "group_id", name="uq_player_group_opt_out"),
        {"extend_existing": True},
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    # player_id lookups use uq_player_group_opt_out (player_id leads it).
    # CASCADE both ways: the opt-out is about the pair, and must never be what
    # stops a player or a group being removed (scripts/purge_group.py finds it
    # through this FK).
    player_id = Column(
        Integer, ForeignKey("players.player_id", ondelete="CASCADE"), nullable=False
    )
    group_id = Column(
        Integer, ForeignKey("groups.group_id", ondelete="CASCADE"), nullable=False, index=True
    )
    # The Discord user who asked (the player's owner at the time).
    user_id = Column(Integer, ForeignKey("users.user_id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime, nullable=False, server_default=func.now())
