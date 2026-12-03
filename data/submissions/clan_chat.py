"""Clan chat mirror intake (``type=clan_chat``): game → Discord direction of
the chat bridge.

The plugin relays ``CLAN_CHAT`` player lines (only when its bridge toggle is
on) as ``{clan_name, sender, rank, message}`` plus the standard relayer
identity fields. This processor authenticates the RELAYER, binds the line to
the relayer's bridge-enabled groups (``clan_chat_name`` match — same trust
shape as clan_broadcast), collapses the copies N relaying clanmates produce,
and stages the line for the core bot's batched channel send
(``services/clan_chat_bridge``). No DB rows: mirrored chatter is ephemeral.

Lines the bridge itself put in the game's chat box are dropped here rather
than relayed onward — see ``is_bridge_echo`` and the loop-safety note in
``services/clan_chat_bridge``.

Deliberately NOT reusing the broadcast processor: broadcasts are system lines
that become tracked records; this is player speech that becomes display. The
only shared pieces are the binding rule and the dedupe idiom.
"""

import hashlib

from utils.clan_broadcasts import clan_slug, clean_broadcast_text

from .common import (
    SubmissionResponse,
    ensure_player_and_auth,
    select_session_and_flag,
)

#: Multi-relayer collapse window, matching
#: ``clan_chat_bridge.BROADCAST_SEEN_TTL_SECONDS``. It started at 10s on the
#: theory that repeated identical lines are legitimate in chat ("gz", "grats")
#: so the window should sit between "two relayers seeing one line" and "two
#: humans typing the same thing". Relayers are nowhere near that punctual: a
#: 2026-09-02 sample of 2,606 mirrored lines across nine bridged clans found
#: 42 duplicates, clustered at 10-25s apart (one clan ran 23% duplicated on
#: only two relayers), while the 60s broadcast path duplicated 0 of 408 lines
#: through the same relay, batching, queue and claim idiom. The spread is
#: structural — the plugin's 2s flush debounce drifts out of phase per client,
#: and its retry backoff alone reaches 15s by the fourth attempt.
#:
#: The window no longer suppresses genuine repeats at all: the claim counts
#: copies PER RELAYER (``clan_chat_bridge.claim_relayed_line``), and one
#: client sees each real line exactly once, so a player saying "gz" twice is
#: two copies from every relayer and mirrors twice. Only a second relayer's
#: copies of lines already shown are dropped. (It used to be a plain SET NX on
#: ``sender|message``, which ate every repeat inside the minute.)
CHAT_SEEN_TTL_SECONDS = 60

#: Defensive caps (the client caps chat at ~80 visible chars already).
MESSAGE_MAX_CHARS = 200
SENDER_MAX_CHARS = 32


async def clan_chat_processor(chat_data, external_session=None, world_type="main"):
    """Process one relayed clan chat line. See module docstring."""

    session, _use_external_session = select_session_and_flag(external_session)

    if world_type != "main":
        return SubmissionResponse(True, "Clan chat is not bridged for this world type")

    message = clean_broadcast_text(chat_data.get("message"))[:MESSAGE_MAX_CHARS]
    # Tested before the cap: a long Discord display name can push the marker
    # past SENDER_MAX_CHARS, and the echo has to be recognizable either way.
    full_sender = clean_broadcast_text(chat_data.get("sender"))
    sender = full_sender[:SENDER_MAX_CHARS]
    clan_name = chat_data.get("clan_name")
    relayer_name = chat_data.get("player_name", chat_data.get("player"))
    account_hash = chat_data.get("acc_hash")
    if not message or not sender or not clan_name or not relayer_name or not account_hash:
        return SubmissionResponse(False, "Missing clan chat fields")

    from services.clan_chat_bridge import is_bridge_echo

    # A Discord line the bridge rendered into the game chat box, relayed back
    # by a plugin build predating the client-side guard. Dropped ahead of auth:
    # it is a guaranteed no-op, and auth costs a DB round trip to reach it.
    if is_bridge_echo(full_sender):
        return SubmissionResponse(True, "Ignored the bridge's own Discord line")

    relayer, authed, user_exists = await ensure_player_and_auth(
        session, str(relayer_name).strip(), str(account_hash), chat_data.get("auth_key")
    )
    if not relayer or not user_exists or not authed:
        return SubmissionResponse(False, "Relayer failed auth check")

    from services.clan_chat_bridge import (
        bridge_bound_groups,
        canonical_line_digest,
        claim_relayed_line,
        first_relay_delivery,
        push_mirror_line,
        relayer_within_rate_limit,
    )

    # A plugin resend of a payload we already took (same embed guid). Ahead of
    # the rate limit so retries don't spend the relayer's budget.
    if not first_relay_delivery(relayer.player_id, chat_data.get("guid")):
        return SubmissionResponse(True, "Line already received (plugin retry)")

    slug = clan_slug(clan_name)
    if not slug:
        return SubmissionResponse(False, "Missing clan name")

    def _line_digest():
        raw = hashlib.sha256(f"{sender}|{message}".encode("utf-8")).hexdigest()[:24]
        # Every client censors profanity for itself ("Bowfa" -> "Bow*a"), so
        # one line reaches us in several spellings. They must share one
        # digest, or each mirrors separately and a censored self line looks
        # unheard (muted).
        return canonical_line_digest(slug, sender, message, raw)

    def _note_witness():
        # A copy we won't keep still proves the game delivered the line to
        # this clanmate. Their plugin counts as a witness for the muted check
        # (it is online in the clan), so their copy must count too, or the
        # sender is flagged muted when only such clanmates are around
        # (bug #263).
        if is_own_line(chat_data.get("self"), sender, relayer.player_name):
            return
        try:
            from services import clan_chat_muted

            clan_chat_muted.note_witness(slug, _line_digest(), relayer.player_id)
        except Exception:
            pass

    if not relayer_within_rate_limit(relayer.player_id):
        _note_witness()
        return SubmissionResponse(False, "Clan chat rate limit exceeded")

    bound = bridge_bound_groups(session, relayer.player_id, slug)
    if not bound:
        _note_witness()
        return SubmissionResponse(
            False, "No group of yours has the clan chat bridge enabled for this clan"
        )

    digest = _line_digest()
    claimed = claim_relayed_line(
        f"chatbridge:seen:{slug}:{digest}", relayer.player_id, CHAT_SEEN_TTL_SECONDS
    )

    # The relayer's own line (plugin 6.1.10+ marks it). A muted player's line only
    # ever exists on their own client, so these feed the muted-member relay
    # (services/clan_chat_muted). Only the relayer can speak for themselves.
    self_line = is_own_line(chat_data.get("self"), sender, relayer.player_name)
    muted = False
    if self_line:
        from services import clan_chat_muted

        muted = clan_chat_muted.is_flagged(slug, relayer.player_id)

    if not claimed:
        if self_line:
            # Another clanmate's copy got here first, so the game delivered it:
            # the sender is not muted.
            clan_chat_muted.mark_heard(slug, relayer.player_id)
        return SubmissionResponse(True, "Line already relayed by another clanmate")

    # Rank drives the mirror line's rank emoji. The plugin's relay doesn't send
    # one today, so it falls back to the clan's WOM roles (cached by the hourly
    # membership sync) — resolved per group, since a player can hold different
    # ranks in two clans. Purely cosmetic: None just renders a plain line.
    # The account-type badge works the same way: the relaying plugin reads it
    # off the chat line (6.0.17+), else the sender's state sync or WOM type.
    from utils.account_types import VALID_ACCOUNT_TYPES
    from utils.clan_ranks import account_type_for_group_member, rank_for_group_member

    plugin_rank = chat_data.get("rank")
    plugin_type = str(chat_data.get("account_type") or "").strip().lower()
    if plugin_type not in VALID_ACCOUNT_TYPES:
        plugin_type = None
    staged = 0
    relay_type = plugin_type
    for group_id, channel_id in bound.items():
        rank = plugin_rank or rank_for_group_member(session, group_id, sender)
        account_type = plugin_type
        if account_type is None:
            try:
                account_type = account_type_for_group_member(session, group_id, sender)
            except Exception:
                account_type = None
        if push_mirror_line(
            group_id, channel_id, sender, message, rank=rank, account_type=account_type,
            muted=muted,
        ):
            staged += 1
        relay_type = relay_type or account_type

    if self_line and clan_chat_muted.relay_enabled(session, bound.keys()):
        clan_chat_muted.on_self_line(
            slug, digest, relayer.player_id, sender, message, account_type=relay_type
        )
    return SubmissionResponse(True, f"Clan chat line staged for {staged} group(s)")


def is_own_line(flag, sender, relayer_name) -> bool:
    """Whether a line marked ``self`` really is the authenticated relayer's.
    The flag alone is the client's word; the name match is what stops one
    member from injecting lines under another's name."""
    if str(flag or "").strip().lower() not in ("true", "1"):
        return False
    from utils.rsn import normalize_player_display_equivalence as norm

    own = norm(relayer_name or "")
    return bool(own) and norm(sender) == own
