"""Task tabs (web187a): the tab list rules and what the event payload carries."""
import json
from types import SimpleNamespace

import pytest

from db.models.events import Event, EventTask
from web_api import event_task_tabs as tt


def test_preset_is_a_valid_difficulty_ladder():
    assert [t["label"] for t in tt.clean_tabs(list(tt.PRESET_DIFFICULTY))] == [
        "Easy", "Medium", "Hard", "Elite"]


def test_labels_only_get_keys_and_duplicates_are_numbered():
    tabs = tt.clean_tabs([{"label": "God Wars Dungeon"}, {"label": "Raids"}, {"label": "Raids!"}])
    assert [t["key"] for t in tabs] == ["god-wars-dungeon", "raids", "raids-2"]


def test_sent_keys_survive_a_rename():
    tabs = tt.clean_tabs([{"key": "easy", "label": "Beginner"}])
    assert tabs == [{"key": "easy", "label": "Beginner"}]


@pytest.mark.parametrize("raw, msg", [
    ("easy", "must be a list"),
    ([{"label": ""}], "needs a name"),
    ([{"label": "x" * 41}], "at most 40"),
    ([{"label": "Easy"}, {"label": "easy"}], "Two tabs"),
    ([{"key": "a", "label": "A"}, {"key": "a", "label": "B"}], "repeats the key"),
    ([{"key": "Bad Key!", "label": "A"}], "invalid key"),
    ([{"label": f"T{i}"} for i in range(13)], "At most 12"),
])
def test_bad_tab_lists_are_refused(raw, msg):
    with pytest.raises(tt.TabError, match=msg):
        tt.clean_tabs(raw)


def test_payload_reads_stored_tabs_and_ignores_junk():
    ev = SimpleNamespace(task_tabs=json.dumps(list(tt.PRESET_DIFFICULTY)), task_tabs_enabled=True)
    assert tt.tabs_payload(ev)["enabled"] is True
    assert len(tt.tabs_payload(ev)["tabs"]) == 4
    junk = SimpleNamespace(task_tabs="{not json", task_tabs_enabled=False)
    assert tt.tabs_payload(junk) == {"enabled": False, "tabs": []}
    # An event from before the columns existed.
    assert tt.tabs_payload(SimpleNamespace()) == {"enabled": False, "tabs": []}


def test_a_task_tab_must_be_one_of_the_events():
    ev = SimpleNamespace(task_tabs=json.dumps(list(tt.PRESET_DIFFICULTY)))
    assert tt.clean_task_tab(ev, "HARD") == "hard"
    assert tt.clean_task_tab(ev, None) is None
    assert tt.clean_task_tab(ev, "") is None
    with pytest.raises(tt.TabError):
        tt.clean_task_tab(ev, "raids")


def test_removed_keys():
    before = list(tt.PRESET_DIFFICULTY)
    after = [{"key": "easy", "label": "Easy"}, {"key": "hard", "label": "Very hard"}]
    assert tt.removed_keys(before, after) == {"medium", "elite"}


def test_columns_exist_and_are_independent_of_board_game_difficulty():
    assert "task_tabs" in Event.__table__.c and "task_tabs_enabled" in Event.__table__.c
    assert not Event.__table__.c.task_tabs_enabled.nullable
    assert EventTask.__table__.c.tab.type.length == 24
    assert "difficulty" in EventTask.__table__.c


def test_event_summary_carries_task_tabs():
    from web_api.routes.events import _summary

    ev = Event(id=1, group_id=2, name="Bingo", status="draft", board_size=5,
               task_tabs=json.dumps([{"key": "easy", "label": "Easy"}]), task_tabs_enabled=True)
    out = _summary(ev)
    assert out["task_tabs"] == {"enabled": True, "tabs": [{"key": "easy", "label": "Easy"}]}


def test_patch_drops_removed_tabs_from_tasks_and_needs_tabs_to_switch_on():
    from unittest.mock import MagicMock

    from web_api.common import ProblemException
    from web_api.routes.events import _apply_task_tabs

    s = MagicMock()
    ev = Event(id=9, task_tabs=json.dumps(list(tt.PRESET_DIFFICULTY)), task_tabs_enabled=True)
    _apply_task_tabs(s, ev, {"tabs": [{"key": "easy", "label": "Easy"}]})
    assert json.loads(ev.task_tabs) == [{"key": "easy", "label": "Easy"}]
    # medium/hard/elite tasks were sent back to no tab, in one UPDATE.
    s.query.return_value.filter.return_value.update.assert_called_once()

    empty = Event(id=10, task_tabs=None, task_tabs_enabled=False)
    with pytest.raises(ProblemException):
        _apply_task_tabs(MagicMock(), empty, {"enabled": True})
    _apply_task_tabs(MagicMock(), ev, {"enabled": False})
    assert ev.task_tabs_enabled is False
    with pytest.raises(ProblemException):
        _apply_task_tabs(MagicMock(), ev, {"tabs": [{"label": ""}]})
