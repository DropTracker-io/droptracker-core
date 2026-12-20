"""Seasonal lootboards admin (/admin/seasonal-boards, web183a).

  GET    /api/v1/admin/lootboard-seasons              seasons, pickable styles, opted-in count
  POST   /api/v1/admin/lootboard-seasons              {name, style_id, month, day, days_before?, days_after?, enabled?}
  PUT    /api/v1/admin/lootboard-seasons/<id>         any of the same fields
  DELETE /api/v1/admin/lootboard-seasons/<id>[?delete_style=1]
  POST   /api/v1/admin/lootboard-seasons/art          multipart file + name → a new board style

Superadmin-only and audit-logged (``lootboard_season.*``). Which board a group
actually gets is decided in utils/seasonal_boards.py; this only edits the
schedule. Removing a season keeps its style in the picker unless
``delete_style=1``, which is refused while any group has that style picked or
for the standard styles (anything outside lootboard/themes/seasonal/).
"""
from __future__ import annotations

import asyncio
import io
import json
import os
import re
import uuid
from datetime import datetime

from quart import Blueprint, jsonify, request

from web_api.common import abort_problem, db_session, private_no_store
from web_api.deps import current_user_id, is_superadmin, json_body, load_user

lootboard_seasons_bp = Blueprint("v1_lootboard_seasons", __name__)

_PREVIEW_DIR = "/store/droptracker/disc/static/assets/img/lootboards"
_IMG_BASE = "https://www.droptracker.io/img"
_ART_MAX_BYTES = 8 * 1024 * 1024
_ASPECT_TOLERANCE = 0.02
_STYLE_CONFIG_KEYS = ("loot_board_type", "seasonal_loot_board_type")
_FIELDS = ("name", "style_id", "month", "day", "days_before", "days_after", "enabled")


def _sb():
    from utils import seasonal_boards

    return seasonal_boards


def _audit(actor, action, target, before=None, after=None):
    from web_api.routes.admin import _audit as admin_audit

    admin_audit(actor, action, target,
                before=json.dumps(before, default=str)[:250] if before is not None else None,
                after=json.dumps(after, default=str)[:250] if after is not None else None)


def _require_superadmin(s, user_id: int):
    if not is_superadmin(load_user(s, user_id)):
        abort_problem(403, "Forbidden", "Site staff access is required.",
                      extra={"code": "staff_required"})


def _row_dict(row) -> dict:
    return {f: getattr(row, f) for f in _FIELDS}


def _season_json(row, styles: dict, today) -> dict:
    sb = _sb()
    style = styles.get(int(row.style_id))
    win = sb.next_window(row, today)
    return {
        "id": int(row.id),
        "name": row.name,
        "style_id": int(row.style_id),
        "style_name": style.name if style else None,
        "preview_url": f"{_IMG_BASE}/lootboards/{int(row.style_id)}.png" if style else None,
        "art_ok": bool(style and style.local_url and os.path.exists(style.local_url)),
        "month": int(row.month),
        "day": int(row.day),
        "days_before": int(row.days_before),
        "days_after": int(row.days_after),
        "enabled": bool(row.enabled),
        "active": bool(row.enabled) and sb.current_window(row, today) is not None,
        "window_start": win.start.isoformat(),
        "window_end": win.end.isoformat(),
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


def _listing(s) -> dict:
    from sqlalchemy import text

    from db.models.lootboard import LootboardSeason, LootboardStyle
    from web_api.routes.lootboard import selectable_styles

    sb = _sb()
    today = sb.utc_today()
    seasons = s.query(LootboardSeason).order_by(LootboardSeason.month, LootboardSeason.day,
                                                LootboardSeason.id).all()
    styles = {int(r.id): r for r in s.query(LootboardStyle).all()}
    running = sb.pick_season(seasons, today)
    opted_in = s.execute(text(
        "SELECT COUNT(*) FROM group_configurations "
        "WHERE config_key = 'seasonal_boards' AND config_value IN ('1', 'true')"
    )).scalar()
    return {
        "today": today.isoformat(),
        "showing_id": int(running.id) if running else None,
        "opted_in_groups": int(opted_in or 0),
        "seasons": [_season_json(r, styles, today) for r in seasons],
        "styles": [{"id": st["id"], "name": st["name"], "category": st["category"],
                    "preview_url": st["preview_url"]} for st in selectable_styles(s)],
    }


def _clean(body: dict, partial: bool) -> dict:
    """Validated fields from a create/update body (window checked later,
    against the merged row)."""
    out = {}
    if "name" in body or not partial:
        name = body.get("name")
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 64:
            abort_problem(400, "Name must be 1 to 64 characters")
        out["name"] = name.strip()
    if "style_id" in body or not partial:
        sid = body.get("style_id")
        if not isinstance(sid, int) or isinstance(sid, bool):
            abort_problem(400, "Pick a board style")
        out["style_id"] = sid
    for field in ("month", "day", "days_before", "days_after"):
        if field in body:
            out[field] = body[field]
        elif not partial and field in ("month", "day"):
            abort_problem(400, f"{field} is required")
    if "enabled" in body:
        if not isinstance(body["enabled"], bool):
            abort_problem(400, "enabled must be true or false")
        out["enabled"] = body["enabled"]
    return out


def _check_style(s, style_id: int):
    from db.models.lootboard import LootboardStyle

    style = s.get(LootboardStyle, style_id)
    if style is None:
        abort_problem(400, "Unknown board style")
    if not style.local_url or not os.path.exists(style.local_url):
        abort_problem(400, "That style's image is missing on the server")


@lootboard_seasons_bp.get("/admin/lootboard-seasons")
async def admin_list_seasons():
    uid = current_user_id()

    def _load():
        with db_session() as s:
            _require_superadmin(s, uid)
            return _listing(s)

    return private_no_store(jsonify(await asyncio.to_thread(_load)))


@lootboard_seasons_bp.post("/admin/lootboard-seasons")
async def admin_create_season():
    uid = current_user_id()
    fields = _clean(await json_body(), partial=False)
    fields.setdefault("days_before", 6)
    fields.setdefault("days_after", 6)
    fields.setdefault("enabled", True)
    err = _sb().validate_window(fields["month"], fields["day"], fields["days_before"], fields["days_after"])
    if err:
        abort_problem(400, err)

    def _save():
        from db.models.lootboard import LootboardSeason

        with db_session() as s:
            _require_superadmin(s, uid)
            _check_style(s, fields["style_id"])
            now = datetime.now()
            row = LootboardSeason(**fields, created_at=now, updated_at=now, updated_by=uid)
            s.add(row)
            s.commit()
            new_id = int(row.id)
            return new_id, _listing(s)

    new_id, listing = await asyncio.to_thread(_save)
    _audit(uid, "lootboard_season.create", f"lootboard_seasons.{new_id}", after=fields)
    return private_no_store(jsonify(listing)), 201


@lootboard_seasons_bp.put("/admin/lootboard-seasons/<int:season_id>")
async def admin_update_season(season_id: int):
    uid = current_user_id()
    changes = _clean(await json_body(), partial=True)
    if not changes:
        abort_problem(400, "Nothing to change")

    def _save():
        from db.models.lootboard import LootboardSeason

        with db_session() as s:
            _require_superadmin(s, uid)
            row = s.get(LootboardSeason, season_id)
            if row is None:
                abort_problem(404, "Season not found")
            before = _row_dict(row)
            merged = {**before, **changes}
            err = _sb().validate_window(merged["month"], merged["day"],
                                        merged["days_before"], merged["days_after"])
            if err:
                abort_problem(400, err)
            if "style_id" in changes:
                _check_style(s, changes["style_id"])
            for k, v in changes.items():
                setattr(row, k, v)
            row.updated_at = datetime.now()
            row.updated_by = uid
            s.commit()
            return before, _listing(s)

    before, listing = await asyncio.to_thread(_save)
    _audit(uid, "lootboard_season.update", f"lootboard_seasons.{season_id}", before=before, after=changes)
    return private_no_store(jsonify(listing))


@lootboard_seasons_bp.delete("/admin/lootboard-seasons/<int:season_id>")
async def admin_delete_season(season_id: int):
    uid = current_user_id()
    delete_style = request.args.get("delete_style") in ("1", "true")

    def _delete():
        from sqlalchemy import bindparam, text

        from db.models.lootboard import LootboardSeason, LootboardStyle

        sb = _sb()
        with db_session() as s:
            _require_superadmin(s, uid)
            row = s.get(LootboardSeason, season_id)
            if row is None:
                abort_problem(404, "Season not found")
            before = _row_dict(row)
            style = s.get(LootboardStyle, int(row.style_id))
            files = []
            if delete_style and style is not None:
                if not (style.local_url or "").startswith(sb.THEME_DIR):
                    abort_problem(409, "Standard style",
                                  "This is one of the standard board styles, so it stays in the "
                                  "picker. Remove the season without deleting the style.")
                others = s.query(LootboardSeason).filter(
                    LootboardSeason.style_id == style.id, LootboardSeason.id != season_id).count()
                if others:
                    abort_problem(409, "Style in use", "Another season uses this board style.")
                picked = s.execute(
                    text("SELECT COUNT(*) FROM group_configurations "
                         "WHERE config_key IN :keys AND config_value = :sid")
                    .bindparams(bindparam("keys", expanding=True)),
                    {"keys": list(_STYLE_CONFIG_KEYS), "sid": str(style.id)},
                ).scalar()
                if picked:
                    abort_problem(409, "Style in use",
                                  f"{picked} group(s) picked this style for their board, so it "
                                  "stays. Remove the season without deleting the style.")
                files = [style.local_url, os.path.join(_PREVIEW_DIR, f"{int(style.id)}.png")]
            s.delete(row)
            if files:
                s.flush()  # the season row references the style (FK): drop it first
                s.delete(style)
            s.commit()
            for path in files:
                try:
                    os.remove(path)
                except FileNotFoundError:
                    pass
            return before, bool(files), _listing(s)

    before, style_deleted, listing = await asyncio.to_thread(_delete)
    _audit(uid, "lootboard_season.delete", f"lootboard_seasons.{season_id}",
           before={**before, "style_deleted": style_deleted})
    return private_no_store(jsonify(listing))


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:40] or "board"


@lootboard_seasons_bp.post("/admin/lootboard-seasons/art")
async def admin_upload_season_art():
    """New seasonal art → a ``lootboards`` row, its background under
    lootboard/themes/seasonal/ and its picker preview. Resized to the board's
    1074x795; the aspect ratio must already match (within 2%)."""
    uid = current_user_id()
    form = await request.form
    files = await request.files
    upload = files.get("file")
    name = (form.get("name") or "").strip()
    if not name or len(name) > 64:
        abort_problem(422, "Name required", "Give the board a name (up to 64 characters).")
    if upload is None:
        abort_problem(422, "Invalid body", "A multipart 'file' field is required.")
    raw = upload.read()
    if not raw:
        abort_problem(422, "Empty file", "The uploaded image was empty.")
    if len(raw) > _ART_MAX_BYTES:
        abort_problem(422, "File too large", "Board art is capped at 8 MB.")

    from PIL import Image, UnidentifiedImageError

    sb = _sb()
    bw, bh = sb.BOARD_SIZE
    try:
        probe = Image.open(io.BytesIO(raw))
        if probe.format not in ("PNG", "JPEG", "WEBP"):
            raise ValueError(probe.format)
        probe.verify()
        im = Image.open(io.BytesIO(raw))
        im.load()
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError):
        abort_problem(422, "Unsupported image", "Upload a PNG, JPEG, or WebP image.")
    w, h = im.size
    if abs((w / h) / (bw / bh) - 1) > _ASPECT_TOLERANCE:
        abort_problem(422, "Wrong shape",
                      f"Board art must have the board's shape ({bw}x{bh}); this image is {w}x{h}.")
    if w < bw or h < bh:
        abort_problem(422, "Too small", f"Board art must be at least {bw}x{bh}; this image is {w}x{h}.")
    board = im.convert("RGBA").resize((bw, bh), Image.LANCZOS)
    buf = io.BytesIO()
    board.save(buf, format="PNG", optimize=True)
    png = buf.getvalue()

    def _save():
        from db.models.lootboard import LootboardStyle

        art_path = os.path.join(sb.THEME_DIR, f"{_slug(name)}-{uuid.uuid4().hex[:8]}.png")
        with db_session() as s:
            _require_superadmin(s, uid)
            now = datetime.now()
            style = LootboardStyle(name=name, category="default",
                                   description="A seasonal board.", local_url=art_path,
                                   date_added=now, date_updated=now)
            s.add(style)
            s.flush()
            preview = os.path.join(_PREVIEW_DIR, f"{int(style.id)}.png")
            written = []
            try:
                os.makedirs(sb.THEME_DIR, exist_ok=True)
                for path in (art_path, preview):
                    with open(path, "wb") as f:
                        f.write(png)
                    written.append(path)
                    os.chmod(path, 0o644)  # the lootboard generator runs as another user
                s.commit()
            except Exception:
                s.rollback()
                for path in written:
                    try:
                        os.remove(path)
                    except OSError:
                        pass
                raise
            return {"id": int(style.id), "name": style.name, "category": style.category,
                    "preview_url": f"{_IMG_BASE}/lootboards/{int(style.id)}.png"}

    style = await asyncio.to_thread(_save)
    _audit(uid, "lootboard_season.art", f"lootboards.{style['id']}",
           after={"name": name, "source": f"{w}x{h}"})
    return private_no_store(jsonify({"style": style})), 201
