"""Loot Sweep organiser tools: set display order (``web_api.loot_sweep_order``,
stored as ``position`` in each set's config) and the "What counts" list for a
``loot_sweep`` task, which used to fall through to "Completed by an organiser,
not automatically"."""
from __future__ import annotations

import json
from types import SimpleNamespace

import web_api.routes.event_admin as ea
from web_api import loot_sweep_order as lso
from web_api.task_requirements import requirement_spec


def _t(tid, config=None):
    return SimpleNamespace(id=tid, config=json.dumps(config) if config is not None else None)


class TestSetOrder:
    def test_unpositioned_sets_follow_in_id_order(self):
        tasks = [_t(5), _t(2, {"position": 1}), _t(9, {"position": 0}), _t(3)]
        assert [t.id for t in lso.ordered(tasks)] == [9, 2, 3, 5]

    def test_bad_positions_are_ignored(self):
        assert lso.position_of('{"position": true}') is None
        assert lso.position_of('{"position": "2"}') is None
        assert lso.position_of("not json") is None
        assert lso.position_of(None) is None

    def test_reorder_puts_listed_first_and_keeps_the_rest(self):
        tasks = [_t(1, {"position": 0}), _t(2, {"position": 1}), _t(3), _t(4)]
        assert [t.id for t in lso.reorder(tasks, [4, 2, 4, 99])] == [4, 2, 1, 3]

    def test_with_position_keeps_other_keys(self):
        out = json.loads(lso.with_position('{"kind": "loot_sweep", "groups": []}', 3))
        assert out == {"kind": "loot_sweep", "groups": [], "position": 3}

    def test_editing_a_set_keeps_its_position(self):
        # The task form never echoes position; the save carries it over.
        out = json.loads(ea._keep_system_markers(
            '{"kind": "loot_sweep", "position": 4}', '{"kind": "loot_sweep", "groups": []}'))
        assert out["position"] == 4


def _sweep(**cfg):
    base = {"kind": "loot_sweep", "decay_percent": 20, "decay_mode": "linear",
            "set_bonus_points": 0, "set_bonus_max": 5, "groups": []}
    base.update(cfg)
    return {"id": 1, "type": "loot_sweep", "label": "Kree'arra", "target": None,
            "target_value": None, "config": json.dumps(base)}


KREE = {"npcs": ["Kree'arra"], "bonus_points": 40, "bonus_max": 1, "items": [
    {"item_name": "Armadyl helmet", "points": 9},
    {"item_name": "Armadyl hilt", "points": 13},
    {"item_name": "Pet kree'arra", "points": 60, "counts_for_group": False, "source": "pet"},
]}


class TestLootSweepRequirements:
    def test_no_longer_says_organiser_completed(self):
        spec = requirement_spec(_sweep(groups=[KREE]))
        assert not any("organiser" in n for n in spec["notes"])
        assert spec["summary"] == "Score points for each of these 3 drops from Kree'arra"

    def test_groups_list_items_points_and_bonus(self):
        spec = requirement_spec(_sweep(groups=[KREE]))
        main, extras = spec["groups"]
        assert main["mode"] == "all_of" and main["need"] == 2
        assert main["label"] == "Kree'arra: collect all 2 for +40, once"
        assert [(i["name"], i["points"]) for i in main["items"]] == [
            ("Armadyl helmet", 9), ("Armadyl hilt", 13)]
        assert [i["name"] for i in extras["items"]] == ["Pet kree'arra"]
        assert "not needed for the bonus" in extras["label"]
        assert spec["npcs"] == ["Kree'arra"]

    def test_notes_state_decay_cap_bonus_and_pets(self):
        notes = " ".join(requirement_spec(_sweep(groups=[KREE]))["notes"])
        assert "100%, 80%, 60%, 40%, 20%" in notes
        assert "after 5 receipts" in notes
        assert "bonus pays each time" in notes
        assert "pet drop itself" in notes

    def test_meta_set_names_groups_and_set_bonus(self):
        groups = [
            {"label": "Ahrim", "npcs": ["Barrows"], "bonus_points": 4, "bonus_max": 5,
             "items": [{"item_name": "Ahrim's hood", "points": 2}]},
            {"label": "Dharok", "npcs": ["Barrows"], "bonus_points": 4, "bonus_max": 5,
             "items": [{"item_name": "Dharok's helm", "points": 2, "max_awards": 3}]},
        ]
        spec = requirement_spec(_sweep(groups=groups, set_bonus_points=40, set_bonus_max=2))
        assert [g["label"] for g in spec["groups"]] == [
            "Ahrim: collect it for +4, up to 5 times",
            "Dharok: collect it for +4, up to 5 times"]
        notes = " ".join(spec["notes"])
        assert "further +40, twice" in notes
        assert "between 3 and 5 receipts" in notes

    def test_no_decay_and_geometric(self):
        assert "full points" in requirement_spec(_sweep(groups=[KREE], decay_percent=0))["notes"][0]
        geo = requirement_spec(_sweep(groups=[KREE], decay_mode="geometric"))["notes"][0]
        assert "20% less than the time before" in geo


# ── PUT /events/{id}/loot-sweep/order ────────────────────────────────────────
import pytest  # noqa: E402


class _Q:
    def __init__(self, rows):
        self.rows = rows

    def filter(self, *a, **k):
        return self

    def all(self):
        return list(self.rows)


class _Sess:
    def __init__(self, tasks):
        self.tasks = tasks
        self.committed = False

    def query(self, *a, **k):
        return _Q(self.tasks)

    def commit(self):
        self.committed = True


class _CM:
    def __init__(self, s):
        self.s = s

    def __enter__(self):
        return self.s

    def __exit__(self, *a):
        return False


@pytest.fixture()
def client():
    import web_api

    return web_api.create_app().test_client()


def _wire(monkeypatch, sess, status="active"):
    monkeypatch.setattr(ea, "current_user_id", lambda: 7)
    monkeypatch.setattr(ea, "db_session", lambda: _CM(sess))
    monkeypatch.setattr(ea, "_bump", lambda *a, **k: None)
    monkeypatch.setattr(ea, "_assert_event_admin", lambda *a, **k: None)
    monkeypatch.setattr(ea, "_load_event_or_404",
                        lambda s, eid: SimpleNamespace(id=eid, status=status, ends_at=None,
                                                       kind="loot_sweep"))


class TestReorderRoute:
    async def test_stores_positions_and_returns_full_order(self, client, monkeypatch):
        tasks = [_t(1, {"kind": "loot_sweep", "groups": []}), _t(2, {"kind": "loot_sweep"}),
                 _t(3, {"kind": "loot_sweep", "position": 0})]
        sess = _Sess(tasks)
        _wire(monkeypatch, sess)
        r = await client.put("/api/v1/events/5/loot-sweep/order", json={"task_ids": [2, 1]})
        assert r.status_code == 200
        assert (await r.get_json())["task_ids"] == [2, 1, 3]
        assert sess.committed
        assert {t.id: lso.position_of(t.config) for t in tasks} == {2: 0, 1: 1, 3: 2}
        # Other config keys survive.
        assert json.loads(tasks[0].config)["groups"] == []

    async def test_rejects_ids_from_elsewhere(self, client, monkeypatch):
        sess = _Sess([_t(1, {})])
        _wire(monkeypatch, sess)
        r = await client.put("/api/v1/events/5/loot-sweep/order", json={"task_ids": [1, 99]})
        assert r.status_code == 422 and not sess.committed

    async def test_rejects_a_bad_body(self, client, monkeypatch):
        _wire(monkeypatch, _Sess([]))
        r = await client.put("/api/v1/events/5/loot-sweep/order", json={"task_ids": "1,2"})
        assert r.status_code == 422

    async def test_ended_event_is_frozen(self, client, monkeypatch):
        sess = _Sess([_t(1, {})])
        _wire(monkeypatch, sess, status="past")
        r = await client.put("/api/v1/events/5/loot-sweep/order", json={"task_ids": [1]})
        assert r.status_code == 409 and not sess.committed
