"""Product analytics events (web180a). Written only by
services/product_analytics.flush(); see that module for what goes in here and
what deliberately does not (no IPs, user agents or free text).
"""
from __future__ import annotations

from sqlalchemy import BigInteger, Column, DateTime, Index, Integer, String

from .base import Base


class AnalyticsEvent(Base):
    __tablename__ = "analytics_events"
    __table_args__ = (
        Index("idx_ae_name_ts", "name", "ts"),
        Index("idx_ae_group_ts", "group_id", "ts"),
        Index("idx_ae_user_ts", "user_id", "ts"),
        Index("idx_ae_ts", "ts"),
        {"extend_existing": True},
    )

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    ts = Column(DateTime, nullable=False)          # UTC
    name = Column(String(40), nullable=False)
    # No foreign keys: an analytics row must never block deleting a user or
    # group (data removal deletes by these columns instead).
    user_id = Column(Integer, nullable=True)
    group_id = Column(Integer, nullable=True)
    anon_id = Column(String(32), nullable=True)
    source = Column(String(12), nullable=False)
    props = Column(String(1000), nullable=True)    # small JSON object
