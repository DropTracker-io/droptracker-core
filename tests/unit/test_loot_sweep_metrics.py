"""Loot Sweep XP / KC entries: every ``per`` XP in a skill (source "xp") or
every ``per`` kills of an NPC set (source "kc") is one receipt, decaying and
capped like an item.

Covers the scoring fold (services/loot_sweep.py), the engine matcher + KC
scoping + record gate (services/event_engine.py, driven through the REAL
scoring module injected past the conftest ``services`` stub, like
test_loot_sweep_engine) and the write validator.
"""

import importlib.util
import os
import sys
from types import SimpleNamespace

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

_LS_PATH = os.path.join(_ROOT, "services", "loot_sweep.py")
_ls_spec = importlib.util.spec_from_file_location("services.loot_sweep", _LS_PATH)
ls = importlib.util.module_from_spec(_ls_spec)
sys.modules["services.loot_sweep"] = ls
if "services" in sys.modules:
    setattr(sys.modules["services"], "loot_sweep", ls)
_ls_spec.loader.exec_module(ls)

_ENGINE_PATH = os.path.join(_ROOT, "services", "event_engine.py")
_spec = importlib.util.spec_from_file_location("_loot_sweep_metrics_engine_ut", _ENGINE_PATH)
engine = importlib.util.module_from_spec(_spec)
sys.modules["_loot_sweep_metrics_engine_ut"] = engine
_spec.loader.exec_module(engine)


# Zulrah: one item, a kill-count entry (every 25 kills, capped at 3 receipts)
# and, in a second group, a Slayer XP entry (every 500k XP).
CONFIG = {
    "kind": "loot_sweep", "decay_percent": 20, "decay_mode": "linear",
    "set_bonus_points": 0,
    "groups": [
        {"label": "Zulrah", "npcs": ["Zulrah"], "bonus_points": 10, "items": [
            {"item_name": "Tanzanite fang", "points": 12},
            {"item_name": "Zulrah kills", "source": "kc", "per": 25, "points": 5,
             "max_awards": 3},
        ]},
        {"label": "Slayer", "npcs": [], "bonus_points": 0, "items": [
            {"item_name": "Slayer XP", "source": "xp", "skill": "Slayer",
             "per": 500_000, "points": 4, "counts_for_group": False},
        ]},
    ],
}


def _task(config=CONFIG):
    cfg = ls.LootSweepConfig(config)
    return {"id": 9, "type": "loot_sweep", "config": config,
            "loot_sweep_index": cfg.matcher_index(),
            "loot_sweep_metrics": cfg.metric_entries()}


def _row(target, qty=1, rid=1, team_id=1, npc=None):
    return SimpleNamespace(id=rid, matched_target=target, quantity=qty,
                           source_type="drop", team_id=team_id, matched_npc=npc)


# --- scoring ------------------------------------------------------------------ #
class TestScoring:
    def test_kills_below_a_step_score_nothing(self):
        out = ls.score_rows([_row("Zulrah kills", 24)], ls.LootSweepConfig(CONFIG))
        item = out["groups"][0]["items"][1]
        assert item["count"] == 0 and item["progress"] == 24 and item["per"] == 25
        assert out["total"] == 0

    def test_each_step_is_a_decaying_receipt(self):
        # 60 kills = 2 receipts: 5 + 4.
        out = ls.score_rows([_row("Zulrah kills", 30, rid=1), _row("Zulrah kills", 30, rid=2)],
                            ls.LootSweepConfig(CONFIG))
        assert out["groups"][0]["items"][1]["count"] == 2
        assert out["total"] == pytest.approx(9.0)

    def test_cap_applies_to_receipts(self):
        out = ls.score_rows([_row("Zulrah kills", 1000)], ls.LootSweepConfig(CONFIG))
        item = out["groups"][0]["items"][1]
        assert item["count"] == 40 and item["scored"] == 3
        assert item["points"] == pytest.approx(5 + 4 + 3)

    def test_kc_entry_gates_the_group_bonus(self):
        cfg = ls.LootSweepConfig(CONFIG)
        short = ls.score_rows([_row("Tanzanite fang"), _row("Zulrah kills", 10, rid=2)], cfg)
        assert short["groups"][0]["completions"] == 0
        done = ls.score_rows([_row("Tanzanite fang"), _row("Zulrah kills", 25, rid=2)], cfg)
        assert done["groups"][0]["completions"] == 1
        assert done["groups"][0]["bonus_total"] == pytest.approx(10)

    def test_xp_entry(self):
        out = ls.score_rows([_row("Slayer XP", 1_250_000)], ls.LootSweepConfig(CONFIG))
        item = out["groups"][1]["items"][0]
        assert item["count"] == 2 and item["skill"] == "slayer"
        assert out["total"] == pytest.approx(4 + 3.2)

    def test_receipt_points_by_row_credits_the_row_crossing_a_step(self):
        rows = [_row("Zulrah kills", 20, rid=1), _row("Zulrah kills", 10, rid=2),
                _row("Zulrah kills", 10, rid=3)]
        by_row = ls.receipt_points_by_row(rows, ls.LootSweepConfig(CONFIG))
        assert by_row == {1: 0.0, 2: 5.0, 3: 0.0}

    def test_metric_entries_never_match_an_item_name(self):
        cfg = ls.LootSweepConfig(CONFIG)
        assert "zulrah kills" not in cfg.matcher_index()
        assert "slayer xp" not in cfg.matcher_index()

    def test_metric_entries(self):
        got = ls.LootSweepConfig(CONFIG).metric_entries()
        assert [(m["idx"], m["source"], m["name"]) for m in got] == [
            (0, "kc", "Zulrah kills"), (1, "xp", "Slayer XP")]
        assert got[0]["npcs"] == ["zulrah"] and got[1]["skill"] == "slayer"

    def test_kc_entry_own_npcs_override_the_group(self):
        cfg = {"groups": [{"label": "GWD", "npcs": ["Kree'arra"], "items": [
            {"item_name": "Armadyl helmet", "points": 9},
            {"item_name": "GWD kills", "source": "kc", "per": 50,
             "npcs": ["Kree'arra", "General Graardor"]}]}]}
        m = ls.LootSweepConfig(cfg).metric_entries()[0]
        assert m["npcs"] == ["general graardor", "kree'arra"]

    def test_receipt_detail_carries_progress(self):
        cfg = ls.LootSweepConfig(CONFIG)
        prev = ls.score_rows([_row("Zulrah kills", 20, rid=1)], cfg)
        curr = ls.score_rows([_row("Zulrah kills", 20, rid=1), _row("Zulrah kills", 7, rid=2)], cfg)
        d = ls.receipt_detail(curr, prev, cfg, "Zulrah kills")
        assert d["metric"] == "kc" and d["progress"] == 27 and d["per"] == 25
        assert d["received_points"] == pytest.approx(5)


# --- engine matcher ----------------------------------------------------------- #
class TestMatcher:
    def test_drop_credits_item_and_kill(self):
        env = {"kind": "drop", "data": {"item_name": "Tanzanite fang", "npc_name": "Zulrah",
                                        "quantity": 1}}
        got = engine.match_task_all(_task(), env)
        assert got[0]["matched_target"] == "Tanzanite fang"
        assert got[1] == {"mode": "kc", "quantity": 1, "ls_entry": 0,
                          "matched_target": "Zulrah kills", "matched_npc": "Zulrah"}

    def test_any_drop_from_the_npc_is_a_kill(self):
        env = {"kind": "drop", "data": {"item_name": "Zulrah's scales", "npc_name": "Zulrah"}}
        got = engine.match_task_all(_task(), env)
        assert [m.get("ls_entry") for m in got] == [0]

    def test_other_npc_is_not_a_kill(self):
        env = {"kind": "drop", "data": {"item_name": "Bones", "npc_name": "Vorkath"}}
        assert engine.match_task_all(_task(), env) == []

    def test_experience_matches_the_skill(self):
        env = {"kind": "experience", "data": {"skill": "Slayer", "xp": 13_034_431}}
        got = engine.match_task_all(_task(), env)
        assert got == [{"mode": "xp", "quantity": 0, "ls_entry": 1,
                        "matched_target": "Slayer XP"}]

    def test_experience_other_skill(self):
        env = {"kind": "experience", "data": {"skill": "Mining", "xp": 100}}
        assert engine.match_task_all(_task(), env) == []

    def test_wom_kc(self):
        task = _task()
        task["loot_sweep_metrics"][0]["wom_metrics"] = {"zulrah": "zulrah"}
        env = {"kind": "wom_kc", "data": {"boss_metric": "zulrah", "kc": 300}}
        got = engine.match_task_all(task, env)
        assert got == [{"mode": "kc_abs", "quantity": 0, "ls_entry": 0,
                        "matched_target": "Zulrah kills"}]
        assert engine._match_wom_npc(task, got[0], "zulrah") == "zulrah"

    def test_kc_watermark_scoped_per_entry(self):
        scope = engine._match_kc_scope(_task(), {"ls_entry": 0}, "zulrah")
        assert scope == "9:m0:zulrah"

    def test_sweep_without_metric_entries_unchanged(self):
        cfg = {"groups": [{"npcs": ["Zulrah"], "items": [{"item_name": "Tanzanite fang"}]}]}
        task = _task(cfg)
        env = {"kind": "drop", "data": {"item_name": "Tanzanite fang", "npc_name": "Zulrah"}}
        assert len(engine.match_task_all(task, env)) == 1


# --- record gate -------------------------------------------------------------- #
class _Q:
    def __init__(self, rows):
        self._rows = rows

    def filter(self, *a, **k):
        return self

    def all(self):
        return list(self._rows)


class _Session:
    def __init__(self, rows):
        self.rows = rows

    def query(self, *a):
        return _Q(self.rows)


class TestAdvanceGate:
    def test_partial_kill_still_recorded(self):
        # 1 kill of 25 scores nothing yet but must reach the ledger.
        s = _Session([])
        assert engine._row_advances_progress(s, _task(), 1, _row("Zulrah kills", 1, rid=7))

    def test_capped_entry_is_dead_weight(self):
        s = _Session([_row("Zulrah kills", 75, rid=1)])  # 3 receipts = the cap
        assert not engine._row_advances_progress(s, _task(), 1, _row("Zulrah kills", 1, rid=7))


# --- write validator ---------------------------------------------------------- #
import web_api.routes.event_task_validation as etv  # noqa: E402
from web_api.common import ProblemException  # noqa: E402

_NPCS = {"zulrah": "Zulrah", "kree'arra": "Kree'arra", "doom of mokhaiotl": "Doom of Mokhaiotl",
         "doom of mokhaiotl (level: 3)": "Doom of Mokhaiotl (Level: 3)"}
_ITEMS = {"tanzanite fang": ("Tanzanite fang", 12922)}


@pytest.fixture
def _stub(monkeypatch):
    monkeypatch.setattr(etv, "_canonical_item_with_id",
                        lambda s, name: _ITEMS.get((name or "").strip().lower(), (None, None)))
    monkeypatch.setattr(etv, "_canonical_npc",
                        lambda s, name: _NPCS.get((name or "").strip().lower()))
    monkeypatch.setattr(etv, "expand_source_names", lambda name: [name])


def _validate(groups):
    import json
    out = etv.validate_task_payload(None, {"type": "loot_sweep", "config": {"groups": groups}})
    return json.loads(out["config"])


class TestValidator:
    def test_valid_kc_and_xp(self, _stub):
        cfg = _validate([
            {"label": "Zulrah", "npcs": ["zulrah"], "items": [
                {"item_name": "Tanzanite fang", "points": 12},
                {"item_name": " Zulrah  kills ", "source": "kc", "per": 25, "points": 5}]},
            {"label": "Slayer", "npcs": [], "items": [
                {"item_name": "Slayer XP", "source": "xp", "skill": "slayer",
                 "per": 500000, "points": 4, "counts_for_group": False}]}])
        kc = cfg["groups"][0]["items"][1]
        assert kc == {"item_name": "Zulrah kills", "source": "kc", "per": 25, "points": 5}
        xp = cfg["groups"][1]["items"][0]
        assert xp["skill"] == "Slayer" and xp["per"] == 500000 and xp["counts_for_group"] is False

    def test_kc_entry_npcs_canonicalised(self, _stub):
        cfg = _validate([{"label": "Any", "npcs": [], "items": [
            {"item_name": "Kills", "source": "kc", "per": 10, "npcs": ["kree'arra"]}]}])
        assert cfg["groups"][0]["items"][0]["npcs"] == ["Kree'arra"]

    @pytest.mark.parametrize("per", [0, -5, 2.5, "10", None, True])
    def test_bad_per(self, _stub, per):
        with pytest.raises(ProblemException):
            _validate([{"npcs": ["zulrah"], "items": [
                {"item_name": "Kills", "source": "kc", "per": per}]}])

    def test_unknown_skill(self, _stub):
        with pytest.raises(ProblemException) as exc:
            _validate([{"npcs": [], "items": [
                {"item_name": "XP", "source": "xp", "skill": "Dungeoneering", "per": 1000}]}])
        assert "skill" in exc.value.title.lower()

    def test_kc_needs_npcs(self, _stub):
        with pytest.raises(ProblemException) as exc:
            _validate([{"label": "Misc", "npcs": [], "items": [
                {"item_name": "Kills", "source": "kc", "per": 10}]}])
        assert "needs NPCs" in exc.value.detail

    def test_shallow_doom_level_rejected(self, _stub):
        with pytest.raises(ProblemException):
            _validate([{"npcs": [], "items": [
                {"item_name": "Delves", "source": "kc", "per": 10,
                 "npcs": ["Doom of Mokhaiotl (Level: 3)"]}]}])

    def test_label_unique_across_groups(self, _stub):
        with pytest.raises(ProblemException) as exc:
            _validate([
                {"label": "A", "npcs": ["zulrah"], "items": [
                    {"item_name": "Kills", "source": "kc", "per": 10}]},
                {"label": "B", "npcs": ["kree'arra"], "items": [
                    {"item_name": "Kills", "source": "kc", "per": 10}]}])
        assert "unique" in exc.value.detail

    def test_label_cannot_shadow_an_item(self, _stub):
        with pytest.raises(ProblemException):
            _validate([{"label": "Zulrah", "npcs": ["zulrah"], "items": [
                {"item_name": "Tanzanite fang"},
                {"item_name": "Tanzanite fang", "source": "kc", "per": 10}]}])
