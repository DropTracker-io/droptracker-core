"""
Player Database Model

This module defines the Player model which represents OSRS player accounts in the DropTracker system.
Players are associated with Discord users and can be members of multiple groups. Each player
tracks their drops, personal bests, combat achievements, and other game-related data.

Classes:
    Player: Main player model representing OSRS accounts
    IgnoredPlayer: Model for players ignored in specific group leaderboards

Author: joelhalen
"""

from typing import List
from sqlalchemy import Column, Computed, Integer, String, Boolean, DateTime, Float, ForeignKey
from sqlalchemy import func
from sqlalchemy.orm import deferred, relationship

from .associations import user_group_association
from .base import session

from .base import Base


class Player(Base):
    """
    Represents an OSRS player account in the DropTracker system.
    
    Players are the core entity for tracking OSRS game data including drops,
    personal bests, combat achievements, and collection log entries. Each player
    is associated with a Discord user and can be a member of multiple groups.
    
    Attributes:
        player_id (int): Primary key, auto-incrementing player identifier
        wom_id (int): Unique Wise Old Man player ID for integration
        account_hash (str): Unique hash identifier for the OSRS account (up to 100 chars)
        player_name (str): OSRS username (up to 20 characters)
        user_id (int): Foreign key to the associated User
        log_slots (int): Number of collection log slots unlocked
        total_level (int): Total skill level of the player
        ehb (float): Efficient hours bossed per WOM (None = never fetched)
        date_added (datetime): Timestamp when player was first added
        date_updated (datetime): Timestamp of last update
        hidden (bool): Whether player is hidden from public displays (default: False)
        account_type (str): OSRS game mode wire string (e.g. 'ironman'), or None if never reported

    Relationships:
        user: Associated User object (Discord user)
        drops: List of Drop objects for this player
        pbs: List of PersonalBestEntry objects for this player
        cas: List of CombatAchievementEntry objects for this player
        clogs: List of CollectionLogEntry objects for this player
        pets: List of PlayerPet objects for this player
        quests: List of QuestCompletionEntry objects for this player
        deaths: List of PlayerDeath objects for this player
        diaries: List of DiaryCompletionEntry objects for this player
        slayer_tasks: List of SlayerTaskCompletionEntry objects for this player
        groups: List of Group objects this player is a member of
        notifications: List of NotificationQueue objects for this player
        notified_submissions: List of NotifiedSubmission objects for this player
    """
    __tablename__ = 'players'
    __table_args__ = {
        'extend_existing': True,
    }

    player_id = Column(Integer, primary_key=True, autoincrement=True, index=True)
    wom_id = Column(Integer, unique=True)
    account_hash = Column(String(100), nullable=True, unique=True)
    player_name = Column(String(20), index=True)
    user_id = Column(Integer, ForeignKey('users.user_id'))
    log_slots = Column(Integer)
    total_level = Column(Integer)
    # WOM "efficient hours bossed" — refreshed wherever WOM identity data is
    # already fetched (submission intake, create_player). NULL = never seen.
    ehb = Column(Float, nullable=True)
    date_added = Column(DateTime, default=func.now())
    date_updated = Column(DateTime, onupdate=func.now(), default=func.now())
    hidden = Column(Boolean, default=False)
    # OSRS game mode (varbit 1777) reported with submissions; last-write-wins.
    # NULL until the player's plugin first reports it (Task 23).
    account_type = Column(String(32), nullable=True)
    # Which game this character plays (web151a): 'main', or 'hardcore' for a
    # Hardcore Worlds character (db/models/hardcore.py). A hardcore row is
    # never in a group's user_group_association, never in the global group and
    # never looked up on Wise Old Man; public listings show 'main' only.
    world = Column(String(16), nullable=False, default="main", server_default="main", index=True)

    # Display-equivalence key for name resolution, computed by MariaDB from
    # player_name -- never written directly. It mirrors
    # utils.format.normalize_player_display_equivalence exactly: '-' and '_'
    # fold to a space, runs of whitespace collapse to one, then trim and
    # lowercase.
    #
    # It exists to be indexed. The resolver's last-resort branch used to apply
    # those same functions to the *column*, which is non-sargable, so every
    # unresolvable name (any unregistered participant in a raid roster, once
    # per group) scanned all 22k rows at ~15ms. Against the index that lookup
    # is a ~0.3ms seek. See db.ops.resolve_player_for_display.
    #
    # VIRTUAL, not PERSISTENT: it is only ever read through the index, so
    # materialising it per row would cost storage and write amplification for
    # nothing.
    # deferred(): nothing ever reads this as an attribute -- it exists purely to
    # be matched in a WHERE clause, which does not need the value loaded. Left
    # in the default SELECT it would make MariaDB evaluate the regex once per
    # returned row: no measurable cost on the single-row lookups that dominate,
    # but +48% (236ms -> 349ms) on a full 22k-row read, which is a real tax on
    # group-roster queries in exchange for a value nobody looks at.
    player_name_norm = deferred(
        Column(
            String(20, collation="utf8mb4_general_ci"),
            Computed(
                "LOWER(TRIM(REGEXP_REPLACE("
                "REPLACE(REPLACE(player_name, '_', ' '), '-', ' '),"
                " '[[:space:]]+', ' ')))",
                persisted=False,
            ),
            index=True,
        )
    )
    
    # Relationships
    user = relationship("User", back_populates="players")
    drops = relationship("Drop", back_populates="player")
    pbs = relationship("PersonalBestEntry", back_populates="player")
    cas = relationship("CombatAchievementEntry", back_populates="player")
    clogs = relationship("CollectionLogEntry", back_populates="player")
    pets = relationship("PlayerPet", back_populates="player")
    quests = relationship("QuestCompletionEntry", back_populates="player")
    deaths = relationship("PlayerDeath", back_populates="player")
    diaries = relationship("DiaryCompletionEntry", back_populates="player")
    slayer_tasks = relationship("SlayerTaskCompletionEntry", back_populates="player")
    player_points = relationship("PlayerPoints", back_populates="player")
    groups = relationship("Group", secondary=user_group_association, back_populates="players")
    notifications = relationship("NotificationQueue", back_populates="player")
    # Backref for NotifiedSubmission.player
    notified_submissions = relationship("NotifiedSubmission", back_populates="player")

    def add_group(self, group):
        """
        Add this player to a group.
        
        Checks if the player is already associated with the group before adding
        to prevent duplicate associations. Also adds the group to the associated
        user if one exists.
        
        Args:
            group (Group): The Group object to associate with this player

        Returns:
            bool: True when a membership row was created, False when the player
            was already a member. Callers that announce a join MUST gate on
            this — the WOM sync used to decide "is this a new member?" from a
            roster read that could come back empty, and every already-present
            member got a "Member Added" embed with no write behind it.

        Note:
            This method commits the session automatically if a new association is created.
            The session used is the one THIS INSTANCE is attached to — reading and
            committing on the module-global scoped session while ``self`` belonged
            to another session meant the check ran against a different transaction
            than the append, and the commit landed on a session the caller did not
            own.
        """
        from sqlalchemy.orm import object_session

        sess = object_session(self) or session
        # The player opted out of this group (ticket #571): no sync or claim
        # may put them back, and their user isn't added through them either.
        # This is the one gate every membership write passes; see
        # db/group_opt_outs.py.
        if self._opted_out_of(sess, group.group_id):
            return False
        # Check if the association already exists by querying the user_group_association table
        existing_association = sess.query(user_group_association).filter_by(
            player_id=self.player_id, group_id=group.group_id).first()
        if self.user:
            tuser = self.user
            tuser.add_group(group)
        if not existing_association:
            # Only add the group if no association exists
            self.groups.append(group)
            sess.commit()
            self._refresh_nickname(sess, group.group_id)
            return True
        return False

    def _refresh_nickname(self, sess, group_id) -> None:
        """The member's accounts in this clan changed: a clan whose nicknames
        show main and alts follows (services/auto_nickname). Best effort."""
        if self.user_id is None or group_id == 2:  # 2: the global group
            return
        try:
            from services.auto_nickname import request_refresh

            request_refresh(sess, self.user_id)
        except Exception:  # noqa: BLE001
            pass

    def _opted_out_of(self, sess, group_id) -> bool:
        """Whether this player opted out of ``group_id`` (db/group_opt_outs).

        Fails open: a failed lookup must not stop every clan's roster sync,
        so it logs and answers False.
        """
        if self.player_id is None or group_id is None:
            return False
        try:
            from db.group_opt_outs import is_opted_out

            return is_opted_out(sess, self.player_id, group_id)
        except Exception as exc:  # noqa: BLE001
            print(f"[player] opt-out lookup failed for player {self.player_id} "
                  f"group {group_id}: {exc}")
            return False

    def remove_group(self, group):
        """
        Remove this player from a group.
        
        Checks if the player is associated with the group before removing
        to prevent errors.
        
        Args:
            group (Group): The Group object to disassociate from this player

        Returns:
            bool: True when a membership row was deleted, False when the player
            was not a member (see ``add_group`` — callers gate announcements on
            this so a leave embed always has a write behind it).

        Note:
            This method commits the session automatically if an association is removed.

            ``add_group`` also writes the owning user's own row (``user_id`` set,
            ``player_id`` NULL), so leaving has to take that one too, or the
            user stays "in" the clan forever: the site's My groups and Nitro
            boost credit both read it (ticket #557). See
            ``_drop_user_membership``.
        """
        from sqlalchemy.orm import object_session

        sess = object_session(self) or session
        # Check if the association already exists by querying the user_group_association table
        existing_association = sess.query(user_group_association).filter_by(
            player_id=self.player_id, group_id=group.group_id).first()
        if existing_association:
            self.groups.remove(group)
            self._drop_user_membership(sess, group.group_id)
            sess.commit()
            self._refresh_nickname(sess, group.group_id)
            return True
        return False

    def _drop_user_membership(self, sess, group_id: int) -> bool:
        """Delete this player's user's own membership row for ``group_id``,
        unless the user still belongs there some other way.

        Kept when another of the user's players is still in the group (the
        user is still a member through it), or when the user holds a
        ``GroupAdmin`` grant there (group creation writes the creator's row
        with no player behind it, and an owner whose main left the clan is
        still that clan's owner). Does not commit; the caller does.

        Returns True when a row was deleted.
        """
        if self.user_id is None:
            return False
        from sqlalchemy import delete
        from .web import GroupAdmin

        other_player_in_group = (
            sess.query(user_group_association.c.id)
            .join(Player, Player.player_id == user_group_association.c.player_id)
            .filter(
                Player.user_id == self.user_id,
                Player.player_id != self.player_id,
                user_group_association.c.group_id == group_id,
            )
            .first()
        )
        if other_player_in_group is not None:
            return False
        admin_grant = (
            sess.query(GroupAdmin.group_id)
            .filter(GroupAdmin.user_id == self.user_id, GroupAdmin.group_id == group_id)
            .first()
        )
        if admin_grant is not None:
            return False

        result = sess.execute(
            delete(user_group_association).where(
                user_group_association.c.user_id == self.user_id,
                user_group_association.c.group_id == group_id,
                user_group_association.c.player_id.is_(None),
            )
        )
        if self.user is not None:
            # The relationship collection was loaded before the delete; let it
            # reload instead of handing back the group we just left.
            sess.expire(self.user, ["groups"])
        return bool(result.rowcount)

    def get_groups(self, session_to_use: None) -> List:
        """
        Get all groups this player is a member of.
        
        Args:
            session_to_use (Session, optional): Specific database session to use for the query
            
        Returns:
            List[Group]: List of Group objects this player is associated with
        """
        if session_to_use is not None:
            used_session = session_to_use
        else:
            used_session = session
        subquery = used_session.query(user_group_association.c.group_id).filter(user_group_association.c.player_id == self.player_id).all()
        from .group import Group
        groups = used_session.query(Group).filter(Group.group_id.in_(subquery)).all()
        return groups

    def get_current_total(self, npc_id: int = None, period: str = None):
        """
        Get the current total loot value for this player.
        
        Retrieves the player's total loot value from Redis cache for a specific
        time period and optionally for a specific NPC.
        
        Args:
            npc_id (int, optional): Specific NPC ID to get total for. If None, gets overall total.
            period (str, optional): Time period in format YYYYMM. If None, uses current month.
            
        Returns:
            int: Total loot value in GP for the specified criteria, or 0 if error occurs
            
        Note:
            This method uses Redis caching for performance. The partition format is
            year*100 + month (e.g., 202501 for January 2025).
        """
        from utils.redis import RedisClient
        redis_client = RedisClient()
        try:
            if not period:
                from datetime import datetime
                partition = datetime.now().year * 100 + datetime.now().month
            else:
                partition = period
            key = f"leaderboard:{partition}"
            if npc_id:
                key += f":{npc_id}"
            currentTotalBytes = redis_client.client.zscore(key, self.player_id)
            if currentTotalBytes is not None: 
                try:
                    if isinstance(currentTotalBytes, float) or isinstance(currentTotalBytes, int):
                        return int(currentTotalBytes)
                    else:
                        return int(float(currentTotalBytes.decode('utf-8')))
                except (ValueError, AttributeError):
                    return 0
            return 0
        except Exception as e:
            print(f"Error getting current total for player {self.player_id}: {e}")
            return 0

    def get_score_at_npc(self, npc_id: int, group_id: int = None, partition: int = None):
        """
        Get this player's score and rank for a specific NPC.
        
        Retrieves the player's loot value and leaderboard rank for a specific NPC,
        optionally within a specific group and time period.
        
        Args:
            npc_id (int): The NPC ID to get score for
            group_id (int, optional): Specific group to get rank within. If None, gets global rank.
            partition (int, optional): Time period in format YYYYMM. If None, uses current month.
            
        Returns:
            tuple: (rank, score) where rank is the leaderboard position (0-based) and 
                   score is the total loot value in GP. Both can be None if no data exists.
                   
        Note:
            This method uses Redis sorted sets for efficient ranking. The rank is 0-based,
            so rank 0 is the top player.
        """
        from datetime import datetime
        if partition is None:
            partition = datetime.now().year * 100 + datetime.now().month
        from utils.redis import RedisClient
        redis_client = RedisClient()
        base_key = 'leaderboard:'
        if (group_id != None):
            base_key += f'group:{group_id}:'
        base_key += f'npc:{npc_id}:'
        base_key += f'{partition}'
        if (base_key.endswith(':')):
            base_key = base_key[:-1]
        player_score = redis_client.client.zscore(base_key, self.player_id)
        player_rank = redis_client.client.zrank(base_key, self.player_id)
        return player_rank, player_score

    def __init__(self, wom_id=None, player_name=None, account_hash=None, user_id=None, user=None, log_slots=0, total_level=0, group=None, hidden=False, ehb=None, world=None):
        """
        Initialize a new Player instance.

        Args:
            wom_id (int, optional): Wise Old Man player ID. None for a
                Hardcore Worlds character, which WOM does not track.
            player_name (str): OSRS username
            account_hash (str): Unique hash identifier for the OSRS account
            user_id (int, optional): ID of the associated Discord user
            user (User, optional): Associated User object
            log_slots (int, optional): Number of collection log slots. Defaults to 0.
            total_level (int, optional): Total skill level. Defaults to 0.
            group (Group, optional): Initial group to associate with. Defaults to None.
            hidden (bool, optional): Whether player should be hidden. Defaults to False.
            ehb (float, optional): WOM efficient hours bossed. Defaults to None (unknown).
            world (str, optional): 'main' (the column default) or 'hardcore'.
        """
        self.wom_id = wom_id
        self.player_name = player_name
        self.account_hash = account_hash
        self.user_id = user_id
        self.user = user
        self.log_slots = log_slots
        self.total_level = total_level
        self.ehb = ehb
        self.hidden = hidden
        self.group = group
        if world is not None:
            self.world = world


class IgnoredPlayer(Base):
    """
    Represents players that are ignored when generating lootboards for specific groups.
    
    This model allows groups to exclude certain players from their leaderboards
    without removing them from the group entirely. Useful for handling inactive
    players or special cases.
    
    Attributes:
        id (int): Primary key, auto-incrementing identifier
        player_id (int): Foreign key to the Player to be ignored
        group_id (int): Foreign key to the Group where the player should be ignored
        created_at (datetime): Timestamp when the ignore rule was created
        updated_at (datetime): Timestamp of last update
    """
    __tablename__ = 'ignored_players'
    id = Column(Integer, primary_key=True, autoincrement=True)
    player_id = Column(Integer, ForeignKey('players.player_id'), nullable=False)
    group_id = Column(Integer, ForeignKey('groups.group_id'), nullable=False)
    created_at = Column(DateTime, default=func.now())
    updated_at = Column(DateTime, onupdate=func.now(), default=func.now())