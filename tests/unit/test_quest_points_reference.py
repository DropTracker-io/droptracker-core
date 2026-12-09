"""Per-quest quest points (ticket #574): the file, the sum, and the wiki matcher."""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

from utils import quests

_ROOT = Path(__file__).resolve().parents[2]


def _load(name, relative):
    spec = importlib.util.spec_from_file_location(name, _ROOT / relative)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


sync = _load("_real_sync_quest_points", "scripts/sync_quest_points.py")

RFD = 117
RFD_PARTS = sorted(i for i, name in quests.quest_names().items()
                   if name.startswith("Recipe for Disaster - "))


class TestTheFile:
    def test_every_quest_has_a_value_and_they_reach_the_games_total(self):
        names = quests.quest_names()
        values = quests.quest_point_values()
        assert set(values) == set(names)
        everything = {quest_id: 2 for quest_id in names}
        assert quests.quest_points_from_states(everything) == quests.total_quest_points()

    def test_miniquests_are_worth_nothing(self):
        assert quests.quest_point_values()[89] == 0  # Mage Arena I

    def test_rfd_is_ten_and_each_part_one(self):
        values = quests.quest_point_values()
        assert values[RFD] == 10
        assert len(RFD_PARTS) == 10 and all(values[i] == 1 for i in RFD_PARTS)


class TestTheSum:
    def test_only_finished_quests_count(self):
        # 0 Animal Magnetism 1 QP, 30 Doric's Quest 1 QP.
        assert quests.quest_points_from_states({0: 2, 30: 1}) == 1

    def test_rfd_parts_count_while_rfd_is_unfinished(self):
        states = {RFD: 1, RFD_PARTS[0]: 2, RFD_PARTS[1]: 2}
        assert quests.quest_points_from_states(states) == 2

    def test_a_finished_rfd_is_not_counted_twice(self):
        states = {RFD: 2, **{i: 2 for i in RFD_PARTS}}
        assert quests.quest_points_from_states(states) == 10

    def test_retired_and_unknown_ids_add_nothing(self):
        assert quests.quest_points_from_states({21: 2, 99999: 2, 0: 2}) == 1

    def test_none_without_values(self, monkeypatch):
        monkeypatch.setattr(quests, "_points", ({}, None))
        monkeypatch.setattr(quests, "_loaded_mtime", quests._mtime())
        assert quests.quest_points_from_states({0: 2}) is None


class TestTheFileIsReReadWhenItChanges:
    def test_a_new_mtime_reloads(self, tmp_path, monkeypatch):
        path = tmp_path / "quests.json"
        path.write_text(json.dumps({"quests": [{"id": 1, "name": "A", "points": 2}]}))
        monkeypatch.setattr(quests, "_PATH", str(path))
        monkeypatch.setattr(quests, "_reference", None)
        assert quests.quest_point_values() == {1: 2}
        path.write_text(json.dumps({"quests": [{"id": 1, "name": "A", "points": 3}],
                                    "total_quest_points": 3}))
        import os
        stat = os.stat(path)
        os.utime(path, (stat.st_atime, stat.st_mtime + 10))
        assert quests.quest_point_values() == {1: 3}
        assert quests.total_quest_points() == 3


class TestTheWikiMatcher:
    def test_names_fold_case_punctuation_and_ampersands(self):
        assert sync.name_key("Wanted!") == sync.name_key("wanted")
        assert sync.name_key("Lumbridge & Draynor") == sync.name_key("Lumbridge and Draynor")

    def test_apply_points(self):
        current = {"miniquests": [5], "quests": [
            {"id": 1, "name": "Cook's Assistant"},
            {"id": 5, "name": "Bear Your Soul"},
            {"id": 7, "name": "Recipe for Disaster - Wartface & Bentnoze"},
            {"id": 9, "name": "Brand New Quest"},
        ]}
        wiki = {"Cook's Assistant": 1, "Recipe for Disaster/Freeing the Goblin generals": 1,
                "Upcoming Quest": 2}
        out, unmatched, wiki_only = sync.apply_points(current, wiki)
        assert [q.get("points") for q in out] == [1, 0, 1, None]
        assert [q["id"] for q in unmatched] == [9]
        assert wiki_only == ["Upcoming Quest"]

    def test_parse_table_reads_the_qp_column(self):
        rendered = ('<tr data-rowid="Cook&#39;s Assistant"><td>1</td><td>Cook\'s Assistant</td>'
                    '<td>Novice</td><td>Short</td><td>1</td><td>N/A</td></tr>'
                    '<tr data-rowid="Header"><td>x</td></tr>')
        assert sync.parse_table(rendered) == {"Cook's Assistant": 1}


class TestTheSyncStoresTheGamesCount:
    """web174a: player_state.quest_points from the snapshot's varp 101."""

    class _Query:
        def __init__(self, row):
            self.row = row

        def filter(self, *_):
            return self

        def first(self):
            return self.row

    class _Session:
        def __init__(self, row):
            self.row = row

        def query(self, _model):
            return TestTheSyncStoresTheGamesCount._Query(self.row)

        def add(self, row):
            self.row = row

    def _sync(self, row, quest_points):
        from api.routes import state_sync as route
        route._upsert_state(self._Session(row), 1, {"quest_points": quest_points}, {})
        return row

    def test_a_count_is_stored_with_its_time(self):
        from db.models.player_state import PlayerState
        row = self._sync(PlayerState(player_id=1), 312)
        assert row.quest_points == 312 and row.quest_points_at is not None

    def test_zero_bools_and_nonsense_are_ignored(self):
        from db.models.player_state import PlayerState
        for bad in (0, -4, True, "312", 5000, None):
            row = self._sync(PlayerState(player_id=1, quest_points=300), bad)
            assert row.quest_points == 300 and row.quest_points_at is None
