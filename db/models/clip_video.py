"""Videos (MP4) of recorder clips: what was asked for, and where they are posted.

How it fits together is described in ``db.clip_videos``.
"""

from sqlalchemy import Boolean, Column, DateTime, Index, Integer, String, Text, UniqueConstraint

from .base import Base


class ClipRender(Base):
    """One video of one clip. Kept after the clip is gone, for the metrics,
    so there is no foreign key to it."""

    __tablename__ = "clip_renders"
    __table_args__ = (
        UniqueConstraint("clip_id", "names", name="uq_clip_renders_clip_names"),
        Index("ix_clip_renders_status", "status", "id"),
        {"extend_existing": True},
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    clip_id = Column(String(23), nullable=False)
    player_id = Column(Integer, nullable=False, index=True)
    #: Shows nearby players' names and chat: only for the clan's own Discord.
    names = Column(Boolean, nullable=False, default=False)
    #: post (a clan's notification), request (the owner) or tester
    reason = Column(String(10), nullable=False)
    #: preparing -> queued -> rendering -> done | failed
    status = Column(String(10), nullable=False, default="preparing")
    tries = Column(Integer, nullable=False, default=0)
    created_at = Column(DateTime, nullable=False)
    claimed_at = Column(DateTime, nullable=True)
    finished_at = Column(DateTime, nullable=True)
    #: How long the last try took, and the size of the video.
    seconds = Column(Integer, nullable=True)
    bytes = Column(Integer, nullable=True)
    error = Column(String(300), nullable=True)


class ClipPost(Base):
    """A Discord notification that gets a video once its clip arrives."""

    __tablename__ = "clip_posts"
    __table_args__ = (
        Index("ix_clip_posts_status", "status", "id"),
        {"extend_existing": True},
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    group_id = Column(Integer, nullable=False, index=True)
    player_id = Column(Integer, nullable=False, index=True)
    channel_id = Column(String(20), nullable=False)
    message_id = Column(String(20), nullable=False)
    #: JSON list of the submission guids the message announces.
    guids = Column(Text, nullable=False)
    clip_id = Column(String(23), nullable=True)
    #: waiting (for the clip) -> matched (video on its way) -> sent | expired | failed;
    #: remake = sent before, and a video made again is on its way to replace it
    status = Column(String(10), nullable=False, default="waiting")
    tries = Column(Integer, nullable=False, default=0)
    created_at = Column(DateTime, nullable=False)
    error = Column(String(300), nullable=True)


class ClipMachineRun(Base):
    """One stretch a rented render machine was running, which is what it costs."""

    __tablename__ = "clip_machine_runs"
    __table_args__ = (
        UniqueConstraint("machine_id", "started_at", name="uq_clip_machine_runs_start"),
        {"extend_existing": True},
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    machine_id = Column(String(20), nullable=False)
    started_at = Column(DateTime, nullable=False, index=True)
    stopped_at = Column(DateTime, nullable=True)
