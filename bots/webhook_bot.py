import interactions
from utils.interactions_compat import install as _install_interactions_compat
_install_interactions_compat()  # Discord enum values the library doesn't know yet
import os
import json
import asyncio
import signal
import sys
from datetime import datetime
from dotenv import load_dotenv
from interactions.api.events import MemberAdd, MemberRemove, MemberUpdate, MessageCreate, MessageReactionAdd, Startup
from interactions import Embed, Intents, Message, ChannelType, OptionType, SlashContext, listen, slash_command, Permissions, slash_option
from interactions.models import Member
from db.models import Group, ItemList, PersonalBestEntry, PlayerPet, Session, Player, User, UserConfiguration
# Processors are deliberately NOT imported here: this reader routes everything
# through data.submissions.dispatch so it cannot support fewer types than the
# API intake does. tests/unit/test_submission_dispatch_parity.py enforces it.
from data.submissions.dispatch import (
    HARDCORE_WORLD_TYPE,
    SEASONAL_WORLD_TYPE,
    SUPPORTED_TYPES,
    dispatch_submission,
    normalize_submission_type,
    normalize_world_type,
    resolve_submission_type,
)
from api.services.metrics import MetricsTracker
from services.points import award_points_to_player
from services import discord_roles
from services import discord_membership
from services import reaction_roles
from services import event_server_roles
from services import nitro_attribution
from services import nitro_notifications
from services import webhook_catchup
from utils.format import convert_to_ms, get_true_boss_name
from services.ticket_system import Tickets
from sqlalchemy.exc import OperationalError, DisconnectionError, InterfaceError, InternalError, DBAPIError
from db.models.base import engine as db_engine
from dotenv import load_dotenv
load_dotenv()

from utils.sentry import init_sentry
init_sentry("droptracker-webhooks")

# Provide a no-op watchdog in dev to avoid systemd usage on Windows
class _DummyWatchdog:
    def __init__(self, *args, **kwargs):
        pass
    def set_health_check(self, fn):
        return None
    async def __aenter__(self):
        return self
    async def __aexit__(self, exc_type, exc, tb):
        return None
    async def notify_ready(self):
        return None

if os.getenv("STATUS") == "dev":
    SystemdWatchdog = _DummyWatchdog  # type: ignore
else:
    from monitor.sdnotifier import SystemdWatchdog
import time

# Guilds whose messages are parsed as submissions. Defaults to the production
# set; TARGET_GUILDS (a JSON array of guild-id strings) overrides it so a dev
# instance can watch its own server without editing the ids in-tree. Prod
# doesn't set the variable, so the override is inert there.
_DEFAULT_TARGET_GUILDS = ["1172737525069135962","900855778095800380","597397938989432842","702992720909828168","1120606216972947468"]
try:
    target_guilds = json.loads(os.getenv("TARGET_GUILDS") or "") or _DEFAULT_TARGET_GUILDS
except Exception:
    target_guilds = _DEFAULT_TARGET_GUILDS

if os.getenv("STATUS") == "dev":
    bot_token = os.getenv("DEV_WEBHOOK_TOKEN")
else:
    bot_token = os.getenv("WEBHOOK_TOKEN")

bot = interactions.Client(token=bot_token, intents=Intents.ALL)

# This bot loads the ticket extension, whose sweeps resolve channel ids
# straight from the DB. On a dev box that DB is a copy of production, so
# confine outbound resolution to DEV_ALLOWED_GUILDS. Inert unless set.
from utils.dev_guild_guard import install as _install_dev_guild_guard
_install_dev_guild_guard(bot)
metrics = MetricsTracker()
watchdog = None
shutdown_event = asyncio.Event()
MAIN_WORLD_TYPE = "main"

# --- Nitro boost → group credit reconciler ------------------------------------
# Coalescing signal: set by boost-status changes on the main guild, consumed
# (debounced) by _nitro_scheduler, which is started once from on_startup.
_nitro_dirty = asyncio.Event()
_nitro_scheduler_started = False
# Discord ids currently known to be boosting, seeded by each reconcile. Used to
# fire the boost-time DM/announce exactly once per new boost (not for existing
# boosters on every restart). `_boosters_seeded` gates announcing until the
# first reconcile has populated the set.
_known_boosters: set = set()
_boosters_seeded = False
# The boost system-message history is walked in full once per process (it seeds
# every slot count the live listener missed while this bot was down); later
# passes only tail it, since new boosts arrive on the listener.
_boost_history_scanned = False
try:
    NITRO_RECONCILE_SECONDS = max(300, int(os.getenv("NITRO_RECONCILE_MINUTES", "60")) * 60)
except (TypeError, ValueError):
    NITRO_RECONCILE_SECONDS = 3600
_NITRO_DEBOUNCE_SECONDS = 30
# How often the idle scheduler looks for an admin-requested reconcile.
_NITRO_POLL_SECONDS = 60


# Type routing is shared with the API intake path (data/submissions/dispatch.py)
# so this reader can never again support fewer submission types than the API
# does — main-world deaths, diaries and quests were silently discarded here for
# exactly that reason. Do not reintroduce a local copy of either table.
_normalize_world_type = normalize_world_type
_normalize_submission_type = normalize_submission_type

RETRYABLE_DB_ERROR_STRINGS = (
    "server has gone away",
    "connection reset",
    "lost connection",
    "packet sequence number wrong",
    "can't connect",
    "not connected",
)


def is_retryable_database_error(error: Exception) -> bool:
    err_msg = str(error).lower()
    return any(marker in err_msg for marker in RETRYABLE_DB_ERROR_STRINGS)


def rebuild_bot_client() -> None:
    """Replace the global client with a fresh instance before a restart attempt.

    interactions.Client cannot be re-started after stop(): every login() re-gathers
    the module-level commands into interactions_by_scope, which stop() never clears,
    so reusing the client raises "Duplicate Command! 0::nitro_user" forever.
    """
    global bot
    bot = interactions.Client(token=bot_token, intents=Intents.ALL)


async def shutdown_bot_client() -> None:
    """Attempt a clean shutdown to avoid leaked aiohttp sessions."""
    try:
        if hasattr(bot, "stop"):
            maybe_coro = bot.stop()
            if asyncio.iscoroutine(maybe_coro):
                await maybe_coro
            return
        if hasattr(bot, "close"):
            maybe_coro = bot.close()
            if asyncio.iscoroutine(maybe_coro):
                await maybe_coro
    except asyncio.CancelledError:
        # interactions' Client.stop() awaits its own shard task, which is being
        # cancelled as part of the stop — so the CancelledError bubbling out here
        # is expected, not a failure. If we let it escape it propagates through
        # main() and asyncio.run(), and the process exits status=1/FAILURE
        # (systemd logs a failed unit + "Unclosed client session"). Swallow it so
        # a deliberate shutdown exits 0.
        print("Bot shard task cancelled during shutdown (expected, exiting cleanly).")
    except Exception as e:
        print(f"Error while closing bot client: {e}")

# Health check function for systemd watchdog
async def health_check():
    """Comprehensive health check for the webhook bot"""
    try:
        # Check if bot is ready and connected
        if not bot.is_ready:
            return False
        
        # Check if metrics tracker is running
        if metrics is None:
            return False
        
        return True
    except Exception as e:
        print(f"Health check failed: {e}")
        return False

# Signal handlers for graceful shutdown
def signal_handler(signum, frame):
    """Handle shutdown signals"""
    print(f"Received signal {signum}, initiating graceful shutdown...")
    shutdown_event.set()

def setup_signal_handlers():
    """Setup signal handlers for graceful shutdown"""
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, signal_handler)
    signal.signal(signal.SIGINT, signal_handler)
    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, signal_handler)
    if hasattr(signal, "SIGBREAK"):
        signal.signal(signal.SIGBREAK, signal_handler)

@listen(MemberUpdate)
async def on_member_update(event: MemberUpdate):
    """Nudge the nitro-boost reconciler when a member's boost status changes on
    the main guild.

    The reconciler (_nitro_scheduler → run_nitro_reconcile) is the source of
    truth: it recomputes every group's boost credit from the full member list,
    so this handler only detects a ``premium_since`` transition and signals it.
    The individual-booster point award (/nitro_user, apply_nitro_boost_points)
    is a separate, manually-triggered reward and is intentionally left alone.
    """
    if not nitro_attribution.process_nitro_boosts_enabled():
        return
    try:
        if str(event.guild_id) != str(nitro_attribution.MAIN_GUILD_ID):
            return
        before = getattr(event, "before", None)
        after = getattr(event, "after", None)
        before_boost = getattr(before, "premium_since", None) if before else None
        after_boost = getattr(after, "premium_since", None) if after else None
        if before_boost == after_boost:
            return
        _nitro_dirty.set()  # boost state changed → recompute group credit

        booster_id = str(getattr(after, "id", None) or getattr(before, "id", None) or "")
        if after_boost is None:
            # Stopped boosting.
            _known_boosters.discard(booster_id)
            return
        # Started boosting: DM + announce once per new booster (once seeded, so
        # a restart doesn't re-announce everyone already boosting).
        if _boosters_seeded and booster_id and booster_id not in _known_boosters:
            _known_boosters.add(booster_id)
            # Enqueue for the MAIN bot to send the confirmation DM + channel
            # line (it shares more guilds / is more recognizable). This bot only
            # detects boosts and reconciles credit.
            try:
                await asyncio.to_thread(nitro_notifications.queue_nitro_boost, booster_id, True)
            except Exception as e:
                print(f"[nitro] failed to queue boost notification for {booster_id}: {e}")
    except Exception as e:
        print(f"[nitro] member update handling failed: {e}")

@slash_command(name="nitro_user",
                   description="Award nitro boost points to a user")
async def nitro_user_cmd(ctx: SlashContext):
    author = ctx.author
    author_roles = author.roles
    can_award = False
    if 1342871954885050379 in [role.id for role in author_roles]:
        can_award = True
    if 1176291872143052831 in [role.id for role in author_roles]:
        can_award = True
    if not can_award:
        embed = Embed(description=":warning: You do not have permission to use this command.")
        await ctx.send(embeds=[embed])
        return

    # Use local session to avoid conflicts
    await apply_nitro_boost_points(ctx.author.id)
    return await ctx.send(f"Nitro boost points awarded to {ctx.author.username}.", ephemeral=True)



async def apply_nitro_boost_points(user_id: int, session_to_use = None):
    # close() in a finally: an exception here used to leak the session — and a
    # leaked session keeps its connection checked out with an open transaction
    # that pool reset can never rescue.
    local_session = session_to_use if session_to_use else Session()
    try:
        user = local_session.query(User).filter(User.discord_id == user_id).first()
        if not user:
            print(f"Nitro boost: no user found for discord id {user_id}, skipping award")
            return
        user_players = local_session.query(Player).filter(Player.user_id == user.user_id).all()
        if not user_players:
            print(f"Nitro boost: user {user.user_id} has no players, skipping award")
            return
        print(f"Awarding nitro boost to {user_players[0].player_name}...")
        award_points_to_player(player_id=user_players[0].player_id, amount=250, source='Nitro Boost Upgrade',expires_in_days=60,session=local_session)
        if not session_to_use:
            # award_points_to_player only flushes when it is handed a session —
            # the caller owns the commit. Without this the close() below rolled
            # the credit straight back while the command still replied
            # "points awarded".
            local_session.commit()
    finally:
        if not session_to_use:
            local_session.close()


@listen(MessageCreate)
async def on_boost_system_message(event: MessageCreate):
    """Record a boost's slot count from Discord's own boost system message.

    This is the ONLY per-member slot signal Discord offers: ``content`` on a
    type 8/9/10/11 message is the booster's cumulative boost count. It matters
    most for the case member-list enumeration cannot see at all — a member
    placing a second boost, which leaves ``premium_since`` untouched so
    MemberUpdate never fires.
    """
    if not nitro_attribution.process_nitro_boosts_enabled():
        return
    try:
        message = event.message
        if message is None or str(getattr(message, "guild", None) and message.guild.id) != str(
            nitro_attribution.MAIN_GUILD_ID
        ):
            return
        # Reuse the pure parser so bot + history scan agree on the semantics.
        parsed = nitro_attribution.boost_count_from_message({
            "type": int(message.type),
            "content": message.content,
            "author": {"id": str(message.author.id)} if message.author else {},
        })
        if parsed is None:
            return
        booster_id, slots = parsed

        def _db():
            with Session() as s:
                ok = nitro_attribution.record_observed_boost_count(s, booster_id, slots)
                s.commit()
                return ok

        recorded = await asyncio.to_thread(_db)
        print(f"[nitro] boost message: {booster_id} -> {slots} slot(s) (recorded={recorded})")
        _nitro_dirty.set()  # re-credit with the new slot count
    except Exception as e:
        print(f"[nitro] boost message handling failed: {e}")


async def run_nitro_reconcile(deep_scan: bool = False):
    """Enumerate current boosters of the main guild and reconcile per-group
    nitro credit legs. DB work runs off the event loop.

    Three signals feed this (see services/nitro_attribution.py): the member list
    (who boosts), the boost system messages (how many slots each placed), and
    ``premium_subscription_count`` (the authoritative total, used as the ceiling
    and to report slots nothing could attribute).
    """
    global _boosters_seeded, _boost_history_scanned
    boosters = await nitro_attribution.fetch_booster_discord_ids(bot.http)
    state = await nitro_attribution.fetch_guild_boost_state(bot.http)

    observed = {}
    if state.get("boost_messages_enabled"):
        # Full history once per process (seeds everything the live listener
        # missed while we were down); a shallow tail on later passes.
        full = deep_scan or not _boost_history_scanned
        observed = await nitro_attribution.fetch_boost_message_counts(
            bot.http, state["system_channel_id"], max_pages=60 if full else 3
        )
        if full:
            _boost_history_scanned = True
    else:
        print("[nitro] boost system messages are disabled — slot counts rely on overrides.")

    def _db():
        with Session() as s:
            return nitro_attribution.run_reconcile(
                s, boosters, observed_counts=observed, guild_total=state.get("total")
            )

    stats = await asyncio.to_thread(_db)
    # Seed the known-booster set so the boost-time DM/announce fires only for
    # genuinely new boosters (self-heals any adds/removes the events missed).
    _known_boosters.clear()
    _known_boosters.update(str(b) for b in boosters)
    _boosters_seeded = True
    print(f"[nitro] reconcile complete: {stats}")
    if stats.get("unattributed"):
        print(
            f"[nitro] WARNING: {stats['unattributed']} boost slot(s) of "
            f"{stats.get('guild_total')} could not be attributed to a member — "
            f"assign them on /admin/nitro-boosts."
        )
    return stats


def _nitro_reconcile_requested() -> bool:
    """True (and clears) when the admin dashboard asked for an immediate pass.

    An override written by the web API would otherwise wait out the hour-long
    tick before the group's credit moved.
    """
    try:
        from utils.redis import RedisClient

        client = RedisClient().client
        return bool(client and client.getdel(nitro_attribution.RECONCILE_REQUEST_KEY))
    except Exception:
        return False


async def _nitro_scheduler():
    """Periodic + event-triggered nitro-boost reconciler. The interval bounds
    staleness; boost-change events trigger an earlier (debounced) pass."""
    if not nitro_attribution.process_nitro_boosts_enabled():
        print("[nitro] PROCESS_NITRO_BOOSTS disabled — reconciler not started.")
        return
    await asyncio.sleep(60)  # let the gateway connect + member cache warm
    while not shutdown_event.is_set():
        try:
            await run_nitro_reconcile()
        except Exception as e:
            print(f"[nitro] reconcile failed: {e}")
        try:
            # Poll for an admin-requested pass while waiting out the interval,
            # so a manual override lands in minutes rather than within the hour.
            deadline = time.monotonic() + NITRO_RECONCILE_SECONDS
            while time.monotonic() < deadline:
                remaining = deadline - time.monotonic()
                try:
                    await asyncio.wait_for(
                        _nitro_dirty.wait(), timeout=min(_NITRO_POLL_SECONDS, remaining)
                    )
                    await asyncio.sleep(_NITRO_DEBOUNCE_SECONDS)  # coalesce a burst
                    break
                except asyncio.TimeoutError:
                    if await asyncio.to_thread(_nitro_reconcile_requested):
                        break
        finally:
            _nitro_dirty.clear()


# --- Tier + Bug Tester Discord roles (services/discord_roles.py) ------------------
# Every minute the wanted role set is re-read from the database, which is cheap.
# The member list is fetched and diffed when that set changes, when someone
# joins the main server, on a Redis request (/bug-tester, or a tester roster
# applied on a dev instance — polled every few seconds), and at least every
# _ROLE_SYNC_FULL_SECONDS, so an edit made by hand in Discord is also undone.
_role_sync_dirty = asyncio.Event()
_role_sync_started = False
_ROLE_SYNC_CHECK_SECONDS = 60
_ROLE_SYNC_FULL_SECONDS = 900
_ROLE_SYNC_DEBOUNCE_SECONDS = 10
_ROLE_SYNC_REQUEST_POLL_SECONDS = 5


@listen(MemberAdd)
async def on_member_add(event: MemberAdd):
    """Someone joining the main server may already be owed a role."""
    try:
        if str(event.guild_id) == str(discord_roles.MAIN_GUILD_ID):
            _role_sync_dirty.set()
            await asyncio.to_thread(discord_membership.mark_joined, event.member.id)
    except Exception as e:
        print(f"[roles] member join handling failed: {e}")
    try:
        if str(event.guild_id) in _evsrv_guilds:
            await asyncio.to_thread(_evsrv_wake, str(event.guild_id), str(event.member.id))
            _evsrv_dirty.set()
    except Exception as e:
        print(f"[evsrv-roles] member join handling failed: {e}")


# --- Clan roles in event servers (services/event_server_roles.py) -----------------
# A pass per event server when someone joins one, when who-should-have-what
# changes (checked every minute from the database) and every few minutes anyway.
_evsrv_dirty = asyncio.Event()
_evsrv_started = False
_evsrv_guilds: set = set()
_EVSRV_CHECK_SECONDS = 60
_EVSRV_FULL_SECONDS = 300
_EVSRV_DEBOUNCE_SECONDS = 3


def _evsrv_wake(guild_id: str, discord_id: str) -> None:
    """A joiner the core bot is waiting on gets their roster role on its next pass."""
    from utils.redis import redis_client
    with Session() as s:
        n = event_server_roles.wake_absentees(s, redis_client.client, guild_id, discord_id)
    if n:
        print(f"[evsrv-roles] {discord_id} joined {guild_id}: woke {n} roster row(s)")


def _evsrv_load():
    from services import feature_flags
    with Session() as s:
        if not feature_flags.is_enabled("event_server_clan_roles", session=s):
            return None, {}, {}
        wants = event_server_roles.load_wants(s)
        reserved = {g: event_server_roles.roster_role_ids(s, g) for g in wants}
        access = {g: event_server_roles.load_channel_access(s, g) for g in wants}
        return wants, reserved, access


async def _evsrv_fetch_members(http, guild_id):
    return await discord_roles.fetch_guild_members(http, guild_id)


async def _evsrv_loop():
    from utils.redis import redis_client
    await asyncio.sleep(60)  # let the gateway settle first
    last_sig = None
    last_full = 0.0
    while not shutdown_event.is_set():
        try:
            wants, reserved, access = await asyncio.to_thread(_evsrv_load)
            if wants is None:
                _evsrv_guilds.clear()
            else:
                _evsrv_guilds.clear()
                _evsrv_guilds.update(wants.keys())
                sig = (event_server_roles.wants_signature(wants)
                       + event_server_roles.access_signature(access))
                due = (_evsrv_dirty.is_set() or sig != last_sig
                       or time.monotonic() - last_full >= _EVSRV_FULL_SECONDS)
                if due:
                    _evsrv_dirty.clear()
                    clean = True
                    for guild_id, clans in wants.items():
                        try:
                            stats = await event_server_roles.sync_guild(
                                bot.http, redis_client.client, guild_id, clans,
                                reserved.get(guild_id, {}), _evsrv_fetch_members,
                                access.get(guild_id))
                            if any(stats.get(k) for k in ("created", "renamed", "added", "removed", "overwrites",
                                                          "errors", "deferred", "held_back")):
                                print(f"[evsrv-roles] {guild_id}: {stats}")
                            if stats.get("errors") or stats.get("deferred") or stats.get("held_back"):
                                clean = False
                        except Exception as e:
                            clean = False
                            print(f"[evsrv-roles] pass for {guild_id} failed: {e}")
                    last_full = time.monotonic()
                    last_sig = sig if clean else None
        except Exception as e:
            # A failed read raises before any plan, so nothing is removed on a
            # partial read.
            print(f"[evsrv-roles] sync failed: {e}")
            last_sig = None
        deadline = time.monotonic() + _EVSRV_CHECK_SECONDS
        while not shutdown_event.is_set() and time.monotonic() < deadline:
            try:
                await asyncio.wait_for(_evsrv_dirty.wait(),
                                       timeout=max(0.1, deadline - time.monotonic()))
                await asyncio.sleep(_EVSRV_DEBOUNCE_SECONDS)  # coalesce a burst of joins
                break
            except asyncio.TimeoutError:
                break


@listen(MemberRemove)
async def on_member_remove(event: MemberRemove):
    """Keep the cached member set (services/discord_membership.py) current."""
    try:
        if str(event.guild_id) == str(discord_roles.MAIN_GUILD_ID):
            await asyncio.to_thread(discord_membership.mark_left, event.member.id)
    except Exception as e:
        print(f"[roles] member leave handling failed: {e}")


def _load_desired_roles():
    with Session() as s:
        return discord_roles.desired_role_keys(discord_roles.load_role_inputs(s))


async def run_role_sync(desired, dry_run: bool) -> dict:
    role_map = discord_roles.load_role_map()
    if not role_map:
        return {"skipped": "no role map"}
    members = await discord_roles.fetch_guild_members(bot.http)
    try:
        # The site's "join our Discord" nudge reads this (web_api never
        # talks to Discord); the full listing is the authoritative refresh.
        await asyncio.to_thread(
            discord_membership.replace_members,
            discord_membership.ids_from_member_objects(members),
        )
    except Exception as e:
        print(f"[roles] member cache refresh failed: {e}")
    plan = discord_roles.plan_role_changes(
        desired, members, role_map, max_removals=discord_roles.max_removals_per_pass()
    )
    if plan.held_back:
        print(
            f"[roles] WARNING: {len(plan.held_back)} removals exceed the per-pass limit and were held "
            f"back; review with scripts/sync_discord_roles.py"
        )
    if dry_run:
        stats = {"would_add": len(plan.adds), "would_remove": len(plan.removes)}
        for discord_id, key in plan.adds:
            print(f"[roles] dry-run: + {key} {discord_id}")
        for discord_id, key in plan.removes:
            print(f"[roles] dry-run: - {key} {discord_id}")
    else:
        stats = await discord_roles.apply_role_plan(bot.http, plan, role_map)
    stats["held_back"] = len(plan.held_back)
    if plan.adds or plan.removes or plan.held_back:
        print(f"[roles] sync {'dry-run ' if dry_run else ''}complete: {stats}")
    return stats


async def _role_sync_scheduler():
    mode = discord_roles.sync_mode()
    if mode == "off":
        print("[roles] DISCORD_ROLE_SYNC=off — role sync not started.")
        return
    await asyncio.sleep(90)  # let the gateway settle first
    last_desired = None
    last_full = 0.0
    while not shutdown_event.is_set():
        try:
            desired = await asyncio.to_thread(_load_desired_roles)
            requested = await asyncio.to_thread(discord_roles.consume_sync_request)
            due = (
                requested
                or _role_sync_dirty.is_set()
                or desired != last_desired
                or time.monotonic() - last_full >= _ROLE_SYNC_FULL_SECONDS
            )
            if due:
                _role_sync_dirty.clear()
                stats = await run_role_sync(desired, dry_run=(mode == "dry-run"))
                last_full = time.monotonic()
                # A pass with transient failures runs again at the next check.
                clean = not (stats.get("errors") or stats.get("deferred"))
                last_desired = desired if clean else None
        except Exception as e:
            # A failed database read raises before any plan exists, so no
            # role is ever removed on the strength of a partial read. The next
            # successful read differs from last_desired (None), so a join that
            # arrived meanwhile is still covered.
            print(f"[roles] sync failed: {e}")
            last_desired = None
            _role_sync_dirty.clear()
        await _wait_for_role_sync_trigger()


async def _wait_for_role_sync_trigger():
    """Sleep until the next check is due: a member join, a sync request, or the minute.

    A request is only peeked here (every few seconds, instead of once a minute)
    so the role follows the badge almost at once; the pass itself consumes it.
    """
    deadline = time.monotonic() + _ROLE_SYNC_CHECK_SECONDS
    while not shutdown_event.is_set():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        try:
            await asyncio.wait_for(_role_sync_dirty.wait(),
                                   timeout=min(_ROLE_SYNC_REQUEST_POLL_SECONDS, remaining))
            await asyncio.sleep(_ROLE_SYNC_DEBOUNCE_SECONDS)  # coalesce a burst of joins
            return
        except asyncio.TimeoutError:
            pass
        if await asyncio.to_thread(discord_roles.sync_requested):
            return


# Add retry decorator for database operations
def retry_on_database_error(max_retries=3, delay=1):
    """Decorator to retry database operations on connection failures"""
    def decorator(func):
        async def wrapper(*args, **kwargs):
            last_exception = None
            for attempt in range(max_retries):
                try:
                    return await func(*args, **kwargs)
                except (OperationalError, DisconnectionError, InterfaceError, InternalError, DBAPIError) as e:
                    last_exception = e
                    if is_retryable_database_error(e):
                        retry_delay = delay * (attempt + 1)
                        print(f"Retryable database error on attempt {attempt + 1}: {e}. Retrying in {retry_delay}s...")
                        try:
                            # Drop pooled connections so retries do not reuse a corrupted socket.
                            db_engine.dispose()
                        except Exception as dispose_error:
                            print(f"Failed to dispose DB engine during retry: {dispose_error}")
                        if attempt < max_retries - 1:  # Don't sleep on the last attempt
                            await asyncio.sleep(retry_delay)
                        continue
                    else:
                        raise  # Re-raise if it's not a connection issue
                except Exception as e:
                    # For non-database errors, don't retry
                    raise
            
            # If we get here, all retries failed
            print(f"All {max_retries} database retry attempts failed")
            raise last_exception
        return wrapper
    return decorator



@retry_on_database_error(max_retries=3, delay=1)
async def process_submission_with_session(submission_type, embed_data):
    """Process a submission with a fresh database session.

    Routing, raid dedupe, video linking and outcome marking are all borrowed
    from the API intake path rather than reimplemented, so this transport
    stays 1:1 with it. Imported lazily: api.routes.webhook pulls in Quart.
    """
    from api.routes.webhook import (
        _link_video_to_submission,
        _mark_submission_outcome,
        _try_attach_video_url_to_drop,
    )
    from data.submissions.common import SubmissionResponse
    from data.submissions.raid_dedupe import duplicate_reject_message

    world_type = _normalize_world_type(embed_data.get("world_type"))
    embed_data["world_type"] = world_type
    normalized_submission_type = _normalize_submission_type(submission_type)
    session = Session()
    try:
        success = False
        if world_type == SEASONAL_WORLD_TYPE:
            from services.seasonal_state import is_seasonal_active
            if is_seasonal_active():
                result = await dispatch_submission(
                    normalized_submission_type,
                    embed_data,
                    session,
                    world_type=SEASONAL_WORLD_TYPE,
                )
            else:
                # Global kill switch (admin panel): skip seasonal processing.
                result = None
            success = True
        elif world_type == HARDCORE_WORLD_TYPE:
            # Stored apart from the main game (data/submissions/hardcore.py).
            result = await dispatch_submission(
                normalized_submission_type,
                embed_data,
                session,
                world_type=HARDCORE_WORLD_TYPE,
            )
            success = True
        elif world_type != MAIN_WORLD_TYPE:
            result = None
            success = True
        elif normalized_submission_type not in SUPPORTED_TYPES:
            # Mirror the API path: record the rejection rather than dropping the
            # submission on the floor, so a type this reader cannot route is
            # visible in /check instead of vanishing.
            print(f"Unsupported submission type on webhook path: {normalized_submission_type!r}")
            result = SubmissionResponse(
                False, f"Unsupported submission type: {normalized_submission_type}"
            )
        else:
            # A re-looted raid chest double-counts GP and KC if processed twice.
            # The API path rejects these before dispatch; so must this one.
            dup_message = duplicate_reject_message(embed_data)
            if normalized_submission_type == "drop" and dup_message:
                result = SubmissionResponse(False, dup_message)
            else:
                await _link_video_to_submission(embed_data, session)
                result = await dispatch_submission(
                    normalized_submission_type, embed_data, session
                )
                if normalized_submission_type == "drop":
                    await _try_attach_video_url_to_drop(embed_data, session)
                success = True

        # Commit the session if everything succeeded
        session.commit()
        _mark_submission_outcome(embed_data, normalized_submission_type, result)
        try:
            metrics.record_request(normalized_submission_type, success, app="webhook_bot")
            #print(f"Recorded request: {submission_type} {success}")
        except Exception:
            #print(f"Error recording request: {submission_type} {success}")
            pass
        if success:
            _record_status_metrics(embed_data)
            _record_plugin_version(embed_data)
            _record_last_seen(embed_data)
        return result
        
    except Exception as e:
        # Rollback on any error
        try:
            session.rollback()
        except Exception as rollback_error:
            print(f"Rollback failed for {submission_type}: {rollback_error}")
        #print(f"Error processing {submission_type}: {e}")
        try:
            metrics.record_request(normalized_submission_type, False, app="webhook_bot")
        except Exception:
            pass
        raise
    finally:
        # Always close the session
        session.close()
        # Also release the module-global scoped session: helpers deep in the
        # processor chain (db.ops, utils.embeds, ...) fall back to it for
        # reads, which autobegins a transaction this handler never ends. Left
        # alone, that idle transaction (and its metadata locks) survives until
        # the next unrelated commit on this thread — or forever (same failure
        # mode as the 2026-07-16 player-updates 20h idle-trx incident).
        # remove() closes the thread-local session and rolls back any open
        # read transaction; the next fallback use transparently gets a fresh
        # one, so per-cycle cleanup here is safe.
        try:
            from db.models import session as _scoped_session
            _scoped_session.remove()
        except Exception:
            pass

def _flag_bundle_duplicates(embed_dicts) -> None:
    """Fingerprint one payload's embeds for content-level duplicates.

    Mirrors the two passes the API intake runs over ``processed_items`` before
    dispatch. Both are bundle-level: they group embeds by (acc_hash, source,
    world) and flag repeats of a bundle already seen, so they have nothing to
    compare against unless the whole message is handed to them at once.
    Without this, a re-looted raid chest or a multi-part boss kill arriving on
    the webhook transport double-counts GP, KC and event task progress.
    """
    try:
        from data.submissions.raid_dedupe import (
            flag_multipath_loot_duplicates,
            flag_raid_reloot_duplicates,
        )

        reflagged = flag_raid_reloot_duplicates(embed_dicts)
        if reflagged:
            print(f"Flagged {reflagged} raid re-loot duplicate embed(s) in webhook payload")
        multipath_flagged = flag_multipath_loot_duplicates(embed_dicts)
        if multipath_flagged:
            print(f"Flagged {multipath_flagged} multi-path boss duplicate embed(s) in webhook payload")
    except Exception as e:
        # Fail open: a dedupe outage must not stop submissions being recorded.
        print(f"Bundle duplicate flagging failed: {e}")


def _embed_to_dict(embed: Embed):
    if embed.fields:
        data = {f.name: f.value for f in embed.fields}
        # Receive-time keys are set by our replay code only; a client field
        # with one of these names must not date its own row.
        from utils.replay_stamp import strip_client_stamp_fields
        strip_client_stamp_fields(data)
        # Config snapshots carry their JSON here (too big for embed fields);
        # same key as api.routes.webhook.process_webhook_data.
        if embed.description:
            data["_embed_description"] = embed.description
        return data
    return {}


def build_message_bundle(message) -> list:
    """One Discord message -> its ``[(submission_type, embed_data)]`` bundle.

    Split out of :func:`on_message_create` so the live listener and
    ``scripts/replay_webhook_window.py`` reconstruct payloads through the exact
    same code. A replay that reimplemented this would drift from intake the way
    the per-transport dispatch copies did (see data/submissions/dispatch.py).
    """
    pending = []
    embed_datas = []
    for embed in message.embeds:
        embed_data = _embed_to_dict(embed)
        if not embed_data:
            continue
        if message.attachments:
            for attachment in message.attachments:
                if attachment.url:
                    embed_data['attachment_url'] = attachment.url
                    embed_data['attachment_type'] = attachment.content_type

        field_names = [field.name for field in embed.fields]
        field_values = [field.value.lower().strip() for field in embed.fields]
        # Opened Wilderness loot keys ("Loot Chest") must reach
        # collapse_pvp_bundle below, which files them as PvP loot. This
        # loop used to skip them, so no webhook user's keys were ever recorded.

        # Transport flag for the DB rows only (API vs webhook intake).
        # The events engine no longer derives plugin-vs-manual from
        # this: processors stamp the event envelope's used_api from
        # intake_source, so webhook-path plugin traffic still counts
        # as plugin under confirm_non_api / api_only policies.
        embed_data['used_api'] = False
        embed_data['world_type'] = _normalize_world_type(embed_data.get("world_type"))
        embed_data["_title"] = embed.title
        embed_data["_field_names"] = field_names
        embed_data["_field_values"] = field_values
        embed_datas.append(embed_data)

    # A player kill is one embed per item; fold them into a single pvp_kill
    # exactly as process_webhook_data does for the other two transports.
    from data.submissions.pvp import collapse_pvp_bundle

    for embed_data in collapse_pvp_bundle(embed_datas):
        title = embed_data.pop("_title", None)
        field_names = embed_data.pop("_field_names", None)
        field_values = embed_data.pop("_field_values", None)
        submission_type = resolve_submission_type(
            embed_data.get("type"), title, field_names, field_values
        )
        if submission_type:
            pending.append((submission_type, embed_data))
    return pending


async def process_message_bundle(message, bundle=None) -> int:
    """Dispatch one message's embeds as a bundle; returns the number dispatched.

    One Discord message is one plugin payload, so its embeds are collected and
    fingerprinted as a bundle before any of them is dispatched — the raid
    re-loot and multi-part-boss passes are bundle-level by contract and cannot
    flag anything if embeds are dispatched one at a time.

    ``bundle`` lets a caller hand in the payloads it already built and adjusted,
    instead of having them silently rebuilt from the message here. The replay
    tool relies on it: it stamps each payload with the message's original
    timestamp, and a rebuild would discard those edits and re-date every
    recovered row to whenever the backfill ran.
    """
    pending = build_message_bundle(message) if bundle is None else bundle
    if not pending:
        return 0

    _flag_bundle_duplicates([data for _, data in pending])

    from utils.account_turns import account_key, account_turn

    dispatched = 0
    # One account's submissions take turns: two of them in flight at once can
    # freeze this whole bot on a row lock (utils/account_turns.py).
    async with account_turn(account_key(pending[0][1])):
        for submission_type, embed_data in pending:
            try:
                await process_submission_with_session(submission_type, embed_data)
                dispatched += 1
            except Exception as e:
                print(f"Failed to process submission after retries: {e}")
                # Continue processing other embeds even if one fails
    return dispatched


@interactions.listen(MessageCreate)
async def on_message_create(event: MessageCreate):
    bot: interactions.Client = event.bot
    if not bot.is_ready:
        return
    
    if isinstance(event, Message):
        message = event
    else:
        message = event.message
        
    if message.author.system:  # or message.author.bot:
        return
    if message.author.id == bot.user.id:
        return
    if message.channel.type == ChannelType.DM or message.channel.type == ChannelType.GROUP_DM:
        return

    if str(message.guild.id) in (str(guild) for guild in target_guilds) or message.guild.id == os.getenv("DISCORD_GUILD_ID"):
        await process_message_bundle(message)
        # Where the next startup catch-up resumes from (services/webhook_catchup).
        webhook_catchup.note_seen(message)
    else:
        print(f"Message is not in the target guilds: {message.guild.id}")

        
def _record_status_metrics(embed_data) -> None:
    """Status-channel counters (#status) for the legacy Discord-webhook path."""
    try:
        from services.status_metrics import SOURCE_WEBHOOK, player_key, record_processed

        record_processed(
            SOURCE_WEBHOOK,
            player_key(
                embed_data.get("player"),
                embed_data.get("player_name"),
                embed_data.get("acc_hash"),
            ),
        )
    except Exception:
        pass


def _record_plugin_version(embed_data) -> None:
    """Note which plugin version this account is running, for the tester
    pages (utils/plugin_versions.py). Fail-open, like the counters above."""
    try:
        from utils.plugin_versions import record_sighting

        record_sighting(embed_data)
    except Exception:
        pass


def _record_last_seen(embed_data) -> None:
    """Stamp when this account's plugin was last seen, for the data API's
    identity.last_seen (utils/player_last_seen.py). Fail-open."""
    try:
        from utils.player_last_seen import record_submission

        record_submission(embed_data)
    except Exception:
        pass


_status_heartbeat_started = False


async def _status_heartbeat_loop():
    """Liveness signal for the #status channel: beat only while connected, so
    the panel flips to Offline within ~3 minutes of this bot going down."""
    while True:
        try:
            if bot.is_ready:
                from services.status_metrics import HEARTBEAT_WEBHOOK_BOT, heartbeat

                heartbeat(HEARTBEAT_WEBHOOK_BOT)
        except Exception:
            pass
        await asyncio.sleep(60)


async def _run_webhook_catchup():
    try:
        await webhook_catchup.run_catchup(
            bot, [str(g) for g in target_guilds],
            build_message_bundle, process_message_bundle,
        )
    except Exception as e:
        print(f"[WebhookCatchup] failed: {e}")


@interactions.listen(Startup)
async def on_startup(event: Startup):

    # Load extensions first (they don't require database)
    try:
        bot.load_extension("services.ticket_system")
    except Exception as e:
        print(f"Error loading extensions: {e}")
    try:
        bot.load_extension("services.suggestion_sync")
    except Exception as e:
        print(f"Error loading suggestion sync: {e}")
    # Start the nitro-boost reconciler once (Startup can re-fire on reconnects).
    global _nitro_scheduler_started
    if not _nitro_scheduler_started:
        _nitro_scheduler_started = True
        asyncio.create_task(_nitro_scheduler())
    global _role_sync_started
    if not _role_sync_started:
        _role_sync_started = True
        asyncio.create_task(_role_sync_scheduler())
    global _evsrv_started
    if not _evsrv_started:
        _evsrv_started = True
        asyncio.create_task(_evsrv_loop())
    global _reaction_roles_started
    if not _reaction_roles_started:
        _reaction_roles_started = True
        asyncio.create_task(_reaction_roles_loop())
    global _status_heartbeat_started
    if not _status_heartbeat_started:
        _status_heartbeat_started = True
        asyncio.create_task(_status_heartbeat_loop())
    # Replay whatever was posted to the webhook channels while this bot was
    # down. Runs on every Startup (they re-fire on reconnects, which can lose
    # events too); the watermark makes a no-gap run one history call per
    # channel, and a run already in progress makes the next one a no-op.
    asyncio.create_task(_run_webhook_catchup())
    # Then handle database operations with proper session management
    player_count = 0
    local_session = Session()
    try:
        
        player_count = local_session.query(Player.player_id).count()
        await bot.change_presence(status=interactions.Status.ONLINE,
                            activity=interactions.Activity(name=f" ~{player_count} players", type=interactions.ActivityType.WATCHING))
    except (OperationalError, DisconnectionError) as e:
        await bot.change_presence(status=interactions.Status.ONLINE,
                            activity=interactions.Activity(name="DropTracker Bot", type=interactions.ActivityType.WATCHING))
    except Exception as e:
        print(f"Unexpected error during startup: {e}")
        await bot.change_presence(status=interactions.Status.ONLINE,
                            activity=interactions.Activity(name="DropTracker Bot", type=interactions.ActivityType.WATCHING))
    finally:
        local_session.close()
    
    

# --- Reaction roles (services/reaction_roles.py) --------------------------------
# A reaction grants its role at once; the backfill re-reads every reactor at
# startup and then every RECONCILE_SECONDS, which covers reactions made before
# the feature existed and any made while this bot was down.
_reaction_roles_started = False


@interactions.listen(MessageReactionAdd)
async def on_message_reaction_add(event: MessageReactionAdd):
    try:
        spec = reaction_roles.match(getattr(event.message, "id", None), getattr(event.emoji, "id", None))
        if spec is None or event.author is None or getattr(event.author, "bot", False):
            return
        if spec.role_id in {str(r) for r in (getattr(event.author, "_role_ids", None) or ())}:
            return
        result = await reaction_roles.grant(bot.http, spec, event.author.id)
        print(f"[reaction-roles] {spec.key}: {event.author.id} reacted -> {result}")
    except Exception as e:
        print(f"[reaction-roles] reaction handling failed: {e}")


async def _reaction_roles_loop():
    await asyncio.sleep(60)  # let the gateway settle first
    while not shutdown_event.is_set():
        results = await reaction_roles.reconcile_all(bot.http)
        for key, stats in results.items():
            if stats.get("to_grant") or stats.get("failed"):
                print(f"[reaction-roles] {key} backfill: {stats}")
        try:
            await asyncio.wait_for(shutdown_event.wait(), timeout=reaction_roles.RECONCILE_SECONDS)
        except asyncio.TimeoutError:
            pass

async def main():
    """Main function with systemd watchdog integration"""
    global watchdog
    
    # Setup signal handlers
    setup_signal_handlers()
    
    # Initialize systemd watchdog. It restarts the bot only when the event loop
    # stalls: health_check() is False during every start, gateway reconnect
    # and in-process client rebuild below, and a stopped client is already
    # rebuilt here. No stall has lasted past one check (2026-09-07 to
    # 09-15); 20 stalled checks take 7.5 min.
    watchdog = SystemdWatchdog(restart_after_stalls=20)
    watchdog.set_health_check(health_check)
    
    try:
        async with watchdog:
            # Notify systemd that we're ready
            await watchdog.notify_ready()
            print("Systemd watchdog initialized and ready notification sent")

            shutdown_wait_task = asyncio.create_task(shutdown_event.wait())
            consecutive_failures = 0

            while not shutdown_event.is_set():
                started_at = time.monotonic()
                bot_task = asyncio.create_task(bot.astart(token=bot_token))

                done, pending = await asyncio.wait(
                    [bot_task, shutdown_wait_task],
                    return_when=asyncio.FIRST_COMPLETED
                )

                if shutdown_wait_task in done:
                    print("Shutdown requested, stopping bot...")
                    if not bot_task.done():
                        bot_task.cancel()
                    try:
                        await bot_task
                    except asyncio.CancelledError:
                        pass
                    except Exception as shutdown_error:
                        print(f"Bot raised while shutting down: {shutdown_error}")
                    break

                bot_error = None
                if bot_task.done():
                    try:
                        bot_error = bot_task.exception()
                    except asyncio.CancelledError:
                        bot_error = None

                # A long stable run means the previous failures were transient.
                if time.monotonic() - started_at > 120:
                    consecutive_failures = 0
                consecutive_failures += 1
                restart_delay = min(60, 2 ** min(consecutive_failures, 5))
                if bot_error:
                    print(f"Bot crashed unexpectedly (attempt {consecutive_failures}): {bot_error}")
                else:
                    print(f"Bot task exited unexpectedly without exception (attempt {consecutive_failures}).")

                await shutdown_bot_client()
                if shutdown_event.is_set():
                    break
                print(f"Restarting bot in {restart_delay}s...")
                await asyncio.sleep(restart_delay)
                rebuild_bot_client()

            if not shutdown_wait_task.done():
                shutdown_wait_task.cancel()
                try:
                    await shutdown_wait_task
                except asyncio.CancelledError:
                    pass

            await shutdown_bot_client()
            print("Webhook bot shutting down gracefully...")
            
    except KeyboardInterrupt:
        print("Received keyboard interrupt")
    except Exception as e:
        print(f"Fatal error in main: {e}")
        raise
    finally:
        print("Webhook bot cleanup completed")

if __name__ == "__main__":
    asyncio.run(main())