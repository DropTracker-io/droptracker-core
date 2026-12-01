"""Dev-tracker inbox: the state rules for community reports.

A ``DevInboxItem`` tracks one support ticket or bug/suggestion thread until the
owner has both dealt with it and told the reporter. This module owns the rules
shared by every writer (the admin API, ``scripts/project_tracker.py`` and the
background sync that fills in the signals):

  * ``derive_state`` — pure; signals in, state out.
  * ``ensure_item`` — get or create the row for a ticket/thread.
  * ``refresh_item`` / ``refresh_task_items`` — re-derive after a write, so a
    task flipping to done moves its reports to "fixed, not announced" at once.

The states, most urgent first (``INBOX_STATES``):

  awaiting_reply       the reporter spoke last and nothing settled it
  fixed_unannounced    a fix is on record and nobody has told the reporter
  needs_decision       answered, but no fix, linked task or verdict on record
  in_progress          linked to a dev task that is not done
  waiting_on_reporter  an open ticket where staff spoke last
  resolved             announced fix, owner verdict, or a ticket closed by staff
"""
from __future__ import annotations

from datetime import datetime, timedelta

# A reply shortly BEFORE the fix landed still counts as announcing it ("fixed,
# going out with the next deploy" is usually typed before the commit).
ANNOUNCE_GRACE = timedelta(hours=6)

SOURCE_FOR_KIND = {"ticket": "ticket", "bug": "thread", "suggestion": "thread"}


def _latest(*values):
    present = [v for v in values if v is not None]
    return max(present) if present else None


def effective_fixed_at(item, task=None):
    """When the fix landed: the recorded fix, else the linked task's completion."""
    if item.fixed_at is not None:
        return item.fixed_at
    if task is not None and task.status == "done":
        return task.completed_at or task.updated_at
    return None


def derive_state(item, task=None) -> str:
    """State for an item given its signals and (optionally) its linked task.

    ``item`` needs: kind, resolution, resolved_at, fixed_at, acked_at,
    opened_at, last_reporter_at, last_staff_at, source_open. ``task`` needs:
    status, completed_at, updated_at.
    """
    reporter_at = item.last_reporter_at or item.opened_at
    staff_at = item.last_staff_at

    # An owner verdict stands until the reporter comes back.
    if item.resolution:
        if item.resolved_at is None or reporter_at is None or reporter_at <= item.resolved_at:
            return "resolved"

    settled_at = _latest(staff_at, item.acked_at)
    fixed_at = effective_fixed_at(item, task)
    if fixed_at is not None:
        announced = (staff_at is not None and staff_at >= fixed_at - ANNOUNCE_GRACE) or (
            item.acked_at is not None and item.acked_at >= fixed_at
        )
        return "resolved" if announced else "fixed_unannounced"

    if settled_at is None or (reporter_at is not None and reporter_at > settled_at):
        return "awaiting_reply"
    if task is not None:
        return "in_progress"
    if item.kind == "ticket":
        return "waiting_on_reporter" if item.source_open else "resolved"
    return "needs_decision"


def refresh_item(s, item) -> str:
    """Re-derive and store ``item.state``; returns the new state."""
    from db.models.dev_tracker import DevTask

    task = None
    if item.task_id is not None:
        task = s.query(DevTask).filter(DevTask.id == item.task_id).first()
    item.state = derive_state(item, task)
    return item.state


def refresh_task_items(s, task_id: int) -> int:
    """Re-derive every item linked to a task (call after its status changes)."""
    from db.models.dev_tracker import DevInboxItem

    items = s.query(DevInboxItem).filter(DevInboxItem.task_id == task_id).all()
    for item in items:
        refresh_item(s, item)
    return len(items)


def ensure_item(s, kind: str, ref_id: int):
    """Get or create the inbox row for a ticket (``kind='ticket'``) or a
    bug/suggestion thread. Returns None when the source row does not exist.

    A new row starts with only what the source row itself says; message
    timestamps are filled in by the next background sync.
    """
    from db.models.dev_tracker import DevInboxItem

    source = SOURCE_FOR_KIND.get(kind)
    if source is None:
        raise ValueError(f"unknown inbox kind: {kind!r}")
    item = (
        s.query(DevInboxItem)
        .filter(DevInboxItem.source == source, DevInboxItem.ref_id == int(ref_id))
        .first()
    )
    if item is not None:
        return item

    if source == "ticket":
        from db.models.tickets import Ticket

        row = s.query(Ticket).filter(Ticket.ticket_id == int(ref_id)).first()
        if row is None:
            return None
        item = DevInboxItem(
            source="ticket", ref_id=row.ticket_id, kind="ticket",
            title=(row.subject or f"{row.type} ticket")[:300],
            opened_at=row.date_added, source_open=row.status != "closed",
        )
    else:
        from db.models.web import Suggestion

        row = s.query(Suggestion).filter(Suggestion.id == int(ref_id)).first()
        if row is None:
            return None
        item = DevInboxItem(
            source="thread", ref_id=row.id,
            kind="bug" if row.type == "bug" else "suggestion",
            title=row.title[:300], reporter=row.author_name,
            opened_at=row.created_at, source_open=bool(row.is_open),
            message_count=row.message_count or 0,
        )
    item.state = derive_state(item)
    s.add(item)
    s.flush()
    return item


def record_fix(item, fix_ref: str | None, when: datetime | None = None) -> None:
    """Put a fix on record. Keeps the earliest time; appends new refs."""
    when = when or datetime.now()
    if item.fixed_at is None or when < item.fixed_at:
        item.fixed_at = when
    if fix_ref:
        known = [r for r in (item.fix_ref or "").split(", ") if r]
        if fix_ref not in known:
            known.append(fix_ref)
        item.fix_ref = ", ".join(known)[:200]


def resolve_item(item, resolution: str, note: str | None = None) -> None:
    item.resolution = resolution
    item.resolution_note = (note or None) and note[:500]
    item.resolved_at = datetime.now()


def reopen_item(item) -> None:
    item.resolution = None
    item.resolution_note = None
    item.resolved_at = None
