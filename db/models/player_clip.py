"""Clips the RuneLite plugin's recorder uploaded, one row per clip.

A clip is a recording of what the game drew, not a video. The row says whose
it is and what it shows; the recording itself is a file. Rules, limits and
file places are in ``db.player_clips``.
"""

from sqlalchemy import Boolean, Column, DateTime, ForeignKey, Index, Integer, String, Text, func

from .base import Base


class PlayerClip(Base):
    __tablename__ = "player_clips"
    __table_args__ = (
        Index("ix_player_clips_player_created", "player_id", "created_at"),
        Index("ix_player_clips_poster", "poster", "created_at"),
        {"extend_existing": True},
    )

    #: UTC time and eight random hex digits; also the name of its files.
    id = Column(String(23), primary_key=True)
    player_id = Column(Integer, ForeignKey("players.player_id"), nullable=False)
    #: Who owned the account when the clip was made. Only they may see it, so
    #: a clip does not follow the account to whoever claims it later. NULL when
    #: nobody had claimed the account (``db.clip_access``).
    user_id = Column(Integer, ForeignKey("users.user_id"), nullable=True, index=True)
    #: The player asked for this one (button, hotkey, recording).
    custom = Column(Boolean, nullable=False, default=False)
    #: JSON list of [submission type, what the plugin called it, submission guid].
    moments = Column(Text, nullable=False, default="[]")
    #: The first moment's submission guid: how a notification finds its clip.
    guid = Column(String(120), nullable=True, index=True)
    seconds = Column(Integer, nullable=False, default=0)
    bytes = Column(Integer, nullable=False, default=0)
    created_at = Column(DateTime, nullable=False, default=func.utc_timestamp())
    #: The preview picture (``db.clip_posters``): wanted -> making -> done | failed
    poster = Column(String(8), nullable=False, default="wanted", server_default="wanted")
    poster_tries = Column(Integer, nullable=False, default=0, server_default="0")
    #: When a machine took it, then when it was settled.
    poster_at = Column(DateTime, nullable=True)
