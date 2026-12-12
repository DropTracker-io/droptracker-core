"""Loot Rush event extension and its incremental, event-scoped GP ledger.

See services/loot_rush_runtime.py for how the ledger is fed and resolved.
"""

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    func,
    true,
)

from .base import Base


class EventLootRush(Base):
    __tablename__ = "web_event_loot_rush"

    event_id = Column(Integer, ForeignKey("web_events.id", ondelete="CASCADE"), primary_key=True)
    config = Column(JSON, nullable=False)
    updated_by = Column(Integer, nullable=False)
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now(), nullable=False)
    # {player_id: [joined_ts, team_id, team_name, player_name, left_ts]}. The
    # first observed team is kept, so a later team edit never moves old GP.
    roster = Column(JSON, nullable=True)
    # Running per-competitor totals: {"<competitor_id>": "<gp>"}. Kept as
    # strings so values above 2^53 survive every JSON reader.
    tallies = Column(JSON, nullable=True)
    live_standings = Column(JSON, nullable=True)
    final_standings = Column(JSON, nullable=True)
    finalized_at = Column(DateTime, nullable=True)
    # Last split-participation scan and last full reconcile (safety net).
    scanned_at = Column(DateTime, nullable=True)
    reconciled_at = Column(DateTime, nullable=True)
    # Per-drop ledger deleted after the retention window (final standings stay).
    pruned_at = Column(DateTime, nullable=True)


class EventLootRushDrop(Base):
    """One row per drop the event has seen. Keeps the source ID even if
    moderation has since removed the drop."""

    __tablename__ = "web_event_loot_rush_drops"
    __table_args__ = (
        CheckConstraint("revision >= 0", name="ck_lr_revision"),
        CheckConstraint(
            "outcome IN ('new','credited','pending','excluded')", name="ck_lr_outcome"
        ),
        Index("ix_lr_drop_event", "drop_id", "event_id"),
        Index("ix_lr_event_dirty", "event_id", "dirty", "updated_at"),
        Index("ix_lr_event_outcome", "event_id", "outcome"),
    )

    event_id = Column(
        Integer, ForeignKey("web_event_loot_rush.event_id", ondelete="CASCADE"), primary_key=True
    )
    drop_id = Column(BigInteger, primary_key=True)
    revision = Column(BigInteger, nullable=False, default=0, server_default="0")
    received_at = Column(DateTime, nullable=False)
    outcome = Column(String(16), nullable=False, default="new", server_default="new")
    # True until the sweep has resolved the drop's current state.
    dirty = Column(Boolean, nullable=False, default=True, server_default=true())
    fingerprint = Column(String(64), nullable=True)
    review = Column(String(16), nullable=True)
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
