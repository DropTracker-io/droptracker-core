"""Main account per member (dev-tracker #47 t504, web181a).

``user_main_choices``  the account a member picked as their main (one per
                       user, applied in every clan that account is in).
``user_group_mains``   the resolved main per (user, clan), written by
                       db/main_accounts.py whenever something that decides it
                       changes, so readers (name pushes, voice points) never
                       work it out on the hot path.
"""
from __future__ import annotations

from sqlalchemy import Column, DateTime, ForeignKey, Index, Integer, func

from .base import Base


class UserMainChoice(Base):
    __tablename__ = "user_main_choices"
    __table_args__ = ({"extend_existing": True},)

    user_id = Column(Integer, ForeignKey("users.user_id", ondelete="CASCADE"), primary_key=True,
                     autoincrement=False)
    player_id = Column(Integer, ForeignKey("players.player_id", ondelete="CASCADE"), nullable=False)
    updated_at = Column(DateTime, nullable=False, default=func.now(), onupdate=func.now())


class UserGroupMain(Base):
    __tablename__ = "user_group_mains"
    __table_args__ = (
        Index("ix_ugm_group", "group_id"),
        {"extend_existing": True},
    )

    user_id = Column(Integer, ForeignKey("users.user_id", ondelete="CASCADE"), primary_key=True,
                     autoincrement=False)
    group_id = Column(Integer, ForeignKey("groups.group_id", ondelete="CASCADE"), primary_key=True,
                      autoincrement=False)
    player_id = Column(Integer, ForeignKey("players.player_id", ondelete="CASCADE"), nullable=False)
    computed_at = Column(DateTime, nullable=False, default=func.now(), onupdate=func.now())
