"""Custom Discord embed templates (subscription-gated).

  GET    /api/v1/groups/{id}/embeds               (session + group admin)
  PUT    /api/v1/groups/{id}/embeds/{embed_type}  (group admin + custom_embeds entitlement)
  DELETE /api/v1/groups/{id}/embeds/{embed_type}  (session + group admin)

Templates live in ``group_embeds`` / ``group_embed_fields`` — the same tables
the notification service reads (``db/ops.py get_group_embed``). Group 1 is the
system template group: its rows are the defaults every non-subscribed group
falls back to, so GET returns both the group's custom template and the group-1
default per type. A type with no group-1 row (quest, death, diary, slayer) is
sent an embed built in code; GET returns that embed's template form
(``notification_defaults.BUILTIN_EMBEDS``) as the default instead, so the
editor starts from what the group receives rather than from a blank form.
DELETE reverts a type to the default and intentionally needs no entitlement (a
downgraded group must be able to clean up).

Each design also carries ``content``, the message text sent above the embed
(web140a): null keeps the built-in line, "" sends none. Every entry reports
``default_content``, the text null resolves to (the template group's when
staff set one, else ``services.notification_text.DEFAULT_CONTENT``), or null
for a type that sends no text (lb), and ``plain_default_content``, the line
sent instead when the group sends that type as plain text with no embed
(``notification_text.PLAIN_CONTENT``; the group's own text still wins).

The bot only *renders* a group's own rows when ``db.entitlements
.has_custom_embeds()`` passes, so a row saved here never leaks to Discord
without an active subscription — but PUT still requires the entitlement so the
editor can't be used ahead of purchase.
"""
from __future__ import annotations

import asyncio
import json
import re

from quart import Blueprint, jsonify

from db import AuditLog, GroupEmbed
from db.models import Field as EmbedField
from services import notification_text
from web_api.common import _rc, abort_problem, db_session, private_no_store
from web_api.deps import (
    assert_group_permission,
    assert_group_entitlement,
    assert_superadmin,
    current_user_id,
    json_body,
    load_user,
    manageable_guild_ids,
)

embeds_bp = Blueprint("v1_embeds", __name__)

TEMPLATE_GROUP_ID = 1

# Embed types the notification pipeline actually renders (see
# services/notification_service.py + the lootboard loop in bots/main.py).
EMBED_TYPES = (
    "drop", "clog", "pb", "ca", "pet", "pet_dupe", "level_up", "quest", "death", "diary",
    "slayer", "pvp_kill", "pvp_death", "lb",
)

# Types sent with another type's design when they have none of their own
# (NotificationService._pet_embed_template): a duplicate pet without a
# duplicate design is sent the pet design. The editor shows that design as the
# default, since it is what the group receives.
FALLBACK_EMBED_TYPES = {"pet_dupe": "pet"}

_HEX_COLOR = re.compile(r"^#[0-9a-fA-F]{6}$")

# Thumbnail/image values may contain {placeholder} tokens (e.g. {image_url},
# {video_url}, or .../icon/{item_id}.png) — utils/format.replace_placeholders
# substitutes them at send time, so they are exempt from the scheme check.
_PLACEHOLDER_TOKEN = re.compile(r"\{[a-z_]+\}")

# Column limits (db/models/embed.py) — Discord's own limits are looser except
# for title (256) and field counts, so the columns are the binding constraint.
_MAX_TITLE = 255
_MAX_DESCRIPTION = 1000
_MAX_URL = 200
_MAX_FIELDS = 25
_MAX_FIELD_NAME = 256
_MAX_FIELD_VALUE = 1024


def _serialize_embed(row: GroupEmbed) -> dict:
    fields = sorted(row.fields, key=lambda f: f.field_id)
    return {
        "embed_type": row.embed_type,
        "title": row.title or "",
        "url": row.url or None,
        "description": row.description or "",
        "color": row.color or None,
        "thumbnail": row.thumbnail or None,
        "image": row.image or None,
        "timestamp": bool(row.timestamp),
        "content": row.content,
        "fields": [
            {
                "name": f.field_name or "",
                "value": f.field_value or "",
                "inline": bool(f.inline),
            }
            for f in fields
        ],
    }


def _validate_embed_type(embed_type: str) -> None:
    if embed_type not in EMBED_TYPES:
        abort_problem(
            422,
            "Unknown embed type",
            f"'{embed_type}' is not a valid embed type. Valid types: {', '.join(EMBED_TYPES)}.",
        )


def _optional_url(body: dict, key: str) -> str | None:
    value = body.get(key)
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        abort_problem(422, "Invalid embed", f"'{key}' must be a string URL.")
    value = value.strip()
    if len(value) > _MAX_URL:
        abort_problem(422, "Invalid embed", f"'{key}' must be at most {_MAX_URL} characters.")
    if _PLACEHOLDER_TOKEN.search(value):
        return value
    if not value.lower().startswith(("http://", "https://")):
        abort_problem(
            422,
            "Invalid embed",
            f"'{key}' must be an http(s) URL or contain a placeholder like {{image_url}}.",
        )
    return value


def _validate_content(embed_type: str, body: dict) -> str | None:
    if embed_type not in notification_text.CONTENT_TYPES:
        return None
    try:
        return notification_text.validate_content(body.get("content"))
    except ValueError as exc:
        abort_problem(422, "Invalid message text", str(exc))


def _validate_body(body: dict, embed_type: str | None = None) -> dict:
    """Validate + normalize a PUT body into the stored shape."""
    title = body.get("title")
    if title is None:
        title = ""
    if not isinstance(title, str):
        abort_problem(422, "Invalid embed", "'title' must be a string.")
    title = title.strip()
    if len(title) > _MAX_TITLE:
        abort_problem(422, "Invalid embed", f"'title' must be at most {_MAX_TITLE} characters.")

    description = body.get("description") or ""
    if not isinstance(description, str):
        abort_problem(422, "Invalid embed", "'description' must be a string.")
    if len(description) > _MAX_DESCRIPTION:
        abort_problem(
            422, "Invalid embed", f"'description' must be at most {_MAX_DESCRIPTION} characters."
        )

    color = body.get("color")
    if color in (None, ""):
        color = None
    elif not isinstance(color, str) or not _HEX_COLOR.match(color):
        abort_problem(422, "Invalid embed", "'color' must be a hex color like #ffb83f.")

    timestamp = body.get("timestamp", False)
    if not isinstance(timestamp, bool):
        abort_problem(422, "Invalid embed", "'timestamp' must be a boolean.")

    raw_fields = body.get("fields") or []
    if not isinstance(raw_fields, list):
        abort_problem(422, "Invalid embed", "'fields' must be an array.")
    if len(raw_fields) > _MAX_FIELDS:
        abort_problem(422, "Invalid embed", f"At most {_MAX_FIELDS} fields are allowed.")
    fields = []
    for i, f in enumerate(raw_fields):
        if not isinstance(f, dict):
            abort_problem(422, "Invalid embed", f"Field #{i + 1} must be an object.")
        name = f.get("name")
        value = f.get("value")
        inline = f.get("inline", True)
        if not isinstance(name, str) or not name.strip():
            abort_problem(422, "Invalid embed", f"Field #{i + 1} needs a non-empty 'name'.")
        if not isinstance(value, str) or not value.strip():
            abort_problem(422, "Invalid embed", f"Field #{i + 1} needs a non-empty 'value'.")
        if len(name) > _MAX_FIELD_NAME:
            abort_problem(
                422, "Invalid embed",
                f"Field #{i + 1} name must be at most {_MAX_FIELD_NAME} characters.",
            )
        if len(value) > _MAX_FIELD_VALUE:
            abort_problem(
                422, "Invalid embed",
                f"Field #{i + 1} value must be at most {_MAX_FIELD_VALUE} characters.",
            )
        if not isinstance(inline, bool):
            abort_problem(422, "Invalid embed", f"Field #{i + 1} 'inline' must be a boolean.")
        fields.append({"name": name.strip(), "value": value, "inline": inline})

    # Discord sends an embed without a title — the shipped combat achievement
    # default has none — but not one with nothing to say.
    if not title and not description.strip() and not fields:
        abort_problem(
            422, "Invalid embed",
            "An embed needs a title, a description or at least one field.",
        )

    return {
        "title": title,
        # Discord renders titles as plain text; `url` is the only way to make
        # one clickable (a markdown link in `title` shows its raw brackets).
        "url": _optional_url(body, "url"),
        "description": description,
        "color": color,
        "thumbnail": _optional_url(body, "thumbnail"),
        "image": _optional_url(body, "image"),
        "timestamp": timestamp,
        "fields": fields,
        "content": _validate_content(embed_type, body) if embed_type else None,
    }


def _builtin_default(embed_type: str) -> dict | None:
    """The template form of a code-built default embed, or None for a type
    that has none. Imported here, not at module level: notification_defaults
    imports this module."""
    from web_api.routes.notification_defaults import BUILTIN_EMBEDS

    builtin = BUILTIN_EMBEDS.get(embed_type)
    return json.loads(json.dumps(builtin)) if builtin else None


def _default_content(default_rows: list[GroupEmbed], embed_type: str) -> str | None:
    """The message text a design with no text of its own is sent with."""
    if embed_type not in notification_text.CONTENT_TYPES:
        return None
    if default_rows and default_rows[0].content is not None:
        return default_rows[0].content
    return notification_text.DEFAULT_CONTENT[embed_type]


def _plain_default_content(embed_type: str) -> str | None:
    """The built-in line a plain-text notification of this type is sent with."""
    candidates = notification_text.PLAIN_CONTENT.get(embed_type)
    return candidates[0] if candidates else None


def _load_rows(s, group_id: int, embed_type: str) -> list[GroupEmbed]:
    return (
        s.query(GroupEmbed)
        .filter(GroupEmbed.group_id == group_id, GroupEmbed.embed_type == embed_type)
        .order_by(GroupEmbed.embed_id)
        .all()
    )


def _store_embed(s, group_id: int, embed_type: str, data: dict):
    """Write validated ``data`` as the group's one template for ``embed_type``.

    Returns ``(before, row)``: the serialized template it replaced (None when
    there was none) and the stored row, flushed so its fields have ids. The
    caller audits and commits. Shared with the staff defaults editor
    (routes/notification_defaults.py), which writes group 1's rows.
    """
    rows = _load_rows(s, group_id, embed_type)
    before = _serialize_embed(rows[0]) if rows else None

    # One template per (group, type): keep the first row, drop strays
    # (legacy XF editor bug left duplicates for some groups).
    for stray in rows[1:]:
        s.delete(stray)
    row = rows[0] if rows else None
    if row is None:
        row = GroupEmbed(group_id=group_id, embed_type=embed_type)
        s.add(row)

    row.title = data["title"]
    row.url = data["url"]
    row.description = data["description"]
    row.color = data["color"]
    row.thumbnail = data["thumbnail"]
    row.image = data["image"]
    row.timestamp = data["timestamp"]
    row.content = data.get("content")
    row.fields.clear()
    for f in data["fields"]:
        row.fields.append(
            EmbedField(field_name=f["name"], field_value=f["value"], inline=f["inline"])
        )
    # Assign PKs to the new field rows; _serialize_embed sorts on field_id.
    s.flush()
    return before, row


def _assert_can_edit_templates(s, user_id: int, group_id: int, user) -> None:
    """Group 1 is the system default set — only site staff may touch it."""
    if group_id == TEMPLATE_GROUP_ID:
        assert_superadmin(user)
    else:
        assert_group_permission(s, user_id, group_id, "settings.edit", manageable_guild_ids(user_id), user=user)


@embeds_bp.get("/groups/<int:group_id>/embeds")
async def list_group_embeds(group_id: int):
    user_id = current_user_id()

    def _load():
        with db_session() as s:
            user = load_user(s, user_id)
            assert_group_permission(s, user_id, group_id, "settings.edit", manageable_guild_ids(user_id), user=user)

            out = []
            sent_designs = {}
            for embed_type in EMBED_TYPES:
                custom_rows = _load_rows(s, group_id, embed_type)
                default_rows = (
                    _load_rows(s, TEMPLATE_GROUP_ID, embed_type)
                    if group_id != TEMPLATE_GROUP_ID
                    else custom_rows
                )
                custom = (
                    _serialize_embed(custom_rows[0])
                    if custom_rows and group_id != TEMPLATE_GROUP_ID
                    else None
                )
                base = sent_designs.get(FALLBACK_EMBED_TYPES.get(embed_type))
                if base is not None and (base["own"] or not default_rows):
                    # The group's own base design, or the default base design
                    # when there is no default for this type: what is sent.
                    default = dict(base["design"], embed_type=embed_type)
                elif default_rows:
                    default = _serialize_embed(default_rows[0])
                else:
                    default = _builtin_default(embed_type)
                # Base types are listed before the types that fall back to them.
                sent_designs[embed_type] = {
                    "design": custom or default,
                    "own": custom is not None,
                } if (custom or default) else None
                out.append({
                    "embed_type": embed_type,
                    "custom": custom,
                    "default": default,
                    "default_content": _default_content(default_rows, embed_type),
                    "plain_default_content": _plain_default_content(embed_type),
                })
            return {"embeds": out}

    payload = await asyncio.to_thread(_load)
    return private_no_store(jsonify(payload))


@embeds_bp.put("/groups/<int:group_id>/embeds/<embed_type>")
async def put_group_embed(group_id: int, embed_type: str):
    user_id = current_user_id()
    _validate_embed_type(embed_type)
    body = await json_body()
    data = _validate_body(body, embed_type)

    def _apply():
        with db_session() as s:
            user = load_user(s, user_id)
            _assert_can_edit_templates(s, user_id, group_id, user)
            if group_id != TEMPLATE_GROUP_ID:
                assert_group_entitlement(
                    s,
                    user_id,
                    group_id,
                    "custom_embeds",
                    manage_guild_ids=manageable_guild_ids(user_id),
                    user=user, permission="settings.edit")

            before, row = _store_embed(s, group_id, embed_type, data)

            s.add(
                AuditLog(
                    actor_user_id=user_id,
                    group_id=group_id,
                    action="embeds.update",
                    target=f"group_embeds.{embed_type}",
                    before=json.dumps(before) if before else None,
                    after=json.dumps(_serialize_embed(row)),
                )
            )
            s.commit()
            return _serialize_embed(row)

    saved = await asyncio.to_thread(_apply)
    return private_no_store(jsonify({"ok": True, "embed": saved}))


@embeds_bp.delete("/groups/<int:group_id>/embeds/<embed_type>")
async def delete_group_embed(group_id: int, embed_type: str):
    user_id = current_user_id()
    _validate_embed_type(embed_type)
    if group_id == TEMPLATE_GROUP_ID:
        abort_problem(
            422,
            "Cannot delete defaults",
            "The template group's embeds are the system defaults; edit them instead.",
        )

    def _apply():
        with db_session() as s:
            user = load_user(s, user_id)
            assert_group_permission(s, user_id, group_id, "settings.edit", manageable_guild_ids(user_id), user=user)

            rows = _load_rows(s, group_id, embed_type)
            if not rows:
                return False
            before = _serialize_embed(rows[0])
            for row in rows:
                s.delete(row)
            s.add(
                AuditLog(
                    actor_user_id=user_id,
                    group_id=group_id,
                    action="embeds.reset",
                    target=f"group_embeds.{embed_type}",
                    before=json.dumps(before),
                    after=None,
                )
            )
            s.commit()
            return True

    await asyncio.to_thread(_apply)
    return private_no_store(jsonify({"ok": True}))


@embeds_bp.post("/groups/<int:group_id>/embeds/<embed_type>/test")
async def send_test_embed(group_id: int, embed_type: str):
    """Post a sample of this notification to the group's Discord (suggestion #292).

    Uses the SAVED design: the row goes through the real sender, so what lands
    is exactly what a member's drop would look like (combined posts included).
    Only queues the row; the core bot sends it within a few seconds.
    """
    user_id = current_user_id()
    _validate_embed_type(embed_type)
    if group_id == TEMPLATE_GROUP_ID:
        abort_problem(422, "Not a clan", "The site-wide defaults have no Discord channel to test in.")

    from services.test_notifications import COOLDOWN_SECONDS, TESTABLE_TYPES, queue_test

    if embed_type not in TESTABLE_TYPES:
        abort_problem(422, "No test for this type",
                      "A test message is not available for this notification type.")

    def _apply():
        with db_session() as s:
            user = load_user(s, user_id)
            assert_group_permission(s, user_id, group_id, "settings.edit",
                                    manageable_guild_ids(user_id), user=user)
            conn = _rc()
            if conn is not None:
                try:
                    key = f"embed_test:{group_id}"
                    if not conn.set(key, "1", nx=True, ex=COOLDOWN_SECONDS):
                        return {"ok": False, "reason": "cooldown",
                                "retry_after": max(int(conn.ttl(key) or 0), 1)}
                except Exception:
                    pass
            requested_by = str(getattr(user, "username", "") or "").strip()
            result = queue_test(s, group_id=group_id, embed_type=embed_type,
                                user_id=user_id, requested_by=requested_by)
            if not result.get("ok") and conn is not None:
                try:
                    conn.delete(f"embed_test:{group_id}")  # nothing sent: no cooldown
                except Exception:
                    pass
            return result

    result = await asyncio.to_thread(_apply)
    reason = result.get("reason")
    if reason == "cooldown":
        abort_problem(429, "Slow down",
                      f"A test was just sent. Try again in {result.get('retry_after')} seconds.")
    if reason == "no_channel":
        abort_problem(422, "No channel set",
                      "Set a Discord channel for this notification type first.")
    if reason == "no_player":
        abort_problem(422, "No account to use",
                      "Claim your in-game name first; the test is posted as your account.")
    if reason == "no_sample":
        abort_problem(422, "No test for this type",
                      "A test message is not available for this notification type right now.")
    return private_no_store(jsonify({"ok": True, "combined": bool(result.get("combined")),
                                     "player_name": result.get("player_name")}))
