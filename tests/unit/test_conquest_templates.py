"""Conquest events as templates: save one, rebuild it, get the same map.

Runs on the real models (SQLite) through the real map validator and writer, so
a map column left out of the snapshot shows up here.
"""

import json
import sys
from datetime import timedelta
from types import SimpleNamespace

import pytest

import web_api.routes.event_conquest as ec
import web_api.routes.event_task_validation as etv
import web_api.routes.event_templates as etr
from tests.unit import test_conquest_engine as ce
from tests.unit.test_conquest_engine import env  # noqa: F401

M, T0 = ce.M, ce.T0


@pytest.fixture
def s(env, monkeypatch):  # noqa: F811
    for name in ("Event", "EventBingoCell", "EventTask", "EventTeam", "Group"):
        if hasattr(M, name):
            monkeypatch.setattr(etr, name, getattr(M, name))
    monkeypatch.setattr(etr, "Group", SimpleNamespace(group_id=0))
    monkeypatch.setattr(etr, "EVENT_TASK_TYPES", ("kc_target",))
    monkeypatch.setattr(etr, "EVENT_TASK_VISIBILITIES", ("public", "private"))
    monkeypatch.setattr(etr, "EVENT_TEMPLATE_SCHEMA_VERSION", 1)
    monkeypatch.setattr(ec, "EventTask", M.EventTask)
    monkeypatch.setattr(ec, "EventTeam", M.EventTeam)
    monkeypatch.setattr(ec, "AuditLog", lambda **kw: SimpleNamespace(**kw))
    real_add = env.s.add
    monkeypatch.setattr(env.s, "add",
                        lambda o: None if isinstance(o, SimpleNamespace) else real_add(o))
    monkeypatch.setattr(sys.modules["db"], "EVENT_KINDS", ("standard", "conquest"),
                        raising=False)
    monkeypatch.setitem(sys.modules, "services.conquest_engine", ce.engine_mod)
    monkeypatch.setitem(sys.modules, "services.competition", SimpleNamespace(
        COMPETITION_KINDS=("sotw", "botw"), COMPETITION_TASK_TYPE="competition"))
    monkeypatch.setitem(sys.modules, "services.event_types", SimpleNamespace(
        is_event_type_creatable=lambda *a, **k: True))

    def validate(_s, body):
        if body["target"] == "Gone":
            raise etr.ProblemException(422, "Unknown NPC", "No such NPC.")
        return {"target": body["target"], "target_value": body["target_value"],
                "config": body["config"]}

    monkeypatch.setattr(etv, "validate_task_payload", validate)
    return env.s


def _war(s, **settings):
    ev = ce._event(s, status="past")
    red, blue = ce._teams(s, ev, "Red", "Blue")
    regions, tiles, tasks = ce._map(
        s, ev, regions=(("r1", 3.0), ("r2", 1.5)),
        tiles=(("Zulrah", "r1"), ("Vorkath", "r2"), ("Hydra", None)),
        edges=((0, 1), (1, 2)), settings={"start_mode": "homes", "max_defense": 7, **settings})
    m = s.query(M.ConquestMap).one()
    m.preset, m.background_url = "gielinor", "https://cdn/x.webp"
    m.bg_width = m.shape_width = 2866
    m.bg_height = m.shape_height = 1500
    regions["r1"].contested, regions["r1"].color = 1, "#aa0000"
    z = tiles[0]
    z.value, z.max_defense, z.garrison, z.icon_npc_id = 2.5, 4, 2, 2042
    z.home_team_id = blue.id
    # What the event did to the map; none of it belongs in a template.
    z.owner_team_id, z.defense, z.captures = red.id, 4, 9
    rule = s.query(M.ConquestRule).filter_by(tile_id=z.id).one()
    rule.troops, rule.once, rule.phase = 3, 1, 2
    for day in (1, 5):
        s.add(M.ConquestHotZone(event_id=ev.id, region_id=regions["r2"].id,
                                starts_at=T0 + timedelta(days=day),
                                ends_at=T0 + timedelta(days=day, hours=12)))
    s.flush()
    return ev


def _run(s, payload, *, start=T0 + timedelta(days=60), days=7, teams=True):
    return etr.instantiate_template(
        s, json.loads(json.dumps(payload)), group_id=None, name="Again", description=None,
        starts_at=start, ends_at=start + timedelta(days=days) if start else None,
        include_teams=teams, superadmin=True, user_id=1)


def _shape(payload):
    """The map with row ids replaced by positions."""
    c = payload["conquest"]
    at = {x["key"]: i for k in ("regions", "tiles") for i, x in enumerate(c[k])}

    def plain(x):
        return {k: at.get(v, v) if k in ("key", "region_key") else v for k, v in x.items()}

    return {**c, "regions": [plain(r) for r in c["regions"]],
            "tiles": [plain(t) for t in c["tiles"]],
            "edges": [[at[a], at[b]] for a, b in c["edges"]],
            "hotzones": [plain(z) for z in c["hotzones"]]}


def test_the_whole_map_survives(s):
    saved = etr.snapshot_event(s, _war(s))
    ev, skipped = _run(s, saved)
    s.flush()
    assert skipped == [] and (ev.kind, ev.status) == ("conquest", "draft")
    assert _shape(etr.snapshot_event(s, ev)) == _shape(saved)

    tile = s.query(M.ConquestTile).filter_by(event_id=ev.id, label="Zulrah").one()
    home = s.query(M.EventTeam).filter_by(id=tile.home_team_id).one()
    assert (home.event_id, home.name) == (ev.id, "Blue")
    # A fresh map: nobody holds anything and it hasn't been dealt.
    assert (tile.owner_team_id, tile.defense, tile.captures) == (None, 0, 0)
    assert s.query(M.ConquestMap).filter_by(event_id=ev.id).one().seeded_at is None
    zones = s.query(M.ConquestHotZone).filter_by(event_id=ev.id).all()
    assert [z.starts_at - ev.starts_at for z in zones] == [timedelta(days=1), timedelta(days=5)]


def test_random_starts_are_not_saved_as_homes(s):
    saved = etr.snapshot_event(s, _war(s, start_mode="scattered"))
    assert {t["home_team_ref"] for t in saved["conquest"]["tiles"]} == {None}


def test_hot_zones_outside_the_new_dates_are_reported(s):
    saved = etr.snapshot_event(s, _war(s))
    ev, skipped = _run(s, saved, days=3)
    assert s.query(M.ConquestHotZone).filter_by(event_id=ev.id).count() == 1
    assert "1 of 2 fall outside" in skipped[0]["reason"]
    ev, skipped = _run(s, saved, start=None, teams=False)
    assert s.query(M.ConquestHotZone).filter_by(event_id=ev.id).count() == 0
    assert "need a start date" in skipped[0]["reason"]
    assert s.query(M.ConquestTile).filter(M.ConquestTile.event_id == ev.id,
                                          M.ConquestTile.home_team_id.isnot(None)).count() == 0


def test_a_task_that_no_longer_validates_leaves_its_tile(s):
    saved = etr.snapshot_event(s, _war(s))
    saved["tasks"][1]["target"] = "Gone"
    ev, skipped = _run(s, saved)
    assert [x["index"] for x in skipped] == [1]
    assert s.query(M.ConquestTile).filter_by(event_id=ev.id).count() == 3
    assert s.query(M.ConquestRule).filter_by(event_id=ev.id).count() == 2
