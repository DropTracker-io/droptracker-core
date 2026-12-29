"""Event sites (web186a): helpers shared by routes/event_sites.py (claim,
release, builder state), routes/page_layouts.py (the "event" layout scope)
and routes/sites.py (resolving an event address).

An event site is a ``group_sites`` row with ``event_id`` set. Its pages are
the event's ``page_layouts`` row (scope "event"); publishing that layout is
what puts the site up. The host group owns the address: ``group_id`` is the
event's group, or ``GLOBAL_HOST_GROUP_ID`` for a global event.

Rules (spec: "Event sites on osrs.site"):

* Only the host group's admins and event managers edit an event site, also
  for clan-vs-clan events (opponents do not). Global and staff-hosted events:
  superadmins.
* The ``event_site`` entitlement gates claiming and serving; the number of
  live sites per group is ``event_sites_max_live`` (1 free, 5 on paid tiers).
  Global events count against no limit and skip the perk and pilot checks
  (only superadmins can manage them).
* Live = claimed and not released. An address is released 30 days after the
  event ends (``expires_at``) or when an admin releases it; the name stays
  held for ``NAME_HOLD_DAYS`` more, during which it forwards to the event's
  droptracker.io page.
* While pilot-gated, claiming also needs the ``event_sites`` feature flag for
  the host group.
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta
from typing import Optional

from web_api.common import abort_problem
from web_api.deps import (
    assert_event_editor,
    assert_superadmin,
    is_superadmin,
    load_user,
    manageable_guild_ids,
)

ENTITLEMENT = "event_site"
LIMIT_ENTITLEMENT = "event_sites_max_live"
FEATURE_FLAG = "event_sites"
# Global events (group_id NULL) keep their per-event rows under template
# group 1, as event message layouts do (routes/event_layouts.py).
GLOBAL_HOST_GROUP_ID = 1
SITE_MODE = "event"
POST_EVENT_DAYS = 30
NAME_HOLD_DAYS = 30


def host_group_id(ev) -> int:
    return int(ev.group_id) if getattr(ev, "group_id", None) else GLOBAL_HOST_GROUP_ID


def is_global(ev) -> bool:
    return not getattr(ev, "group_id", None)


def event_page_url(event_id: int) -> str:
    base = (os.getenv("WEB_SITE_URL") or "https://www.droptracker.io/").rstrip("/")
    return f"{base}/events/{int(event_id)}"


def site_url(subdomain: str) -> str:
    domain = (os.getenv("SITES_DOMAIN") or "").strip()
    return f"https://{subdomain}.{domain}/" if domain else ""


# --- who may manage ---------------------------------------------------------


def assert_site_admin(s, user_id: int, ev) -> int:
    """Abort unless the caller may manage this event's site; returns the
    host group id. Host group only: unlike event setup, the opponent clans of
    a clan-vs-clan event do not co-manage the site."""
    user = load_user(s, user_id)
    if is_global(ev):
        assert_superadmin(user)
        return GLOBAL_HOST_GROUP_ID
    assert_event_editor(
        s, user_id, int(ev.group_id), manage_guild_ids=manageable_guild_ids(user_id), user=user
    )
    return int(ev.group_id)


def load_event(s, event_id: int):
    from db.models import Event

    ev = s.query(Event).filter(Event.id == event_id).first()
    if ev is None:
        abort_problem(404, "Event not found", f"No event {event_id}.")
    return ev


def load_site(s, event_id: int):
    """The event's address row, released or not."""
    from db.models import GroupSite

    return s.query(GroupSite).filter(GroupSite.event_id == event_id).first()


# --- entitlement and limits -------------------------------------------------


def _entitlements(s, group_id: int) -> dict:
    from web_api.entitlements import resolve_group_entitlements

    return resolve_group_entitlements(s, group_id) or {}


def has_entitlement(s, group_id: int) -> bool:
    return bool(_entitlements(s, group_id).get(ENTITLEMENT))


def live_limit(s, group_id: int) -> int:
    try:
        return max(0, int(_entitlements(s, group_id).get(LIMIT_ENTITLEMENT, 1)))
    except (TypeError, ValueError):
        return 1


def live_count(s, group_id: int, *, exclude_event_id: Optional[int] = None) -> int:
    """Live event sites a group holds. Global events' sites never count."""
    from db.models import GroupSite

    q = s.query(GroupSite).filter(
        GroupSite.group_id == group_id,
        GroupSite.event_id.isnot(None),
        GroupSite.released_at.is_(None),
    )
    if exclude_event_id is not None:
        q = q.filter(GroupSite.event_id != exclude_event_id)
    from db.models import Event

    q = q.join(Event, Event.id == GroupSite.event_id).filter(Event.group_id.isnot(None))
    return q.count()


def pilot_enabled(s, user, group_id: int) -> bool:
    """The rollout gate. Fails closed: a flag outage keeps claiming shut, never
    open (already-claimed sites keep serving)."""
    try:
        from services import feature_flags

        return bool(
            feature_flags.is_enabled(
                FEATURE_FLAG,
                user_id=getattr(user, "user_id", None),
                group_ids=[int(group_id)],
                is_staff=bool(is_superadmin(user)),
                session=s,
            )
        )
    except Exception:
        return False


def expiry_for(ev) -> Optional[datetime]:
    ends = getattr(ev, "ends_at", None)
    return ends + timedelta(days=POST_EVENT_DAYS) if ends else None


# --- templates ----------------------------------------------------------------
# The layout a new event site starts from, by event kind. Everything here is
# a real block with live data, so a site is worth publishing before anyone
# edits it.


def _block(bid: str, btype: str, **props) -> dict:
    return {"id": bid, "type": btype, **props}


def template_for(ev) -> dict:
    kind = (getattr(ev, "kind", None) or "standard").lower()
    mode = (getattr(ev, "mode", None) or "").lower()
    # Loot sweep's board is its item matrix: the most useful thing it has,
    # and the only place visitors see what counts before the start.
    has_board = bool(getattr(ev, "has_bingo", False)) or kind in (
        "bingo", "board_game", "conquest", "loot_sweep",
    )
    blocks = [_block("hero", "event_hero"), _block("glance", "event_stats")]
    # Races between players read best as a player leaderboard; anything
    # fought between teams or clans as team standings.
    if kind in ("sotw", "botw", "loot_sweep", "loot_rush", "luck_ladder") and mode != "clan_vs_clan":
        blocks.append(_block("leaderboard", "event_leaderboard", limit=25))
    else:
        blocks.append(_block("standings", "event_team_standings"))
    if has_board:
        blocks.append(_block("board", "event_board"))
    blocks.append(_block("feed", "event_feed", width="two_thirds"))
    # The header already shows the description.
    blocks.append(_block("rules", "event_rules", width="third", show_description=False))
    blocks.append(_block("signup", "event_signup"))
    return {
        "version": 1,
        "theme": {"preset": "dusk", "background": "stone", "header_style": "standard"},
        "blocks": blocks,
    }


# --- serialization ----------------------------------------------------------


def site_view(site) -> Optional[dict]:
    if site is None:
        return None
    return {
        "site_id": site.site_id,
        "subdomain": site.subdomain,
        "site_url": site_url(site.subdomain),
        "published": bool(site.published),
        "needs_review": bool(site.needs_review),
        "suspended": site.suspended_at is not None,
        "suspend_reason": site.suspend_reason,
        "archived": site.archived_at is not None,
        "released": site.released_at is not None,
        "expires_at": site.expires_at.isoformat() if site.expires_at else None,
        "released_at": site.released_at.isoformat() if site.released_at else None,
        "created_at": site.created_at.isoformat() if site.created_at else None,
    }


def resolve_payload(s, site) -> tuple[dict, int]:
    """(payload, max_age) for GET /sites/resolve on an event address."""
    from db.models import Group

    from db.entitlements import group_has_entitlement

    ev = None
    if site.event_id:
        from db.models import Event

        ev = s.query(Event).filter(Event.id == site.event_id).first()
    base = {"subdomain": site.subdomain, "kind": "event", "event_id": site.event_id}
    if site.suspended_at is not None:
        return {**base, "status": "suspended", "group_id": None}, 30
    if ev is None:
        return {**base, "status": "unavailable", "group_id": None}, 30
    if site.released_at is not None:
        # Name hold: forward to the event's own page, as a redirect site.
        return {
            **base,
            "status": "ok",
            "mode": "redirect",
            "redirect_target": event_page_url(ev.id),
            "group_id": site.group_id,
        }, 60
    private = (getattr(ev, "visibility", None) or "public") == "private"
    # A global event is staff-run: its row sits under the template group,
    # which holds no plan, so the perk check is the host group's only.
    glob = is_global(ev)
    if (
        private
        or not site.published
        or (not glob and not group_has_entitlement(site.group_id, ENTITLEMENT))
    ):
        return {**base, "status": "unavailable", "group_id": site.group_id}, 30
    group = None if glob else s.query(Group).filter(Group.group_id == site.group_id).first()
    return {
        **base,
        "status": "ok",
        "mode": SITE_MODE,
        "redirect_target": None,
        "group_id": site.group_id,
        "group_name": "" if glob else ((group.group_name if group else "") or ""),
        "icon_url": None if glob else getattr(group, "icon_url", None),
        "event_name": ev.name,
        "event_status": ev.status,
        "needs_review": bool(site.needs_review),
        "archived": site.archived_at is not None,
        "event_url": event_page_url(ev.id),
    }, 30
