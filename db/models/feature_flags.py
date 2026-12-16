"""Feature flags (web179a): staged rollouts without a deploy.

Which flags exist is decided in code (services/feature_flags.FLAGS), how far
each one is rolled out is decided here. A flag with no row is at its code
default. See services/feature_flags.py for the evaluation rule.
"""
from __future__ import annotations

from sqlalchemy import (Boolean, Column, DateTime, ForeignKey, Index, Integer, String,
                        UniqueConstraint, func)

from .base import Base


class FeatureFlag(Base):
    __tablename__ = "feature_flags"
    __table_args__ = ({"extend_existing": True},)

    key = Column(String(64), primary_key=True)
    # On for everyone. The rest only widen a flag that is not on.
    enabled = Column(Boolean, nullable=False, default=False)
    # Site staff always get it (the usual first step).
    staff = Column(Boolean, nullable=False, default=False)
    # 0-100: this share of users, stable per user (the same people stay in).
    rollout_percent = Column(Integer, nullable=False, default=0)
    updated_at = Column(DateTime, nullable=False, default=func.now(), onupdate=func.now())
    updated_by = Column(Integer, ForeignKey("users.user_id", ondelete="SET NULL"), nullable=True)


class FeatureFlagTarget(Base):
    """One user or group the flag is on for, whatever the rest says."""

    __tablename__ = "feature_flag_targets"
    __table_args__ = (
        UniqueConstraint("flag_key", "target_type", "target_id", name="uq_ffs_target"),
        Index("idx_fft_target", "target_type", "target_id"),
        {"extend_existing": True},
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    flag_key = Column(String(64), ForeignKey("feature_flags.key", ondelete="CASCADE"),
                      nullable=False)
    target_type = Column(String(8), nullable=False)   # "user" | "group"
    target_id = Column(Integer, nullable=False)
    note = Column(String(120), nullable=True)
    created_at = Column(DateTime, nullable=False, default=func.now())
    created_by = Column(Integer, ForeignKey("users.user_id", ondelete="SET NULL"), nullable=True)
