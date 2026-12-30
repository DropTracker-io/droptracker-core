from .base import Base, session, xenforo_engine, XenforoSession, Session, db_session
from .associations import user_group_association
from .user import User
from .npc import NpcList
from .loot_rush import EventLootRush, EventLootRushDrop, EventLootRushCredit
from .item import ItemList
from .item_value_override import ItemValueOverride
from .plugin_manifest import PluginManifestSection
from .pb_loadout import PersonalBestLoadout
from .component_layout import GroupComponentLayout
from .player_state import (
    PlayerState,
    PlayerCollectionLogItem,
    PlayerCombatAchievementVarps,
    PlayerMusicVarps,
    PlayerQuestState,
    PlayerDiaryTier,
    PlayerStatSnapshot,
)
from .player import Player, IgnoredPlayer
from .group_opt_out import PlayerGroupOptOut
from .stats_shadow import StatsShadowDiff
from .group import Group
from .user_configuration import UserConfiguration
from .group_patreon import GroupPatreon
from .drop import Drop
from .drop_moderation import (
    DropGroupModeration,
    COUNTING_STATUSES,
    EXCLUDING_STATUSES,
    UNDOABLE_STATUSES,
)
from .collection import CollectionLogEntry
from .combat_achievement import CombatAchievementEntry
from .personal_best import PersonalBestEntry
from .player_pet import PlayerPet
from .quest_completion import QuestCompletionEntry
from .player_death import PlayerDeath
from .player_clip import PlayerClip
from .clip_video import ClipMachineRun, ClipPost, ClipRender
from .diary_completion import DiaryCompletionEntry
from .slayer_task_completion import SlayerTaskCompletionEntry
from .pvp import PvpKill, PvpKillGroup, PvpKillItem
from .hardcore import (
    HardcoreCollectionLogEntry,
    HardcoreCombatAchievementEntry,
    HardcoreDrop,
    HardcorePersonalBestEntry,
    HardcorePlayerPet,
    HardcoreQuestCompletionEntry,
    HardcoreSubmission,
)
from .group_configuration import GroupConfiguration
from .group_notification import GroupNotification
from .group_notification_blacklist import GroupNotificationBlacklist
from .group_notification_always_list import GroupNotificationAlwaysList
from .submit_card import GroupSubmitCard
from .notified_submission import NotifiedSubmission
from .notification_queue import NotificationQueue
from .player_npc_kc import PlayerNpcKc
from .stat_derived import GroupActivity, PlayerAchievement, PlayerNameChange, PlayerRecord
from . import name_changes  # noqa: F401  (registers the rename listener)
from .player_deepest_delve import PlayerDeepestDelve
from .player_plugin_config import PlayerPluginConfig
from .tester_builds import PluginTestDownload, PlayerPluginVersion, TesterUpdateKey
from .admin_widget_token import AdminWidgetToken
from .feature_flags import FeatureFlag, FeatureFlagTarget
from .product_analytics import AnalyticsEvent
from .guildtracker import (GuildTrackerLink, GuildTrackerState, GuildTrackerNameIssue,
                           GuildTrackerNameState, VoicePointCarry, VoicePointPiece)
from .main_account import UserMainChoice, UserGroupMain
from .group_bank import (
    GroupBankEntry,
    BANK_ENTRY_KINDS,
    BANK_ENTRY_SOURCES,
    BANK_ENTRY_STATUSES,
    BANK_INFLOW_KINDS,
    BANK_OUTFLOW_KINDS,
)
from .player_notification_prefs import PlayerNotificationPrefs
from .member_message import PlayerCustomMessage, GroupMemberMessageBlock
from .embed import GroupEmbed, Field
from .site import GroupSite, GroupSitePage
from .page_layout import PageLayout, LAYOUT_SCOPES
from .group_setup import GuildBotEvent, GroupSetupAlert
from .bot_uptime import BotUptimeDay
from .group_bot_profile import GroupBotProfile
from .group_notification_footer import GroupNotificationFooter
from .guild_meta import Guild, GroupWomAssociation, GroupPersonalBestMessage, LBUpdate
from .webhooks import Webhook, BackupWebhook, WebhookPendingDeletion, NewWebhook
from .lootboard import LootboardSeason, LootboardStyle
from .analytics import (
    PlayerItemHourlyTotals,
    PlayerNpcHourlyTotals,
    NpcEhbRate,
    GroupRecentDrops,
    PlayerDailyAggregates,
    PlayerLootData,
    PlayerExperience,
    HistoricalMetrics,
    Log,
)
from datetime import datetime
from .premium_features import ( 
    PremiumFeature, 
    FeatureActivation,
    PointCredit, 
    PointDebit, 
    RecurringPointGrant)
from .tickets import Ticket, TicketMessage
from .group_points import PlayerPoints, GroupPointConfig, GroupPointMods, GroupPointTimedEvent, GroupPointBlacklist, GroupPointSeason
from .video_upload import VideoUpload
from .seasonal_drop import SeasonalDrop
from .seasonal_personal_best import SeasonalPersonalBestEntry
from .seasonal_collection_log import SeasonalCollectionLogEntry
from .seasonal_combat_achievement import SeasonalCombatAchievementEntry
from .seasonal_pet import SeasonalPlayerPet
from .seasonal_quest_completion import SeasonalQuestCompletionEntry
from .drop_split import DropSplit
from .web import GroupAdmin, GroupEventManager, GroupRole, GroupRoleMember, Announcement, AuditLog, DiscordOutbox, DocsPage, SiteRedirect, Suggestion, SuggestionMessage, PopupNotice, PopupNoticeReceipt
from .feedback import FeedbackRequest, FeedbackReceipt, FeedbackResponse
from .dev_tracker import (
    DevProject, DevTask, DevSubtask, DevNote, DevInboxItem, PROJECT_STATUSES, TASK_STATUSES,
    INBOX_SOURCES, INBOX_KINDS, INBOX_STATES, INBOX_OPEN_STATES, INBOX_RESOLUTIONS,
)
from .file_transfer import (
    FileTransfer,
    FileTransferVersion,
    TRANSFER_MAX_BYTES,
    TRANSFER_RETENTION_DAYS,
    TRANSFER_UPLOADER_ROLES,
)
from .surface_read import SurfaceRead
from .group_notice import GroupNotice
from .chat import (
    ChatThread,
    ChatParticipant,
    ChatMessage,
    ChatRead,
    CHAT_THREAD_KINDS,
    CHAT_THREAD_STATUSES,
    CHAT_PARTY_TYPES,
    CHAT_MESSAGE_KINDS,
    CHAT_BODY_MAX_CHARS,
    CHAT_MAX_ATTACHMENTS,
)
from .known_issues import KnownIssueCategory, KnownIssue, ISSUE_SEVERITIES, ISSUE_STATUSES
from .knowledgebase import KBDocument, KBChunk, KBIngestState, KB_SOURCE_TYPES
from .api_key_reveals import ApiKeyReveal
from .api_key_requests import ApiKeyRequest
from .group_verification_code import GroupVerificationCode
from .plugin_admin_session import PluginAdminSession
from .api_keys import ApiKey, ApiKeyTier, ApiSubmission
from .discord_relay import DiscordRelayIntegration, DiscordRelayGuild
from .badge import Badge, PlayerBadge
from .recap import (
    RecapSnapshot,
    RecapDelivery,
    RecapDesign,
    RECAP_SCHEMA_VERSION,
    RECAP_SCOPES,
    DELIVERY_KINDS,
    DELIVERY_DM,
    DELIVERY_CHANNEL,
    DELIVERY_SENT,
    DELIVERY_FORBIDDEN,
    DELIVERY_FAILED,
    SCOPE_GROUP,
    SCOPE_PLAYER,
)
from .clan_log import (
    ClanLogSection,
    ClanLogItem,
    ClanLogFirst,
    CLAN_LOG_SCHEMA_VERSION,
    CLAN_LOG_SOURCES,
    SCOPE_CLAN_LOG,
    PERIOD_ALL,
    SOURCE_DROP,
    SOURCE_CLOG,
    SOURCE_PET,
)
from .data_removal import DataRemovalRequest
from .subscriptions import (
    SubscriptionTier,
    GroupSubscription,
    SubscriptionPayment,
    UserSubscription,
)
from .events import (
    EventLightningAward,
    EventLightningRound,
    Event,
    EventWindow,
    EventTask,
    EventTeam,
    EventTeamMember,
    EventSignup,
    EventGuest,
    EventSignupMessage,
    EventBingoCell,
    EventBingoCompletion,
    EventCompletion,
    EventBuyin,
    EventProgress,
    EventEffort,
    EventChannel,
    EventLeaderVote,
    EventPlayerPoints,
    EventGroup,
    EventGuild,
    EventTeamDiscord,
    EventTaskLibraryItem,
    EventTemplate,
    EventMessageLayout,
    EventType,
    EventTypeTestGroup,
    EventCompetition,
    EventPointConfig,
    EventPointAward,
    EVENT_POINT_AWARD_MODES,
    EVENT_POINT_AWARD_KINDS,
    EVENT_POINT_STATUSES,
    EventRateLimit,
    EVENT_RATE_LIMIT_ALL_TYPES,
    EventBoardTile,
    EventBoardConfig,
    EventBoardPosition,
    EventCoinLedger,
    BoardgameShopItem,
    EventShopRotation,
    EventTeamInventory,
    EventTeamCooldown,
    EventBoardEffect,
    BOARDGAME_ITEM_TYPES,
    BOARDGAME_EFFECTS,
    BOARDGAME_INVENTORY_STATUSES,
    BOARDGAME_EFFECT_STATUSES,
    EVENT_KINDS,
    EVENT_TASK_DIFFICULTIES,
    EVENT_BOARD_TILE_KINDS,
    LEGACY_BOARD_TILE_KIND_ALIASES,
    BOARD_STYLES,
    BOARD_JUMP_TRIGGERS,
    BOARD_EXACT_FINISH_MODES,
    EVENT_BOARD_POSITION_STATUSES,
    EVENT_COIN_REASONS,
    EVENT_TASK_TYPES,
    EVENT_TASK_VISIBILITIES,
    EVENT_VISIBILITIES,
    EVENT_TEMPLATE_SCHEMA_VERSION,
    EVENT_FORMATION_MODES,
    EVENT_SELF_SIGNUP_MODES,
    EVENT_SOLO_BLOCKED_KINDS,
    EVENT_SOLO_BLOCKED_MODES,
    EVENT_MODES,
    EVENT_GROUP_ROLES,
    EVENT_GROUP_STATUSES,
    EVENT_COMPLETION_STATUSES,
    EVENT_BUYIN_KINDS,
    EVENT_BUYIN_STATUSES,
    EVENT_PRIZE_DISTRIBUTIONS,
    EVENT_CHANNEL_KINDS,
    EVENT_BOARD_SIZES,
    EVENT_SUBMISSION_POLICIES,
    EVENT_DISCORD_POLICIES,
    EVENT_PING_KEYS,
    EVENT_TEAM_ROLES,
    EVENT_LEADER_SELECTION_MODES,
    EVENT_TEAM_DISCORD_RETENTIONS,
    EVENT_TEAM_CHANNEL_KINDS,
    EVENT_TASK_PROGRESS_MODES,
    EVENT_MESSAGE_TOGGLE_KEYS,
    EVENT_MESSAGE_LAYOUT_TYPES,
    COMPETITION_EVENT_KINDS,
    COMPETITION_SOURCE_MODES,
)
from .event_conquest import (
    ConquestMap,
    ConquestRegion,
    ConquestTile,
    ConquestRule,
    ConquestEdge,
    ConquestHold,
    ConquestBattle,
    ConquestTroops,
    ConquestHotZone,
    ConquestTeamState,
)


def get_current_partition() -> int:
    """
        Returns the naming scheme for a partition of drops
        Based on the current month
    """
    now = datetime.now()
    return now.year * 100 + now.month

__all__ = [
    "DiscordRelayIntegration",
    "DiscordRelayGuild",
    "DataRemovalRequest",
    "ApiKeyRequest",
    "Base",
    "session",
    "Session",
    "db_session",
    "xenforo_engine",
    "XenforoSession",
    "user_group_association",
    "User",
    "NpcList",
    "ItemList",
    "ItemValueOverride",
    "PluginManifestSection",
    "PersonalBestLoadout",
    "GroupComponentLayout",
    "PlayerState",
    "PlayerCollectionLogItem",
    "PlayerCombatAchievementVarps",
    "PlayerMusicVarps",
    "PlayerQuestState",
    "PlayerDiaryTier",
    "PlayerStatSnapshot",
    "StatsShadowDiff",
    "Player",
    "IgnoredPlayer",
    "PlayerGroupOptOut",
    "Group",
    "UserConfiguration",
    "GroupPatreon",
    "Drop",
    "CollectionLogEntry",
    "CombatAchievementEntry",
    "PersonalBestEntry",
    "PlayerPet",
    "QuestCompletionEntry",
    "PlayerDeath",
    "PlayerClip",
    "DiaryCompletionEntry",
    "SlayerTaskCompletionEntry",
    "PvpKill",
    "PvpKillItem",
    "PvpKillGroup",
    "HardcoreSubmission",
    "HardcoreDrop",
    "HardcorePersonalBestEntry",
    "HardcoreCollectionLogEntry",
    "HardcoreCombatAchievementEntry",
    "HardcorePlayerPet",
    "HardcoreQuestCompletionEntry",
    "GroupConfiguration",
    "GroupNotification",
    "GroupNotificationBlacklist",
    "GroupNotificationAlwaysList",
    "GroupSubmitCard",
    "NotifiedSubmission",
    "NotificationQueue",
    "PlayerNpcKc",
    "PlayerRecord",
    "PlayerAchievement",
    "PlayerNameChange",
    "GroupActivity",
    "PlayerDeepestDelve",
    "PlayerPluginConfig",
    "PluginTestDownload",
    "TesterUpdateKey",
    "AdminWidgetToken",
    "GroupVerificationCode",
    "PluginAdminSession",
    "GroupBankEntry",
    "BANK_ENTRY_KINDS",
    "BANK_ENTRY_SOURCES",
    "BANK_ENTRY_STATUSES",
    "BANK_INFLOW_KINDS",
    "BANK_OUTFLOW_KINDS",
    "PlayerPluginVersion",
    "PlayerNotificationPrefs",
    "PlayerCustomMessage",
    "GroupMemberMessageBlock",
    "GroupEmbed",
    "GroupSite",
    "GroupSitePage",
    "PageLayout",
    "GuildBotEvent",
    "BotUptimeDay",
    "GroupNotificationFooter",
    "GroupSetupAlert",
    "LAYOUT_SCOPES",
    "Field",
    "Guild",
    "GroupWomAssociation",
    "GroupPersonalBestMessage",
    "LBUpdate",
    "Webhook",
    "BackupWebhook",
    "WebhookPendingDeletion",
    "NewWebhook",
    "PlayerItemHourlyTotals",
    "PlayerNpcHourlyTotals",
    "NpcEhbRate",
    "GroupRecentDrops",
    "PlayerDailyAggregates",
    "PlayerLootData",
    "PlayerExperience",
    "HistoricalMetrics",
    "Log",
    "PremiumFeature",
    "FeatureActivation",
    "PointCredit",
    "PointDebit",
    "RecurringPointGrant",
    "get_current_partition",
    "LootboardStyle",
    "Ticket",
    "TicketMessage",
    "PlayerPoints",
    "GroupPointConfig",
    "GroupPointMods",
    "GroupPointTimedEvent",
    "GroupPointBlacklist",
    "GroupPointSeason",
    "VideoUpload",
    "SeasonalDrop",
    "SeasonalPersonalBestEntry",
    "SeasonalCollectionLogEntry",
    "SeasonalCombatAchievementEntry",
    "SeasonalPlayerPet",
    "SeasonalQuestCompletionEntry",
    "DropSplit",
    "GroupAdmin",
    "GroupEventManager",
    "GroupRole",
    "GroupRoleMember",
    "Announcement",
    "AuditLog",
    "DiscordOutbox",
    "DocsPage",
    "SiteRedirect",
    "PopupNotice",
    "PopupNoticeReceipt",
    "FeedbackRequest",
    "FeedbackReceipt",
    "FeedbackResponse",
    "DevProject",
    "DevTask",
    "DevSubtask",
    "DevNote",
    "PROJECT_STATUSES",
    "DevInboxItem",
    "INBOX_SOURCES",
    "INBOX_KINDS",
    "INBOX_STATES",
    "INBOX_OPEN_STATES",
    "INBOX_RESOLUTIONS",
    "TASK_STATUSES",
    "FileTransfer",
    "FileTransferVersion",
    "TRANSFER_MAX_BYTES",
    "TRANSFER_RETENTION_DAYS",
    "TRANSFER_UPLOADER_ROLES",
    "ChatThread",
    "ChatParticipant",
    "ChatMessage",
    "ChatRead",
    "SurfaceRead",
    "GroupNotice",
    "CHAT_THREAD_KINDS",
    "CHAT_THREAD_STATUSES",
    "CHAT_PARTY_TYPES",
    "CHAT_MESSAGE_KINDS",
    "CHAT_BODY_MAX_CHARS",
    "CHAT_MAX_ATTACHMENTS",
    "KnownIssueCategory",
    "KnownIssue",
    "ISSUE_SEVERITIES",
    "ISSUE_STATUSES",
    "Suggestion",
    "SuggestionMessage",
    "KBDocument",
    "KBChunk",
    "KBIngestState",
    "KB_SOURCE_TYPES",
    "Badge",
    "RecapSnapshot",
    "RecapDelivery",
    "RecapDesign",
    "RECAP_SCHEMA_VERSION",
    "RECAP_SCOPES",
    "DELIVERY_KINDS",
    "DELIVERY_DM",
    "DELIVERY_CHANNEL",
    "DELIVERY_SENT",
    "DELIVERY_FORBIDDEN",
    "DELIVERY_FAILED",
    "SCOPE_GROUP",
    "SCOPE_PLAYER",
    "ClanLogSection",
    "ClanLogItem",
    "ClanLogFirst",
    "CLAN_LOG_SCHEMA_VERSION",
    "CLAN_LOG_SOURCES",
    "SCOPE_CLAN_LOG",
    "PERIOD_ALL",
    "SOURCE_DROP",
    "SOURCE_CLOG",
    "SOURCE_PET",
    "PlayerBadge",
    "SubscriptionTier",
    "GroupSubscription",
    "SubscriptionPayment",
    "UserSubscription",
    "Event",
    "EventWindow",
    "EventTask",
    "EventTeam",
    "EventTeamMember",
    "EventSignup",
    "EventGuest",
    "EventSignupMessage",
    "EventBingoCell",
    "EventBingoCompletion",
    "EventCompletion",
    "EventBuyin",
    "EventProgress",
    "EventEffort",
    "EventChannel",
    "EventLeaderVote",
    "EventPlayerPoints",
    "EventGroup",
    "EventGuild",
    "EventTeamDiscord",
    "EventTaskLibraryItem",
    "EventTemplate",
    "EventMessageLayout",
    "EventType",
    "EventTypeTestGroup",
    "EventCompetition",
    "EventLootRush",
    "EventLootRushDrop",
    "EventLootRushCredit",
    "EventPointConfig",
    "EventPointAward",
    "EVENT_POINT_AWARD_MODES",
    "EVENT_POINT_AWARD_KINDS",
    "EVENT_POINT_STATUSES",
    "EventRateLimit",
    "EVENT_RATE_LIMIT_ALL_TYPES",
    "EventBoardTile",
    "EventBoardConfig",
    "ConquestMap",
    "ConquestRegion",
    "ConquestTile",
    "ConquestRule",
    "ConquestEdge",
    "ConquestHold",
    "ConquestBattle",
    "ConquestTroops",
    "ConquestHotZone",
    "EventLightningAward",
    "EventLightningRound",
    "ConquestTeamState",
    "EventBoardPosition",
    "EventCoinLedger",
    "BoardgameShopItem",
    "EventShopRotation",
    "EventTeamInventory",
    "EventTeamCooldown",
    "EventBoardEffect",
    "BOARDGAME_ITEM_TYPES",
    "BOARDGAME_EFFECTS",
    "BOARDGAME_INVENTORY_STATUSES",
    "BOARDGAME_EFFECT_STATUSES",
    "EVENT_KINDS",
    "EVENT_TASK_DIFFICULTIES",
    "EVENT_BOARD_TILE_KINDS",
    "LEGACY_BOARD_TILE_KIND_ALIASES",
    "BOARD_STYLES",
    "BOARD_JUMP_TRIGGERS",
    "BOARD_EXACT_FINISH_MODES",
    "EVENT_BOARD_POSITION_STATUSES",
    "EVENT_COIN_REASONS",
    "EVENT_TEMPLATE_SCHEMA_VERSION",
    "EVENT_TASK_TYPES",
    "EVENT_TASK_VISIBILITIES",
    "EVENT_VISIBILITIES",
    "EVENT_FORMATION_MODES",
    "EVENT_SELF_SIGNUP_MODES",
    "EVENT_SOLO_BLOCKED_KINDS",
    "EVENT_SOLO_BLOCKED_MODES",
    "EVENT_MODES",
    "EVENT_GROUP_ROLES",
    "EVENT_GROUP_STATUSES",
    "EVENT_COMPLETION_STATUSES",
    "EVENT_BUYIN_KINDS",
    "EVENT_BUYIN_STATUSES",
    "EVENT_PRIZE_DISTRIBUTIONS",
    "EVENT_CHANNEL_KINDS",
    "EVENT_DISCORD_POLICIES",
    "EVENT_PING_KEYS",
    "EVENT_TEAM_ROLES",
    "EVENT_LEADER_SELECTION_MODES",
    "EVENT_TEAM_DISCORD_RETENTIONS",
    "EVENT_TEAM_CHANNEL_KINDS",
    "DropGroupModeration",
    "COUNTING_STATUSES",
    "EXCLUDING_STATUSES",
    "UNDOABLE_STATUSES",
    "EVENT_BOARD_SIZES",
    "EVENT_SUBMISSION_POLICIES",
    "EVENT_TASK_PROGRESS_MODES",
    "EVENT_MESSAGE_TOGGLE_KEYS",
    "EVENT_MESSAGE_LAYOUT_TYPES",
    "COMPETITION_EVENT_KINDS",
    "COMPETITION_SOURCE_MODES",
]

# Every new items / npc_list row writes an audit_log entry saying where it came
# from (process, caller, submission). See utils/catalog_audit.py.
from utils.catalog_audit import register as _register_catalog_audit

_register_catalog_audit(ItemList, NpcList, AuditLog.__table__)
