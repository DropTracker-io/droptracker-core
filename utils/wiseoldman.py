import os
import asyncio
import functools
import json
import logging
import time
from dotenv import load_dotenv
from db import Player, session, models

import wom
from wom import Err, Result
from utils.format import better_spelling, normalize_player_display_equivalence
from utils.redis import redis_client
from typing import Optional, Dict, Any, List, Tuple
load_dotenv()

logger = logging.getLogger("utils.wiseoldman")
logger.setLevel(logging.INFO)

# The API server runs 6 hypercorn worker processes (see droptracker-api.service),
# plus the Discord bot and assorted scripts, all importing this module independently.
# A per-process rate limiter / cache (the old approach) gives each of those processes
# its own independent budget, so the *effective* combined rate to WOM was N times
# what's configured here. Backing the limiter and the player/group caches with Redis
# makes them a single shared budget/cache across every process on the box.
WOM_RATE_LIMIT_REQUESTS = int(os.getenv("WOM_RATE_LIMIT_REQUESTS", "100"))
WOM_RATE_LIMIT_PERIOD_SECONDS = float(os.getenv("WOM_RATE_LIMIT_PERIOD_SECONDS", "65"))
# If the next free slot is further away than this, callers do NOT queue: the
# lookup fails fast and the caller falls back to its WOM-unavailable path.
# Without this bound, sustained demand above the rate limit builds an unbounded
# FIFO of sleeping coroutines (observed: submission handlers stuck 7+ hours).
WOM_RATE_LIMIT_MAX_WAIT_SECONDS = float(os.getenv("WOM_RATE_LIMIT_MAX_WAIT_SECONDS", "15"))
_WOM_RATE_LIMIT_KEY = "wom:rate:next_slot"
_WOM_RATE_LIMIT_LUA = """
local key = KEYS[1]
local now = tonumber(ARGV[1])
local interval = tonumber(ARGV[2])
local max_wait = tonumber(ARGV[3])
local next_slot = tonumber(redis.call('GET', key))
if not next_slot or next_slot < now then
    next_slot = now
end
if next_slot - now > max_wait then
    return '-1'
end
redis.call('SET', key, tostring(next_slot + interval), 'PX', math.ceil((next_slot + interval - now) * 1000) + 1000)
return tostring(next_slot)
"""


#: Last time we said why WOM calls are being declined, and how many we swallowed
#: since. The player-updates loop asks continuously, so an unthrottled log line
#: here would be the loudest thing in the journal on a dev box.
_blocked_wom_log = {"ts": 0.0, "count": 0}
_BLOCKED_WOM_LOG_INTERVAL = 300.0


def _log_blocked_wom(reason: str) -> None:
    _blocked_wom_log["count"] += 1
    now = time.time()
    if now - _blocked_wom_log["ts"] < _BLOCKED_WOM_LOG_INTERVAL:
        return
    logger.info(
        "WOM calls declined (%s); %d skipped since the last note",
        reason, _blocked_wom_log["count"],
    )
    _blocked_wom_log["ts"] = now
    _blocked_wom_log["count"] = 0


class _SharedRateLimiter:
    """Distributed leaky-bucket limiter backed by Redis.

    Every process that talks to WOM reserves the next available time slot via
    a single atomic Redis command, so the whole application shares one request
    budget instead of each process enforcing its own.
    """

    def __init__(self, requests: int, period_seconds: float, max_wait_seconds: float):
        self._interval = period_seconds / requests
        self._max_wait = max_wait_seconds

    async def wait(self) -> bool:
        """Reserve a slot and sleep until it arrives.

        Returns False (without sleeping or consuming budget) when the backlog
        already exceeds max_wait -- the caller should skip the WOM call.

        Also returns False when this instance is not permitted to talk to WOM at
        all. Every one of this method's callers already treats False as "skip
        the call" and has a fallback for it, which is why the policy lives here
        rather than at 17 call sites where a new one could forget it.
        """
        # Checked BEFORE the Redis reservation below, which deliberately fails
        # OPEN ("proceeding unthrottled") on a Redis error. On a dev box that
        # would mean an unthrottled dev instance calling WOM -- precisely the
        # outcome this is here to prevent.
        from utils.external_calls import external_apis_allowed
        from utils.mirror_context import is_mirrored_submission

        if not external_apis_allowed():
            _log_blocked_wom("dev instance and DEV_ALLOW_EXTERNAL_APIS is not set")
            return False
        if is_mirrored_submission():
            # Holds even when a dev box has opted in: mirrored traffic arrives
            # at production rates, which is the volume problem itself.
            _log_blocked_wom("mirrored production traffic does not spend WOM quota")
            return False

        now = time.time()
        try:
            reserved = float(
                redis_client.client.eval(
                    _WOM_RATE_LIMIT_LUA, 1, _WOM_RATE_LIMIT_KEY,
                    now, self._interval, self._max_wait,
                )
            )
        except Exception as e:
            logger.warning("WOM shared rate limiter unavailable (%s); proceeding unthrottled", e)
            return True
        if reserved < 0:
            logger.warning("WOM rate limit backlog exceeds %.0fs; skipping call", self._max_wait)
            return False
        delay = reserved - now
        if delay > 0:
            await asyncio.sleep(delay)
        return True


limiter = _SharedRateLimiter(
    WOM_RATE_LIMIT_REQUESTS, WOM_RATE_LIMIT_PERIOD_SECONDS, WOM_RATE_LIMIT_MAX_WAIT_SECONDS
)

# Fetch the WOM_API_KEY from environment variables
WOM_API_KEY = os.getenv("WOM_API_KEY")

# Initialize the WOM Client with API key and user agent
client = wom.Client(
    WOM_API_KEY,
    user_agent="@joelhalen"
)

PLAYER_CACHE_TTL = int(os.getenv("WOM_PLAYER_CACHE_TTL", "900"))
PLAYER_FAIL_CACHE_TTL = int(os.getenv("WOM_PLAYER_FAIL_CACHE_TTL", "300"))
GROUP_CACHE_TTL = int(os.getenv("WOM_GROUP_CACHE_TTL", "900"))
# How long a lookup waits on update_player. WOM saves the scrape within a second
# or two but can take minutes to answer: 125s and then a non-JSON error page for
# "Le Baronator" (2026-09-13), with a webhook-consumer worker held the whole time
# (the wom client sets no timeout, so aiohttp's 5-minute default applies). The
# scrape still lands when we stop waiting, so the next lookup after the fail
# cache finds a real record through get_details.
WOM_UPDATE_TIMEOUT_SECONDS = float(os.getenv("WOM_UPDATE_TIMEOUT_SECONDS", "20"))

# Player/group lookup caches also live in Redis (see _SharedRateLimiter docstring above)
# so a cache hit in one API worker is a cache hit for all of them.
# Version the identity cache keys. _get_cached_player is consulted BEFORE any
# WOM call, so a guard added to the fetch path (see _is_degenerate_wom_player)
# is silently defeated for the full cache TTL by entries written by the previous
# build — which is exactly what happened on deploy: the placeholder record for
# "unknown" kept being served from `wom:player:unknown` and kept breaking auth
# after the fix was live. Bump this suffix whenever a change alters what counts
# as an acceptable identity, so the new rules are applied from the first lookup
# rather than after the last stale entry expires.
_REDIS_PLAYER_PREFIX = "wom:player:v3:"
_REDIS_PLAYER_FAIL_PREFIX = "wom:player:v3:fail:"
_REDIS_GROUP_PREFIX = "wom:group:"

# Dead-group backoff. A group whose WOM id 404s (deleted on WOM, or a typo like
# 99999) used to be re-fetched on every member-sync round, ~16x/day forever:
# 29 dead ids were ~800 of WOM's daily 404s from us (WOM flagged it 2026-11-07).
# Each consecutive 404 doubles the wait from BASE up to MAX; any successful
# fetch (including the user-initiated check_group_by_id) clears it.
_REDIS_GROUP_404_PREFIX = "wom:group404:"
GROUP_404_BACKOFF_BASE = int(os.getenv("WOM_GROUP_404_BACKOFF_BASE", "21600"))
GROUP_404_BACKOFF_MAX = int(os.getenv("WOM_GROUP_404_BACKOFF_MAX", "604800"))


def _group_404_backoff(streak: int) -> int:
    """Seconds to wait after the ``streak``-th consecutive 404."""
    return min(GROUP_404_BACKOFF_BASE * (2 ** max(streak - 1, 0)), GROUP_404_BACKOFF_MAX)


def _group_in_404_backoff(wom_group_id) -> bool:
    try:
        raw = redis_client.client.get(_REDIS_GROUP_404_PREFIX + str(wom_group_id))
        if raw is None:
            return False
        _streak, retry_at = (int(x) for x in json.loads(raw))
        return time.time() < retry_at
    except Exception as e:
        logger.debug("WOM group 404 backoff read failed for %s: %s", wom_group_id, e)
        return False


def _record_group_404(wom_group_id) -> int:
    """Bump the consecutive-404 streak; returns the backoff applied (seconds)."""
    key = _REDIS_GROUP_404_PREFIX + str(wom_group_id)
    try:
        raw = redis_client.client.get(key)
        streak = int(json.loads(raw)[0]) + 1 if raw is not None else 1
        wait = _group_404_backoff(streak)
        # Keep the streak well past the retry time so the next 404 doubles it.
        redis_client.client.setex(key, GROUP_404_BACKOFF_MAX * 2,
                                  json.dumps([streak, int(time.time()) + wait]))
        logger.info("WOM group %s not found (404 #%d); backing off %ds",
                    wom_group_id, streak, wait)
        return wait
    except Exception as e:
        logger.debug("WOM group 404 backoff write failed for %s: %s", wom_group_id, e)
        return 0


def _clear_group_404(wom_group_id) -> None:
    try:
        redis_client.client.delete(_REDIS_GROUP_404_PREFIX + str(wom_group_id))
    except Exception as e:
        logger.debug("WOM group 404 backoff clear failed for %s: %s", wom_group_id, e)


def _is_not_found(result) -> bool:
    try:
        return getattr(result.unwrap_err(), "status", None) == 404
    except Exception:
        return False

# Stores the WOM-reported total member_count per group (populated during API calls).
# Used by _sync_group_from_wom to detect incomplete API responses before removing members.
# This one stays in-process: it's only read within the same request that populates it
# (update_group_members runs in the single-process Discord bot, not the API workers).
_group_member_count: Dict[int, int] = {}
# WOM's createdAt per member (wom player id) from the last roster fetch, for
# db.member_join_dates: the sync moves our join dates back where WOM's are older.
_group_member_joined: Dict[int, Dict[int, object]] = {}


def _extract_group_metadata(details: Any) -> Tuple[Optional[str], Optional[int]]:
    """
    Normalize group metadata across WOM response shapes.

    Depending on wom.py version, group details may be exposed either directly on the
    returned object (`details.name`, `details.member_count`) or nested under a
    `details.group` object (`details.group.name`, `details.group.member_count`).
    """
    nested_group = getattr(details, "group", None)
    group_name = getattr(nested_group, "name", None)
    member_count = getattr(nested_group, "member_count", None)

    if group_name is None:
        group_name = getattr(details, "name", None)
    if member_count is None:
        member_count = getattr(details, "member_count", None)

    try:
        member_count = int(member_count) if member_count is not None else None
    except (TypeError, ValueError):
        member_count = None

    return group_name, member_count

async def _get_cached_player(cache_key: str, force_refresh: bool) -> Optional[Tuple]:
    if force_refresh:
        return None
    normalized = cache_key.strip().lower()
    try:
        raw = redis_client.client.get(_REDIS_PLAYER_PREFIX + normalized)
        if raw is not None:
            return tuple(json.loads(raw))
        raw_fail = redis_client.client.get(_REDIS_PLAYER_FAIL_PREFIX + normalized)
        if raw_fail is not None:
            return (None, None, None, -1)
    except Exception as e:
        logger.debug("WOM player cache read failed for %s: %s", normalized, e)
    return None


async def _store_player_cache(cache_key: str, value: Tuple, success: bool):
    normalized = cache_key.strip().lower()
    try:
        if success:
            redis_client.client.setex(
                _REDIS_PLAYER_PREFIX + normalized, PLAYER_CACHE_TTL, json.dumps(list(value))
            )
            redis_client.client.delete(_REDIS_PLAYER_FAIL_PREFIX + normalized)
        else:
            redis_client.client.setex(_REDIS_PLAYER_FAIL_PREFIX + normalized, PLAYER_FAIL_CACHE_TTL, "1")
    except Exception as e:
        logger.debug("WOM player cache write failed for %s: %s", normalized, e)


async def _get_cached_group(wom_group_id: int, force_refresh: bool) -> Optional[List[int]]:
    if force_refresh:
        return None
    try:
        raw = redis_client.client.get(_REDIS_GROUP_PREFIX + str(wom_group_id))
        if raw is not None:
            return json.loads(raw)
    except Exception as e:
        logger.debug("WOM group cache read failed for %s: %s", wom_group_id, e)
    return None


async def _store_group_cache(wom_group_id: int, value: List[int]):
    try:
        redis_client.client.setex(_REDIS_GROUP_PREFIX + str(wom_group_id), GROUP_CACHE_TTL, json.dumps(value))
    except Exception as e:
        logger.debug("WOM group cache write failed for %s: %s", wom_group_id, e)


def _extract_log_slots(player) -> int:
    """Read the collection-log slot count out of a WOM player detail object."""
    snapshot = getattr(player, "latest_snapshot", None)
    if not snapshot:
        return -1
    snapshot_data = getattr(snapshot, "data", None)
    if not snapshot_data:
        return 0
    activities = getattr(snapshot_data, "activities", {})
    for activity_name, activity_obj in activities.items():
        if str(activity_name).split(".")[-1].lower() == "collections_logged":
            return getattr(activity_obj, "score", -1)
    return 0


def _total_level_from_raw_player(player) -> int:
    try:
        overall = player.latest_snapshot.data.skills.get("overall")
        return int(overall.level)
    except Exception:
        return 0


def _display_name_from_raw_player(player):
    r"""The in-game spelling of a WOM player's name, or None.

    WOM exposes two names and they are NOT interchangeable. ``username`` is its
    *standardized* key -- ``.replace(/[-_\s]/g, ' ').trim().toLowerCase()`` in
    WOM's own ``standardizeUsername`` -- so it is always lowercase and always
    space-folded. ``displayName`` is what the account is actually called in
    game ("DEADCLlCK", "94 Fable 92", "Zuk-My-Feet").

    We stored ``username`` for years (ticket #441), so ~900 of the ~3.4k rows we
    can cross-check against a plugin-submitted spelling carry an all-lowercase,
    separator-folded name -- purely cosmetic, but visible on every board, embed
    and profile. Nothing could repair it afterwards either: every writer gated
    its update on a case-folded comparison, so the correct spelling was
    recognised as "the same name" and dropped. Prefer displayName, and keep
    username as the fallback so a payload without one still yields a name.
    """
    for attr in ("display_name", "username"):
        value = getattr(player, attr, None)
        if value:
            text = str(value).strip()
            if text:
                return text
    return None


def _ehb_from_raw_player(player):
    """Top-level efficient-hours-bossed off a WOM player detail object, or
    None when absent/garbage (None = unknown, distinct from a real 0.0)."""
    try:
        ehb = getattr(player, "ehb", None)
        return round(float(ehb), 2) if ehb is not None else None
    except (TypeError, ValueError):
        return None


def _is_degenerate_wom_player(player) -> bool:
    """True when a WOM record carries no usable identity and must never be adopted.

    WOM hands out placeholder rows for names it has registered but never
    successfully scraped: 0 exp, combat 3, ``type`` "unknown", and — the
    reliable tell — no ``last_changed_at`` at all, because nothing has ever
    changed. Id 796802 is one of these and its ``displayName`` is the literal
    string "unknown".

    Treating such a record as authoritative is not a cosmetic problem, it
    destroys an account's identity. On 2026-07-27 one was adopted by a real,
    plugin-authed row: the row was renamed to "unknown" and repinned to 796802,
    which (a) stopped the clan roster ever matching it by id, so a wom_temp stub
    was minted and absorbed its clans and its bingo signup, and (b) made the
    submitted RSN resolve to that stub, so ``check_auth`` saw a temp hash whose
    real twin already held the submitted account hash and refused every
    submission. ~3 weeks of drops, clogs, CAs and PBs were discarded in silence.

    A real tracked account always has exp > 0 (starting stats alone are ~1154),
    so the exp-and-never-changed conjunction cannot misfire on a live account.
    A genuinely new account that WOM has registered but not yet scraped also
    lands here. The record itself is still not usable as an identity anchor,
    but the account may well be real, so ``check_user_by_username`` asks WOM to
    scrape it (``update_player``) and only gives up if that fails or comes back
    empty too. Refusing without asking locked such players out indefinitely.
    """
    # Fail OPEN: only a positively confirmed placeholder is rejected. An
    # unreadable or unexpected shape (WOM library rename, partial payload) must
    # never be mistaken for one — that would strand real accounts, which is the
    # very failure this guard exists to prevent.
    try:
        exp = getattr(player, "exp", None)
        if exp is None or int(exp) > 0:
            return False
    except (TypeError, ValueError):
        return False
    return getattr(player, "last_changed_at", None) is None


def _identity_shim(player) -> dict:
    """The lightweight identity dict cached + returned by check_user_by_*.
    Extending it is backward-compatible: consumers .get() what they know."""
    return {
        "total_level": _total_level_from_raw_player(player),
        "ehb": _ehb_from_raw_player(player),
        # When WOM last got an answer from the hiscores for this record's
        # name (epoch seconds, None if never): proof the name was held then.
        "updated_at": _epoch_or_none(getattr(player, "updated_at", None)),
    }


def _epoch_or_none(value):
    try:
        if value is None:
            return None
        if value.tzinfo is None:
            from datetime import timezone

            value = value.replace(tzinfo=timezone.utc)
        return value.timestamp()
    except Exception:
        return None


def _log_wom_call(action: str, **kwargs):
    if logger.isEnabledFor(logging.INFO):
        logger.info("WOM API call: %s %s", action, kwargs)

async def check_user_by_username(username: str, *, force_refresh: bool = False) -> tuple[Any, str, int, int]:
    """ Check a user in the WiseOldMan database, returning a lightweight identity
        shim (dict with a `total_level` key, or None), their WOM ID, and their
        displayName.
        Returns (identity, player_name, player_wom_id, log_slots)
    """
    # Cached results (success or failure) prevent hammering the API for unchanged data.
    # This cache is shared (Redis) across every process talking to WOM.
    cached = await _get_cached_player(username, force_refresh)
    if cached is not None:
        return cached

    if not await limiter.wait():
        # Budget exhausted: don't fail-cache (the player is fine, we're just
        # throttled); callers fall back to local identity resolution.
        return None, None, None, -1
    await client.start()  # Initialize the client (if required by the `wom` library)
    try:
        _log_wom_call("players.get_details", username=username, force_refresh=force_refresh)
        result = await client.players.get_details(username=username)
        if result.is_ok:
            player = result.unwrap()
            if player is None:
                payload = (None, None, None, -1)
                await _store_player_cache(username, payload, success=False)
                return payload
            if not _is_degenerate_wom_player(player):
                log_slots = _extract_log_slots(player)
                identity = _identity_shim(player)
                payload = (identity, _display_name_from_raw_player(player), player.id, log_slots)
                await _store_player_cache(username, payload, success=True)
                return payload
            # An empty placeholder must never become identity (see
            # _is_degenerate_wom_player), but refusing it outright stranded real
            # players: nothing ever asked WOM to scrape the name again. Our own
            # update_player below mints exactly these records whenever a new
            # account's first scrape fails, so a new player with no local row
            # had every submission discarded until someone refreshed the name
            # on wiseoldman.net by hand (1-19, ticket #434, lost 73; Le
            # Baronator ~950 in five days). Ask WOM to scrape it, as a 404 does;
            # that path refuses a record that still comes back empty, and
            # "unknown" (796802) is not on the hiscores, so it can only fail.
            logger.warning(
                "WOM returned a placeholder record for %r (id=%s, displayName=%r, exp=%s); "
                "requesting a WOM update before trusting it",
                username, getattr(player, "id", None),
                getattr(player, "display_name", None), getattr(player, "exp", None),
            )
        else:
            error = result.unwrap_err()
            status = getattr(error, "status", None)
            if status != 404:
                # Only a genuine "player not found" (or an unscraped placeholder,
                # above) warrants the heavier update_player call, which asks WOM
                # to re-scrape hiscores. Falling back to it on *any* failure --
                # including 429/5xx -- used to double our call volume during
                # exactly the moments WOM was already struggling to keep up with us.
                logger.info("WOM get_details failed for %s (status=%s); not retrying via update_player", username, status)
                payload = (None, None, None, -1)
                await _store_player_cache(username, payload, success=False)
                return payload

        try:
            _log_wom_call("players.update_player", username=username)
            result = await asyncio.wait_for(
                client.players.update_player(username=username),
                timeout=WOM_UPDATE_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            logger.warning(
                "WOM update_player for %r did not answer within %.0fs; treating as a failed lookup "
                "(WOM usually still saves the scrape, so a later lookup can succeed)",
                username, WOM_UPDATE_TIMEOUT_SECONDS,
            )
            payload = (None, None, None, -1)
            await _store_player_cache(username, payload, success=False)
            return payload
        except Exception as e:
            logger.warning("WOM update_player for %r raised: %s", username, e)
            payload = (None, None, None, -1)
            await _store_player_cache(username, payload, success=False)
            return payload

        if not result.is_ok:
            error = result.unwrap_err()
            logger.warning(
                "WOM update_player failed for %r (status=%s, message=%r); treating as a failed lookup",
                username, getattr(error, "status", None), getattr(error, "message", None),
            )
            payload = (None, None, None, -1)
            await _store_player_cache(username, payload, success=False)
            return payload

        player = result.unwrap()
        if player is None:
            print(f"Got empty player object after update for {username}")
            payload = (None, None, None, -1)
            await _store_player_cache(username, payload, success=False)
            return payload

        if _is_degenerate_wom_player(player):
            # A forced re-scrape that still comes back empty is the strongest
            # possible signal that this name has no usable WOM identity yet.
            logger.warning(
                "WOM update_player still returned a placeholder record for %r (id=%s); "
                "treating as a failed lookup",
                username, getattr(player, "id", None),
            )
            payload = (None, None, None, -1)
            await _store_player_cache(username, payload, success=False)
            return payload
        log_slots = _extract_log_slots(player)
        identity = _identity_shim(player)
        payload = (identity, _display_name_from_raw_player(player), str(player.id), log_slots)
        await _store_player_cache(username, payload, success=True)
        return payload
    except Exception as e:
        print(f"Error checking user {username}: {str(e)}")
        payload = (None, None, None, -1)
        await _store_player_cache(username, payload, success=False)
        return payload

async def check_user_by_id(uid: int, *, force_refresh: bool = False):
    """ Check a user in the WiseOldMan database, returning a lightweight identity
        shim (dict with a `total_level` key, or None), their WOM ID, and their
        displayName.
        Returns (identity, player_name, player_wom_id, log_slots)
    """
    cache_key = f"id:{uid}"
    cached = await _get_cached_player(cache_key, force_refresh)
    if cached is not None:
        return cached

    if not await limiter.wait():
        return None, None, None, -1
    await client.start()  # Initialize the client (if required by the `wom` library)

    try:
        _log_wom_call("players.get_details_by_id", player_id=uid, force_refresh=force_refresh)
        result = await client.players.get_details_by_id(player_id=uid)
        if result.is_ok:
            player = result.unwrap()
            if player is None:
                payload = (None, None, None, -1)
                await _store_player_cache(cache_key, payload, success=False)
                return payload
            log_slots = _extract_log_slots(player)
            identity = _identity_shim(player)
            payload = (identity, _display_name_from_raw_player(player), str(player.id), log_slots)
            await _store_player_cache(cache_key, payload, success=True)
            await _store_player_cache(player.username, payload, success=True)
            return payload
        else:
            # Handle the case where the request failed
            payload = (None, None, None, -1)
            await _store_player_cache(cache_key, payload, success=False)
            return payload
    except Exception as e:
        print(f"Error checking user by id {uid}: {str(e)}")
        return None, None, None, -1

_REDIS_WOM_ID_STATUS_PREFIX = "wom:id_status:v1:"
_WOM_ID_STATUS_TTL = {"alive": 6 * 3600, "gone": 24 * 3600}


async def wom_id_status(uid) -> str:
    """Whether a stored WOM player id still names a live record.

    Returns ``"alive"``, ``"gone"`` or ``"unknown"``. ``"gone"`` is only ever a
    positive answer from WOM: a 404 (WOM archives the record that held a name when
    it approves another account's change to that name) or the empty placeholder
    record ``_is_degenerate_wom_player`` describes. Anything else -- a timeout, a
    5xx, the rate limiter saying no, an unexpected payload -- is ``"unknown"``, so
    a caller deciding whether to abandon an id can treat only a confirmed answer
    as permission. Cached in Redis (``unknown`` is not cached).
    """
    try:
        uid = int(uid)
    except (TypeError, ValueError):
        return "unknown"
    key = f"{_REDIS_WOM_ID_STATUS_PREFIX}{uid}"
    try:
        cached = redis_client.client.get(key)
        if cached is not None:
            cached = cached.decode() if isinstance(cached, bytes) else str(cached)
            if cached in _WOM_ID_STATUS_TTL:
                return cached
    except Exception as e:
        logger.debug("WOM id-status cache read failed for %s: %s", uid, e)

    if not await limiter.wait():
        return "unknown"
    try:
        await client.start()
        _log_wom_call("players.get_details_by_id", player_id=uid, purpose="id_status")
        result = await client.players.get_details_by_id(player_id=uid)
        if result.is_ok:
            player = result.unwrap()
            if player is None:
                return "unknown"
            status = "gone" if _is_degenerate_wom_player(player) else "alive"
        elif _is_not_found(result):
            status = "gone"
        else:
            return "unknown"
    except Exception as e:
        logger.debug("WOM id-status lookup failed for %s: %s", uid, e)
        return "unknown"
    try:
        redis_client.client.setex(key, _WOM_ID_STATUS_TTL[status], status)
    except Exception as e:
        logger.debug("WOM id-status cache write failed for %s: %s", uid, e)
    return status


async def check_group_by_id(wom_group_id: int, *, force_refresh: bool = False):
    """ Searches for a group on WiseOldMan by a passed group ID 
        Returns group_name, member_count and members (list)    
    """
    wom_id = str(wom_group_id)
    if not await limiter.wait():
        return None, None, None
    await client.start()
    try:
        _log_wom_call("groups.get_details", id=wom_id, force_refresh=force_refresh)
        result = await client.groups.get_details(id=wom_id)
        if result.is_ok:
            details = result.unwrap()
            members = details.memberships
            group_name, member_count = _extract_group_metadata(details)
            member_ids = [member.player_id for member in members]
            await _store_group_cache(wom_group_id, member_ids)
            # Someone just (re)linked or checked this id and it exists: let the
            # member sync pick it up right away instead of waiting out a backoff.
            _clear_group_404(wom_group_id)
            return group_name, member_count, members
        else:
            return None, None, None
    finally:
        pass

def _autoclean_scoped_session_async(fn):
    """Async analogue of ``services.points._autoclean_scoped_session``.

    ``fetch_group_members`` falls back to the module-level *scoped* session
    (``models.session``) when the caller passes no session. Its reads autobegin
    a transaction that several code paths never commit or roll back, so the
    scoped session keeps its connection checked out with an idle read
    transaction — the 2026-07-15 idle-transaction leak, here in the bot /
    player-updates / intake processes (webapi already has a request teardown).

    When the caller owns the session (passes ``session_to_use=...``) we touch
    nothing; cleanup is theirs. When we fell back to the scoped session we
    ``rollback()`` it in a ``finally``: that ends the idle transaction and
    returns the connection to the pool. We roll back rather than
    ``Session.remove()`` on purpose — callers such as
    ``db.ops._sync_group_from_wom`` share this same scoped session and keep live
    ORM objects across the call, then read relationships on them afterwards
    (e.g. ``group.players``); ``remove()`` would detach those objects and raise
    ``DetachedInstanceError``, while ``rollback()`` releases the connection
    without detaching. Any writes made above (name corrections, provisioned
    players) are committed inline before this runs, so the trailing rollback
    only clears the leftover read transaction.
    """
    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        # ``session_to_use`` is the 2nd positional parameter; the call owns the
        # scoped session only when no session was supplied by either route.
        supplied = args[1] if len(args) >= 2 else kwargs.get("session_to_use", None)
        if supplied is not None:
            return await fn(*args, **kwargs)
        try:
            return await fn(*args, **kwargs)
        finally:
            try:
                models.session.rollback()
            except Exception:
                pass
    return wrapper


@_autoclean_scoped_session_async
async def fetch_group_members(
    wom_group_id: int,
    session_to_use = None,
    *,
    force_refresh: bool = False,
    use_cache: bool = True,
    provision_missing: bool = False,
):
    """
    Returns a list of WiseOldMan Player IDs
    for members of a specified group
    """
    #print("Fetching group members for ID:", wom_group_id)
    user_list = []
    if session_to_use is not None:
        session = session_to_use
    else:
        session = models.session
    
    if not force_refresh:
        # Attempt to satisfy from local database first
        db_session = session_to_use or models.session
        try:
            group_obj = (
                db_session.query(models.Group)
                .filter(models.Group.wom_id == wom_group_id)
                .first()
            )
            if group_obj:
                local_members = (
                    db_session.query(models.Player.wom_id)
                    .join(
                        models.user_group_association,
                        (models.user_group_association.c.player_id == models.Player.player_id),
                    )
                    .filter(
                        models.user_group_association.c.group_id == group_obj.group_id,
                        models.Player.wom_id != None,
                    )
                    .all()
                )
                if local_members:
                    return [member.wom_id for member in local_members if member.wom_id is not None]
        except Exception as db_ex:
            logger.debug("Local member lookup failed for WOM group %s: %s", wom_group_id, db_ex)
    if wom_group_id == 1:
        # Fetch all player WOM IDs from the database directly
        players = session.query(Player.wom_id).all()
        # Unpack the list of tuples returned by SQLAlchemy
        user_list = [player.wom_id for player in players] 
        return user_list
    cached = await _get_cached_group(wom_group_id, force_refresh or not use_cache)
    if cached is not None:
        return cached
    if _group_in_404_backoff(wom_group_id):
        return []
    if not await limiter.wait():
        return []
    await client.start()
    try:
        _log_wom_call("groups.get_details", id=wom_group_id, force_refresh=force_refresh)
        result = await client.groups.get_details(wom_group_id)
        if not result.is_ok and _is_not_found(result):
            _record_group_404(wom_group_id)
            return []
        if result.is_ok:
            _clear_group_404(wom_group_id)
            details = result.unwrap()
            members = details.memberships
            # Store the WOM-reported expected member count so _sync_group_from_wom
            # can detect and refuse to act on incomplete API responses.
            group_name, wom_expected_count = _extract_group_metadata(details)
            if wom_expected_count is not None:
                _group_member_count[wom_group_id] = wom_expected_count
            _group_member_joined[wom_group_id] = {
                m.player_id: getattr(m, "created_at", None) for m in members}
            name = group_name
            #print(f"Group name: {name}")
            ehb_updates = 0
            # WOM's group roles are the OSRS clan rank list, and each membership
            # already carries one — the clan chat bridge renders it as a rank
            # emoji because the plugin's relay doesn't send a rank of its own.
            rank_map = {}
            # Same idea for the account-type badge: WOM's player type rides on
            # every membership too (the bridge's fallback for clanmates whose
            # mode no plugin has reported).
            type_map = {}
            roster_names = []
            roster_players = {m.player_id: getattr(m, "player", None) for m in members}
            for member in members:
                player_obj = getattr(member, "player", None)
                player_name = getattr(player_obj, "display_name", None)
                if player_name:
                    roster_names.append(player_name)
                member_wom_id = member.player_id
                member_role = getattr(member, "role", None)
                if player_name and member_role is not None:
                    rank_map[player_name] = getattr(member_role, "value", member_role)
                player_type = getattr(player_obj, "type", None)
                if player_name and player_type is not None:
                    type_map[player_name] = getattr(player_type, "value", player_type)
                existing_player = session.query(Player).filter(Player.wom_id == member_wom_id).first()
                if existing_player is not None and _is_wom_import_stub(existing_player):
                    # A stub is holding an id that belongs to a real, plugin-authed
                    # row. Hand it back before the membership pass runs, or every
                    # clan on this roster attaches to the stub (see the docstring).
                    healed = _heal_stub_onto_real_twin(
                        session, existing_player, player_name, member_wom_id)
                    if healed is not None:
                        existing_player = healed
                if existing_player:
                    # Every membership carries a full WOM player object, so this
                    # already-paid-for hourly call refreshes EHB for the whole
                    # clan at no extra API cost (previously discarded). None is
                    # "unknown" and never overwrites a stored value; the write is
                    # left pending and committed once after the loop.
                    member_ehb = _ehb_from_raw_player(player_obj)
                    if member_ehb is not None and (
                        existing_player.ehb is None
                        or float(existing_player.ehb) != member_ehb
                    ):
                        existing_player.ehb = member_ehb
                        ehb_updates += 1

                    # player_name here is WOM's displayName -- the account's real
                    # in-game spelling -- so it is authoritative for case AND
                    # separators. This used to be gated on
                    # normalize_player_display_equivalence, which lowercases and
                    # folds separators, so the one path that had the correct
                    # spelling in hand every hour discarded it as "the same name"
                    # (ticket #441). Most affected rows are on a linked roster, so
                    # this heals them on the next sync without a backfill.
                    #
                    # One exception: a name this account has already left. The
                    # plugin proves a rename the moment it happens; WOM's record
                    # keeps the old name until its own review approves the
                    # change, and copying that back made rows flip between two
                    # names on every sync (utils/name_changes.py).
                    old_name = existing_player.player_name or ""
                    restored = better_spelling(old_name, player_name, authoritative=True)
                    if restored is not None and _wom_name_is_stale(
                            existing_player, player_name, player_obj):
                        restored = None
                    if restored is not None:
                        print(f"Updated player name for {old_name} to {restored}")
                        existing_player.player_name = restored
                        session.commit()
                    # Ranks are looked up by OUR name for the account, which
                    # can be ahead of WOM's after a rename.
                    if player_name in rank_map and existing_player.player_name:
                        rank_map[existing_player.player_name] = rank_map.pop(player_name)
                else:
                    # No player found by WOM ID. A stale wom_id (e.g. after an RSN change
                    # that created a new WOM identity) would cause the sync to incorrectly
                    # remove a valid group member. Try matching by player name to detect and
                    # correct this before the removal pass runs.
                    player_by_name = None
                    if player_name:
                        # Normalised, ghost-excluding lookup. OSRS names are
                        # space/underscore/hyphen-insensitive, so exact-string
                        # matching missed "lm_Brad" vs "lm Brad" and minted a
                        # duplicate wom_temp twin. Reusing the existing real row
                        # here is what prevents the split-identity bug.
                        player_by_name = _find_real_player_by_normalized_name(session, player_name)
                        own_record = (roster_players.get(player_by_name.wom_id)
                                      if player_by_name is not None else None)
                        if (player_by_name is not None
                                and player_by_name.wom_id != member_wom_id
                                and own_record is not None
                                and _wom_name_is_stale(
                                    player_by_name,
                                    getattr(own_record, "display_name", None), own_record)):
                            # The row's own WOM record is on this roster too,
                            # still under the name the plugin proved it left.
                            # This entry is the second record WOM holds for the
                            # account while the name change waits for approval
                            # (WOM archives it then); moving the row onto it
                            # would orphan the real one.
                            pass
                        elif player_by_name is not None and player_by_name.wom_id != member_wom_id:
                            logger.info(
                                "Correcting stale WOM ID for player '%s': %s -> %s",
                                player_name, player_by_name.wom_id, member_wom_id,
                            )
                            player_by_name.wom_id = member_wom_id
                            try:
                                session.commit()
                            except Exception as commit_err:
                                logger.warning(
                                    "Failed to correct WOM ID for '%s': %s",
                                    player_name, commit_err,
                                )
                                session.rollback()
                    if (player_by_name is None and provision_missing
                            and _name_left_by(player_name, player_obj) is not None):
                        # WOM's stale record of an account we already hold
                        # under its new name: a row for it would be a second
                        # copy of the same member.
                        logger.info(
                            "Not provisioning WOM member '%s' (wom_id=%s): a tracked "
                            "account left that name and WOM has not caught up",
                            player_name, member_wom_id)
                    elif player_by_name is None and provision_missing:
                        # Player has never used the plugin — create a stub with a temporary
                        # account hash so they can be tracked in groups right away.
                        _create_player_from_wom_member(session, member_wom_id, player_name, player_obj)
                user_list.append(member_wom_id)
            if ehb_updates:
                # One commit for the whole clan rather than per member. EHB is a
                # side effect of the membership sync: a failure here must never
                # cost the caller its member list (the add/remove pass depends
                # on it), so it's logged and swallowed.
                try:
                    session.commit()
                    logger.info("Refreshed EHB for %s member(s) of WOM group %s",
                                ehb_updates, wom_group_id)
                except Exception as ehb_err:
                    logger.warning("EHB refresh commit failed for WOM group %s: %s",
                                   wom_group_id, ehb_err)
                    session.rollback()
            if rank_map:
                # Cosmetic, and never worth costing the caller its member list:
                # store_fetched_ranks swallows its own failures.
                from utils.clan_ranks import store_fetched_ranks

                store_fetched_ranks(wom_group_id, rank_map, getattr(details, "updated_at", None))
            if type_map:
                from utils.clan_ranks import store_group_account_types

                store_group_account_types(wom_group_id, type_map)
            # Every member's name, ranked or not: the clanmate check for
            # group-content BotW races (utils.clan_roster). Swallows its own
            # failures, like the two maps above.
            from utils.clan_roster import store_group_roster

            store_group_roster(wom_group_id, roster_names)
            await _store_group_cache(wom_group_id, user_list)
            return user_list
        else:
            return []
    except Exception as e:
        print("Couldn't find WOM group members... Error:", e)
        return []

def _names_by_wom_id(wom_ids) -> Dict[int, str]:
    """Our current name for each tracked WOM player id."""
    from db.models.base import Session as _Session

    s = _Session()
    try:
        rows = s.query(Player.wom_id, Player.player_name).filter(Player.wom_id.in_(list(wom_ids))).all()
        return {int(wom_id): name for wom_id, name in rows if name}
    finally:
        s.rollback()
        s.close()


async def refresh_group_ranks(wom_group_id: int) -> Optional[int]:
    """Re-read only a group's clan ranks: one WOM call, no membership, player
    or Discord writes. Cheap enough for the rank role sync to run between full
    member syncs (services/rank_roles). Returns how many members' ranks
    changed, or None when nothing usable came back (the cache is untouched)."""
    if _group_in_404_backoff(wom_group_id) or not await limiter.wait():
        return None
    await client.start()
    _log_wom_call("groups.get_details", id=wom_group_id, ranks_only=True)
    result = await client.groups.get_details(wom_group_id)
    if not result.is_ok:
        if _is_not_found(result):
            _record_group_404(wom_group_id)
        return None
    details = result.unwrap()
    members = details.memberships or []
    _, expected = _extract_group_metadata(details)
    if not members or (expected is not None and len(members) < expected):
        return None  # a short list would read as people losing their rank
    try:
        names = await asyncio.to_thread(_names_by_wom_id, [m.player_id for m in members])
    except Exception as e:
        # Without our names a renamed member would look unranked.
        logger.warning("Rank refresh for WOM group %s: name lookup failed: %s", wom_group_id, e)
        return None
    ranks = {}
    for member in members:
        name = names.get(member.player_id) or getattr(getattr(member, "player", None), "display_name", None)
        role = getattr(member, "role", None)
        if name and role is not None:
            ranks[name] = getattr(role, "value", role)
    from utils.clan_ranks import store_fetched_ranks

    return store_fetched_ranks(wom_group_id, ranks, getattr(details, "updated_at", None))


def _wom_name_is_stale(player, wom_name, player_obj) -> bool:
    """Whether WOM's name for this row is one the plugin has proven it left
    (utils/name_changes.py). Any failure answers False: WOM wins, as before."""
    try:
        from utils.name_changes import wom_name_is_stale

        return wom_name_is_stale(player, wom_name, getattr(player_obj, "updated_at", None))
    except Exception:
        return False


def _name_left_by(wom_name, player_obj):
    """The player that left ``wom_name`` by a plugin-proven rename WOM has not
    caught up with, or None."""
    try:
        from utils.name_changes import name_left_by

        return name_left_by(wom_name, getattr(player_obj, "updated_at", None))
    except Exception:
        return None


def _find_real_player_by_normalized_name(db_session, player_name: Optional[str]) -> Optional[Player]:
    """Return the single non-ghost Player whose display name is OSRS-equivalent
    to ``player_name`` (space/underscore/hyphen- and case-insensitive), or None.

    OSRS treats spaces, underscores and hyphens as equivalent in display names,
    so "lm_Brad" and "lm Brad" are the same account. WOM-import stubs
    (account_hash ``wom_temp_*``) are excluded so we only ever reuse a real,
    plugin-authed identity. Returns None unless EXACTLY ONE non-ghost row
    matches, so a recycled RSN shared by two different accounts is never
    silently collapsed onto the wrong one.
    """
    if not player_name:
        return None
    target = normalize_player_display_equivalence(player_name)
    # Cheap candidate net: exact plus space/underscore/hyphen swaps. The
    # authoritative equivalence check is done in Python below.
    variants = {player_name}
    for a in (" ", "_", "-"):
        for b in (" ", "_", "-"):
            variants.add(player_name.replace(a, b))
    candidates = (
        db_session.query(Player)
        .filter(Player.player_name.in_(list(variants)))
        .all()
    )
    real_matches = [
        p for p in candidates
        if normalize_player_display_equivalence(p.player_name or "") == target
        and not str(p.account_hash or "").startswith("wom_temp_")
    ]
    return real_matches[0] if len(real_matches) == 1 else None


def _is_wom_import_stub(player) -> bool:
    """True for a WOM-roster stub row (temporary ``wom_temp_*`` account hash)."""
    return str(getattr(player, "account_hash", "") or "").startswith("wom_temp_")


def _heal_stub_onto_real_twin(db_session, stub, player_name: Optional[str],
                              member_wom_id: int) -> Optional[Player]:
    """Hand a WOM-import stub's id back to the real row that shares its name.

    Group membership attaches by ``players.wom_id`` (``db/ops.py``
    ``sync_group_from_wom`` selects members with ``Player.wom_id.in_(...)``), so
    whichever row holds the id collects the clans. When a stub holds it while the
    real, plugin-authed account exists under a *different* id, every clan on the
    roster lands on the stub — and the real row, the one the player's DropTracker
    account is linked to and the one event sign-up resolves, is left out of them.

    The create-time guard in ``_create_player_from_wom_member`` cannot repair this:
    once the stub exists it matches by ``wom_id`` first and is treated as canonical
    forever, so the split is permanent and keeps widening with each sync. Moving the
    id puts the real row back on the id-match fast path.

    Deliberately narrow: this frees and transfers the id and nothing else. The
    stub's own rows (drops, completions, memberships) need the 46-table
    reassignment in ``scripts/merge_ghost_players.py``; migrating them from a
    background sync is not safe. The stub is left inert with a NULL ``wom_id`` and
    logged at WARNING so the leftover pair is easy to find and clean up.

    Returns the real row when the id was transferred, else None.

    Recycled-RSN caveat: a name freed and taken by someone else would move the id
    onto the previous owner's row. ``_find_real_player_by_normalized_name`` already
    bounds that (unique non-stub match only), and the stale-id correction below
    takes exactly the same bet on the roster being authoritative for who holds a
    name right now.
    """
    real = _find_real_player_by_normalized_name(db_session, player_name)
    if real is None or real.player_id == stub.player_id:
        return None
    try:
        # players.wom_id is UNIQUE — the stub has to release it first.
        stub.wom_id = None
        db_session.flush()
        real.wom_id = member_wom_id
        db_session.commit()
    except Exception as heal_err:
        logger.warning("Failed to move WOM id %s from stub %s to real player %s: %s",
                       member_wom_id, stub.player_id, real.player_id, heal_err)
        db_session.rollback()
        return None
    logger.warning(
        "Healed split identity for '%s': moved wom_id %s from WOM-import stub "
        "player_id=%s to real player_id=%s. The stub still holds its own rows — "
        "merge it with scripts/merge_ghost_players.py.",
        real.player_name, member_wom_id, stub.player_id, real.player_id,
    )
    return real


def _create_player_from_wom_member(db_session, wom_id: int, player_name: Optional[str], player_obj=None) -> Optional[Player]:
    """Create a Player record for a WOM group member with no local account.

    The temporary account hash (wom_temp_<wom_id>) is replaced automatically
    when the player first authenticates via the RuneLite plugin.
    """
    temp_hash = f"wom_temp_{wom_id}"
    existing = db_session.query(Player).filter(Player.account_hash == temp_hash).first()
    if existing:
        return existing
    # Never mint a duplicate stub for an account that already exists under its
    # real (plugin-authed) identity — reuse it so clan memberships attach to the
    # row that actually receives drops rather than to an orphan ghost. Bounded to
    # a unique non-ghost name match so a recycled RSN can't merge two accounts.
    real_twin = _find_real_player_by_normalized_name(db_session, player_name)
    if real_twin is not None:
        logger.info("Reusing existing player '%s' (id=%s) for WOM member wom_id=%s instead of a wom_temp stub",
                    real_twin.player_name, real_twin.player_id, wom_id)
        return real_twin

    total_level = 0
    try:
        if player_obj and getattr(player_obj, "latest_snapshot", None):
            overall = player_obj.latest_snapshot.data.skills.get("overall")
            if overall:
                total_level = overall.level
    except Exception:
        pass

    name = player_name or f"Unknown_{wom_id}"
    new_player = Player(
        wom_id=wom_id,
        player_name=name,
        account_hash=temp_hash,
        total_level=total_level,
        log_slots=0,
        ehb=_ehb_from_raw_player(player_obj),
    )
    db_session.add(new_player)
    try:
        db_session.commit()
        logger.info("Created WOM-imported player '%s' (wom_id=%s) with temporary hash", name, wom_id)
        return new_player
    except Exception as e:
        logger.warning("Failed to create WOM-imported player '%s' (wom_id=%s): %s", name, wom_id, e)
        db_session.rollback()
        return None


async def get_collections_logged(username: str):
    """
    Returns an integer representation of the number of collection 
    log slots a player has unlocked according to WiseOldMan
    """
    if not await limiter.wait():
        return -1
    await client.start()
    _log_wom_call("players.get_details", username=username)
    player_data = await client.players.get_details(username=username)
    if player_data.is_ok:
        details = player_data.unwrap()
        snapshot = getattr(details, "latest_snapshot", None)
        if snapshot:
            snapshot_data = getattr(snapshot, "data", None)
        else:
            return -1
        if snapshot_data:
            activities = getattr(snapshot_data, "activities", {})
            for activity_name, activity_obj in activities.items():
                activity_name_str = str(activity_name).split(".")[-1].lower()
                score = getattr(activity_obj, "score", -1)
                if activity_name_str == "collections_logged":
                    return score
        else:
            return 0
    else:
        return -1
    
def get_player_total_kills(wom_id: int):
    loop = asyncio.get_event_loop()
    if loop.is_running():
        future = asyncio.run_coroutine_threadsafe(get_player_total_kills(wom_id), loop)
        return future.result()
    else:
        return loop.run_until_complete(get_player_total_kills(wom_id))
    
async def get_player_total_kills(wom_id: int):
    if not await limiter.wait():
        return None
    await client.start()
    _log_wom_call("players.get_details_by_id", player_id=wom_id)
    player_data = await client.players.get_details_by_id(player_id=wom_id)
    if player_data.is_ok:
        details = player_data.unwrap()
        snapshot = getattr(details, "latest_snapshot", None)
        if snapshot is not None:
            snapshot_data = getattr(snapshot, "data", None)
            if snapshot_data is not None:
                bosses = getattr(snapshot_data, "bosses", {})
                for boss_name, boss_obj in bosses.items():
                    kills = getattr(boss_obj, "kills", -1)
                    if kills > 0:
                        return kills

def get_player_boss_kills_sync(username: str, boss_metric: str) -> Optional[int]:
    """
    Synchronous helper to fetch boss kill count by username.
    Returns int kills if available, 0 if boss not found or non-positive, or None on error.
    """
    loop = asyncio.get_event_loop()
    if loop.is_running():
        future = asyncio.run_coroutine_threadsafe(get_player_boss_kills(username, boss_metric), loop)
        return future.result()
    else:
        return loop.run_until_complete(get_player_boss_kills(username, boss_metric))

async def get_player_boss_kills(username: str, boss_metric: str) -> Optional[int]:
    """
    Return the kill count (int) for the specified boss metric for a given username.
    - Returns 0 if the boss is present but has no recorded kills or not found in the snapshot.
    - Returns None if data cannot be retrieved (API error or missing snapshot data).
    """
    if not await limiter.wait():
        return None
    await client.start()
    try:
        _log_wom_call("players.get_details", username=username)
        player_data: Result = await client.players.get_details(username=username)
        return await _extract_boss_kills_from_player_result(player_data, boss_metric)
    except Exception:
        return None

async def get_player_boss_kills_by_id(wom_id: int, boss_metric: str) -> Optional[int]:
    """
    Return the kill count (int) for the specified boss metric for a given WOM player id.
    - Returns 0 if the boss is present but has no recorded kills or not found in the snapshot.
    - Returns None if data cannot be retrieved (API error or missing snapshot data).
    """
    if not await limiter.wait():
        return None
    await client.start()
    try:
        _log_wom_call("players.get_details_by_id", player_id=wom_id)
        player_data: Result = await client.players.get_details_by_id(wom_id)
        return await _extract_boss_kills_from_player_result(player_data, boss_metric)
    except Exception:
        return None

async def _extract_boss_kills_from_player_result(player_data: Result, boss_metric: str) -> Optional[int]:
    """
    Internal helper to normalize boss metric name and extract kills from a player Result.
    Returns int kills, 0 if not found/non-positive, or None if data unavailable.
    """
    normalized_target = (
        boss_metric.strip().lower().replace(" ", "_").replace("-", "_").replace("'", "")
    )
    if not player_data or not getattr(player_data, "is_ok", False):
        return None
    details = player_data.unwrap()
    snapshot = getattr(details, "latest_snapshot", None)
    if not snapshot:
        return None
    snapshot_data = getattr(snapshot, "data", None)
    if not snapshot_data:
        return None
    bosses = getattr(snapshot_data, "bosses", {}) or {}
    # Iterate bosses and match normalized metric key
    for boss_name, boss_obj in bosses.items():
        boss_key = str(boss_name).split(".")[-1].lower()
        if boss_key == normalized_target:
            kills = getattr(boss_obj, "kills", -1)
            try:
                kills_int = int(kills)
            except Exception:
                return 0
            return kills_int if kills_int > 0 else 0
    # If boss key didn't match any entry, return 0 per spec
    return 0

def get_player_metric_sync(username: str, metric_name: str):
    """
    Returns an integer representation of a player's metric according to WiseOldMan
    using the existing event loop
    """
    loop = asyncio.get_event_loop()
    if loop.is_running():
        # Create a future in the running loop
        future = asyncio.run_coroutine_threadsafe(get_player_metric(username, metric_name), loop)
        return future.result()  # This blocks until the result is available
    else:
        # If no loop is running, we can use loop.run_until_complete
        return loop.run_until_complete(get_player_metric(username, metric_name))

async def get_player_metric_by_id(wom_id: int, metric_name: str):
    """
    Returns an integer representation of a player's metric according to WiseOldMan
    """
    if not await limiter.wait():
        return -1
    await client.start()
    _log_wom_call("players.get_details_by_id", player_id=wom_id)
    player_data = await client.players.get_details_by_id(wom_id)
    return await _get_player_metric(player_data, metric_name)

async def _get_player_metric(player_data: Result, metric_name: str):
    metric_name = metric_name.replace(" ", "_").replace("'", "")
    if player_data.is_ok:
        details = player_data.unwrap()
        snapshot = getattr(details, "latest_snapshot", None)
        player_info = {
            "id": getattr(details, "id", None),
            "username": getattr(details, "username", None),
            "display_name": getattr(details, "display_name", None),
            "type": str(getattr(details, "type", None)),
            "build": str(getattr(details, "build", None)),
            "status": str(getattr(details, "status", None)),
            "combat_level": getattr(details, "combat_level", None),
            "exp": getattr(details, "exp", None),
            "ehp": getattr(details, "ehp", None),
            "ehb": getattr(details, "ehb", None),
            "ttm": getattr(details, "ttm", None),
            "tt200m": getattr(details, "tt200m", None),
            "registered_at": str(getattr(details, "registered_at", None)),
            "updated_at": str(getattr(details, "updated_at", None)),
            "last_changed_at": str(getattr(details, "last_changed_at", None))
        }
        if metric_name in player_info:
            return player_info[metric_name]
        skills_data = {}
        snapshot = getattr(details, "latest_snapshot", None)
        if snapshot:
            snapshot_data = getattr(snapshot, "data", None)
            if snapshot_data:
                skills = getattr(snapshot_data, "skills", {})
                for skill_name, skill_obj in skills.items():
                    skill_name_str = str(skill_name).split(".")[-1].lower()
                    skills_data[skill_name_str] = {
                        "level": getattr(skill_obj, "level", 0),
                        "experience": getattr(skill_obj, "experience", 0),
                        "rank": getattr(skill_obj, "rank", 0),
                        "ehp": getattr(skill_obj, "ehp", 0)
                    }
            if metric_name in skills_data:
                return skills_data[metric_name]
        boss_data = {}
        if snapshot and snapshot_data:
            bosses = getattr(snapshot_data, "bosses", {})
            print("Got bosses: " + str(bosses))
            for boss_name, boss_obj in bosses.items():
                kills = getattr(boss_obj, "kills", -1)
                if kills > 0:
                    boss_name_str = str(boss_name).split(".")[-1].lower()
                    boss_data[boss_name_str] = {
                        "kills": kills,
                        "rank": getattr(boss_obj, "rank", 0),
                        "ehb": getattr(boss_obj, "ehb", 0)
                    }
        
        if metric_name.lower() in [boss.lower() for boss in boss_data]:
            boss_data_obj = boss_data[metric_name.lower()]
            return {"kills": boss_data_obj["kills"]}
            # Extract activity data - include all activities
        activity_data = {}
        if snapshot and snapshot_data:
            activities = getattr(snapshot_data, "activities", {})
            for activity_name, activity_obj in activities.items():
                activity_name_str = str(activity_name).split(".")[-1].lower()
                score = getattr(activity_obj, "score", -1)
                activity_data[activity_name_str] = {
                    "score": score,
                    "rank": getattr(activity_obj, "rank", 0)
                }
        if metric_name in activity_data:
            return activity_data[metric_name]
        computed_data = {}
        if snapshot and snapshot_data:
            computed = getattr(snapshot_data, "computed", {})
            for metric_name, metric_obj in computed.items():
                metric_name_str = str(metric_name).split(".")[-1].lower()
                computed_data[metric_name_str] = {
                    "value": getattr(metric_obj, "value", 0),
                    "rank": getattr(metric_obj, "rank", 0)
                }
        if metric_name in computed_data:
            return computed_data[metric_name]
        else:
            return -1
    return -1

async def get_player_metric(username: str, metric_name: str):
    """
    Returns an integer representation of a player's metric according to WiseOldMan
    """
    if not await limiter.wait():
        return -1
    await client.start()
    _log_wom_call("players.get_details", username=username)
    player_data = await client.players.get_details(username=username)
    return await _get_player_metric(player_data, metric_name)

async def get_player_wom_data(username: str):
    """
    Returns a player object from WiseOldMan
    """
    if not await limiter.wait():
        return None
    await client.start()
    _log_wom_call("players.get_details", username=username)
    player_data = await client.players.get_details(username=username)
    return player_data

async def get_player_all_skills(username: str):
    """
    Returns all skills and their experience points for a player according to WiseOldMan
    Returns a dictionary with skill names as keys and experience points as values
    """
    if not await limiter.wait():
        return {}
    await client.start()
    _log_wom_call("players.get_details", username=username)
    player_data = await client.players.get_details(username=username)

    if player_data.is_ok:
        details = player_data.unwrap()
        snapshot = getattr(details, "latest_snapshot", None)
        
        if snapshot:
            snapshot_data = getattr(snapshot, "data", None)
            if snapshot_data:
                skills = getattr(snapshot_data, "skills", {})
                skills_data = []
                
                for skill_name, skill_obj in skills.items():
                    skill_name_str = str(skill_name).split(".")[-1].lower()
                    skills_data.append({
                        f"{skill_name_str}": getattr(skill_obj, "experience", 0)
                    })
                
                return skills_data
    
    return {}

# ---------------------------------------------------------------------------
# Event reconciliation: group bulk endpoints + metric mapping
# ---------------------------------------------------------------------------
# wom.py 1.0.0 predates /bulk-gained and /bulk-hiscores, so these go through
# its custom-route layer and return plain parsed JSON (lists of dicts) rather
# than wom.py model objects.
from wom import routes as _wom_routes

_BULK_GAINED_ROUTE = _wom_routes.Route("GET", "/groups/{}/bulk-gained")
_BULK_HISCORES_ROUTE = _wom_routes.Route("GET", "/groups/{}/bulk-hiscores")
# Competition detail — RAW: the SOTW/BOTW poller and link validator work on
# plain dicts (services/competition_wom.parse_competition), and the shared
# Redis cache stores the JSON as-is. The fork's typed models know the
# multi-metric shape too since 82e6d58, but nothing here needs them. Response:
# {..., metrics: [{metric, weight}], participations: [{player: {...},
# progress: {start, end, gained}, deltas: [{metric, values}], ...}]}.
_COMPETITION_ROUTE = _wom_routes.Route("GET", "/competitions/{}")
# Per-player gains. wom.py does wrap this one, but its model layer decodes
# metric keys as enums (see the fork note above), and the recap harvest wants a
# single float out of one nested key — the raw route is the shorter path.
_PLAYER_GAINED_ROUTE = _wom_routes.Route("GET", "/players/{}/gained")

# Must stay below the reconcile cycle (WOM_RECONCILE_SECONDS) or polls would
# read their own cached previous response; it exists to collapse
# multi-event/same-group fetches and restart bursts.
WOM_BULK_CACHE_TTL = int(os.getenv("WOM_BULK_CACHE_TTL", "240"))
_REDIS_BULK_GAINED_PREFIX = "wom:bulkgained:"
_REDIS_BULK_HISCORES_PREFIX = "wom:bulkhiscores:"
_REDIS_PLAYER_GAINED_PREFIX = "wom:playergained:ehb:"
_REDIS_COMPETITION_PREFIX = "wom:competition:"
UPDATE_ALL_BADCODE_PREFIX = "wom:updateall:badcode:"

# Skill/boss slug sets for family separation in metric mapping below. Single
# source of truth is the wom.py enum — and we pin the DropTracker fork (see
# requirements.txt / deploy/wom/README.md), which is kept current with the live
# WOM API, so no second hand-maintained list is needed here. If a brand-new
# boss/skill is missing, mapping just returns None for it (WOM-hybrid event
# tracking falls back to plugin-only, logged by the reconciler) — never a crash.
try:
    _WOM_SKILL_SLUGS = {m.value for m in wom.Skills}
    _WOM_BOSS_SLUGS = {m.value for m in wom.Bosses}
except Exception:  # enum shape changed — validation degrades to pass-through
    _WOM_SKILL_SLUGS = set()
    _WOM_BOSS_SLUGS = set()

_SKILL_METRIC_OVERRIDES = {"runecraft": "runecrafting"}

# Task targets / plugin NPC names that don't normalize onto WOM's boss slugs.
_BOSS_METRIC_OVERRIDES = {
    "barrows": "barrows_chests",
    "the_nightmare": "nightmare",
    "gauntlet": "the_gauntlet",
    "crystalline_hunllef": "the_gauntlet",
    "corrupted_gauntlet": "the_corrupted_gauntlet",
    "corrupted_hunllef": "the_corrupted_gauntlet",
    "tombs_of_amascut_expert_mode": "tombs_of_amascut_expert",
    "hueycoatl": "the_hueycoatl",
    "leviathan": "the_leviathan",
    "whisperer": "the_whisperer",
    "royal_titans": "the_royal_titans",
    "fortis_colosseum": "sol_heredit",
    # Raid 4: RuneLite names the chest loot "Fractured Archive"; WOM's boss
    # metric (wise-old-man/utils 4.0.28) keeps the article. Also caught by the
    # article fallback in wom_boss_metric, listed so the mapping is explicit.
    "fractured_archive": "the_fractured_archive",
    # WOM pluralizes the Moons of Peril chest; DropTracker's NPC is singular.
    "lunar_chest": "lunar_chests",
    # Wintertodt loot arrives under its reward container, never "Wintertodt".
    "supply_crate_(wintertodt)": "wintertodt",
    "reward_cart_(wintertodt)": "wintertodt",
}


def _norm_metric_token(name: str) -> str:
    token = str(name or "").strip().lower()
    for ch in ("'", ":", ",", "."):
        token = token.replace(ch, "")
    for ch in (" ", "-"):
        token = token.replace(ch, "_")
    while "__" in token:
        token = token.replace("__", "_")
    return token.strip("_")


def wom_skill_metric(skill: str) -> Optional[str]:
    """Map a DropTracker skill key ('runecraft') to its WOM skill slug."""
    token = _norm_metric_token(skill)
    token = _SKILL_METRIC_OVERRIDES.get(token, token)
    if _WOM_SKILL_SLUGS and token not in _WOM_SKILL_SLUGS:
        return None
    return token or None


def wom_boss_metric(npc_name: str) -> Optional[str]:
    """Map an NPC display name ('Theatre of Blood: Hard Mode') to its WOM
    boss metric slug, or None when WOM has no hiscores boss metric for it."""
    token = _norm_metric_token(npc_name)
    token = _BOSS_METRIC_OVERRIDES.get(token, token)
    if _WOM_BOSS_SLUGS and token not in _WOM_BOSS_SLUGS:
        # WOM is inconsistent about a leading article (the_hueycoatl and
        # the_fractured_archive, but nightmare), and RuneLite/plugin names
        # differ the other way, so a new boss should not need an override
        # just for "the".
        alt = token[4:] if token.startswith("the_") else f"the_{token}"
        return alt if alt in _WOM_BOSS_SLUGS else None
    return token or None


# Minigames the hiscores count like a kill count but file under activities, so
# wom_boss_metric has no slug for them. Kill-count event tiles accept these;
# KC milestones and the Hall of Fame stay on bosses only. Keyed by the NPC name
# the drops arrive under.
_KC_ACTIVITY_METRICS = {
    "guardians_of_the_rift": "guardians_of_the_rift",
}


def wom_kc_metric(npc_name: str) -> Optional[str]:
    """The hiscores counter a kill-count event tile can read for an NPC: its
    boss metric, or an activity counted the same way (Guardians of the Rift).
    None when the hiscores keep no count for it."""
    return (wom_boss_metric(npc_name)
            or _KC_ACTIVITY_METRICS.get(_norm_metric_token(npc_name)))


def _iso_utc(dt) -> str:
    """Naive-UTC datetime (server tz is UTC) → WOM's ISO-8601 'Z' format."""
    return dt.strftime("%Y-%m-%dT%H:%M:%S.000Z")


async def _fetch_bulk_route(route, cache_key: str, expect=list):
    """Fetch a raw WOM route through the shared limiter and Redis cache.

    ``expect`` is the JSON container the endpoint is documented to return — the
    bulk group routes answer with a list, the per-player ones with an object.
    A response of the wrong shape is treated as a failure rather than handed to
    a caller that would then have to re-check it.
    """
    try:
        raw = redis_client.client.get(cache_key)
        if raw is not None:
            return json.loads(raw)
    except Exception as e:
        logger.debug("WOM bulk cache read failed for %s: %s", cache_key, e)
    if not await limiter.wait():
        return None
    await client.start()
    _log_wom_call("bulk.fetch", uri=route.uri)
    try:
        raw = await client._http.fetch(route)
    except Exception as e:
        logger.warning("WOM bulk fetch errored for %s: %s", route.uri, e)
        return None
    if not isinstance(raw, (bytes, bytearray, str)):
        logger.warning("WOM bulk fetch failed for %s: %s", route.uri,
                       getattr(raw, "message", raw))
        return None
    try:
        data = json.loads(raw)
    except (ValueError, TypeError) as e:
        logger.warning("WOM bulk response unparseable for %s: %s", route.uri, e)
        return None
    if not isinstance(data, expect):
        logger.warning("WOM bulk response for %s not a %s: %s", route.uri,
                       expect.__name__, str(data)[:200])
        return None
    try:
        redis_client.client.setex(cache_key, WOM_BULK_CACHE_TTL, json.dumps(data))
    except Exception as e:
        logger.debug("WOM bulk cache write failed for %s: %s", cache_key, e)
    return data


async def get_group_bulk_gained(wom_group_id: int, start_dt, end_dt) -> Optional[list]:
    """GET /groups/:id/bulk-gained — per-member {metric, gained, start, end}
    for every metric, for members with ≥1 snapshot inside the window. Rows:
    {"player": {...}, "startDate": ..., "endDate": ..., "data": [...]}."""
    route = _BULK_GAINED_ROUTE.compile(int(wom_group_id)).with_params(
        {"startDate": _iso_utc(start_dt), "endDate": _iso_utc(end_dt)})
    cache_key = (f"{_REDIS_BULK_GAINED_PREFIX}{int(wom_group_id)}:"
                 f"{int(start_dt.timestamp())}:{int(end_dt.timestamp())}")
    return await _fetch_bulk_route(route, cache_key)


async def get_group_bulk_hiscores(wom_group_id: int) -> Optional[list]:
    """GET /groups/:id/bulk-hiscores — every member's latest snapshot. Rows:
    {"player": {...}, "data": {"createdAt": ..., "data": {"skills": {...},
    "bosses": {...}, "activities": {...}, "computed": {...}}}}."""
    route = _BULK_HISCORES_ROUTE.compile(int(wom_group_id))
    return await _fetch_bulk_route(
        route, f"{_REDIS_BULK_HISCORES_PREFIX}{int(wom_group_id)}")


async def get_competition_raw(competition_id: int) -> Optional[dict]:
    """GET /competitions/:id — the full competition detail as RAW JSON (see
    the ``_COMPETITION_ROUTE`` note: the typed client hides the multi-metric
    array). Cached ``WOM_BULK_CACHE_TTL`` seconds — below the SOTW/BOTW poll
    cycle, so each cycle reads fresh while wizard-preview bursts collapse."""
    route = _COMPETITION_ROUTE.compile(int(competition_id))
    return await _fetch_bulk_route(
        route, f"{_REDIS_COMPETITION_PREFIX}{int(competition_id)}", expect=dict)


def invalidate_competition_cache(competition_id: int) -> None:
    """Drop the cached ``GET /competitions/:id`` after a write changed it."""
    try:
        redis_client.client.delete(f"{_REDIS_COMPETITION_PREFIX}{int(competition_id)}")
    except Exception:
        pass


# ── Competition writes (SOTW/BOTW ``created`` mode) ──────────────────────────
# All through the typed client — the request side of the fork is current; only
# competition RESPONSES need the raw route (see _COMPETITION_ROUTE). Each is
# best-effort: None/False means "didn't happen" and the caller stamps
# wom_sync_error / retries later, never blocks the DT-side action.

def _wom_metric_slugs(metric_slugs) -> list:
    """Clean, de-duplicated WOM metric slugs from one slug or a list. The fork
    sends raw slugs, so a metric newer than its enum still works; WOM itself
    validates them."""
    if isinstance(metric_slugs, str):
        metric_slugs = [metric_slugs]
    out = []
    for slug in metric_slugs or ():
        value = str(slug or "").strip().lower()
        if value and value not in out:
            out.append(value)
    return out


# WiseOldMan's own limits (server/src/api/util/validation.ts and the
# competition router): a competition title is 1-50 characters, a team name
# 1-30, and every team must list at least one participant. An EMPTY teams
# array is not an error there — it silently creates a whole-group CLASSIC
# competition, whose type can never change afterwards — so callers must never
# send one.
WOM_TITLE_MAX = 50
WOM_TEAM_NAME_MAX = 30


def wom_team_payload(teams) -> list:
    """``[{"name", "participants"}]`` in WOM's shape from ``[(name,
    [player names])]`` — names clipped to WOM's 30 characters, teams with
    nobody on them left out (WOM rejects an empty participants array)."""
    out = []
    for name, participants in teams or ():
        # Tie-break on the exact name: set order is hash-seeded, so names equal
        # under lower() ("A"/"a") would otherwise come out in a random order.
        members = sorted({str(p).strip() for p in participants or () if str(p).strip()},
                         key=lambda p: (p.lower(), p))
        label = str(name or "").strip()[:WOM_TEAM_NAME_MAX]
        if label and members:
            out.append({"name": label, "participants": members})
    return out


async def create_wom_competition(title: str, metric_slugs, starts_at,
                                 ends_at, wom_group_id: int,
                                 group_verification_code: str,
                                 teams: Optional[list] = None,
                                 errors: Optional[list] = None) -> Optional[dict]:
    """POST /competitions — a group-linked classic competition, or (``teams``
    given, in :func:`wom_team_payload` shape) a group-linked TEAM
    competition. ``metric_slugs`` is one slug or a list (several make a
    multi-metric competition; WOM needs them all of one type). Returns
    ``{"competition_id", "verification_code"}`` (the
    COMPETITION's own code — the caller must persist it; it is the only
    edit/delete credential) or None; WiseOldMan's error message is appended to
    ``errors`` when given. A bad group verification code is remembered (same
    negative cache as update-all) so callers stop retrying it."""
    metrics = _wom_metric_slugs(metric_slugs)
    if not metrics or not group_verification_code:
        return None
    if teams is not None and not teams:
        # See WOM_TITLE_MAX's note: an empty list would create a classic comp.
        if errors is not None:
            errors.append("A team competition needs at least one team with players.")
        return None
    if not await limiter.wait():
        return None
    await client.start()
    try:
        _log_wom_call("competitions.create_competition", group=wom_group_id,
                      metrics=",".join(metrics), teams=len(teams or ()))
        result = await client.competitions.create_competition(
            str(title).strip()[:WOM_TITLE_MAX], None, starts_at, ends_at,
            metrics=metrics,
            group_id=int(wom_group_id),
            group_verification_code=str(group_verification_code),
            teams=([wom.Team(name=t["name"], participants=list(t["participants"]))
                    for t in teams] if teams else None))
    except Exception as e:
        logger.warning("WOM competition create errored (group %s): %s",
                       wom_group_id, e)
        return None
    if result.is_ok:
        created = result.unwrap()
        comp = getattr(created, "competition", None)
        comp_id = getattr(comp, "id", None)
        code = getattr(created, "verification_code", None)
        if comp_id and code:
            return {"competition_id": int(comp_id),
                    "verification_code": str(code)}
        logger.warning("WOM competition create returned an unexpected shape")
        return None
    err = result.unwrap_err()
    status = getattr(err, "status", -1)
    message = str(getattr(err, "message", err) or "")
    logger.warning("WOM competition create failed (group %s, status=%s): %s",
                   wom_group_id, status, message)
    if errors is not None and message:
        errors.append(message)
    # A 400 is often about the payload (a team roster, an opted-out player,
    # mixed metric types) — only a 403 or a message naming the code condemns
    # the group's code.
    bad_code = status == 403 or "verification code" in message.lower()
    if bad_code:
        try:
            redis_client.client.setex(
                f"{UPDATE_ALL_BADCODE_PREFIX}{int(wom_group_id)}",
                7 * 86400, str(status))
        except Exception:
            pass
    return None


async def push_wom_competition_teams(competition_id: int, verification_code: str,
                                     teams: list) -> tuple:
    """PUT /competitions/:id with ``teams`` — replace a created-mode team
    competition's rosters (WOM keeps the start snapshot of every player who
    stays). ``teams`` is :func:`wom_team_payload` output and must be
    non-empty. Returns ``(ok, error_message)``.

    Raw route on purpose: success is the write, not the fork's typed decode
    of the response body (which predates multi-metric competitions)."""
    if not verification_code or not teams:
        return False, "nothing to push"
    if not await limiter.wait():
        return False, "rate limited"
    await client.start()
    _log_wom_call("competitions.edit_competition.teams", id=competition_id,
                  teams=len(teams))
    try:
        raw = await client._http.fetch(
            _wom_routes.EDIT_COMPETITION.compile(int(competition_id)),
            payload={"verificationCode": str(verification_code),
                     "teams": [{"name": t["name"],
                                "participants": list(t["participants"])}
                               for t in teams]})
    except Exception as e:
        logger.warning("WOM team push errored (%s): %s", competition_id, e)
        return False, "WiseOldMan request failed"
    if isinstance(raw, (bytes, bytearray, str)):
        # A new roster changes the competition's standings.
        try:
            redis_client.client.delete(
                f"{_REDIS_COMPETITION_PREFIX}{int(competition_id)}")
        except Exception:
            pass
        return True, None
    message = str(getattr(raw, "message", raw) or "WiseOldMan refused the update")
    logger.warning("WOM team push failed (%s, status=%s): %s", competition_id,
                   getattr(raw, "status", -1), message)
    return False, message[:255]


async def edit_wom_competition(competition_id: int, verification_code: str, *,
                               title: Optional[str] = None,
                               starts_at=None, ends_at=None,
                               metrics=None) -> bool:
    """PUT /competitions/:id — mirror a DT-side title/date edit out to a
    created-mode competition. ``metrics`` (a slug list) replaces WOM's whole
    metric set — send it only when the race's metrics actually changed."""
    if not verification_code or not await limiter.wait():
        return False
    await client.start()
    try:
        _log_wom_call("competitions.edit_competition", id=competition_id)
        result = await client.competitions.edit_competition(
            int(competition_id), str(verification_code),
            title=(str(title).strip()[:WOM_TITLE_MAX] if title else title),
            starts_at=starts_at, ends_at=ends_at,
            metrics=_wom_metric_slugs(metrics) or None)
    except Exception as e:
        logger.warning("WOM competition edit errored (%s): %s",
                       competition_id, e)
        return False
    if result.is_ok:
        return True
    err = result.unwrap_err()
    logger.warning("WOM competition edit failed (%s, status=%s): %s",
                   competition_id, getattr(err, "status", -1),
                   getattr(err, "message", err))
    return False


async def delete_wom_competition(competition_id: int,
                                 verification_code: str) -> bool:
    """DELETE /competitions/:id — irreversible on WOM's side; only for
    created-mode competitions whose DT event is being discarded/deleted."""
    if not verification_code or not await limiter.wait():
        return False
    await client.start()
    try:
        _log_wom_call("competitions.delete_competition", id=competition_id)
        result = await client.competitions.delete_competition(
            int(competition_id), str(verification_code))
    except Exception as e:
        logger.warning("WOM competition delete errored (%s): %s",
                       competition_id, e)
        return False
    if result.is_ok:
        return True
    err = result.unwrap_err()
    logger.warning("WOM competition delete failed (%s, status=%s): %s",
                   competition_id, getattr(err, "status", -1),
                   getattr(err, "message", err))
    return False


async def request_competition_update_all(competition_id: int,
                                         verification_code: str) -> Optional[str]:
    """POST /competitions/:id/update-all — queue this competition's outdated
    participants for a WOM-side hiscores refresh (the competition-scoped
    version of the group update-all; exactly what a created comp's code buys)."""
    if not verification_code or not await limiter.wait():
        return None
    await client.start()
    try:
        _log_wom_call("competitions.update_outdated_participants",
                      id=competition_id)
        result = await client.competitions.update_outdated_participants(
            int(competition_id), str(verification_code))
    except Exception as e:
        logger.warning("WOM competition update-all errored (%s): %s",
                       competition_id, e)
        return None
    if result.is_ok:
        return getattr(result.unwrap(), "message", "ok")
    err = result.unwrap_err()
    logger.warning("WOM competition update-all failed (%s, status=%s): %s",
                   competition_id, getattr(err, "status", -1),
                   getattr(err, "message", err))
    return None


def wom_metric_kind(slug) -> Optional[str]:
    """``"skill"`` / ``"boss"`` / None for a WOM metric slug — the SOTW/BOTW
    link validator's family test (activities/computed metrics return None:
    DropTracker can't mirror those races)."""
    token = str(slug or "").strip().lower()
    if token in _WOM_SKILL_SLUGS:
        return "skill"
    if token in _WOM_BOSS_SLUGS:
        return "boss"
    return None


async def close_client() -> None:
    """Release the shared aiohttp session.

    For one-shot processes only. The long-running services hold this client for
    the life of the process and would break if it were closed under them, but a
    script that exits without closing it prints an "Unclosed client session"
    error over whatever it was actually reporting.
    """
    try:
        await client.close()
    except Exception as e:
        logger.debug("WOM client close failed: %s", e)


async def get_player_gained_ehb(username: str, start_dt, end_dt) -> Optional[float]:
    """GET /players/:username/gained — one player's EHB gained over a window.

    The fallback for a player no group fetch covers. One call answers for one
    player, where :func:`get_group_bulk_gained` answers for a whole clan, so
    callers should exhaust the group route first and cap how many of these they
    are willing to make.

    ``None`` means WOM could not answer (rate-limit backlog, unknown player, no
    snapshot in the window) and is deliberately distinct from ``0.0``, which
    means the player was measured and bossed nothing.
    """
    if not username:
        return None
    route = _PLAYER_GAINED_ROUTE.compile(str(username)).with_params(
        {"startDate": _iso_utc(start_dt), "endDate": _iso_utc(end_dt)})
    cache_key = (f"{_REDIS_PLAYER_GAINED_PREFIX}"
                 f"{normalize_player_display_equivalence(username)}:"
                 f"{int(start_dt.timestamp())}:{int(end_dt.timestamp())}")
    data = await _fetch_bulk_route(route, cache_key, expect=dict)
    if not isinstance(data, dict):
        return None
    # `data.computed.ehb.value.gained` — the per-player endpoint nests each
    # metric's gains under `value`, unlike bulk-gained's flat metric rows.
    try:
        computed = (data.get("data") or {}).get("computed") or {}
        return float(((computed.get("ehb") or {}).get("value") or {})["gained"])
    except (AttributeError, KeyError, TypeError, ValueError):
        logger.debug("WOM player gains held no usable EHB for %s", username)
        return None


# ---------------------------------------------------------------------------
# Efficiency rates (EHB) — the denominator for event-scoped effort scoring
# ---------------------------------------------------------------------------
# GET /efficiency/rates?metric=ehb&type=main -> [{"boss": slug, "rate": kph}].
# ~66 entries and it only moves when Jagex/WOM rebalance, so it's cached for a
# week; the in-process memo keeps the hot read path off Redis entirely.
#
# The Redis key is the platform-wide source of truth — the web API prices every
# EHE figure off it and has no refresher of its own — so it is renewed on a
# TTL threshold rather than on a miss. A per-process memo must never stand in
# for it (see `get_ehb_rates`).
_EFFICIENCY_RATES_ROUTE = _wom_routes.Route("GET", "/efficiency/rates")
EHB_RATES_CACHE_TTL = int(os.getenv("WOM_EHB_RATES_CACHE_TTL", str(7 * 24 * 3600)))
_EHB_RATES_MEMO_TTL = float(os.getenv("WOM_EHB_RATES_MEMO_TTL", "3600"))
#: Renew the shared cache once it drops below this much remaining life, instead
#: of waiting for it to disappear entirely. The Redis key is what every OTHER
#: process reads, so letting it lapse — even briefly — silently zeroes EHE
#: platform-wide; see :func:`get_ehb_rates`.
EHB_RATES_REFRESH_BEFORE = int(
    os.getenv("WOM_EHB_RATES_REFRESH_BEFORE", str(24 * 3600)))
#: Floor between fetch attempts when the cache is cold and WOM is not
#: answering, so a failing refresh cannot become a 30s poll.
_EHB_RATES_RETRY_SECONDS = float(os.getenv("WOM_EHB_RATES_RETRY_SECONDS", "300"))
_REDIS_EHB_RATES_PREFIX = "wom:ehb_rates:"
_ehb_rates_memo: Dict[str, Tuple[float, Dict[str, float]]] = {}
_ehb_rates_last_attempt: Dict[str, float] = {}


def _parse_ehb_rates(data) -> Dict[str, float]:
    """``[{"boss": slug, "rate": kph}]`` -> ``{slug: kph}``, dropping anything
    without a usable positive rate (a 0/absent rate means "no EHB credit",
    which is the same as being absent from the map)."""
    out: Dict[str, float] = {}
    for entry in data or []:
        if not isinstance(entry, dict):
            continue
        slug = str(entry.get("boss") or "").strip().lower()
        try:
            rate = float(entry.get("rate") or 0)
        except (TypeError, ValueError):
            continue
        if slug and rate > 0:
            out[slug] = rate
    return out


def _ehb_rates_needs_refresh(key: str) -> Optional[bool]:
    """Whether the SHARED (Redis) rate cache wants re-fetching.

    ``None`` means Redis could not answer, in which case a fetch could not be
    cached for anyone else either and the caller should not bother. This looks
    at the key's TTL rather than at whether a *value* came back, because
    :func:`get_ehb_rates_sync` deliberately falls back to this process's memo on
    a miss — see :func:`get_ehb_rates`.
    """
    try:
        ttl = int(redis_client.client.ttl(f"{_REDIS_EHB_RATES_PREFIX}{key}"))
    except Exception as e:
        logger.debug("WOM EHB rates TTL read failed: %s", e)
        return None
    if ttl == -1:  # present, no expiry (primed by hand) — leave it alone
        return False
    if ttl < 0:  # -2: absent
        return True
    return ttl <= EHB_RATES_REFRESH_BEFORE


def _our_ehb_rates(key: str) -> Dict[str, float]:
    """Our own EHB rates (utils/efficiency, WOM's tables kept in the repo),
    but only when the owner has switched this consumer over
    (``STATS_SOURCE_EHB_RATES=ours``). ``{}`` otherwise, or if they cannot be
    read, in which case the WOM path below carries on as before."""
    try:
        from utils import stats_shadow

        if stats_shadow.source("ehb_rates") != stats_shadow.OURS:
            return {}
        from utils import efficiency

        return {boss: float(rate) for boss, rate in efficiency.ehb_rates(key).items()}
    except Exception as e:
        logger.warning("Own EHB rates unavailable, using WOM's: %s", e)
        return {}


def _shadow_ehb_rates(key: str, wom_rates: Dict[str, float]) -> None:
    """Shadow mode: record WOM's freshly fetched rates beside ours. Never raises."""
    try:
        from utils import stats_shadow

        if stats_shadow.source("ehb_rates") != stats_shadow.SHADOW:
            return
        from utils import efficiency

        stats_shadow.record_safely(
            "ehb_rates", f"type:{key}",
            stats_shadow.compare_ehb_rates(wom_rates, efficiency.ehb_rates(key)))
    except Exception as e:
        logger.debug("EHB rates shadow comparison failed: %s", e)


def get_ehb_rates_sync(account_type: str = "main") -> Dict[str, float]:
    """Cached EHB rates without any network I/O — ``{}`` when never fetched.

    The read paths (event engine apply, web API) are synchronous and must never
    block on WOM, so they use this; :func:`get_ehb_rates` keeps it warm from
    the async workers. An empty map degrades to "no EHB", never an error.

    On a Redis miss this falls back to whatever this process last saw, because
    a rate table that only moves on a Jagex rebalance is far better stale than
    absent. That fallback is for READERS only — never use a truthy return here
    to decide whether the shared cache still needs refreshing.
    """
    key = str(account_type or "main").strip().lower() or "main"
    ours = _our_ehb_rates(key)
    if ours:
        return ours
    memo = _ehb_rates_memo.get(key)
    if memo and (time.time() - memo[0]) < _EHB_RATES_MEMO_TTL:
        return memo[1]
    try:
        raw = redis_client.client.get(f"{_REDIS_EHB_RATES_PREFIX}{key}")
    except Exception as e:
        logger.debug("WOM EHB rates cache read failed: %s", e)
        return memo[1] if memo else {}
    if raw is None:
        return memo[1] if memo else {}
    try:
        rates = {k: float(v) for k, v in json.loads(raw).items()}
    except (ValueError, TypeError, AttributeError):
        return memo[1] if memo else {}
    _ehb_rates_memo[key] = (time.time(), rates)
    return rates


async def get_ehb_rates(account_type: str = "main") -> Dict[str, float]:
    """``{boss slug: kills per hour}`` for WOM's EHB rates, renewing the shared
    cache *before* it expires. Returns the last known map (possibly empty)
    rather than raising — effort scoring degrades to 0 EHB, it never fails a
    submission."""
    key = str(account_type or "main").strip().lower() or "main"
    cached = get_ehb_rates_sync(key)
    if _our_ehb_rates(key):
        # Rates come from our own tables: there is nothing to fetch.
        return cached

    # Freshness is decided from the SHARED cache's TTL, never from `cached`.
    # `cached` may be this process's own memo, which get_ehb_rates_sync keeps
    # serving indefinitely once Redis misses — and trusting it made this
    # refresher self-silencing: on 2026-08-28 the events worker had answered
    # from an hour-old memo for two days while the Redis key sat expired, so
    # the web API (which prices every EHE figure off that key) read an empty
    # map and every WOM-priced boss scored 0 hours platform-wide.
    stale = _ehb_rates_needs_refresh(key)
    if stale is None or stale is False:
        return cached
    last = _ehb_rates_last_attempt.get(key, 0.0)
    if (time.time() - last) < _EHB_RATES_RETRY_SECONDS:
        return cached
    _ehb_rates_last_attempt[key] = time.time()
    if cached:
        logger.warning(
            "WOM EHB rates cache needs renewing (type=%s); refetching while "
            "serving %d stale rate(s) in-process", key, len(cached))

    if not await limiter.wait():
        return cached
    await client.start()
    _log_wom_call("efficiency.rates", type=key)
    route = _EFFICIENCY_RATES_ROUTE.compile().with_params(
        {"metric": "ehb", "type": key})
    try:
        raw = await client._http.fetch(route)
    except Exception as e:
        logger.warning("WOM EHB rates fetch errored: %s", e)
        return cached
    if not isinstance(raw, (bytes, bytearray, str)):
        logger.warning("WOM EHB rates fetch failed: %s", getattr(raw, "message", raw))
        return cached
    try:
        rates = _parse_ehb_rates(json.loads(raw))
    except (ValueError, TypeError) as e:
        logger.warning("WOM EHB rates unparseable: %s", e)
        return cached
    if not rates:
        logger.warning("WOM EHB rates response held no usable rates")
        return cached
    try:
        redis_client.client.setex(
            f"{_REDIS_EHB_RATES_PREFIX}{key}", EHB_RATES_CACHE_TTL, json.dumps(rates))
    except Exception as e:
        logger.debug("WOM EHB rates cache write failed: %s", e)
    _ehb_rates_memo[key] = (time.time(), rates)
    logger.info("WOM EHB rates refreshed: %d bosses (type=%s)", len(rates), key)
    _shadow_ehb_rates(key, rates)
    return rates


async def submit_name_change(old_name: str, new_name: str) -> str:
    """Submit a name change to WOM's review queue (``POST /names``).

    Returns ``"ok"`` (WOM took it and will review it), ``"rejected"`` (WOM
    answered and will not take it: the same change is already pending, or the
    old name is not one it tracks) or ``"retry"`` (throttled, or no answer).
    """
    if not old_name or not new_name or not await limiter.wait():
        return "retry"
    await client.start()
    try:
        _log_wom_call("names.submit_name_change", old_name=old_name, new_name=new_name)
        result = await client.names.submit_name_change(old_name, new_name)
        if result.is_ok:
            return "ok"
        error = result.unwrap_err()
        status = getattr(error, "status", None)
        logger.info("WOM did not take name change %r -> %r (status=%s, message=%r)",
                    old_name, new_name, status, getattr(error, "message", None))
        if status in (400, 403, 404, 409, 422):
            return "rejected"
        return "retry"
    except Exception as e:
        logger.warning("WOM submit_name_change failed for %r -> %r: %s", old_name, new_name, e)
        return "retry"


async def request_player_update(username: str) -> bool:
    """Ask WOM to re-scrape one player's hiscores (event freshness pass)."""
    if not username or not await limiter.wait():
        return False
    await client.start()
    try:
        _log_wom_call("players.update_player", username=username)
        result = await client.players.update_player(username=username)
        return bool(result.is_ok)
    except Exception as e:
        logger.warning("WOM update_player failed for %s: %s", username, e)
        return False


async def request_group_update_all(wom_group_id: int, verification_code: str) -> Optional[str]:
    """POST /groups/:id/update-all — queue every >24h-outdated member for a
    WOM-side update (WOM paces the queue and retries 3x per player).

    Returns WOM's message on success. On a 400/403 (bad verification code)
    sets ``wom:updateall:badcode:{gid}`` so callers stop retrying the code.
    """
    if not verification_code or not await limiter.wait():
        return None
    await client.start()
    try:
        _log_wom_call("groups.update_outdated_members", id=wom_group_id)
        result = await client.groups.update_outdated_members(
            int(wom_group_id), verification_code)
    except Exception as e:
        logger.warning("WOM update-all errored for group %s: %s", wom_group_id, e)
        return None
    if result.is_ok:
        return getattr(result.unwrap(), "message", "ok")
    err = result.unwrap_err()
    status = getattr(err, "status", -1)
    logger.warning("WOM update-all failed for group %s (status=%s): %s",
                   wom_group_id, status, getattr(err, "message", err))
    if status in (400, 403):
        try:
            redis_client.client.setex(
                f"{UPDATE_ALL_BADCODE_PREFIX}{int(wom_group_id)}",
                7 * 86400, str(status))
        except Exception:
            pass
    return None


async def get_player_all_skills_by_id(wom_id: int):
    """
    Returns all skills and their experience points for a player by WOM ID
    Returns a dictionary with skill names as keys and experience points as values
    """
    if not await limiter.wait():
        return {}
    await client.start()
    _log_wom_call("players.get_details_by_id", player_id=wom_id)
    player_data = await client.players.get_details_by_id(wom_id)

    if player_data.is_ok:
        details = player_data.unwrap()
        snapshot = getattr(details, "latest_snapshot", None)
        
        if snapshot:
            snapshot_data = getattr(snapshot, "data", None)
            if snapshot_data:
                skills = getattr(snapshot_data, "skills", {})
                skills_data = []
                
                for skill_name, skill_obj in skills.items():
                    skill_name_str = str(skill_name).split(".")[-1].lower()
                    skills_data.append({
                        "skill": skill_name_str,
                        "experience": getattr(skill_obj, "experience", 0)
                    })
                
                return skills_data
    
    return {}

# --------------------------------------------------------------------------- #
# One player's group memberships (ticket #620)
# --------------------------------------------------------------------------- #
_PLAYER_GROUPS_ROUTE = _wom_routes.Route("GET", "/players/{}/groups")
#: WOM's page ceiling for this route, and how many pages we will read. A player
#: in more than 200 groups is not something a clan site needs answered here.
_PLAYER_GROUPS_PAGE = 50
_PLAYER_GROUPS_MAX_PAGES = 4


async def player_in_wom_group(username: str, wom_group_id: int) -> Optional[bool]:
    """Whether WOM lists ``username`` as a member of group ``wom_group_id``.

    One small request instead of the whole roster: this backs the data API's
    "confirm this member" call, which exists so a clan site does not have to
    wait for the next roster sync. ``True`` / ``False`` are WOM's answer (a
    name WOM does not know is ``False``); ``None`` means WOM did not answer
    (throttled, down, unparseable) and the caller must not treat it as "no".
    Never cached: the caller is asking because the roster just changed.
    """
    if not username:
        return False
    try:
        target = int(wom_group_id)
    except (TypeError, ValueError):
        return False
    for page in range(_PLAYER_GROUPS_MAX_PAGES):
        if not await limiter.wait():
            return None
        await client.start()
        route = _PLAYER_GROUPS_ROUTE.compile(username).with_params(
            {"limit": _PLAYER_GROUPS_PAGE, "offset": page * _PLAYER_GROUPS_PAGE})
        _log_wom_call("players.group_memberships", username=username, page=page)
        try:
            raw = await client._http.fetch(route)
        except Exception as e:
            logger.warning("WOM memberships fetch errored for %r: %s", username, e)
            return None
        if not isinstance(raw, (bytes, bytearray, str)):
            if getattr(raw, "status", None) in (400, 404):
                return False
            logger.warning("WOM memberships fetch failed for %r: %s", username,
                           getattr(raw, "message", raw))
            return None
        try:
            rows = json.loads(raw)
        except (ValueError, TypeError):
            return None
        if not isinstance(rows, list):
            return None
        for row in rows:
            if not isinstance(row, dict):
                continue
            group_id = row.get("groupId")
            if group_id is None and isinstance(row.get("group"), dict):
                group_id = row["group"].get("id")
            try:
                if group_id is not None and int(group_id) == target:
                    return True
            except (TypeError, ValueError):
                continue
        if len(rows) < _PLAYER_GROUPS_PAGE:
            return False
    return False
