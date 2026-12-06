"""Monthly recap delivery — who gets a card, when, and the record that they did.

The card itself is built by :mod:`services.recap` and rendered by
:mod:`services.recap_image`; this module decides *audience* and *timing*, and
writes the ledger row that makes both decisions auditable.

The audience rule, in one sentence: **every user receives exactly one
unsolicited recap — their first — and must opt in for the rest.** That needs no
per-user flag to go stale, because "have we ever sent this person one" is a
query against ``recap_deliveries``. A user who joined last month therefore hits
the same branch on their first eligible month that everyone hit on the very
first run, so "new players get a free one" is not a special case.

*Which* of a multi-account user's accounts that card covers is theirs to
choose (``recap_accounts``): the biggest month by default, one or more named
accounts, or a card each. The choice is made on the settings page or with the
**Choose accounts** button on the DM itself (:mod:`services.recap_buttons`).
The fan-out is the only part gated on the opt-in — the free first card is
always one card, whichever accounts they named.

Clans work differently on purpose. Their first post is authorised by *seeding*
``recaps_enabled`` on a chosen cohort rather than by a first-free branch here, so
a clan can switch it off in advance and never receive one at all — which matters
more for a public channel than for a DM someone can ignore.

Timing has one sharp edge worth stating plainly. A recap cannot exist before its
month closes, and a month closes at **00:00 UTC** — that is when the leaderboard
partition rolls and when ``period_closed`` starts returning true. Local midnight
on the 1st in Auckland is 11:00 UTC on the 31st, when the month is still running.
So a subject's send time is the *later* of their local hour and the UTC rollover:
everyone at or behind UTC gets their real local time, and everyone ahead of it
gets the first moment the data can honestly exist. The pleasant side effect is
that a thousand DMs spread themselves across a day instead of arriving in one
burst against the same rate limit.
"""
from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Iterable, Optional

from sqlalchemy import bindparam, text

from db.app_logger import AppLogger
from utils.i18n import group_locale, msg, tr, tr_plural, user_locale
from db.models.recap import (
    DELIVERY_CHANNEL,
    DELIVERY_DM,
    DELIVERY_FAILED,
    DELIVERY_FORBIDDEN,
    DELIVERY_NO_CARD,
    DELIVERY_SENT,
    SCOPE_GROUP,
    SCOPE_PLAYER,
    RecapDelivery,
    RecapSnapshot,
)

app_logger = AppLogger()

# Off until explicitly switched on, the same shape as ACTIVITY_DEEPLINK_ENABLED.
# Nothing in this module sends while it is false.
ENV_ENABLED = "RECAP_DELIVERY_ENABLED"
# While set, EVERY message — DMs and clan channel posts alike — goes to this one
# Discord user instead of its real recipient, prefixed with who it was for.
# Deliveries made this way are recorded with is_test=1 so they satisfy neither
# the idempotency check nor the one-free-recap entitlement.
ENV_TEST_TARGET = "RECAP_DELIVERY_TEST_DISCORD_ID"

# Each render spawns a headless chromium (~4s). Three at once keeps a full run
# to ~20 minutes without putting the box under memory pressure.
RENDER_CONCURRENCY = 3

# In test mode every message is re-addressed to one person, so a full month's run
# would put a thousand cards in that person's inbox. An unattended run (the
# systemd timer firing while the feature is being tested) therefore stops after
# this many; passing an explicit --limit overrides it, because then the size of
# the run was a decision rather than an accident.
TEST_MODE_TARGET_CAP = 5

# The hour a card goes out when nobody has chosen one, local to the subject's
# timezone. Noon rather than the month boundary: the leaderboards roll at 00:00
# UTC, but a recap arriving then reaches most of Europe and the Americas in the
# middle of the night, where it is buried by morning. A subject ahead of UTC can
# still be pulled back to the boundary — a card cannot exist before its month
# closes — but that lands in their afternoon, not their small hours.
DEFAULT_POST_HOUR = 12

# Config keys (mirrored in web_api/config_registry.py).
CFG_ENABLED = "recaps_enabled"
CFG_CHANNEL = "channel_id_to_post_recaps"
CFG_HOUR = "recap_post_hour"
CFG_TIMEZONE = "recap_timezone"
CFG_LOOTBOARD_CHANNEL = "lootboard_channel_id"
# Whether a clan's card waits for its admins (web154a, suggestion #224):
#   off      post at the scheduled time, as always
#   notify   DM the admins once the card is built, then post as scheduled
#   approve  DM the admins and hold the post until one of them approves it
CFG_REVIEW = "recap_review_mode"
REVIEW_OFF = "off"
REVIEW_NOTIFY = "notify"
REVIEW_APPROVE = "approve"
REVIEW_MODES = (REVIEW_OFF, REVIEW_NOTIFY, REVIEW_APPROVE)
# Ledger kind for one admin's review DM: "rv:{user_id}". The ledger's unique
# key is (scope, subject, period, kind, is_test), so the user id has to live in
# the kind for each admin to get their own row.
REVIEW_KIND_PREFIX = "rv:"


def review_mode(raw) -> str:
    value = str(raw or "").strip().lower()
    return value if value in REVIEW_MODES else REVIEW_OFF

# A clan's card is *generated* at local midnight on the 1st, twelve hours before
# DEFAULT_POST_HOUR posts it. Group cards are not built on first view the way
# player cards are (web_api/routes/recaps.py generates only SCOPE_PLAYER), so
# before this pass a clan's /groups/{id}/recap/{period} URL 404'd until the
# delivery run happened to reach it — which for an America/Chicago clan meant
# 17:00 UTC. Generating at the day's own boundary means the archive URL is live
# for the whole of the 1st, and the noon post links to a card that already
# exists rather than being what brings it into being.
GENERATE_HOUR = 0

# User-level keys (mirrored in web_api/routes/me.py).
USER_CFG_OPT_IN = "dm_monthly_recap"
USER_CFG_TIMEZONE = "recap_timezone"
USER_CFG_DM_ISSUE = "dm_delivery_issue"
# Which of a multi-account user's accounts the DM covers. Absent or empty keeps
# the historic behaviour (their biggest month); ACCOUNTS_ALL sends one card per
# active account; anything else is a single player id they picked on the site.
USER_CFG_ACCOUNTS = "recap_accounts"
ACCOUNTS_ALL = "all"
# The three shapes that value takes once parsed (see parse_account_preference):
# "" is MODE_BEST, "all" is MODE_ALL, and "12" or "12,34" is MODE_SOME — the
# ids of the accounts they picked.
MODE_BEST = "best"
MODE_ALL = "all"
MODE_SOME = "some"

# Component ids on the DM. Answered by services/recap_buttons.py, which keeps
# its own copies (it cannot be imported here — it pulls in the Discord client)
# and pins them equal in tests.
OPT_IN_ID = "recap_optin:on"
OPT_OUT_ID = "recap_optin:off"
# `recap_accounts:pick:{player_id}` — the card's own account rides along so
# the picker can say which account the default resolved to this month.
ACCOUNT_PICK_PREFIX = "recap_accounts:pick:"
ACCOUNT_SET_ID = "recap_accounts:set"
CHOOSE_ACCOUNTS_LABEL = msg("Choose accounts")

# Values in the account picker that are not player ids: the two automatic
# choices, offered ahead of the named accounts.
PICK_BEST = "best"
PICK_ALL = "all"
# Discord allows 25 options in a select; two are the automatic choices. Nobody
# has anywhere near this many linked accounts (the record is five), so the cap
# is about staying inside Discord's limit, not about trimming anyone's list.
MAX_PICKER_ACCOUNTS = 23

# A ceiling on the fan-out, not a preference. "All my accounts" is a reasonable
# thing to ask for with three; with thirty it is a stream of DMs against one
# rate-limit bucket, and the accounts past the tenth-biggest are ones whose card
# is nearly empty anyway. Trimmed from the bottom, so what is dropped is always
# the quietest month.
MAX_ACCOUNT_CARDS = 10


def delivery_enabled() -> bool:
    return os.getenv(ENV_ENABLED, "").strip().lower() in ("1", "true", "yes", "on")


def test_target() -> Optional[str]:
    value = (os.getenv(ENV_TEST_TARGET) or "").strip()
    return value or None


# --------------------------------------------------------------------------- #
# Timing (pure)
# --------------------------------------------------------------------------- #
def last_completed_month(now: Optional[datetime] = None) -> str:
    """The month a run on ``now`` should be sending cards for."""
    now = now or datetime.now(timezone.utc)
    year, month = now.year, now.month
    return f"{year - 1:04d}-12" if month == 1 else f"{year:04d}-{month - 1:02d}"


def month_close_utc(period: str) -> datetime:
    """The instant ``period`` finished: 00:00 UTC on the 1st of the next month.

    Nothing about a recap is true before this — the rollups are still receiving
    the month's last drops and ``services.recap.period_closed`` refuses.
    """
    year, month = int(period[:4]), int(period[5:7])
    return (
        datetime(year + 1, 1, 1, tzinfo=timezone.utc)
        if month == 12
        else datetime(year, month + 1, 1, tzinfo=timezone.utc)
    )


def _zone(tz_name: Optional[str]):
    """The named zone, or UTC. An unusable name is not worth failing a send
    over — the card arrives at the wrong hour rather than not at all — but it is
    worth saying so once."""
    if not tz_name:
        return timezone.utc
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(tz_name)
    except Exception:
        app_logger.log(
            log_type="warning",
            data=f"unknown recap timezone {tz_name!r}; falling back to UTC",
            app_name="core",
            description="recap_delivery",
        )
        return timezone.utc


def due_at_utc(period: str, tz_name: Optional[str], hour: int) -> datetime:
    """When this subject's card should go out, in UTC.

    ``hour`` is local to ``tz_name`` on the 1st of the month after ``period``.
    Clamped forward to the month close, so a zone ahead of UTC cannot be
    scheduled into a moment when the month it summarises is still running.
    """
    close = month_close_utc(period)
    zone = _zone(tz_name)
    hour = max(0, min(23, int(hour or 0)))
    local_first = datetime(close.year, close.month, close.day, hour, tzinfo=zone)
    return max(local_first.astimezone(timezone.utc), close)


def is_due(
    now: datetime, period: str, tz_name: Optional[str], hour: int, *, grace_days: int = 3
) -> bool:
    """Whether ``now`` is inside this subject's send window.

    Open-ended would mean a bot that was down on the 1st quietly posting last
    month's card on the 20th; ``grace_days`` bounds the catch-up so a late run is
    still a *recap* rather than a surprise. The ledger, not this window, is what
    prevents a second send inside it.
    """
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    due = due_at_utc(period, tz_name, hour)
    return due <= now < due + timedelta(days=grace_days)


# --------------------------------------------------------------------------- #
# Audience (pure)
# --------------------------------------------------------------------------- #
def rank_accounts(accounts: Iterable[tuple[int, int]]) -> list[int]:
    """A user's accounts, biggest month first.

    One ordering serves both questions this module asks — which single account
    to send, and in what order to send several — so the answers can never
    disagree about which of someone's accounts is "theirs". Ties break on the
    lower player id purely so a rerun chooses the same one.
    """
    ranked = sorted(accounts, key=lambda a: (-(a[1] or 0), int(a[0])))
    return [int(player_id) for player_id, _ in ranked]


def pick_best_account(accounts: Iterable[tuple[int, int]]) -> Optional[int]:
    """The account whose card a multi-account user should be sent by default.

    Their biggest month by loot, because that is the card they'd have picked.
    Overridden by the ``recap_accounts`` setting — see
    :func:`select_recap_accounts`.
    """
    ranked = rank_accounts(accounts)
    return ranked[0] if ranked else None


def user_is_entitled(
    *, opted_in: bool, had_prior: bool, never_ping: bool = False
) -> bool:
    """One unsolicited recap, then only on request.

    ``never_ping`` is a mention setting ("don't @ me on my drop posts"), and
    the settings panel derives it whenever both ping toggles are off. It is
    reason enough to skip the unsolicited card, but never to override an
    explicit ``dm_monthly_recap`` opt-in: that silently dropped everyone who
    had turned their pings off, both superadmins included.
    """
    if opted_in:
        return True
    return not had_prior and not never_ping


def parse_account_preference(value: Optional[str]) -> tuple[str, list[int]]:
    """The stored ``recap_accounts`` value as ``(mode, ids)``.

    * empty/absent — ``(MODE_BEST, [])``: their biggest month, which is what
      everyone got before the setting existed;
    * ``"all"`` — ``(MODE_ALL, [])``: one card per active account;
    * ``"12"`` or ``"12,34"`` — ``(MODE_SOME, [12, 34])``: those accounts, in
      the order written, duplicates dropped.

    Tokens that are not ids are skipped, and a value with no usable id at all
    reads as the default. A value we don't understand is a bug somewhere
    upstream, not a reason to send nothing.
    """
    raw = (value or "").strip().lower()
    if not raw:
        return MODE_BEST, []
    if raw == ACCOUNTS_ALL:
        return MODE_ALL, []
    ids: list[int] = []
    for token in raw.split(","):
        token = token.strip()
        if not token.isdigit():
            continue
        player_id = int(token)
        if player_id not in ids:
            ids.append(player_id)
    return (MODE_SOME, ids) if ids else (MODE_BEST, [])


def format_account_preference(mode: str, ids: Iterable[int] = ()) -> str:
    """The canonical stored form of a choice — the inverse of
    :func:`parse_account_preference`.

    Ids are sorted and deduplicated so the same set always stores as the same
    string, which is what lets a fresh selection be compared with the stored
    one to tell "changed" from "the same again". A single id stores as the
    bare id, exactly as the setting did before lists existed; no ids at all
    is the default, not an empty list.
    """
    if mode == MODE_ALL:
        return ACCOUNTS_ALL
    if mode == MODE_SOME:
        return ",".join(str(pid) for pid in sorted({int(pid) for pid in ids}))
    return ""


def account_picker_options(
    players: Iterable[tuple[int, str, bool]], preference: Optional[str], loc: str = "en"
) -> list[dict]:
    """Options for the "Choose accounts" select, with the current choice ticked.

    ``players`` is ``(player_id, player_name, hidden)`` for every account the
    user has linked — not only the ones active last month, because the choice
    is about the months to come. The two automatic choices come first so the
    default is a thing you can see is selected, not an absence of ticks.
    Returned as plain dicts: this half is pure so it can be tested without a
    Discord client, and :mod:`services.recap_buttons` turns them into
    components.
    """
    mode, ids = parse_account_preference(preference)
    out = [
        {
            "label": tr("Whichever account had the biggest month", loc),
            "value": PICK_BEST,
            "description": tr("The default — one card, for your busiest account", loc),
            "default": mode == MODE_BEST,
        },
        {
            "label": tr("Every account I play", loc),
            "value": PICK_ALL,
            "description": tr("One card per account that tracked something", loc),
            "default": mode == MODE_ALL,
        },
    ]
    chosen = set(ids)
    for player_id, name, hidden in list(players)[:MAX_PICKER_ACCOUNTS]:
        out.append(
            {
                "label": (name or tr("Player {id}", loc, id=player_id))[:100],
                "value": str(int(player_id)),
                "description": (
                    tr("Hidden — no recap goes out for a hidden account", loc) if hidden else None
                ),
                "default": int(player_id) in chosen,
            }
        )
    return out


def preference_from_selection(
    values: Iterable[str], owned_ids: Iterable[int]
) -> Optional[str]:
    """What a picker submission means, as the string to store.

    ``None`` is "no accounts": nothing ticked is a request to stop the DMs, not
    a choice between them, and the caller turns it into the opt-out.

    When several things are ticked: "every account" wins (it is the superset),
    then any named accounts, then the biggest-month default — someone who ticks
    one account and leaves the default ticked meant the account. Ids that are
    not the user's are ignored; the menu never offers them, so one can only
    arrive by hand-crafting the interaction, and a submission made of nothing
    else is refused rather than read as an opt-out.
    """
    chosen = {str(v).strip().lower() for v in (values or ()) if str(v).strip()}
    if not chosen:
        return None
    if PICK_ALL in chosen:
        return ACCOUNTS_ALL
    owned = {int(pid) for pid in owned_ids}
    ids = [int(v) for v in chosen if v.isdigit() and int(v) in owned]
    if ids:
        return format_account_preference(MODE_SOME, ids)
    if PICK_BEST in chosen:
        return ""
    raise ValueError("selection names no account of yours")


def _join_names(names: list[str], loc: str = "en") -> str:
    if len(names) <= 1:
        return "".join(names)
    return tr("{first} and {last}", loc, first=", ".join(names[:-1]), last=names[-1])


def preference_phrase(
    preference: Optional[str], players: Iterable[tuple[int, str, bool]], loc: str = "en"
) -> str:
    """How a message names the choice: "whichever account had the biggest
    month", "every account you play", or the accounts by name."""
    mode, ids = parse_account_preference(preference)
    if mode == MODE_ALL:
        return tr("every account you play", loc)
    if mode == MODE_SOME:
        names = {int(pid): name for pid, name, _hidden in players}
        return _join_names(
            [f"**{names.get(pid) or tr('account #{id}', loc, id=pid)}**" for pid in ids], loc
        )
    return tr("whichever account had the biggest month", loc)


def preference_summary(
    preference: Optional[str],
    players: Iterable[tuple[int, str, bool]],
    *,
    opted_in: bool,
    loc: str = "en",
) -> str:
    """The message confirming what the recap DMs will cover from now on.

    Sent as a message of its own, not only as the ephemeral reply, so the
    record of the choice sits in the DM under the card it was made from.
    """
    players = list(players)
    if not opted_in:
        return "🔕 " + tr(
            "**Monthly recap DMs are off**\n"
            "You didn't pick any accounts, so we'll stop sending these. Your recaps "
            "are still on your profile any time, and you can turn them back on with "
            "**{label}** on any recap or in your settings on DropTracker.io.",
            loc, label=tr(CHOOSE_ACCOUNTS_LABEL, loc),
        )
    mode, ids = parse_account_preference(preference)
    phrase = preference_phrase(preference, players, loc)
    if mode == MODE_ALL:
        body = tr("You'll get a recap for {phrase} — one card each, on the 1st of every month.", loc, phrase=phrase)
    elif mode == MODE_SOME:
        body = tr("You'll get a recap for {phrase} on the 1st of every month.", loc, phrase=phrase)
    else:
        body = tr("You'll get one recap on the 1st of every month, for {phrase}.", loc, phrase=phrase)
    lines = ["✅ " + tr("**Recap preferences updated**", loc), body]
    hidden = [name for pid, name, is_hidden in players if is_hidden and pid in set(ids)]
    if hidden:
        # The same warning the settings page shows: a hidden account is
        # excluded upstream, so naming one is a silent "send me nothing".
        lines.append("-# ⚠️ " + tr_plural(
            len(hidden),
            "{names} is hidden, so no recap goes out for it until you unhide it.",
            "{names} are hidden, so no recap goes out for them until you unhide them.",
            loc, names=_join_names([f'**{n}**' for n in hidden], loc),
        ))
    lines.append("-# " + tr(
        "Change this any time with **{label}** on a recap, "
        "or in your settings on DropTracker.io.",
        loc, label=tr(CHOOSE_ACCOUNTS_LABEL, loc),
    ))
    return "\n".join(lines)


def select_recap_accounts(
    preference: Optional[str],
    accounts: Iterable[tuple[int, int]],
    *,
    allow_multi: bool = True,
) -> list[int]:
    """Which of a user's accounts get a card this month, in send order.

    ``accounts`` is ``(player_id, month_loot)`` for the accounts that were
    actually active in the period — a card for an account that did nothing has
    nothing on it, so an inactive account is never a candidate here regardless
    of what was chosen.

    ``preference`` is the stored ``recap_accounts`` value
    (:func:`parse_account_preference`):

    * empty/absent — their biggest month, which is what everyone got before this
      setting existed and is still what someone who never opens the page gets;
    * ``"all"`` — one card per active account, biggest first;
    * one or more player ids — those accounts and no others, biggest first.

    A named account that was **not** active is answered with no card rather
    than by quietly falling back to their best one. The setting says which
    accounts' recaps they want; honouring it by sending a different account's
    is the one outcome they explicitly ruled out, and silence is recoverable
    from the settings page in a way a wrong card is not.

    ``allow_multi`` is false for the one unsolicited card everyone gets before
    they have opted in: "all my accounts" is a request for more mail, and a
    person who has not yet said yes to any should still receive exactly one.
    Their pick is still honoured — only the fan-out waits for the opt-in.
    """
    ids = rank_accounts(accounts)
    if not ids:
        return []

    mode, wanted = parse_account_preference(preference)
    if mode == MODE_ALL:
        chosen = ids
    elif mode == MODE_SOME:
        # Ranked order, not the order the list was written in: "biggest first"
        # is what the send order means whichever way they typed it.
        chosen = [pid for pid in ids if pid in set(wanted)]
    else:
        chosen = ids[:1]
    if not allow_multi:
        return chosen[:1]
    return chosen[:MAX_ACCOUNT_CARDS]


# --------------------------------------------------------------------------- #
# Targets
# --------------------------------------------------------------------------- #
@dataclass
class GroupTarget:
    group_id: int
    name: str
    channel_id: str
    period: str


@dataclass
class UserTarget:
    user_id: int
    discord_id: str
    player_id: int
    player_name: str
    period: str
    # False when this is their first, unsolicited card — worth knowing at send
    # time because that message carries the opt-in buttons and the others don't.
    opted_in: bool = False
    # Position within this user's set of cards for the month. Anything other
    # than 1-of-1 means they asked for every account, and the message says so —
    # three DMs in a row with no explanation reads as a bug.
    card_index: int = 1
    card_total: int = 1


@dataclass
class DeliveryOutcome:
    sent: int = 0
    skipped: int = 0
    failed: int = 0
    # Counted apart from `failed` on purpose. A closed DM or a channel the bot
    # can't post in is a fact about the recipient, is recorded as delivered,
    # and is never retried — folding it into `failed` made a healthy launch run
    # report "failed=147" and left the exit status unable to tell a bad month
    # from a normal one.
    forbidden: int = 0
    notes: list[str] = field(default_factory=list)


def already_delivered(
    session, scope: str, subject_id: int, period: str, kind: str, is_test: bool
) -> bool:
    # `failed` means a fault on our side, which the model documents as
    # re-attemptable within the period — so a failed row does not settle the
    # subject; the next sweep picks them up again.
    return (
        session.query(RecapDelivery.id)
        .filter(
            RecapDelivery.scope == scope,
            RecapDelivery.subject_id == subject_id,
            RecapDelivery.period == period,
            RecapDelivery.kind == kind,
            RecapDelivery.is_test == (1 if is_test else 0),
            RecapDelivery.status != DELIVERY_FAILED,
        )
        .first()
        is not None
    )


def user_had_prior_recap(session, user_id: int) -> bool:
    """Whether this user has ever been sent a real recap DM.

    Test deliveries are excluded: a rollout that redirected their card to
    somebody else must not be counted as the card they were owed. Likewise
    `failed` (our fault, nothing arrived) and `no_card` (nothing to send that
    month) — only a send that reached Discord, or bounced off closed DMs by
    the recipient's own setting, consumes the one free recap.
    """
    return (
        session.query(RecapDelivery.id)
        .filter(
            RecapDelivery.kind == DELIVERY_DM,
            RecapDelivery.user_id == user_id,
            RecapDelivery.is_test == 0,
            RecapDelivery.status.in_((DELIVERY_SENT, DELIVERY_FORBIDDEN)),
        )
        .first()
        is not None
    )


def record_delivery(
    session,
    *,
    scope: str,
    subject_id: int,
    period: str,
    kind: str,
    status: str,
    user_id: Optional[int] = None,
    target_id: Optional[str] = None,
    message_id: Optional[str] = None,
    error: Optional[str] = None,
    is_test: bool = False,
) -> RecapDelivery:
    # A re-attempt after a `failed` row must settle the same ledger slot, not
    # trip the (scope, subject, period, kind, is_test) unique constraint.
    row = (
        session.query(RecapDelivery)
        .filter(
            RecapDelivery.scope == scope,
            RecapDelivery.subject_id == subject_id,
            RecapDelivery.period == period,
            RecapDelivery.kind == kind,
            RecapDelivery.is_test == (1 if is_test else 0),
        )
        .first()
    )
    if row is None:
        row = RecapDelivery(
            scope=scope,
            subject_id=subject_id,
            period=period,
            kind=kind,
            is_test=1 if is_test else 0,
        )
        session.add(row)
    row.user_id = user_id
    row.target_id = str(target_id) if target_id else None
    row.status = status
    row.message_id = str(message_id) if message_id else None
    row.error = (error or None) and str(error)[:500]
    return row


def collect_group_targets(
    session, period: str, now: datetime, *, only_group: Optional[int] = None,
    is_test: bool = False, ignore_due: bool = False,
) -> list[GroupTarget]:
    """Clans whose card is due and not yet posted.

    Reads every group's four recap keys in one query rather than per group —
    ``utils.group_config.get_bulk`` exists for exactly this, and a per-group read
    over 250 clans is 1,000 round trips for data that fits in one.
    """
    from utils import group_config as gc

    rows = session.execute(
        text(
            "SELECT g.group_id, g.group_name FROM groups g "
            "WHERE g.group_id NOT IN (1, 2)"
            + (" AND g.group_id = :gid" if only_group is not None else "")
        ),
        {"gid": only_group} if only_group is not None else {},
    ).fetchall()
    if not rows:
        return []

    group_ids = [int(r[0]) for r in rows]
    names = {int(r[0]): r[1] for r in rows}
    cfg = gc.get_bulk(
        session,
        group_ids,
        [CFG_ENABLED, CFG_CHANNEL, CFG_HOUR, CFG_TIMEZONE, CFG_LOOTBOARD_CHANNEL,
         CFG_REVIEW],
    )
    approved: Optional[set] = None

    out: list[GroupTarget] = []
    for group_id in group_ids:
        # get_bulk keys on (group_id, key) and omits absent rows entirely.
        def value(key: str) -> Optional[str]:
            return cfg.get((group_id, key))

        if not gc.is_truthy(value(CFG_ENABLED)):
            continue
        # Explicit recap channel, else the lootboard channel — a clan's monthly
        # totals already live there, so most groups never set the first.
        channel = (value(CFG_CHANNEL) or value(CFG_LOOTBOARD_CHANNEL) or "").strip()
        if not channel:
            continue
        raw_hour = value(CFG_HOUR)
        try:
            # Unset (the seeded cohort has no row) means the default, not 0.
            hour = DEFAULT_POST_HOUR if raw_hour in (None, "") else int(raw_hour)
        except (TypeError, ValueError):
            hour = DEFAULT_POST_HOUR
        if not ignore_due and not is_due(now, period, value(CFG_TIMEZONE), hour):
            continue
        if already_delivered(session, SCOPE_GROUP, group_id, period, DELIVERY_CHANNEL, is_test):
            continue
        # Held for review: due or not, the post waits for an admin's approval.
        # The sweep re-checks every 15 minutes, so an approval made after the
        # post hour goes out on the next tick (within the window's grace days).
        if review_mode(value(CFG_REVIEW)) == REVIEW_APPROVE and not is_test:
            if approved is None:
                from services.recap_design import approved_group_ids

                approved = approved_group_ids(session, period)
            if group_id not in approved:
                continue
        out.append(
            GroupTarget(
                group_id=group_id,
                name=names.get(group_id) or f"Group {group_id}",
                channel_id=channel,
                period=period,
            )
        )
    return out


def collect_user_targets(
    session, period: str, now: datetime, *, only_user: Optional[int] = None,
    limit: Optional[int] = None, is_test: bool = False, ignore_due: bool = False,
) -> list[UserTarget]:
    """Users owed a recap DM for ``period``.

    Walks players active in the period rather than the whole user table: the
    rollup is the only cheap source of "did anything happen for this account",
    and roughly five in eight active players are unclaimed plugin installs with
    no Discord user to send anything to.
    """
    from services.recap import _redis_totals, period_partition
    from web_api.common import hidden_player_ids

    # Nobody can be due before the month closes, whatever their timezone says.
    # Checked first because everything below is a multi-second scan of the
    # rollup, and a sweep running every fifteen minutes shouldn't pay for it
    # just to learn there is nothing to do.
    if not ignore_due and now < month_close_utc(period):
        return []

    partition = period_partition(period)
    year, month = partition // 100, partition % 100
    lo, hi = f"{year:04d}-{month:02d}-01-00", f"{year:04d}-{month:02d}-31-23"

    # Claimed, visible accounts with activity in the period, and their owner.
    rows = session.execute(
        text(
            "SELECT DISTINCT p.player_id, p.player_name, u.user_id, u.discord_id, "
            "       COALESCE(u.never_ping, 0) AS never_ping "
            "FROM player_item_hourly_totals r "
            "JOIN players p ON p.player_id = r.player_id "
            "JOIN users u ON u.user_id = p.user_id "
            "WHERE r.date_hour BETWEEN :lo AND :hi "
            "  AND u.discord_id IS NOT NULL AND u.discord_id <> '' AND u.discord_id <> '0' "
            "  AND COALESCE(p.hidden, 0) = 0 AND COALESCE(u.hidden, 0) = 0"
            + (" AND u.user_id = :uid" if only_user is not None else "")
        ),
        {"lo": lo, "hi": hi, **({"uid": only_user} if only_user is not None else {})},
    ).fetchall()
    if not rows:
        return []

    hidden = set()
    try:
        hidden = set(hidden_player_ids())
    except Exception:
        # Fail closed on the privacy list: better to send nothing this cycle
        # than to send a card for someone who asked not to be seen.
        app_logger.log(
            log_type="error",
            data="could not read hidden player ids; skipping recap DM cycle",
            app_name="core",
            description="recap_delivery",
        )
        return []

    by_user: dict[int, dict] = {}
    for player_id, player_name, user_id, discord_id, never_ping in rows:
        player_id, user_id = int(player_id), int(user_id)
        if player_id in hidden:
            continue
        entry = by_user.setdefault(
            user_id,
            {"discord_id": str(discord_id), "players": {}, "never_ping": bool(int(never_ping or 0))},
        )
        entry["players"][player_id] = player_name

    if not by_user:
        return []

    # One Redis pass for every candidate account's month, so the best-account
    # choice costs nothing per user.
    all_players = [pid for e in by_user.values() for pid in e["players"]]
    totals = _redis_totals(all_players, partition)

    prefs = _user_prefs(session, list(by_user))

    out: list[UserTarget] = []
    for user_id, entry in by_user.items():
        opted_in, tz_name, account_pref = prefs.get(user_id, (False, None, ""))
        # Their own noon, from the timezone the site seeded on their first visit
        # — a recap landing at 3am is one nobody reads.
        if not ignore_due and not is_due(now, period, tz_name, DEFAULT_POST_HOUR):
            continue
        if not user_is_entitled(
            opted_in=opted_in,
            had_prior=user_had_prior_recap(session, user_id),
            never_ping=entry["never_ping"],
        ):
            continue
        # Their choice, from the settings page: one named account, all of them,
        # or — for the overwhelming majority who never touch it — the biggest.
        chosen = select_recap_accounts(
            account_pref,
            ((pid, int(totals.get(pid, 0))) for pid in entry["players"]),
            allow_multi=opted_in,
        )
        for position, player_id in enumerate(chosen, start=1):
            # Numbered against the whole set, not against what survives the
            # ledger: "2 of 3" has to mean the same thing on a rerun that
            # already sent the first one.
            if already_delivered(
                session, SCOPE_PLAYER, player_id, period, DELIVERY_DM, is_test
            ):
                continue
            out.append(
                UserTarget(
                    user_id=user_id,
                    discord_id=entry["discord_id"],
                    player_id=player_id,
                    player_name=entry["players"].get(player_id) or f"Player {player_id}",
                    period=period,
                    opted_in=opted_in,
                    card_index=position,
                    card_total=len(chosen),
                )
            )
            if limit and len(out) >= limit:
                return out
    return out


def _user_prefs(
    session, user_ids: list[int]
) -> dict[int, tuple[bool, Optional[str], str]]:
    """``{user_id: (opted_in, timezone, accounts)}`` — every key in one read.

    Absent rows are the common case (opt-in defaults off, a timezone only exists
    once someone has opened the site since the feature shipped, and the account
    choice only once they have changed it), so callers get the defaults rather
    than a missing key.
    """
    if not user_ids:
        return {}
    rows = session.execute(
        text(
            "SELECT user_id, config_key, config_value FROM user_configurations "
            "WHERE config_key IN (:opt, :tz, :acct) AND user_id IN :ids"
        ).bindparams(bindparam("ids", expanding=True)),
        {
            "opt": USER_CFG_OPT_IN,
            "tz": USER_CFG_TIMEZONE,
            "acct": USER_CFG_ACCOUNTS,
            "ids": user_ids,
        },
    ).fetchall()
    out: dict[int, tuple[bool, Optional[str], str]] = {}
    for user_id, key, value in rows:
        user_id = int(user_id)
        opted_in, tz_name, accounts = out.get(user_id, (False, None, ""))
        if key == USER_CFG_OPT_IN:
            opted_in = str(value).strip().lower() in ("1", "true", "yes", "on")
        elif key == USER_CFG_ACCOUNTS:
            accounts = (value or "").strip()
        else:
            tz_name = (value or "").strip() or None
        out[user_id] = (opted_in, tz_name, accounts)
    return out


# --------------------------------------------------------------------------- #
# Pre-generation (no sending)
# --------------------------------------------------------------------------- #
def _safe_rollback(session) -> None:
    """Roll back if this session can be — the recovery path must not raise its
    own exception over the one it is recovering from."""
    try:
        session.rollback()
    except Exception:
        pass


def collect_group_generation_ids(
    session, period: str, now: datetime, *,
    only_group: Optional[int] = None, ignore_due: bool = False,
) -> list[int]:
    """Clans whose card should already exist, newest-eligible first.

    Deliberately looser than :func:`collect_group_targets`, because generating
    is not delivering:

    * no channel requirement — a clan with nowhere to post still has a public
      archive URL, and that URL is the whole point of this pass;
    * no ``already_delivered`` check — the ledger records *posts*, and a clan
      posted to last month says nothing about this month's card existing;
    * no upper bound on the window. ``is_due`` bounds delivery by
      ``grace_days`` so a bot that was down on the 1st cannot surprise a clan
      with a post on the 20th. Nothing is surprised by a card that merely
      exists, and :func:`ensure_snapshot` computes each one exactly once, so
      the gate here is only "has this clan's local 1st begun".

    ``recaps_enabled`` still gates it: a clan that switched recaps off has said
    it does not want the feature, and computing 250 cards nobody asked for is
    the cost this avoids.
    """
    from utils import group_config as gc

    rows = session.execute(
        text(
            "SELECT g.group_id FROM groups g WHERE g.group_id NOT IN (1, 2)"
            + (" AND g.group_id = :gid" if only_group is not None else "")
        ),
        {"gid": only_group} if only_group is not None else {},
    ).fetchall()
    if not rows:
        return []

    group_ids = [int(r[0]) for r in rows]
    cfg = gc.get_bulk(session, group_ids, [CFG_ENABLED, CFG_TIMEZONE])

    out: list[int] = []
    for group_id in group_ids:
        if not gc.is_truthy(cfg.get((group_id, CFG_ENABLED))):
            continue
        if not ignore_due:
            # GENERATE_HOUR, never CFG_HOUR: moving the post time must not move
            # when the archive goes live, or a clan that posts at 20:00 would
            # keep its own card hidden all day.
            if due_at_utc(period, cfg.get((group_id, CFG_TIMEZONE)), GENERATE_HOUR) > now:
                continue
        out.append(group_id)
    return out


async def generate_group_cards(
    session, *, period: str, now: datetime, apply: bool = False,
    only_group: Optional[int] = None, ignore_due: bool = False, log=print,
) -> tuple[int, int]:
    """Build every eligible clan card that does not exist yet.

    Returns ``(built, eligible)``. Sends nothing and renders no image — the
    delivery pass still owns both, and reuses whatever this leaves behind.

    A dry run reports and writes nothing, matching the rest of the script.
    """
    eligible = collect_group_generation_ids(
        session, period, now, only_group=only_group, ignore_due=ignore_due
    )
    missing = [
        group_id for group_id in eligible
        if not snapshot_exists(session, SCOPE_GROUP, group_id, period)
    ]
    if not missing:
        return 0, len(eligible)

    if not apply:
        log(f"  would generate {len(missing)} clan card(s) for {period}")
        return 0, len(eligible)

    # Before the compute, never after: EHB is the one figure on the card that
    # comes from outside, ``ensure_snapshot`` returns an existing row untouched,
    # and the noon post reuses whatever is stored. Harvesting afterwards would
    # freeze an EHB-less card into the archive AND into the message.
    try:
        from services.recap_ehb import harvest_month_ehb

        await harvest_month_ehb(session, period, group_ids=missing, player_ids=[], log=log)
    except Exception as e:
        log(f"  EHB harvest unavailable for generation: {e}")

    built = 0
    for group_id in missing:
        try:
            if ensure_snapshot(session, SCOPE_GROUP, group_id, period):
                built += 1
        except Exception as e:
            # One clan's bad roster must not cost every later clan its card.
            _safe_rollback(session)
            app_logger.log(
                log_type="error",
                data=f"recap pre-generation failed for group {group_id} {period}: {e}",
                app_name="core",
                description="recap_delivery",
            )
    log(f"  generated {built}/{len(missing)} clan card(s) for {period}")
    return built, len(eligible)


# --------------------------------------------------------------------------- #
# Rendering
# --------------------------------------------------------------------------- #
def snapshot_exists(session, scope: str, subject_id: int, period: str) -> bool:
    """Whether the card is already stored — the cheap check the pre-generation
    pass makes per clan, so an existing card costs a key lookup, not a compute."""
    return (
        session.query(RecapSnapshot.id)
        .filter(
            RecapSnapshot.scope == scope,
            RecapSnapshot.subject_id == subject_id,
            RecapSnapshot.period == period,
        )
        .first()
        is not None
    )


def ensure_snapshot(session, scope: str, subject_id: int, period: str) -> Optional[str]:
    """The card's ``generated_at`` stamp, computing the card if it doesn't exist.

    Player cards are not pre-generated — there are thousands of active players a
    month and almost none of those cards would ever be opened — so the delivery
    run builds what its audience needs and nothing else. That inverts the usual
    order: selection first, generation second.

    ``None`` means there is no card to send, which is the normal answer for a
    subject below the activity floor or one who has opted out of public display.
    """
    row = (
        session.query(RecapSnapshot)
        .filter(
            RecapSnapshot.scope == scope,
            RecapSnapshot.subject_id == subject_id,
            RecapSnapshot.period == period,
        )
        .first()
    )
    if row:
        return row.generated_at.isoformat() if row.generated_at else period

    from services.recap import (
        RosterTooLarge,
        compute_group_month,
        compute_player_month,
        period_closed,
        save_snapshot,
    )

    if not period_closed(period):
        return None
    try:
        payload = (
            compute_group_month(session, subject_id, period)
            if scope == SCOPE_GROUP
            else compute_player_month(session, subject_id, period)
        )
    except RosterTooLarge as e:
        app_logger.log(
            log_type="warning",
            data=f"recap delivery skipped {scope} {subject_id}: {e}",
            app_name="core",
            description="recap_delivery",
        )
        return None
    if not payload:
        return None
    row = save_snapshot(session, scope, subject_id, period, payload)
    session.commit()
    return row.generated_at.isoformat() if row.generated_at else period


def group_lootboard_path(group_id: int, period: str) -> str:
    """Where the month's lootboard is frozen for a clan's recap.

    Deliberately not the generator's own ``lb/timeframes/`` filename: that name
    encodes exact timestamps and belongs to the on-demand board feature, which
    is free to prune or rename it. A recap message may be read for years, so its
    image gets a stable path of its own beside the card.
    """
    return (
        f"/store/droptracker/disc/static/assets/img/clans/{group_id}"
        f"/recap/lootboard-{period}.png"
    )


def group_lootboard_url(group_id: int, period: str) -> str:
    return f"{_SITE}/img/clans/{group_id}/recap/lootboard-{period}.png"


async def ensure_group_lootboard(group_id: int, period: str) -> Optional[str]:
    """The clan's lootboard for ``period``, generating it once and keeping it.

    This is the graphical board members already know from their own channel —
    the recap's "monthly leaderboard" button shows that, not a rewritten list.
    Rendered for the month's exact bounds rather than reusing the live board,
    which is continuously overwritten and by the time anyone presses the button
    would show a different month entirely.
    """
    path = group_lootboard_path(group_id, period)
    if os.path.exists(path):
        return group_lootboard_url(group_id, period)

    import calendar
    import shutil

    year, month = int(period[:4]), int(period[5:7])
    last_day = calendar.monthrange(year, month)[1]
    start = datetime(year, month, 1)
    end = datetime(year, month, last_day, 23, 59, 59)

    try:
        from lootboard.generator import generate_timeframe_board

        generated = await generate_timeframe_board(
            group_id=group_id, start_time=start, end_time=end
        )
    except Exception as e:
        app_logger.log(
            log_type="error",
            data=f"recap lootboard generation failed for group {group_id} {period}: {e}",
            app_name="core",
            description="recap_delivery",
        )
        return None
    if not generated or not os.path.exists(generated):
        return None

    try:
        from lootboard.generator import _ensure_public_dir

        _ensure_public_dir(os.path.dirname(path))
        # Copy rather than move: the generator's own file backs the on-demand
        # board feature and isn't ours to take.
        tmp = f"{path}.tmp"
        shutil.copyfile(generated, tmp)
        os.replace(tmp, path)
        os.chmod(path, 0o666)
    except OSError as e:
        app_logger.log(
            log_type="error",
            data=f"could not store recap lootboard {path}: {e}",
            app_name="core",
            description="recap_delivery",
        )
        return None
    return group_lootboard_url(group_id, period)


async def render_all(
    stamps: dict[tuple[str, int], str], period: str
) -> dict[tuple[str, int], str]:
    """Render many cards concurrently, returning their public image URLs.

    Takes stamps rather than a session on purpose: every card is computed and
    committed *before* this runs, so nothing here touches the database while
    several coroutines are in flight. Each render is a headless chromium
    process, so the semaphore is the one thing standing between a monthly run
    and the box's memory.
    """
    from services.recap_image import write_recap_image

    sem = asyncio.Semaphore(RENDER_CONCURRENCY)
    out: dict[tuple[str, int], str] = {}

    async def one(key: tuple[str, int], stamp: str):
        scope, subject_id = key
        async with sem:
            url = await write_recap_image(scope, subject_id, period, stamp)
            if url:
                out[key] = url

    await asyncio.gather(*(one(k, s) for k, s in stamps.items()))
    return out


# --------------------------------------------------------------------------- #
# Messages
# --------------------------------------------------------------------------- #
_GOLD = 0xC8A24C
_SITE = "https://www.droptracker.io"

_MONTHS = [
    msg("January"), msg("February"), msg("March"), msg("April"), msg("May"), msg("June"),
    msg("July"), msg("August"), msg("September"), msg("October"), msg("November"), msg("December"),
]


def format_period(period: str, loc: str = "en") -> str:
    if len(period) == 4:
        return period
    year, month = period[:4], int(period[5:7])
    return f"{tr(_MONTHS[month - 1], loc)} {year}"


def month_phrase(period: str, this_year: Optional[int] = None, loc: str = "en") -> str:
    """How a message refers to the period in a sentence.

    "the month of July" reads better than "the month of July 2026" for the card
    that arrives days later, but a re-send of an older month has to say which
    year or it's just wrong. So the year appears only when it isn't the current
    one.
    """
    if len(period) == 4:
        return period
    year, month = int(period[:4]), int(period[5:7])
    name = tr(_MONTHS[month - 1], loc)
    this_year = this_year if this_year is not None else datetime.now(timezone.utc).year
    return name if year == this_year else f"{name} {year}"


def _gp(value: int) -> str:
    """Short GP, matching how the card itself writes numbers."""
    value = int(value or 0)
    for unit, size in (("B", 1_000_000_000), ("M", 1_000_000), ("K", 1_000)):
        if abs(value) >= size:
            return f"{value / size:.2f}{unit}"
    return str(value)


def player_recap_url(player_id: int, period: str) -> str:
    return f"{_SITE}/players/{player_id}/recap/{period}"


def group_recap_url(group_id: int, period: str) -> str:
    return f"{_SITE}/groups/{group_id}/recap/{period}"


def _summary_line(payload: dict, loc: str = "en") -> str:
    """One line of numbers under the title.

    Kept to what the payload can always answer — the image carries the detail,
    and a line that says "0 drops" because a source wasn't captured would
    undercut the card it introduces.
    """
    totals = (payload or {}).get("totals") or {}
    rank = (payload or {}).get("rank") or {}
    bits = []
    loot = totals.get("loot") or totals.get("loot_rollup") or 0
    if loot:
        bits.append(tr("**{gp}** looted", loc, gp=_gp(loot)))
    if totals.get("drops"):
        bits.append(tr("{count} drops", loc, count=f"{int(totals['drops']):,}"))
    if totals.get("ehb"):
        bits.append(f"{float(totals['ehb']):,.1f} EHB")
    if rank.get("position") and rank.get("of"):
        bits.append(tr("ranked {position} of {total}", loc,
                       position=f"{int(rank['position']):,}", total=f"{int(rank['of']):,}"))
    return " · ".join(bits)


def account_picker_button(player_id: int, loc: str = "en") -> dict:
    """The button that opens the account picker (services/recap_buttons.py)."""
    return {
        "type": 2, "style": 2, "label": tr(CHOOSE_ACCOUNTS_LABEL, loc),
        "custom_id": f"{ACCOUNT_PICK_PREFIX}{int(player_id)}",
    }


def build_dm_message(target: UserTarget, payload: dict, image_url: Optional[str],
                     loc: str = "en") -> dict:
    """The player's own card, plus the buttons that decide whether they get
    another one — and for which accounts.

    A first, unsolicited card offers "keep sending these" and "no thanks"; a
    card someone asked for offers only the way out. Nobody should have to
    re-confirm a choice they already made. Every card carries "Choose
    accounts": the message is where the choice is prompted, so the choice is
    made there too, rather than on a settings page most people never open.
    """
    url = player_recap_url(target.player_id, target.period)
    embed = {
        "title": f"{target.player_name} — {format_period(target.period, loc)}",
        "url": url,
        "color": _GOLD,
        "footer": {"text": "DropTracker.io"},
    }
    summary = _summary_line(payload, loc)
    if summary:
        embed["description"] = summary
    if image_url:
        embed["image"] = {"url": image_url}

    # Addressed to the person, not announced at them: their name, their account,
    # the month by name. `-#` is Discord's subtext, which is where the
    # housekeeping belongs — the card is the message, the opt-in is a footnote.
    greeting = tr(
        "Hey, {mention}!\n"
        "We recapped everything you tracked for the month of "
        "**{month}** on **{player}**!",
        loc, mention=f"<@{target.discord_id}>", month=month_phrase(target.period, loc=loc),
        player=target.player_name,
    )

    if target.opted_in:
        buttons = [
            {"type": 2, "style": 2, "label": tr("Stop sending these", loc), "custom_id": OPT_OUT_ID},
        ]
        # No footnote on a card they asked for: the only thing left to say is how
        # to stop, and the button already says it. The one exception is the
        # person receiving several — three DMs in a row need to say why there
        # are three, and where the choice that caused them lives.
        content = greeting
        if target.card_total > 1:
            content += "\n-# " + tr(
                "Account {index} of {total} — you asked "
                "for recaps on more than one account. Change which with "
                "**{label}** below.",
                loc, index=target.card_index, total=target.card_total,
                label=tr(CHOOSE_ACCOUNTS_LABEL, loc),
            )
    else:
        buttons = [
            {"type": 2, "style": 1, "label": tr("Keep sending these", loc), "custom_id": OPT_IN_ID},
            {"type": 2, "style": 2, "label": tr("No thanks", loc), "custom_id": OPT_OUT_ID},
        ]
        content = f"{greeting}\n-# " + tr(
            "P.S. **If you'd like to keep receiving these each month**, press the "
            "button below — otherwise we'll only send this one, and you can view them "
            "yourself on your profile from here on out! Got more than one account? "
            "**{label}** picks which of them get a recap.",
            loc, label=tr(CHOOSE_ACCOUNTS_LABEL, loc),
        )
    buttons.append(account_picker_button(target.player_id, loc))
    buttons.append({"type": 2, "style": 5, "label": tr("View on the site", loc), "url": url})

    return {"content": content, "embeds": [embed], "components": [{"type": 1, "components": buttons}]}


def build_channel_message(target: GroupTarget, payload: dict, image_url: Optional[str],
                          loc: str = "en") -> dict:
    """The clan's card. No opt-in buttons: a channel post is not one person's to
    decide, so the switch lives in group settings where an admin can reach it."""
    url = group_recap_url(target.group_id, target.period)
    embed = {
        "title": f"{target.name} — {format_period(target.period, loc)}",
        "url": url,
        "color": _GOLD,
        # Says what the default actually is: one card, unless a clan asks for
        # more. "Manage recaps" implied they were already subscribed.
        "footer": {
            "text": "DropTracker.io · " + tr(
                "configure receiving recaps every month in your group settings", loc)
        },
    }
    summary = _summary_line(payload, loc)
    if summary:
        embed["description"] = summary
    if image_url:
        embed["image"] = {"url": image_url}
    return {
        # A heading and nothing else. The card carries the story, and a channel
        # that already sees every drop doesn't need it narrated — the one line of
        # housekeeping (where to configure this) stays in the embed footer.
        "content": "# " + tr("{group} — {month} in review", loc, group=target.name,
                             month=month_phrase(target.period, loc=loc)),
        "embeds": [embed],
        "components": [
            {"type": 1, "components": [
                # Answers "where did I come?" privately — the card only has room
                # for the top five, and a channel doesn't need everyone's answer
                # posted in it. Handled by services/recap_buttons.py.
                {
                    "type": 2, "style": 2, "label": tr("Monthly leaderboard", loc),
                    "custom_id": f"recap_lb:{target.group_id}:{target.period}",
                },
                {"type": 2, "style": 5, "label": tr("View on the site", loc), "url": url},
            ]}
        ],
    }


def with_test_banner(message: dict, description: str) -> dict:
    """Re-address a message to the test recipient, saying who it was for.

    Without the banner a rollout run is a pile of identical cards with no way to
    tell whether routing was right, which is the one thing the run is for.
    """
    out = dict(message)
    prefix = f"🧪 **Test** — this would have gone to {description}."
    out["content"] = f"{prefix}\n{message['content']}" if message.get("content") else prefix
    return out


def set_dm_delivery_issue(session, user_id: int, value: bool = True) -> None:
    """Raise the flag the website already shows as "your DMs are closed".

    A bounced recap is deliberately *not* retried and still counts as delivered
    (see the ledger model), so this banner is the only feedback loop left: the
    user fixes their Discord privacy settings and opts in again.
    """
    session.execute(
        text(
            "INSERT INTO user_configurations (user_id, config_key, config_value) "
            "VALUES (:uid, :key, :val) "
            "ON DUPLICATE KEY UPDATE config_value = :val"
        ),
        {"uid": user_id, "key": USER_CFG_DM_ISSUE, "val": "true" if value else "false"},
    )


# --------------------------------------------------------------------------- #
# Sending
# --------------------------------------------------------------------------- #
def _describe(target) -> str:
    if isinstance(target, GroupTarget):
        return f"**{target.name}** in channel `{target.channel_id}`"
    return f"<@{target.discord_id}> (**{target.player_name}**)"


# --------------------------------------------------------------------------- #
# Image check after sending
# --------------------------------------------------------------------------- #
# Discord reads an embed image's size once, when the message is posted. If its
# fetch of our URL fails or is too slow, it stores the image as 0x0 and every
# client draws nothing, for good. Only an edit to a URL Discord hasn't seen yet
# makes it look again. 8 of the 2026-10 clan posts went out like that (7 in one
# burst while the image server shared the busy core bot's event loop, and one
# where Discord never fetched the image at all).
REPROBE_SETTLE_SECONDS = 15
REPROBE_ATTEMPTS = 2


@dataclass
class SentImage:
    """A sent card whose image Discord should have read by now."""

    channel_id: str
    message_id: str
    embeds: list
    label: str


def image_was_probed(message: dict) -> bool:
    """False only when the message has an embed image Discord stored as 0x0."""
    for embed in (message or {}).get("embeds") or []:
        image = embed.get("image") or {}
        if image.get("url") and not image.get("width"):
            return False
    return True


def with_probe_param(url: str, attempt: int) -> str:
    """``url`` under a query string Discord hasn't seen. Recap image URLs carry
    no query of their own, so any existing one is a previous attempt's."""
    return f"{url.split('?', 1)[0]}?v={attempt}"


def reprobe_embeds(embeds: list, attempt: int) -> list:
    """The embeds as sent, with each image pointed at a fresh URL."""
    out = []
    for embed in embeds or []:
        embed = dict(embed)
        image = embed.get("image")
        if isinstance(image, dict) and image.get("url"):
            embed["image"] = {**image, "url": with_probe_param(image["url"], attempt)}
        out.append(embed)
    return out


async def reprobe_blank_images(
    rest,
    writer,
    sent: list[SentImage],
    *,
    log,
    settle_seconds: float = REPROBE_SETTLE_SECONDS,
    attempts: int = REPROBE_ATTEMPTS,
    sleep=asyncio.sleep,
) -> tuple[int, int]:
    """Re-edit any sent card whose image Discord stored as 0x0.

    Returns ``(repaired, still_blank)``. Edits send only ``embeds``, so the
    buttons and heading stay as they are. Best effort: a message we can't read
    back (deleted, or access lost since the send) is left alone, and the
    ledger is never touched, because the card was delivered either way.
    """

    async def blank_of(items: list[SentImage]) -> list[SentImage]:
        out = []
        for item in items:
            try:
                message = await writer.write(
                    f"channel:{item.channel_id}",
                    lambda i=item: rest.get_message(i.channel_id, i.message_id),
                )
            except Exception as e:
                log(f"  image check skipped for {item.label}: {e}")
                continue
            if not image_was_probed(message):
                out.append(item)
        return out

    if not sent:
        return 0, 0
    await sleep(settle_seconds)
    blank = await blank_of(sent)
    found = len(blank)
    for attempt in range(1, attempts + 1):
        if not blank:
            break
        for item in blank:
            log(f"  image blank, re-editing {item.label} (attempt {attempt})")
            embeds = reprobe_embeds(item.embeds, attempt)
            try:
                await writer.write(
                    f"channel:{item.channel_id}",
                    lambda i=item, e=embeds: rest.edit_message(
                        i.channel_id, i.message_id, {"embeds": e}
                    ),
                )
            except Exception as e:
                log(f"  image re-edit failed for {item.label}: {e}")
        await sleep(settle_seconds)
        blank = await blank_of(blank)
    for item in blank:
        log(f"  image still blank: {item.label} (message {item.message_id})")
    return found - len(blank), len(blank)


async def deliver_one(
    session,
    target,
    *,
    rest,
    writer,
    payload: dict,
    image_url: Optional[str],
    test_discord_id: Optional[str],
    apply: bool,
    sent_images: Optional[list] = None,
) -> str:
    """Send one card and record what happened. Returns a status string.

    Every exit path writes a ledger row except the dry run, because a send we
    can't account for is worse than one we didn't make: the next cycle would
    either repeat it or skip someone who never got theirs.

    Pass ``sent_images`` to collect each sent card that has an image, for
    ``reprobe_blank_images`` to check once the run's sends are done.
    """
    is_group = isinstance(target, GroupTarget)
    scope = SCOPE_GROUP if is_group else SCOPE_PLAYER
    subject_id = target.group_id if is_group else target.player_id
    kind = DELIVERY_CHANNEL if is_group else DELIVERY_DM
    user_id = None if is_group else target.user_id

    # A clan post is read by the whole server (group language); a DM by one
    # person (their own language).
    try:
        loc = (group_locale(session, target.group_id) if is_group
               else user_locale(session, user_id=target.user_id))
    except Exception:
        loc = "en"
    message = (
        build_channel_message(target, payload, image_url, loc)
        if is_group
        else build_dm_message(target, payload, image_url, loc)
    )
    if test_discord_id:
        message = with_test_banner(message, _describe(target))

    if not apply:
        return "planned"

    # In test mode everything becomes a DM to one person, including what would
    # have been a clan channel post — the routing is what's under test, not the
    # destination.
    if test_discord_id:
        bucket = f"dm:{test_discord_id}"

        async def send():
            return await rest.send_dm(test_discord_id, message)
    elif is_group:
        bucket = f"channel:{target.channel_id}"

        async def send():
            return await rest.post_message(target.channel_id, message)
    else:
        bucket = f"dm:{target.discord_id}"

        async def send():
            return await rest.send_dm(target.discord_id, message)

    from interactions.client.errors import Forbidden, NotFound

    try:
        message_id = await writer.write(bucket, send, expect_result=True)
    except (Forbidden, NotFound) as e:
        # Closed DMs (or a deleted channel). Recorded as delivered on purpose:
        # retrying every month would produce the same bounce forever for people
        # who never interact. The website's existing banner is the feedback loop.
        record_delivery(
            session, scope=scope, subject_id=subject_id, period=target.period,
            kind=kind, status=DELIVERY_FORBIDDEN, user_id=user_id,
            target_id=test_discord_id or (target.channel_id if is_group else target.discord_id),
            error=str(e), is_test=bool(test_discord_id),
        )
        if user_id and not test_discord_id:
            set_dm_delivery_issue(session, user_id, True)
        session.commit()
        return "forbidden"
    except Exception as e:
        record_delivery(
            session, scope=scope, subject_id=subject_id, period=target.period,
            kind=kind, status=DELIVERY_FAILED, user_id=user_id,
            target_id=test_discord_id or (target.channel_id if is_group else target.discord_id),
            error=str(e), is_test=bool(test_discord_id),
        )
        session.commit()
        return "failed"

    record_delivery(
        session, scope=scope, subject_id=subject_id, period=target.period,
        kind=kind, status=DELIVERY_SENT, user_id=user_id,
        target_id=test_discord_id or (target.channel_id if is_group else target.discord_id),
        message_id=message_id, is_test=bool(test_discord_id),
    )
    # A successful DM clears the "your DMs are closed" banner, the same way the
    # submission-DM path does.
    if user_id and not test_discord_id:
        set_dm_delivery_issue(session, user_id, False)
    session.commit()
    if sent_images is not None and image_url and message_id:
        try:
            if is_group and not test_discord_id:
                channel_id = target.channel_id
            else:
                # Cached by the send above, so this makes no request.
                channel_id = await rest.open_dm(test_discord_id or target.discord_id)
            sent_images.append(SentImage(
                channel_id=str(channel_id), message_id=str(message_id),
                embeds=message.get("embeds") or [], label=_describe(target),
            ))
        except Exception:
            pass  # the card was delivered; it just won't be re-checked
    return "sent"


async def run_delivery(
    session,
    *,
    period: str,
    now: Optional[datetime] = None,
    apply: bool = False,
    only_group: Optional[int] = None,
    only_user: Optional[int] = None,
    limit: Optional[int] = None,
    ignore_due: bool = False,
    include_groups: bool = True,
    include_users: bool = True,
    log=print,
) -> DeliveryOutcome:
    """One delivery pass: select, render, send, record.

    Refuses to send unless ``RECAP_DELIVERY_ENABLED`` is set — a dry run still
    works without it, so the selection can be inspected safely at any time.
    """
    now = now or datetime.now(timezone.utc)
    test_id = test_target()
    outcome = DeliveryOutcome()

    if apply and not delivery_enabled():
        outcome.notes.append(f"{ENV_ENABLED} is not set — refusing to send.")
        return outcome

    # Generation first, and outside the "is anything due to send" question:
    # local midnight is twelve hours before the default post hour, so on most
    # ticks of the 1st this pass is the only work there is. Running it after the
    # `not targets` early return would mean a clan's URL went live at the same
    # moment as its post, which is the problem this exists to fix.
    if include_groups:
        try:
            await generate_group_cards(
                session, period=period, now=now, apply=apply,
                only_group=only_group, ignore_due=ignore_due, log=log,
            )
        except Exception as e:
            # Delivery is the job that must not be lost; a failed pre-generation
            # only costs the archive its head start, since ensure_snapshot below
            # still builds each card on the way out.
            _safe_rollback(session)
            log(f"  clan card pre-generation failed: {e}")

    if include_groups:
        try:
            await send_review_notices(
                session, period=period, apply=apply, only_group=only_group,
                test_discord_id=test_id, log=log,
            )
        except Exception as e:
            _safe_rollback(session)
            log(f"  review notices failed: {e}")

    targets: list = []
    if include_groups:
        targets += collect_group_targets(
            session, period, now, only_group=only_group,
            is_test=bool(test_id), ignore_due=ignore_due,
        )
    if include_users:
        targets += collect_user_targets(
            session, period, now, only_user=only_user, limit=limit,
            is_test=bool(test_id), ignore_due=ignore_due,
        )
    if not targets:
        outcome.notes.append("nothing due")
        return outcome

    if test_id and limit is None and len(targets) > TEST_MODE_TARGET_CAP:
        dropped = len(targets) - TEST_MODE_TARGET_CAP
        targets = targets[:TEST_MODE_TARGET_CAP]
        outcome.notes.append(
            f"test mode: capped at {TEST_MODE_TARGET_CAP} targets ({dropped} not sent) — "
            "pass --limit to override"
        )

    log(f"  {len(targets)} target(s) due for {period}")

    # EHB lives at Wise Old Man, and the card computation is synchronous and
    # must never call out — so the month's figures are fetched here, for this
    # audience, before a single card is built. Only the first tick of the
    # delivery window pays: a closed month is harvested once and kept.
    try:
        from services.recap_ehb import harvest_month_ehb

        await harvest_month_ehb(
            session,
            period,
            group_ids=[t.group_id for t in targets if isinstance(t, GroupTarget)],
            player_ids=[t.player_id for t in targets if isinstance(t, UserTarget)],
            log=log,
        )
    except Exception as e:
        # A harvest that cannot run costs the cards one stat, not the run.
        log(f"  EHB harvest unavailable: {e}")

    # Build every card first, then render them, then send: a subject whose card
    # can't be produced loses their message rather than derailing the run, and
    # the compute pass finishes its database work before any concurrency starts.
    stamps: dict[tuple[str, int], str] = {}
    for target in targets:
        is_group = isinstance(target, GroupTarget)
        key = (
            SCOPE_GROUP if is_group else SCOPE_PLAYER,
            target.group_id if is_group else target.player_id,
        )
        stamp = ensure_snapshot(session, key[0], key[1], period)
        if stamp and is_group:
            # The PNG is cached on this stamp; folding the clan's design into
            # it is what makes an edit made in the designer re-render the card.
            stamp = f"{stamp}|{_design_stamp(session, key[1], period)}"
        if stamp:
            stamps[key] = stamp
    log(f"  {len(stamps)}/{len(targets)} card(s) available")

    images = await render_all(stamps, period)
    log(f"  {len(images)}/{len(stamps)} card image(s) rendered")

    # Freeze each clan's monthly lootboard now, so the button on the post is
    # instant rather than making whoever presses it wait on a render.
    boards = 0
    for target in targets:
        if isinstance(target, GroupTarget):
            if await ensure_group_lootboard(target.group_id, period):
                boards += 1
    if boards:
        log(f"  {boards} monthly lootboard(s) ready")

    from services.recap import load_snapshot
    from utils.discord_rest import DiscordRest
    from utils.discord_write import DiscordWriter

    token = os.getenv("BOT_TOKEN", "")
    writer = DiscordWriter(
        label="recaps",
        # Comfortably inside Discord's global ceiling, and slow enough that a
        # thousand DMs never look like a raid to anti-spam.
        global_max_calls=4, global_period=1.0,
        bucket_max_calls=1, bucket_period=1.0,
    )

    sent_images: list[SentImage] = []

    async def _run(rest):
        for target in targets:
            is_group = isinstance(target, GroupTarget)
            scope = SCOPE_GROUP if is_group else SCOPE_PLAYER
            subject_id = target.group_id if is_group else target.player_id
            payload = load_snapshot(session, scope, subject_id, period) or {}
            image_url = images.get((scope, subject_id))
            if not payload:
                # Settle the ledger slot so the sweep stops re-planning a
                # subject that will not have a card this period.
                if apply:
                    record_delivery(
                        session, scope=scope, subject_id=subject_id,
                        period=target.period,
                        kind=DELIVERY_CHANNEL if is_group else DELIVERY_DM,
                        status=DELIVERY_NO_CARD,
                        user_id=None if is_group else target.user_id,
                        is_test=bool(test_id),
                    )
                    session.commit()
                outcome.skipped += 1
                log(f"  skip {_describe(target)}: no snapshot")
                continue
            status = await deliver_one(
                session, target, rest=rest, writer=writer, payload=payload,
                image_url=image_url, test_discord_id=test_id, apply=apply,
                sent_images=sent_images,
            )
            if status == "sent":
                outcome.sent += 1
            elif status == "planned":
                outcome.skipped += 1
            elif status == "forbidden":
                outcome.forbidden += 1
            else:
                outcome.failed += 1
            log(f"  {status:9} {_describe(target)}")

        if apply and sent_images:
            repaired, blank = await reprobe_blank_images(
                rest, writer, sent_images, log=log
            )
            if repaired or blank:
                outcome.notes.append(
                    f"blank card images: {repaired} re-edited, {blank} still blank"
                )

    if apply:
        async with DiscordRest(token) as rest:
            await _run(rest)
    else:
        await _run(None)

    if test_id:
        outcome.notes.append(f"test mode: everything addressed to {test_id}")
    return outcome


# --------------------------------------------------------------------------- #
# Review before posting (web154a, suggestion #224)
# --------------------------------------------------------------------------- #
def _design_stamp(session, group_id: int, period: str) -> str:
    try:
        from services.recap_design import design_stamp

        return design_stamp(session, group_id, period)
    except Exception:
        _safe_rollback(session)
        return "builtin:"


def group_design_url(group_id: int, period: str) -> str:
    """The recap designer (web: (admin)/groups/[id]/recaps), on this month."""
    return f"{_SITE}/groups/{int(group_id)}/recaps?period={period}"


def collect_review_targets(
    session, period: str, *, only_group: Optional[int] = None,
) -> list[tuple[int, str, str, list[tuple[int, str]]]]:
    """``[(group_id, group_name, mode, [(user_id, discord_id)])]`` still owed a
    review DM for ``period``.

    A clan qualifies when its review mode is on, its card exists and has not
    been posted yet. Recipients are the clan's explicit owner/admins
    (``group_admins``): the people who can act on the link. Each admin is
    messaged once per month.
    """
    from utils import group_config as gc

    rows = session.execute(
        text(
            "SELECT g.group_id, g.group_name FROM groups g WHERE g.group_id NOT IN (1, 2)"
            + (" AND g.group_id = :gid" if only_group is not None else "")
        ),
        {"gid": only_group} if only_group is not None else {},
    ).fetchall()
    if not rows:
        return []
    names = {int(r[0]): r[1] for r in rows}
    cfg = gc.get_bulk(session, list(names), [CFG_ENABLED, CFG_REVIEW])
    wanted = [
        gid for gid in names
        if gc.is_truthy(cfg.get((gid, CFG_ENABLED)))
        and review_mode(cfg.get((gid, CFG_REVIEW))) != REVIEW_OFF
    ]
    out = []
    for gid in wanted:
        if not snapshot_exists(session, SCOPE_GROUP, gid, period):
            continue
        if already_delivered(session, SCOPE_GROUP, gid, period, DELIVERY_CHANNEL, False):
            continue
        admins = session.execute(
            text(
                "SELECT u.user_id, u.discord_id FROM group_admins a "
                "JOIN users u ON u.user_id = a.user_id "
                "WHERE a.group_id = :gid AND a.role IN ('owner', 'admin') "
                "  AND u.discord_id IS NOT NULL AND u.discord_id != ''"
            ),
            {"gid": gid},
        ).fetchall()
        owed = [
            (int(uid), str(did)) for uid, did in admins
            if not already_delivered(
                session, SCOPE_GROUP, gid, period, f"{REVIEW_KIND_PREFIX}{int(uid)}", False
            )
        ]
        if owed:
            out.append((gid, names[gid] or f"Group {gid}",
                        review_mode(cfg.get((gid, CFG_REVIEW))), owed))
    return out


def build_review_message(group_id: int, group_name: str, period: str, mode: str,
                         payload: dict, post_at: Optional[datetime], loc: str = "en") -> dict:
    """The DM an admin gets when their clan's card is ready (in that admin's language)."""
    when = (
        f"<t:{int(post_at.timestamp())}:F>" if post_at is not None
        else tr("the scheduled time", loc)
    )
    if mode == REVIEW_APPROVE:
        status = tr(
            "It will **not** be posted until an admin approves it. "
            "Once approved it goes out at {when}, or within 15 minutes if that has passed.",
            loc, when=when,
        )
    else:
        status = tr("It will be posted at {when}. You can still change it until then.", loc, when=when)
    lines = [
        tr("The **{month}** recap for **{group}** is ready.", loc,
           month=month_phrase(period, loc=loc), group=group_name),
        _summary_line(payload, loc),
        "",
        tr("Choose what it shows, reorder it, add a message from the clan, "
           "or hide members from the rankings.", loc),
        "",
        status,
    ]
    return {
        "embeds": [{
            "title": tr("{group}: your recap is ready to review", loc, group=group_name),
            "url": group_design_url(group_id, period),
            "description": "\n".join(line for line in lines if line is not None),
            "color": _GOLD,
        }],
        "components": [{
            "type": 1,
            "components": [
                {"type": 2, "style": 5, "label": tr("Review and customize", loc),
                 "url": group_design_url(group_id, period)},
                {"type": 2, "style": 5, "label": tr("View the card", loc),
                 "url": group_recap_url(group_id, period)},
            ],
        }],
    }


async def send_review_notices(
    session, *, period: str, apply: bool, only_group: Optional[int] = None,
    test_discord_id: Optional[str] = None, log=print,
) -> int:
    """DM each clan admin whose clan reviews its recap. Returns DMs sent.

    Best-effort and once per admin per month: a closed DM is recorded as
    ``forbidden`` and not retried, the same rule as recap DMs.
    """
    targets = collect_review_targets(session, period, only_group=only_group)
    if not targets:
        return 0
    if not apply:
        count = sum(len(t[3]) for t in targets)
        log(f"  would send {count} review DM(s) for {len(targets)} clan(s)")
        return 0

    from interactions.client.errors import Forbidden, NotFound

    from services.recap import load_snapshot
    from utils import group_config as gc
    from utils.discord_rest import DiscordRest
    from utils.discord_write import DiscordWriter

    writer = DiscordWriter(
        label="recap-review", global_max_calls=4, global_period=1.0,
        bucket_max_calls=1, bucket_period=1.0,
    )
    sent = 0
    async with DiscordRest(os.getenv("BOT_TOKEN", "")) as rest:
        for gid, name, mode, admins in targets:
            payload = load_snapshot(session, SCOPE_GROUP, gid, period) or {}
            cfg = gc.get_bulk(session, [gid], [CFG_HOUR, CFG_TIMEZONE])
            raw_hour = cfg.get((gid, CFG_HOUR))
            try:
                hour = DEFAULT_POST_HOUR if raw_hour in (None, "") else int(raw_hour)
            except (TypeError, ValueError):
                hour = DEFAULT_POST_HOUR
            try:
                post_at = due_at_utc(period, cfg.get((gid, CFG_TIMEZONE)), hour)
            except Exception:
                post_at = None
            by_locale: dict = {}
            for user_id, discord_id in admins:
                # A DM to one admin: in that admin's language.
                try:
                    admin_loc = user_locale(session, user_id=user_id)
                except Exception:
                    admin_loc = "en"
                if admin_loc not in by_locale:
                    by_locale[admin_loc] = build_review_message(
                        gid, name, period, mode, payload, post_at, admin_loc)
                message = by_locale[admin_loc]
                to = test_discord_id or discord_id
                msg = with_test_banner(message, f"review for {name} -> user {user_id}") \
                    if test_discord_id else message
                kind = f"{REVIEW_KIND_PREFIX}{user_id}"
                try:
                    message_id = await writer.write(
                        f"dm:{to}", lambda t=to, m=msg: rest.send_dm(t, m), expect_result=True
                    )
                    status, error = DELIVERY_SENT, None
                    sent += 1
                except (Forbidden, NotFound) as e:
                    message_id, status, error = None, DELIVERY_FORBIDDEN, str(e)
                except Exception as e:
                    message_id, status, error = None, DELIVERY_FAILED, str(e)
                record_delivery(
                    session, scope=SCOPE_GROUP, subject_id=gid, period=period,
                    kind=kind, status=status, user_id=user_id, target_id=to,
                    message_id=message_id, error=error, is_test=bool(test_discord_id),
                )
                session.commit()
                log(f"  review {status:9} {name} -> user {user_id}")
    return sent


async def refresh_posted_card(group_id: int, period: str) -> dict:
    """Re-render a clan's card with its current design and edit the posted
    Discord message to show it. ``{"status": ..., ...}``; never raises.

    Discord only re-reads an embed image when its URL changes, so the new image
    goes out under a fresh ``?v=`` (the reprobe trick). Only the embeds are
    edited, so the buttons on the post stay as they are.
    """
    from db import Session
    from services.recap_image import write_recap_image

    session = Session()
    try:
        row = (
            session.query(RecapDelivery)
            .filter(
                RecapDelivery.scope == SCOPE_GROUP,
                RecapDelivery.subject_id == int(group_id),
                RecapDelivery.period == period,
                RecapDelivery.kind == DELIVERY_CHANNEL,
                RecapDelivery.is_test == 0,
                RecapDelivery.status == DELIVERY_SENT,
            )
            .first()
        )
        if row is None or not row.message_id or not row.target_id:
            return {"status": "not_posted"}
        channel_id, message_id = str(row.target_id), str(row.message_id)
        stamp = ensure_snapshot(session, SCOPE_GROUP, int(group_id), period)
        if not stamp:
            return {"status": "no_card"}
        stamp = f"{stamp}|{_design_stamp(session, int(group_id), period)}"
    finally:
        try:
            session.rollback()
            session.close()
        except Exception:
            pass

    image_url = await write_recap_image(SCOPE_GROUP, int(group_id), period, stamp)
    if not image_url:
        return {"status": "render_failed"}

    from utils.discord_rest import DiscordRest

    try:
        async with DiscordRest(os.getenv("BOT_TOKEN", "")) as rest:
            message = await rest.get_message(channel_id, message_id)
            embeds = []
            for embed in (message or {}).get("embeds") or []:
                embed = {k: v for k, v in dict(embed).items()
                         if k in ("title", "url", "description", "color", "footer",
                                  "image", "fields", "author", "timestamp")}
                if isinstance(embed.get("image"), dict):
                    embed["image"] = {"url": f"{image_url}?v={int(datetime.now().timestamp())}"}
                embeds.append(embed)
            if not embeds:
                return {"status": "message_missing"}
            await rest.edit_message(channel_id, message_id, {"embeds": embeds})
    except Exception as e:
        return {"status": "edit_failed", "error": str(e)[:200]}
    return {"status": "updated", "channel_id": channel_id, "message_id": message_id}
