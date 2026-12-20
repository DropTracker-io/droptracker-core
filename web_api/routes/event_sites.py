"""Event sites (web186a): an event's own address on ``{sub}.SITES_DOMAIN``.

Builder (session; host-group admin or event manager, see
``web_api/event_sites.assert_site_admin``):

  GET    /api/v1/events/{id}/site          address, limits, whether it can be claimed
  POST   /api/v1/events/{id}/site/claim    claim an address (+ hosted-content ToS);
                                           seeds the page layout from a template
  DELETE /api/v1/events/{id}/site          release the address (no entitlement needed)

The pages themselves are the event's page layout (scope "event"), edited and
published through ``routes/page_layouts.py`` at
``/api/v1/events/{id}/page-layout/...``. Publishing it is what puts the site up.

Public (anonymous, called by the Next BFF on the tenant host):

  GET    /api/v1/sites/{sub}/event-layout  the published layout for an event address

``GET /api/v1/sites/resolve`` (routes/sites.py) answers for event addresses
too, with ``kind: "event"``.
"""
from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime

from quart import Blueprint, jsonify

from db import AuditLog
from db.models import GroupSite, PageLayout
from web_api import event_sites as es
from web_api.common import abort_problem, db_session, private_no_store, with_cache_headers
from web_api.deps import current_user_id, is_superadmin, json_body, load_user
from web_api.page_layouts_shared import validate_layout
from web_api.sites_shared import subdomain_error

event_sites_bp = Blueprint("v1_event_sites", __name__)

# Must match routes/sites.py TOS_VERSION: one hosted-content agreement covers
# both kinds of address.
TOS_VERSION = "2026-08-07"


def _audit(s, user_id, group_id, event_id, action: str, target: str, after=None) -> None:
    s.add(
        AuditLog(
            actor_user_id=user_id,
            group_id=group_id,
            event_id=event_id,
            action=action,
            target=target,
            after=json.dumps(after) if after is not None else None,
        )
    )


def _state(s, user, ev, site) -> dict:
    """Builder state: the address (if any), the limits, and why a claim would
    be refused, so the page can say so before anyone types an address."""
    gid = es.host_group_id(ev)
    live = site is not None and site.released_at is None
    limit = es.live_limit(s, gid)
    used = 0 if es.is_global(ev) else es.live_count(s, gid, exclude_event_id=ev.id)
    blocked = None
    if not live:
        # Global events are staff-run (the route already demands a superadmin),
        # so the pilot flag and the plan perk don't apply to them.
        if es.is_global(ev):
            if (getattr(ev, "visibility", None) or "public") == "private":
                blocked = "private"
        elif not es.pilot_enabled(s, user, gid):
            blocked = "pilot"
        elif not is_superadmin(user) and not es.has_entitlement(s, gid):
            blocked = "entitlement"
        elif not es.is_global(ev) and not is_superadmin(user) and used >= limit:
            blocked = "limit"
        elif (getattr(ev, "visibility", None) or "public") == "private":
            blocked = "private"
    return {
        "event": {
            "id": ev.id,
            "name": ev.name,
            "kind": ev.kind,
            "status": ev.status,
            "group_id": ev.group_id,
            "ends_at": ev.ends_at.isoformat() if ev.ends_at else None,
        },
        "site": es.site_view(site) if live else None,
        "sites_domain": (os.getenv("SITES_DOMAIN") or "").strip(),
        "limit": {"used": used, "max": limit, "global_event": es.is_global(ev)},
        "can_claim": not live and blocked is None,
        "blocked_reason": blocked,
        "tos_version": TOS_VERSION,
    }


@event_sites_bp.get("/events/<int:event_id>/site")
async def get_event_site(event_id: int):
    user_id = current_user_id()

    def _run():
        with db_session() as s:
            ev = es.load_event(s, event_id)
            es.assert_site_admin(s, user_id, ev)
            return _state(s, load_user(s, user_id), ev, es.load_site(s, event_id))

    return private_no_store(jsonify(await asyncio.to_thread(_run)))


@event_sites_bp.post("/events/<int:event_id>/site/claim")
async def claim_event_site(event_id: int):
    user_id = current_user_id()
    body = await json_body()
    sub = str(body.get("subdomain") or "").strip().lower()
    if not body.get("accept_tos"):
        abort_problem(422, "Terms required", "Accept the hosted-content terms to claim an address.")
    err = subdomain_error(sub)
    if err:
        abort_problem(422, "Invalid address", err)

    def _run():
        with db_session() as s:
            ev = es.load_event(s, event_id)
            gid = es.assert_site_admin(s, user_id, ev)
            user = load_user(s, user_id)
            existing = es.load_site(s, event_id)
            if existing is not None and existing.released_at is None:
                abort_problem(409, "Already claimed",
                              f"This event already has {existing.subdomain}.")
            state = _state(s, user, ev, existing)
            reason = state["blocked_reason"]
            if reason == "pilot":
                abort_problem(403, "Not available yet",
                              "Event sites are in a pilot and not open to this group yet.",
                              extra={"code": "event_sites_pilot"})
            if reason == "entitlement":
                abort_problem(403, "Not on this plan", "This group's plan doesn't include event sites.",
                              extra={"code": "entitlement_required"})
            if reason == "limit":
                lim = state["limit"]["max"]
                abort_problem(
                    409, "Event site limit reached",
                    f"This group already has {lim} live event site{'s' if lim != 1 else ''}. "
                    "Release one, or upgrade for more.",
                    extra={"code": "event_site_limit"},
                )
            if reason == "private":
                abort_problem(409, "Private event",
                              "Private events can't have a public site. Make the event public first.")
            taken = s.query(GroupSite).filter(GroupSite.subdomain == sub).first()
            if taken is not None and taken is not existing:
                held = taken.released_at is not None
                abort_problem(409, "Address taken",
                              f"'{sub}' is {'recently used and held' if held else 'already claimed'}. "
                              "Try another.")
            now = datetime.utcnow()
            if existing is not None:
                # Re-claiming after a release: the event keeps its one row
                # (uq_group_sites_event) and its saved layout.
                site = existing
                site.subdomain = sub
                site.released_at = None
                site.published = False
                site.group_id = gid
            else:
                site = GroupSite(
                    group_id=gid,
                    event_id=ev.id,
                    subdomain=sub,
                    mode=es.SITE_MODE,
                    theme_key="dusk",
                    published=False,
                    created_at=now,
                    updated_at=now,
                )
                s.add(site)
            site.tos_version = TOS_VERSION
            site.tos_accepted_at = now
            site.tos_user_id = user_id
            site.expires_at = es.expiry_for(ev)
            layout = s.query(PageLayout).filter(
                PageLayout.scope == "event", PageLayout.subject_id == ev.id
            ).first()
            if layout is None:
                seeded = validate_layout(es.template_for(ev), "event")
                s.add(PageLayout(
                    scope="event",
                    subject_id=ev.id,
                    draft_json=json.dumps(seeded, separators=(",", ":")),
                    updated_by_user_id=user_id,
                    created_at=now,
                    updated_at=now,
                ))
            _audit(s, user_id, gid, ev.id, "event_site.claim", f"group_sites.{sub}",
                   after={"subdomain": sub, "tos_version": TOS_VERSION})
            s.commit()
            return _state(s, user, ev, site)

    return private_no_store(jsonify(await asyncio.to_thread(_run)))


@event_sites_bp.delete("/events/<int:event_id>/site")
async def release_event_site(event_id: int):
    """Release the address now. The name stays held (forwarding to the event
    page) until the hold ends; the layout is kept for a later re-claim. Needs
    no entitlement, so a downgraded group can always clean up."""
    user_id = current_user_id()

    def _run():
        with db_session() as s:
            ev = es.load_event(s, event_id)
            gid = es.assert_site_admin(s, user_id, ev)
            site = es.load_site(s, event_id)
            if site is not None and site.released_at is None:
                site.released_at = datetime.utcnow()
                site.published = False
                _audit(s, user_id, gid, ev.id, "event_site.release", f"group_sites.{site.subdomain}")
                s.commit()
            return _state(s, load_user(s, user_id), ev, site)

    return private_no_store(jsonify(await asyncio.to_thread(_run)))


@event_sites_bp.get("/sites/<sub>/event-layout")
async def event_site_layout(sub: str):
    sub = sub.strip().lower()
    if subdomain_error(sub):
        abort_problem(404, "No such site", "Unknown site.")

    def _run():
        with db_session() as s:
            site = s.query(GroupSite).filter(GroupSite.subdomain == sub).first()
            if site is None or not site.event_id:
                abort_problem(404, "No such site", "Unknown site.")
            payload, _age = es.resolve_payload(s, site)
            if payload.get("status") != "ok" or payload.get("mode") != es.SITE_MODE:
                abort_problem(404, "Unavailable", "This site is not available.")
            row = s.query(PageLayout).filter(
                PageLayout.scope == "event", PageLayout.subject_id == site.event_id
            ).first()
            layout = None
            if row is not None and row.published_json:
                try:
                    layout = json.loads(row.published_json)
                except ValueError:
                    layout = None
            return {"event_id": site.event_id, "layout": layout}

    payload = await asyncio.to_thread(_run)
    return with_cache_headers(jsonify(payload), max_age=30)
