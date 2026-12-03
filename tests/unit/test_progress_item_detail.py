"""Suggestion #267: event progress posts name the item that drove the step
(its icon becomes the thumbnail) and say what the tile still needs.

Covers the pure fold (``utils.task_progress.remaining_requirements``), the
text formatter, the default V2 layout, and the engine's enqueue-time gates
(item_details toggle, non-item tasks, hidden boards, repeatable tasks).
The engine is loaded straight from the file like test_task_progress_notify.
"""

import importlib.util
import os
import sys
from types import SimpleNamespace

import pytest

from utils import task_progress as tp

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, os.path.join(_ROOT, rel))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


engine = _load("_event_engine_item_detail_ut", "services/event_engine.py")
event_notifications = _load("_event_notifications_item_detail_ut",
                            "services/event_notifications.py")
ml = _load("_event_layouts_item_detail_ut", "services/event_message_layouts.py")


def _row(name=None, qty=1, source_type="drop", rid=None):
    return SimpleNamespace(matched_target=name, quantity=qty, source_type=source_type,
                           note=None, player_id=1, id=rid)


# ── remaining_requirements ──────────────────────────────────────────────────

ALL_OF = {"kind": "all_of", "items": [{"item_name": "Bandos chestplate"},
                                      {"item_name": "Bandos tassets"},
                                      "Bandos boots"]}


def test_all_of_lists_missing_items_in_config_order():
    segs = tp.remaining_requirements([_row("bandos chestplate")], "all_of", ALL_OF, 3)
    assert segs == [{"items": ["Bandos tassets", "Bandos boots"], "need": 2, "all": True}]


def test_all_of_done_returns_nothing():
    rows = [_row("Bandos chestplate"), _row("Bandos tassets"), _row("Bandos boots")]
    assert tp.remaining_requirements(rows, "all_of", ALL_OF, 3) == []


def test_duplicate_copies_do_not_tick_twice():
    rows = [_row("Bandos tassets"), _row("Bandos tassets", qty=2)]
    segs = tp.remaining_requirements(rows, "all_of", ALL_OF, 3)
    assert segs[0]["items"] == ["Bandos chestplate", "Bandos boots"]
    assert segs[0]["need"] == 2


def test_any_of_distinct_says_how_many_more():
    cfg = {"kind": "any_of_distinct", "items": ["A hilt", "B hilt", "C hilt", "D hilt"]}
    segs = tp.remaining_requirements([_row("A hilt")], "any_of_distinct", cfg, 3)
    assert segs == [{"items": ["B hilt", "C hilt", "D hilt"], "need": 2, "all": False}]


def test_wildcard_row_shrinks_need_without_naming_an_item():
    # A manual award with no item still counts one unit toward the set.
    segs = tp.remaining_requirements([_row(None)], "all_of", ALL_OF, 3)
    assert segs == [{"items": ["Bandos chestplate", "Bandos tassets", "Bandos boots"],
                     "need": 2, "all": False}]


def test_coin_bonus_rows_ignored():
    segs = tp.remaining_requirements([_row("Bandos boots", source_type="bonus")],
                                     "all_of", ALL_OF, 3)
    assert segs[0]["need"] == 3 and "Bandos boots" in segs[0]["items"]


def test_groups_one_segment_per_unsatisfied_group():
    cfg = {"kind": "groups", "groups": [
        {"mode": "all_of", "items": ["Shard 1", "Shard 2", "Shard 3"]},
        {"mode": "any_of", "need": 1, "items": ["Armadyl hilt", "Bandos hilt"]},
        {"mode": "any_of_distinct", "need": 2, "items": ["X", "Y", "Z"]},
    ]}
    rows = [_row("Shard 2"), _row("Y")]
    segs = tp.remaining_requirements(rows, "groups", cfg, 6)
    assert segs == [
        {"items": ["Shard 1", "Shard 3"], "need": 2, "all": True},
        {"items": ["Armadyl hilt", "Bandos hilt"], "need": 1, "all": False},
        {"items": ["X", "Z"], "need": 1, "all": False},
    ]


def test_groups_skips_itemless_groups_without_misaligning():
    cfg = {"kind": "groups", "groups": [
        {"mode": "all_of", "items": []},
        {"mode": "all_of", "items": ["Left", "Right"]},
    ]}
    segs = tp.remaining_requirements([_row("Left")], "groups", cfg, 2)
    assert segs == [{"items": ["Right"], "need": 1, "all": True}]


@pytest.mark.parametrize("kind", [None, "any_of", "point_collection", "any_path"])
def test_other_kinds_have_no_list(kind):
    assert tp.remaining_requirements([], kind, {"items": ["A"]}, 5) == []


# ── formatter ───────────────────────────────────────────────────────────────

def test_remaining_text_shapes():
    fmt = event_notifications._remaining_text
    assert fmt({}) is None
    assert fmt({"remaining": [{"items": ["A", "B"], "need": 2, "all": True}]}) == "A, B"
    assert fmt({"remaining": [{"items": ["A", "B", "C"], "need": 2, "all": False}]}) \
        == "2 more of A, B, C"
    assert fmt({"remaining": [{"items": ["Hide"], "need": 5, "all": False}]}) == "5× Hide"
    assert fmt({"remaining": [{"items": ["Hide"], "need": 1, "all": False}]}) == "Hide"
    many = [f"I{i}" for i in range(12)]
    assert fmt({"remaining": [{"items": many, "need": 12, "all": True}]}).endswith("I7 +4 more")
    two = fmt({"remaining": [{"items": ["A"], "need": 1, "all": True},
                             {"items": ["B", "C"], "need": 1, "all": False}]})
    assert two == "A · 1 more of B, C"


# ── default layout ──────────────────────────────────────────────────────────

@pytest.fixture(autouse=False)
def real_notifications(monkeypatch):
    monkeypatch.setitem(sys.modules, "services.event_notifications", event_notifications)


def _progress_ctx(**extra):
    data = {"event_id": 7, "team_name": "Reds", "task_label": "Bandos set",
            "progress": 1, "target": 3, "player_name": "Zed", "milestone_pct": 25,
            "task_icon": "https://x/img/itemdb/1.png"}
    data.update(extra)
    return ml.notification_context("event_task_progress", data)


def test_layout_shows_received_item_icon_and_lines(real_notifications):
    ctx = _progress_ctx(completion_icon="https://x/img/itemdb/11832.png",
                        received_item="Bandos chestplate",
                        remaining=[{"items": ["Bandos tassets", "Bandos boots"],
                                    "need": 2, "all": True}])
    spec = ml.render_message_spec(ml.DEFAULT_LAYOUTS["event_task_progress"], ctx)
    section = spec["blocks"][0]
    assert section["thumbnail"] == "https://x/img/itemdb/11832.png"
    assert "**Received** **Bandos chestplate**" in section["content"]
    assert "**Still needed** Bandos tassets, Bandos boots" in section["content"]


def test_layout_without_detail_keeps_tile_icon_and_drops_lines(real_notifications):
    spec = ml.render_message_spec(ml.DEFAULT_LAYOUTS["event_task_progress"], _progress_ctx())
    section = spec["blocks"][0]
    assert section["thumbnail"] == "https://x/img/itemdb/1.png"
    assert "Received" not in section["content"]
    assert "Still needed" not in section["content"]


def test_new_tokens_are_allowed_for_progress():
    tokens = ml.TYPE_META["event_task_progress"]["tokens"]
    for tok in ("completion_icon", "received_line", "remaining_line"):
        assert tok in tokens
        assert tok in ml.TOKEN_DOCS


# ── engine enqueue-time gates ───────────────────────────────────────────────

class _FakeQuery:
    def __init__(self, rows):
        self._rows = rows

    def filter(self, *a, **k):
        return self

    def all(self):
        return list(self._rows)


class _FakeSession:
    def __init__(self, rows):
        self.rows = rows
        self.queries = 0

    def query(self, *a, **k):
        self.queries += 1
        return _FakeQuery(self.rows)


@pytest.fixture()
def enqueued(monkeypatch):
    calls = []
    monkeypatch.setitem(sys.modules, "services.event_notifications", event_notifications)
    monkeypatch.setitem(
        sys.modules, "services.plugin_notifications",
        SimpleNamespace(fan_out_event_notification=lambda *a, **k: None,
                        resolve_item_icon_id=lambda *a, **k: None))
    monkeypatch.setitem(
        sys.modules, "services.event_team_discord",
        SimpleNamespace(team_progress_interest=lambda *a, **k: "off"))
    monkeypatch.setattr(engine, "_enqueue_notification",
                        lambda s, ntype, ev, pid, payload: calls.append(payload))
    return calls


def _event(item_details=True, visibility="public"):
    return {"id": 1, "name": "E", "group_id": 2, "kind": "standard",
            "tasks_visibility": visibility,
            "message_config": {"task_progress": "all", "item_details": item_details,
                               "toggles": {"event_task_progress": True}}}


def _task(ttype="item_collection", config=None):
    return {"id": 7, "label": "Bandos set", "type": ttype,
            "config": config if config is not None else dict(ALL_OF), "target_value": 3}


def _run(session, event, task, matched="Bandos chestplate", qty=1):
    include = _row(matched, rid=99)
    engine._maybe_enqueue_progress(
        session, event, task, team_id=3, player_id=4, player_name="Zed",
        previous=0, current=1, threshold=3, matched_target=matched,
        received_qty=qty, include=include)


def test_engine_adds_received_item_and_remaining(enqueued):
    session = _FakeSession([])  # the triggering row is only visible via include
    _run(session, _event(), _task())
    payload = enqueued[-1]
    assert payload["received_item"] == "Bandos chestplate"
    assert payload["received_qty"] == 1
    assert payload["remaining"] == [{"items": ["Bandos tassets", "Bandos boots"],
                                     "need": 2, "all": True}]


def test_engine_item_details_off_adds_nothing(enqueued):
    session = _FakeSession([])
    _run(session, _event(item_details=False), _task())
    payload = enqueued[-1]
    assert "received_item" not in payload and "remaining" not in payload
    assert session.queries == 0


def test_engine_kc_task_gets_no_item(enqueued):
    session = _FakeSession([])
    _run(session, _event(), _task(ttype="kc_target", config={}), matched="Vorkath")
    assert "received_item" not in enqueued[-1]
    assert session.queries == 0


def test_engine_hidden_board_keeps_item_but_not_list(enqueued):
    session = _FakeSession([])
    _run(session, _event(visibility="admins"), _task())
    payload = enqueued[-1]
    assert payload["received_item"] == "Bandos chestplate"
    assert "remaining" not in payload


def test_engine_point_collection_marks_points_based(enqueued):
    cfg = {"kind": "point_collection", "items": [{"item_name": "Bandos chestplate",
                                                  "points": 5}]}
    session = _FakeSession([])
    _run(session, _event(), _task(config=cfg), qty=5)
    payload = enqueued[-1]
    assert payload["points_based"] is True
    assert "received_qty" not in payload and "remaining" not in payload


def test_engine_detail_failure_still_enqueues(enqueued):
    class Boom(_FakeSession):
        def query(self, *a, **k):
            raise RuntimeError("db down")

    _run(Boom([]), _event(), _task())
    assert enqueued and enqueued[-1]["received_item"] == "Bandos chestplate"
