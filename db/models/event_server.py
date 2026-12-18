"""Event servers (web184a): Discord servers run by site staff for global events.

A row registers one server (the DropTracker Invitational is the first) and the
channels it keeps for events. Staff apply it to a staff-hosted event from
/admin/event-servers, which points the event's Discord config at the server and
switches on a role and private channel per team there. No group owns the
server. See services/event_servers.py.
"""
from __future__ import annotations

from sqlalchemy import Boolean, Column, DateTime, ForeignKey, Integer, String, Text, func

from .base import Base


class EventServer(Base):
    __tablename__ = "event_servers"
    __table_args__ = ({"extend_existing": True},)

    guild_id = Column(String(32), primary_key=True)
    name = Column(String(100), nullable=False)
    # JSON {key: channel id} for services/event_servers.CHANNEL_KEYS.
    channels = Column(Text, nullable=True)
    # Team voice channels alongside the text ones.
    team_voice = Column(Boolean, nullable=False, default=False)
    # Members with this role approve clans' requests to join (web185a).
    staff_role_id = Column(String(32), nullable=True)
    created_at = Column(DateTime, nullable=False, default=func.now())
    updated_at = Column(DateTime, nullable=False, default=func.now(), onupdate=func.now())
    updated_by = Column(Integer, ForeignKey("users.user_id", ondelete="SET NULL"), nullable=True)
