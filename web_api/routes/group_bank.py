"""Clan bank (web131a): a group-level GP ledger.

  GET    /api/v1/groups/{id}/bank                      -> headline + donors (public)
  GET    /api/v1/groups/{id}/bank/entries              -> full ledger page (admin)
         ?status=pending|confirmed|rejected|void|all&before_id=&limit=
  POST   /api/v1/groups/{id}/bank/entries  { kind, amount, asset?, player_id?|rsn?,
                                             holder_player_id?|holder_rsn?,
                                             note?, proof_key?, event_id?,
                                             status?, created_at? } -> { id }
  PATCH  /api/v1/groups/{id}/bank/entries/{eid} { amount?, status?, note?,
                                                  review_note?, proof_key?,
                                                  player_id?, rsn?,
                                                  holder_player_id?, holder_rsn?,
                                                  created_at? } -> { ok }
  DELETE /api/v1/groups/{id}/bank/entries/{eid}       -> { ok, voided }
  POST   /api/v1/groups/{id}/bank/transfer { event_id | event_name, amount,
                                          holder_player_id?|holder_rsn?,
                                          note?, created_at? } -> { id }

Amounts are entered as positive GP; the kind decides the sign stored (see
``services/group_bank.signed_amount``). Adjustments carry their own sign.
The balance is the sum of confirmed rows.

With ``bank_coffer_withdrawals_neutral`` on, synced coffer withdrawals are
GP moving out of the (50M-capped) coffer into an admin's keeping: they stay
in the ledger but leave the balance and the outflow totals, and the headline
reports them as ``held_outside_coffer_total`` instead. Applied at read time,
so flipping the setting re-reads every past row.

**Holders** (web159a): GP outside the coffer sits with the clan's staff. A
row's holder says whose keeping it moved: a withdrawal into it, a deposit
returned from it (both stay out of the balance), a payout or event funding
paid from it, or a ``holder_transfer`` passing it to someone else. A synced
coffer withdrawal with no holder set, while withdrawals are neutral, is held
by whoever withdrew it. Staff see who holds what (``holders`` on the
headline); ``held_outside_coffer_total`` is its sum. The rules are
``services/group_bank.roll_up`` and ``is_held_move``.

**Bonds** (suggestion #253, web164a): ``asset: "bond"`` books a row in Old
School bonds instead of GP. ``amount`` is then a count of bonds, signed like
GP, and the bond balance is its own number (``bonds`` on the headline); it is
never converted into GP. Every GP sum here filters ``asset == "gp"`` (see
``_gp``). Bonds are only donated, withdrawn, paid out or adjusted: no holders,
no holder transfers, no event funding. A row's asset never changes.

``created_at`` (unix seconds) backdates an entry to when the GP actually
moved, so a clan can enter its history; the ledger is ordered by it.

A **transfer** moves GP from the bank into one of the group's own event prize
pots: it writes a confirmed ``event_transfer`` row here and a paid donation in
``web_event_buyins`` in the same commit, and the two are voided together.
An event the clan runs outside DropTracker (a weekly event with its own prize
pool) is named instead: ``event_name`` books the ``event_transfer`` with that
label and no prize-pot row, so it can be backdated, edited and removed like
any other entry. The ledger lists the names used before, with their totals.

Writes need group admin, resolved the site's way (``assert_group_admin`` with
the MANAGE_GUILD-derived role source). Every write locks its row, writes an
``audit_log`` row with before/after snapshots, and commits once. The tool only
records GP; the clan trades the GP itself in game.
"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime

from quart import Blueprint, jsonify, request
from sqlalchemy import and_, func, or_

from db import AuditLog, Event, EventBuyin, Group, GroupBankEntry, Player, User
from services.group_bank import (
    NAMED_KINDS,
    RECORDABLE_KINDS,
    BankRuleError,
    bond_totals,
    check_asset,
    check_asset_kind,
    check_holder,
    check_transition,
    clean_text,
    entry_date,
    merge_donors,
    roll_up,
    signed_amount,
    totals_from_kind_sums,
    transfer_target,
)
from web_api.common import (
    abort_problem,
    db_session,
    money,
    private_no_store,
    with_cache_headers,
)
from web_api.deps import (
    assert_group_permission,
    current_user_id,
    has_group_permission,
    json_body,
    manageable_guild_ids,
    optional_user_id,
)
from web_api.routes.event_prizes import _UNSET, _clean_proof

group_bank_bp = Blueprint("v1_group_bank", __name__)

# The prize-pot row a transfer writes shows this as its donor.
TRANSFER_DONOR_LABEL = "Clan bank"

_RECENT_LIMIT = 10
# Outside-event names offered back to the Fund an event form.
_OUTSIDE_EVENTS_LIMIT = 25
_LEDGER_DEFAULT_LIMIT = 50
_LEDGER_MAX_LIMIT = 200
_LEDGER_STATUSES = ("pending", "confirmed", "rejected", "void", "all")


def _rule(fn, *args, **kwargs):
    """Run a services.group_bank rule, turning its error into a problem."""
    try:
        return fn(*args, **kwargs)
    except BankRuleError as e:
        abort_problem(e.status, e.title, e.detail)


def _ts(dt):
    return int(dt.timestamp()) if dt else None


def _is_id(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _snapshot(e: GroupBankEntry) -> str:
    return json.dumps({
        "kind": e.kind,
        "asset": _asset(e),
        "amount": int(e.amount or 0),
        "status": e.status,
        "source": e.source,
        "player_id": e.player_id,
        "rsn": e.rsn,
        "note": e.note,
        "review_note": e.review_note,
        "proof_url": e.proof_url,
        "event_id": e.event_id,
        "event_buyin_id": e.event_buyin_id,
        "event_label": e.event_label,
        "holder_player_id": e.holder_player_id,
        "holder_rsn": e.holder_rsn,
        "created_at": _ts(e.created_at),
    })


def _audit(s, user_id, group_id, action, entry_id, before, after, event_id=None):
    s.add(AuditLog(
        actor_user_id=user_id,
        group_id=group_id,
        event_id=event_id,
        action=action,
        target=f"group_bank_entries.{entry_id}",
        before=before,
        after=after,
    ))


def _load_group_or_404(s, group_id: int) -> Group:
    group = s.query(Group).filter(Group.group_id == group_id).first()
    if not group:
        abort_problem(404, "Group not found", f"No group {group_id}.")
    return group


def _load_entry_for_update(s, group_id: int, entry_id: int) -> GroupBankEntry:
    row = (
        s.query(GroupBankEntry)
        .filter(GroupBankEntry.id == entry_id, GroupBankEntry.group_id == group_id)
        .with_for_update()
        .first()
    )
    if not row:
        abort_problem(404, "Entry not found", f"No bank entry {entry_id} in this group.")
    return row


def _bank_visibility(s, group_id: int) -> tuple:
    """``(show_on_profile, show_donors)`` from the group's config."""
    from utils import group_config as gc

    def _flag(key: str) -> bool:
        raw = gc.get(s, group_id, key, default=None)
        if raw is None or str(raw).strip() == "":
            return True
        return gc.is_truthy(raw)

    return _flag("bank_show_on_profile"), _flag("bank_show_donors")


def _coffer_withdrawals_neutral(s, group_id: int) -> bool:
    from utils import group_config as gc

    return gc.is_truthy(gc.get(s, group_id, "bank_coffer_withdrawals_neutral", default=None))


def _asset(e) -> str:
    """A row's asset; rows read before web164a carry none and are GP."""
    return getattr(e, "asset", None) or "gp"


def _gp():
    """Filter clause keeping GP rows only. Every GP total, donor ranking,
    holder roll-up and balance must apply it, or a bond row counts as GP."""
    return GroupBankEntry.asset == "gp"


def _has_holder_fields(body: dict) -> bool:
    return body.get("holder_player_id") is not None or bool(
        str(body.get("holder_rsn") or "").strip()
    )


def _on_balance(neutral: bool):
    """Filter clause keeping rows that change the balance: no held moves (GP
    into or out of a holder's keeping, or between holders; see the module
    doc). SQL twin of ``services/group_bank.is_held_move``."""
    has_holder = or_(
        GroupBankEntry.holder_player_id.isnot(None), GroupBankEntry.holder_rsn.isnot(None)
    )
    held = or_(
        GroupBankEntry.kind == "holder_transfer",
        and_(GroupBankEntry.kind.in_(("withdrawal", "donation")), has_holder),
    )
    if neutral:
        held = or_(held, and_(GroupBankEntry.kind == "withdrawal", GroupBankEntry.source == "coffer"))
    return ~held


def _counterparty(s, body: dict, kind: str, required: bool) -> tuple:
    """``(player_id, rsn, user_id)`` for the other side of the movement."""
    player_id = body.get("player_id")
    if player_id is not None:
        if not _is_id(player_id):
            abort_problem(422, "Invalid player_id", "'player_id' must be an integer or null.")
        player = s.query(Player).filter(Player.player_id == player_id).first()
        if not player:
            abort_problem(404, "Player not found", f"No player {player_id}.")
        return player_id, player.player_name, getattr(player, "user_id", None)
    rsn = _rule(clean_text, body.get("rsn"), "rsn", 24)
    if required and not rsn:
        who = {"donation": "who donated", "holder_transfer": "who received it"}.get(kind, "who was paid")
        abort_problem(422, "Name required", f"Provide a 'player_id' or an 'rsn' for {who}.")
    if rsn:
        # A typed name that is a tracked account becomes that account, so
        # donor totals follow the player through a name change.
        player = _match_player(s, rsn)
        if player is not None:
            return player.player_id, player.player_name, getattr(player, "user_id", None)
    return None, rsn, None


def _holder(s, body: dict) -> tuple:
    """``(holder_player_id, holder_rsn)`` from a body, resolved like the
    other side: a typed name that is a tracked account becomes it. Both
    None clears the holder."""
    player_id = body.get("holder_player_id")
    if player_id is not None:
        if not _is_id(player_id):
            abort_problem(422, "Invalid holder_player_id", "'holder_player_id' must be an integer or null.")
        player = s.query(Player).filter(Player.player_id == player_id).first()
        if not player:
            abort_problem(404, "Player not found", f"No player {player_id}.")
        return player_id, player.player_name
    rsn = _rule(clean_text, body.get("holder_rsn"), "holder_rsn", 24)
    if rsn:
        player = _match_player(s, rsn)
        if player is not None:
            return player.player_id, player.player_name
    return None, rsn


def _match_player(s, rsn: str):
    """The tracked account an RSN names, under OSRS name equivalence."""
    from utils.rsn import find_player_by_rsn

    return find_player_by_rsn(s, Player, rsn)


def _entry_row(e: GroupBankEntry, names: dict, events: dict, users: dict, can_manage: bool) -> dict:
    return {
        "id": e.id,
        "kind": e.kind,
        # "bond" rows count bonds, not GP (suggestion #253).
        "asset": _asset(e),
        "amount": money(int(e.amount or 0)),
        "status": e.status,
        "source": e.source,
        "player_id": e.player_id,
        # Current name for a tracked account, the stored label otherwise.
        "rsn": names.get(e.player_id) or e.rsn,
        # Notes are a staff affordance; the screenshot rides with the row (it
        # exists to make the numbers verifiable), like the prize pot.
        "note": e.note if can_manage else None,
        "review_note": e.review_note if can_manage else None,
        "proof_url": e.proof_url,
        "event_id": e.event_id if can_manage or e.event_id in events else None,
        # A DropTracker event's current name, or the clan's own name for an
        # event run elsewhere.
        "event_name": events.get(e.event_id) if e.event_id is not None else e.event_label,
        "outside_event": e.event_id is None and bool(e.event_label),
        # Follows an event's prize pot: changed there, not here.
        "event_managed": e.kind == "event_buyin" or str(getattr(e, "external_ref", None) or "").startswith("prize:"),
        # Whose keeping this moved GP into or out of (see the module doc).
        "holder_player_id": e.holder_player_id,
        "holder_rsn": names.get(e.holder_player_id) or e.holder_rsn,
        "submitted_by": users.get(e.user_id) if can_manage else None,
        "created_at": _ts(e.created_at),
        "confirmed_at": _ts(e.confirmed_at),
    }


def _decorate(s, rows, can_manage: bool) -> list:
    """Entry dicts with player names, event names and submitter names resolved
    in three batched lookups."""
    pids = {r.player_id for r in rows if r.player_id is not None}
    pids |= {r.holder_player_id for r in rows if r.holder_player_id is not None}
    eids = {r.event_id for r in rows if r.event_id is not None}
    uids = {r.user_id for r in rows if r.user_id is not None} if can_manage else set()
    names = dict(
        s.query(Player.player_id, Player.player_name).filter(Player.player_id.in_(pids)).all()
    ) if pids else {}
    from utils.event_window import hidden_before_start

    events = {
        row.id: row.name for row in s.query(
            Event.id, Event.name, Event.status, Event.starts_at, Event.hide_until_start
        ).filter(Event.id.in_(eids)).all() if can_manage or not hidden_before_start(row)
    } if eids else {}
    users = dict(
        s.query(User.user_id, User.username).filter(User.user_id.in_(uids)).all()
    ) if uids else {}
    return [_entry_row(r, names, events, users, can_manage) for r in rows]


def _summary(s, group_id: int) -> dict:
    """Totals, donor ranking and holders over confirmed rows: one grouped
    query, rolled up by ``services/group_bank.roll_up``."""
    neutral = _coffer_withdrawals_neutral(s, group_id)
    grouped = (
        s.query(
            GroupBankEntry.kind, GroupBankEntry.source,
            GroupBankEntry.player_id, GroupBankEntry.rsn,
            GroupBankEntry.holder_player_id, GroupBankEntry.holder_rsn,
            func.sum(GroupBankEntry.amount), func.count(GroupBankEntry.id),
        )
        .filter(GroupBankEntry.group_id == group_id, GroupBankEntry.status == "confirmed",
                _gp())
        .group_by(
            GroupBankEntry.kind, GroupBankEntry.source,
            GroupBankEntry.player_id, GroupBankEntry.rsn,
            GroupBankEntry.holder_player_id, GroupBankEntry.holder_rsn,
        )
        .all()
    )
    # Bonds are their own balance (suggestion #253): a separate count.
    bond_sums = (
        s.query(GroupBankEntry.kind, func.sum(GroupBankEntry.amount), func.count(GroupBankEntry.id))
        .filter(GroupBankEntry.group_id == group_id, GroupBankEntry.status == "confirmed",
                GroupBankEntry.asset == "bond")
        .group_by(GroupBankEntry.kind)
        .all()
    )
    pids = {r[2] for r in grouped if r[2] is not None} | {r[4] for r in grouped if r[4] is not None}
    player_names = dict(
        s.query(Player.player_id, Player.player_name).filter(Player.player_id.in_(pids)).all()
    ) if pids else {}
    rolled = roll_up(grouped, neutral, player_names)
    totals = totals_from_kind_sums(rolled["kind_sums"])
    top, donor_count = merge_donors(rolled["by_player"], rolled["by_name"], player_names)
    return {
        "totals": totals,
        "top_donors": top,
        "donor_count": donor_count,
        "coffer_withdrawals_neutral": neutral,
        "held_outside_coffer": rolled["held"],
        "holders": rolled["holders"],
        "bonds": bond_totals(bond_sums),
    }


def _outside_events(s, group_id: int) -> list:
    """Names the group has funded outside events under, most recently used
    first, with what each has had: the form offers them back so a weekly
    event keeps one name (and one running total)."""
    last = func.max(GroupBankEntry.created_at)
    rows = (
        s.query(GroupBankEntry.event_label, func.sum(GroupBankEntry.amount),
                func.count(GroupBankEntry.id), last)
        .filter(
            GroupBankEntry.group_id == group_id,
            GroupBankEntry.kind == "event_transfer",
            GroupBankEntry.status == "confirmed",
            GroupBankEntry.event_label.isnot(None),
            _gp(),
        )
        .group_by(GroupBankEntry.event_label)
        .order_by(last.desc())
        .limit(_OUTSIDE_EVENTS_LIMIT)
        .all()
    )
    return [
        {"name": name, "total": money(-int(total or 0)), "count": int(count or 0),
         "last_at": _ts(last_at)}
        for name, total, count, last_at in rows
    ]


def _pending_count(s, group_id: int) -> int:
    return int(
        s.query(func.count(GroupBankEntry.id))
        .filter(GroupBankEntry.group_id == group_id, GroupBankEntry.status == "pending")
        .scalar() or 0
    )


def _queue_posts(s, group_id: int, rows) -> None:
    """Queue Discord activity posts for rows confirmed in this transaction
    (suggestion #230). Outbox rows commit with the entry; never raises."""
    from services.group_bank_discord import queue_entry_posts

    queue_entry_posts(s, group_id, rows)


_EVENT_MANAGED_DETAIL = (
    "This entry follows the event's prize pot. Change it on the event's Prize Pot tab."
)


def _event_managed(s, row) -> bool:
    """Buy-ins and recorded prizes follow the event's prize pot
    (services/event_bank.py), so they can't be changed here while that event
    exists. Once it is deleted nothing else can correct them."""
    from services.event_bank import BUYIN_KIND, is_prize_ref

    if row.kind != BUYIN_KIND and not is_prize_ref(getattr(row, "external_ref", None)):
        return False
    return s.query(Event.id).filter(Event.id == row.event_id).first() is not None


def _board_dirty(group_id: int) -> None:
    """Have the core bot refresh the group's Discord bank board."""
    from services.group_bank_discord import mark_board_dirty

    mark_board_dirty(group_id)


# --------------------------------------------------------------------------- #
# Reads
# --------------------------------------------------------------------------- #
@group_bank_bp.get("/groups/<int:group_id>/bank")
async def get_bank(group_id: int):
    """The bank headline for the group page. Staff always get it all; the
    public gets it while ``bank_show_on_profile`` is on, and the donor list
    while ``bank_show_donors`` is on."""
    viewer_id = optional_user_id()
    manage_ids = manageable_guild_ids(viewer_id) if viewer_id is not None else set()

    def _load():
        with db_session() as s:
            _load_group_or_404(s, group_id)
            # Staff view (holders, donors, notes) needs bank.view; the
            # edit controls need bank.manage (suggestion #275).
            can_view = viewer_id is not None and has_group_permission(
                s, viewer_id, group_id, "bank.view", manage_ids)
            can_manage = can_view and has_group_permission(
                s, viewer_id, group_id, "bank.manage", manage_ids)
            show_on_profile, show_donors = _bank_visibility(s, group_id)
            if not (can_view or show_on_profile):
                return {"visible": False, "can_manage": False}
            summary = _summary(s, group_id)
            totals = summary["totals"]
            neutral = summary["coffer_withdrawals_neutral"]
            bonds = summary["bonds"]
            # GP moving between the coffer and its holders isn't clan
            # activity worth listing. Bond rows are activity too (each
            # carries its asset).
            recent_q = s.query(GroupBankEntry).filter(
                GroupBankEntry.group_id == group_id, GroupBankEntry.status == "confirmed",
                _on_balance(neutral),
            )
            recent_rows = (
                recent_q
                .order_by(GroupBankEntry.created_at.desc(), GroupBankEntry.id.desc())
                .limit(_RECENT_LIMIT)
                .all()
            )
            donors_visible = can_view or show_donors
            return {
                "visible": True,
                "show_on_profile": show_on_profile,
                "show_donors": show_donors,
                "balance": money(totals["balance"]),
                "donated_total": money(totals["donated"]),
                "paid_out_total": money(totals["paid_out"]),
                "withdrawn_total": money(totals["withdrawn"]),
                "payout_total": money(totals["payouts"]),
                "transferred_total": money(totals["transferred"]),
                "buyin_total": money(totals["buyins"]),
                "coffer_withdrawals_neutral": neutral,
                "held_outside_coffer_total": money(summary["held_outside_coffer"]),
                # Who holds the clan's GP is for staff: naming who carries a
                # few hundred million isn't for the public page.
                "holders": [
                    {**h, "held": money(h["held"])} for h in summary["holders"]
                ] if can_view else None,
                "adjustment_total": money(totals["adjustments"]),
                # Bonds, counted on their own (suggestion #253). Plain counts,
                # not GP envelopes; count = confirmed bond rows.
                "bonds": {
                    "balance": bonds["balance"], "in": bonds["in"],
                    "out": bonds["out"], "count": bonds["count"],
                },
                "donation_count": totals["donation_count"],
                "donor_count": summary["donor_count"],
                "top_donors": [
                    {**d, "total": money(d["total"])} for d in summary["top_donors"]
                ] if donors_visible else None,
                "recent": _decorate(s, recent_rows, can_view) if donors_visible else None,
                "pending_count": _pending_count(s, group_id) if can_view else 0,
                "has_activity": (bool(totals["by_kind"]) or bool(summary["holders"])
                                 or bool(bonds["count"])),
                "can_manage": can_manage,
            }

    payload = await asyncio.to_thread(_load)
    if viewer_id is not None:
        return private_no_store(jsonify(payload))
    return with_cache_headers(jsonify(payload), max_age=15)


@group_bank_bp.get("/groups/<int:group_id>/bank/entries")
async def list_bank_entries(group_id: int):
    """One page of the ledger, newest first by when the GP moved (so a
    backdated entry sits in its place), for the admin Bank tab. Also carries
    the pending count and the events a transfer can target. ``before_id`` is
    the last row of the previous page; the next page continues from its
    ``(created_at, id)``."""
    user_id = current_user_id()
    manage_ids = manageable_guild_ids(user_id)
    status = (request.args.get("status") or "all").strip().lower()
    if status not in _LEDGER_STATUSES:
        abort_problem(422, "Invalid status", f"'status' must be one of {list(_LEDGER_STATUSES)}.")
    try:
        limit = int(request.args.get("limit", _LEDGER_DEFAULT_LIMIT))
    except (TypeError, ValueError):
        limit = _LEDGER_DEFAULT_LIMIT
    limit = max(1, min(limit, _LEDGER_MAX_LIMIT))
    before_raw = request.args.get("before_id")
    try:
        before_id = int(before_raw) if before_raw not in (None, "") else None
    except (TypeError, ValueError):
        abort_problem(422, "Invalid cursor", "'before_id' must be an integer.")

    def _load():
        with db_session() as s:
            _load_group_or_404(s, group_id)
            assert_group_permission(s, user_id, group_id, "bank.view", manage_ids)
            q = s.query(GroupBankEntry).filter(GroupBankEntry.group_id == group_id)
            if status != "all":
                q = q.filter(GroupBankEntry.status == status)
            if before_id is not None:
                cursor = (
                    s.query(GroupBankEntry.created_at)
                    .filter(GroupBankEntry.id == before_id, GroupBankEntry.group_id == group_id)
                    .scalar()
                )
                if cursor is None:
                    abort_problem(422, "Invalid cursor", f"No bank entry {before_id} in this group.")
                q = q.filter(or_(
                    GroupBankEntry.created_at < cursor,
                    and_(GroupBankEntry.created_at == cursor, GroupBankEntry.id < before_id),
                ))
            rows = (
                q.order_by(GroupBankEntry.created_at.desc(), GroupBankEntry.id.desc())
                .limit(limit + 1)
                .all()
            )
            more = len(rows) > limit
            rows = rows[:limit]
            events = (
                s.query(Event.id, Event.name, Event.status, Event.buyins_enabled, Event.ends_at)
                .filter(Event.group_id == group_id, Event.status.in_(("draft", "active")))
                .order_by(Event.id.desc())
                .limit(50)
                .all()
            )
            now = datetime.now()
            return {
                "entries": _decorate(s, rows, True),
                "next_before_id": rows[-1].id if more and rows else None,
                "pending_count": _pending_count(s, group_id),
                "outside_events": _outside_events(s, group_id),
                "transfer_events": [
                    {"id": eid, "name": name, "status": st, "pot_enabled": bool(pot)}
                    for eid, name, st, pot, ends_at in events
                    # An active event past its end reads as over (events.py
                    # _effective_status); a transfer into it would be refused.
                    if not (ends_at and ends_at < now)
                ],
            }

    return private_no_store(jsonify(await asyncio.to_thread(_load)))


# --------------------------------------------------------------------------- #
# Writes
# --------------------------------------------------------------------------- #
@group_bank_bp.post("/groups/<int:group_id>/bank/entries")
async def record_bank_entry(group_id: int):
    """Staff record a donation, withdrawal, payout, adjustment or holder
    transfer. Confirmed unless ``status: "pending"`` is asked for. A holder
    (``holder_player_id`` / ``holder_rsn``) says whose keeping the GP moved
    into or out of; a holder transfer needs one."""
    user_id = current_user_id()
    manage_ids = manageable_guild_ids(user_id)
    body = await json_body()

    kind = body.get("kind")
    if kind not in RECORDABLE_KINDS:
        abort_problem(
            422, "Invalid kind",
            f"'kind' must be one of {list(RECORDABLE_KINDS)} (use /bank/transfer to fund an event).",
        )
    asset = _rule(check_asset, body.get("asset"))
    _rule(check_asset_kind, asset, kind)
    if asset == "bond" and _has_holder_fields(body):
        abort_problem(422, "Not for bonds", "Bonds have no holder; record who gave or got them instead.")
    amount = _rule(signed_amount, kind, body.get("amount"), asset)
    note = _rule(clean_text, body.get("note"), "note")
    proof = _clean_proof(body)
    status = body.get("status") or "confirmed"
    if status not in ("confirmed", "pending"):
        abort_problem(422, "Invalid status", "'status' must be 'confirmed' or 'pending'.")
    event_id = body.get("event_id")
    if event_id is not None and not _is_id(event_id):
        abort_problem(422, "Invalid event_id", "'event_id' must be an integer or null.")
    raw_date = body.get("created_at")
    created_at = None if raw_date is None else _rule(entry_date, raw_date, datetime.utcnow())

    def _apply():
        with db_session() as s:
            _load_group_or_404(s, group_id)
            assert_group_permission(s, user_id, group_id, "bank.manage", manage_ids)
            if event_id is not None:
                ev = s.query(Event).filter(Event.id == event_id).first()
                if not ev or ev.group_id != group_id:
                    abort_problem(404, "Event not found", f"No event {event_id} in this group.")
            player_id, rsn, uid = _counterparty(s, body, kind, required=kind in NAMED_KINDS)
            holder_pid, holder_rsn = _holder(s, body)
            _rule(check_holder, kind, (player_id, rsn), (holder_pid, holder_rsn))
            now = datetime.utcnow()
            row = GroupBankEntry(
                group_id=group_id,
                kind=kind,
                asset=asset,
                amount=amount,
                status=status,
                source="staff",
                player_id=player_id,
                rsn=rsn,
                holder_player_id=holder_pid,
                holder_rsn=holder_rsn,
                user_id=uid,
                note=note,
                proof_url=None if proof is _UNSET else proof,
                event_id=event_id,
                created_by_user_id=user_id,
                acted_by_user_id=user_id,
                created_at=created_at or now,
                confirmed_at=now if status == "confirmed" else None,
            )
            s.add(row)
            s.flush()
            _audit(s, user_id, group_id, "group.bank.record", row.id, None, _snapshot(row),
                   event_id=event_id)
            if status == "confirmed":
                _queue_posts(s, group_id, [row])
            s.commit()
            return row.id

    entry_id = await asyncio.to_thread(_apply)
    _board_dirty(group_id)
    return private_no_store(jsonify({"id": entry_id}))


@group_bank_bp.patch("/groups/<int:group_id>/bank/entries/<int:entry_id>")
async def update_bank_entry(group_id: int, entry_id: int):
    """Edit an entry, or review it: confirm or reject a pending one, or take a
    decision back (to pending). A transfer's amount and status belong to the
    prize-pot row it wrote, so only its note and screenshot are editable. A
    transfer to an outside event has no pot row: its amount, date and
    ``event_name`` can change too, but it is never reviewed. ``created_at``
    re-dates an entry (a backdated record, or a coffer line seen late). Any
    entry's holder can change, transfers included: marking a deposit as held
    GP going back is setting its holder."""
    user_id = current_user_id()
    manage_ids = manageable_guild_ids(user_id)
    body = await json_body()

    def _apply():
        with db_session() as s:
            assert_group_permission(s, user_id, group_id, "bank.manage", manage_ids)
            row = _load_entry_for_update(s, group_id, entry_id)
            if row.status == "void":
                abort_problem(409, "Entry removed", "A removed entry can't be edited.")
            if _event_managed(s, row) and any(
                    k in body for k in ("amount", "status", "player_id", "rsn", "event_name")):
                abort_problem(409, "Kept by the event", _EVENT_MANAGED_DETAIL)
            # A transfer into a pot has a pot row; one to an outside event doesn't.
            outside = (row.kind == "event_transfer" and row.event_id is None
                       and row.event_buyin_id is None)
            if row.kind == "event_transfer":
                fixed = ("status", "player_id", "rsn") if outside else (
                    "amount", "status", "player_id", "rsn", "created_at", "event_name")
                if any(k in body for k in fixed):
                    abort_problem(
                        409, "Transfers are fixed",
                        "Remove this transfer and make a new one to change it.",
                    )
            elif "event_name" in body:
                abort_problem(422, "Not a transfer", "Only a transfer has an event.")
            asset = _asset(row)
            if "asset" in body and body.get("asset") != asset:
                abort_problem(
                    422, "Asset is fixed",
                    "Remove this entry and record a new one to change GP to bonds or back.",
                )
            if asset == "bond" and _has_holder_fields(body):
                abort_problem(422, "Not for bonds", "Bonds have no holder.")
            before = _snapshot(row)
            if outside and "event_name" in body:
                _eid, row.event_label = _rule(transfer_target, None, body.get("event_name"))
            if "amount" in body:
                row.amount = _rule(signed_amount, row.kind, body.get("amount"), asset)
            if "note" in body:
                row.note = _rule(clean_text, body.get("note"), "note")
            if "created_at" in body:
                row.created_at = _rule(entry_date, body.get("created_at"), datetime.utcnow())
            if "review_note" in body:
                row.review_note = _rule(clean_text, body.get("review_note"), "review_note")
            if "player_id" in body or "rsn" in body:
                pid, rsn, uid = _counterparty(s, body, row.kind, required=row.kind in NAMED_KINDS)
                row.player_id, row.rsn = pid, rsn
                if uid is not None:
                    row.user_id = row.user_id or uid
            if "holder_player_id" in body or "holder_rsn" in body:
                row.holder_player_id, row.holder_rsn = _holder(s, body)
            _rule(check_holder, row.kind, (row.player_id, row.rsn),
                  (row.holder_player_id, row.holder_rsn))
            proof = _clean_proof(body)
            if proof is not _UNSET:
                row.proof_url = proof
            first_confirm = False
            if "status" in body:
                new = body.get("status")
                _rule(check_transition, row.status, new)
                if new == "confirmed" and row.status != "confirmed":
                    # Posted to Discord only the first time it counts; taking
                    # a decision back and re-confirming doesn't post again.
                    first_confirm = row.confirmed_at is None
                    row.confirmed_at = datetime.utcnow()
                row.status = new
            row.acted_by_user_id = user_id
            _audit(s, user_id, group_id, "group.bank.update", entry_id, before, _snapshot(row),
                   event_id=row.event_id)
            if first_confirm:
                _queue_posts(s, group_id, [row])
            s.commit()

    await asyncio.to_thread(_apply)
    _board_dirty(group_id)
    return private_no_store(jsonify({"ok": True}))


@group_bank_bp.delete("/groups/<int:group_id>/bank/entries/<int:entry_id>")
async def delete_bank_entry(group_id: int, entry_id: int):
    """Void an entry that ever counted (kept for audit); hard-delete one that
    never did. Voiding a transfer also voids the prize-pot donation it wrote."""
    user_id = current_user_id()
    manage_ids = manageable_guild_ids(user_id)

    def _apply():
        with db_session() as s:
            assert_group_permission(s, user_id, group_id, "bank.manage", manage_ids)
            row = _load_entry_for_update(s, group_id, entry_id)
            if row.status == "void":
                return True, None
            if _event_managed(s, row):
                abort_problem(409, "Kept by the event", _EVENT_MANAGED_DETAIL)
            before = _snapshot(row)
            bumped_event = None
            ever_counted = row.status == "confirmed" or row.confirmed_at is not None
            if ever_counted:
                row.status = "void"
                row.acted_by_user_id = user_id
                after = _snapshot(row)
                if row.kind == "event_transfer" and row.event_buyin_id is not None:
                    buyin = (
                        s.query(EventBuyin)
                        .filter(EventBuyin.id == row.event_buyin_id)
                        .with_for_update()
                        .first()
                    )
                    if buyin is not None and buyin.status != "void":
                        buyin_before = json.dumps({"status": buyin.status, "amount": int(buyin.amount or 0)})
                        buyin.status = "void"
                        buyin.acted_by_user_id = user_id
                        s.add(AuditLog(
                            actor_user_id=user_id, group_id=group_id, event_id=buyin.event_id,
                            action="event.buyin.delete",
                            target=f"web_event_buyins.{buyin.id}",
                            before=buyin_before,
                            after=json.dumps({"status": "void", "via": f"group_bank_entries.{entry_id}"}),
                        ))
                        bumped_event = buyin.event_id
            else:
                s.delete(row)
                after = None
            _audit(s, user_id, group_id, "group.bank.delete", entry_id, before, after,
                   event_id=row.event_id)
            s.commit()
            return ever_counted, bumped_event

    voided, bumped_event = await asyncio.to_thread(_apply)
    _board_dirty(group_id)
    if bumped_event is not None:
        from web_api.routes.events import _bump

        _bump(bumped_event)
    return private_no_store(jsonify({"ok": True, "voided": voided}))


@group_bank_bp.post("/groups/<int:group_id>/bank/transfer")
async def transfer_to_event(group_id: int):
    """Move GP from the bank into one of this group's event prize pots: a
    confirmed ``event_transfer`` here plus a paid donation in the pot, written
    together. With ``event_name`` instead, the GP goes to an event run outside
    DropTracker: only the bank row is written, and ``created_at`` may
    backdate it. ``holder_player_id`` / ``holder_rsn`` names who paid it."""
    user_id = current_user_id()
    manage_ids = manageable_guild_ids(user_id)
    body = await json_body()

    if body.get("asset") not in (None, "gp"):
        abort_problem(422, "Not for bonds", "Only GP can fund an event; record bonds as a payout.")
    event_id, event_name = _rule(transfer_target, body.get("event_id"), body.get("event_name"))
    amount = _rule(signed_amount, "event_transfer", body.get("amount"))
    note = _rule(clean_text, body.get("note"), "note")
    raw_date = body.get("created_at")
    if raw_date is not None and event_id is not None:
        abort_problem(
            422, "Transfers are dated now",
            "A transfer into a prize pot happens when it's made; only an outside event's can be backdated.",
        )
    created_at = None if raw_date is None else _rule(entry_date, raw_date, datetime.utcnow())

    def _apply_outside():
        with db_session() as s:
            _load_group_or_404(s, group_id)
            assert_group_permission(s, user_id, group_id, "bank.manage", manage_ids)
            holder_pid, holder_rsn = _holder(s, body)
            now = datetime.utcnow()
            row = GroupBankEntry(
                group_id=group_id,
                kind="event_transfer",
                asset="gp",
                amount=amount,
                status="confirmed",
                source="staff",
                note=note,
                event_id=None,
                event_label=event_name,
                holder_player_id=holder_pid,
                holder_rsn=holder_rsn,
                created_by_user_id=user_id,
                acted_by_user_id=user_id,
                created_at=created_at or now,
                confirmed_at=now,
            )
            s.add(row)
            s.flush()
            _audit(s, user_id, group_id, "group.bank.transfer", row.id, None, _snapshot(row))
            _queue_posts(s, group_id, [row])
            s.commit()
            return row.id

    if event_name is not None:
        entry_id = await asyncio.to_thread(_apply_outside)
        _board_dirty(group_id)
        return private_no_store(jsonify({"id": entry_id}))

    def _apply():
        from web_api.event_scope import is_staff_hosted
        from web_api.routes.events import _effective_status

        with db_session() as s:
            _load_group_or_404(s, group_id)
            assert_group_permission(s, user_id, group_id, "bank.manage", manage_ids)
            ev = s.query(Event).filter(Event.id == event_id).with_for_update().first()
            if not ev or ev.group_id != group_id or is_staff_hosted(ev):
                abort_problem(404, "Event not found", f"No event {event_id} run by this group.")
            if _effective_status(ev) == "past":
                abort_problem(409, "Event is over", "GP can't be moved into an event that has ended.")
            if not getattr(ev, "buyins_enabled", False):
                abort_problem(
                    422, "Prize pot is off",
                    "Turn on this event's prize pot before moving GP into it.",
                )
            holder_pid, holder_rsn = _holder(s, body)
            now = datetime.utcnow()
            buyin = EventBuyin(
                event_id=ev.id,
                team_id=None,
                player_id=None,
                rsn=TRANSFER_DONOR_LABEL,
                user_id=None,
                kind="donation",
                amount=-amount,  # signed_amount made the bank side negative
                status="paid",
                note=note,
                acted_by_user_id=user_id,
                paid_at=now,
            )
            s.add(buyin)
            s.flush()
            row = GroupBankEntry(
                group_id=group_id,
                kind="event_transfer",
                asset="gp",
                amount=amount,
                status="confirmed",
                source="staff",
                note=note,
                event_id=ev.id,
                event_buyin_id=buyin.id,
                holder_player_id=holder_pid,
                holder_rsn=holder_rsn,
                created_by_user_id=user_id,
                acted_by_user_id=user_id,
                created_at=now,
                confirmed_at=now,
            )
            s.add(row)
            s.flush()
            _audit(s, user_id, group_id, "group.bank.transfer", row.id, None, _snapshot(row),
                   event_id=ev.id)
            s.add(AuditLog(
                actor_user_id=user_id, group_id=group_id, event_id=ev.id,
                action="event.buyin.record",
                target=f"web_event_buyins.{buyin.id}",
                before=None,
                after=json.dumps({"kind": "donation", "amount": -amount, "status": "paid",
                                  "via": f"group_bank_entries.{row.id}"}),
            ))
            _queue_posts(s, group_id, [row])
            s.commit()
            return row.id, ev.id

    entry_id, ev_id = await asyncio.to_thread(_apply)
    _board_dirty(group_id)
    from web_api.routes.events import _bump

    _bump(ev_id)
    return private_no_store(jsonify({"id": entry_id}))
