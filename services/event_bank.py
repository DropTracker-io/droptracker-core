"""Buy-ins in the clan bank (suggestion #312).

With ``prize_config.count_in_bank`` on, the GP a clan is holding for one of its
events shows in the clan bank while the event runs: every paid buy-in and pot
donation is one ``event_buyin`` row, and recording the prizes as paid takes the
winnings out again.

:func:`sync_event_bank` is the only writer of those rows and works by
comparison: it looks at which contributions are paid now and which rows exist,
and fixes the difference. Every route that touches the pot calls it before its
commit, so ticking, un-ticking, editing an amount, turning the pot off and
turning the setting on halfway through all end up right the same way.

Two things must never count twice:

* **A deposit the coffer sync already booked.** A player who puts their buy-in
  in the clan coffer has a bank row of their own. That row becomes the buy-in's
  row instead of a second one being written, whichever comes first
  (:func:`adopt_coffer_deposit` is the coffer-came-second half).
* **GP moved from the bank into the pot.** It left the bank as an
  ``event_transfer``, so its pot row is never counted back in. Recording the
  prizes returns it first, then pays every winner in full.

The planning half is pure and stdlib-only (loaded by path in the unit tests);
DB models are imported inside the functions that need them.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Iterable, Optional

BUYIN_KIND = "event_buyin"
# External refs of the rows one "Record prizes as paid" writes. Unique per
# group, so two clicks can't pay twice; cleared when it is undone.
PRIZE_REF = "prize:"
# How long after a buy-in was ticked a coffer deposit can still be "that one".
ADOPT_WINDOW = timedelta(days=14)


def bank_countable(event) -> bool:
    """Whether an event's pot can count in a clan's bank: one clan runs it.
    A clan-vs-clan pot belongs to several, so it belongs in none."""
    return (bool(getattr(event, "group_id", None))
            and (getattr(event, "mode", None) or "standard") == "standard")


def prize_ref(event_id: int, what) -> str:
    return f"{PRIZE_REF}{int(event_id)}:{what}"


def is_prize_ref(ref) -> bool:
    return str(ref or "").startswith(PRIZE_REF)


def who(player_id, rsn) -> Optional[tuple]:
    """One person, for matching a deposit to a buy-in: the tracked account,
    else the name with case, spaces, hyphens and underscores alike."""
    if player_id is not None:
        return ("p", int(player_id))
    label = " ".join(str(rsn or "").replace("-", " ").replace("_", " ").split()).lower()
    return ("n", label) if label else None


def plan_sync(paid: Iterable, linked: Iterable, deposits: Iterable) -> dict:
    """What to change so each paid contribution has exactly one bank row.

    ``paid`` is ``[(buyin_id, amount, who)]``, ``linked`` the rows already
    standing for one ``[(entry_id, buyin_id, amount, who, from_coffer)]``, and
    ``deposits`` free coffer deposits, oldest first ``[(entry_id, amount,
    who)]``. Returns ``release`` (rows to let go), ``update`` ``[(entry_id,
    amount)]``, ``link`` ``[(entry_id, buyin_id)]`` and ``create``
    ``[buyin_id]``."""
    want = {b: (int(a), w) for b, a, w in paid if int(a or 0) > 0}
    release, update, have = [], [], set()
    for entry_id, buyin_id, amount, person, from_coffer in linked:
        target = want.get(buyin_id)
        same_person = target is not None and target[1] == person
        if target is None or buyin_id in have or not same_person or (
                from_coffer and int(amount) != target[0]):
            release.append(entry_id)
            continue
        have.add(buyin_id)
        if int(amount) != target[0]:
            update.append((entry_id, target[0]))
    free: dict = {}
    for entry_id, amount, person in deposits:
        if person is not None:
            free.setdefault((int(amount), person), []).append(entry_id)
    link, create = [], []
    for buyin_id, key in want.items():
        if buyin_id in have:
            continue
        match = free.get(key)
        if match:
            link.append((match.pop(0), buyin_id))
        else:
            create.append(buyin_id)
    return {"release": release, "update": update, "link": link, "create": create}


def prize_rows(plan: dict) -> list:
    """``[(player_id, name, amount)]``: what each person is paid, one line per
    person, from a payout plan (``services/event_payouts.payout_plan``)."""
    totals: dict = {}
    for winner in plan.get("winners") or ():
        for m in winner.get("members") or ():
            if m.get("eligible") and int(m.get("amount") or 0) > 0:
                name, amount = totals.get(m["player_id"], (m["player_name"], 0))
                totals[m["player_id"]] = (name, amount + int(m["amount"]))
    return [(pid, name, amount) for pid, (name, amount) in totals.items()]


# --------------------------------------------------------------------------- #
# DB-backed
# --------------------------------------------------------------------------- #

def counts_in_bank(event) -> bool:
    from services.event_prizes import effective_prize_config

    return (bank_countable(event) and bool(getattr(event, "buyins_enabled", False))
            and bool(effective_prize_config(getattr(event, "prize_config", None))["count_in_bank"]))


def _audit(session, user_id, row, action, after) -> None:
    from db.models import AuditLog

    session.add(AuditLog(
        actor_user_id=user_id, group_id=row.group_id, event_id=row.event_id,
        action=f"group.bank.{action}", target=f"group_bank_entries.{row.id}",
        before=None, after=json.dumps(after)))


def _release(session, row, user_id) -> None:
    """Let a row go: a coffer deposit is still in the coffer, so it goes back
    to being a plain deposit; one written for the buy-in is removed."""
    if row.source == "coffer":
        _audit(session, user_id, row, "update", {"kind": "donation", "buyin": None})
        row.kind = "donation"
        row.event_id = None
        row.event_buyin_id = None
    else:
        _audit(session, user_id, row, "delete", {"status": "void"})
        row.status = "void"
    row.acted_by_user_id = user_id


def _link(row, event_id, buyin_id, user_id, now) -> None:
    row.kind = BUYIN_KIND
    row.event_id = event_id
    row.event_buyin_id = buyin_id
    row.acted_by_user_id = user_id
    if row.status != "confirmed":
        # Staff said it was paid; nothing is left to review.
        row.status = "confirmed"
        row.confirmed_at = row.confirmed_at or now


def sync_event_bank(session, event, user_id=None, was_counting: bool = False) -> bool:
    """Bring the clan bank in line with this event's pot. Call it inside the
    transaction that changed the pot, after a flush. True when rows changed
    (the caller then refreshes the bank board, :func:`refresh_board`).
    ``was_counting``: the change being saved may have just turned it off, so
    the rows have to go."""
    counting = counts_in_bank(event)
    if not counting and not was_counting:
        return False
    from db.models import Event, EventBuyin, GroupBankEntry

    # One at a time per event: two ticks at once would both miss each other's row.
    session.query(Event.id).filter(Event.id == event.id).with_for_update().first()
    linked = (
        session.query(GroupBankEntry)
        .filter(GroupBankEntry.group_id == event.group_id,
                GroupBankEntry.event_id == event.id,
                GroupBankEntry.kind == BUYIN_KIND,
                GroupBankEntry.status != "void")
        .populate_existing().with_for_update().all())

    paid = []
    deposits = []
    if counting:
        from_bank = {
            b for (b,) in session.query(GroupBankEntry.event_buyin_id).filter(
                GroupBankEntry.group_id == event.group_id,
                GroupBankEntry.event_id == event.id,
                GroupBankEntry.kind == "event_transfer",
                GroupBankEntry.event_buyin_id.isnot(None)).all()}
        paid = [b for b in session.query(EventBuyin)
                .filter(EventBuyin.event_id == event.id, EventBuyin.status == "paid")
                .order_by(EventBuyin.id).populate_existing().with_for_update().all()
                if b.id not in from_bank]
        if paid:
            deposits = (
                session.query(GroupBankEntry)
                .filter(GroupBankEntry.group_id == event.group_id,
                        GroupBankEntry.source == "coffer",
                        GroupBankEntry.kind == "donation",
                        GroupBankEntry.asset == "gp",
                        GroupBankEntry.status.in_(("pending", "confirmed")),
                        GroupBankEntry.event_buyin_id.is_(None),
                        GroupBankEntry.holder_player_id.is_(None),
                        GroupBankEntry.holder_rsn.is_(None),
                        GroupBankEntry.amount.in_({int(b.amount or 0) for b in paid}),
                        GroupBankEntry.created_at >= event.created_at)
                .order_by(GroupBankEntry.created_at, GroupBankEntry.id)
                .populate_existing().with_for_update().all())

    todo = plan_sync(
        [(b.id, b.amount, who(b.player_id, b.rsn)) for b in paid],
        [(r.id, r.event_buyin_id, r.amount, who(r.player_id, r.rsn), r.source == "coffer")
         for r in linked],
        [(r.id, r.amount, who(r.player_id, r.rsn)) for r in deposits])
    rows = {r.id: r for r in [*linked, *deposits]}
    buyins = {b.id: b for b in paid}
    now = datetime.utcnow()
    for entry_id in todo["release"]:
        _release(session, rows[entry_id], user_id)
    for entry_id, amount in todo["update"]:
        rows[entry_id].amount = amount
        rows[entry_id].acted_by_user_id = user_id
        _audit(session, user_id, rows[entry_id], "update", {"amount": amount})
    for entry_id, buyin_id in todo["link"]:
        _link(rows[entry_id], event.id, buyin_id, user_id, now)
        _audit(session, user_id, rows[entry_id], "update",
               {"kind": BUYIN_KIND, "buyin": buyin_id})
    for buyin_id in todo["create"]:
        b = buyins[buyin_id]
        row = GroupBankEntry(
            group_id=event.group_id, kind=BUYIN_KIND, asset="gp", amount=int(b.amount),
            status="confirmed", source="staff", player_id=b.player_id, rsn=b.rsn,
            proof_url=b.proof_url, event_id=event.id, event_buyin_id=b.id,
            created_by_user_id=user_id, acted_by_user_id=user_id,
            created_at=b.paid_at or now, confirmed_at=now)
        session.add(row)
        session.flush()
        _audit(session, user_id, row, "record",
               {"kind": BUYIN_KIND, "amount": int(b.amount), "buyin": b.id})
    changed = any(todo.values())
    if changed:
        session.flush()
    return changed


def adopt_coffer_deposit(session, row, now: Optional[datetime] = None) -> bool:
    """A coffer deposit just booked by the sync: when staff had already ticked
    that player's buy-in for the same amount, this is that GP arriving. The
    deposit takes over and the row written for the tick is removed."""
    from db.models import GroupBankEntry

    person = who(row.player_id, row.rsn)
    if row.kind != "donation" or person is None:
        return False
    now = now or datetime.utcnow()
    waiting = (
        session.query(GroupBankEntry)
        .filter(GroupBankEntry.group_id == row.group_id,
                GroupBankEntry.kind == BUYIN_KIND,
                GroupBankEntry.source == "staff",
                GroupBankEntry.status == "confirmed",
                GroupBankEntry.amount == row.amount,
                GroupBankEntry.created_at >= now - ADOPT_WINDOW)
        .order_by(GroupBankEntry.created_at, GroupBankEntry.id)
        .populate_existing().with_for_update().all())
    match = next((r for r in waiting if who(r.player_id, r.rsn) == person), None)
    if match is None:
        return False
    event_id, buyin_id = match.event_id, match.event_buyin_id
    _release(session, match, None)
    _link(row, event_id, buyin_id, None, now)
    session.flush()
    return True


def _live_prizes(session, event):
    from db.models import GroupBankEntry

    return session.query(GroupBankEntry).filter(
        GroupBankEntry.group_id == event.group_id,
        GroupBankEntry.event_id == event.id,
        GroupBankEntry.external_ref.like(f"{prize_ref(event.id, '')}%"),
        GroupBankEntry.status == "confirmed")


def prizes_state(session, event) -> dict:
    """``{"counts", "recorded", "paid_out", "recorded_at"}`` for the payouts card."""
    if not bank_countable(event):
        return {"counts": False, "recorded": False, "paid_out": 0, "recorded_at": None}
    rows = _live_prizes(session, event).all()
    payouts = [r for r in rows if r.kind == "payout"]
    return {
        "counts": counts_in_bank(event),
        "recorded": bool(payouts),
        "paid_out": -sum(int(r.amount) for r in payouts),
        "recorded_at": min((r.created_at for r in payouts), default=None),
    }


def record_prizes(session, event, plan: dict, user_id) -> int:
    """Take the winnings out of the bank: one payout per person. GP the bank
    itself had moved into the pot comes back first, because it already left
    once. Returns the GP paid out (0 when there is nothing to pay)."""
    from db.models import GroupBankEntry

    winners = prize_rows(plan)
    if not winners:
        return 0
    now = datetime.utcnow()

    def add(kind, amount, ref, **fields):
        row = GroupBankEntry(
            group_id=event.group_id, kind=kind, asset="gp", amount=amount,
            status="confirmed", source="staff", event_id=event.id,
            external_ref=prize_ref(event.id, ref), created_by_user_id=user_id,
            acted_by_user_id=user_id, created_at=now, confirmed_at=now, **fields)
        session.add(row)
        session.flush()
        _audit(session, user_id, row, "record", {"kind": kind, "amount": amount})

    moved = sum(int(r.amount) for r in session.query(GroupBankEntry).filter(
        GroupBankEntry.group_id == event.group_id,
        GroupBankEntry.event_id == event.id,
        GroupBankEntry.kind == "event_transfer",
        GroupBankEntry.event_buyin_id.isnot(None),
        GroupBankEntry.status == "confirmed").all())
    if moved:
        add("event_transfer", -moved, "pot", note="Prize pot money, back to pay the winners")
    for player_id, name, amount in winners:
        add("payout", -amount, player_id, player_id=player_id, rsn=(name or "")[:24] or None,
            note="Event prize")
    return sum(amount for _pid, _name, amount in winners)


def undo_prizes(session, event, user_id) -> int:
    """Take back a recorded prize payment. Returns how many rows went."""
    rows = _live_prizes(session, event).populate_existing().with_for_update().all()
    for row in rows:
        _audit(session, user_id, row, "delete", {"status": "void"})
        row.status = "void"
        row.external_ref = None  # so the prizes can be recorded again
        row.acted_by_user_id = user_id
    session.flush()
    return len(rows)


def refresh_board(event) -> None:
    from services.group_bank_discord import mark_board_dirty

    mark_board_dirty(event.group_id)
