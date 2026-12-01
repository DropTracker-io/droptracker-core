"""Self-serve data removal for players and groups (web137a).

The flow, the same for both kinds:

1. **Request** (site): the requester types the name to confirm. This writes a
   ``data_removal_requests`` row and opens a support ticket (status
   ``pending``; the webhook bot gives it a Discord channel). Players may only
   ask for accounts they have claimed; groups only by their owner.
2. **Verify** (ticket): claims are first-come and unverified, so staff check
   ownership before anything happens. A player types the request's phrase in
   the game chatbox and posts a screenshot of their whole client; a group's
   admins are added to the ticket and pinged to confirm. Staff then press
   Approve or Reject (``services/data_removal_discord.py``).
3. **Grace** (``GRACE``, 12 hours): an approved request is ``scheduled``. A
   player is hidden from every board at once; the request can still be
   cancelled (by the requester on the site, or by staff), which puts
   everything back.
4. **Purge** (``scripts/process_data_removals.py``, hourly timer): the data is
   written to a private JSON export, the bot's Discord posts about a player
   are anonymized (not deleted, so clan channel history stays readable), and
   the rows are erased with ``db/player_erasure.py`` / ``scripts/purge_group``.
5. **Undo** (``EXPORT_RETENTION``, 7 days): the same Cancel (site or ticket)
   on a ``completed`` request asks for it back (``restore_requested``); the
   next hourly run restores the rows from the export (``db/erasure_restore``)
   and rebuilds the Redis totals. Screenshots, 3D models and the anonymized
   Discord posts do not come back. After 7 days the export is deleted and
   the removal is final.

Nothing blocks the data from coming back: a still-running plugin or a
tracked clan's WOM roster recreates the player (owner decision, 2026-10-20).
The docs page says so.
"""
from __future__ import annotations

import gzip
import json
import os
import secrets
from datetime import datetime, timedelta

from sqlalchemy import text

from db.models.data_removal import (
    AWAITING,
    CANCELLED,
    COMPLETED,
    FAILED,
    KIND_GROUP,
    KIND_PLAYER,
    OPEN_STATUSES,
    REJECTED,
    RESTORE_FAILED,
    RESTORE_REQUESTED,
    RESTORED,
    SCHEDULED,
    DataRemovalRequest,
)

#: Approval -> erase. Short: the undo window below is the safety net.
GRACE = timedelta(hours=12)
#: Erase -> export deleted. The removal can be undone until then.
EXPORT_RETENTION = timedelta(days=7)
EXPORT_DIR = os.getenv(
    "DATA_REMOVAL_EXPORT_DIR", "/store/droptracker/disc/private/data_removal_exports"
)


class RemovalError(Exception):
    """A request the caller may not make; ``status`` is the HTTP status."""

    def __init__(self, status: int, title: str, detail: str):
        super().__init__(detail)
        self.status, self.title, self.detail = status, title, detail


# --------------------------------------------------------------------------- #
# Pure helpers
# --------------------------------------------------------------------------- #
def norm_name(name: str | None) -> str:
    """Case-folded, with OSRS's interchangeable space/'_'/'-' collapsed."""
    import re

    return re.sub(r"[ _\-]+", " ", (name or "").strip()).casefold()


def names_match(typed: str | None, actual: str | None) -> bool:
    return bool(actual) and norm_name(typed) == norm_name(actual)


def new_phrase() -> str:
    """What a player types in the chatbox to prove they control the account."""
    return f"DropTracker removal {secrets.randbelow(900000) + 100000}"


def ticket_opening_text(kind: str, subject_name: str, phrase: str | None) -> str:
    if kind == KIND_PLAYER:
        return (
            f"I'd like all of my DropTracker data for **{subject_name}** removed.\n\n"
            "To verify this is my account, I will log in to "
            f"{subject_name}, type `{phrase}` in the chatbox, and post a screenshot "
            "of my whole RuneLite client here."
        )
    return (
        f"I'd like the group **{subject_name}** and all of its data removed from "
        "DropTracker. The group's admins have been added to this ticket to confirm."
    )


def can_undo(req: DataRemovalRequest, now: datetime | None = None) -> bool:
    """An erased request whose export still exists can be restored."""
    return (req.status == COMPLETED and bool(getattr(req, "export_path", None))
            and getattr(req, "export_expires_at", None) is not None
            and req.export_expires_at > (now or datetime.now()))


def status_payload(req: DataRemovalRequest) -> dict:
    def ts(d):
        return int(d.timestamp()) if d else None

    undo = can_undo(req)

    return {
        "id": req.id,
        "kind": req.kind,
        "subject_id": req.subject_id,
        "subject_name": req.subject_name,
        "status": req.status,
        "ticket_id": req.ticket_id,
        "verification_phrase": req.verification_phrase if req.kind == KIND_PLAYER else None,
        "purge_after": ts(req.purge_after),
        "created_at": ts(req.created_at),
        "decided_at": ts(req.decided_at),
        "completed_at": ts(req.completed_at),
        # Before the erase this cancels; after it, it undoes (restores).
        "can_cancel": req.status in OPEN_STATUSES or undo,
        "restorable_until": ts(req.export_expires_at) if undo else None,
    }


# --------------------------------------------------------------------------- #
# Requests
# --------------------------------------------------------------------------- #
def open_request(s, kind: str, subject_id: int) -> DataRemovalRequest | None:
    return (
        s.query(DataRemovalRequest)
        .filter(DataRemovalRequest.kind == kind,
                DataRemovalRequest.subject_id == subject_id,
                DataRemovalRequest.status.in_(OPEN_STATUSES))
        .first()
    )


def _open_ticket(s, user, kind: str, subject_name: str, body: str) -> int:
    from db.models import Ticket, TicketMessage

    ticket = Ticket(
        channel_id=None,
        type="players" if kind == KIND_PLAYER else "clans",
        created_by=user.user_id,
        status="pending",
        subject=f"Data removal: {subject_name}"[:255],
        last_reply_uid=str(getattr(user, "discord_id", "") or ""),
        # Verification can take a while; the inactivity reaper must not close
        # the ticket under a request that is waiting on it.
        autoclose_exempt=True,
    )
    s.add(ticket)
    s.flush()
    s.add(TicketMessage(
        ticket_id=ticket.ticket_id,
        discord_message_id=None,
        author_user_id=user.user_id,
        author_discord_id=str(getattr(user, "discord_id", "") or "0"),
        author_name=(getattr(user, "username", None) or f"user {user.user_id}")[:100],
        is_staff=False,
        is_bot=False,
        kind="message",
        origin="web",
        content=body,
        date_sent=datetime.now(),
    ))
    return ticket.ticket_id


def request_player_removal(s, user, player_id: int, typed_name: str) -> DataRemovalRequest:
    from db.models import Player

    player = s.query(Player).filter(Player.player_id == player_id).first()
    if player is None or player.user_id != user.user_id:
        raise RemovalError(404, "Not your account",
                           "You can only request removal of an account you have claimed.")
    if not names_match(typed_name, player.player_name):
        raise RemovalError(422, "Name doesn't match",
                           f"Type the account name exactly as shown: {player.player_name}")
    if open_request(s, KIND_PLAYER, player_id):
        raise RemovalError(409, "Already requested",
                           "A removal request for this account is already open.")
    phrase = new_phrase()
    req = DataRemovalRequest(
        kind=KIND_PLAYER, subject_id=player_id, subject_name=player.player_name,
        status=AWAITING, requested_by_user_id=user.user_id, verification_phrase=phrase,
    )
    req.ticket_id = _open_ticket(s, user, KIND_PLAYER, player.player_name,
                                 ticket_opening_text(KIND_PLAYER, player.player_name, phrase))
    s.add(req)
    _audit(s, user.user_id, None, "data_removal.request", req, f"player {player_id}")
    return req


def request_group_removal(s, user, group_id: int, typed_name: str,
                          *, is_owner: bool) -> DataRemovalRequest:
    from db.models import Group

    group = s.query(Group).filter(Group.group_id == group_id).first()
    if group is None:
        raise RemovalError(404, "Group not found", "No such group.")
    if group_id == 2:
        raise RemovalError(403, "Not allowed", "The global group cannot be removed.")
    if not is_owner:
        raise RemovalError(403, "Owner only", "Only the group's owner can ask for its removal.")
    if not names_match(typed_name, group.group_name):
        raise RemovalError(422, "Name doesn't match",
                           f"Type the group name exactly as shown: {group.group_name}")
    if open_request(s, KIND_GROUP, group_id):
        raise RemovalError(409, "Already requested",
                           "A removal request for this group is already open.")
    req = DataRemovalRequest(
        kind=KIND_GROUP, subject_id=group_id, subject_name=group.group_name,
        status=AWAITING, requested_by_user_id=user.user_id,
    )
    req.ticket_id = _open_ticket(s, user, KIND_GROUP, group.group_name,
                                 ticket_opening_text(KIND_GROUP, group.group_name, None))
    s.add(req)
    _audit(s, user.user_id, group_id, "data_removal.request", req, f"group {group_id}")
    return req


def group_admin_discord_ids(s, group_id: int) -> list[str]:
    """Everyone with admin rights on the group, as Discord ids: website
    grants plus the bot's ``authed_users`` list."""
    from db.models import GroupAdmin, GroupConfiguration, User

    ids = {
        str(d) for (d,) in s.query(User.discord_id)
        .join(GroupAdmin, GroupAdmin.user_id == User.user_id)
        .filter(GroupAdmin.group_id == group_id, User.discord_id.isnot(None)).all()
        if d
    }
    row = (s.query(GroupConfiguration)
           .filter(GroupConfiguration.group_id == group_id,
                   GroupConfiguration.config_key == "authed_users").first())
    raw = (row.config_value or row.long_value) if row is not None else None
    try:
        data = json.loads(raw) if raw else []
        if isinstance(data, (int, str)):
            data = [data]
        ids |= {str(v).strip() for v in data if str(v).strip().isdigit()}
    except Exception:
        pass
    return sorted(ids)


# --------------------------------------------------------------------------- #
# Decisions
# --------------------------------------------------------------------------- #
def _get(s, request_id: int) -> DataRemovalRequest:
    req = s.query(DataRemovalRequest).filter(DataRemovalRequest.id == request_id).first()
    if req is None:
        raise RemovalError(404, "Not found", "No such removal request.")
    return req


def approve(s, request_id: int, staff_user_id: int | None, now: datetime | None = None):
    now = now or datetime.now()
    req = _get(s, request_id)
    if req.status != AWAITING:
        raise RemovalError(409, "Already decided", f"This request is {req.status}.")
    req.status = SCHEDULED
    req.decided_by_user_id = staff_user_id
    req.decided_at = now
    req.purge_after = now + GRACE
    if req.kind == KIND_PLAYER:
        prior = s.execute(text("SELECT hidden FROM players WHERE player_id = :p"),
                          {"p": req.subject_id}).scalar()
        req.prior_hidden = int(bool(prior))
        s.execute(text("UPDATE players SET hidden = 1 WHERE player_id = :p"),
                  {"p": req.subject_id})
    _audit(s, staff_user_id, req.subject_id if req.kind == KIND_GROUP else None,
           "data_removal.approve", req)
    return req


def reject(s, request_id: int, staff_user_id: int | None, now: datetime | None = None):
    req = _get(s, request_id)
    if req.status != AWAITING:
        raise RemovalError(409, "Already decided", f"This request is {req.status}.")
    req.status = REJECTED
    req.decided_by_user_id = staff_user_id
    req.decided_at = now or datetime.now()
    _audit(s, staff_user_id, None, "data_removal.reject", req)
    return req


def cancel(s, request_id: int, actor_user_id: int | None, *, staff: bool = False):
    """The requester (or staff) withdraws. Before the purge a scheduled
    player's visibility goes back to what it was before approval. After the
    purge, while the export exists, it queues a restore instead
    (``restore_requested``; the hourly job runs it, since only that account
    can read the export)."""
    req = _get(s, request_id)
    if not staff and req.requested_by_user_id != actor_user_id:
        raise RemovalError(403, "Not your request", "Only the person who asked can cancel it.")
    if req.status == COMPLETED:
        if not can_undo(req):
            raise RemovalError(409, "Too late",
                               "The 7-day undo window has passed; the removal is final.")
        req.status = RESTORE_REQUESTED
        _audit(s, actor_user_id, None, "data_removal.restore_request", req)
        return req
    if req.status not in OPEN_STATUSES:
        raise RemovalError(409, "Too late", f"This request is already {req.status}.")
    if req.status == SCHEDULED and req.kind == KIND_PLAYER and req.prior_hidden is not None:
        s.execute(text("UPDATE players SET hidden = :h WHERE player_id = :p"),
                  {"h": req.prior_hidden, "p": req.subject_id})
    req.status = CANCELLED
    req.decided_at = datetime.now()
    _audit(s, actor_user_id, None, "data_removal.cancel", req)
    return req


def _audit(s, actor, group_id, action, req, after=None):
    try:
        from db.models import AuditLog

        s.flush()
        s.add(AuditLog(actor_user_id=actor, group_id=group_id, action=action,
                       target=f"data_removal:{req.id}", after=after or req.status))
    except Exception:
        pass  # the request row itself is the record; audit is a convenience


# --------------------------------------------------------------------------- #
# Purge (run by scripts/process_data_removals.py)
# --------------------------------------------------------------------------- #
def due(s, now: datetime | None = None) -> list[DataRemovalRequest]:
    return (
        s.query(DataRemovalRequest)
        .filter(DataRemovalRequest.status == SCHEDULED,
                DataRemovalRequest.purge_after <= (now or datetime.now()))
        .order_by(DataRemovalRequest.id)
        .all()
    )


def _export_path(req: DataRemovalRequest) -> str:
    os.makedirs(EXPORT_DIR, mode=0o700, exist_ok=True)
    return os.path.join(EXPORT_DIR, f"{req.id}-{req.kind}-{req.subject_id}.jsonl.gz")


def _write_export(path: str, fill) -> tuple[int, int]:
    """Write a gzip JSON-lines export only the service accounts can read."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as raw, gzip.GzipFile(fileobj=raw, mode="wb") as gz:
        rows = fill(lambda line: gz.write(line.encode()))
    return rows, os.path.getsize(path)


def export_group_rows(s, group_id: int, write) -> int:
    """Every group-scoped row purge_group deletes, plus the rows of the
    group's own events (by event_id)."""
    from scripts.purge_group import UNLINKED, _fk_tables, _gc_where, _grandchild_fks

    n = 0

    def emit(table, rows):
        nonlocal n
        from db.player_erasure import _jsonable

        for r in rows:
            write(json.dumps({"table": table, "action": "delete",
                              "row": {k: _jsonable(v) for k, v in r._mapping.items()}},
                             separators=(",", ":")) + "\n")
            n += 1

    emit("groups", s.execute(text("SELECT * FROM `groups` WHERE group_id = :g"),
                             {"g": group_id}).all())
    for table, col in _fk_tables(s):
        emit(table, s.execute(text(f"SELECT * FROM `{table}` WHERE `{col}` = :g"),
                              {"g": group_id}).all())
    for table, col, extra in UNLINKED:
        emit(table, s.execute(text(f"SELECT * FROM `{table}` WHERE `{col}` = :g {extra}"),
                              {"g": group_id}).all())
    # Rows purge_group deletes beyond the plain group_id sweep.
    fk_children = _fk_tables(s)
    for gc, gc_col, child, ref_col, child_col in _grandchild_fks(s, fk_children):
        emit(gc, s.execute(text(f"SELECT * FROM `{gc}` WHERE "
                                + _gc_where(gc, gc_col, child, ref_col, child_col)),
                           {"g": group_id}).all())
    emit("group_admins", s.execute(text(
        "SELECT * FROM group_admins WHERE owner_group_id = :g"), {"g": group_id}).all())
    threads = s.execute(text(
        "SELECT thread_id FROM group_notices WHERE group_id = :g AND thread_id IS NOT NULL"),
        {"g": group_id}).scalars().all()
    if threads:
        from sqlalchemy import bindparam as _bp

        for table in ("chat_threads", "chat_participants", "chat_messages", "chat_reads"):
            col = "id" if table == "chat_threads" else "thread_id"
            emit(table, s.execute(text(f"SELECT * FROM `{table}` WHERE `{col}` IN :ids")
                                  .bindparams(_bp("ids", expanding=True)),
                                  {"ids": list(threads)}).all())
    emit("chat_participants", s.execute(text(
        "SELECT * FROM chat_participants WHERE party_type = 'group' AND party_id = :g"),
        {"g": group_id}).all())

    event_ids = s.execute(text("SELECT id FROM web_events WHERE group_id = :g"),
                          {"g": group_id}).scalars().all()
    if event_ids:
        tables = s.execute(text(
            "SELECT DISTINCT c.table_name FROM information_schema.columns c "
            "JOIN information_schema.tables t ON t.table_schema = c.table_schema "
            " AND t.table_name = c.table_name AND t.table_type = 'BASE TABLE' "
            "WHERE c.table_schema = DATABASE() AND c.column_name = 'event_id'"
        )).scalars().all()
        from sqlalchemy import bindparam

        for table in sorted(tables):
            emit(table, s.execute(text(f"SELECT * FROM `{table}` WHERE event_id IN :ids")
                                  .bindparams(bindparam("ids", expanding=True)),
                                  {"ids": list(event_ids)}).all())
        # Rows the event cascade deletes or unlinks that carry no event_id
        # (team members by team, bingo completions by cell, templates'
        # source_event_id): one FK level below the event's own rows.
        parents = {"web_events": ("id", list(event_ids))}
        for table in tables:
            pk = _pk_of(s, table)
            if pk:
                ids = s.execute(text(f"SELECT `{pk}` FROM `{table}` WHERE event_id IN :ids")
                                .bindparams(bindparam("ids", expanding=True)),
                                {"ids": list(event_ids)}).scalars().all()
                if ids:
                    parents[table] = (pk, list(ids))
        has_event_id = set(tables)
        for ptable, (pk, ids) in sorted(parents.items()):
            fks = s.execute(text(
                "SELECT table_name, column_name FROM information_schema.key_column_usage "
                "WHERE table_schema = DATABASE() AND referenced_table_name = :t "
                "AND referenced_column_name = :c"), {"t": ptable, "c": pk}).all()
            for ctable, ccol in sorted(set(fks)):
                if ctable in has_event_id or ctable == ptable:
                    continue
                for i in range(0, len(ids), 1000):
                    emit(ctable, s.execute(
                        text(f"SELECT * FROM `{ctable}` WHERE `{ccol}` IN :ids")
                        .bindparams(bindparam("ids", expanding=True)),
                        {"ids": ids[i:i + 1000]}).all())
    return n


def _pk_of(s, table: str) -> str | None:
    rows = s.execute(text(
        "SELECT column_name FROM information_schema.key_column_usage "
        "WHERE table_schema = DATABASE() AND table_name = :t AND constraint_name = 'PRIMARY'"
    ), {"t": table}).scalars().all()
    return rows[0] if len(rows) == 1 else None


def run_player(s, req: DataRemovalRequest, *, apply: bool, bot_token: str | None) -> dict:
    from db import player_erasure as pe
    from services.discord_anonymize import anonymize_messages
    from utils.redis import redis_client

    plan = pe.plan_erasure(s, req.subject_id, None, keep_owner=True)
    if plan.player_name is None:
        return {"note": "player already gone"}
    if plan.refusals:
        raise RuntimeError("; ".join(plan.refusals))
    if not apply:
        return {"rows_to_delete": sum(plan.delete.values()),
                "event_rows_to_move": sum(plan.reassign.values()),
                "discord_posts": len(plan.discord_messages)}

    path = _export_path(req)
    rows, size = _write_export(path, lambda w: pe.export_rows(s, plan, w))
    req.export_path, req.export_bytes = path, size
    req.export_expires_at = datetime.now() + EXPORT_RETENTION

    discord = {}
    if bot_token and plan.discord_messages:
        discord = anonymize_messages(plan.discord_messages, [plan.player_name],
                                     bot_token, apply=True)
    done = pe.apply_erasure(s, plan)
    s.commit()
    redis = pe.purge_redis(redis_client.client, plan.player_id, None, apply=True,
                           player_name=plan.player_name)
    files = pe.purge_files(plan, apply=True)
    archives = pe.purge_stat_archives(plan.player_id, apply=True)
    return {"exported_rows": rows, "discord": discord,
            "db": {k: v for k, v in done.items() if v}, "redis": redis, "files": files,
            "stat_archives": archives}


def run_group(s, req: DataRemovalRequest, *, apply: bool) -> dict:
    from scripts import purge_group as pg

    name = s.execute(text("SELECT group_name FROM `groups` WHERE group_id = :g"),
                     {"g": req.subject_id}).scalar()
    if name is None:
        return {"note": "group already gone"}
    if not apply:
        return {"group": name}
    path = _export_path(req)
    rows, size = _write_export(path, lambda w: export_group_rows(s, req.subject_id, w))
    req.export_path, req.export_bytes = path, size
    req.export_expires_at = datetime.now() + EXPORT_RETENTION
    s.commit()
    if not pg.purge_db(req.subject_id, name, apply=True):
        raise RuntimeError("purge_group refused (see its output)")
    pg.purge_redis(req.subject_id, apply=True)
    icons = _save_group_icons(req)
    pg.purge_files(req.subject_id, apply=True)
    return {"exported_rows": rows, "group": name, "saved_icons": icons}


def _icon_dir() -> str:
    from scripts.purge_group import ICON_DIR

    return ICON_DIR


def _saved_files_dir(req: DataRemovalRequest) -> str:
    return os.path.join(EXPORT_DIR, f"{req.id}-files")


def _save_group_icons(req: DataRemovalRequest) -> list[str]:
    """Keep the uploaded icon beside the export so an undo can put it back
    (the lootboard asset tree is regenerated, so it is not kept)."""
    import shutil

    src = _icon_dir()
    names = [n for n in os.listdir(src) if n.startswith(f"{req.subject_id}-")] \
        if os.path.isdir(src) else []
    if not names:
        return []
    dst = _saved_files_dir(req)
    os.makedirs(dst, mode=0o700, exist_ok=True)
    for n in names:
        shutil.copy2(os.path.join(src, n), os.path.join(dst, n))
    return names


def run_due(s, *, apply: bool, bot_token: str | None = None,
            now: datetime | None = None) -> list[dict]:
    from services.ticket_transcripts import add_system_message

    out = []
    for req in due(s, now):
        try:
            if req.kind == KIND_PLAYER:
                result = run_player(s, req, apply=apply, bot_token=bot_token)
            else:
                result = run_group(s, req, apply=apply)
            if apply:
                req.status = COMPLETED
                req.completed_at = datetime.now()
                req.result = json.dumps(result, default=str)[:60000]
                s.commit()
                if req.ticket_id:
                    add_system_message(req.ticket_id, (
                        f"The data for **{req.subject_name}** has been removed. "
                        "A private backup is kept for 7 days: until then the removal "
                        "can be undone from the website (Cancel) or by staff. After "
                        "that the backup is deleted and the removal is final."))
        except Exception as e:
            s.rollback()
            result = {"error": f"{type(e).__name__}: {e}"}
            if apply:
                req.status = FAILED
                req.result = json.dumps(result)
                s.commit()
        out.append({"id": req.id, "kind": req.kind, "subject": req.subject_name, **result})
    return out


def expire_exports(s, *, apply: bool, now: datetime | None = None) -> list[str]:
    """Delete exports past their retention. A restore that is queued (or
    failed and needs staff) keeps its export: it is the only copy."""
    import shutil

    now = now or datetime.now()
    rows = (s.query(DataRemovalRequest)
            .filter(DataRemovalRequest.export_path.isnot(None),
                    DataRemovalRequest.status.notin_((RESTORE_REQUESTED, RESTORE_FAILED)),
                    DataRemovalRequest.export_expires_at <= now).all())
    gone = []
    for req in rows:
        gone.append(req.export_path)
        if apply:
            try:
                os.unlink(req.export_path)
            except FileNotFoundError:
                pass
            shutil.rmtree(_saved_files_dir(req), ignore_errors=True)
            req.export_path = None
    if apply:
        s.commit()
    return gone


# --------------------------------------------------------------------------- #
# Undo (run by scripts/process_data_removals.py, before expiry)
# --------------------------------------------------------------------------- #
def restore_requested(s) -> list[DataRemovalRequest]:
    return (s.query(DataRemovalRequest)
            .filter(DataRemovalRequest.status == RESTORE_REQUESTED)
            .order_by(DataRemovalRequest.id).all())


def _placeholder_from_result(req: DataRemovalRequest) -> tuple[int | None, list[tuple[str, str]]]:
    """The placeholder player an erase moved event rows to, and the
    (table, column) pairs it moved. Read from the erase's result JSON."""
    try:
        res = json.loads(req.result or "{}")
    except ValueError:
        return None, []
    db = res.get("db") or {}
    moved = []
    for key in db:
        if key.startswith("reassign "):
            table, _, col = key[len("reassign "):].partition(".")
            moved.append((table, col))
    return db.get("placeholder_player_id"), moved


def _drop_placeholder(s, req: DataRemovalRequest) -> str | None:
    """Delete the erase's placeholder player once nothing points at it."""
    ph, moved = _placeholder_from_result(req)
    if not ph:
        return None
    for table, col in moved:
        left = s.execute(text(f"SELECT COUNT(*) FROM `{table}` WHERE `{col}` = :p"),
                         {"p": ph}).scalar()
        if left:
            return f"kept placeholder {ph}: {table}.{col} still has {left} rows"
    try:
        with s.begin_nested():
            s.execute(text("DELETE FROM players WHERE player_id = :p AND hidden = 1 "
                           "AND player_name LIKE 'Removed player #%'"), {"p": ph})
    except Exception as e:  # a reference we do not know about: keep it, it is hidden
        return f"kept placeholder {ph}: {type(e).__name__}"
    return f"deleted placeholder {ph}"


def _restore_conflicts(s, req: DataRemovalRequest) -> list[str]:
    """Rows created since the erase that would collide with the restore."""
    from db import erasure_restore as er

    out = []
    if req.kind == KIND_PLAYER:
        want = next((row for table, _a, row in er.read_export(req.export_path)
                     if table == "players"), None)
        if want is None:
            return ["export has no players row"]
        clash = s.execute(text(
            "SELECT player_id, player_name FROM players WHERE player_id <> :p AND ("
            " (wom_id IS NOT NULL AND wom_id = :w) OR"
            " (account_hash IS NOT NULL AND account_hash = :h))"
        ), {"p": want["player_id"], "w": want.get("wom_id"),
            "h": want.get("account_hash")}).all()
        out += [f"player {r.player_id} ({r.player_name}) was created since with the same "
                "WOM id / account hash; merge or remove it first" for r in clash]
    return out


def run_restore(s, req: DataRemovalRequest, *, apply: bool) -> dict:
    from db import erasure_restore as er

    if not req.export_path or not os.path.exists(req.export_path):
        raise RuntimeError("the export is gone; nothing to restore from")
    conflicts = _restore_conflicts(s, req)
    if conflicts:
        raise RuntimeError("; ".join(conflicts))
    stats = er.restore_rows(s, er.read_export(req.export_path), apply=apply)
    summary = er.summarize(stats)
    if not apply:
        return {"would": summary}

    notes = []
    if req.kind == KIND_PLAYER:
        s.execute(text("UPDATE players SET hidden = :h WHERE player_id = :p"),
                  {"h": int(bool(req.prior_hidden)), "p": req.subject_id})
        note = _drop_placeholder(s, req)
        if note:
            notes.append(note)
        member_ids = [req.subject_id]
    else:
        member_ids = s.execute(text(
            "SELECT DISTINCT player_id FROM user_group_association "
            "WHERE group_id = :g AND player_id IS NOT NULL"), {"g": req.subject_id}
        ).scalars().all()
    s.commit()

    if req.kind == KIND_GROUP:
        notes.append(f"icons restored: {_restore_group_icons(req)}")
    rebuilt = 0
    try:
        from services.redis_updates import force_update_player

        for pid in member_ids:
            try:
                if force_update_player(pid, s):
                    rebuilt += 1
            except Exception as e:
                notes.append(f"redis rebuild {pid}: {type(e).__name__}: {e}")
    except Exception as e:
        notes.append(f"redis rebuild skipped: {type(e).__name__}: {e}")
    return {"restored": summary, "redis_players_rebuilt": rebuilt, "notes": notes}


def _restore_group_icons(req: DataRemovalRequest) -> int:
    import shutil

    src = _saved_files_dir(req)
    if not os.path.isdir(src):
        return 0
    n = 0
    for name in os.listdir(src):
        dst = os.path.join(_icon_dir(), name)
        shutil.copy2(os.path.join(src, name), dst)
        try:
            os.chmod(dst, 0o666)  # webapi (debian) replaces icons; see cross-user writes
        except OSError:
            pass
        n += 1
    return n


def run_restores(s, *, apply: bool) -> list[dict]:
    from services.ticket_transcripts import add_system_message

    out = []
    for req in restore_requested(s):
        try:
            result = run_restore(s, req, apply=apply)
            if apply:
                req.status = RESTORED
                req.result = json.dumps({"erase": _safe_json(req.result), "restore": result},
                                        default=str)[:60000]
                s.commit()
                if req.ticket_id:
                    add_system_message(req.ticket_id, (
                        f"The removal of **{req.subject_name}** has been undone and the data "
                        "restored. Screenshots and the edited Discord posts could not be "
                        "brought back."))
        except Exception as e:
            s.rollback()
            result = {"error": f"{type(e).__name__}: {e}"}
            if apply:
                req.status = RESTORE_FAILED
                req.result = json.dumps({"erase": _safe_json(req.result), "restore": result},
                                        default=str)[:60000]
                s.commit()
                if req.ticket_id:
                    add_system_message(req.ticket_id, (
                        f"Undoing the removal of **{req.subject_name}** failed; staff will "
                        "look at it. The backup is kept until they do."))
        out.append({"id": req.id, "kind": req.kind, "subject": req.subject_name,
                    "restore": True, **result})
    return out


def _safe_json(raw):
    try:
        return json.loads(raw) if raw else None
    except ValueError:
        return raw
