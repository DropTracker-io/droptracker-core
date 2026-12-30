"""Per-day uptime of the core Discord bot (web197a).

One row per UTC day, kept for good. ``up`` is a 1440-bit map, one bit per
minute, first minute in the highest bit of the first byte: the same layout as
the Redis bitmap it backs up (services/bot_presence.py). ``first_minute`` is
where recording began that day, 0 for every day but the first.
"""
from sqlalchemy import Column, Date, LargeBinary, SmallInteger

from .base import Base


class BotUptimeDay(Base):
    __tablename__ = "bot_uptime_days"
    __table_args__ = {"extend_existing": True}

    day = Column(Date, primary_key=True)
    first_minute = Column(SmallInteger, nullable=False, default=0)
    up = Column(LargeBinary(180), nullable=False)
