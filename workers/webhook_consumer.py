import asyncio
import json
import logging
import os
import signal
import sys
import time
import traceback

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import redis as _redis
from dotenv import load_dotenv

load_dotenv()

from utils.sentry import init_sentry

init_sentry("droptracker-webhook-consumer")

logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] %(levelname)s %(message)s",
)
log = logging.getLogger("webhook_consumer")

# FIFO orientation: the acceptor LPUSHes (left = newest), workers BRPOPLPUSH
# from the right (right = oldest). Both ends matter — with producer and
# consumer on the SAME end this list is a stack, and a stack strands its far
# end: a burst the consumer can't match becomes a frozen block that ages in
# place while newer arrivals process instantly (2026-08-28: ~3.7k entries
# stuck for 14.8h while the depth gauge sat "constant"). Requeues LPUSH (back
# of the line); reclaim LMOVEs RIGHT->RIGHT (oldest work resumes first);
# the disk spool drains via RPUSH (its entries predate the live queue).
QUEUE_KEY = "webhook:queue"
# In-flight entries live here between the pop and the end of _process_entry.
# BRPOPLPUSH makes that move atomic, so a SIGKILL / OOM / power loss leaves the
# entry recoverable instead of destroying the only copy of a submission the API
# already told the plugin it had ACCEPTED. Same shape as event_consumer's
# PROCESSING list, which documents this as the fix for exactly this window.
PROCESSING_KEY = "webhook:processing"
# Entries that raise out of _process_entry land here instead of vanishing.
DEAD_KEY = "webhook:dead"
DEAD_MAX = 10_000
BLPOP_TIMEOUT = 5
# Concurrency model: N worker coroutines on one event loop, each running the
# same blpop -> _process_entry loop. The worker count IS the concurrency
# bound; every in-flight entry has its own SQLAlchemy session (Session() is a
# plain sessionmaker) exactly like bots/webhook_bot.py's concurrent message
# handling. The serial consumer's ~40k drops/hour ceiling put the queue hours
# behind at evening peak (2026-07-31: 107 min).
NUM_WORKERS = max(1, min(32, int(os.getenv("WEBHOOK_CONSUMER_WORKERS", "6"))))
TEMP_DIR = os.getenv("WEBHOOK_TEMP_DIR", "/tmp/webhook_uploads")
_REDIS_PW = os.getenv("DB_PASS")

# Entries currently being processed across all workers. Only mutated between
# awaits on the single event loop, so no lock is needed.
_in_flight = 0


def _get_redis():
    return _redis.Redis(host="127.0.0.1", port=6379, db=0, password=_REDIS_PW)


def _record_status_metrics(processed_data) -> None:
    """Status-channel counters (#status). Fail-open; never blocks processing."""
    try:
        from services.status_metrics import SOURCE_API, player_key, record_processed

        record_processed(
            SOURCE_API,
            player_key(
                processed_data.get("player"),
                processed_data.get("player_name"),
                processed_data.get("acc_hash"),
            ),
        )
    except Exception:
        pass


def _record_plugin_version(processed_data) -> None:
    """Note which plugin version this account is running, for the tester
    pages (utils/plugin_versions.py). Fail-open; never blocks processing."""
    try:
        from utils.plugin_versions import record_sighting

        record_sighting(processed_data)
    except Exception:
        pass


def _record_last_seen(processed_data) -> None:
    """Stamp when this account's plugin was last seen, for the data API's
    identity.last_seen (utils/player_last_seen.py). Fail-open."""
    try:
        from utils.player_last_seen import record_submission

        record_submission(processed_data)
    except Exception:
        pass


def _status_heartbeat(r) -> None:
    try:
        from services.status_metrics import HEARTBEAT_CONSUMER, heartbeat

        heartbeat(HEARTBEAT_CONSUMER, r=r)
    except Exception:
        pass


class _TempFileUpload:
    def __init__(self, file, filename, content_type):
        self.file = file
        self.filename = filename
        self.content_type = content_type


def _push_plugin_notice(db_session, processed_data, response) -> None:
    """Deliver the processor's `notice` to the player's plugin inbox.

    Queue mode acknowledges /webhook before processing, so the response
    `notice` field the plugin used to render as in-game chat never reaches it.
    This restores that channel via the notification inbox
    (services/plugin_notifications, type "submission_notice"). Best-effort.
    """
    try:
        notice = getattr(response, "notice", None) if response else None
        if not notice:
            return
        acc_hash = processed_data.get("acc_hash")
        if not acc_hash:
            return
        from db.models import Player
        from services.plugin_notifications import push_submission_notice

        player = (
            db_session.query(Player)
            .filter(Player.account_hash == str(acc_hash))
            .first()
        )
        if player:
            push_submission_notice(player.player_id, notice)
    except Exception as e:
        # A failed read leaves the shared session with a pending rollback;
        # clear it so the next entry in the batch isn't poisoned.
        try:
            db_session.rollback()
        except Exception:
            pass
        log.debug("plugin notice push failed: %s", e)


#: Resolved once per process — the answer cannot change without a restart, and
#: the check costs a DB query we do not want on every mirrored submission.
_mirror_sink_cache = {"resolved": False, "value": None}


def _validate_mirror_sink():
    """Resolve MIRROR_SINK_GROUP_ID, or explain why it cannot be trusted.

    Returns ``(group_id, None)`` or ``(None, reason)``. Every failure path
    returns None: a typo here would aim live production traffic at a real
    clan's Discord, which is the exact outcome the mirror exists to avoid, so
    "cannot confirm it is safe" and "is not safe" have to mean the same thing.
    """
    from utils.dev_guild_guard import allowed_guild_ids, is_dev_mode

    if not is_dev_mode():
        return None, "this is not a dev instance (STATE/STATUS is not 'dev')"

    raw = (os.getenv("MIRROR_SINK_GROUP_ID") or "").strip().strip('"').strip("'")
    if not raw:
        return None, "MIRROR_SINK_GROUP_ID is unset"
    try:
        sink_id = int(raw)
    except ValueError:
        return None, f"MIRROR_SINK_GROUP_ID={raw!r} is not an integer"

    allowed = allowed_guild_ids()
    if not allowed:
        return None, "DEV_ALLOWED_GUILDS is unset, so no guild can be confirmed safe"

    from api.core import get_db_session
    from db.models import Group

    db_session = get_db_session()
    try:
        guild_id = (
            db_session.query(Group.guild_id).filter(Group.group_id == sink_id).scalar()
        )
    finally:
        db_session.close()

    if guild_id is None:
        return None, f"group {sink_id} does not exist, or has no guild"
    if int(guild_id) not in allowed:
        return None, (
            f"group {sink_id} lives in guild {guild_id}, which is not in "
            "DEV_ALLOWED_GUILDS — that is a real clan's Discord"
        )
    return sink_id, None


def _resolve_mirror_sink():
    """The group mirrored submissions reroute to, or None to refuse them."""
    if _mirror_sink_cache["resolved"]:
        return _mirror_sink_cache["value"]
    _mirror_sink_cache["resolved"] = True

    try:
        value, reason = _validate_mirror_sink()
    except Exception as exc:  # noqa: BLE001 - any failure means "not safe"
        value, reason = None, f"sink validation raised: {exc}"

    if value is None:
        log.error("Refusing mirrored submissions: %s", reason)
    else:
        log.info("Mirrored submissions will be rerouted to group %s", value)
    _mirror_sink_cache["value"] = value
    return value


#: Logged once: tester traffic arrived but this instance cannot confine it.
_tester_refusal_logged = {"done": False}


def _tester_traffic_allowed() -> bool:
    """A tester's copy is processed natively, so the instance must be confined.

    What keeps native processing inside dev is the dev guild guard — the
    notification choke point skips every group outside DEV_ALLOWED_GUILDS
    (data/submissions/common.create_notification). Without the guard armed
    there is nothing between a mirrored submission and a real clan's Discord.
    """
    from utils.dev_guild_guard import is_active

    if is_active():
        return True
    if not _tester_refusal_logged["done"]:
        _tester_refusal_logged["done"] = True
        log.error("Refusing Bug Tester submissions: this is not a dev instance with "
                  "DEV_ALLOWED_GUILDS set, so their notifications could reach real clans")
    return False


def _discard_stashed_image(entry_bytes: bytes) -> None:
    """Remove the screenshot an entry we are not processing brought with it."""
    try:
        path = json.loads(entry_bytes).get("image_tmp_path")
        if path:
            os.unlink(path)
    except Exception:
        pass


async def _process_entry(entry_bytes: bytes) -> None:
    """Process one queue entry, rerouting it first if it is firehose traffic.

    The workers share one event loop, so one account's entries take turns: two
    in flight at once can freeze every worker on a row lock
    (utils/account_turns.py)."""
    from utils.account_turns import account_key, account_turn

    try:
        entry = json.loads(entry_bytes)
    except Exception:
        entry = {}
    payload = entry.get("payload") if isinstance(entry, dict) else None
    async with account_turn(account_key(payload)):
        await _route_entry(entry_bytes, entry.get("mirrored") if isinstance(entry, dict) else None)


async def _route_entry(entry_bytes: bytes, mirrored) -> None:
    if not mirrored:
        await _process_submission(entry_bytes)
        return

    if mirrored == "tester":
        # A Bug Tester's own submission: their groups, events and points, as if
        # they had sent it straight here. No sink.
        if _tester_traffic_allowed():
            await _process_submission(entry_bytes)
        else:
            _discard_stashed_image(entry_bytes)
        return

    sink = _resolve_mirror_sink()
    if sink is None:
        # Already logged, once, with the reason. Drop rather than process: an
        # unvalidated sink is how mirrored traffic reaches a real clan.
        return

    from utils.mirror_context import mirror_sink

    with mirror_sink(sink):
        await _process_submission(entry_bytes)


async def _process_submission(entry_bytes: bytes) -> None:
    from api.core import get_db_session
    from api.routes.webhook import (
        _dispatch_hardcore_submission,
        _dispatch_seasonal_submission,
        _link_video_to_submission,
        _mark_submission_outcome,
        _normalize_submission_type,
        _normalize_world_type,
        _try_attach_video_url_to_drop,
    )
    from data.submissions.common import SubmissionResponse
    from data.submissions.dispatch import SUPPORTED_TYPES, dispatch_submission
    from data.submissions.raid_dedupe import (
        duplicate_reject_message,
        flag_multipath_loot_duplicates,
        flag_raid_reloot_duplicates,
    )
    from db.ops import resolve_upload_player
    from utils.download import download_image

    entry = json.loads(entry_bytes)
    payload = entry["payload"]
    # When the SERVER accepted this submission, as opposed to when a worker got
    # round to it. Processors stamp rows with it so a queue backlog can't book
    # a drop into the wrong month/day: on 2026-08-01 the queue ran ~107 minutes
    # behind at peak, and everything earned before midnight that drained after
    # it landed in the new month's leaderboards and rollups. Server-side by
    # design — the client's own clock is not trustworthy for this.
    if entry.get("enqueued_at"):
        payload["_received_at"] = entry["enqueued_at"]
    # Set only by the acceptor after verifying a replay's signed stamp; the
    # payload's own copy (a client's) was stripped before it was queued.
    payload.pop("_received_at_trusted", None)
    if entry.get("received_at_trusted") is True:
        payload["_received_at_trusted"] = True
    image_tmp_path = entry.get("image_tmp_path")
    image_filename = entry.get("image_filename")
    image_content_type = entry.get("image_content_type")

    from api.routes.webhook import process_webhook_data
    processed_items = await process_webhook_data(payload)
    if not processed_items:
        log.warning("process_webhook_data returned nothing; skipping entry")
        return

    # Re-looted raid chest defense (see data/submissions/raid_dedupe.py):
    # fingerprint the payload's raid drop bundle before dispatch so a second
    # opening of the same reward chest (bank collection chest, older plugin
    # builds) is rejected instead of double-counted.
    reflagged = flag_raid_reloot_duplicates(processed_items)
    if reflagged:
        log.info("Flagged %d raid re-loot duplicate embed(s) in payload", reflagged)

    # Multi-part boss defense (same module): RuneLite delivers one kill of the
    # Grotesque Guardians et al. through two loot events, so pre-5.4.0 clients
    # submit it twice under two names with two GUIDs. Fingerprint the bundle so
    # the second copy is rejected instead of double-counting loot and events.
    multipath_flagged = flag_multipath_loot_duplicates(processed_items)
    if multipath_flagged:
        log.info("Flagged %d multi-path boss duplicate embed(s) in payload",
                 multipath_flagged)

    db_session = get_db_session()
    tmp_fh = None
    try:
        for processed_data in processed_items:
            submission_type = processed_data.get("type")
            world_type = _normalize_world_type(processed_data.get("world_type"))
            processed_data["world_type"] = world_type
            processed_data["downloaded"] = False
            processed_data["used_api"] = True

            if image_tmp_path and os.path.exists(image_tmp_path):
                processed_data["has_image"] = True
                # Account hash first, then display-equivalent name. This used
                # to be ``Player.player_name == <submitted name>``, which
                # misses whenever the stored spelling differs from the game's
                # (``ZE_ET`` vs ``ZE ET``) -- and a miss here is invisible: the
                # row and the notification still go out, just with no image.
                player = resolve_upload_player(db_session, processed_data)
                player_wom_id = player.wom_id if player else None
                if not player:
                    log.warning(
                        "Screenshot dropped: no player row for name=%r acc_hash=%s "
                        "type=%s; the submission goes on without it",
                        processed_data.get("player") or processed_data.get("player_name"),
                        processed_data.get("acc_hash"),
                        submission_type,
                    )
                if player:
                    tmp_fh = open(image_tmp_path, "rb")
                    file_upload = _TempFileUpload(
                        file=tmp_fh,
                        filename=image_filename or "screenshot.jpg",
                        content_type=image_content_type or "image/jpeg",
                    )
                    file_path = await download_image(
                        sub_type=submission_type,
                        player=player,
                        player_wom_id=player_wom_id,
                        file_data=file_upload,
                        processed_data=processed_data,
                    )
                    if tmp_fh:
                        tmp_fh.close()
                        tmp_fh = None
                    if file_path:
                        if processed_data.get("image_path"):
                            file_path = processed_data["image_path"]
                        processed_data["image_url"] = file_path
                        processed_data["downloaded"] = True
                    else:
                        log.warning(
                            "Screenshot dropped: download_image saved nothing for "
                            "player_id=%s wom_id=%s type=%s",
                            player.player_id, player_wom_id, submission_type,
                        )

            norm_type = _normalize_submission_type(submission_type)

            try:
                # Flagged duplicate bundle (re-looted raid chest, or a
                # multi-part boss kill arriving down a second loot event):
                # reject instead of processing — a second Drop row would double
                # GP, credit a phantom KC and score event tasks twice.
                dup_message = duplicate_reject_message(processed_data)
                if norm_type == "drop" and dup_message:
                    _mark_submission_outcome(
                        processed_data,
                        norm_type,
                        SubmissionResponse(False, dup_message),
                    )
                    continue

                if world_type == "seasonal":
                    from services.seasonal_state import is_seasonal_active
                    if not is_seasonal_active():
                        # Global kill switch (admin panel): skip seasonal
                        # processing entirely between seasons.
                        _mark_submission_outcome(
                            processed_data,
                            norm_type,
                            SubmissionResponse(False, "Seasonal processing is currently disabled."),
                        )
                        continue
                    response = await _dispatch_seasonal_submission(norm_type, processed_data, db_session)
                    db_session.commit()
                    _mark_submission_outcome(processed_data, norm_type, response)
                    _push_plugin_notice(db_session, processed_data, response)
                    _record_status_metrics(processed_data)
                    _record_plugin_version(processed_data)
                    _record_last_seen(processed_data)
                    continue
                elif world_type == "hardcore":
                    # Stored apart from the main game (data/submissions/hardcore.py).
                    # No plugin notice or last-seen: those belong to the main account.
                    response = await _dispatch_hardcore_submission(norm_type, processed_data, db_session)
                    if response is None:
                        response = SubmissionResponse(
                            False, f"{norm_type} is not stored for hardcore worlds"
                        )
                    db_session.commit()
                    _mark_submission_outcome(processed_data, norm_type, response)
                    _record_status_metrics(processed_data)
                    _record_plugin_version(processed_data)
                    continue
                elif world_type != "main":
                    continue

                # Mirror the synchronous intake path: link any uploaded video to
                # this submission before dispatch, then (for drops) attach the
                # serving URL to the created Drop row afterwards. Without these
                # the queue path silently drops all video linkage.
                await _link_video_to_submission(processed_data, db_session)

                if norm_type not in SUPPORTED_TYPES:
                    log.warning("Unknown submission type %r; skipping", norm_type)
                    _mark_submission_outcome(
                        processed_data,
                        norm_type,
                        SubmissionResponse(False, f"Unsupported submission type: {norm_type}"),
                    )
                    continue

                response = await dispatch_submission(norm_type, processed_data, db_session)
                if norm_type == "drop":
                    await _try_attach_video_url_to_drop(processed_data, db_session)

                db_session.commit()
                _mark_submission_outcome(processed_data, norm_type, response)
                _push_plugin_notice(db_session, processed_data, response)
                _record_status_metrics(processed_data)
                _record_plugin_version(processed_data)
                _record_last_seen(processed_data)
            except Exception:
                db_session.rollback()
                raise
    finally:
        if tmp_fh:
            try:
                tmp_fh.close()
            except Exception:
                pass
        db_session.close()
        # Every drop of the payload is in: a group posting drops combined
        # can send the kill's one message now (services/combined_notifications).
        bundle_ids = {d.get("_bundle_id") for d in processed_items if isinstance(d, dict)}
        bundle_ids.discard(None)
        if bundle_ids:
            try:
                from services.combined_notifications import mark_bundle_done

                for bundle_id in bundle_ids:
                    mark_bundle_done(bundle_id)
            except Exception as exc:
                log.warning("Couldn't mark drop bundle done: %s", exc)
        # NOTE: the serial consumer called api.core.reset_db_connections()
        # (scoped-session .remove()) here. With concurrent workers that would
        # tear down the shared scoped session under any sibling that touched
        # it, so cleanup now happens in _maintenance() only while idle.
        if image_tmp_path:
            try:
                os.remove(image_tmp_path)
            except FileNotFoundError:
                pass


def _dead_letter(r, entry_bytes: bytes) -> None:
    """Preserve a failed entry — it has already been popped from the queue."""
    try:
        pipe = r.pipeline()
        pipe.lpush(DEAD_KEY, entry_bytes)
        pipe.ltrim(DEAD_KEY, 0, DEAD_MAX - 1)
        pipe.execute()
    except Exception:
        log.error("Failed to dead-letter entry:\n%s", traceback.format_exc())


async def _worker(worker_id: int, r, stop: asyncio.Event) -> None:
    global _in_flight
    while not stop.is_set():
        entry_bytes = None
        try:
            entry_bytes = await asyncio.to_thread(
                r.brpoplpush, QUEUE_KEY, PROCESSING_KEY, BLPOP_TIMEOUT
            )
            if entry_bytes is None:
                continue
            _in_flight += 1
            try:
                await _process_entry(entry_bytes)
            finally:
                _in_flight -= 1
                # Done with it either way — the except below dead-letters a
                # failure, so leaving it in PROCESSING would double-apply it
                # on the next reclaim.
                await asyncio.to_thread(r.lrem, PROCESSING_KEY, 1, entry_bytes)
        except Exception as exc:
            log.error("[worker %d] Error in consumer loop:\n%s", worker_id, traceback.format_exc())
            if entry_bytes is not None:
                # Infrastructure faults are NOT poison. On 2026-08-02 MariaDB
                # was OOM-killed for ~7s and 36 already-ACCEPTED submissions —
                # two of them personal bests — went straight to the dead list,
                # where nothing would ever have looked at them. Requeue those a
                # bounded number of times; only genuine poison (or an envelope
                # that keeps failing) gets dead-lettered. Mirrors
                # workers/event_consumer._is_retryable.
                if _is_retryable(exc) and _requeue_with_backoff(r, entry_bytes):
                    pass
                else:
                    _dead_letter(r, entry_bytes)
                try:
                    await asyncio.to_thread(r.lrem, PROCESSING_KEY, 1, entry_bytes)
                except Exception:
                    pass
            await asyncio.sleep(1)
    log.info("[worker %d] stopped", worker_id)


async def _maintenance(r, stop: asyncio.Event) -> None:
    """Once a minute: log queue health; clean the scoped session while idle."""
    _status_heartbeat(r)
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), timeout=60)
            return
        except asyncio.TimeoutError:
            pass
        try:
            depth, dead, processing = await asyncio.to_thread(
                lambda: (r.llen(QUEUE_KEY), r.llen(DEAD_KEY), r.llen(PROCESSING_KEY)))
            _status_heartbeat(r)
            log.info("queue depth=%d dead=%d processing=%d in_flight=%d workers=%d",
                     depth, dead, processing, _in_flight, NUM_WORKERS)
            # processing should track in_flight; a persistent excess means
            # entries were stranded by a hard kill and await the next restart's
            # reclaim.
            if processing > _in_flight:
                log.warning("%d entry(s) stranded in %s — reclaimed on next restart",
                            processing - _in_flight, PROCESSING_KEY)
            # t275: the events worker has no supervisor but systemd. If it is
            # crash-looping or wedged, say so (ERROR reaches Sentry) once per
            # outage; its producers are parking envelopes meanwhile.
            try:
                from utils import event_end_hold

                stalled = await asyncio.to_thread(
                    event_end_hold.check_events_worker, r, time.time())
                if stalled:
                    log.error("droptracker-events has not completed a lifecycle "
                              "tick for %ds; event credit is being parked in "
                              "events:submissions:held until it is back", stalled)
            except Exception:
                pass
            # Anything the acceptor had to spool because Redis would not take
            # it (utils/webhook_spool). Redis is demonstrably writable again by
            # now — this very loop just read from it — so push the backlog back
            # onto the queue. Bounded per pass so a large backlog drains over
            # several minutes instead of starving live traffic.
            try:
                from utils import webhook_spool

                spooled = await asyncio.to_thread(webhook_spool.pending_count)
                if spooled:
                    drained, bad = await asyncio.to_thread(webhook_spool.drain, r, QUEUE_KEY)
                    log.warning("spool: %d pending, %d requeued, %d unreadable",
                                spooled, drained, bad)
            except Exception:
                log.error("spool drain failed:\n%s", traceback.format_exc())

            # Plugin-user clan broadcasts whose grace window expired: record
            # the chat fallback unless the subject's own submission arrived
            # (data/submissions/clan_broadcast.py reconciliation). Runs before
            # the connection reset so the two never interleave.
            try:
                from data.submissions.clan_broadcast import process_due_deferred_broadcasts

                replayed = await process_due_deferred_broadcasts()
                if replayed:
                    log.info("Replayed %d deferred clan broadcast(s)", replayed)
            except Exception:
                log.debug("deferred clan-broadcast sweep failed:\n%s", traceback.format_exc())
            # Opened PvP loot keys whose chest opening is complete: match each
            # to its kill, or record it on its own (data/submissions/pvp.py).
            try:
                from data.submissions.pvp import process_due_loot_keys

                keys = await process_due_loot_keys()
                if keys:
                    log.info("Recorded %d PvP loot key(s)", keys)
            except Exception:
                log.warning("loot key sweep failed:\n%s", traceback.format_exc())
            if _in_flight == 0:
                from api.core import reset_db_connections
                reset_db_connections()
        except Exception:
            log.debug("maintenance tick failed:\n%s", traceback.format_exc())


# Total attempts an envelope gets when the failure looks like infrastructure
# (DB restart, connection refused, lock timeout, Redis hiccup) rather than a
# bad payload. Same value the events consumer uses.
RETRY_MAX_ATTEMPTS = 5
_ATTEMPTS_KEY = "_attempts"


def _is_retryable(exc) -> bool:
    """True for infrastructure errors worth retrying; False for poison."""
    try:
        from sqlalchemy.exc import (
            DBAPIError, InterfaceError, OperationalError, PendingRollbackError,
            TimeoutError as SATimeoutError,
        )

        if isinstance(exc, (OperationalError, InterfaceError, SATimeoutError)):
            return True
        # PendingRollbackError subclasses InvalidRequestError, NOT DBAPIError,
        # so it fell through to poison. It is never the root cause: it means an
        # earlier infrastructure fault poisoned the session and something
        # swallowed it, so the retryable error it stands in for was already
        # lost. 2026-08-30 dead-lettered 27 envelopes / 42 submissions on their
        # FIRST failure this way, no retries, during routine MariaDB timeouts.
        # The swallow is fixed at the source (data/submissions/common
        # .reraise_if_session_broken); this is the backstop for the next one.
        if isinstance(exc, PendingRollbackError):
            return True
        if isinstance(exc, DBAPIError) and getattr(exc, "connection_invalidated", False):
            return True
    except ImportError:
        pass
    try:
        import redis as _redis_mod

        if isinstance(exc, _redis_mod.RedisError):
            return True
    except ImportError:
        pass
    return isinstance(exc, (ConnectionError, OSError, asyncio.TimeoutError))


def _requeue_with_backoff(r, entry_bytes) -> bool:
    """Put a transiently-failed entry back on the queue. False once it is spent.

    The attempt counter rides on the envelope itself, so it survives a consumer
    restart — a counter kept in memory would reset exactly when a crash loop is
    doing the most damage.
    """
    try:
        entry = json.loads(entry_bytes)
        attempts = int(entry.get(_ATTEMPTS_KEY) or 0) + 1
        if attempts >= RETRY_MAX_ATTEMPTS:
            log.error("Envelope exhausted %d attempts — dead-lettering", attempts)
            return False
        entry[_ATTEMPTS_KEY] = attempts
        # Back of the line (the producer's end), like event_consumer's requeue.
        # RPUSH would put the retry at the consumer's pop end, i.e. it would be
        # the very next entry BLPOP'd — no backoff at all, just a hot loop on
        # whatever infrastructure fault made it fail.
        r.lpush(QUEUE_KEY, json.dumps(entry))
        log.warning("Transient failure — requeued (attempt %d/%d)",
                    attempts, RETRY_MAX_ATTEMPTS)
        return True
    except Exception:
        log.error("Could not requeue after a transient failure:\n%s",
                  traceback.format_exc())
        return False


def _reclaim_inflight(r) -> int:
    """Put entries a dead worker was mid-processing back on the queue.

    Only safe at startup, before any worker runs: anything still in PROCESSING
    then belongs to a process that no longer exists. Entries go to the pop end
    (LMOVE RIGHT RIGHT) so they are retried ahead of newer traffic — they are
    the oldest accepted submissions in the system. RPOPLPUSH could not say
    that: it always lands on the far end, behind everything.
    """
    moved = 0
    try:
        while True:
            entry = r.lmove(PROCESSING_KEY, QUEUE_KEY, "RIGHT", "RIGHT")
            if entry is None:
                break
            moved += 1
            if moved >= 100_000:  # runaway backstop
                break
    except Exception:
        log.error("reclaim of in-flight entries failed:\n%s", traceback.format_exc())
    if moved:
        log.warning("Reclaimed %d in-flight entry(s) from a previous run", moved)
    return moved


async def run_consumer() -> None:
    log.info("Webhook consumer starting (queue=%s, workers=%d)", QUEUE_KEY, NUM_WORKERS)
    r = await asyncio.to_thread(_get_redis)
    await asyncio.to_thread(_reclaim_inflight, r)

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()

    def _request_stop(signame: str) -> None:
        # Drain, don't drop: workers finish their in-flight entry before
        # exiting (well inside the unit's TimeoutStopSec=30). PROCESSING now
        # backs this up for the cases a graceful stop can't cover — SIGKILL,
        # OOM, power loss.
        log.info("Received %s — finishing in-flight entries", signame)
        stop.set()

    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, _request_stop, sig.name)

    tasks = [asyncio.create_task(_worker(i, r, stop)) for i in range(NUM_WORKERS)]
    tasks.append(asyncio.create_task(_maintenance(r, stop)))
    await asyncio.gather(*tasks)
    log.info("Webhook consumer stopped cleanly")


if __name__ == "__main__":
    asyncio.run(run_consumer())
