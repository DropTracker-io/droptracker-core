"""Shared utilities and state for submissions processors.

This module centralizes common imports, shared caches, data classes,
and helper functions used by the various submission processors.

All functions/classes are exported with stable names to preserve
backward compatibility with the original `data.submissions` module.
"""

import asyncio
import contextlib
import contextvars
import hashlib
import json
import os
import time
from datetime import datetime, timedelta, timezone

from dotenv import load_dotenv

from api.core import logger
from db import (
    models,
    CombatAchievementEntry,
    Drop,
    FeatureActivation,
    NotifiedSubmission,
    QuestCompletionEntry,
    PlayerDeath,
    DiaryCompletionEntry,
    SlayerTaskCompletionEntry,
    PlayerPet,
    session,
    NpcList,
    IgnoredPlayer,
    Player,
    ItemList,
    PersonalBestEntry,
    CollectionLogEntry,
    User,
    Group,
    GroupConfiguration,
    UserConfiguration,
    NotificationQueue,
    SeasonalDrop,
    SeasonalPersonalBestEntry,
    SeasonalCollectionLogEntry,
    SeasonalCombatAchievementEntry,
    SeasonalPlayerPet,
    SeasonalQuestCompletionEntry,
    HardcoreCollectionLogEntry,
    HardcoreCombatAchievementEntry,
    HardcoreDrop,
    HardcorePersonalBestEntry,
    HardcorePlayerPet,
    HardcoreQuestCompletionEntry,
)
from sqlalchemy.exc import IntegrityError
from db.ops import DatabaseOperations, associate_player_ids, get_point_divisor
from sqlalchemy import func, text
from sqlalchemy.engine import Row

from services import redis_updates
from services.points import award_points_to_player

from utils.account_hash import is_unusable_account_hash
from utils.account_types import VALID_ACCOUNT_TYPES
from utils.ge_value import get_true_item_value
import osrs_api
from utils.wiseoldman import (
    wom_id_status,
    check_user_by_id,
    check_user_by_username,
    check_group_by_id,
    fetch_group_members,
    get_collections_logged,
    get_player_boss_kills,
    get_player_metric,
)
from utils.redis import RedisClient
from utils.download import download_player_image, download_image
from utils.format import (
    convert_to_ms,
    format_number,
    get_command_id,
    get_extension_from_content_type,
    get_true_boss_name,
    replace_placeholders,
    convert_from_ms,
    better_spelling,
    normalize_player_display_equivalence,
)
import interactions
from utils.logger import LoggerClient
from db.app_logger import AppLogger


load_dotenv()
debug_level = "false"
debug = debug_level != "false"


def debug_print(message, **kwargs):
    if debug:
        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        print(f"[{timestamp}] DEBUG: {message}", **kwargs)


SEASONAL_WORLD_TYPE = "seasonal"
# Hardcore Worlds (db/models/hardcore.py). Like seasonal, a "side world": its
# own mirror tables, its own settings prefix, its own Redis namespace.
HARDCORE_WORLD_TYPE = "hardcore"
SIDE_WORLD_TYPES = (SEASONAL_WORLD_TYPE, HARDCORE_WORLD_TYPE)


def is_side_world(world_type) -> bool:
    """True for the worlds with mirror tables of their own (seasonal, hardcore)."""
    return world_type in SIDE_WORLD_TYPES


def apply_account_type(player, raw_value, world_type: str = "main"):
    """Persist the submitted ``account_type`` on the player row (last-write-wins).

    Invalid, absent, or non-main-world values are silently ignored — this must
    never affect submission processing. Seasonal (League) worlds are separate
    game accounts whose mode says nothing about the main account, so they never
    write here. The caller's session commit persists the change.
    """
    try:
        if player is None or raw_value is None or world_type != "main":
            return
        value = str(raw_value).strip().lower()
        if value in VALID_ACCOUNT_TYPES and player.account_type != value:
            player.account_type = value
    except Exception:
        pass


def envelope_from_plugin(submission_data: dict) -> bool:
    """Whether an event-engine envelope should read as plugin traffic
    (``used_api`` on the envelope — NOT the DB rows' transport flag).

    Plugin submissions reach us two ways: the direct plugin API and the
    Discord webhook reader (the plugin posts those embeds too). Both count
    as plugin for event submission policies; only manual website/command
    submissions (``intake_source == "manual"``) are non-plugin.
    """
    return submission_data.get("intake_source") != "manual"


#: Payload keys the intake sets for a pre-approved submission-API key
#: (suggestion #198). Client payloads can never carry them:
#: utils.replay_stamp.strip_client_stamp_fields drops every ``_api_trusted*``
#: key on both plugin intake paths.
API_TRUSTED_GROUPS_KEY = "_api_trusted_group_ids"
API_TRUSTED_EVENTS_KEY = "_api_trusted_event_ids"


def _int_list(raw) -> list:
    if not isinstance(raw, (list, tuple, set)):
        return []
    out = []
    for value in raw:
        if isinstance(value, bool):
            continue
        try:
            out.append(int(value))
        except (TypeError, ValueError):
            continue
    return out


def trusted_group_ids(submission_data: dict) -> set:
    """Groups that already reviewed this MANUAL submission themselves — a
    pre-approved submission-API key's group. Their manual-submission policy
    treats it as coming from an authorized member. Empty for everything
    else, including all plugin traffic (which no policy holds anyway)."""
    if submission_data.get("intake_source") != "manual":
        return set()
    return set(_int_list(submission_data.get(API_TRUSTED_GROUPS_KEY)))


def trusted_event_ids(submission_data: dict) -> list:
    """Events on which this MANUAL submission counts as plugin traffic: the
    live or upcoming events hosted by, or including, the pre-approving
    group. Resolved once at intake; the events engine only checks membership
    (services.event_engine.envelope_from_plugin_for)."""
    if submission_data.get("intake_source") != "manual":
        return []
    return _int_list(submission_data.get(API_TRUSTED_EVENTS_KEY))


# How far behind "now" an accepted-at stamp may be and still be believed.
# A submission that sat in the queue longer than this is more likely to be a
# replayed or hand-requeued entry than a live one, and dating a row hours into
# the past would silently rewrite a closed month's totals.
_RECEIVED_AT_MAX_LAG = timedelta(hours=6)

from utils.replay_stamp import TRUSTED_RECEIVED_AT_MAX_LAG as _TRUSTED_RECEIVED_AT_MAX_LAG  # noqa: E402


def received_at(submission_data: dict, *,
                max_lag: timedelta | None = _RECEIVED_AT_MAX_LAG) -> datetime:
    """When the server ACCEPTED this submission, for stamping the row.

    Falls back to now() when the stamp is missing, unparseable, in the future,
    or implausibly old. The distinction matters at a month or day boundary:
    stamping at processing time means a queue backlog books kills earned before
    midnight into the next month's leaderboards, rollups and recaps — which is
    exactly what happened on 2026-08-01 when the queue ran ~107 minutes behind.

    Deliberately the SERVER's accept time (``enqueued_at``, set in
    api/routes/webhook.py), not the client's ``timestamp``: a player's clock is
    neither accurate nor trustworthy, and a spoofed one could rewrite history.

    ``max_lag=None`` believes a stamp of any age. That is for *ordering*
    readings rather than dating rows: a replayed day-old submission must sort
    as a day old (db/ca_points.py), not as though the game were read just now.

    A stamp our own replay code vouched for (``_received_at_trusted``: the R2
    drain's signed capture time, or the webhook reader's catch-up reading
    Discord's message time) is believed for up to a week instead of 6 hours,
    so outage recoveries date rows when they actually reached us. Clients can
    never set that flag; see utils.replay_stamp.
    """
    raw = (submission_data or {}).get("_received_at")
    if not raw:
        return datetime.now()
    try:
        stamped = datetime.fromisoformat(str(raw))
    except (TypeError, ValueError):
        return datetime.now()
    if stamped.tzinfo is not None:
        stamped = stamped.astimezone(timezone.utc).replace(tzinfo=None)
    if max_lag is not None and (submission_data or {}).get("_received_at_trusted") is True:
        max_lag = max(max_lag, _TRUSTED_RECEIVED_AT_MAX_LAG)
    now = datetime.now()
    if stamped > now or (max_lag is not None and (now - stamped) > max_lag):
        return now
    return stamped


def event_ts(submission_data: dict) -> int:
    """Epoch seconds for an events-engine envelope's ``ts``: when we received
    the submission, by the same rules as :func:`received_at`.

    The matcher judges event windows, ``joined_at`` and recurring schedules by
    this stamp (t274). Stamping at processing time let an outage replay credit
    an event that started after the drop was earned, and let a queue backlog
    push drops earned before an event's end past it. Never raises: an envelope
    must never cost the submission.
    """
    try:
        return int(received_at(submission_data).timestamp())
    except Exception:
        return int(time.time())


def get_config_prefix(world_type: str) -> str:
    """Return the GroupConfiguration key prefix for the given world type.

    Side-world submissions use config keys prefixed with "seasonal_" or
    "hardcore_" so groups can define separate limits and enabled flags for
    each mode. A group that shares its main settings with Hardcore Worlds
    still gets asked for "hardcore_" keys; utils.group_config answers them
    from the main ones.
    """
    return f"{world_type}_" if is_side_world(world_type) else ""


_WORLD_MODELS = {
    SEASONAL_WORLD_TYPE: {
        "drop": SeasonalDrop,
        "personal_best": SeasonalPersonalBestEntry,
        "collection_log": SeasonalCollectionLogEntry,
        "combat_achievement": SeasonalCombatAchievementEntry,
        "pet": SeasonalPlayerPet,
        "quest": SeasonalQuestCompletionEntry,
    },
    HARDCORE_WORLD_TYPE: {
        "drop": HardcoreDrop,
        "personal_best": HardcorePersonalBestEntry,
        "collection_log": HardcoreCollectionLogEntry,
        "combat_achievement": HardcoreCombatAchievementEntry,
        "pet": HardcorePlayerPet,
        "quest": HardcoreQuestCompletionEntry,
    },
}


def get_world_model(world_type: str, submission_type: str, main_model=None):
    """The ORM model a submission of this type is stored in for this world:
    the side world's mirror, or ``main_model`` for the main game."""
    return _WORLD_MODELS.get(world_type, {}).get(submission_type, main_model)


def get_seasonal_model(submission_type: str):
    """Return the seasonal ORM model class for the given submission type string."""
    return get_world_model(SEASONAL_WORLD_TYPE, submission_type)


global_footer = os.getenv("DISCORD_MESSAGE_FOOTER")
redis_client = RedisClient()
db = DatabaseOperations()

last_channels_sent = []

app_logger = AppLogger()

# Cache WOM identity lookups to avoid repeated external API waits during bursts.
_wom_user_cache = {}
_WOM_USER_CACHE_TTL_SECONDS = 300

# Caches with size limits to prevent unbounded growth
MAX_CACHE_SIZE = 10000
npc_list = {}
# Submitted name -> the npc_list row's name, for the names that reached their
# row by id and are spelt differently there (ensure_npc_id_for_player).
_npc_catalog_names = {}
player_list = {}

def _trim_cache(cache: dict, max_size: int = MAX_CACHE_SIZE) -> None:
    """Trim a cache dict to max_size by removing oldest entries (FIFO approximation)."""
    if len(cache) > max_size:
        # Remove roughly 20% of entries when we exceed the limit
        keys_to_remove = list(cache.keys())[: len(cache) - int(max_size * 0.8)]
        for key in keys_to_remove:
            cache.pop(key, None)

def cache_player(player_name: str, player_id: int) -> None:
    """Cache a player name to ID mapping with size limit."""
    _trim_cache(player_list)
    player_list[player_name] = player_id

def cache_npc(npc_name: str, npc_id: int) -> None:
    """Cache an NPC name to ID mapping with size limit."""
    _trim_cache(npc_list)
    npc_list[npc_name] = npc_id


async def get_wom_user_cached(player_name: str):
    now = time.time()
    cached = _wom_user_cache.get(player_name)
    if cached:
        value, ts = cached
        if now - ts < _WOM_USER_CACHE_TTL_SECONDS:
            return value
    try:
        value = await check_user_by_username(player_name)
    except Exception:
        value = (None, None, None, -1)
    _wom_user_cache[player_name] = (value, now)
    if len(_wom_user_cache) > 10000:
        # Trim oldest ~20% to bound memory.
        for key in list(_wom_user_cache.keys())[:2000]:
            _wom_user_cache.pop(key, None)
    return value


def _to_int_or_none(value):
    try:
        if value in (None, "", 0):
            return None
        return int(value)
    except (TypeError, ValueError):
        return None


def _extract_total_level_from_wom_player(wom_player) -> int:
    if isinstance(wom_player, dict):
        return int(wom_player.get("total_level") or 0)
    try:
        overall = wom_player.latest_snapshot.data.skills.get("overall")
        return int(overall.level)
    except Exception:
        return 0


def _extract_ehb_from_wom_player(wom_player):
    """WOM efficient-hours-bossed from the identity shim (or a raw WOM player
    detail object); None when unknown — pre-upgrade cache entries lack the key,
    and None must never overwrite a stored value."""
    raw = (wom_player.get("ehb") if isinstance(wom_player, dict)
           else getattr(wom_player, "ehb", None))
    try:
        return round(float(raw), 2) if raw is not None else None
    except (TypeError, ValueError):
        return None


def _apply_authoritative_wom_identity(
    db_session,
    player: Player | None,
    expected_wom_id: int | None,
    *,
    canonical_name: str | None = None,
    canonical_is_wom: bool = False,
    total_level: int | None = None,
    log_slots: int | None = None,
    account_hash: str | None = None,
    ehb: float | None = None,
):
    """
    Ensure the local player row reflects WOM's authoritative identity.

    Returns:
        tuple[player|None, bool]: (possibly replaced canonical player, changed_flag)
    """
    if player is None or expected_wom_id is None:
        return player, False

    changed = False
    current_wom_id = _to_int_or_none(getattr(player, "wom_id", None))
    if current_wom_id != expected_wom_id:
        canonical = (
            db_session.query(Player)
            .filter(Player.wom_id == expected_wom_id)
            .first()
        )
        if canonical and canonical.player_id != player.player_id:
            player = canonical
        else:
            player.wom_id = expected_wom_id
            changed = True

    # canonical_name is only WOM's displayName when WOM actually answered;
    # both callers fall back to the submitted RSN, which is trusted for case
    # but not separators (see better_spelling).
    restored = better_spelling(
        player.player_name, canonical_name, authoritative=canonical_is_wom)
    if restored is not None:
        player.player_name = restored
        changed = True

    if total_level is not None and int(total_level) > 0 and int(player.total_level or 0) != int(total_level):
        player.total_level = int(total_level)
        changed = True

    if log_slots is not None and int(log_slots) >= 0 and player.log_slots != int(log_slots):
        player.log_slots = int(log_slots)
        changed = True

    if ehb is not None and float(ehb) >= 0 and (player.ehb is None or float(player.ehb) != float(ehb)):
        player.ehb = float(ehb)
        changed = True

    if account_hash:
        account_hash = str(account_hash)
        if not player.account_hash:
            existing_hash_owner = (
                db_session.query(Player)
                .filter(Player.account_hash == account_hash)
                .first()
            )
            if (
                existing_hash_owner
                and existing_hash_owner.player_id != player.player_id
                and _to_int_or_none(existing_hash_owner.wom_id) != expected_wom_id
            ):
                existing_hash_owner.account_hash = None
                changed = True
            player.account_hash = account_hash
            changed = True

    return player, changed


class SubmissionResponse:
    """Response object for API submission endpoints.

    Attributes:
        success (bool): Whether the submission was processed successfully.
        message (str): Descriptive message about the submission result.
        notice (str | None): Optional additional notice or warning.
    """

    def __init__(self, success, message, notice=None):
        self.success = success
        self.message = message
        self.notice = notice


class RawDropData:
    """Container class for raw drop submission data."""

    def __init__(self) -> None:
        pass


async def _hash_row_keeps_its_wom_record(player_by_hash, resolved_wom_id) -> bool:
    """True when a plugin-authed row must keep its own WOM id rather than take the
    id WOM returned for the name it just submitted.

    A WOM record follows its account across renames: WOM approves a name change by
    renaming the account's existing record, and archives whatever record held the
    new name before. So when the account hash already maps to a row with a live
    WOM id, and the submitted name resolves to a *different* id, that other id is
    the name's previous holder (or a placeholder WOM minted for the name) -- never
    this account. The window is the gap between the rename in game and WOM
    approving it, and two accounts swapping names fall into it from both sides.

    Taking the other id there is what split ticket 550 (2026-11-25): a main and
    its alt swapped names, each row re-pinned itself to the other's record, the
    main's borrowed record was then archived (404), and the hourly clan sync --
    which matches members by ``players.wom_id`` -- evicted the main from its clan
    while the alt's row held the main's live id. A later submission could also
    land on the other account's row and fail auth on the hash mismatch.

    The row only gives its id up when WOM positively confirms the id is gone
    (``wom_id_status`` == "gone"); an uncertain answer keeps it, because an
    identity must not move on data we could not verify.
    """
    if player_by_hash is None or resolved_wom_id is None:
        return False
    if _is_temp_account_hash(getattr(player_by_hash, "account_hash", None)):
        return False
    held = _to_int_or_none(getattr(player_by_hash, "wom_id", None))
    if held is None or held == int(resolved_wom_id):
        return False
    try:
        status = await wom_id_status(held)
    except Exception:
        status = "unknown"
    return status != "gone"


def _is_temp_account_hash(hash_value) -> bool:
    """True when hash_value is a temporary placeholder assigned during WOM group import."""
    return hash_value is not None and str(hash_value).startswith("wom_temp_")


def check_auth(
    player_name,
    account_hash,
    auth_key,
    external_session=None,
    resolved_player=None,
    resolved_by_name=False,
    expected_wom_id=None,
):
    """Authenticate a player against stored account hash.

    Returns:
        tuple[bool, bool]: (user_exists, authed)
    """

    use_external_session = external_session is not None
    if use_external_session:
        db_session = external_session
    else:
        db_session = session
    try:
        player = resolved_player
        if player is None:
            player = db_session.query(Player).filter(Player.player_name.ilike(player_name)).first()

        if not player:
            return False, False

        if player.account_hash:
            if str(account_hash) == str(player.account_hash):
                return True, True
            # A temporary WOM-import hash can be replaced by the player's real hash
            # the first time they authenticate via the RuneLite plugin.
            if _is_temp_account_hash(player.account_hash):
                conflicting = (
                    db_session.query(Player)
                    .filter(Player.account_hash == str(account_hash))
                    .first()
                    if account_hash
                    else None
                )
                if conflicting and conflicting.player_id != player.player_id:
                    return True, False
                player.account_hash = str(account_hash)
                try:
                    db_session.commit()
                    app_logger.log(
                        log_type="access",
                        data=f"Replaced temporary account hash for {player_name} (wom_id={player.wom_id})",
                        app_name="core",
                        description="check_auth",
                    )
                except Exception as e:
                    debug_print("Error replacing temp hash: " + str(e))
                    db_session.rollback()
                    return True, False
                return True, True
            return True, False
        else:
            # Never bind an account hash to a name-resolved row unless WOM identity was verified.
            if resolved_by_name:
                if expected_wom_id is None:
                    app_logger.log(
                        log_type="warning",
                        data=f"Rejected account hash bind for {player_name}: missing expected WOM identity",
                        app_name="core",
                        description="check_auth",
                    )
                    return True, False
                try:
                    expected_wom_id = int(expected_wom_id)
                except (TypeError, ValueError):
                    return True, False
                if int(player.wom_id or 0) != expected_wom_id:
                    app_logger.log(
                        log_type="warning",
                        data=(
                            f"Rejected account hash bind for {player_name}: "
                            f"row WOM {player.wom_id} != expected WOM {expected_wom_id}"
                        ),
                        app_name="core",
                        description="check_auth",
                    )
                    return True, False

            existing_player = (
                db_session.query(Player).filter(Player.account_hash == account_hash).first()
                if account_hash
                else None
            )
            if existing_player:
                if existing_player.player_id != player.player_id:
                    if expected_wom_id is not None:
                        try:
                            expected_wom_id = int(expected_wom_id)
                        except (TypeError, ValueError):
                            return True, False
                        if int(existing_player.wom_id or 0) == expected_wom_id:
                            return True, True
                    return True, False
                restored = better_spelling(
                    existing_player.player_name, player_name, authoritative=False)
                if restored is not None:
                    existing_player.player_name = restored
                    app_logger.log(
                        log_type="access",
                        data=f"Player {player_name} already exists with account hash {account_hash}, updating player name to {player_name}",
                        app_name="core",
                        description="check_auth",
                    )
                    try:
                        db_session.commit()
                    except Exception as e:
                        debug_print("Error committing player name change:" + str(e))
                        db_session.rollback()
            player.account_hash = str(account_hash)
            try:
                db_session.commit()
            except Exception as e:
                debug_print("Error committing player name change:" + str(e))
                db_session.rollback()
            return True, True
    except Exception as e:
        debug_print("Error checking auth:" + str(e))
        return False, False


def select_session_and_flag(external_session):
    """Return (session, use_external_session_flag).
    
    When no external session is provided, uses the global scoped session.
    The scoped session should be cleaned up via session.remove() after each request.
    """
    if external_session is not None:
        return external_session, True
    # Use the global scoped session - it will be cleaned up at request end
    return session, False


async def ensure_item_for_drop(session, item_id, item_name):
    """Ensure an item exists by id or name. Mirrors drop processor behavior.

    The RuneLite plugin always sends a numeric ``item_id`` straight from the
    game cache — it is authoritative. When that id isn't in ``items`` yet we
    mint the row directly from the (id, name) the plugin gave us. Previously
    this path fell through to a *name-based* wiki lookup, which returned None
    (and thus rejected the whole drop, never adding the item) for any new or
    renamed item whose wiki name didn't exactly match. Only when no usable id
    is present — manual website submissions carry a name only — do we fall
    back to the name -> ItemList wiki resolution.
    """

    try:
        iid = int(item_id) if item_id is not None else None
    except (TypeError, ValueError):
        iid = None

    if iid is not None and iid > 0:
        item = session.query(ItemList).filter(ItemList.item_id == iid).first()
        if item:
            # Self-heal a known item whose icon was never fetched.
            await _ensure_item_icon(iid)
            return item
        # New item id from the plugin: trust it and create the row directly.
        name = str(item_name).strip() if item_name else None
        try:
            session.rollback()
        except Exception:
            pass
        try:
            item = ItemList(item_id=iid, item_name=name, noted=0, stackable=0, stacked=0)
            session.add(item)
            session.commit()
        except Exception:
            try:
                session.rollback()
            except Exception:
                pass
            # A concurrent request may have inserted it; re-read before giving up.
            item = session.query(ItemList).filter(ItemList.item_id == iid).first()
            if not item:
                return None
        await _ensure_item_icon(iid)
        return item

    if item_name is not None:
        # No usable id (manual submissions): resolve the name via the wiki,
        # minting the row with the item's real game id.
        # Release any open transaction before awaiting external API calls.
        # Otherwise the Session can keep a pooled DB connection checked out
        # while waiting on network I/O.
        try:
            session.rollback()
        except Exception:
            pass
        try:
            return await ensure_item_by_name(session, item_name)
        except Exception:
            return None
    return None


async def _ensure_item_icon(item_id) -> None:
    """Best-effort: download the item's icon if it isn't cached yet.

    Never raises — a missing icon degrades to the placeholder on the website,
    it must not fail ingest.
    """
    try:
        from utils.item_images import ensure_item_image
        await ensure_item_image(item_id)
    except Exception:
        pass


async def screenshot_required(session, group_id) -> bool:
    """ Checks whether a group has configured that screenshots must be included for notifications to be created """
    from utils import group_config as gc
    value = gc.get(session, group_id, gc.ONLY_SEND_MESSAGES_WITH_IMAGES)
    return gc.is_truthy(value)


def _snapshot_screenshot_settings(session, player_id):
    """The player's ``Screenshots`` settings from their latest plugin snapshot.

    ``{}`` when there is no snapshot (plugins before 6.0.16, or none sent yet)
    or it cannot be read. Never raises: this only shapes a chat notice.
    """
    if player_id is None:
        return {}
    try:
        import json
        from db.models import PlayerPluginConfig

        raw = (
            session.query(PlayerPluginConfig.config_json)
            .filter(PlayerPluginConfig.player_id == player_id)
            .scalar()
        )
        settings = (json.loads(raw) or {}).get("settings") or {} if raw else {}
        shots = settings.get("Screenshots")
        return shots if isinstance(shots, dict) else {}
    except Exception:
        return {}


def _setting_int(value):
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _setting_off(value):
    return value is False or str(value).strip().lower() in ("false", "0", "off")


#: The plugin cuts a notice at 120 characters (EventNotificationService.clean),
#: so anything past that never reaches the player (plugin issue #64).
SCREENSHOT_NOTICE_MAX_CHARS = 120
_NOTICE_GROUP_MAX_CHARS = 30


def _shorten(text, limit):
    """``text`` cut to ``limit`` with an ASCII "...": the game font has no "\u2026"."""
    text = str(text)
    return text if len(text) <= limit else text[:max(limit - 3, 0)].rstrip() + "..."


def screenshot_gate_notice(session, player_id, group_name, what, *,
                           level=None, group_min_level=None, value=None):
    """Chat notice for a submission a group dropped for having no screenshot.

    ``what`` names the submission ("level-up", "Abyssal whip drop", ...). The
    player's stored plugin settings say *why* there was no screenshot, so the
    notice can name the setting to change instead of always saying "enable
    screenshots", which is wrong advice when screenshots are on and the
    player's own threshold skipped this one (suggestion #168).

    ``level`` / ``group_min_level`` apply to level-ups (the plugin's "Minimum
    level to screenshot"); ``value`` to loot (its "Loot screenshot value").

    Never longer than :data:`SCREENSHOT_NOTICE_MAX_CHARS`: long names are
    shortened so the advice at the end always survives.
    """
    advice = _screenshot_advice(
        _snapshot_screenshot_settings(session, player_id), level, group_min_level, value)
    tail = f" not posted: {_shorten(group_name, _NOTICE_GROUP_MAX_CHARS)} needs a screenshot. {advice}"
    what = _shorten(what, SCREENSHOT_NOTICE_MAX_CHARS - len(tail))
    return f"{what[:1].upper()}{what[1:]}{tail}"


def _screenshot_advice(shots, level, group_min_level, value):
    """The setting to change, from the player's ``Screenshots`` settings."""
    if _setting_off(shots.get("screenshots")):
        return "Turn on 'Enable Screenshots' in the plugin."

    if level is not None:
        player_min = _setting_int(shots.get("minLevelToScreenshot"))
        if player_min is not None and level < player_min:
            target = f" to {group_min_level}" if group_min_level and group_min_level < player_min else ""
            return f"Lower 'Minimum level to screenshot' (now {player_min}){target}."

    if value is not None:
        player_min_value = _setting_int(shots.get("screenshotValue"))
        if player_min_value is not None and value <= player_min_value:
            return f"Lower 'Loot screenshot value' (now {player_min_value:,})."

    return "Check the plugin's Screenshots settings."


def check_group_point_system_active(group_id, external_session=None):
    """Whether the group's points system is on: the ``custom_points``
    entitlement AND the clan's own ``points_enabled`` switch
    (``db.point_standings.group_points_active``, cached 30s)."""
    from db.point_standings import group_points_active
    return group_points_active(group_id, session=external_session)
    

def _announce_new_player(session, player) -> None:
    """Site-wide ticker (rt:feed): sampled "new player started tracking" entry.

    New players arrive constantly, so the realtime gate (Redis SET NX EX)
    limits this to at most one ticker entry per cooldown window — the COUNT
    query only runs after winning that slot. Best-effort; never raises.
    """
    try:
        from sqlalchemy import func

        from services.realtime import feed_new_player_gate, publish_feed_new_player

        if not feed_new_player_gate():
            return
        total = session.query(func.count(Player.player_id)).scalar()
        publish_feed_new_player(player.player_id, player.player_name, total)
    except Exception as e:
        debug_print(f"Ticker new-player publish failed: {e}")


def _heal_stub_onto_hash_owner(session, player_by_wom, player_by_hash, expected_wom_id):
    """Resolve a WOM id parked on an import stub back to the account that owns the hash.

    Returns the row submissions should be attributed to.

    A ``wom_temp_`` row is a placeholder minted from a clan roster for someone who
    has never used the plugin. When one holds the WOM id for an RSN whose *real*,
    plugin-authed row already exists under the submitted account hash, the stub is
    not the player — it is a duplicate sitting in front of them.

    Without this, that arrangement is a permanent, silent outage for the account.
    ``ensure_player_and_auth`` resolves the RSN through WOM, lands on the stub, and
    ``check_auth`` then sees a temp hash whose replacement is blocked because
    another row already holds the submitted hash — so it returns
    ``(user_exists=True, authed=False)`` and every processor rejects the
    submission with "failed auth check". Nothing errors and nothing is queued;
    the drops are simply gone. That is what silently discarded ~3 weeks of one
    account's submissions from 2026-07-27 (player_id 7151 / stub 5756095).

    The account hash is minted by the game client and is unique per account, so it
    is strictly stronger identity evidence than the name match
    ``utils.wiseoldman._heal_stub_onto_real_twin`` relies on — and it still works
    when the real row's *name* has been corrupted, which is exactly the case that
    kept the name-keyed heal from ever firing.

    Deliberately narrow, mirroring the sibling heal: this moves the WOM id and
    nothing else. The stub's own rows (memberships, event signups) still need the
    46-table reassignment in ``scripts/merge_ghost_players.py``; the stub is left
    inert with a NULL ``wom_id`` and logged at WARNING so the pair is easy to find.
    On any failure it falls back to the stub, preserving previous behaviour.
    """
    if player_by_wom is None:
        return player_by_wom
    if not _is_temp_account_hash(player_by_wom.account_hash):
        return player_by_wom
    if player_by_hash is None or player_by_hash.player_id == player_by_wom.player_id:
        return player_by_wom
    if _is_temp_account_hash(player_by_hash.account_hash):
        return player_by_wom

    try:
        # players.wom_id is UNIQUE — the stub has to release it first.
        player_by_wom.wom_id = None
        session.flush()
        player_by_hash.wom_id = expected_wom_id
        session.commit()
    except Exception as heal_err:
        logger.log_sync(
            "warning",
            f"Failed to move wom_id {expected_wom_id} from stub "
            f"{player_by_wom.player_id} to hash owner {player_by_hash.player_id}: {heal_err}",
        )
        session.rollback()
        return player_by_wom

    logger.log_sync(
        "warning",
        f"Healed split identity by account hash: moved wom_id {expected_wom_id} from "
        f"WOM-import stub player_id={player_by_wom.player_id} to real player_id="
        f"{player_by_hash.player_id} ({player_by_hash.player_name!r}). The stub still "
        f"holds its own rows — merge it with scripts/merge_ghost_players.py.",
    )
    return player_by_hash


_HARDCORE_DEDUP_KINDS = {
    "hardcore_drop": "drop",
    "hardcore_pb": "personal_best",
    "hardcore_clog": "collection_log",
    "hardcore_ca": "combat_achievement",
    "hardcore_pet": "pet",
    "hardcore_quest": "quest",
}


def ensure_hardcore_player(session, player_name, account_hash):
    """The ``world='hardcore'`` players row for this character, created on
    first sight. Returns None when the hash belongs to a main-game player.

    No Wise Old Man: a fresh Hardcore Worlds character is not something WOM
    can vouch for (they have not said how they will track these worlds), and
    nothing about it touches the main game. The account hash is the identity;
    the name follows renames. The row has no groups until a Discord user
    claims it (get_player_groups_with_global).
    """
    player_name = str(player_name or "").strip()
    account_hash = str(account_hash or "").strip()
    if (not player_name or not account_hash or _is_temp_account_hash(account_hash)
            or is_unusable_account_hash(account_hash)):
        return None
    player = session.query(Player).filter(Player.account_hash == account_hash).first()
    if player is not None:
        if (player.world or "main") != HARDCORE_WORLD_TYPE:
            return None
        if player.player_name != player_name:
            player.player_name = player_name
            session.flush()
        return player
    try:
        with session.begin_nested():
            player = Player(player_name=player_name, account_hash=account_hash,
                            world=HARDCORE_WORLD_TYPE)
            session.add(player)
    except IntegrityError:
        # A concurrent first submission from the same character won the insert.
        player = session.query(Player).filter(Player.account_hash == account_hash).first()
        if player is None or (player.world or "main") != HARDCORE_WORLD_TYPE:
            return None
    return player


async def ensure_player_and_auth(session, player_name, account_hash, auth_key, world_type="main"):
    """Ensure player exists, cache id, then auth. Returns (player, authed, user_exists).

    ``world_type="hardcore"`` resolves the character's own ``world='hardcore'``
    row instead (ensure_hardcore_player): never a main-game player, never WOM.
    """
    if world_type == HARDCORE_WORLD_TYPE:
        player = ensure_hardcore_player(session, player_name, account_hash)
        return player, player is not None, player is not None

    player_name = str(player_name).strip() if player_name is not None else ""
    account_hash = str(account_hash) if account_hash is not None else ""
    if not player_name:
        return None, False, False
    if is_unusable_account_hash(account_hash):
        # Never create or match a player by a hash that names no real account:
        # every private-server character shares hash 0 (utils/account_hash.py).
        return None, False, False

    await asyncio.sleep(0)

    # 1) Deterministic local lookups.
    player_by_hash = None
    if account_hash:
        player_by_hash = session.query(Player).filter(Player.account_hash == account_hash).first()

    if player_by_hash is not None and (player_by_hash.world or "main") == HARDCORE_WORLD_TYPE:
        # A main-world submission from a Hardcore Worlds character: it moved to
        # the main game (a one-way, permanent move). From here on it is a main
        # account; its hardcore history stays in the hardcore tables.
        player_by_hash.world = "main"
        session.flush()

    # The name this account's row held before this submission touched it: the
    # "old name" if the submission turns out to prove a rename.
    hash_name_before = player_by_hash.player_name if player_by_hash is not None else None

    # Name fallbacks never pick a Hardcore Worlds character: a fresh hardcore
    # name that matches a main account's must not swallow its submissions.
    player_by_name_fast = session.query(Player).filter(
        Player.player_name == player_name, Player.world == "main").first()
    player = player_by_hash or player_by_name_fast
    resolved_by_name = False
    expected_wom_id = None
    wom_log_slots = None
    wom_total_level = None
    wom_ehb = None

    # Fast path: the account hash already maps to a local player whose stored
    # name matches the submitted name and whose WOM identity is already known.
    # Nothing about the identity can have changed (a name change would make the
    # names differ; a fresh install/new account would miss on hash), so there is
    # no reason to consult WOM at all. This is the hot path for ~95%+ of
    # submissions and keeps our WOM API usage proportional to *new* identities
    # rather than total submission volume.
    if (
        player_by_hash is not None
        and player_by_hash.wom_id
        and not _is_temp_account_hash(player_by_hash.account_hash)
        and normalize_player_display_equivalence(player_by_hash.player_name or "")
        == normalize_player_display_equivalence(player_name)
    ):
        player_list[player_name] = player_by_hash.player_id
        return player_by_hash, True, True

    # 2) Authoritative WOM identity lookup for this RSN.
    wom_player = None
    canonical_name = player_name
    canonical_is_wom = False
    try:
        # Release any open transaction before awaiting external API.
        try:
            session.rollback()
        except Exception:
            pass
        from utils.mirror_context import is_mirrored_submission

        # Mirrored production traffic does not get to spend WOM quota — the key
        # is shared with production, and this would double the call rate for
        # accounts dev has no reason to learn about. The hash+name hot path
        # above already covers everyone present in dev's production dump;
        # anyone else falls through to the name-only refusal below, which
        # usefully scopes mirrored traffic to accounts dev already knows.
        wom_player, resolved_name, wom_player_id, log_slots = (
            (None, None, None, None)
            if is_mirrored_submission()
            else await get_wom_user_cached(player_name)
        )
        if wom_player and wom_player_id not in (None, "", 0):
            expected_wom_id = int(wom_player_id)
            wom_log_slots = log_slots
            canonical_name = str(resolved_name or player_name)
            canonical_is_wom = bool(resolved_name)
            wom_total_level = _extract_total_level_from_wom_player(wom_player)
            wom_ehb = _extract_ehb_from_wom_player(wom_player)
    except (TypeError, ValueError):
        expected_wom_id = None

    if (expected_wom_id is not None and player_by_hash is not None
            and player_by_hash.wom_id
            and not _is_temp_account_hash(player_by_hash.account_hash)
            and normalize_player_display_equivalence(hash_name_before or "")
            != normalize_player_display_equivalence(player_name)
            and not await _submitted_name_is_live(player_by_hash, player_name, wom_player)):
        # The account hash says whose submission this is; the name is one the
        # hiscores no longer know (the plugin's cached name after a rename).
        # Credit the row and leave its name and identity exactly as they are.
        player_list[player_name] = player_by_hash.player_id
        return player_by_hash, True, True

    if expected_wom_id is not None and await _hash_row_keeps_its_wom_record(
            player_by_hash, expected_wom_id):
        # The name changed hands; this account's record is the one it already
        # holds (see the helper). Keep it, and drop the stats WOM returned for
        # the name -- they belong to the other account. The display name stays:
        # it is the RSN this account just submitted, in WOM's spelling.
        logger.log_sync(
            "info",
            f"ensure_player_and_auth: '{player_name}' resolves to WOM {expected_wom_id} "
            f"but hash owner {player_by_hash.player_id} holds live WOM "
            f"{player_by_hash.wom_id}; keeping it (name changed hands)",
        )
        expected_wom_id = int(player_by_hash.wom_id)
        wom_log_slots = None
        wom_total_level = None
        wom_ehb = None

    if expected_wom_id is not None:
        # Prefer canonical WOM row over hash/name-resolved rows.
        player_by_wom = session.query(Player).filter(Player.wom_id == expected_wom_id).first()
        if player_by_wom:
            player = _heal_stub_onto_hash_owner(session, player_by_wom, player_by_hash,
                                                expected_wom_id)
        elif player is None:
            player = player_by_name_fast
            resolved_by_name = player is not None

        if player is None:
            # No local row matched: create canonical row from WOM identity.
            total_level = wom_total_level if wom_total_level is not None else 0
            player = Player(
                wom_id=expected_wom_id,
                player_name=canonical_name,
                account_hash=account_hash if account_hash else None,
                total_level=total_level,
                log_slots=wom_log_slots if wom_log_slots is not None else 0,
                ehb=wom_ehb,
            )
            created = False
            try:
                session.add(player)
                session.commit()
                created = True
            except Exception:
                session.rollback()
                player = session.query(Player).filter(Player.wom_id == expected_wom_id).first()
                if player is None:
                    return None, False, False
            if created:
                _announce_new_player(session, player)
        else:
            # A submission that will fail the hash check below must not rename
            # the row it resolved to: the name is someone else's claim.
            hash_conflict = bool(
                account_hash and player.account_hash
                and str(player.account_hash) != account_hash
                and not _is_temp_account_hash(player.account_hash))
            player, changed = _apply_authoritative_wom_identity(
                session,
                player,
                expected_wom_id,
                canonical_name=None if hash_conflict else canonical_name,
                canonical_is_wom=canonical_is_wom,
                total_level=wom_total_level,
                log_slots=wom_log_slots,
                account_hash=account_hash if account_hash else None,
                ehb=wom_ehb,
            )
            if changed:
                try:
                    session.commit()
                except Exception as e:
                    debug_print("Error committing WOM identity reconciliation: " + str(e))
                    session.rollback()

        # Hash conflicts are auth failures, unless the stored hash is a temporary
        # WOM-import placeholder — in that case check_auth() handles the replacement.
        if account_hash and player and player.account_hash and str(player.account_hash) != account_hash:
            if not _is_temp_account_hash(player.account_hash):
                logger.log_sync(
                    "warning",
                    f"ensure_player_and_auth: hash mismatch for WOM {expected_wom_id}; refusing auth for {player_name}",
                )
                player_list[player_name] = player.player_id
                return player, False, True
    elif not player:
        # WOM unavailable + no deterministic local match.
        logger.log_sync(
            "warning",
            f"ensure_player_and_auth: WOM lookup unavailable for {player_name}; refusing name-only bind",
        )
        return None, False, False

    if not player:
        return None, False, False

    # When WOM cannot vouch for the submitted name, the row keeps its name.
    # Renaming on the account hash alone was tried (2026-12-23 to 12-25) and
    # was wrong: one hash submits under two names when the account also has a
    # character whose name is not on the hiscores (a Hardcore Worlds character
    # arriving as a main-world submission), and those rows flipped to that
    # name and back. Ten accounts, 22 renames, before it was removed.

    if expected_wom_id is not None:
        # Keep name/log slots aligned for the canonical WOM row.
        desired_name = canonical_name or player_name
        restored = better_spelling(
            player.player_name, desired_name, authoritative=canonical_is_wom)
        if restored is not None:
            player.player_name = restored
        if wom_log_slots is not None and wom_log_slots >= 0 and player.log_slots != wom_log_slots:
            player.log_slots = wom_log_slots
        if wom_total_level is not None and int(wom_total_level) > 0 and int(player.total_level or 0) != int(wom_total_level):
            player.total_level = int(wom_total_level)
        if wom_ehb is not None and (player.ehb is None or float(player.ehb) != float(wom_ehb)):
            player.ehb = float(wom_ehb)
        try:
            session.commit()
        except Exception:
            session.rollback()

    player_list[player_name] = player.player_id
    await asyncio.sleep(0)
    user_exists, authed = check_auth(
        player_name,
        account_hash,
        auth_key,
        session,
        resolved_player=player,
        resolved_by_name=resolved_by_name,
        expected_wom_id=expected_wom_id,
    )

    if authed and player_by_hash is not None and player.player_id == player_by_hash.player_id:
        _note_plugin_proven_rename(player, hash_name_before)

    return player, authed, user_exists


async def _submitted_name_is_live(player, submitted_name, wom_player) -> bool:
    """Whether the hiscores know ``submitted_name`` now (utils/name_changes.py).
    The plugin sends a cached, possibly old, name when the local player is not
    loaded; that must not rename a row back."""
    from utils import name_changes
    from utils.mirror_context import is_mirrored_submission
    from utils.wiseoldman import request_player_update

    if is_mirrored_submission():
        return False
    scraped = wom_player.get("updated_at") if isinstance(wom_player, dict) else None
    return await name_changes.submitted_name_is_live(
        player, submitted_name, scraped, request_player_update)


def _note_plugin_proven_rename(player, name_before) -> None:
    """Remember a rename this hash-authed submission proved, and queue it for
    Wise Old Man (utils/name_changes.py). Never raises."""
    try:
        current = player.player_name
        if not name_before or not current:
            return
        if (normalize_player_display_equivalence(name_before)
                == normalize_player_display_equivalence(current)):
            return
        from utils import name_changes
        from utils.mirror_context import is_mirrored_submission

        name_changes.note_plugin_rename(
            player.player_id, name_before, current,
            report_to_wom=not is_mirrored_submission())
    except Exception as e:
        debug_print("Error noting plugin-proven rename: " + str(e))


unique_id_cache = {"clog": [], "drop": [], "pb": [], "ca": [], "pet": [], "quest": [], "death": [], "diary": [], "slayer": []}
_UNIQUE_ID_CACHE_SIZE = 1000


def _remember_seen(submission_type: str, unique_id) -> None:
    """Record a GUID whose row we have just CONFIRMED exists in the database.

    Only ever called after a successful lookup — see the invariant in
    ensure_can_create().
    """
    seen = unique_id_cache.setdefault(submission_type, [])
    seen.append(unique_id)
    if len(seen) > _UNIQUE_ID_CACHE_SIZE:
        seen.pop(0)


async def ensure_can_create(session, unique_id, submission_type) -> bool:
    """Ensure no submission has already been recorded for this unique_id.

    The GUID is minted by the plugin per submission, so "a row already carries
    it" is the definition of a duplicate — regardless of how long ago that row
    was written. This check is therefore UNBOUNDED in time. It used to only
    look back one hour, which meant a submission replayed later than that could
    not see its own original and was written a second time: the 2026-08-02
    intake outage was recovered by retrying failed submissions hours later, and
    nine drops from a single 01:34 kill landed twice (06:40 and 10:28). Every
    plan for surviving the next outage — a spooler, a failover origin, draining
    a backlog — works by replaying traffic late, so late replay has to be a
    no-op rather than a way to inflate totals. The unbounded lookup is free:
    ix_drops_unique_id makes it a ~0.3 ms index hit even on the 175M-row table.

    INVARIANT: a GUID that did NOT produce a row must never read as already
    seen. The in-memory cache is strictly read-through — a GUID is recorded
    only once the row has been seen in the database (_remember_seen), never
    on the way in. The old code appended before the DB check and only ever
    evicted by size, so a submission that failed *after* being cached had its
    legitimate retry silently rejected for the life of the process — the exact
    failure an outage produces, turning one dropped submission into a
    permanently lost one.

    Returns:
        bool: True if safe to create, False if a row already exists.
    """

    await asyncio.sleep(0)
    # No GUID means no dedup key, so there is nothing to compare and the
    # submission must be allowed through. Guarding this is NOT optional now
    # that the lookup is unbounded: `unique_id == None` compiles to `IS NULL`,
    # which matches the ~200k legacy rows that carry no GUID (22k in
    # personal_best alone, and the guid-less intake paths still write ~1.2k a
    # month). Unbounded, that would match one of them every time and reject
    # every guid-less submission forever. The old one-hour window hid this by
    # only ever considering NULL rows written in the last hour.
    # "unknown" is the plugin's fallback when it has no API object to mint a
    # GUID with (BaseEventHandler.addCommonFields) — a placeholder shared by
    # every such submission, so it is no key either. Matched, the first one
    # would make every later one a "duplicate".
    if not unique_id or unique_id == "unknown":
        return True
    if submission_type not in unique_id_cache:
        unique_id_cache[submission_type] = []
    if unique_id in unique_id_cache[submission_type]:
        return False

    def _check_existing():
        match submission_type:
            case "clog":
                return session.query(CollectionLogEntry).filter(
                    CollectionLogEntry.unique_id == unique_id,
                ).first()
            case "drop":
                # No used_api filter. The GUID identifies the submission, not
                # the transport that carried it, and webhook-path drops are
                # written used_api=False — so filtering on True made this
                # lookup blind to every one of them, and replaying any of them
                # wrote a second row instead of being a no-op. Replaying the
                # 2026-08-18 outage window duplicated 35,619 drops before this
                # was spotted. The clan_broadcast case below already carried
                # this reasoning; drops needed it too.
                return session.query(Drop).filter(
                    Drop.unique_id == unique_id,
                ).first()
            case "clan_broadcast":
                # Chat-relayed drops use a DETERMINISTIC content guid
                # ("cc:..."), so the same broadcast replayed late must match
                # its original row regardless of transport flags — no
                # used_api filter (chat rows are written used_api=False).
                return session.query(Drop).filter(
                    Drop.unique_id == unique_id,
                ).first()
            case "pb":
                return session.query(PersonalBestEntry).filter(
                    PersonalBestEntry.unique_id == unique_id,
                ).first()
            case "ca":
                return session.query(CombatAchievementEntry).filter(
                    CombatAchievementEntry.unique_id == unique_id,
                ).first()
            case "pet":
                return session.query(PlayerPet).filter(
                    PlayerPet.unique_id == unique_id,
                ).first()
            case "quest":
                return session.query(QuestCompletionEntry).filter(
                    QuestCompletionEntry.unique_id == unique_id,
                ).first()
            case "death" | "seasonal_death" | "hardcore_death":
                # Deaths share one table across world types (world_type column).
                return session.query(PlayerDeath).filter(
                    PlayerDeath.unique_id == unique_id,
                ).first()
            case "diary" | "seasonal_diary" | "hardcore_diary":
                # Diary completions share one table across world types (world_type column).
                return session.query(DiaryCompletionEntry).filter(
                    DiaryCompletionEntry.unique_id == unique_id,
                ).first()
            case "slayer" | "seasonal_slayer" | "hardcore_slayer":
                # Slayer task completions share one table across world types (world_type column).
                return session.query(SlayerTaskCompletionEntry).filter(
                    SlayerTaskCompletionEntry.unique_id == unique_id,
                ).first()
            case "seasonal_drop":
                # Same fix as the "drop" case above: the transport flag must
                # not narrow a GUID lookup, or webhook-path seasonal drops
                # cannot see their own original on replay.
                return session.query(SeasonalDrop).filter(
                    SeasonalDrop.unique_id == unique_id,
                ).first()
            case "seasonal_pb":
                return session.query(SeasonalPersonalBestEntry).filter(
                    SeasonalPersonalBestEntry.unique_id == unique_id,
                ).first()
            case "seasonal_clog":
                return session.query(SeasonalCollectionLogEntry).filter(
                    SeasonalCollectionLogEntry.unique_id == unique_id,
                ).first()
            case "seasonal_ca":
                return session.query(SeasonalCombatAchievementEntry).filter(
                    SeasonalCombatAchievementEntry.unique_id == unique_id,
                ).first()
            case "seasonal_pet":
                return session.query(SeasonalPlayerPet).filter(
                    SeasonalPlayerPet.unique_id == unique_id,
                ).first()
            case "seasonal_quest":
                return session.query(SeasonalQuestCompletionEntry).filter(
                    SeasonalQuestCompletionEntry.unique_id == unique_id,
                ).first()
            case "hardcore_drop" | "hardcore_pb" | "hardcore_clog" | "hardcore_ca" | "hardcore_pet" | "hardcore_quest":
                model = get_world_model(HARDCORE_WORLD_TYPE, _HARDCORE_DEDUP_KINDS[submission_type])
                return session.query(model).filter(model.unique_id == unique_id).first()
        return None
    
    existing_entry = _check_existing()
    if existing_entry is None:
        return True
    # Proven to exist — safe to remember, so a replay storm of the same GUID
    # costs one lookup rather than one per attempt.
    _remember_seen(submission_type, unique_id)
    return False


async def ensure_npc_id_for_player(session, npc_name, player_id, player_name, use_external_session):
    """Resolve npc_id using cache, DB, or create via external API, else queue notification."""

    if not npc_name:
        return None, None
    # Consolidate multi-boss encounters up front (e.g. "Branda the Fire Queen"
    # / "Eldric the Ice King" -> "Royal Titans") so drops land on the single
    # encounter's npc row and display name, and so the >1M wiki verification
    # sees the encounter name. Must run before the cache/exact-name lookups,
    # which would otherwise resolve the individual titans' own npc_list rows.
    from utils.npc_names import canonical_encounter_name
    npc_name = canonical_encounter_name(npc_name)
    if npc_name in npc_list:
        return npc_list[npc_name], _npc_catalog_names.get(npc_name, npc_name)
    if ("doom of mokhaiotl" in npc_name.lower()) and ("(level" in npc_name.lower()):
        # Delve levels 1-8 have their own rows; every level past 8 shares the
        # game's one "8+" personal best (utils/doom_delve.py).
        from utils.doom_delve import DOOM_NPC_ID, resolve_level_name

        resolved = resolve_level_name(npc_name)
        if resolved:
            return resolved
        return DOOM_NPC_ID, npc_name
    npc_row = session.query(NpcList.npc_id).filter(NpcList.npc_name == npc_name).first()
    if npc_row:
        npc_list[npc_name] = npc_row.npc_id
        return npc_row.npc_id, npc_name
    # Normalized fallback (suggestion #50): sources spell the same boss
    # differently ("Tombs of Amascut: Expert Mode" vs "... Expert Mode",
    # "The Whisperer" vs "Whisperer") or name it outright differently
    # ("Crystalline Hunllef" vs "The Gauntlet"), which used to mint a second
    # npc_list row and split PBs/drops across ids. Match by variant slugs and
    # prefer the id that already has tracked data, returning the CANONICAL
    # stored name so downstream rows/embeds use one spelling.
    from sqlalchemy import bindparam

    from utils.npc_names import (
        npc_match_variants,
        npc_primary_rank_sql_expr,
        npc_primary_variants,
        npc_slug_sql_expr,
    )

    variants = npc_match_variants(npc_name)
    if variants:
        norm_row = session.execute(
            text(
                f"SELECT n.npc_id, n.npc_name, "
                f"       EXISTS(SELECT 1 FROM player_npc_hourly_totals t "
                f"              WHERE t.npc_id = n.npc_id) AS tracked "
                f"FROM npc_list n WHERE {npc_slug_sql_expr('n.npc_name')} IN :variants "
                f"ORDER BY {npc_primary_rank_sql_expr('n.npc_name')} ASC, "
                f"         tracked DESC, n.npc_id ASC LIMIT 1"
            ).bindparams(
                bindparam("variants", expanding=True),
                bindparam("primary_variants", expanding=True),
            ),
            {"variants": variants, "primary_variants": npc_primary_variants(npc_name)},
        ).first()
        if norm_row:
            canonical_id, canonical_name = int(norm_row[0]), norm_row[1]
            npc_list[npc_name] = canonical_id
            return canonical_id, canonical_name
    # The caller's id wins: the name cache only knows main-game accounts, so a
    # Hardcore Worlds character resolved to None here and the new_npc insert
    # below (player_id NOT NULL) dead-lettered the whole submission.
    cached_id = player_list.get(player_name)
    if cached_id == 0:
        return None, npc_name
    if player_id is None:
        player_id = cached_id
    try:
        async with osrs_api.create_client() as client:
            npc_id = await client.semantic.get_npc_id(npc_name)
        if npc_id:
            # The id may already have a row under another name (the game's
            # "Blood-starved venator" is npc_list's 15770). Everything keyed
            # by name downstream, event source filters above all, knows only
            # the row's name, so answer with that one (ticket #615).
            known = session.query(NpcList.npc_name).filter(NpcList.npc_id == npc_id).first()
            if known and known.npc_name:
                npc_list[npc_name] = npc_id
                if known.npc_name != npc_name:
                    _npc_catalog_names[npc_name] = known.npc_name
                return npc_id, known.npc_name
            try:
                new_npc = NpcList(npc_id=npc_id, npc_name=npc_name)
                session.add(new_npc)
                session.commit()
            except Exception:
                # A concurrent worker/process minted this npc between our
                # lookup and the insert (the semantic call above is a long
                # await). Roll back the failed transaction — leaving it
                # pending would poison every later commit on this session —
                # and use the row the winner created (mirrors
                # ensure_item_for_drop's race handling).
                try:
                    session.rollback()
                except Exception:
                    pass
                existing = session.query(NpcList.npc_name).filter(NpcList.npc_id == npc_id).first()
                if not existing:
                    raise
                if existing.npc_name and existing.npc_name != npc_name:
                    npc_list[npc_name] = npc_id
                    _npc_catalog_names[npc_name] = existing.npc_name
                    return npc_id, existing.npc_name
            npc_list[npc_name] = npc_id
            return npc_id, npc_name
    except Exception:
        # Clear any failed-transaction state before falling through to the
        # new_npc notification path, which reuses this session.
        try:
            session.rollback()
        except Exception:
            pass
    if player_id is None:
        # notification_queue.player_id is NOT NULL; an unknown NPC is still an
        # ordinary refusal, never a crash that dead-letters the submission.
        return None, npc_name
    notification_data = {"npc_name": npc_name, "player_name": player_name, "player_id": player_id}
    await create_notification(
        "new_npc",
        player_id,
        notification_data,
        existing_session=session if use_external_session else None,
    )
    return None, npc_name


def _safe_submitted_image_url(raw):
    """Drop an ``image_url`` a client made up.

    The intake endpoint is public, and this value is persisted and later turned
    back into a local path / fetch target by the notification sender. A
    traversal string under our own host ("…/img/../../../.env") therefore used
    to read an arbitrary server file and attach it to a Discord embed. The
    sender re-checks containment now, but nothing legitimate needs a
    client-authored URL under our host: those are written by the server after
    it downloads the file, and this function only ever sees the pre-download
    payload.
    """
    if not raw or not isinstance(raw, str):
        return None
    candidate = raw.strip()
    if "droptracker.io" in candidate.lower():
        return None
    return candidate


def resolve_attachment_from_drop_data(drop_data):
    """Return (attachment_url, attachment_type) based on drop_data."""

    downloaded = drop_data.get("downloaded", False)
    image_url = drop_data.get("image_url", None)
    if downloaded:
        # Server-written after a successful download — trusted.
        return image_url, "downloaded"
    if drop_data.get("attachment_type", None) is not None:
        return drop_data.get("attachment_url", None), drop_data.get("attachment_type", None)
    return _safe_submitted_image_url(image_url), None


async def download_webhook_screenshot(
    player,
    data,
    *,
    submission_type,
    entry_name,
    entry_id,
    subfolder="",
):
    """Download a Discord-webhook submission's screenshot; return its URL.

    The row-less half of :func:`attach_webhook_screenshot`, for submission
    types that keep no per-event row to hang an ``image_url`` column on.
    Experience is the one: ``PlayerExperience`` is a rolling per-player XP
    snapshot, not a log of level-ups, so there is nothing to persist the URL
    onto — the caller passes the return value straight into its notification
    payloads instead.

    ``entry_id`` is only ever part of the stored filename, so any stable
    per-submission token works; callers without a row id pass the submission
    guid. It has to be unique per submission, because collisions are resolved
    by scanning the directory for a free ``_1``, ``_2`` … suffix.

    Returns the public URL, or "" when there was nothing to download.
    """
    if data.get("downloaded"):
        # An API transport already wrote the file and set image_url.
        return ""
    attachment_url = data.get("attachment_url")
    if not attachment_url:
        return ""

    try:
        _local_path, external_url = await download_player_image(
            submission_type=submission_type,
            # Ignored by download_player_image (entry_name + entry_id name the
            # file); passed for parity with the other processors' call sites.
            file_name=entry_name,
            player=player,
            attachment_url=attachment_url,
            file_extension=get_extension_from_content_type(data.get("attachment_type")),
            entry_id=entry_id,
            entry_name=entry_name or submission_type,
            npc_name=subfolder or "",
        )
    except Exception as e:
        app_logger.log(
            log_type="error",
            data=f"Couldn't download {submission_type} image: {e}",
            app_name="core",
            description=f"{submission_type}_processor",
        )
        return ""

    return external_url or ""


async def attach_webhook_screenshot(
    session,
    player,
    entry,
    data,
    *,
    submission_type,
    entry_name,
    subfolder="",
    use_external_session=False,
):
    """Pull a Discord-webhook submission's screenshot onto ``entry``.

    Both API transports (``api/routes/webhook.py``, ``workers/webhook_consumer``)
    save the uploaded file themselves and hand the processor a finished
    ``image_url`` with ``downloaded=True``. The legacy Discord-webhook reader
    (``bots/webhook_bot.py``) cannot: it only ever sees the Discord CDN link,
    which it puts on the payload as ``attachment_url``. A processor that reads
    ``image_url`` and nothing else therefore discards the screenshot of every
    submission arriving on that transport — silently, because the row still
    saves and the notification still posts, just without an image.

    That is exactly what happened to deaths and quests: 100% of their
    webhook-path rows had no image (2,803 of 2,803 deaths over one two-day
    sample) against ~0.5% on the API paths, while clogs and CAs — which do read
    ``attachment_url`` — came through fine on the very same Discord messages.
    ``useApi`` defaults to false in the plugin, so this is the majority of
    clients, not an edge case.

    Returns the public URL, or "" when there was nothing to download. Callers
    assign it to their local ``image_url`` so the screenshot reaches the
    group-notification payload and the screenshot-required gate, not just the
    stored row.
    """
    external_url = await download_webhook_screenshot(
        player,
        data,
        submission_type=submission_type,
        entry_name=entry_name,
        # entry_id becomes part of the stored filename, so the row must already
        # be flushed — every caller adds and flushes it before getting here.
        entry_id=getattr(entry, "id", 0) or 0,
        subfolder=subfolder,
    )
    if not external_url:
        return ""

    entry.image_url = external_url
    # The row was already committed (or flushed) when it was added, so this
    # second write needs its own boundary rather than riding along on one.
    if use_external_session:
        session.flush()
    else:
        session.commit()
    return external_url


def get_player_groups_with_global(session, player: Player):
    """Fetch groups via association table, ensure global group membership.

    A Hardcore Worlds character has no association rows and never joins the
    global group: its groups are those of the main accounts owned by the
    Discord user who claimed it, kept to the groups that track Hardcore Worlds.
    """
    if (getattr(player, "world", None) or "main") == HARDCORE_WORLD_TYPE:
        return get_hardcore_player_groups(session, player)

    player_gids = session.execute(
        text("SELECT group_id FROM user_group_association WHERE player_id = :player_id"),
        {"player_id": player.player_id},
    ).all()

    group_ids = {gid[0] for gid in player_gids} if player_gids else set()

    # Nearly every player is already in the global group, so it is only loaded
    # when they are not -- a read per submission otherwise.
    if 2 not in group_ids:
        global_group = session.query(Group).filter(Group.group_id == 2).first()
        if global_group:
            player.add_group(global_group)
            session.commit()
            group_ids.add(global_group.group_id)

    if not group_ids:
        return []

    player_groups = session.query(Group).filter(Group.group_id.in_(group_ids)).all()
    return player_groups


def get_hardcore_player_groups(session, player: Player):
    """Groups a hardcore character posts to: those of its owner's main
    accounts that turned ``track_hardcore_worlds`` on. Never the global group."""
    if player.user_id is None:
        return []
    rows = session.execute(
        text(
            "SELECT DISTINCT uga.group_id FROM user_group_association uga "
            "JOIN players p ON p.player_id = uga.player_id "
            "WHERE p.user_id = :user_id AND p.world = 'main' AND uga.group_id != 2"
        ),
        {"user_id": player.user_id},
    ).all()
    group_ids = [row[0] for row in rows]
    if not group_ids:
        return []
    from utils import group_config as gc
    tracking = gc.get_bulk(session, group_ids, [gc.TRACK_HARDCORE_WORLDS])
    group_ids = [gid for gid in group_ids
                 if gc.is_truthy(tracking.get((gid, gc.TRACK_HARDCORE_WORLDS)))]
    if not group_ids:
        return []
    return session.query(Group).filter(Group.group_id.in_(group_ids)).all()


def is_truthy_config(value):
    if value is None:
        return False
    v = str(value).strip().lower()
    return v == "true" or v == "1"


def get_group_drop_notify_settings(session, group_id):
    """Return (min_value_to_notify:int, send_stacks:bool)."""
    from utils import group_config as gc
    min_value_raw = gc.get(session, group_id, gc.MINIMUM_VALUE_TO_NOTIFY)
    min_value_to_notify = int(min_value_raw) if min_value_raw is not None else 2500000
    send_stacks = gc.is_truthy(gc.get(session, group_id, gc.SEND_STACKS_OF_ITEMS))
    return min_value_to_notify, send_stacks


def is_user_dm_enabled(session, user_id, key):
    """Whether a dm_* submission notification should be queued for this user.

    Requires both the user's per-type opt-in config AND the `dm_submissions`
    supporter entitlement (user-level premium). The send-side handler in
    services/notification_service.py re-checks the entitlement (fail closed).
    """
    cfg = (
        session.query(UserConfiguration)
        .filter(UserConfiguration.user_id == user_id, UserConfiguration.config_key == key)
        .first()
    )
    if not (cfg and is_truthy_config(cfg.config_value)):
        return False
    from db.entitlements import user_has_entitlement

    return user_has_entitlement(user_id, "dm_submissions")


# Embed field plugin 6.0.10+ adds to every submission: the player's "Drop
# confirmations" toggle ("true"/"false").
DROP_CONFIRM_FIELD = "drop_confirm"


def wants_drop_confirmation(session, submission_data: dict, player_id) -> bool:
    """Whether to send the routine "Drop processed - a message has been sent
    to X" chat line back to the player.

    The plugin's own toggle wins whenever the submission carries it. Older
    builds don't send it, so the website pref (player_notification_prefs
    ``drop_confirmation``, default on) decides for them.
    """
    raw = submission_data.get(DROP_CONFIRM_FIELD)
    if raw is not None and str(raw).strip() != "":
        return is_truthy_config(raw)
    if player_id is None:
        return True
    from services.plugin_notifications import player_pref_enabled

    return player_pref_enabled(session, player_id, "drop_confirmation")


def game_item_id_for_name(item_name, item_id_hint=None):
    """The game's id for an item known by name, from the game cache, or None.

    ``item_id_hint`` is an id the client sent alongside the name (collection
    log submissions carry the slot id). It wins when the cache confirms it is
    a real item of that name, and also when the cache simply predates it and
    has no other item by that name: the same trust drops give the plugin's ids
    (``ensure_item_for_drop``). A hint the cache knows under another name, or
    as a noted copy or bank placeholder, is ignored.

    Exists because the wiki is updated by hand: on 2026-10-20 it had no page
    for 16 of The Fractured Archive's 17 collection log items hours after
    release, and 195 clog notifications were dropped as "not found".
    """
    from utils import item_catalogue

    canonical = item_catalogue.canonical_item_id(item_name)
    try:
        hint = int(item_id_hint) if item_id_hint not in (None, "") else None
    except (TypeError, ValueError):
        hint = None
    if hint is not None and hint >= 0:
        if hint in item_catalogue.ids_for_name(item_name):
            return hint
        if canonical is None and item_catalogue.item_name(hint) is None:
            return hint
    return canonical


async def ensure_item_by_name(session, item_name, item_id_hint=None):
    """The ``items`` row for ``item_name``, minting it if needed.

    Resolution order: the row we already have (so an existing item never
    changes id), then the game cache (``game_item_id_for_name``), then the
    wiki for names the cache does not know (renamed or wiki-only spellings).
    """
    if not item_name:
        return None
    item = session.query(ItemList).filter(ItemList.item_name == item_name).first()
    if item:
        return item
    try:
        item_id = game_item_id_for_name(item_name, item_id_hint)
    except Exception:
        item_id = None
    if item_id is None:
        try:
            async with osrs_api.create_client() as client:
                item_id = await client.semantic.get_item_id(item_name)
        except Exception:
            return None
    if item_id is None:
        return None
    try:
        item = ItemList(item_name=item_name, item_id=item_id, noted=0, stackable=0, stacked=0)
        session.add(item)
        session.commit()
    except Exception:
        # Either the name is a variant of an item whose id already exists, or
        # a concurrent worker inserted it first. Roll back — the old bare
        # `return None` left the session pending-rollback, which poisoned
        # every later query in the same entry (observed 2026-08-01 00:59:
        # clog of item 29784 dead-lettered a whole entry) — and reuse the
        # existing row.
        try:
            session.rollback()
        except Exception:
            pass
        item = session.query(ItemList).filter(ItemList.item_id == item_id).first()
        if not item:
            return None
    await _ensure_item_icon(item_id)
    return item


async def ensure_player_by_name_then_auth(session, player_name, account_hash, auth_key, world_type="main"):
    # Use the canonical identity flow so WOM stays source-of-truth for RSN -> WOM ID.
    return await ensure_player_and_auth(session, player_name, account_hash, auth_key, world_type=world_type)


stored_notifications = {}
recently_sent = []

from db.notification_channels import (  # noqa: E402,F401  (moved; re-exported)
    GROUP_CHANNEL_NOTIFICATION_KEYS,
    group_has_notification_channel,
)


def player_hidden_for_group(db_session, group_id, player_id) -> bool:
    """Whether a group leader has hidden this player from that group's surfaces.

    Leaders toggle this on the member listing (PATCH
    /api/v1/groups/{id}/hidden-players), which writes an ``ignored_players``
    row. The lootboard generators have always honoured it; the notification
    pipeline never did, so a "hidden" member kept getting announced in the
    group's Discord — the half of hiding that people actually notice.

    Scoped to group notifications only: DM/system notifications arrive here
    with no group_id and are never filtered, so hiding a player from a group
    does not cost that player their own submission DMs.

    Lookup errors return False (fail open, matching group_has_notification_channel
    and web_api.common.hidden_player_ids): a transient DB fault must not
    silently mute every group's notifications.
    """
    if not group_id or not player_id:
        return False
    try:
        return (
            db_session.query(IgnoredPlayer.id)
            .filter(
                IgnoredPlayer.group_id == group_id,
                IgnoredPlayer.player_id == player_id,
            )
            .first()
            is not None
        )
    except Exception:
        return False


def player_hidden_globally(db_session, group_id, player_id) -> bool:
    """Whether the player asked to be hidden and this is the global group (2).

    ``players.hidden`` (one account) and ``users.hidden`` ("Hide me everywhere",
    every account) kept a player off the site's public surfaces, but the global
    group still announced them in the DropTracker Discord. Their own groups
    keep posting: hiding is from the public, not from the player's clans.

    Lookup errors return False, like player_hidden_for_group.
    """
    if group_id != 2 or player_id is None:
        return False
    try:
        row = (
            db_session.query(Player.hidden, User.hidden)
            .outerjoin(User, User.user_id == Player.user_id)
            .filter(Player.player_id == player_id)
            .first()
        )
    except Exception:
        return False
    return row is not None and (bool(row[0]) or bool(row[1]))


def notification_blacklisted(db_session, group_id, notification_type, data) -> str | None:
    """Why this group's leaders blacklisted this notification, or ``None``.

    Leaders curate a per-group list of items and NPCs on the group settings
    page (``/api/v1/groups/{id}/notification-blacklist``). Anything on it is
    still recorded, scored and counted — it simply never reaches their Discord.
    That is the whole feature: clans want the 47th "Bones from Barrows" out of
    the channel, not out of their totals.

    Scoped to group notifications exactly like :func:`player_hidden_for_group`:
    DM/system notifications arrive with no group_id and are never filtered, so
    a group muting an item cannot cost a member their own submission DMs.

    Matching lives in ``db.notification_blacklist`` so the enqueue gate here
    and the send-side guard in ``services/notification_service.py`` cannot
    drift — the same disagreement that lost 387 clog notifications when the
    channel-fallback rule was asserted twice. Fails open on any lookup error.
    """
    if not group_id:
        return None
    try:
        from db.notification_blacklist import blacklist_reason

        return blacklist_reason(db_session, group_id, notification_type, data)
    except Exception:
        return None


def points_notify_enabled(db_session, group_id) -> bool:
    """The ``notify_points_awarded`` group toggle (default OFF, opt-in).

    When the group point system awards points for a submission the group's
    other settings would not have announced (a drop below the value minimum, a
    tier below ``min_ca_tier_to_notify``, a notify_* toggle that is off), a
    group that opted in has the processors announce it anyway. The toggle only
    widens the announcement gate: the screenshot requirement and the
    notification blacklist still apply to the forced post, and it never fires
    unless points actually landed for this group.

    Opt-in because "points landed" is not a signal of intent: every Sponsor or
    Patron group gets the default point template (1 point per clog, PB and
    easy CA), so a default-ON override amounted to ignoring notify_clogs,
    notify_pbs, notify_cas and the CA tier minimum for every paid group — the
    2026-09-01 "notifications I never enabled" reports. An absent row means
    off; only an explicit truthy value turns it on. Fails closed for the same
    reason: a config read fault must not override a leader's explicit
    notify_* settings.
    """
    try:
        from utils import group_config as gc

        raw = gc.get(db_session, group_id, "notify_points_awarded")
        return False if raw is None else gc.is_truthy(raw)
    except Exception:
        return False


def safe_death_filtered(db_session, group_id, notification_type, data) -> str | None:
    """Why this group is not told about this safe death, or ``None``.

    Groups default to announcing only deaths that cost something, matching
    Dink's client-side ``deathIgnoreSafe``; ``notify_deaths_safe`` turns the
    rest back on. Scoped to group notifications like the blacklist above, so a
    member's own death DM is never affected.

    The rule lives in ``db.death_filter`` because the send-side guard in
    ``services/notification_service.py`` has to apply exactly the same one —
    otherwise flipping the setting leaves already-queued deaths behaving by the
    old rule.
    """
    if not group_id:
        return None
    try:
        from db.death_filter import death_skip_reason

        return death_skip_reason(db_session, group_id, notification_type, data)
    except Exception:
        return None


# Notification types muted for the current task/context. Used by backfills:
# replaying an outage window has to re-record the submissions, but firing the
# matching Discord announcements hours late is confusing rather than useful.
# A ContextVar (not a module global) so it cannot leak across the concurrent
# tasks the consumers run submissions in.
_suppressed_notification_types: contextvars.ContextVar = contextvars.ContextVar(
    "suppressed_notification_types", default=frozenset()
)


@contextlib.contextmanager
def suppress_notifications(*notification_types):
    """Mute these notification types for the duration of the block.

    Types are the same strings passed to :func:`create_notification` — e.g.
    ``suppress_notifications("pb", "dm_pb")`` mutes both the group-channel
    personal-best post and its DM. Only the announcement is suppressed; the
    submission itself is still recorded, scored and counted toward events.
    """
    token = _suppressed_notification_types.set(frozenset(notification_types))
    try:
        yield
    finally:
        _suppressed_notification_types.reset(token)


# Mirrored-production-traffic context. Defined in utils/mirror_context.py (a
# leaf module) rather than here, because services/ and osrs_api/ need to ask the
# same question and importing this module from there would risk a cycle.
# Re-exported so the notification choke point and its callers read as one piece.
from utils.mirror_context import mirror_sink, sink_group_id  # noqa: E402


#: group_id -> (expires_at monotonic, guild_id), for dev_instance_skips_group().
_dev_group_guild_cache: dict = {}
_DEV_GROUP_GUILD_TTL = 300


def dev_instance_skips_group(db_session, group_id) -> bool:
    """On a dev instance, whether ``group_id`` belongs to nobody we may post to.

    Dev runs on a production dump, so most of its groups are real clans whose
    guilds the dev bots are not in. The dev guild guard already refuses to
    *send* there; this stops the notification being queued in the first place,
    which is what lets a Bug Tester's mirrored submission be processed normally
    — only the groups in DEV_ALLOWED_GUILDS (the Bug Testers group) hear of it.

    Always False in production: the guard is only armed with STATE=dev and
    DEV_ALLOWED_GUILDS set. A lookup error answers False, like the other gates;
    the send-time guard still stands behind it.
    """
    from utils.dev_guild_guard import allowed_guild_ids, is_active

    if not group_id or not is_active():
        return False
    now = time.monotonic()
    cached = _dev_group_guild_cache.get(group_id)
    if cached is not None and cached[0] > now:
        guild_id = cached[1]
    else:
        try:
            guild_id = (
                db_session.query(Group.guild_id).filter(Group.group_id == group_id).scalar()
            )
        except Exception:
            return False
        _dev_group_guild_cache[group_id] = (now + _DEV_GROUP_GUILD_TTL, guild_id)
    try:
        return int(guild_id) not in allowed_guild_ids()
    except (TypeError, ValueError):
        return True  # no guild at all: nowhere on this instance to post it


async def create_notification(notification_type, player_id, data, group_id=None, existing_session=None,
                              held: bool = False):
    """Create a notification queue entry.

    ``held``: a manual non-drop submission the group's ``confirm`` policy holds
    for review. The row is written as ``held`` (the sender only drains
    ``pending``) and a review card goes to the group's review channel;
    approving flips it to ``pending`` (services/manual_hold_review)."""

    if notification_type in _suppressed_notification_types.get():
        return None

    # Mirrored production traffic: the player's real groups are not this
    # instance's to announce in, and their configuration is not this instance's
    # to evaluate. Rerouting *here*, ahead of the channel / hidden-player /
    # blacklist gates below, is the whole point — everything downstream then
    # reads the sink group's own config, so a mirrored drop is measured against
    # the sink's minimum_value_to_notify and posted to the sink's channel rather
    # than failing against some real clan's settings.
    sink = sink_group_id()
    if sink is not None:
        # DMs have no group to reroute *to*, and the recipient is a real person
        # who did not ask to hear from the dev bot. There is no safe version of
        # this, so mirrored traffic never DMs. Every DM type is dm_-prefixed.
        if notification_type.startswith("dm_"):
            return None
        # Global (group-less) notifications — new_player, new_npc, name_change.
        # Nothing to reroute, and the sink does not want them.
        if group_id in (None, 0):
            return None
        group_id = sink

    global stored_notifications
    try:
        debug_test = int(player_id) == 1 if player_id is not None else False
    except (TypeError, ValueError):
        debug_test = False
    if group_id is not None:
        if group_id not in stored_notifications:
            stored_notifications[group_id] = []
    else:
        if 0 not in stored_notifications:
            stored_notifications[0] = []
        group_id = 0
    if len(stored_notifications[group_id]) > 100:
        while len(stored_notifications[group_id]) > 100:
            stored_notifications[group_id].pop()
    use_existing_session = existing_session is not None
    if use_existing_session:
        db_session = existing_session
    else:
        db_session = session
    # A dev instance only speaks in the guilds it serves; the rest of its
    # groups are real clans copied from production.
    if group_id and dev_instance_skips_group(db_session, group_id):
        return None
    # Don't enqueue group-channel notifications the send side can never
    # deliver (group has no relevant channel configured) — they'd fail with
    # "No channel configured for group X" on every send attempt.
    if group_id and not group_has_notification_channel(db_session, group_id, notification_type):
        app_logger.log(
            log_type="debug",
            data=f"Skipping {notification_type} notification for group {group_id}: no notification channel configured",
            app_name="core",
            description="create_notification",
        )
        return None
    # The group's leaders hid this member (ignored_players) — they opted the
    # player out of this group's public surfaces, Discord included.
    if player_hidden_for_group(db_session, group_id, player_id):
        app_logger.log(
            log_type="debug",
            data=f"Skipping {notification_type} notification for group {group_id}: player {player_id} is hidden for this group",
            app_name="core",
            description="create_notification",
        )
        return None
    if player_hidden_globally(db_session, group_id, player_id):
        app_logger.log(
            log_type="debug",
            data=f"Skipping {notification_type} notification for the global group: player {player_id} is hidden",
            app_name="core",
            description="create_notification",
        )
        return None
    # The group's leaders blacklisted this item, its source NPC or the place it
    # happened — they want it recorded but never announced in their Discord.
    blacklist_hit = notification_blacklisted(db_session, group_id, notification_type, data)
    if blacklist_hit:
        app_logger.log(
            log_type="debug",
            data=f"Skipping {notification_type} notification for group {group_id}: {blacklist_hit}",
            app_name="core",
            description="create_notification",
        )
        return None
    # A death that cost nothing (raid wipe, Castle Wars, POH), which groups do
    # not announce unless they asked to. Same one-rule-two-gates arrangement as
    # the blacklist above; see db.death_filter.
    safe_death_hit = safe_death_filtered(db_session, group_id, notification_type, data)
    if safe_death_hit:
        app_logger.log(
            log_type="debug",
            data=f"Skipping {notification_type} notification for group {group_id}: {safe_death_hit}",
            app_name="core",
            description="create_notification",
        )
        return None
    hashed_data = hashlib.sha256(json.dumps(data).encode()).hexdigest()
    if debug_test:
        await log_to_file(f"hashed data: {hashed_data}")
    if hashed_data in stored_notifications[group_id]:
        if debug_test:
            await log_to_file(
                f"Debug test: Notification already exists for group {group_id}, returning from create_notification without creation"
            )
            await log_to_file(f"Existing hashed data: {stored_notifications[group_id]}")
        return
    stored_notifications[group_id].append(hashed_data)
    notification = NotificationQueue(
        notification_type=notification_type,
        player_id=player_id,
        data=json.dumps(data),
        group_id=group_id if group_id != 0 else None,
        status="held" if (held and group_id) else "pending",
    )
    
    # uix_notification_unique: an identical row (type, player, group, data)
    # already exists — a replayed submission, or a clan broadcast whose guid
    # was announced before. It IS queued, so that's success, not a failure.
    # Unchecked, the IntegrityError surfaced at the caller's commit and
    # dead-lettered the whole submission (2026-11-04, a clan pet broadcast).
    try:
        if use_existing_session:
            with db_session.begin_nested():
                db_session.add(notification)
                db_session.flush()
        else:
            db_session.add(notification)
            db_session.commit()
    except IntegrityError as exc:
        if "uix_notification_unique" not in str(getattr(exc, "orig", exc)):
            raise
        if not use_existing_session:
            db_session.rollback()
        app_logger.log(
            log_type="debug",
            data=f"{notification_type} notification for group {group_id} already queued",
            app_name="core",
            description="create_notification",
        )
        return None
    notification_id = notification.id
    if held and group_id and notification_id:
        try:
            from .manual_policy import notify_pending_hold_review

            notify_pending_hold_review(db_session, group_id, notification_id,
                                       notification_type, data, flush=use_existing_session)
            if not use_existing_session:
                db_session.commit()
        except Exception as e:
            print(f"[ManualPolicy] review card for held {notification_type} failed: {e}")
    if debug_test:
        await log_to_file(f"Debug test: Created notification for group {group_id}: {notification_id}")
    return notification_id


async def create_player(player_name, account_hash, existing_session=None):
    """Create or reconcile a player using WOM-authoritative identity."""

    use_existing_session = existing_session is not None
    if use_existing_session:
        db_session = existing_session
    else:
        db_session = session

    account_hash = str(account_hash) if account_hash is not None else ""
    if not account_hash or len(account_hash) < 5:
        debug_print("Account hash is too short, aborting")
        return False

    player_name = str(player_name).strip() if player_name is not None else ""
    if not player_name:
        return None

    # Always resolve via WOM first so RSN -> WOM ID is authoritative.
    wom_player, resolved_name, wom_player_id, log_slots = await get_wom_user_cached(player_name)
    if not wom_player or wom_player_id in (None, "", 0):
        debug_print(f"WOM lookup failed for {player_name}; refusing non-authoritative create")
        return None

    try:
        expected_wom_id = int(wom_player_id)
    except (TypeError, ValueError):
        return None

    canonical_name = str(resolved_name or player_name)
    canonical_is_wom = bool(resolved_name)
    wom_total_level = _extract_total_level_from_wom_player(wom_player)
    wom_ehb = _extract_ehb_from_wom_player(wom_player)
    player = db_session.query(Player).filter(Player.wom_id == expected_wom_id).first()
    if not player:
        # Fallback to existing local identity rows and reconcile to authoritative WOM ID.
        player = db_session.query(Player).filter(Player.account_hash == account_hash).first()
    if not player:
        player = db_session.query(Player).filter(
            Player.player_name == player_name, Player.world == "main").first()

    if player is not None:
        old_name = player.player_name
        player, changed = _apply_authoritative_wom_identity(
            db_session,
            player,
            expected_wom_id,
            canonical_name=canonical_name,
            canonical_is_wom=canonical_is_wom,
            total_level=wom_total_level,
            log_slots=log_slots,
            account_hash=account_hash,
            ehb=wom_ehb,
        )
        if changed:
            try:
                db_session.commit()
            except Exception as e:
                db_session.rollback()
                debug_print("Error committing reconciled player row: " + str(e))
                return None

            if (
                old_name
                and normalize_player_display_equivalence(old_name)
                != normalize_player_display_equivalence(player.player_name)
            ):
                notification_data = {
                    "player_name": player.player_name,
                    "player_id": player.player_id,
                    "old_name": old_name,
                }
                if player.user:
                    user = db_session.query(User).filter(User.user_id == player.user_id).first()
                    if user:
                        should_dm_cfg = (
                            db_session.query(UserConfiguration)
                            .filter(
                                UserConfiguration.user_id == user.user_id,
                                UserConfiguration.config_key == "dm_account_changes",
                            )
                            .first()
                        )
                        if should_dm_cfg:
                            should_dm = str(should_dm_cfg.config_value).lower()
                            should_dm = True if should_dm in ("true", "1") else False
                            if should_dm:
                                await create_notification(
                                    "dm_name_change",
                                    player.player_id,
                                    notification_data,
                                    existing_session=db_session if use_existing_session else None,
                                )

                await create_notification(
                    "name_change",
                    player.player_id,
                    notification_data,
                    existing_session=db_session if use_existing_session else None,
                )
    else:
        total_level = wom_total_level

        new_player = Player(
            wom_id=expected_wom_id,
            player_name=canonical_name,
            account_hash=account_hash,
            total_level=total_level,
            log_slots=log_slots if log_slots is not None else 0,
            ehb=wom_ehb,
        )
        db_session.add(new_player)
        try:
            db_session.commit()
        except Exception:
            db_session.rollback()
            player = db_session.query(Player).filter(Player.wom_id == expected_wom_id).first()
            if not player:
                return None
        else:
            player = new_player
            app_logger.log(
                log_type="access",
                data=f"{canonical_name} has been created with ID {new_player.player_id} (hash: {account_hash}) ",
                app_name="core",
                description="create_player",
            )
            _announce_new_player(db_session, new_player)
            notification_data = {
                "player_name": canonical_name,
                "wom_id": expected_wom_id,
                "player_id": new_player.player_id,
                "account_hash": account_hash,
            }
            await create_notification(
                "new_player",
                new_player.player_id,
                notification_data,
                existing_session=db_session if use_existing_session else None,
            )

    player_list[player_name] = player.player_id
    if canonical_name:
        player_list[canonical_name] = player.player_id
    return player


async def try_create_player(bot: interactions.Client, player_name, account_hash):
    account_hash = str(account_hash)
    if not account_hash or len(account_hash) < 5:
        return False
    resolved_name = str(player_name).strip() if player_name is not None else ""
    player = await create_player(resolved_name, account_hash, existing_session=session)
    if not player:
        return None

    normalized_old = normalize_player_display_equivalence(resolved_name)
    normalized_new = normalize_player_display_equivalence(player.player_name or "")
    if normalized_old and normalized_new and normalized_old != normalized_new:
        old_name = resolved_name
        new_name = player.player_name
        if player.user:
            user: User = player.user
            user_discord_id = user.discord_id
            if user_discord_id:
                try:
                    user = await bot.fetch_user(user_id=user_discord_id)
                    if user:
                        embed = interactions.Embed(
                            title="Name change detected:",
                            description=f"Your account, {old_name}, has changed names to {new_name}.",
                            color="#00f0f0",
                        )
                        embed.add_field(
                            name="Is this a mistake?",
                            value="Reach out in [our discord](https://discord.gg/droptracker)",
                        )
                        embed.set_footer(global_footer)
                        await user.send(f"Hey, <@{user.discord_id}>", embed=embed)
                except Exception as e:
                    debug_print("Couldn't DM the user on a name change:" + str(e))
        from utils.messages import name_change_message

        await name_change_message(bot, new_name, player.player_id, old_name)

    player_list[resolved_name] = player.player_id
    if player.player_name:
        player_list[player.player_name] = player.player_id
    return player


async def log_to_file(data):
    file_path = "data/logs/debug_test.log"
    try:
        with open(file_path, "a") as file:
            file.write(data + "\n")
    except Exception as e:
        debug_print("Couldn't log to file: " + str(e))
        app_logger.log(log_type="error", data=f"Couldn't log to file: {e}", app_name="core", description="log_to_file")




def reraise_if_session_broken(exc: BaseException) -> None:
    """Re-raise `exc` when it means the session can no longer be committed.

    The submission processors wrap their optional side-effects (KC milestones
    and friends) in ``except Exception`` so that a failure there "must never
    cost the drop itself". That is right for a *logic* fault in the helper —
    an unknown boss, a missing config — where the session is still clean and
    the row commits normally.

    It is exactly wrong for an *infrastructure* fault. 2026-08-30: MariaDB
    timed out mid-check (``OperationalError`` 2013), the handler swallowed it,
    and the session was left needing a rollback. The next statement — the
    processor's own ``session.commit()`` — then raised ``PendingRollbackError``,
    which subclasses ``InvalidRequestError`` rather than ``DBAPIError``, so
    ``workers.webhook_consumer._is_retryable`` read it as poison and
    dead-lettered the envelope on its FIRST failure with no retries. A
    transient blip became permanent loss: 27 envelopes / 42 submissions.

    Swallowing cannot help in that case anyway — the transaction is already
    dead, so the row was never going to commit. Re-raising lets the original,
    correctly-classified error reach the consumer and take its normal retries.
    """
    try:
        from sqlalchemy.exc import (
            DBAPIError, InterfaceError, OperationalError, PendingRollbackError,
            TimeoutError as SATimeoutError,
        )
    except ImportError:
        return

    if isinstance(exc, (OperationalError, InterfaceError, SATimeoutError,
                        PendingRollbackError)):
        raise exc
    if isinstance(exc, DBAPIError) and getattr(exc, "connection_invalidated", False):
        raise exc
