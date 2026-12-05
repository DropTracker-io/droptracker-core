"""The achievement definitions sync (scripts/sync_wom_achievements.py): what
it accepts, what it refuses, and that a refusal leaves the file alone."""
import importlib.util
import json
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]


def _load(name, relative):
    spec = importlib.util.spec_from_file_location(name, _ROOT / relative)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


derive = _load("stat_derivations_for_sync", "services/stat_derivations.py")
sync_mod = _load("sync_wom_achievements_under_test", "scripts/sync_wom_achievements.py")


def _template(name, metric, thresholds):
    return f"""  {{
    name: '{name}',
    metric: Metric.{metric},
    thresholds: [{thresholds}]
  }},"""


BASE = """  {
    name: 'Base {level} Stats',
    metric: Metric.OVERALL,
    measure: 'levels',
    thresholds: [
      getExpForLevel(60) * REAL_SKILLS.length,
      getExpForLevel(99) * REAL_SKILLS.length
    ],
    getCurrentValue: (snapshot: Snapshot, threshold: number) => 0
  },"""


def _source(extra="", bosses=60):
    blocks = [BASE, _template("{threshold} Attack", "ATTACK", "13_034_431, 50_000_000")]
    blocks += [_template(f"{{threshold}} Boss{i} kills", f"BOSS_{i}", "500, 1000") for i in range(bosses)]
    return "export const ACHIEVEMENT_TEMPLATES = [\n" + "\n".join(blocks) + "\n" + extra + "\n];\n"


@pytest.fixture
def wired(monkeypatch, tmp_path):
    """The sync with WOM's repository and our file both replaced."""
    state = {"source": _source(), "sha": "a" * 40}
    fake_wom = type("Wom", (), {"REPO": "wise-old-man/wise-old-man",
                                "remote_head": staticmethod(lambda: state["sha"]),
                                "fetch": staticmethod(lambda sha, path: state["source"])})
    scripts_pkg = type(sys)("scripts")
    scripts_pkg.sync_wom_efficiency = fake_wom
    monkeypatch.setitem(sys.modules, "scripts", scripts_pkg)
    monkeypatch.setitem(sys.modules, "scripts.sync_wom_efficiency", fake_wom)
    monkeypatch.setitem(sys.modules, "services.stat_derivations", derive)
    out = tmp_path / "achievements.json"
    monkeypatch.setattr(sync_mod, "OUT", str(out))
    return state, out


class TestParse:
    def test_plain_and_base_templates(self):
        templates = sync_mod.parse(_source(bosses=1))
        assert templates[0] == {"name": "Base {level} Stats", "metric": "overall", "measure": "levels",
                                "kind": "base", "levels": [60, 99]}
        assert templates[1] == {"name": "{threshold} Attack", "metric": "attack",
                                "thresholds": [13_034_431, 50_000_000]}
        assert templates[2]["metric"] == "boss_0" and templates[2]["thresholds"] == [500, 1000]


class TestSync:
    def test_a_first_run_writes_and_a_second_changes_nothing(self, wired):
        _state, out = wired
        assert sync_mod.sync(False)["status"] == "would_update" and not out.exists()
        first = sync_mod.sync(True, commit=False)
        assert first["status"] == "updated" and "+ 99 Attack" in first["changes"]
        assert len(json.loads(out.read_text())["templates"]) == 62
        assert sync_mod.sync(True, commit=False)["status"] == "current"

    def test_a_new_commit_with_the_same_definitions_is_not_an_update(self, wired):
        state, out = wired
        sync_mod.sync(True, commit=False)
        written = out.read_text()
        state["sha"] = "b" * 40
        assert sync_mod.sync(True, commit=False)["status"] == "current" and out.read_text() == written

    def test_added_and_removed_achievements_are_listed(self, wired):
        state, _out = wired
        sync_mod.sync(True, commit=False)
        state["source"] = _source(_template("{threshold} Newboss kills", "NEWBOSS", "100, 500"), bosses=59)
        result = sync_mod.sync(True, commit=False)
        assert result["status"] == "updated"
        assert "+ 100 Newboss kills" in result["changes"] and "- 1k Boss59 kills" in result["changes"]

    @pytest.mark.parametrize("broken", [
        "export const ACHIEVEMENT_TEMPLATES = [];",                                # nothing parsed
        _source("  {\n    name: 'Odd one',\n    metric: Metric.X,\n    weird: true\n  },"),  # a shape we cannot read
        _source(_template("{threshold} Back kills", "BACK", "1000, 500")),          # out of order
        _source(_template("{threshold} Attack", "ATTACK", "13_034_431")),           # duplicate name
    ])
    def test_a_file_it_cannot_trust_is_refused_and_ours_is_left_alone(self, wired, broken):
        state, out = wired
        sync_mod.sync(True, commit=False)
        written = out.read_text()
        state["source"] = broken
        result = sync_mod.sync(True, commit=False)
        assert result["status"] == "error" and result["detail"]
        assert out.read_text() == written

    def test_wom_being_unreachable_is_an_error_not_a_crash(self, wired, monkeypatch):
        _state, out = wired
        sync_mod.sync(True, commit=False)
        written = out.read_text()

        def boom(sha, path):
            raise OSError("no route to host")

        monkeypatch.setattr(sys.modules["scripts.sync_wom_efficiency"], "fetch", staticmethod(boom))
        result = sync_mod.sync(True, commit=False)
        assert result["status"] == "error" and "no route" in result["detail"] and out.read_text() == written
