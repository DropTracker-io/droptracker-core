"""What is worked out from a player's stat history, and the two histories
the WOM-shaped API needs that we did not keep (web170a).

All four tables are written by one background loop
(``services/stat_derivations.py`` in ``droptracker-player-updates``), except
name changes, which are recorded where a player row is renamed
(``db/name_changes.py``). ``player_id`` and ``group_id`` are ours; the API
swaps in Wise Old Man's ids on the way out.

No foreign keys, like ``player_stat_snapshots``: rows are written in bulk by
a background job and a deleted player's rows are simply never read again.
"""
from sqlalchemy import BigInteger, Column, DateTime, Float, Index, Integer, String

from .base import Base


class PlayerRecord(Base):
    """A player's best gain in a metric over a period ('day', 'week',
    'month', 'year'): the highest "gained" the derivation loop ever saw."""
    __tablename__ = "player_records"
    __table_args__ = (
        Index("ix_player_records_board", "period", "metric", "value"),
        {"extend_existing": True},
    )

    player_id = Column(Integer, primary_key=True, autoincrement=False)
    period = Column(String(8), primary_key=True)
    metric = Column(String(40), primary_key=True)
    # Double precision: a single-precision float cannot hold 1,018,859 exactly,
    # and a record that reads back lower than it was written is "beaten" by
    # the same gain on every pass.
    value = Column(Float(53), nullable=False)
    updated_at = Column(DateTime, nullable=False)


class PlayerAchievement(Base):
    """An achievement a player holds (WOM's definitions,
    data/efficiency/achievements.json). ``achieved_at`` is NULL when they
    already had it the first time we looked: the date is unknown, which the
    API reports the way WOM does (1970-01-01, accuracy -1). ``accuracy`` is
    the milliseconds between the readings either side of the moment."""
    __tablename__ = "player_achievements"
    __table_args__ = (
        Index("ix_player_achievements_recent", "achieved_at"),
        {"extend_existing": True},
    )

    player_id = Column(Integer, primary_key=True, autoincrement=False)
    name = Column(String(64), primary_key=True)
    metric = Column(String(40), nullable=False)
    measure = Column(String(12), nullable=False)
    threshold = Column(BigInteger, nullable=False)
    achieved_at = Column(DateTime, nullable=True)
    accuracy = Column(BigInteger, nullable=True)
    recorded_at = Column(DateTime, nullable=False)


class PlayerNameChange(Base):
    """A player row was renamed. Spelling-only changes ('Beast_Owned' to
    'Beast Owned') are not recorded: the game treats those as one name."""
    __tablename__ = "player_name_changes"
    __table_args__ = (
        Index("ix_player_name_changes_player", "player_id", "created_at"),
        Index("ix_player_name_changes_recent", "created_at"),
        {"extend_existing": True},
    )

    id = Column(BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True)
    player_id = Column(Integer, nullable=False)
    old_name = Column(String(20), nullable=False)
    new_name = Column(String(20), nullable=False)
    created_at = Column(DateTime, nullable=False)


class GroupActivity(Base):
    """A member joined, left or changed role in a clan, as seen by comparing
    the roster from one look to the next (``type``: joined / left /
    changed_role)."""
    __tablename__ = "group_activity"
    __table_args__ = (
        Index("ix_group_activity_group", "group_id", "created_at"),
        {"extend_existing": True},
    )

    id = Column(BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True)
    group_id = Column(Integer, nullable=False)
    player_id = Column(Integer, nullable=False)
    type = Column(String(12), nullable=False)
    role = Column(String(40), nullable=True)
    created_at = Column(DateTime, nullable=False)
