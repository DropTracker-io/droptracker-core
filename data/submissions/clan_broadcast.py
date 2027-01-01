"""Clan-broadcast submissions: tracking non-plugin clanmates from relayed chat.

The plugin's clan-relay feature (``relayClanBroadcasts``) forwards in-game
``CLAN_MESSAGE`` system broadcasts verbatim as ``type=clan_broadcast``
payloads. This processor turns the ones we track (item/raid/clue drops, pets,
collection log slots, personal bests, deepest Doom delve —
``utils.clan_broadcasts.TRACKED_KINDS``)
into records for clanmates who do NOT run the plugin themselves. Everything about a chat
row is deliberately second-class next to a plugin submission:

- The RELAYER authenticates like any submitter (``ensure_player_and_auth``,
  hash-checked + rate-limited); the SUBJECT — the player the broadcast is
  about — binds to a roster row of a bound group. A name on no roster is added
  to it on the spot (:func:`_join_from_broadcast`): the game prints these lines
  only for the clan's own members, so the line is better evidence than a
  WiseOldMan group nobody has synced yet (suggestion #308). The account behind
  the name still comes from WOM, and the next roster sync removes anyone who
  is not in the clan's WOM group.
- A subject whose row carries a real (non ``wom_temp_``) account hash runs the
  plugin, and their own structured submission is strictly richer — but the
  plugin can miss a drop (client closed, plugin disabled, mobile). So instead
  of dropping the chat copy outright, it is RECONCILED: if a matching plugin
  submission already exists the copy is suppressed; otherwise the broadcast is
  parked in Redis (``clanchat:deferred``) for ``PLUGIN_GRACE_SECONDS`` and
  replayed by the webhook consumer's maintenance sweep — recorded only if the
  plugin copy STILL hasn't arrived. The grace window is what prevents the
  double-count race (broadcast relays beat the subject's own submission by
  seconds routinely; both directions are covered by deciding late).
- Rows are written ``authed=False``, ``source='clan_chat'`` — the single
  filter handle every surface can use. Events v2, global points and split
  credits are never fed from here (this processor simply never calls those
  hooks). Clan points are opt-in per group (``points_from_clan_chat``, off by
  default; :func:`_award_chat_points`) and always the subject's alone — a
  chat line carries no party roster. Groups the subject belongs to that did NOT opt in get durable
  ``drop_group_moderation`` exclusions, exactly like manual-policy withholds,
  so board rebuilds keep chat drops off their boards too.

Group binding: a broadcast belongs to the groups OF THE RELAYER whose
``clan_chat_name`` config matches the payload's in-game clan name and whose
``clan_broadcast_tracking`` flag is on. Stronger than a shared secret: forging
requires an authed plugin account that is a member of the group, and the blast
radius is capped to groups that explicitly opted in.

Notification gates: binding decides whether a broadcast is RECORDED, never
whether it is ANNOUNCED. Every ``_process_chat_*`` notify loop must re-apply
its kind's existing per-group gates — ``minimum_value_to_notify`` /
``send_stacks_of_items`` for drops, ``notify_pbs`` / ``notify_clogs`` /
``notify_pets`` (via :func:`_notify_enabled_groups`) for the rest — plus
:func:`_images_gate_blocks`. Opting into tracking is not opting back into an
announcement the group switched off; clogs and pets shipped without their
toggle and posted into channels that had them off (group 144, 2026-08-24).

This intake ALSO owns the broadcast half of the two-way chat bridge. ``CLAN_MESSAGE``
lines reach the server only as ``clan_broadcast`` payloads, but in game they sit
in the same chat box as player speech, so ``_mirror_to_bridge`` stages the raw
line for the group's bridge channel (``services/clan_chat_bridge``) right after
relayer auth — ahead of the tracked-kind filter, the tracking group binding and
any record or notification, none of which the mirror depends on. Bridge and
tracking are independent opt-ins; a group may run either alone. The parse runs
first only so ``MIRROR_SUPPRESSED_KINDS`` can drop channel-presence churn and
the client's own channel notices; anything else, including a line that fails to
parse at all, still mirrors.

Coffer lines ("X has deposited 5,000,000 coins into the coffer.") take a
separate path into the clan bank (``_process_coffer``, web144a): bound through
the group's ``bank_coffer_sync`` opt-in rather than ``clan_broadcast_tracking``
and deduped by ``group_bank_entries.external_ref`` rather than the layers
below, because two real deposits can print identical lines.

Dedupe is three-layered, because N clanmates may relay the same line and
queue redelivery must be a no-op:
1. Redis ``SET NX EX`` on (clan, message) — collapses concurrent relayers
   (fail-open, same idiom as raid_dedupe).
2. A DETERMINISTIC guid ``cc:sha256(clan|message|10-min bucket)`` — every
   relayer computes the same one, so ``ensure_can_create`` makes late replays
   idempotent through the unbounded GUID check (the 2026-08-02 lesson). The
   relayer's own payload guid is useless here: N relayers, N guids.
3. The pet/notification paths ride their existing unique-constraint guards.
"""

import asyncio
import hashlib
import re
import json
import time
from datetime import datetime, timedelta

# NOTE: utils.format (name normalization) is imported lazily inside the
# functions that need it — at module scope it pulls in db/ops and closes an
# import cycle when this package loads before ``db`` does.
from utils.clan_broadcasts import (
    SENTINEL_NPC_NAME,
    TRACKED_KINDS,
    clan_slug,
    clean_broadcast_text,
    dedupe_text,
    has_value_husk,
    parse_broadcast,
)

from .common import (
    DatabaseOperations,
    RedisClient,
    SubmissionResponse,
    _is_temp_account_hash,
    create_notification,
    debug_print,
    ensure_can_create,
    ensure_item_by_name,
    ensure_player_and_auth,
    get_true_item_value,
    received_at,
    redis_updates,
    reraise_if_session_broken,
    screenshot_required,
    select_session_and_flag,
)
from .raid_dedupe import _bundle_is_new

redis_client = RedisClient()
db = DatabaseOperations()

#: GroupConfiguration keys (registry: web_api/config_registry.py).
TRACKING_KEY = "clan_broadcast_tracking"
MIN_VALUE_KEY = "clan_broadcast_min_value"
CLAN_NAME_KEY = "clan_chat_name"
#: Escape hatch from the images-only gate. ``only_send_messages_with_images``
#: is aimed at plugin submissions, which CAN carry a screenshot; a relayed
#: broadcast never can, so that setting alone left a group recording chat rows
#: and notifying nothing — the tracking feature silently half-dead. Defaults ON
#: (opting into tracking is opting into imageless notifications from it); a
#: group that would rather have silence than an imageless embed turns it off.
NOTIFY_WITHOUT_IMAGES_KEY = "clan_broadcast_notify_without_images"
#: Clan bank coffer sync (web144a): a separate opt-in from drop tracking.
COFFER_SYNC_KEY = "bank_coffer_sync"
COFFER_STATUS_KEY = "bank_coffer_status"

#: Parsed kinds that feed the clan bank rather than drop tracking. Re-declared
#: from services.group_bank.COFFER_KINDS, which is imported lazily (the
#: unit-test conftest stubs the services package).
COFFER_BROADCAST_KINDS = frozenset({"coffer_donation", "coffer_withdrawal"})

#: How long a relayer's payload guid is remembered for coffer lines, so a
#: queue redelivery or a late replay of the same payload never books twice.
COFFER_GUID_TTL_SECONDS = 7 * 86400

#: Broadcast kinds NOT worth mirroring into the bridge channel. Clan-channel
#: presence churn ("X has joined." / "X has left.") is the overwhelming majority
#: of a busy clan's broadcast volume — 95 of 101 lines on a sample day — and
#: carries nothing a Discord reader wants; in game it is a one-line status blip,
#: in a mirror channel it is a wall. ``channel_notice`` is the same argument for
#: the client's own channel chatter — the "To talk in your clan's channel, start
#: each line of chat with // or /c." login hint is addressed to the relayer, not
#: to the clan, and would otherwise post once per member per login. Membership
#: changes (invite, left_clan, expelled) are rare and meaningful, so they still
#: sync.
MIRROR_SUPPRESSED_KINDS = frozenset({"presence", "channel_notice"})

#: Fallback npc_list row for chat drops whose source can't be pinned down:
#: a "from X" naming an unknown NPC, or a sourceless line (raid/clue lines,
#: slayer-monster drops, Doom/Colosseum rewards) whose item has several real
#: sources. Chat text must never mint an npc_list row, and inventing one per
#: item would pollute real drop-source leaderboards. The name itself lives in
#: utils.clan_broadcasts so read paths can exclude it.
#:
#: Sourceless lines are inferred first (db.item_sources.infer_sole_source):
#: Jagex only prints "from X" for some sources, yet most broadcast-worthy
#: items have one real source ("Burning claw" -> Tormented Demon).
#: Cached per item: the answer only moves with the weekly wiki sync and slow
#: drift in observed shares, and a miss costs one indexed scan per item id.
INFERRED_SOURCE_TTL_SECONDS = 6 * 3600

#: Seconds two relays of the same line are collapsed for. Longer than
#: TrackScape's 10s equivalent because our queue-mode consumer can run behind;
#: bounded so a genuinely repeated broadcast (same player, same item, later
#: kill printing an identical line) is never eaten — those are minutes apart.
RELAY_SEEN_TTL_SECONDS = 60

#: Deterministic-guid time bucket. Two relayers straddling a bucket edge can
#: only double-write if Redis (layer 1) is ALSO down; accepted.
GUID_BUCKET_SECONDS = 600

#: Per-relayer ceiling. A real clan channel broadcasts nowhere near this;
#: sustained bursts above it are a spoofing/loop signal, not gameplay.
RELAYER_RATE_LIMIT_PER_MIN = 30

#: Plugin-user reconciliation. A broadcast about a plugin user is held this
#: long before the chat copy is recorded, giving their own (richer) submission
#: time to arrive — it usually lags the broadcast only by image upload + queue
#: latency, but backlogs run minutes, so the grace is generous. The look-back
#: is wider than the grace so a plugin copy that BEAT the broadcast is found
#: too.
PLUGIN_GRACE_SECONDS = 300
PLUGIN_COPY_LOOKBACK_SECONDS = 600
DEFERRED_ZSET_KEY = "clanchat:deferred"
DEFERRED_BATCH = 25
DEFERRED_MAX_ATTEMPTS = 3

_sentinel_npc_id = None


def _stat(field: str, count: int = 1) -> None:
    """Best-effort daily ops counters (``clanchat:stats:<YYYYMMDD>``)."""
    try:
        key = f"clanchat:stats:{datetime.now().strftime('%Y%m%d')}"
        client = redis_client.client
        client.hincrby(key, field, count)
        client.expire(key, 30 * 24 * 3600)
    except Exception:
        pass


def _relayer_within_rate_limit(relayer_player_id: int) -> bool:
    """~30 broadcasts/min per relayer, fail-open on Redis trouble."""
    try:
        minute = int(datetime.now().timestamp() // 60)
        key = f"clanchat:rate:{relayer_player_id}:{minute}"
        client = redis_client.client
        count = client.incr(key)
        if count == 1:
            client.expire(key, 120)
        return int(count) <= RELAYER_RATE_LIMIT_PER_MIN
    except Exception:
        return True


def _log_unknown_broadcast(text: str) -> None:
    """Sample-log unknown broadcast shapes (once per shape per hour).

    The parser only ever sees CLAN_MESSAGE system lines — Jagex-generated, no
    player chatter — so logging the line itself is privacy-safe and is exactly
    what we need to spot a Jagex rewording before it silently zeroes a kind.
    """
    try:
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
        if redis_client.client.set(f"clanchat:unknown:{digest}", "1", nx=True, ex=3600):
            print(f"[ClanBroadcast] Unknown broadcast shape: {text!r}")
    except Exception:
        pass


def _note_unresolved_pb_activity(activity) -> None:
    """Count a PB activity name that matched no boss, by name
    (``clanchat:pb_unresolved:<YYYYMMDD>``, kept 30 days).

    ``pb_npc_unresolved`` alone said ~12% of clan-chat PBs were skipped but
    not which names, so nobody could add the missing aliases (bug #282).
    The activity is Jagex's own text, never player chatter.
    """
    try:
        name = str(activity or "").strip()[:100]
        if not name:
            return
        key = f"clanchat:pb_unresolved:{datetime.now().strftime('%Y%m%d')}"
        client = redis_client.client
        client.hincrby(key, name, 1)
        client.expire(key, 30 * 24 * 3600)
    except Exception:
        pass


def _log_raw_husk(raw: str) -> None:
    """Sample-log a raw broadcast whose number did not survive cleaning (once
    per shape per hour, same privacy footing as _log_unknown_broadcast)."""
    try:
        shape = re.sub(r"\d", "0", str(raw))
        digest = hashlib.sha256(shape.encode("utf-8")).hexdigest()[:16]
        if redis_client.client.set(f"clanchat:rawhusk:{digest}", "1", nx=True, ex=3600):
            print(f"[ClanBroadcast] Raw line lost a figure: {raw!r}")
    except Exception:
        pass


def _clan_slug(clan_name: str) -> str:
    return clan_slug(clan_name)


def _deterministic_guid(clan_slug: str, message: str, stamp: datetime) -> str:
    bucket = int(stamp.timestamp() // GUID_BUCKET_SECONDS)
    message = dedupe_text(message)
    digest = hashlib.sha256(f"{clan_slug}|{message}|{bucket}".encode("utf-8")).hexdigest()
    return f"cc:{digest}"


def _relayer_group_ids(session, relayer_player) -> list:
    """The relayer's own groups, minus the template (1) and Global (2)."""
    from sqlalchemy import text as sql_text

    rows = session.execute(
        sql_text("SELECT DISTINCT group_id FROM user_group_association WHERE player_id = :pid"),
        {"pid": relayer_player.player_id},
    ).all()
    return [gid for (gid,) in rows if gid and gid > 2]


def _bound_group_ids(session, relayer_player, clan_slug):
    """Group ids of the relayer bound to this clan and opted in, with their
    configured min-value floors: ``{group_id: min_value_int}``."""
    candidate_ids = _relayer_group_ids(session, relayer_player)
    if not candidate_ids:
        return {}

    from utils import group_config as gc

    values = gc.get_bulk(session, candidate_ids, [TRACKING_KEY, MIN_VALUE_KEY, CLAN_NAME_KEY])
    bound = {}
    for gid in candidate_ids:
        if not gc.is_truthy(values.get((gid, TRACKING_KEY))):
            continue
        configured = _clan_slug(values.get((gid, CLAN_NAME_KEY)) or "")
        if not configured or configured != clan_slug:
            continue
        try:
            floor = int(values.get((gid, MIN_VALUE_KEY)) or 0)
        except (TypeError, ValueError):
            floor = 0
        bound[gid] = floor
    return bound


def _coffer_group_ids(session, relayer_player, clan_slug):
    """Groups of the relayer that sync this clan's coffer into their bank,
    with the status new rows get: ``{group_id: "pending" | "confirmed"}``.
    Independent of drop tracking: a clan may want either without the other."""
    from services.group_bank import coffer_status

    candidate_ids = _relayer_group_ids(session, relayer_player)
    if not candidate_ids:
        return {}

    from utils import group_config as gc

    values = gc.get_bulk(
        session, candidate_ids, [COFFER_SYNC_KEY, COFFER_STATUS_KEY, CLAN_NAME_KEY]
    )
    bound = {}
    for gid in candidate_ids:
        if not gc.is_truthy(values.get((gid, COFFER_SYNC_KEY))):
            continue
        configured = _clan_slug(values.get((gid, CLAN_NAME_KEY)) or "")
        if not configured or configured != clan_slug:
            continue
        bound[gid] = coffer_status(values.get((gid, COFFER_STATUS_KEY)))
    return bound


def _coffer_payload_is_new(guid) -> bool:
    """Claim a relayer payload guid for the coffer path. False = this exact
    payload was handled before (queue redelivery, late replay). Fails open:
    without Redis the external_ref match still collapses near-time repeats."""
    if not guid:
        return True
    try:
        return bool(redis_client.client.set(
            f"clanchat:coffer:guid:{guid}", "1", nx=True, ex=COFFER_GUID_TTL_SECONDS
        ))
    except Exception:
        return True


def _forget_coffer_payload(guid) -> None:
    """Release a claimed guid after a failed write, so a retry is not read as
    a duplicate (a guid that produced no row must never block one)."""
    if not guid:
        return
    try:
        redis_client.client.delete(f"clanchat:coffer:guid:{guid}")
    except Exception:
        pass


def _coffer_occurrence(clan_slug, message, relayer_player_id) -> int:
    """How many times this relayer has sent this exact coffer line lately,
    this one included (see services/group_bank.coffer_ref). 1 without Redis."""
    from services.group_bank import COFFER_OCCURRENCE_TTL_SECONDS

    digest = hashlib.sha256(message.encode("utf-8")).hexdigest()[:24]
    key = f"clanchat:coffer:occ:{clan_slug}:{digest}:{relayer_player_id}"
    try:
        client = redis_client.client
        count = client.incr(key)
        client.expire(key, COFFER_OCCURRENCE_TTL_SECONDS)
        return max(1, int(count))
    except Exception:
        return 1


def _coffer_counterparty(session, name):
    """``(player_id, rsn)`` for the coffer line's player: a tracked account
    when the name is one (so donor totals follow name changes), else the name
    as printed. Unlike chat drops, no roster requirement: the bank takes
    free-text names for anyone."""
    name = (name or "").strip()[:24]
    try:
        from db import Player
        from utils.rsn import find_player_by_rsn

        player = find_player_by_rsn(session, Player, name)
    except Exception:
        player = None
    if player is not None:
        return player.player_id, player.player_name
    return None, name


def _queue_bank_posts(session, group_id, rows):
    from services.group_bank_discord import queue_entry_posts

    queue_entry_posts(session, group_id, rows)


def _mark_bank_board_dirty(group_id):
    from services.group_bank_discord import mark_board_dirty

    mark_board_dirty(group_id)


def _is_event_buyin(session, row) -> bool:
    """Whether this deposit is an event buy-in staff had already ticked, which
    it then stands for (services/event_bank.py). In a savepoint of its own: a
    failed match must never cost the deposit itself."""
    from services.event_bank import adopt_coffer_deposit

    try:
        with session.begin_nested():
            return adopt_coffer_deposit(session, row)
    except Exception as e:
        print(f"Couldn't match coffer deposit {row.id} to a buy-in: {e}")
        return False


def _process_coffer(session, use_external_session, broadcast_data, relayer, clan_slug,
                    message, parsed, mirror_note=""):
    """Book a relayed coffer deposit or withdrawal into the clan bank of every
    relayer group syncing this clan's coffer (``bank_coffer_sync``).

    Not a drop: no roster binding, no plugin reconciliation (the plugin has no
    coffer submission of its own) and no notification. Idempotent three ways:
    the payload guid catches redelivery, and the deterministic
    ``external_ref`` (matched against this time bucket and the last, and held
    unique per group by the DB) collapses N relayers onto one row while still
    booking a real repeat deposit — see services/group_bank.coffer_ref."""
    from services.group_bank import COFFER_KINDS, BankRuleError, coffer_refs, signed_amount

    if not parsed.player or not parsed.value_gp:
        return SubmissionResponse(True, f"Coffer line without a name or amount; skipped{mirror_note}")
    if not _relayer_within_rate_limit(relayer.player_id):
        _stat("rate_limited")
        return SubmissionResponse(False, f"Clan broadcast rate limit exceeded{mirror_note}")
    groups = _coffer_group_ids(session, relayer, clan_slug)
    if not groups:
        _stat("coffer_no_bound_group")
        return SubmissionResponse(
            True, f"No group of yours syncs this clan's coffer into its bank{mirror_note}"
        )
    kind = COFFER_KINDS[parsed.kind]
    try:
        amount = signed_amount(kind, parsed.value_gp)
    except BankRuleError:
        _stat("coffer_out_of_range")
        return SubmissionResponse(True, "Coffer amount out of range; skipped")

    guid = broadcast_data.get("guid")
    if not _coffer_payload_is_new(guid):
        _stat("coffer_redelivery")
        return SubmissionResponse(True, "Coffer line already handled")
    occurrence = _coffer_occurrence(clan_slug, message, relayer.player_id)
    stamp = received_at(broadcast_data)
    ref, seen_refs = coffer_refs(clan_slug, message, stamp.timestamp(), occurrence)
    player_id, rsn = _coffer_counterparty(session, parsed.player)

    from sqlalchemy.exc import IntegrityError

    from db import AuditLog, GroupBankEntry

    booked = 0
    booked_groups = []
    try:
        for gid, status in groups.items():
            already = (
                session.query(GroupBankEntry.id)
                .filter(GroupBankEntry.group_id == gid, GroupBankEntry.external_ref.in_(seen_refs))
                .first()
            )
            if already:
                continue
            try:
                with session.begin_nested():
                    row = GroupBankEntry(
                        group_id=gid,
                        kind=kind,
                        asset="gp",  # the coffer only ever holds GP
                        amount=amount,
                        status=status,
                        source="coffer",
                        player_id=player_id,
                        rsn=rsn,
                        external_ref=ref,
                        created_at=stamp,
                        confirmed_at=stamp if status == "confirmed" else None,
                    )
                    session.add(row)
                    session.flush()
                    session.add(AuditLog(
                        actor_user_id=None,
                        group_id=gid,
                        action="group.bank.coffer",
                        target=f"group_bank_entries.{row.id}",
                        before=None,
                        after=json.dumps({
                            "kind": kind, "amount": amount, "status": status,
                            "source": "coffer", "player_id": player_id, "rsn": rsn,
                            "relayed_by": relayer.player_id,
                        }),
                    ))
                    session.flush()
            except IntegrityError:
                # Another relayer's copy booked it between the lookup and the
                # insert; the unique index is the backstop for exactly this.
                continue
            booked += 1
            booked_groups.append(gid)
            if kind == "donation" and _is_event_buyin(session, row):
                continue
            if status == "confirmed":
                # Discord activity post (suggestion #230), committed with the row.
                _queue_bank_posts(session, gid, [row])
        if use_external_session:
            session.flush()
        else:
            session.commit()
    except Exception as e:
        try:
            session.rollback()
        except Exception:
            pass
        _forget_coffer_payload(guid)
        return SubmissionResponse(False, f"Coffer sync failed: {e}")

    _stat("coffer_booked" if booked else "coffer_duplicate")
    for gid in booked_groups:
        _mark_bank_board_dirty(gid)
    if not booked:
        return SubmissionResponse(True, "Coffer line already in the bank")
    return SubmissionResponse(
        True, f"Coffer {kind} of {abs(amount):,} gp booked for {booked} group(s){mirror_note}"
    )


def _find_subject_in_groups(session, subject_name: str, group_ids):
    """Resolve the broadcast subject against the bound groups' rosters ONLY.

    Exact name first (indexed), then a normalized scan of the bound rosters —
    broadcast names arrive with the same display quirks WOM sync stores
    (spacing/underscores), and clans are a few hundred rows at most. Returns
    (player, member_group_ids) or (None, []).
    """
    from sqlalchemy import text as sql_text

    from db.models import Player

    if not group_ids:
        return None, []

    from utils.format import normalize_player_display_equivalence

    def _membership(player_id):
        rows = session.execute(
            sql_text(
                "SELECT DISTINCT group_id FROM user_group_association "
                "WHERE player_id = :pid AND group_id IN :gids"
            ),
            {"pid": player_id, "gids": tuple(group_ids)},
        ).all()
        return [gid for (gid,) in rows]

    exact = session.query(Player).filter(Player.player_name == subject_name).first()
    if exact:
        member_of = _membership(exact.player_id)
        if member_of:
            return exact, member_of

    wanted = normalize_player_display_equivalence(subject_name)
    roster = session.execute(
        sql_text(
            "SELECT DISTINCT p.player_id, p.player_name FROM players p "
            "JOIN user_group_association uga ON uga.player_id = p.player_id "
            "WHERE uga.group_id IN :gids"
        ),
        {"gids": tuple(group_ids)},
    ).all()
    for player_id, player_name in roster:
        if normalize_player_display_equivalence(player_name or "") == wanted:
            player = session.query(Player).filter(Player.player_id == player_id).first()
            if player:
                return player, _membership(player_id)
    return None, []


#: New names one clan's broadcasts may have looked up per day. Real clans see a
#: handful; the cap bounds what a forged relay can add, and our WOM budget.
JOIN_LOOKUPS_PER_DAY = 60
#: A clan whose WOM group lags gets members removed and re-added by turns; the
#: join is announced once in this window.
JOIN_ANNOUNCE_TTL_SECONDS = 7 * 86400


def _join_lookup_allowed(clan_slug) -> bool:
    """Spend one of the clan's daily lookups. Fails closed: with Redis down
    there is no cap, and the roster sync still adds the member later."""
    try:
        key = f"clanchat:joins:{datetime.now().strftime('%Y%m%d')}"
        used = redis_client.client.hincrby(key, clan_slug, 1)
        redis_client.client.expire(key, 2 * 86400)
        return int(used) <= JOIN_LOOKUPS_PER_DAY
    except Exception:
        return False


async def _player_behind_name(session, name):
    """The Player row for a live in-game name, created if we have none.

    WOM decides whose name it is, because a stored name can be one its account
    has since left. When WOM does not answer, a single local match will do."""
    from db.models import Player
    from utils.rsn import find_player_by_rsn
    from utils.wiseoldman import _create_player_from_wom_member, check_user_by_username

    _identity, wom_name, wom_id, _slots = await check_user_by_username(name)
    if not wom_id:
        return find_player_by_rsn(session, Player, name)
    wom_id = int(wom_id)
    player = session.query(Player).filter(Player.wom_id == wom_id).first()
    if player is None:
        player = _create_player_from_wom_member(session, wom_id, wom_name or name)
    if player is None:
        # A concurrent line about the same player created the row first.
        player = session.query(Player).filter(Player.wom_id == wom_id).first()
    return player


def _announce_join(session, group_id, player) -> None:
    """Post the join to the clan's log channel, as the roster sync does for its
    own. Best effort."""
    from db.models import GroupConfiguration

    try:
        if not redis_client.client.set(
            f"clanchat:joined:{group_id}:{player.player_id}", "1",
            nx=True, ex=JOIN_ANNOUNCE_TTL_SECONDS,
        ):
            return
        cfg = session.query(GroupConfiguration).filter(
            GroupConfiguration.group_id == group_id,
            GroupConfiguration.config_key == "channel_id_to_send_logs").first()
        channel_id = (cfg.config_value or "").strip() if cfg else ""
        if not channel_id or channel_id == "0":
            return
        from services.discord_outbox import enqueue

        enqueue(session, channel_id=channel_id, embed={
            "title": "Member Added",
            "description": f"{player.player_name} has been added to your group after showing "
                           f"up in your clan chat. Add them to your WiseOldMan group too, or "
                           f"the next member sync will remove them.",
            "color": 0x00FF00,
        }, ref_type="clan_chat_join", ref_id=player.player_id)
    except Exception as e:
        session.rollback()
        print(f"[ClanBroadcast] couldn't announce a join in group {group_id}: {e}")


async def _join_from_broadcast(session, name, group_ids, clan_slug):
    """Add the clanmate a broadcast names to the bound groups.

    Returns ``(player, member_group_ids)`` like :func:`_find_subject_in_groups`,
    ``(None, [])`` when nobody was added. ``Player.add_group`` still refuses a
    player who opted out of a group."""
    from db.models import Group

    if not _join_lookup_allowed(clan_slug):
        _stat("join_lookup_capped")
        return None, []
    try:
        player = await _player_behind_name(session, name)
        if player is None:
            _stat("join_unknown_name")
            return None, []
        member_of = []
        for group_id in group_ids:
            group = session.query(Group).filter(Group.group_id == group_id).first()
            if group is not None and player.add_group(group):  # commits
                member_of.append(group_id)
        for group_id in member_of:
            _announce_join(session, group_id, player)
        if member_of:
            _stat("joined_from_broadcast")
        # Groups they were already in under an old name count too. Someone who
        # opted out ends up in neither list.
        _row, already = _find_subject_in_groups(session, player.player_name, group_ids)
        member_of = sorted(set(member_of) | set(already))
        return (player, member_of) if member_of else (None, [])
    except Exception as e:
        reraise_if_session_broken(e)
        session.rollback()
        print(f"[ClanBroadcast] couldn't add {name!r} to groups {group_ids}: {e}")
        return None, []


async def _ensure_sentinel_npc_id(session):
    """Get-or-create the sentinel npc_list row (module-cached)."""
    global _sentinel_npc_id
    if _sentinel_npc_id is not None:
        return _sentinel_npc_id
    from db.models import NpcList

    row = session.query(NpcList).filter(NpcList.npc_name == SENTINEL_NPC_NAME).first()
    if row is None:
        try:
            row = NpcList(npc_name=SENTINEL_NPC_NAME)
            session.add(row)
            session.commit()
        except Exception:
            session.rollback()
            row = session.query(NpcList).filter(NpcList.npc_name == SENTINEL_NPC_NAME).first()
            if row is None:
                return None
    _sentinel_npc_id = row.npc_id
    return _sentinel_npc_id


def _record_group_exclusions(session, drop_id, exclusions: dict) -> None:
    """Durable ``drop_group_moderation`` 'excluded' rows (``{gid: reason}``).

    Same mechanism as manual_submission_policy withholds: write-time Redis
    filtering alone would leak the drop back onto a non-opted group's board on
    the next rebuild.
    """
    if not exclusions or not drop_id:
        return
    from db.models import DropGroupModeration

    for gid in sorted(exclusions):
        session.add(
            DropGroupModeration(
                drop_id=drop_id,
                group_id=gid,
                status="excluded",
                reason=exclusions[gid][:64],
            )
        )


def _pb_time_to_ms(time_text) -> int:
    """Broadcast display time ("21:55.80", "1:04") → milliseconds, 0 on junk.

    Snapped onto the game's tick grid for the same reason the plugin path is:
    a broadcast rendered by a client with precise timing off carries whole
    seconds, and those cannot share a board with true tick times. See
    ``utils.pb_time``.
    """
    from utils.format import convert_to_ms
    from utils.pb_time import snap_to_tick

    try:
        ms = convert_to_ms(str(time_text or "").strip().rstrip("."))
        return snap_to_tick(max(int(ms), 0)) if ms else 0
    except Exception:
        return 0


def _resolve_pb_npc(session, activity):
    """PB activity text → ``(npc_id, canonical_name)``; see :func:`_resolve_npc`."""
    return _resolve_npc(session, activity)


def _resolve_npc(session, name_text):
    """Broadcast NPC/activity text → ``(npc_id, canonical_name)`` or ``(None, None)``.

    Resolve-only, deliberately: unlike ``ensure_npc_id_for_player`` this NEVER
    mints an npc_list row — a garbled or novel name from chat skips (PBs) or
    falls back to the sentinel (drops) rather than polluting the boss list.
    Same canonicalization + variant-slug matching the plugin path uses, so both
    paths land on one row.
    """
    from sqlalchemy import bindparam
    from sqlalchemy import text as sql_text

    from db.models import NpcList
    from utils.npc_names import (
        canonical_encounter_name,
        npc_match_variants,
        npc_primary_rank_sql_expr,
        npc_primary_variants,
        npc_slug_sql_expr,
    )

    name = canonical_encounter_name(clean_broadcast_text(name_text))
    if not name:
        return None, None
    row = (
        session.query(NpcList.npc_id, NpcList.npc_name)
        .filter(NpcList.npc_name == name)
        .first()
    )
    if row:
        return int(row[0]), row[1]
    variants = npc_match_variants(name)
    if not variants:
        return None, None
    norm = session.execute(
        sql_text(
            f"SELECT n.npc_id, n.npc_name FROM npc_list n "
            f"WHERE {npc_slug_sql_expr('n.npc_name')} IN :variants "
            f"ORDER BY {npc_primary_rank_sql_expr('n.npc_name')} ASC, n.npc_id ASC "
            f"LIMIT 1"
        ).bindparams(
            bindparam("variants", expanding=True),
            bindparam("primary_variants", expanding=True),
        ),
        {"variants": variants, "primary_variants": npc_primary_variants(name)},
    ).first()
    if norm:
        return int(norm[0]), norm[1]
    return None, None


def _inferred_drop_source(item_name, from_raid=False):
    """NPC name a sourceless drop of ``item_name`` belongs to, or ``None``.

    See :func:`db.item_sources.infer_sole_source`. ``from_raid`` (a "special
    loot from a raid" line) folds raid modes into the base raid, since the
    line cannot say which mode it was. Both answers are cached, a
    miss as ``""``. Reads run on a short-lived session of their own: a timed-out
    statement rolls back, and that must not take the caller's transaction with
    it. Fail-open to ``None``, which leaves the drop on the sentinel.
    """
    name = clean_broadcast_text(item_name)
    if not name:
        return None
    key = (
        f"clanchat:infersrc:{'raid:' if from_raid else ''}"
        f"{hashlib.sha1(name.lower().encode('utf-8')).hexdigest()}"
    )
    try:
        cached = redis_client.client.get(key)
        if cached is not None:
            return (cached.decode() if isinstance(cached, bytes) else cached) or None
    except Exception:
        pass
    from db.item_sources import infer_sole_source, item_ids_for_name
    from db.models.base import Session

    s = Session()
    try:
        source = infer_sole_source(
            s,
            item_ids_for_name(s, name),
            exclude_npc_ids=[_sentinel_npc_id] if _sentinel_npc_id is not None else (),
            fold_raid_modes=from_raid,
        )
    except Exception as e:
        print(f"[ClanBroadcast] Source inference failed for {name}: {e}")
        return None
    finally:
        try:
            s.rollback()
            s.close()
        except Exception:
            pass
    try:
        redis_client.client.set(key, source or "", ex=INFERRED_SOURCE_TTL_SECONDS)
    except Exception:
        pass
    return source


def _pb_bracket(parsed) -> str:
    """Canonical team-size label for a PB broadcast (raids carry it in the
    line; everything else brackets Solo, same default the plugin path uses).

    Goes through the same normalizer as the plugin and adventure-log paths so
    all three agree on the label — a broadcast reading "16-23 players" and a
    plugin submission reading "16" are the same raid and must share a board
    (suggestion #153).
    """
    from utils.npc_names import canonical_team_size

    return canonical_team_size(
        parsed.extra.get("activity"), parsed.extra.get("team_size") or "Solo"
    )


_UNCHARGED_SUFFIX = " (uncharged)"


def _name_family(item_name) -> list:
    """``item_name`` plus its "(uncharged)" twin, the given name first.

    A broadcast can name an item without the suffix its stored row carries:
    the game says "Pharaoh's sceptre", the plugin's Pyramid Plunder drop is
    item 26945 "Pharaoh's sceptre (uncharged)". Without the twin the plugin
    copy is not seen and the chat copy is recorded as a second drop.
    """
    name = item_name or ""
    if name.lower().endswith(_UNCHARGED_SUFFIX):
        return [name, name[: -len(_UNCHARGED_SUFFIX)]]
    return [name, name + _UNCHARGED_SUFFIX]


def _equivalent_item_ids(session, item) -> list:
    """Every item id that shares ``item``'s name, ``item.item_id`` included.

    A broadcast line names the item; the plugin stores the id the client saw.
    One name often maps to several rows (the noted variant: Runite ore is 451
    and 452 noted; Dragon bolts (unf) is 8465 and 21930), and
    ``ensure_item_by_name`` returns whichever row comes first. Comparing that
    one id against the plugin's row missed the plugin copy, and the chat copy
    was recorded and posted a second time (ticket #491). So the coverage
    checks below compare against the whole name family instead.
    """
    ids = {item.item_id}
    try:
        from db.models import ItemList

        for name in _name_family(item.item_name):
            rows = (
                session.query(ItemList.item_id)
                .filter(ItemList.item_name == name)
                .all()
            )
            ids.update(r[0] for r in rows if r and r[0] is not None)
    except Exception as e:
        # Fall back to the exact id: the old behaviour, never worse.
        print(f"[ClanBroadcast] item-family lookup failed for {item.item_name!r}: {e}")
    return sorted(ids)


async def _tradeable_drop_item(session, item, item_name):
    """The row a broadcast drop should be stored and priced under.

    The game says "Pharaoh's sceptre", which is the exact name of retired item
    9044; what drops and trades is 26945 "Pharaoh's sceptre (uncharged)". So
    when the GE does not list the name itself but does list its "(uncharged)"
    twin, use the twin. Drops only: clog slots and pets keep the row the name
    resolves to. Any failure keeps ``item``.
    """
    from utils.ge_value import find_item_id_by_name

    try:
        name, twin = _name_family(item_name)
        if name.lower().endswith(_UNCHARGED_SUFFIX) or await find_item_id_by_name(name):
            return item
        twin_id = await find_item_id_by_name(twin)
        if not twin_id or twin_id == item.item_id:
            return item
        from db.models import ItemList

        return session.query(ItemList).filter(ItemList.item_id == twin_id).first() or item
    except Exception as e:
        reraise_if_session_broken(e)
        print(f"[ClanBroadcast] tradeable twin lookup failed for {item_name!r}: {e}")
        return item


async def _plugin_copy_exists(session, subject, parsed, stamp) -> bool:
    """Did the subject's own plugin (or a manual submit) already record this?

    Matching is deliberately loose — same player, same item, close in time —
    because a broadcast line carries no guid, npc or kc to match harder on.
    Pets and clog slots are once-per-item, so bare existence answers those.
    A PB is covered when the stored (player, boss, bracket) time is already
    equal or faster. Anything that isn't a ``clan_chat`` row counts as
    coverage.
    """
    if parsed.kind == "personal_best":
        ms = _pb_time_to_ms(parsed.extra.get("time_text"))
        npc_id, _name = _resolve_pb_npc(session, parsed.extra.get("activity"))
        if not npc_id or ms <= 0:
            # Unresolvable either way — the record path will skip it too.
            return False
        from db.models import PersonalBestEntry

        return (
            session.query(PersonalBestEntry.id)
            .filter(
                PersonalBestEntry.player_id == subject.player_id,
                PersonalBestEntry.npc_id == npc_id,
                PersonalBestEntry.team_size == _pb_bracket(parsed),
                PersonalBestEntry.personal_best > 0,
                PersonalBestEntry.personal_best <= ms,
            )
            .first()
        ) is not None

    item = await ensure_item_by_name(session, parsed.item_name)
    if not item:
        return False
    item_ids = _equivalent_item_ids(session, item)

    if parsed.kind in ("item_drop", "raid_drop", "clue_item"):
        from sqlalchemy import or_

        from db.models import Drop

        window_start = stamp - timedelta(seconds=PLUGIN_COPY_LOOKBACK_SECONDS)
        return (
            session.query(Drop.drop_id)
            .filter(
                Drop.player_id == subject.player_id,
                Drop.item_id.in_(item_ids),
                Drop.date_added >= window_start,
                or_(Drop.source.is_(None), Drop.source != "clan_chat"),
            )
            .first()
        ) is not None

    if parsed.kind == "pet":
        from db.models import PlayerPet

        return (
            session.query(PlayerPet.player_id)
            .filter(
                PlayerPet.player_id == subject.player_id,
                PlayerPet.item_id.in_(item_ids),
            )
            .first()
        ) is not None

    if parsed.kind == "collection_log":
        from db.models import CollectionLogEntry

        return (
            session.query(CollectionLogEntry.log_id)
            .filter(
                CollectionLogEntry.player_id == subject.player_id,
                CollectionLogEntry.item_id.in_(item_ids),
            )
            .first()
        ) is not None

    return False


def _defer_broadcast(broadcast_data, world_type) -> bool:
    """Park a plugin-user broadcast for the grace window (see module docstring).

    The ORIGINAL payload is stored, so the replay recomputes everything —
    including ``received_at`` (the payload's ``_received_at`` survives the
    round-trip) and the deterministic guid — exactly as the first pass did.
    """
    try:
        entry = json.dumps(
            {"broadcast_data": broadcast_data, "world_type": world_type, "attempts": 0}
        )
        redis_client.client.zadd(
            DEFERRED_ZSET_KEY, {entry: time.time() + PLUGIN_GRACE_SECONDS}
        )
        return True
    except Exception as e:
        print(f"[ClanBroadcast] defer failed: {e}")
        return False


async def process_due_deferred_broadcasts(limit: int = DEFERRED_BATCH) -> int:
    """Replay deferred plugin-user broadcasts whose grace window has expired.

    Called by the webhook consumer's maintenance tick (~1/min). Each entry is
    claimed with ZREM before processing so a concurrent sweeper can't double-
    run it; a failed replay gets one delayed retry, then is dropped — the
    deterministic-guid layer makes a lost entry safe to re-relay. Returns the
    number of entries replayed.
    """
    try:
        client = redis_client.client
        due = client.zrangebyscore(
            DEFERRED_ZSET_KEY, "-inf", time.time(), start=0, num=int(limit)
        )
    except Exception:
        return 0
    replayed = 0
    for raw in due or []:
        try:
            if not client.zrem(DEFERRED_ZSET_KEY, raw):
                continue
        except Exception:
            continue
        text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
        try:
            entry = json.loads(text)
            await clan_broadcast_processor(
                entry.get("broadcast_data") or {},
                world_type=entry.get("world_type", "main"),
                _deferred_replay=True,
            )
            replayed += 1
        except Exception as e:
            print(f"[ClanBroadcast] deferred replay failed: {e}")
            try:
                entry = json.loads(text)
                attempts = int(entry.get("attempts") or 0) + 1
                if attempts < DEFERRED_MAX_ATTEMPTS:
                    entry["attempts"] = attempts
                    client.zadd(DEFERRED_ZSET_KEY, {json.dumps(entry): time.time() + 60})
            except Exception:
                pass
    return replayed


def _mirror_to_bridge(
    session, relayer, clan_slug: str, message: str, parsed, deferred_replay: bool,
    guid=None,
) -> int:
    """Mirror the raw broadcast line into the clan's two-way bridge channels.

    Independent of everything the tracking half decides: the bridge channel is
    a SYNCED view of the in-game clan chat box, which shows broadcasts next to
    player speech, so the line goes out whether or not it is a tracked kind,
    belongs to an opted-in group or produces a record and a notification. The
    two features are separate opt-ins (``clan_chat_bridge_enabled`` + channel
    vs ``clan_broadcast_tracking``) and either can be on alone.

    The one thing that stops a line is :data:`MIRROR_SUPPRESSED_KINDS`. That is
    a deny-list rather than a whitelist on purpose: an unrecognized line still
    mirrors, so a Jagex rewording can never silently stop the chat sync.

    Deferred replays (the plugin-user grace window) skip it — their first pass
    already mirrored the line, minutes earlier. So do plugin resends of a
    payload already taken (same ``guid``): the per-group first-sight claim
    lasts 60s and a resend can land minutes later. Returns channels staged.
    """
    if deferred_replay:
        return 0
    if parsed is not None and parsed.kind in MIRROR_SUPPRESSED_KINDS:
        _stat("bridge_suppressed_kind")
        return 0
    try:
        from services.clan_chat_bridge import (
            first_relay_delivery,
            mirror_broadcast_line,
            relayer_within_rate_limit,
        )

        if not first_relay_delivery(relayer.player_id, guid):
            _stat("bridge_retry_skipped")
            return 0
        if not relayer_within_rate_limit(relayer.player_id):
            _stat("bridge_rate_limited")
            return 0
        mirrored = mirror_broadcast_line(
            session, relayer.player_id, clan_slug, message, parsed=parsed
        )
        if mirrored:
            _stat("bridge_mirrored")
        # Same line, into the game for the clan's guests (suggestion #234):
        # the retry and rate checks above cover it, its own per-clan claim
        # keeps N relayers to one echo.
        try:
            from services.clan_chat_bridge import echo_broadcast_to_guests

            if echo_broadcast_to_guests(session, relayer.player_id, clan_slug, message, parsed=parsed):
                _stat("guest_echoed")
        except Exception as e:
            print(f"[ClanBroadcast] guest echo failed: {e}")
        return mirrored
    except Exception as e:
        # Mirroring is display; never let it cost the tracking record.
        print(f"[ClanBroadcast] bridge mirror failed: {e}")
        return 0


def _is_bridge_only(broadcast_data) -> bool:
    """Whether the relayer sent this line for the chat bridge alone.

    Before 6.0.17 the plugin forwarded ``CLAN_MESSAGE`` lines only when its
    "Clan Broadcasts" (tracking) toggle was on, so a clan whose relayers had
    only "Relay clan chat to Discord" enabled got player speech and no
    broadcasts at all — a clanmate's Twisted bow never reached the channel.
    Newer builds relay broadcasts whenever either toggle is on and mark the
    bridge-only ones with this flag. Embed fields arrive as strings."""
    return str(broadcast_data.get("bridge_only") or "").strip().lower() in ("1", "true", "yes")


async def _images_gate_blocks(session, group_id) -> bool:
    """Whether this group's images-only setting suppresses a chat notification.

    Only bites when the group ALSO turned :data:`NOTIFY_WITHOUT_IMAGES_KEY`
    off — see that constant. Governs every broadcast kind so drops, PBs, pets
    and clog slots behave the same way; before the key existed drops and PBs
    were gated while pets and clogs notified regardless.
    """
    if not await screenshot_required(session, group_id):
        return False
    from utils import group_config as gc

    if gc.is_truthy(gc.get(session, group_id, NOTIFY_WITHOUT_IMAGES_KEY, "1")):
        return False
    _stat("notify_blocked_images")
    return True


def _notify_enabled_groups(session, group_ids, key):
    """Subset of ``group_ids`` whose per-kind notify toggle is on.

    Broadcast tracking is an opt-in for *tracking*, not a blanket re-opt-in to
    every announcement: a group that turned ``notify_clogs`` off did not ask
    for clog embeds back because a clanmate now relays chat. Every kind must
    honour the same toggle its plugin processor reads, and unset reads as the
    registry default, as it does there (``gc.get_bulk_effective``). Chat tracking is main-world
    only (see clan_broadcast_processor), so never a ``seasonal_`` prefix.
    """
    from utils import group_config as gc

    gids = sorted(set(group_ids))
    bulk = gc.get_bulk_effective(session, gids, [key])
    return {gid for gid in gids if gc.is_truthy(bulk.get((gid, key)))}


def _config_values(session, group_ids, key):
    """``{group_id: stored value}`` for one key, registry default when unset."""
    from utils import group_config as gc

    gids = sorted(set(group_ids))
    if not gids:
        return {}
    bulk = gc.get_bulk_effective(session, gids, [key])
    return {gid: bulk.get((gid, key)) for gid in gids}


def _notification_gate(group_id, group_config_values, unit_value, total_value):
    """Mirror drop_processor's per-group announce criteria."""
    from utils import group_config as gc

    min_raw = group_config_values.get((group_id, "minimum_value_to_notify"))
    try:
        min_value = int(min_raw) if min_raw is not None else 2_500_000
    except (TypeError, ValueError):
        min_value = 2_500_000
    send_stacks = gc.is_truthy(group_config_values.get((group_id, "send_stacks_of_items")))
    return int(unit_value) >= min_value or (send_stacks and int(total_value) > min_value)


async def clan_broadcast_processor(
    broadcast_data, external_session=None, world_type="main", _deferred_replay=False
):
    """Process one relayed clan broadcast line. See module docstring.

    ``_deferred_replay=True`` marks the second pass of the plugin-user
    reconciliation (process_due_deferred_broadcasts): the multi-relayer
    dedupe, the rate limit and the bridge mirror were already paid on the
    first pass and are skipped, and the plugin-user branch records instead of
    deferring again.
    """

    session, use_external_session = select_session_and_flag(external_session)

    if world_type != "main":
        # League/seasonal clans broadcast too, but chat tracking is main-world
        # only in v1 (mirrors /manual-submit).
        return SubmissionResponse(True, "Clan broadcasts are not tracked for this world type")

    message_raw = broadcast_data.get("message")
    clan_name = broadcast_data.get("clan_name")
    relayer_name = broadcast_data.get("player_name", broadcast_data.get("player"))
    account_hash = broadcast_data.get("acc_hash")
    auth_key = broadcast_data.get("auth_key", None)
    if not message_raw or not clan_name or not relayer_name or not account_hash:
        return SubmissionResponse(False, "Missing clan broadcast fields")

    _stat("relayed")
    message = clean_broadcast_text(message_raw)
    # Plugin 6.1.31+ also sends the line exactly as the game delivered it,
    # tags and all, so a change to Jagex's chat markup (the 2026-11-18 coin
    # figures, the 2026-10-07 quest names) can be absorbed here instead of
    # waiting on a Plugin Hub release. The client's own cleaned copy stays
    # the fallback.
    raw_line = broadcast_data.get("raw")
    if raw_line:
        from_raw = clean_broadcast_text(raw_line)
        if from_raw:
            message = from_raw

    # Auth runs BEFORE parsing (it used to follow it) because the chat-bridge
    # mirror below depends on it: only an authenticated clanmate's line may
    # reach a Discord channel.
    relayer, authed, user_exists = await ensure_player_and_auth(
        session, str(relayer_name).strip(), str(account_hash), auth_key
    )
    if not relayer or not user_exists or not authed:
        _stat("relayer_auth_failed")
        return SubmissionResponse(False, "Relayer failed auth check")

    clan_slug = _clan_slug(clan_name)
    if not clan_slug:
        return SubmissionResponse(False, "Missing clan name")

    parsed = parse_broadcast(message)
    if raw_line and has_value_husk(message) and _bound_group_ids(session, relayer, clan_slug):
        # A figure we still cannot read even from the raw line: sample it so
        # the markup can be taught to clean_broadcast_text.
        _log_raw_husk(raw_line)
    mirrored = _mirror_to_bridge(
        session, relayer, clan_slug, message, parsed, _deferred_replay,
        guid=broadcast_data.get("guid"),
    )
    mirror_note = f" (mirrored to {mirrored} bridge channel(s))" if mirrored else ""

    if _is_bridge_only(broadcast_data):
        # Relayed by a member who turned on the chat bridge but not broadcast
        # tracking (plugin 6.0.17+). The bridge is a view of the whole chat
        # box, so the plugin forwards broadcasts for it either way — but this
        # relayer never opted into feeding records, so the line stops here.
        _stat("bridge_only")
        return SubmissionResponse(True, f"Broadcast relayed for the chat bridge only{mirror_note}")

    if parsed is None:
        _stat("unparsed")
        # Sampled to the journal only for a relayer whose own group opted
        # this clan in: relaying is on by default, and lines from clans that
        # never opted in must not be written anywhere (utils/clan_relay_gate).
        if mirrored or _bound_group_ids(session, relayer, clan_slug):
            _log_unknown_broadcast(message)
        return SubmissionResponse(mirrored > 0, f"Unrecognized clan broadcast{mirror_note}")
    _stat(f"kind:{parsed.kind}")
    if parsed.kind in COFFER_BROADCAST_KINDS:
        # Clan bank, not drop tracking: its own opt-in and its own dedupe
        # (the layer-1 "seen" key below would eat a real repeat deposit).
        return _process_coffer(
            session, use_external_session, broadcast_data, relayer, clan_slug,
            message, parsed, mirror_note,
        )
    if parsed.kind not in TRACKED_KINDS or not parsed.player:
        # Recognized-but-untracked (quests, PKs, roster churn, ...): a clean
        # no-op, not a rejection — the relayer did nothing wrong, and the line
        # still belongs in the bridge channel.
        return SubmissionResponse(
            True, f"Broadcast kind '{parsed.kind}' is not tracked{mirror_note}"
        )

    if not _deferred_replay and not _relayer_within_rate_limit(relayer.player_id):
        _stat("rate_limited")
        return SubmissionResponse(False, f"Clan broadcast rate limit exceeded{mirror_note}")

    bound_groups = _bound_group_ids(session, relayer, clan_slug)
    if not bound_groups:
        _stat("no_bound_group")
        return SubmissionResponse(
            mirrored > 0,
            "No group of yours has clan broadcast tracking enabled for this clan "
            f"(check the group's clan_chat_name setting){mirror_note}",
        )

    # Layer-1 dedupe: collapse the same line arriving from several relayers.
    # Skipped on deferred replay — the first pass already claimed the line
    # (and marked this key) before parking it.
    if not _deferred_replay:
        seen_key = f"clanchat:seen:{clan_slug}:{hashlib.sha256(dedupe_text(message).encode('utf-8')).hexdigest()[:24]}"
        if not _bundle_is_new(seen_key, RELAY_SEEN_TTL_SECONDS):
            _stat("duplicate_relay")
            return SubmissionResponse(True, "Broadcast already relayed by another clanmate")

    subjects = _find_subjects(session, parsed, list(bound_groups))
    if not subjects and not _names_a_team(parsed):
        subject, subject_group_ids = await _join_from_broadcast(
            session, str(parsed.player).strip(), list(bound_groups), clan_slug)
        if subject is not None:
            subjects = [(subject, subject_group_ids)]
    if not subjects:
        _stat("subject_not_in_roster")
        return SubmissionResponse(
            False,
            f"'{parsed.player}' is not on the roster of a bound group and "
            "could not be added to it",
        )
    stamp = received_at(broadcast_data)
    team_line = len(subjects) > 1

    if team_line:
        # One line credits several clanmates (ToA team PBs). Each is decided
        # on its own; a deferral parks the whole line once, and the replay
        # re-decides everyone, already-recorded teammates hitting their guid.
        deferred = False
        results = []
        for subject, subject_group_ids in subjects:
            result = await _record_for_subject(
                session, use_external_session, broadcast_data, world_type, parsed,
                subject, subject_group_ids, bound_groups, clan_slug, clan_name,
                message, stamp, _deferred_replay, allow_defer=not deferred,
                guid_salt=str(subject.player_id),
            )
            if result is _DEFERRED:
                deferred = True
                continue
            results.append(result)
        recorded = sum(1 for r in results if r is not None and r.success)
        note = " (plugin users deferred)" if deferred else ""
        return SubmissionResponse(
            True, f"Team broadcast handled for {len(subjects)} players, {recorded} ok{note}"
        )

    subject, subject_group_ids = subjects[0]
    result = await _record_for_subject(
        session, use_external_session, broadcast_data, world_type, parsed,
        subject, subject_group_ids, bound_groups, clan_slug, clan_name,
        message, stamp, _deferred_replay, allow_defer=True,
    )
    if result is _DEFERRED:
        return SubmissionResponse(
            True,
            f"{subject.player_name} uses the plugin; chat copy deferred "
            f"{PLUGIN_GRACE_SECONDS}s pending their own submission",
        )
    return result


#: Sentinel :func:`_record_for_subject` returns when it parked the line.
_DEFERRED = object()


def _names_a_team(parsed) -> bool:
    """A team PB line lists the whole raid party, and not all of them need be
    in the clan, so it proves no one's membership."""
    from utils.clan_broadcasts import team_names

    return parsed.kind == "personal_best" and len(team_names(str(parsed.player).strip())) > 1


def _find_subjects(session, parsed, group_ids):
    """``[(subject, subject_group_ids), ...]`` the line is about.

    Usually one player. Team PB lines name several ("A, B and C achieved
    ..."); the whole string is tried as one name first, because RSNs can
    themselves contain " and ", and only then split. Teammates not on a bound
    roster are simply left out.
    """
    from utils.clan_broadcasts import team_names

    whole = str(parsed.player).strip()
    subject, subject_group_ids = _find_subject_in_groups(session, whole, group_ids)
    if subject is not None:
        return [(subject, subject_group_ids)]
    if parsed.kind != "personal_best":
        return []
    names = team_names(whole)
    if len(names) < 2:
        return []
    found, seen = [], set()
    for name in names:
        subject, subject_group_ids = _find_subject_in_groups(session, name, group_ids)
        if subject is not None and subject.player_id not in seen:
            seen.add(subject.player_id)
            found.append((subject, subject_group_ids))
    return found


async def _record_for_subject(
    session, use_external_session, broadcast_data, world_type, parsed, subject,
    subject_group_ids, bound_groups, clan_slug, clan_name, message, stamp,
    _deferred_replay, *, allow_defer, guid_salt="",
):
    """Plugin-user reconciliation + the per-kind record for ONE subject.

    Returns a SubmissionResponse, or :data:`_DEFERRED` when the line was
    parked for the plugin grace window.
    """
    if parsed.kind == "delve":
        # An idempotent never-regress upsert, so a chat copy can never
        # double-count a plugin one: no reconciliation needed.
        return _process_chat_delve(session, use_external_session, parsed, subject, stamp)

    if parsed.kind == "collection_log" and parsed.extra.get("log_slots"):
        # The game's own count for this unlock: it re-anchors the plugin
        # count chain (bug #264), even when the plugin's copy wins below.
        try:
            from utils.clog_slots import record_truth

            record_truth(world_type, subject.player_id, parsed.extra.get("log_slots"),
                         parsed.item_name, stamp.timestamp())
        except Exception:
            pass

    if subject.account_hash and not _is_temp_account_hash(subject.account_hash):
        # Plugin-user reconciliation. Their own structured submission is
        # strictly richer, so it wins whenever it exists — but the plugin can
        # miss a drop (client closed, plugin off, mobile), so the chat copy is
        # a fallback, decided AFTER the grace window instead of never.
        if await _plugin_copy_exists(session, subject, parsed, stamp):
            _stat("suppressed_plugin_covered")
            return SubmissionResponse(
                True, f"{subject.player_name}'s own submission covers this; chat copy ignored"
            )
        if not _deferred_replay:
            if not allow_defer:
                # A teammate already parked this line; the replay decides us.
                return _DEFERRED
            if _defer_broadcast(broadcast_data, world_type):
                _stat("deferred_plugin_user")
                return _DEFERRED
            # Redis defer unavailable: keep the conservative pre-reconciliation
            # behaviour — suppressing risks a missed record, recording risks a
            # double-count, and only one of those is self-healing.
            _stat("suppressed_plugin_user")
            return SubmissionResponse(
                True, f"{subject.player_name} uses the plugin; chat copy ignored"
            )
        # Grace expired and still no plugin copy: the plugin missed it —
        # record the chat fallback below.
        _stat("recovered_plugin_gap")

    # Team lines salt the guid per player: one line, several records.
    cc_guid = _deterministic_guid(
        clan_slug, f"{message}|{guid_salt}" if guid_salt else message, stamp
    )
    await asyncio.sleep(0)

    if parsed.kind in ("item_drop", "raid_drop", "clue_item"):
        return await _process_chat_drop(
            session, use_external_session, broadcast_data, parsed, subject,
            subject_group_ids, bound_groups, cc_guid, stamp, clan_name,
        )
    if parsed.kind == "pet":
        return await _process_chat_pet(
            session, use_external_session, parsed, subject, subject_group_ids,
            bound_groups, cc_guid, stamp, message,
        )
    if parsed.kind == "collection_log":
        return await _process_chat_clog(
            session, use_external_session, parsed, subject, subject_group_ids,
            bound_groups, cc_guid, stamp,
        )
    if parsed.kind == "personal_best":
        return await _process_chat_pb(
            session, use_external_session, parsed, subject, subject_group_ids,
            cc_guid, stamp,
        )
    return SubmissionResponse(True, f"Broadcast kind '{parsed.kind}' is not tracked")


_NO_POINTS = {
    "receiver_points_awarded": 0,
    "receiver_current_points": 0,
    "total_points_awarded": 0,
    "awarded_members": [],
}


def _points_fields(result) -> dict:
    """The ``group_points_*`` notification fields, as the plugin processors
    fill them from a ``check_and_award_points`` result."""
    result = result or _NO_POINTS
    members = result.get("awarded_members", []) or []
    return {
        "group_points_awarded": int(result.get("receiver_points_awarded", 0) or 0),
        "group_points_receiver_total": int(result.get("receiver_current_points", 0) or 0),
        "group_points_member_count": len(members),
        "group_points_members_awarded": members,
    }


async def _award_chat_points(session, reason, group_ids, subject, value, *,
                             entry_id=None, guid=None, stamp=None, item_id=None,
                             npc_id=None, quantity=None, plan_pet=None) -> dict:
    """Clan points for a chat record, in the groups that opted in.

    Off unless the group set ``points_from_clan_chat`` (and runs points at
    all). A chat line carries no party roster, so the award is the subject's
    alone: no split, and ``points_group_content_only`` treats a chat drop as
    solo content. Errors never fail the record; ``check_and_award_points``
    already isolates its writes in a SAVEPOINT.

    ``plan_pet`` = ``(pet_name, pet_item_id)`` applies the pet once-per-group
    and duplicate rules (pet_points.plan_live_pet), as pet_processor does.
    Returns ``{group_id: result}`` for groups that ran the award pass.
    """
    from .common import check_group_point_system_active
    from .point_awards import CLAN_CHAT_POINTS_KEY, check_and_award_points, group_flag_enabled

    out = {}
    for gid in sorted(set(group_ids or ())):
        try:
            if not group_flag_enabled(gid, CLAN_CHAT_POINTS_KEY, session):
                continue
            if not check_group_point_system_active(gid, session):
                continue
            extra = {}
            if plan_pet is not None:
                from .pet_points import DUPLICATE_ENTRY_TYPE, DUPLICATE_REASON, plan_live_pet

                plan = plan_live_pet(session, gid, subject.player_id, plan_pet[0], plan_pet[1])
                if not plan.award:
                    continue
                if plan.duplicate:
                    extra = {
                        "ledger_reason": DUPLICATE_REASON,
                        "entry_type": DUPLICATE_ENTRY_TYPE,
                        "fixed_award": plan.duplicate_award,
                    }
            out[gid] = await check_and_award_points(
                reason, gid, subject.player_id, value,
                players_included=None, item_id=item_id, npc_id=npc_id,
                quantity=quantity, entry_id=entry_id, submission_guid=guid,
                submission_timestamp=int(stamp.timestamp()) if stamp else None,
                external_session=session, **extra,
            )
            if int(out[gid].get("total_points_awarded", 0) or 0) > 0:
                _stat(f"points_{reason}")
        except Exception as e:
            reraise_if_session_broken(e)
            print(f"[ClanBroadcast] {reason} points failed for group {gid}: {e}")
    return out


def _process_chat_delve(session, use_external_session, parsed, subject, stamp):
    """Raise the subject's deepest Doom delve (the Hall of Fame board) through
    the plugin path's own atomic GREATEST upsert. No notification: deepest
    delve has none on the plugin path either."""
    from utils.doom_delve import MAX_LEVEL, record_completed

    level = int(parsed.extra.get("level") or 0)
    if not 1 <= level <= MAX_LEVEL:
        _stat("delve_out_of_range")
        return SubmissionResponse(True, f"Delve level {level} out of range; skipped")
    try:
        with session.begin_nested():
            record_completed(session, subject.player_id, level, True, at=stamp)
        if use_external_session:
            session.flush()
        else:
            session.commit()
    except Exception as e:
        try:
            session.rollback()
        except Exception:
            pass
        return SubmissionResponse(False, f"Deepest delve update failed: {e}")
    _stat("delves_recorded")
    return SubmissionResponse(
        True, f"Deepest delve for {subject.player_name} raised to at least {level}"
    )


async def _process_chat_drop(
    session, use_external_session, broadcast_data, parsed, subject,
    subject_group_ids, bound_groups, cc_guid, stamp, clan_name,
):
    if not await ensure_can_create(session, cc_guid, "clan_broadcast"):
        _stat("duplicate_guid")
        return SubmissionResponse(True, "Broadcast already recorded")

    item = await ensure_item_by_name(session, parsed.item_name)
    if not item:
        _stat("unknown_item")
        return SubmissionResponse(False, f"Item {parsed.item_name} could not be resolved")
    item = await _tradeable_drop_item(session, item, parsed.item_name)

    # Server pricing is authoritative; the broadcast's coin figure (stack
    # total) only sanity-flags gross divergence. Raid/untradeable lines carry
    # no figure at all — provided_value=0 lets the GE price stand alone.
    text_total = parsed.value_gp or 0
    text_unit = int(text_total / parsed.quantity) if text_total and parsed.quantity else 0
    unit_value = int(await get_true_item_value(parsed.item_name, text_unit, item_id=item.item_id))
    total_value = unit_value * parsed.quantity
    if text_total and total_value and (
        total_value > text_total * 2 or text_total > total_value * 2
    ):
        print(
            f"[ClanBroadcast] Value divergence for {parsed.item_name}: "
            f"broadcast said {text_total}, priced {total_value}; using priced"
        )
        _stat("value_divergence")

    # Storage floor: only groups whose clan_broadcast_min_value the drop meets
    # count it; if none do, no row is written at all.
    qualifying = {
        gid for gid in subject_group_ids if total_value >= bound_groups.get(gid, 0)
    }
    if not qualifying:
        _stat("below_min_value")
        return SubmissionResponse(True, "Drop below every bound group's clan broadcast minimum")

    # Attribute to the source the line named ("... from Alchemical Hydra") when
    # it resolves to a real npc_list row. A line that names nothing gets the
    # item's sole source if it has one. The sentinel covers the rest:
    # multi-source items, and novel/garbled names (never inferred over, since
    # the line did name something), which must never mint a boss row.
    named = parsed.extra.get("source")
    npc_id, npc_name = _resolve_npc(session, named)
    if npc_id is None and not named:
        npc_id, npc_name = _resolve_npc(
            session,
            _inferred_drop_source(parsed.item_name, from_raid=parsed.kind == "raid_drop"),
        )
        if npc_id is not None:
            _stat("drop_npc_inferred")
    elif npc_id is not None:
        _stat("drop_npc_resolved")
    if npc_id is None:
        npc_id = await _ensure_sentinel_npc_id(session)
        npc_name = SENTINEL_NPC_NAME
        _stat("drop_npc_sentinel")
        if npc_id is None:
            return SubmissionResponse(False, "Sentinel NPC row unavailable")

    drop = await db.create_drop_object(
        item_id=item.item_id,
        player_id=subject.player_id,
        date_received=stamp,
        npc_id=npc_id,
        value=unit_value,
        quantity=parsed.quantity,
        image_url=None,
        authed=False,
        attachment_url=None,
        attachment_type=None,
        used_api=False,
        unique_id=cc_guid,
        existing_session=session if use_external_session else None,
        source="clan_chat",
        kill_count=None,
    )
    if not drop:
        return SubmissionResponse(False, "Failed to create chat drop")
    _stat("drops_recorded")

    # Groups that must NOT count this drop: every real group of the subject
    # that isn't bound+opted-in for this clan, plus bound groups under floor.
    from sqlalchemy import text as sql_text

    subject_all_gids = [
        gid for (gid,) in session.execute(
            sql_text("SELECT DISTINCT group_id FROM user_group_association WHERE player_id = :pid"),
            {"pid": subject.player_id},
        ).all() if gid and gid > 2
    ]
    exclusions = {}
    for gid in subject_all_gids:
        if gid not in qualifying:
            reason = (
                "clan_broadcast:below_min" if gid in bound_groups and gid in subject_group_ids
                else "clan_broadcast:not_opted_in"
            )
            exclusions[gid] = reason
    try:
        _record_group_exclusions(session, drop.drop_id, exclusions)
        if use_external_session:
            session.flush()
        else:
            session.commit()
    except Exception as e:
        try:
            session.rollback()
        except Exception:
            pass
        print(f"[ClanBroadcast] Failed to record group exclusions for drop {drop.drop_id}: {e}")

    try:
        redis_updates.add_to_player(
            subject, drop, world_type="main",
            item_name=parsed.item_name, npc_name=npc_name,
            exclude_group_ids=set(exclusions),
        )
    except Exception as e:
        print(f"[ClanBroadcast] Redis update failed for drop {drop.drop_id}: {e}")

    # Clan points only where the group opted in (points_from_clan_chat);
    # never events or splits — deliberate (see module docstring).
    points = await _award_chat_points(
        session, "drop", qualifying, subject, total_value,
        entry_id=drop.drop_id, guid=cc_guid, stamp=stamp, item_id=item.item_id,
        npc_id=npc_id, quantity=parsed.quantity,
    )

    # Notifications for qualifying groups, mirroring drop_processor's gates.
    from utils import group_config as gc

    group_config_values = gc.get_bulk(
        session, sorted(qualifying), ["minimum_value_to_notify", "send_stacks_of_items"]
    )
    notified = 0
    for gid in sorted(qualifying):
        if not _notification_gate(gid, group_config_values, unit_value, total_value):
            continue
        if await _images_gate_blocks(session, gid):
            continue
        notification_data = {
            "drop_id": drop.drop_id,
            "guid": cc_guid,
            "item_name": parsed.item_name,
            "npc_name": npc_name,
            "value": unit_value,
            "quantity": parsed.quantity,
            "total_value": total_value,
            "kill_count": None,
            "player_name": subject.player_name,
            "player_id": subject.player_id,
            "image_url": None,
            "video_key": None,
            "attachment_type": None,
            **_points_fields(points.get(gid)),
            "points_awarded": _points_fields(points.get(gid))["group_points_awarded"],
            "has_awarded_points": int((points.get(gid) or {}).get("total_points_awarded", 0) or 0) > 0,
            "world_type": "main",
            "plugin_version": broadcast_data.get("p_v"),
            "via_clan_broadcast": True,
            "clan_name": clean_broadcast_text(clan_name),
        }
        await create_notification(
            "drop", subject.player_id, notification_data, gid,
            existing_session=session if use_external_session else None,
        )
        notified += 1

    debug_print(
        f"[ClanBroadcast] Recorded {parsed.item_name} x{parsed.quantity} "
        f"({total_value} gp) from {npc_name} for {subject.player_name} "
        f"via {clean_broadcast_text(clan_name)}; "
        f"groups={sorted(qualifying)} notified={notified}"
    )
    return SubmissionResponse(True, f"Recorded chat drop for {subject.player_name}")


async def _process_chat_pb(
    session, use_external_session, parsed, subject, subject_group_ids, cc_guid, stamp,
):
    """Record a broadcast personal best, mirroring pb_processor's write gate.

    The invariant that matters (ticket #361 territory): a chat time may only
    CREATE a bracket row or IMPROVE it — a stored faster time is never
    overwritten. Bracket comes from the broadcast itself for raids
    ("(Team Size: N)"); everything else is Solo, the same default the plugin
    path applies. Unknown activities skip rather than minting NPCs. Clan
    points only where the group opted in; no DMs — chat rows stay
    second-class (module docstring).
    """
    if not await ensure_can_create(session, cc_guid, "pb"):
        _stat("duplicate_guid")
        return SubmissionResponse(True, "PB broadcast already recorded")

    time_ms = _pb_time_to_ms(parsed.extra.get("time_text"))
    if time_ms <= 0:
        _stat("pb_unparsed_time")
        return SubmissionResponse(True, "PB time not parseable; skipped")
    npc_id, boss_name = _resolve_pb_npc(session, parsed.extra.get("activity"))
    if not npc_id:
        _stat("pb_npc_unresolved")
        _note_unresolved_pb_activity(parsed.extra.get("activity"))
        return SubmissionResponse(
            True, f"PB activity {parsed.extra.get('activity')!r} is not a known boss; skipped"
        )
    from utils.pb_floors import below_floor

    if below_floor(boss_name, time_ms):
        _stat("pb_below_floor")
        return SubmissionResponse(True, f"PB time is faster than any whole {boss_name} run; skipped")
    team_size = _pb_bracket(parsed)
    # The broadcast prints the achiever's own timing mode: hundredths when
    # precise timing is on, whole seconds when it is off.
    from utils.pb_time import time_is_precise

    precise = time_is_precise(str(parsed.extra.get("time_text") or ""))

    from db.models import PersonalBestEntry

    old_time = None
    row = (
        session.query(PersonalBestEntry)
        .filter(
            PersonalBestEntry.player_id == subject.player_id,
            PersonalBestEntry.npc_id == npc_id,
            PersonalBestEntry.team_size == team_size,
        )
        .first()
    )
    if row is not None:
        if row.personal_best and 0 < row.personal_best <= time_ms:
            _stat("pb_not_better")
            return SubmissionResponse(True, "Stored PB is already equal or faster")
        old_time = row.personal_best
        row.personal_best = time_ms
        row.kill_time = time_ms
        row.precise_timing = precise
        row.new_pb = True
        row.date_added = stamp
    else:
        row = PersonalBestEntry(
            player_id=subject.player_id,
            npc_id=npc_id,
            team_size=team_size,
            new_pb=True,
            personal_best=time_ms,
            kill_time=time_ms,
            precise_timing=precise,
            date_added=stamp,
            image_url="",
            video_url=None,
            used_api=False,
            unique_id=cc_guid,
        )
        # SAVEPOINT like pb_processor: a unique_id replay must discard only
        # this row, never poison the caller's staged work.
        try:
            with session.begin_nested():
                session.add(row)
                session.flush()
        except Exception:
            debug_print("[ClanBroadcast] PB row create failed (likely replay)")
            return SubmissionResponse(True, "PB broadcast already recorded")
    if use_external_session:
        session.flush()
    else:
        session.commit()
    _stat("pbs_recorded")
    points = await _award_chat_points(
        session, "pb", subject_group_ids, subject, 1,
        entry_id=getattr(row, "id", None), guid=cc_guid, stamp=stamp,
    )

    # Near-real-time HOF refresh + top-25 ticker, mirroring pb_processor.
    try:
        redis_client.client.rpush(
            "hof:refresh:queue",
            json.dumps({"player_id": int(subject.player_id), "npc_id": int(npc_id)}),
        )
    except Exception:
        pass
    try:
        from services.realtime import publish_feed_personal_best
        from utils.format import convert_from_ms
        from utils.pb_rank import pb_board_rank

        ranked = pb_board_rank(session, npc_id, team_size, subject.player_id)
        if ranked is not None and ranked[0] <= 25:
            publish_feed_personal_best(
                player_id=subject.player_id,
                player_name=subject.player_name,
                npc_id=npc_id,
                npc_name=boss_name,
                time_ms=time_ms,
                time_display=convert_from_ms(time_ms),
                team_size=team_size,
                rank=ranked[0],
            )
    except Exception as e:
        debug_print(f"[ClanBroadcast] Ticker PB publish failed: {e}")

    # Group notifications: same notify_pbs + screenshot gates as pb_processor.
    enabled = _notify_enabled_groups(session, subject_group_ids, "notify_pbs")
    # The group's own PB filters (suggestion #239), as pb_processor applies them.
    withheld, speed_tier = {}, None
    try:
        from .pb import pb_post_filter

        withheld, speed_tier = pb_post_filter(
            session, sorted(enabled), npc_id=npc_id, npc_name=boss_name, team_size=team_size,
            player_id=subject.player_id, time_ms=time_ms, old_time_ms=old_time,
        )
    except Exception as e:
        reraise_if_session_broken(e)
        debug_print(f"[ClanBroadcast] PB post filter failed: {e}")
    notified = 0
    for gid in sorted(set(subject_group_ids)):
        if gid not in enabled:
            continue
        if await _images_gate_blocks(session, gid):
            continue
        if gid in withheld:
            _stat("pb_filtered_by_group")
            continue
        notification_data = {
            "player_name": subject.player_name,
            "player_id": subject.player_id,
            "pb_id": row.id,
            "guid": cc_guid,
            "npc_id": npc_id,
            "boss_name": boss_name,
            "time_ms": time_ms,
            "old_time_ms": old_time,
            "team_size": team_size,
            "kill_time_ms": time_ms,
            "image_url": "",
            "video_key": None,
            **_points_fields(points.get(gid)),
            "speed_tier": speed_tier,
            "world_type": "main",
            "plugin_version": None,
            "via_clan_broadcast": True,
        }
        await create_notification(
            "pb", subject.player_id, notification_data, gid,
            existing_session=session if use_external_session else None,
        )
        notified += 1

    return SubmissionResponse(
        True,
        f"Recorded chat PB for {subject.player_name}: {boss_name} ({team_size}) "
        f"in {time_ms}ms ({notified} groups notified)",
    )


#: The name the plugin sends when it saw a pet but could not read which one.
UNNAMED_PLUGIN_PET = "Unknown Pet"


def _unnamed_pet_group_ids(rows) -> set:
    """Groups among ``(group_id, data_json)`` queue rows that were sent a
    plugin pet post with no pet name. Clan-broadcast rows never count."""
    out = set()
    for gid, raw in rows:
        try:
            data = json.loads(raw) if isinstance(raw, str) else dict(raw or {})
        except Exception:
            continue
        if data.get("via_clan_broadcast"):
            continue
        if str(data.get("pet_name") or "").strip() == UNNAMED_PLUGIN_PET:
            out.add(gid)
    return out


def _groups_told_unnamed_pet(session, player_id, stamp) -> set:
    """Groups that already posted this player's pet as "Unknown Pet".

    The plugin names a pet from the clan broadcast it sees, and since the
    2026-11-18 update it can fail to (the pronoun its pattern needs is a
    stripped tag variable). It then posts "Unknown Pet" and records nothing,
    because that name resolves to no item. ``_plugin_copy_exists`` keys on the
    pet row, so it sees no plugin copy, and the broadcast would post the
    same pet a second time, correctly named (ticket 544). The broadcast still
    records the pet; only that second post is skipped, in those groups.
    """
    try:
        from db.models import NotificationQueue

        since = stamp - timedelta(seconds=PLUGIN_COPY_LOOKBACK_SECONDS)
        rows = (
            session.query(NotificationQueue.group_id, NotificationQueue.data)
            .filter(
                NotificationQueue.player_id == player_id,
                NotificationQueue.notification_type == "pet",
                NotificationQueue.created_at >= since,
            )
            .all()
        )
    except Exception as e:
        debug_print(f"[ClanBroadcast] unnamed plugin pet lookup failed: {e}")
        return set()
    return _unnamed_pet_group_ids(rows)


async def _process_chat_pet(
    session, use_external_session, parsed, subject, subject_group_ids,
    bound_groups, cc_guid, stamp, message,
):
    if not await ensure_can_create(session, cc_guid, "pet"):
        _stat("duplicate_guid")
        return SubmissionResponse(True, "Pet broadcast already recorded")

    pet_item = await ensure_item_by_name(session, parsed.item_name)
    pet_item_id = pet_item.item_id if pet_item else None

    from db.models import PlayerPet

    is_new_pet = True
    if pet_item_id:
        existing = (
            session.query(PlayerPet)
            .filter(PlayerPet.player_id == subject.player_id, PlayerPet.item_id == pet_item_id)
            .first()
        )
        is_new_pet = existing is None

    if is_new_pet and pet_item_id:
        try:
            # SAVEPOINT like pet_processor: a unique_id replay must discard
            # only this row, never poison the caller's staged work.
            with session.begin_nested():
                session.add(PlayerPet(
                    player_id=subject.player_id,
                    item_id=pet_item_id,
                    pet_name=parsed.item_name,
                    unique_id=cc_guid,
                    date_added=stamp,
                ))
                session.flush()
            if use_external_session:
                session.flush()
            else:
                session.commit()
            _stat("pets_recorded")
        except Exception as e:
            debug_print(f"[ClanBroadcast] Pet row create failed (likely replay): {e}")
            is_new_pet = False

    milestone = None
    if parsed.extra.get("milestone_count") is not None:
        milestone = f"{parsed.extra['milestone_count']:,} {parsed.extra.get('milestone_unit') or ''}".strip()

    from utils.osrs_pets import skilling_pet_source

    source = parsed.extra.get("source") or skilling_pet_source(parsed.item_name)
    from utils.pet_notifications import group_announces_duplicate, is_duplicate

    # The broadcast line itself says whether it is a duplicate.
    pet_is_duplicate = is_duplicate(is_new_pet, bool(parsed.extra.get("duplicate")))
    points = {}
    if pet_item_id:
        # Once-per-group + duplicate rules decide (plan_live_pet), exactly as
        # pet_processor; an unresolvable pet name earns nothing.
        points = await _award_chat_points(
            session, "pet", subject_group_ids, subject, 1,
            entry_id=pet_item_id, guid=cc_guid, stamp=stamp, item_id=pet_item_id,
            plan_pet=(parsed.item_name, pet_item_id),
        )
    enabled = _notify_enabled_groups(session, subject_group_ids, "notify_pets")
    already_told = _groups_told_unnamed_pet(session, subject.player_id, stamp)
    notified = 0
    for gid in sorted(set(subject_group_ids)):
        if gid not in enabled:
            continue
        if gid in already_told:
            _stat("pet_unnamed_plugin_copy")
            continue
        if pet_is_duplicate and not group_announces_duplicate(session, gid, parsed.item_name):
            continue
        if await _images_gate_blocks(session, gid):
            continue
        notification_data = {
            "group_id": gid,
            "player_name": subject.player_name,
            "player_id": subject.player_id,
            "guid": cc_guid,
            "pet_name": parsed.item_name,
            "source": source,
            "npc_name": source,
            "killcount": None,
            "milestone": milestone,
            "duplicate": pet_is_duplicate,
            "previously_owned": None,
            "game_message": message,
            "image_url": "",
            "video_key": None,
            "item_id": pet_item_id,
            "npc_id": None,
            "is_new_pet": is_new_pet,
            "is_duplicate": pet_is_duplicate,
            **_points_fields(points.get(gid)),
            "world_type": "main",
            "plugin_version": None,
            "via_clan_broadcast": True,
        }
        await create_notification(
            "pet", subject.player_id, notification_data, gid,
            existing_session=session if use_external_session else None,
        )
        notified += 1
    return SubmissionResponse(True, f"Recorded chat pet for {subject.player_name} ({notified} groups)")


async def _record_chat_clog(session, use_external_session, parsed, subject, item, cc_guid, stamp):
    """Write the broadcast's collection-log slot unless the subject has it.

    Returns the new row, or ``None`` when nothing was written (replay, slot
    already owned, no source row)."""
    from db.models import CollectionLogEntry

    if not await ensure_can_create(session, cc_guid, "clog"):
        _stat("duplicate_guid")
        return
    owned = (
        session.query(CollectionLogEntry.log_id)
        .filter(
            CollectionLogEntry.player_id == subject.player_id,
            CollectionLogEntry.item_id.in_(_equivalent_item_ids(session, item)),
        )
        .first()
    )
    if owned is not None:
        _stat("clog_already_owned")
        return
    # The line names no source: the item's only real source when it has one,
    # else the sentinel (never a minted boss row).
    npc_id, _name = _resolve_npc(session, _inferred_drop_source(parsed.item_name))
    if npc_id is None:
        npc_id = await _ensure_sentinel_npc_id(session)
        if npc_id is None:
            return
    entry = CollectionLogEntry(
        player_id=subject.player_id,
        item_id=item.item_id,
        npc_id=npc_id,
        reported_slots=parsed.extra.get("log_slots"),
        unique_id=cc_guid,
        used_api=False,
        date_added=stamp,
        date_updated=stamp,
    )
    try:
        # SAVEPOINT like the pet path: a GUID replay discards only this row.
        with session.begin_nested():
            session.add(entry)
            session.flush()
        if use_external_session:
            session.flush()
        else:
            session.commit()
        _stat("clogs_recorded")
        return entry
    except Exception as e:
        reraise_if_session_broken(e)
        debug_print(f"[ClanBroadcast] Clog row create failed (likely replay): {e}")
    return None


async def _process_chat_clog(
    session, use_external_session, parsed, subject, subject_group_ids,
    bound_groups, cc_guid, stamp,
):
    """Record the unlocked slot, then notify.

    The row is what makes the slot count on the Clan Log (services/clan_log
    reads ``collection``), the same way a pet broadcast writes ``player_pets``.
    It is written only when the subject holds no row for that item: a slot is
    unlocked once, and a plugin user's own copy was already given the grace
    window by ``_plugin_copy_exists``. The player's slot totals still come from
    WOM / state sync, never from counting these rows.
    """
    try:
        # Kept alongside the row's GUID: a slot the subject already owned
        # writes no row, and its replay must stay silent too.
        if not redis_client.client.set(f"clanchat:clognotif:{cc_guid}", "1", nx=True, ex=86400):
            return SubmissionResponse(True, "Collection log broadcast already notified")
    except Exception:
        pass

    item = await ensure_item_by_name(session, parsed.item_name)
    points = {}
    if item is not None:
        entry = await _record_chat_clog(
            session, use_external_session, parsed, subject, item, cc_guid, stamp,
        )
        if entry is not None:
            # Only a newly written slot pays, so a slot the subject already
            # owned (or a replay) can never earn twice.
            points = await _award_chat_points(
                session, "clog", subject_group_ids, subject, 1,
                entry_id=getattr(entry, "log_id", None), guid=cc_guid, stamp=stamp,
                item_id=item.item_id, npc_id=entry.npc_id,
            )
    # The line never names a source, so {npc_name} used to render as "None"
    # (ticket #476). Use the item's only real source when it has one, like
    # the drop path does, else say where it came from.
    source = _inferred_drop_source(parsed.item_name) or SENTINEL_NPC_NAME
    _stat("clogs_notified")
    enabled = _notify_enabled_groups(session, subject_group_ids, "notify_clogs")
    # Same page-completion rule as clog_processor (suggestion #238).
    from utils.clog_collections import NOTIFY_MODE_KEY, completed_page, notify_mode

    completed_collection = None
    try:
        completed_collection = completed_page(
            session, subject.player_id, item.item_id if item else None, parsed.item_name, source,
        )
    except Exception as e:
        reraise_if_session_broken(e)
        debug_print(f"[ClanBroadcast] Collection log page check failed: {e}")
    modes = _config_values(session, enabled, NOTIFY_MODE_KEY)
    notified = 0
    for gid in sorted(set(subject_group_ids)):
        if gid not in enabled:
            continue
        if notify_mode(modes.get(gid)) == "completed" and not completed_collection:
            _stat("clog_page_incomplete")
            continue
        if await _images_gate_blocks(session, gid):
            continue
        notification_data = {
            "player_name": subject.player_name,
            "player_id": subject.player_id,
            "guid": cc_guid,
            "item_name": parsed.item_name,
            "npc_name": source,
            "image_url": "",
            "video_key": None,
            "kc_received": None,
            "item_id": item.item_id if item else None,
            "log_slots": parsed.extra.get("log_slots"),
            "log_total": parsed.extra.get("log_total"),
            "completed_collection": completed_collection,
            "collection_name": completed_collection,
            **_points_fields(points.get(gid)),
            "world_type": "main",
            "plugin_version": None,
            "via_clan_broadcast": True,
        }
        await create_notification(
            "clog", subject.player_id, notification_data, gid,
            existing_session=session if use_external_session else None,
        )
        notified += 1
    return SubmissionResponse(True, f"Notified clog broadcast for {subject.player_name} ({notified} groups)")
