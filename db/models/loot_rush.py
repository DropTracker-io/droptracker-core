"""Loot Rush event extension and rebuildable, event-scoped GP ledger."""

from sqlalchemy import (
    JSON,
    BigInteger,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    func,
)

from .base import Base


class EventLootRush(Base):
    __tablename__ = "web_event_loot_rush"

    event_id = Column(Integer, ForeignKey("web_events.id", ondelete="CASCADE"), primary_key=True)
    config = Column(JSON, nullable=False)
    updated_by = Column(Integer, nullable=False)
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now(), nullable=False)
    roster = Column(JSON, nullable=True)
    live_standings = Column(JSON, nullable=True)
    final_standings = Column(JSON, nullable=True)
    finalized_at = Column(DateTime, nullable=True)


class EventLootRushDrop(Base):
    """Keep the source ID even if moderation has since removed the drop."""

    __tablename__ = "web_event_loot_rush_drops"
    __table_args__ = (
        CheckConstraint("revision >= 0", name="ck_lr_revision"),
        CheckConstraint("outcome IN ('solo','split','pending','excluded')", name="ck_lr_outcome"),
        Index("ix_lr_drop_event", "drop_id", "event_id"),
        Index("ix_lr_event_outcome", "event_id", "outcome"),
    )

    event_id = Column(
        Integer, ForeignKey("web_event_loot_rush.event_id", ondelete="CASCADE"), primary_key=True
    )
    drop_id = Column(BigInteger, primary_key=True)
    revision = Column(BigInteger, nullable=False)
    received_at = Column(DateTime, nullable=False)
    outcome = Column(String(16), nullable=False)
    fingerprint = Column(String(64), nullable=True)
    review = Column(String(16), nullable=True)
    evidence_player_id = Column(Integer, nullable=True)
    reason = Column(String(255), nullable=True)
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now(), nullable=False)


class EventLootRushCredit(Base):
    """Player and team IDs are historical snapshots, independent of roster edits."""

    __tablename__ = "web_event_loot_rush_credits"
    __table_args__ = (
        ForeignKeyConstraint(
            ["event_id", "drop_id"],
            ["web_event_loot_rush_drops.event_id", "web_event_loot_rush_drops.drop_id"],
            ondelete="CASCADE",
        ),
        CheckConstraint("gp >= 0", name="ck_lr_gp"),
        Index("ix_lr_event_player", "event_id", "player_id"),
        Index("ix_lr_event_team_drop", "event_id", "team_id", "drop_id"),
    )

    event_id = Column(Integer, primary_key=True)
    drop_id = Column(BigInteger, primary_key=True)
    player_id = Column(Integer, primary_key=True)
    team_id = Column(Integer, nullable=True)
    gp = Column(BigInteger, nullable=False)
