"""Raising a bonus rule's per-player cap on a running SOTW/BOTW (ticket #581).

A clan forgot to tick "No limit" on some drop bonuses and found every
competition setting locked once the race started. The cap is the one edit
that can't rewrite history — as long as it only goes UP — so it gets its own
route; everything else stays locked.
"""

from __future__ import annotations

import json
import sys
from types import SimpleNamespace

import pytest

import web_api.routes.events as ev_routes

from tests.unit.test_competition import comp

DROP_RULE = {"id": 2, "type": "task", "points": 2, "max_awards": 1,
             "progress_kind": "count", "need": 1,
             "task": {"type": "item_collection", "config": {"items": ["Tattered moon page"]}}}
SET_RULE = {"id": 3, "type": "task", "points": 5, "max_awards": 1,
            "progress_kind": "distinct", "need": 3,
            "task": {"type": "item_collection", "config": {"items": ["a", "b", "c"]}}}
PET_RULE = {"id": 1, "type": "pet", "points": 100, "max_awards": 1,
            "pets": ["Sraracha"]}
CFG = {"kind": "competition", "metric_kind": "boss", "npcs": ["Sarachnis"],
       "ranking": {"mode": "points"},
       "bonus_rules": [PET_RULE, DROP_RULE, SET_RULE]}


def _rule(cfg, rule_id):
    return next(r for r in cfg["bonus_rules"] if r["id"] == rule_id)


class TestRaiseRuleCap:
    def test_no_limit_can_be_switched_on(self):
        new, before, after = comp.raise_rule_cap(json.dumps(CFG), 2, unlimited=True)
        assert _rule(new, 2)["unlimited"] is True
        assert before == {"max_awards": 1, "unlimited": False}
        assert after == {"max_awards": 1, "unlimited": True}
        # Scored as uncapped from now on.
        cfg = comp.CompetitionConfig(new)
        assert cfg.rules_by_id[2].max_awards == comp.UNLIMITED_AWARDS

    def test_the_limit_can_go_up(self):
        new, _before, after = comp.raise_rule_cap(CFG, 2, max_awards=5)
        assert _rule(new, 2)["max_awards"] == 5
        assert "unlimited" not in _rule(new, 2)
        assert after == {"max_awards": 5, "unlimited": False}

    def test_nothing_else_changes(self):
        new, _b, _a = comp.raise_rule_cap(CFG, 2, unlimited=True)
        assert {k: v for k, v in new.items() if k != "bonus_rules"} == \
            {k: v for k, v in CFG.items() if k != "bonus_rules"}
        assert _rule(new, 1) == PET_RULE and _rule(new, 3) == SET_RULE
        assert {k: v for k, v in _rule(new, 2).items() if k != "unlimited"} == DROP_RULE
        assert "unlimited" not in DROP_RULE  # the input was not mutated

    def test_the_limit_cannot_go_down(self):
        cfg = json.loads(json.dumps(CFG))
        _rule(cfg, 2)["max_awards"] = 4
        with pytest.raises(comp.CapEditRefused, match="only go up"):
            comp.raise_rule_cap(cfg, 2, max_awards=2)

    def test_no_limit_cannot_be_switched_back_off(self):
        cfg = json.loads(json.dumps(CFG))
        _rule(cfg, 2)["unlimited"] = True
        with pytest.raises(comp.CapEditRefused, match="already has no limit"):
            comp.raise_rule_cap(cfg, 2, unlimited=False)
        # Re-sending "unlimited" on an unlimited rule is a harmless no-op.
        _new, before, after = comp.raise_rule_cap(cfg, 2, unlimited=True)
        assert before == after

    def test_a_once_only_bonus_is_refused(self):
        with pytest.raises(comp.CapEditRefused, match="once per player"):
            comp.raise_rule_cap(CFG, 3, unlimited=True)

    def test_out_of_range_and_unknown_rules_are_refused(self):
        with pytest.raises(comp.CapEditRefused, match="between 1 and 100"):
            comp.raise_rule_cap(CFG, 2, max_awards=101)
        with pytest.raises(comp.CapEditRefused, match="isn't part of this race"):
            comp.raise_rule_cap(CFG, 9, unlimited=True)
        with pytest.raises(comp.CapEditRefused):
            comp.raise_rule_cap("{not json", 2, unlimited=True)


# ── the route ───────────────────────────────────────────────────────────────

URL = "/api/v1/events/1/competition/rules/2"


class _Session:
    def __init__(self):
        self.added, self.commits = [], 0

    def add(self, row):
        self.added.append(row)

    def commit(self):
        self.commits += 1


class _CM:
    def __init__(self, s):
        self.s = s

    def __enter__(self):
        return self.s

    def __exit__(self, *exc):
        return False


@pytest.fixture()
def client():
    import web_api

    return web_api.create_app().test_client()


def _wire(monkeypatch, *, status="active", kind="botw", config=CFG):
    session = _Session()
    event = SimpleNamespace(id=1, group_id=275, kind=kind, status=status)
    task = SimpleNamespace(id=10, config=json.dumps(config))
    monkeypatch.setitem(sys.modules, "services.competition", comp)
    monkeypatch.setitem(sys.modules, "services.competition_setup",
                        SimpleNamespace(competition_task=lambda s, eid: task))
    monkeypatch.setattr(ev_routes, "current_user_id", lambda: 7)
    monkeypatch.setattr(ev_routes, "db_session", lambda: _CM(session))
    monkeypatch.setattr(ev_routes, "_load_event_or_404", lambda s, eid: event)
    monkeypatch.setattr(ev_routes, "_assert_event_admin", lambda *a, **k: None)
    monkeypatch.setattr(ev_routes, "_bump", lambda *a, **k: None)
    monkeypatch.setattr(ev_routes, "_detail", lambda s, e, viewer_id=None: {"id": e.id})
    monkeypatch.setattr(ev_routes, "AuditLog", lambda **kw: SimpleNamespace(**kw))
    return session, task


class TestRoute:
    async def test_running_race_gets_no_limit(self, client, monkeypatch):
        session, task = _wire(monkeypatch)
        res = await client.patch(URL, json={"unlimited": True})
        assert res.status_code == 200
        assert _rule(json.loads(task.config), 2)["unlimited"] is True
        assert session.commits == 1
        (audit,) = session.added
        assert audit.action == "event.competition.rule_cap"
        assert json.loads(audit.after) == {
            "rule_id": 2, "from": {"max_awards": 1, "unlimited": False},
            "to": {"max_awards": 1, "unlimited": True}}

    async def test_lowering_is_refused_and_nothing_is_written(self, client, monkeypatch):
        cfg = json.loads(json.dumps(CFG))
        _rule(cfg, 2)["max_awards"] = 4
        session, task = _wire(monkeypatch, config=cfg)
        res = await client.patch(URL, json={"max_awards": 2})
        assert res.status_code == 409
        assert "only go up" in (await res.get_json())["detail"]
        assert json.loads(task.config) == cfg
        assert session.commits == 0 and not session.added

    async def test_ended_race_is_final(self, client, monkeypatch):
        _wire(monkeypatch, status="past")
        res = await client.patch(URL, json={"unlimited": True})
        assert res.status_code == 409

    async def test_not_a_race(self, client, monkeypatch):
        _wire(monkeypatch, kind="standard")
        res = await client.patch(URL, json={"unlimited": True})
        assert res.status_code == 422

    async def test_body_must_say_something(self, client, monkeypatch):
        _wire(monkeypatch)
        for body in ({}, {"unlimited": "yes"}, {"max_awards": True}):
            res = await client.patch(URL, json=body)
            assert res.status_code == 422
