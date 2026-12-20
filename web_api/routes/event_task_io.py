"""Event task import/export (spreadsheet CSV) — format in web_api/event_task_io.py.

  GET  /api/v1/event-tasks/import-format
       -> { columns[], types[], examples[], template_csv, max_rows, max_bytes }
       Public: the import screen's guide and the blank template.
  GET  /api/v1/events/{id}/tasks/export
       -> { filename, csv, count }      event admins; past events included
  POST /api/v1/events/{id}/tasks/import  { csv, apply }
       -> { rows[], summary, created, applied, ignored_columns }
       ``apply: false`` is a preview that writes nothing. ``apply: true``
       re-checks every row and creates the ones that pass, in one
       transaction. Each row is checked by the same validator as
       POST /events/{id}/tasks, and its message is reported against the row.
       A label already in the event is a duplicate and is skipped.
"""
from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime

from quart import Blueprint, jsonify

from db import AuditLog, Event, EventTask
from web_api import event_task_io as tio
from web_api.common import abort_problem, db_session, private_no_store, with_cache_headers
from web_api.deps import current_user_id, json_body

event_task_io_bp = Blueprint("v1_event_task_io", __name__)


def _events():
    # Lazy: the events route module is large, and importing it here at load
    # time would cycle through the blueprints.
    from web_api.routes import events
    return events


def _filename(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (name or "event").lower()).strip("-")[:60] or "event"
    return f"{slug}-tasks.csv"


@event_task_io_bp.get("/event-tasks/import-format")
async def import_format():
    return with_cache_headers(jsonify(tio.format_spec()), max_age=300)


@event_task_io_bp.get("/events/<int:event_id>/tasks/export")
async def export_tasks(event_id: int):
    user_id = current_user_id()

    def _run():
        with db_session() as s:
            ev = s.query(Event).filter(Event.id == event_id).first()
            if not ev:
                abort_problem(404, "Event not found", f"No event {event_id}.")
            _events()._assert_event_admin(s, user_id, ev)
            tasks = (s.query(EventTask)
                     .filter(EventTask.event_id == event_id, EventTask.type != "competition")
                     .order_by(EventTask.id).all())
            rows = [tio.task_to_row(t) for t in tasks if tio.is_exportable(t)]
            return {"filename": _filename(ev.name), "csv": tio.rows_to_csv(rows), "count": len(rows)}

    return private_no_store(jsonify(await asyncio.to_thread(_run)))


@event_task_io_bp.post("/events/<int:event_id>/tasks/import")
async def import_tasks(event_id: int):
    user_id = current_user_id()
    body = await json_body()
    text = body.get("csv")
    if not isinstance(text, str):
        abort_problem(422, "No file", "Send the file's text as 'csv'.")
    apply = body.get("apply") is True
    try:
        parsed = tio.parse_csv(text)
    except tio.RowError as exc:
        abort_problem(422, "Couldn't read the file", str(exc))

    def _run():
        from web_api.common import ProblemException
        from web_api.routes.event_task_validation import MAX_TASK_POINTS, validate_task_payload

        ev_mod = _events()
        with db_session() as s:
            ev = s.query(Event).filter(Event.id == event_id).first()
            if not ev:
                abort_problem(404, "Event not found", f"No event {event_id}.")
            ev_mod._assert_event_admin(s, user_id, ev)
            ev_mod._assert_event_not_past(ev)
            existing = {label.strip().lower() for (label,) in s.query(EventTask.label)
                        .filter(EventTask.event_id == event_id) if label}
            seen: dict[str, int] = {}
            rows: list[dict] = []
            created_ids: list[int] = []
            for line, cells in parsed.rows:
                out = {"line": line, "label": (cells.get("label") or "").strip(),
                       "type": (cells.get("type") or "").strip(), "status": "ok", "message": None}
                rows.append(out)
                try:
                    payload = tio.row_to_payload(cells)
                except tio.RowError as exc:
                    out.update(status="error", message=str(exc))
                    continue
                out["type"] = payload["type"]
                key = payload["label"].lower()
                if key in existing:
                    out.update(status="duplicate", message="A task with this label is already in the event.")
                    continue
                if key in seen:
                    out.update(status="error", message=f"Same label as line {seen[key]}. Labels must be unique.")
                    continue
                seen[key] = line
                if payload["points"] > MAX_TASK_POINTS:
                    out.update(status="error", message=f"Points can be at most {MAX_TASK_POINTS:,}.")
                    continue
                try:
                    normalized = validate_task_payload(s, json.loads(json.dumps(payload)))
                except ProblemException as exc:
                    out.update(status="error", message=exc.detail or exc.title)
                    continue
                if not apply:
                    continue
                task = EventTask(
                    event_id=event_id,
                    type=payload["type"],
                    label=payload["label"],
                    points=payload["points"],
                    requires_confirmation=payload["requires_confirmation"],
                    # The event's own copy: imports never publish to the
                    # shared task library.
                    visibility="private",
                    difficulty=payload["difficulty"],
                    **normalized,
                )
                s.add(task)
                s.flush()
                created_ids.append(task.id)
            if apply and created_ids:
                s.add(AuditLog(
                    actor_user_id=user_id,
                    group_id=ev.group_id,
                    event_id=event_id,
                    action="event.task.import",
                    target=f"web_events.{event_id}",
                    after=json.dumps({
                        "created": len(created_ids),
                        "rows": len(rows),
                        "task_ids": created_ids,
                        "at": datetime.utcnow().isoformat(timespec="seconds"),
                    }),
                ))
                s.commit()
            summary = {k: sum(1 for r in rows if r["status"] == k) for k in ("ok", "duplicate", "error")}
            return {
                "rows": rows,
                "summary": summary,
                "created": len(created_ids),
                "applied": apply,
                "ignored_columns": parsed.ignored_columns,
            }

    result = await asyncio.to_thread(_run)
    if result["created"]:
        _events()._bump(event_id)
    return private_no_store(jsonify(result))
