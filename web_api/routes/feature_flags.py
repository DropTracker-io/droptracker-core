"""Feature flags over HTTP (services/feature_flags.py).

  GET    /api/v1/flags[?group_id=]                     client flags for this viewer
  GET    /api/v1/admin/flags                           every flag, its state and targets
  PUT    /api/v1/admin/flags/<key>                     {enabled?, staff?, rollout_percent?}
  POST   /api/v1/admin/flags/<key>/targets             {type: user|group, id, note?}
  DELETE /api/v1/admin/flags/<key>/targets/<type>/<id>

Admin routes are superadmin-only and audit-logged (``flag.*``). Only flags
declared in code can be set: the database cannot invent one.
"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime

from quart import Blueprint, jsonify, request

from web_api.common import abort_problem, db_session, private_no_store
from web_api.deps import current_user_id, is_superadmin, json_body, load_user, optional_user_id

feature_flags_bp = Blueprint("v1_feature_flags", __name__)


def _ff():
    from services import feature_flags

    return feature_flags


def _audit(actor, action, target, before=None, after=None):
    from web_api.routes.admin import _audit as admin_audit

    admin_audit(actor, action, target,
                before=json.dumps(before, default=str) if before is not None else None,
                after=json.dumps(after, default=str) if after is not None else None)


def _require_superadmin(s, user_id: int):
    if not is_superadmin(load_user(s, user_id)):
        abort_problem(403, "Forbidden", "Site staff access is required.",
                      extra={"code": "staff_required"})


def _known(key: str):
    ff = _ff()
    if key not in ff.FLAGS:
        abort_problem(404, "Unknown flag", f"{key!r} is not declared in code.")
    return ff.FLAGS[key]


@feature_flags_bp.get("/flags")
async def viewer_flags():
    uid = optional_user_id()
    raw_group = request.args.get("group_id")
    try:
        group_ids = [int(raw_group)] if raw_group not in (None, "") else []
    except ValueError:
        abort_problem(400, "Bad group_id")

    def _eval():
        ff = _ff()
        with db_session() as s:
            staff = uid is not None and is_superadmin(load_user(s, uid))
            return ff.client_flags(user_id=uid, group_ids=group_ids, is_staff=staff, session=s)

    return private_no_store(jsonify({"flags": await asyncio.to_thread(_eval)}))


def _labels(s, targets) -> dict:
    from sqlalchemy import bindparam, text

    users = [t.target_id for t in targets if t.target_type == "user"]
    groups = [t.target_id for t in targets if t.target_type == "group"]
    out = {}
    if users:
        rows = s.execute(text("SELECT user_id, username FROM users WHERE user_id IN :ids")
                         .bindparams(bindparam("ids", expanding=True)), {"ids": users})
        out.update({("user", int(r[0])): r[1] for r in rows})
    if groups:
        rows = s.execute(text("SELECT group_id, group_name FROM groups WHERE group_id IN :ids")
                         .bindparams(bindparam("ids", expanding=True)), {"ids": groups})
        out.update({("group", int(r[0])): r[1] for r in rows})
    return out


def _admin_list(s) -> list[dict]:
    from db.models.feature_flags import FeatureFlag, FeatureFlagTarget

    ff = _ff()
    rows = {r.key: r for r in s.query(FeatureFlag).all()}
    targets = s.query(FeatureFlagTarget).order_by(FeatureFlagTarget.id).all()
    labels = _labels(s, targets)
    out = []
    for key, f in ff.FLAGS.items():
        row = rows.get(key)
        out.append({
            "key": key,
            "description": f.description,
            "default": f.default,
            "client": f.client,
            "enabled": bool(row.enabled) if row else False,
            "staff": bool(row.staff) if row else False,
            "rollout_percent": int(row.rollout_percent or 0) if row else 0,
            "updated_at": row.updated_at.isoformat() if row and row.updated_at else None,
            "targets": [
                {"type": t.target_type, "id": int(t.target_id), "note": t.note,
                 "label": labels.get((t.target_type, int(t.target_id)))}
                for t in targets if t.flag_key == key
            ],
        })
    return out


@feature_flags_bp.get("/admin/flags")
async def admin_list_flags():
    uid = current_user_id()

    def _load():
        with db_session() as s:
            _require_superadmin(s, uid)
            return {"flags": _admin_list(s)}

    return private_no_store(jsonify(await asyncio.to_thread(_load)))


def _ensure_row(s, key: str, uid: int):
    from db.models.feature_flags import FeatureFlag

    row = s.get(FeatureFlag, key)
    if row is None:
        row = FeatureFlag(key=key, enabled=False, staff=False, rollout_percent=0,
                          updated_at=datetime.now(), updated_by=uid)
        s.add(row)
        s.flush()
    return row


@feature_flags_bp.put("/admin/flags/<key>")
async def admin_update_flag(key: str):
    _known(key)
    uid = current_user_id()
    body = await json_body()
    changes = {}
    for field in ("enabled", "staff"):
        if field in body:
            if not isinstance(body[field], bool):
                abort_problem(400, f"{field} must be true or false")
            changes[field] = body[field]
    if "rollout_percent" in body:
        pct = body["rollout_percent"]
        if not isinstance(pct, int) or isinstance(pct, bool) or not 0 <= pct <= 100:
            abort_problem(400, "rollout_percent must be a whole number from 0 to 100")
        changes["rollout_percent"] = pct
    if not changes:
        abort_problem(400, "Nothing to change")

    def _save():
        with db_session() as s:
            _require_superadmin(s, uid)
            row = _ensure_row(s, key, uid)
            before = {"enabled": row.enabled, "staff": row.staff,
                      "rollout_percent": row.rollout_percent}
            for k, v in changes.items():
                setattr(row, k, v)
            row.updated_by = uid
            row.updated_at = datetime.now()
            s.commit()
        _audit(uid, "flag.update", f"feature_flags.{key}", before=before, after=changes)
        _ff().invalidate()
        with db_session() as s:
            return next(f for f in _admin_list(s) if f["key"] == key)

    return private_no_store(jsonify(await asyncio.to_thread(_save)))


@feature_flags_bp.post("/admin/flags/<key>/targets")
async def admin_add_target(key: str):
    _known(key)
    uid = current_user_id()
    body = await json_body()
    ttype = body.get("type")
    tid = body.get("id")
    if ttype not in _ff().TARGET_TYPES:
        abort_problem(400, "type must be user or group")
    if not isinstance(tid, int) or isinstance(tid, bool):
        abort_problem(400, "id must be a whole number")
    note = str(body.get("note") or "").strip()[:120] or None

    def _add():
        from sqlalchemy import text

        from db.models.feature_flags import FeatureFlagTarget

        with db_session() as s:
            _require_superadmin(s, uid)
            table, col = ("users", "user_id") if ttype == "user" else ("groups", "group_id")
            exists = s.execute(text(f"SELECT 1 FROM {table} WHERE {col} = :i"), {"i": tid}).first()
            if not exists:
                abort_problem(404, f"No {ttype} {tid}")
            _ensure_row(s, key, uid)
            dup = (s.query(FeatureFlagTarget)
                   .filter_by(flag_key=key, target_type=ttype, target_id=tid).first())
            if dup is None:
                s.add(FeatureFlagTarget(flag_key=key, target_type=ttype, target_id=tid,
                                        note=note, created_at=datetime.now(), created_by=uid))
            s.commit()
        _audit(uid, "flag.target_add", f"feature_flags.{key}",
               after={"type": ttype, "id": tid, "note": note})
        _ff().invalidate()
        with db_session() as s:
            return next(f for f in _admin_list(s) if f["key"] == key)

    return private_no_store(jsonify(await asyncio.to_thread(_add))), 201


@feature_flags_bp.delete("/admin/flags/<key>/targets/<ttype>/<int:tid>")
async def admin_remove_target(key: str, ttype: str, tid: int):
    _known(key)
    uid = current_user_id()
    if ttype not in _ff().TARGET_TYPES:
        abort_problem(400, "type must be user or group")

    def _remove():
        from db.models.feature_flags import FeatureFlagTarget

        with db_session() as s:
            _require_superadmin(s, uid)
            n = (s.query(FeatureFlagTarget)
                 .filter_by(flag_key=key, target_type=ttype, target_id=tid)
                 .delete(synchronize_session=False))
            s.commit()
        if n:
            _audit(uid, "flag.target_remove", f"feature_flags.{key}",
                   before={"type": ttype, "id": tid})
        _ff().invalidate()
        with db_session() as s:
            return next(f for f in _admin_list(s) if f["key"] == key)

    return private_no_store(jsonify(await asyncio.to_thread(_remove)))
