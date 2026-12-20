"""GuildTracker link (dev-tracker #47, web181a).

A clan whose Discord server runs GuildTracker connects DropTracker there.
DropTracker then keeps members' Discord names in step with their accounts
(names are pushed from ONE clan per server, the "names clan") and turns the
voice time GuildTracker records into clan points under the clan's own rules.

Tables:

* ``guildtracker_links``        one row per group whose ``guild_id`` is a
                                connected server (t502). History is kept when
                                it disconnects (``connected`` False).
* ``guildtracker_state``        small key/value rows: the event-log cursor (t503).
* ``guildtracker_name_issues``  what the clan settings card lists: nickname
                                failures, name conflicts, members who own their
                                name, names that are not a claimed account (t505/t508).
* ``guildtracker_name_state``   what we last sent per member, so a member who
                                leaves can be cleared and status can count work.
* ``voice_point_carry``         per (group, Discord member): leftover seconds,
                                today's points (the cap) and the ledger row
                                being added to (t507).
* ``voice_point_pieces``        voice pieces already counted, per group
                                (idempotency on GuildTracker's piece id).
"""
from __future__ import annotations

from sqlalchemy import (BigInteger, Boolean, Column, Date, DateTime, ForeignKey, Index, Integer,
                        String, Text, UniqueConstraint, func)

from .base import Base


class GuildTrackerLink(Base):
    __tablename__ = "guildtracker_links"
    __table_args__ = (
        Index("ix_gt_links_guild", "guild_id"),
        {"extend_existing": True},
    )

    group_id = Column(Integer, ForeignKey("groups.group_id", ondelete="CASCADE"), primary_key=True,
                      autoincrement=False)
    guild_id = Column(String(32), nullable=False)
    connected = Column(Boolean, nullable=False, default=False)
    # Comma-separated GuildTracker scopes the server granted (ign.read, ...).
    scopes = Column(String(255), nullable=False, default="")
    connected_at = Column(DateTime, nullable=True)
    disconnected_at = Column(DateTime, nullable=True)
    bot_present = Column(Boolean, nullable=False, default=False)
    last_seen_at = Column(DateTime, nullable=True)
    last_error = Column(String(300), nullable=True)
    # D3: exactly one group per guild pushes names. Enforced in
    # services/guildtracker_link.set_names_clan (row lock over the guild).
    names_source = Column(Boolean, nullable=False, default=False)
    # The server switched names off (ign_off): pushes pause until a
    # reconcile finds them on again.
    names_off_at = Column(DateTime, nullable=True)
    last_full_sync_at = Column(DateTime, nullable=True)
    resync_requested_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, nullable=False, default=func.now())
    updated_at = Column(DateTime, nullable=False, default=func.now(), onupdate=func.now())

    def scope_set(self) -> set:
        return {s.strip() for s in (self.scopes or "").split(",") if s.strip()}


class GuildTrackerState(Base):
    __tablename__ = "guildtracker_state"
    __table_args__ = ({"extend_existing": True},)

    key = Column(String(64), primary_key=True)
    value = Column(String(255), nullable=False, default="")
    updated_at = Column(DateTime, nullable=False, default=func.now(), onupdate=func.now())


#: guildtracker_name_issues.kind values.
ISSUE_KINDS = ("nickname_failed", "name_taken", "member_owned", "blocked_name", "unclaimed_name")


class GuildTrackerNameIssue(Base):
    __tablename__ = "guildtracker_name_issues"
    __table_args__ = (
        UniqueConstraint("group_id", "discord_user_id", "kind", name="uq_gt_issue"),
        Index("ix_gt_issue_group", "group_id", "kind"),
        {"extend_existing": True},
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    group_id = Column(Integer, ForeignKey("groups.group_id", ondelete="CASCADE"), nullable=False)
    discord_user_id = Column(String(32), nullable=False)
    kind = Column(String(24), nullable=False)
    # Reason (nickname_failed), the name involved, or who holds it.
    detail = Column(String(255), nullable=True)
    created_at = Column(DateTime, nullable=False, default=func.now())
    updated_at = Column(DateTime, nullable=False, default=func.now(), onupdate=func.now())


class GuildTrackerNameState(Base):
    __tablename__ = "guildtracker_name_state"
    __table_args__ = ({"extend_existing": True},)

    group_id = Column(Integer, ForeignKey("groups.group_id", ondelete="CASCADE"), primary_key=True,
                      autoincrement=False)
    discord_user_id = Column(String(32), primary_key=True)
    ign = Column(String(64), nullable=False)
    alts = Column(Text, nullable=True)   # JSON list
    pushed_at = Column(DateTime, nullable=False, default=func.now())


class VoicePointCarry(Base):
    __tablename__ = "voice_point_carry"
    __table_args__ = ({"extend_existing": True},)

    group_id = Column(Integer, ForeignKey("groups.group_id", ondelete="CASCADE"), primary_key=True,
                      autoincrement=False)
    discord_user_id = Column(String(32), primary_key=True)
    # Counted seconds not yet worth a whole point.
    carry_seconds = Column(Integer, nullable=False, default=0)
    # The UTC day the counters below describe.
    day = Column(Date, nullable=True)
    points_today = Column(Integer, nullable=False, default=0)
    seconds_today = Column(Integer, nullable=False, default=0)
    # The player_points row today's points are added to, and its player.
    ledger_row_id = Column(Integer, nullable=True)
    ledger_player_id = Column(Integer, nullable=True)
    # Counted voice time this calendar month (YYYYMM), for the member card.
    month = Column(String(6), nullable=True)
    month_seconds = Column(Integer, nullable=False, default=0)
    month_points = Column(Integer, nullable=False, default=0)
    updated_at = Column(DateTime, nullable=False, default=func.now(), onupdate=func.now())


class VoicePointPiece(Base):
    __tablename__ = "voice_point_pieces"
    __table_args__ = (
        Index("ix_vpp_created", "created_at"),
        {"extend_existing": True},
    )

    group_id = Column(Integer, primary_key=True, autoincrement=False)
    piece_id = Column(BigInteger, primary_key=True, autoincrement=False)
    created_at = Column(DateTime, nullable=False, default=func.now())
