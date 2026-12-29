"""web186a event sites: the "event" layout scope, the starting templates, the
address resolver and the claim gate.

What these pin:

* event blocks exist only on event pages, and event pages take only event
  blocks plus the shared basics (text, image, buttons, divider);
* every event kind gets a template that the validator accepts as is;
* an event address serves only while published, public, entitled and not
  suspended; a released address forwards to the event page (the name hold);
* a claim is refused, with a reason the page can show, when the pilot flag is
  off, the plan lacks the perk, the group is at its live-site limit, or the
  event is private; global events count against no limit.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from db.models import Event, Group, GroupSite
from web_api import event_sites as es
from web_api.page_layouts_shared import BLOCK_CATALOG, LayoutError, block_types_for, validate_layout
from web_api.routes import event_sites as routes


def _layout(*blocks):
    return {"version": 1, "theme": {}, "blocks": list(blocks)}


# --- vocabulary ---------------------------------------------------------------

EVENT_BLOCKS = {t for t, (_l, scopes, _s, _p) in BLOCK_CATALOG.items() if scopes == ("event",)}


def test_event_blocks_only_on_event_pages():
    event = set(block_types_for("event"))
    assert EVENT_BLOCKS and EVENT_BLOCKS <= event
    assert event - EVENT_BLOCKS == {"markdown", "image", "buttons", "divider"}
    for other in ("group", "player", "member_default"):
        assert not EVENT_BLOCKS & set(block_types_for(other))
    with pytest.raises(LayoutError):
        validate_layout(_layout({"id": "a", "type": "event_board"}), "group")
    with pytest.raises(LayoutError):
        validate_layout(_layout({"id": "a", "type": "member_roster"}), "event")


def test_group_event_standings_block_is_untouched():
    """The group page's own "Event standings" block (with an event id) must
    not be shadowed by an event-site block of the same name."""
    _label, scopes, _surface, props = BLOCK_CATALOG["event_standings"]
    assert scopes == ("group",) and "event_id" in props
    import web_api.page_layouts_shared as pls

    parts = [set(pls._SHARED), set(pls._GROUP), set(pls._PLAYER), set(pls._EVENT)]
    assert sum(map(len, parts)) == len(set().union(*parts)), "a block type is defined twice"


def test_event_block_props_normalize():
    out = validate_layout(
        _layout(
            {"id": "s", "type": "event_team_standings", "limit": 999, "event_id": 5},
            {"id": "u", "type": "event_signup"},
        ),
        "event",
    )
    standings, signup = out["blocks"]
    assert standings["limit"] == 50
    assert "event_id" not in standings  # the page's subject is the event
    assert signup["label"] == "Sign up"


@pytest.mark.parametrize("kind,has_bingo", [
    ("standard", False), ("standard", True), ("bingo", False), ("board_game", False),
    ("conquest", False), ("sotw", False), ("botw", False), ("loot_sweep", False),
    ("loot_rush", False), ("luck_ladder", False), ("something_new", False),
])
def test_every_kind_has_a_valid_template(kind, has_bingo):
    ev = SimpleNamespace(kind=kind, has_bingo=has_bingo)
    out = validate_layout(es.template_for(ev), "event")
    types = [b["type"] for b in out["blocks"]]
    assert types[0] == "event_hero"
    assert ("event_board" in types) == (
        has_bingo or kind in ("bingo", "board_game", "conquest", "loot_sweep")
    )
    assert "event_stats" in types
    assert out["theme"]["preset"] == "dusk"


@pytest.mark.parametrize("mode,ranking", [
    ("clan_vs_clan", "event_team_standings"),
    ("solo", "event_leaderboard"),
    (None, "event_leaderboard"),
])
def test_loot_sweep_template_ranks_clans_in_clan_vs_clan(mode, ranking):
    out = validate_layout(es.template_for(SimpleNamespace(kind="loot_sweep", mode=mode)), "event")
    types = [b["type"] for b in out["blocks"]]
    assert ranking in types
    assert {"event_team_standings", "event_leaderboard"} - {ranking} & set(types) == set()
    rules = next(b for b in out["blocks"] if b["type"] == "event_rules")
    assert rules["show_description"] is False  # the header already shows it


def test_event_stats_keeps_known_keys_in_order():
    out = validate_layout(
        _layout({"id": "g", "type": "event_stats", "stats": ["sweep_sets", "bogus", "teams", "teams"]}),
        "event",
    )
    assert out["blocks"][0]["stats"] == ["sweep_sets", "teams"]
    out = validate_layout(_layout({"id": "g", "type": "event_stats"}), "event")
    from web_api import page_layouts_shared as pls

    assert out["blocks"][0]["stats"] == list(pls.EVENT_STATS_DEFAULT)


# --- resolving an event address ----------------------------------------------


class _Query:
    def __init__(self, row):
        self.row = row

    def filter(self, *a, **k):
        return self

    def first(self):
        return self.row


class _Session:
    def __init__(self, rows):
        self.rows = rows

    def query(self, model):
        return _Query(self.rows.get(model))


def _site(**kw):
    base = dict(site_id=1, subdomain="winterbingo", event_id=10, group_id=3, published=True,
                suspended_at=None, released_at=None, archived_at=None, needs_review=False)
    base.update(kw)
    return SimpleNamespace(**base)


def _event(**kw):
    base = dict(id=10, name="Winter Bingo", status="active", visibility="public", group_id=3)
    base.update(kw)
    return SimpleNamespace(**base)


@pytest.fixture()
def entitled(monkeypatch):
    state = {"on": True}
    import db.entitlements

    monkeypatch.setattr(db.entitlements, "group_has_entitlement", lambda gid, key: state["on"])
    return state


def _resolve(site, ev=None):
    s = _Session({Event: ev, Group: SimpleNamespace(group_name="Six Man Gang", icon_url=None)})
    return es.resolve_payload(s, site)[0]


def test_published_public_event_serves(entitled):
    out = _resolve(_site(), _event())
    assert out["status"] == "ok" and out["mode"] == "event" and out["kind"] == "event"
    assert out["event_name"] == "Winter Bingo" and out["group_name"] == "Six Man Gang"


@pytest.mark.parametrize("site_kw,ev_kw,entitled_on,status", [
    ({"suspended_at": datetime(2026, 1, 1)}, {}, True, "suspended"),
    ({"published": False}, {}, True, "unavailable"),
    ({}, {"visibility": "private"}, True, "unavailable"),
    ({}, {}, False, "unavailable"),
])
def test_gates(entitled, site_kw, ev_kw, entitled_on, status):
    entitled["on"] = entitled_on
    assert _resolve(_site(**site_kw), _event(**ev_kw))["status"] == status


def test_missing_event_is_unavailable(entitled):
    assert _resolve(_site(), None)["status"] == "unavailable"


def test_released_address_forwards_to_the_event_page(entitled, monkeypatch):
    monkeypatch.setenv("WEB_SITE_URL", "https://www.droptracker.io/")
    out = _resolve(_site(released_at=datetime(2026, 1, 1), published=False), _event())
    assert out["status"] == "ok" and out["mode"] == "redirect"
    assert out["redirect_target"] == "https://www.droptracker.io/events/10"


def test_suspension_beats_the_name_hold(entitled):
    out = _resolve(_site(released_at=datetime(2026, 1, 1), suspended_at=datetime(2026, 1, 2)), _event())
    assert out["status"] == "suspended"


# --- claim gate ----------------------------------------------------------------


@pytest.fixture()
def gate(monkeypatch):
    state = SimpleNamespace(pilot=True, entitled=True, limit=1, used=0)
    monkeypatch.setattr(es, "pilot_enabled", lambda s, user, gid: state.pilot)
    monkeypatch.setattr(es, "has_entitlement", lambda s, gid: state.entitled)
    monkeypatch.setattr(es, "live_limit", lambda s, gid: state.limit)
    monkeypatch.setattr(es, "live_count", lambda s, gid, exclude_event_id=None: state.used)
    monkeypatch.setattr(routes, "is_superadmin", lambda user: getattr(user, "admin", False))
    return state


def _ev(**kw):
    base = dict(id=10, name="Winter Bingo", kind="bingo", status="active", group_id=3,
                visibility="public", ends_at=datetime(2027, 1, 31))
    base.update(kw)
    return SimpleNamespace(**base)


USER = SimpleNamespace(user_id=5, admin=False)


def test_claimable(gate):
    out = routes._state(None, USER, _ev(), None)
    assert out["can_claim"] and out["blocked_reason"] is None and out["site"] is None


@pytest.mark.parametrize("change,reason", [
    ({"pilot": False}, "pilot"),
    ({"entitled": False}, "entitlement"),
    ({"used": 1}, "limit"),
])
def test_blocked_reasons(gate, change, reason):
    for k, v in change.items():
        setattr(gate, k, v)
    out = routes._state(None, USER, _ev(), None)
    assert not out["can_claim"] and out["blocked_reason"] == reason


def test_premium_limit_allows_more(gate):
    gate.limit, gate.used = 5, 4
    assert routes._state(None, USER, _ev(), None)["can_claim"]


def test_private_event_blocked(gate):
    assert routes._state(None, USER, _ev(visibility="private"), None)["blocked_reason"] == "private"


def test_global_events_skip_the_limit(gate):
    gate.used, gate.limit = 99, 1
    out = routes._state(None, USER, _ev(group_id=None), None)
    assert out["can_claim"] and out["limit"]["global_event"]
    assert out["limit"]["used"] == 0


def test_live_site_reported_and_not_claimable(gate):
    site = _site(expires_at=None, created_at=None, suspend_reason=None)
    out = routes._state(None, USER, _ev(), site)
    assert out["site"]["subdomain"] == "winterbingo" and not out["can_claim"]


def test_released_site_can_be_reclaimed(gate):
    site = _site(released_at=datetime(2026, 1, 1), expires_at=None, created_at=None, suspend_reason=None)
    out = routes._state(None, USER, _ev(), site)
    assert out["site"] is None and out["can_claim"]


def test_expiry_is_thirty_days_after_the_end():
    ends = datetime(2027, 1, 31, 18, 0)
    assert es.expiry_for(SimpleNamespace(ends_at=ends)) == ends + timedelta(days=30)
    assert es.expiry_for(SimpleNamespace(ends_at=None)) is None


def test_global_events_live_under_the_template_group():
    assert es.host_group_id(SimpleNamespace(group_id=None)) == es.GLOBAL_HOST_GROUP_ID
    assert es.host_group_id(SimpleNamespace(group_id=42)) == 42


def test_group_site_model_allows_event_rows():
    cols = GroupSite.__table__.columns
    assert cols["event_id"].nullable
    names = {c.name for c in GroupSite.__table__.constraints if c.name}
    assert "uq_group_sites_event" in names and "uq_group_sites_group" not in names


# --- global (staff-run) events ---------------------------------------------------


def test_global_event_serves_without_the_template_groups_perk(entitled):
    entitled["on"] = False
    out = _resolve(_site(group_id=es.GLOBAL_HOST_GROUP_ID), _event(group_id=None))
    assert out["status"] == "ok" and out["mode"] == "event"
    # Not "hosted by" the template group.
    assert out["group_name"] == "" and out["icon_url"] is None


def test_global_event_still_respects_publish_and_privacy(entitled):
    g = dict(group_id=es.GLOBAL_HOST_GROUP_ID)
    assert _resolve(_site(published=False, **g), _event(group_id=None))["status"] == "unavailable"
    assert _resolve(_site(**g), _event(group_id=None, visibility="private"))["status"] == "unavailable"


def test_global_events_skip_pilot_and_perk(gate):
    gate.pilot, gate.entitled = False, False
    out = routes._state(None, USER, _ev(group_id=None), None)
    assert out["can_claim"] and out["blocked_reason"] is None
    assert routes._state(None, USER, _ev(group_id=None, visibility="private"), None)["blocked_reason"] == "private"
