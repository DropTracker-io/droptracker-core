"""Drawn banners for Skill/Boss of the Week events (suggestion #312).

    GET    /events/{id}/banner/template   the clan's own banner, if it has one
    PUT    /events/{id}/banner/template   save it (multipart: file?, side, show_name)
    DELETE /events/{id}/banner/template
    POST   /events/{id}/banner/draw       {style: "plain"|"template", last?, npcs?, skill?}

``draw`` makes the picture, stores it like an upload and sets it as the event's
banner. ``last`` is the previous answer's ``variant``, so asking again gives
another look. ``npcs``/``skill`` draw an unsaved choice from the form. The
template belongs to the event's clan and is shared by all its events."""
from __future__ import annotations

import asyncio
import json
import uuid

from quart import Blueprint, jsonify, request

from db import AuditLog
from web_api.common import abort_problem, db_session, private_no_store
from web_api.deps import current_user_id, json_body
from web_api.routes.event_discord import _set_banner
from web_api.routes.events import _assert_event_admin, _bump, _load_event_or_404

event_banners_bp = Blueprint("v1_event_banners", __name__)


async def _store(data: bytes, key: str) -> str:
    try:
        from utils.b2_storage import upload_bytes
        from web_api.routes.submissions import B2_CDN_BASE_URL

        await upload_bytes(data, key, "image/jpeg")
        return f"{B2_CDN_BASE_URL.rstrip('/')}/{key}"
    except Exception:
        abort_problem(502, "Upload service unavailable",
                      "The picture couldn't be stored. Please try again.")


def _admin_event(s, user_id: int, event_id: int, *, needs_clan: bool = False):
    ev = _load_event_or_404(s, event_id)
    _assert_event_admin(s, user_id, ev)
    if needs_clan and not ev.group_id:
        abort_problem(409, "No clan", "Only a clan's events can keep a banner of its own.")
    return ev


@event_banners_bp.get("/events/<int:event_id>/banner/template")
async def get_banner_template(event_id: int):
    user_id = current_user_id()

    def _load():
        from services.race_banners import load_template

        with db_session() as s:
            return {"template": load_template(s, _admin_event(s, user_id, event_id).group_id)}

    return private_no_store(jsonify(await asyncio.to_thread(_load)))


@event_banners_bp.put("/events/<int:event_id>/banner/template")
async def put_banner_template(event_id: int):
    user_id = current_user_id()
    form = await request.form
    upload = (await request.files).get("file")
    raw = upload.read() if upload is not None else None

    def _check():
        from services.race_banners import load_template

        with db_session() as s:
            ev = _admin_event(s, user_id, event_id, needs_clan=True)
            return ev.group_id, load_template(s, ev.group_id)

    group_id, current = await asyncio.to_thread(_check)
    if raw is None and current is None:
        abort_problem(422, "Picture needed", "Choose the picture to use as your clan's banner.")
    url = current["url"] if current else None
    if raw is not None:
        from utils.event_banner import BannerError, make_banner

        try:
            data = await asyncio.to_thread(make_banner, raw)
        except BannerError as e:
            abort_problem(422, "Picture not usable", str(e))
        url = await _store(data, f"dt_uploads/banners/template-{group_id}-{uuid.uuid4().hex[:12]}.jpg")

    def _save():
        from services.race_banners import clean_template, save_template

        template = clean_template({"url": url, "side": form.get("side"),
                                   "show_name": form.get("show_name") != "false"})
        with db_session() as s:
            _admin_event(s, user_id, event_id, needs_clan=True)
            save_template(s, group_id, template)
            s.add(AuditLog(actor_user_id=user_id, group_id=group_id, event_id=event_id,
                           action="event.banner.template", target=f"groups.{group_id}",
                           before=json.dumps(current), after=json.dumps(template)))
            s.commit()
        return {"template": template}

    return private_no_store(jsonify(await asyncio.to_thread(_save)))


@event_banners_bp.delete("/events/<int:event_id>/banner/template")
async def delete_banner_template(event_id: int):
    user_id = current_user_id()

    def _clear():
        from services.race_banners import load_template, save_template

        with db_session() as s:
            ev = _admin_event(s, user_id, event_id, needs_clan=True)
            before = load_template(s, ev.group_id)
            save_template(s, ev.group_id, None)
            s.add(AuditLog(actor_user_id=user_id, group_id=ev.group_id, event_id=event_id,
                           action="event.banner.template", target=f"groups.{ev.group_id}",
                           before=json.dumps(before), after=None))
            s.commit()
        return {"template": None}

    return private_no_store(jsonify(await asyncio.to_thread(_clear)))


def _unsaved(body: dict) -> dict:
    """The race picked in the form but not saved yet, as a config."""
    npcs, skill = body.get("npcs"), body.get("skill")
    if isinstance(npcs, list) and npcs:
        from web_api.routes.npc_source_aliases import expand_source_names

        names = [r for n in npcs[:10] if isinstance(n, str) for r in expand_source_names(n[:80])]
        return {"metric_kind": "boss", "npcs": list(dict.fromkeys(names))}
    if isinstance(skill, str) and skill.strip():
        from utils.wiseoldman import wom_skill_metric

        if wom_skill_metric(skill.strip().lower()):
            return {"metric_kind": "skill", "skill": skill.strip().lower()}
    return {}


@event_banners_bp.post("/events/<int:event_id>/banner/draw")
async def draw_event_banner(event_id: int):
    user_id = current_user_id()
    body = await json_body()
    style = body.get("style") or "plain"
    if style not in ("plain", "template"):
        abort_problem(422, "Invalid style", "'style' must be 'plain' or 'template'.")

    def _draw():
        from services.competition_setup import competition_task
        from services.race_banners import (fetch_background, load_template,
                                           race_pictures, race_words)
        from utils.race_banner import draw_banner, fill_template, pick_variant

        with db_session() as s:
            ev = _admin_event(s, user_id, event_id)
            if ev.kind not in ("sotw", "botw"):
                abort_problem(422, "Not a race", "Only a Skill or Boss of the Week can have one made.")
            config = _unsaved(body)
            if not config:
                task = competition_task(s, ev.id)
                try:
                    config = json.loads(task.config) if task is not None and task.config else {}
                except (TypeError, ValueError):
                    config = {}
            words = race_words(config)
            if words is None:
                abort_problem(422, "Nothing picked yet", "Pick the boss or skill first.")
            template = load_template(s, ev.group_id) if style == "template" else None
            if style == "template" and template is None:
                abort_problem(409, "No clan banner", "Upload your clan's own banner first.")
            pictures = race_pictures(s, config)
        if template is not None:
            background = fetch_background(template["url"])
            if background is None:
                abort_problem(502, "Picture unavailable",
                              "Your clan's banner couldn't be read. Please try again.")
            return fill_template(background, *words, pictures, template["side"],
                                 template["show_name"]), None
        variant = pick_variant(body.get("last"))
        return draw_banner(*words, pictures, variant), variant

    data, variant = await asyncio.to_thread(_draw)
    url = await _store(data, f"dt_uploads/banners/{event_id}-{uuid.uuid4().hex[:12]}.jpg")
    payload = await asyncio.to_thread(_set_banner, event_id, user_id, url)
    _bump(event_id)
    return private_no_store(jsonify({**payload, "variant": variant}))
