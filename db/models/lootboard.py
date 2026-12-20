from .base import Base
from sqlalchemy import Boolean, Column, DateTime, ForeignKey, Integer, SmallInteger, String, true
from sqlalchemy import func

class LootboardStyle(Base):
    __tablename__ = 'lootboards'
    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(255), nullable=False)
    category = Column(String(255), nullable=False)
    description = Column(String(255), nullable=False)
    local_url = Column(String(255), nullable=False)
    date_added = Column(DateTime, default=func.now())
    date_updated = Column(DateTime, onupdate=func.now(), default=func.now())


class LootboardSeason(Base):
    """A holiday window during which groups with ``seasonal_boards`` on are
    drawn with ``style_id`` instead of their own style (utils/seasonal_boards).
    Edited at /admin/seasonal-boards (web183a)."""
    __tablename__ = 'lootboard_seasons'
    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(64), nullable=False)
    style_id = Column(Integer, ForeignKey('lootboards.id'), nullable=False)
    # The holiday itself; the window is days_before .. days_after around it.
    month = Column(SmallInteger, nullable=False)
    day = Column(SmallInteger, nullable=False)
    days_before = Column(SmallInteger, nullable=False, default=6, server_default='6')
    days_after = Column(SmallInteger, nullable=False, default=6, server_default='6')
    enabled = Column(Boolean, nullable=False, default=True, server_default=true())
    created_at = Column(DateTime, nullable=False, default=func.now(), server_default=func.now())
    updated_at = Column(DateTime, nullable=False, default=func.now(), server_default=func.now())
    updated_by = Column(Integer, nullable=True)
