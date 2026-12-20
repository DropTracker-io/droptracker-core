"""Account *state* — what a player currently has, as opposed to what happened.

Everything else in this schema is an event stream: ``drops``, ``collection``,
``combat_achievement`` and friends each record the moment something occurred.
That answers "what did they get last week?" but cannot answer "what do they have
now?", because anything obtained before the plugin was installed never produced
an event. A collection log page, a combat achievement tier, a quest list and any
"who has the most slots?" leaderboard all need current state.

These tables are therefore **idempotent upserts, not appends**: one row per
player per item / quest / diary tier, rewritten in place by each sync. Re-syncing
the same snapshot twice changes nothing, which is what makes the sync endpoint
safe to retry.

Growth is bounded by design — a player can only have so many collection log
slots, quests and diary tiers, so these tables converge rather than accumulate.
The one thing that is a history rather than a state is ``PlayerStatSnapshot``:
stats over time, bounded by the retention job rather than by the game, while
``player_exp`` keeps the latest values.

Sizing note before this ships to production: ``player_clog_items`` is up to
~1,500 rows per player who opens their collection log. Do the arithmetic against
the real player count — the dev box carries a 7-day slice and will understate it.
The sync stores ids the collection log structure does not define as well (they
are how a wrong id in the structure is found), so the real ceiling is the
structure's size plus ``api.routes.state_sync.MAX_UNDEFINED_ITEMS``.
"""
from __future__ import annotations

from sqlalchemy import (
    BigInteger,
    Boolean,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    String,
    Text,
    func,
)

from .base import Base


class PlayerState(Base):
    """One row per player: the header for everything else here.

    Also the record of whether we have *ever* had a successful sync, which the
    diff engine needs — a player with no row is being seen for the first time,
    and must not be told that all 900 of their collection log items are new.
    """

    __tablename__ = "player_state"
    __table_args__ = ({"extend_existing": True},)

    player_id = Column(Integer, ForeignKey("players.player_id"), primary_key=True)
    # Raw IRONMAN varbit value rather than a decoded label, so a new account type
    # does not need a migration to be storable.
    account_type = Column(SmallInteger, nullable=True)
    combat_level = Column(SmallInteger, nullable=True)
    # Collection log progress as the game itself reports it. Kept alongside the
    # per-item rows because the game knows the true total (including items we
    # have no row for), which is what a "412/1,584" display needs.
    clog_slots = Column(Integer, nullable=True)
    clog_slots_total = Column(Integer, nullable=True)
    # Quest points as the game counts them (varp 101), plugin builds that send
    # it (ticket #574, web174a). The Data API prefers it over every derived
    # value. quest_points_at is the last sync that reported it.
    quest_points = Column(SmallInteger, nullable=True)
    quest_points_at = Column(DateTime, nullable=True)
    # Which manifest the client was using. When a sync looks wrong, the first
    # question is always "which varp list did that client read?".
    manifest_version = Column(String(32), nullable=True)
    # What triggered the sync (login, interval, clog-open, ...) — the difference
    # between a routine sync and a suspicious one is usually here.
    last_sync_source = Column(String(32), nullable=True)
    # Fingerprint of the character model we currently hold for this player.
    # Lets the renderer find the right file without listing a directory, and
    # tells the upload endpoint whether it already has this outfit.
    model_fingerprint = Column(String(32), nullable=True)
    # The outfit the player explicitly chose for their profile via the plugin's
    # "Send Player Model" button. When set (and the file still exists), the
    # profile shows this model instead of whatever was auto-uploaded last.
    pinned_model_fingerprint = Column(String(32), nullable=True)
    last_synced_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=func.now(), nullable=False)
    updated_at = Column(DateTime, default=func.now(), onupdate=func.now(), nullable=False)


class PlayerCollectionLogItem(Base):
    """Every collection log slot a player has filled, with its quantity.

    ``first_seen_at`` is when *we* first recorded the item, not when the player
    obtained it — a full scrape backfills items unlocked years ago. It must never
    be presented as an obtained date.
    """

    __tablename__ = "player_clog_items"
    __table_args__ = (
        # "Who has the most of this item" (item pages, web189a).
        Index("ix_player_clog_items_item_qty", "item_id", "quantity"),
        {"extend_existing": True},
    )

    player_id = Column(Integer, ForeignKey("players.player_id"), primary_key=True)
    item_id = Column(Integer, primary_key=True)
    quantity = Column(Integer, nullable=False, default=0)
    first_seen_at = Column(DateTime, default=func.now(), nullable=False)
    updated_at = Column(DateTime, default=func.now(), onupdate=func.now(), nullable=False)


class PlayerCombatAchievementVarps(Base):
    """Raw combat achievement completion bits, exactly as the client read them,
    and the player's point total.

    Stored raw and decoded on read, deliberately. The varp list comes from the
    manifest and grows as Jagex appends varps, so decoding at write time would
    bake whatever task registry we had that day into the stored data — and a
    later registry fix could not be applied retroactively. Raw bits stay true.

    ``points`` is the exception, and has two writers: the sync (what its bits
    are worth) and every combat achievement completion (the game's own total).
    ``db/ca_points.py`` is the only thing that writes it and owns the rule for
    which reading wins. A completion can create the row for a player who has
    never synced, so ``varps`` is NULL there — "no bits", not "none completed".
    """

    __tablename__ = "player_ca_varps"
    __table_args__ = ({"extend_existing": True},)

    player_id = Column(Integer, ForeignKey("players.player_id"), primary_key=True)
    # JSON object: {"3116": 123456, "3117": 0, ...}. Text for the same reason as
    # the rest of the codebase's JSON columns — we never query into it. NULL on
    # a row created by a completion before any sync.
    varps = Column(Text, nullable=True)
    # Denormalised so leaderboards and profile headers do not decode every row.
    tasks_completed = Column(Integer, nullable=True)
    # JSON array of the task varbits reported complete, when the client had a
    # task registry to read. Enables the per-boss breakdown the in-game
    # interface shows; the raw varps above remain the complete truth, including
    # tasks the registry has no entry for.
    completed_tasks = Column(Text, nullable=True)
    # Total combat achievement points (what the tier is derived from), and
    # which reading set it: "game" (the total sent with a completion) or
    # "sync" (the bits above, counted). Written only through db/ca_points.py.
    points = Column(Integer, nullable=True)
    points_source = Column(String(16), nullable=True)
    # When that reading was taken — what stops a late in-game total from
    # overwriting a newer one.
    points_observed_at = Column(DateTime, nullable=True)
    updated_at = Column(DateTime, default=func.now(), onupdate=func.now(), nullable=False)


class PlayerMusicVarps(Base):
    """Raw music unlock varps from state sync, plus the decoded counts
    (suggestion #252, web160a).

    Raw for the same reason as :class:`PlayerCombatAchievementVarps`: the track
    registry (manifest ``music_tracks``, from the game cache) grows with every
    update, and the bits stay true across a registry fix. The counts are
    denormalised so a profile or an event never decodes on read.
    """

    __tablename__ = "player_music_varps"
    __table_args__ = ({"extend_existing": True},)

    player_id = Column(Integer, ForeignKey("players.player_id"), primary_key=True)
    # JSON object: {"20": 123456, ...}. Never queried into.
    varps = Column(Text, nullable=False)
    tracks_unlocked = Column(Integer, nullable=True)
    tracks_total = Column(Integer, nullable=True)
    updated_at = Column(DateTime, default=func.now(), onupdate=func.now(), nullable=False)


class PlayerQuestState(Base):
    """Per-quest status: 0 not started, 1 in progress, 2 finished."""

    __tablename__ = "player_quest_states"
    __table_args__ = ({"extend_existing": True},)

    player_id = Column(Integer, ForeignKey("players.player_id"), primary_key=True)
    quest_id = Column(Integer, primary_key=True)
    state = Column(SmallInteger, nullable=False, default=0)
    updated_at = Column(DateTime, default=func.now(), onupdate=func.now(), nullable=False)


class PlayerDiaryTier(Base):
    """Completed task count for one achievement diary area and tier.

    A count rather than a boolean because partial progress is the interesting
    part; "complete" is ``completed_count >= the tier's task count``, and that
    total is reference data, not per-player state.
    """

    __tablename__ = "player_diary_tiers"
    __table_args__ = ({"extend_existing": True},)

    player_id = Column(Integer, ForeignKey("players.player_id"), primary_key=True)
    area_id = Column(Integer, primary_key=True)
    tier = Column(SmallInteger, primary_key=True)
    completed_count = Column(Integer, nullable=False, default=0)
    updated_at = Column(DateTime, default=func.now(), onupdate=func.now(), nullable=False)



class PlayerStatSnapshot(Base):
    """One observation of a player's stats from one source (web161a).

    ``player_exp`` holds only the latest XP, which cannot answer "what did
    they gain this week?". This is the history that can, and the one store
    every stats reader is meant to use (dev tracker project 40):

    - ``source`` is ``plugin`` (state sync), ``hiscores`` (our poller) or
      ``wom``;
    - a plugin row is written only when XP differs from the player's previous
      plugin row, so "the latest row at or before a time" *is* the XP at that
      time. Syncs inside one ``utils.stat_snapshots.PLUGIN_BUCKET_MINUTES``
      window share a row, which converges on the window's closing values;
    - ``pinned`` rows (event and month boundaries) are never overwritten and
      never downsampled; ``flagged`` rows failed a plausibility check and are
      never read as a baseline.

    ``skills`` is a JSON object of skill name -> XP. ``activities`` (hiscores
    metric -> score, non-zero only) and ``ranks`` (metric -> rank) are JSON
    too and absent on plugin rows. Text, like the other JSON columns here:
    never queried into. No foreign key to ``players``: the table is
    partitioned by month. ``db.player_erasure`` finds it by its ``player_id``
    column.
    """

    __tablename__ = "player_stat_snapshots"
    # taken_at index (web175a): retention reads by time alone, and the
    # primary key leads with player_id.
    __table_args__ = (
        Index("ix_player_stat_snapshots_taken_at", "taken_at"),
        {"extend_existing": True},
    )

    player_id = Column(Integer, primary_key=True, autoincrement=False)
    taken_at = Column(DateTime, primary_key=True)
    source = Column(String(10), primary_key=True)
    account_type = Column(SmallInteger, nullable=True)
    total_xp = Column(BigInteger, nullable=False, default=0)
    total_level = Column(SmallInteger, nullable=False, default=0)
    skills = Column(Text, nullable=False)
    activities = Column(Text, nullable=True)
    ranks = Column(Text, nullable=True)
    ehp = Column(Float, nullable=True)
    ehb = Column(Float, nullable=True)
    flagged = Column(Boolean, nullable=False, default=False)
    pinned = Column(Boolean, nullable=False, default=False)
