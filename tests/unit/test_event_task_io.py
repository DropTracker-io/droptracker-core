"""Event task import/export: the CSV format (web_api/event_task_io.py) and the
routes over it (web_api/routes/event_task_io.py)."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

import web_api.routes.event_task_io as routes
import web_api.routes.event_task_validation as validation
import web_api.routes.events as evr
from db import Event, EventTask
from web_api import event_task_io as tio
from web_api.common import abort_problem


def _csv(*lines: str) -> str:
    return "\n".join(lines) + "\n"


HEADER = "label,type,target,amount,points"


# --- format: reading ----------------------------------------------------------------------------

class TestParseCsv:
    def test_reads_rows_by_header_name_in_any_order(self):
        parsed = tio.parse_csv(_csv("points,Type,LABEL", "5,kc,Vorkath kills"))
        assert parsed.rows == [(2, {"points": "5", "type": "kc", "label": "Vorkath kills"})]

    def test_header_aliases_and_ignored_columns(self):
        parsed = tio.parse_csv(_csv("Task Name,Task Type,Boss,Goal,Notes", "Zulrah,kc,Zulrah,50,mine"))
        line, row = parsed.rows[0]
        assert row == {"label": "Zulrah", "type": "kc", "target": "Zulrah", "amount": "50"}
        assert parsed.ignored_columns == ["Notes"]

    @pytest.mark.parametrize("sep", [";", "\t"])
    def test_semicolon_and_tab_files(self, sep):
        parsed = tio.parse_csv(_csv(sep.join(["label", "type", "points"]), sep.join(["A", "kc", "1"])))
        assert parsed.rows[0][1]["label"] == "A"

    def test_byte_order_mark_and_blank_rows(self):
        parsed = tio.parse_csv("\ufeff" + _csv(HEADER, "", "A,kc,Zulrah,5,1", ",,,,"))
        assert [r["label"] for _l, r in parsed.rows] == ["A"]

    def test_line_numbers_follow_the_file(self):
        parsed = tio.parse_csv(_csv(HEADER, "A,kc,Zulrah,5,1", "", "B,kc,Vorkath,5,1"))
        assert [line for line, _r in parsed.rows] == [2, 4]

    @pytest.mark.parametrize("text, words", [
        ("", "empty"),
        ("type,points\nkc,1\n", "'label'"),
        ("label,type\n", "no tasks"),
        ("label,name,type\nA,B,kc\n", "twice"),
    ])
    def test_unreadable_files_say_why(self, text, words):
        with pytest.raises(tio.RowError, match=words):
            tio.parse_csv(text)

    def test_row_cap(self):
        text = _csv(HEADER, *[f"T{i},kc,Zulrah,1,1" for i in range(tio.MAX_ROWS + 1)])
        with pytest.raises(tio.RowError, match="At most"):
            tio.parse_csv(text)

    def test_formula_guard_is_undone(self):
        parsed = tio.parse_csv(_csv("label,type", "'=1+1,custom"))
        assert parsed.rows[0][1]["label"] == "=1+1"


class TestAmounts:
    @pytest.mark.parametrize("text, value", [
        ("1", 1), ("1,000", 1000), ("500k", 500_000), ("2.5m", 2_500_000),
        ("1B", 1_000_000_000), (" 4 000 ", 4000), ("", None),
    ])
    def test_numbers(self, text, value):
        assert tio.parse_amount(text, "xp_target") == value

    @pytest.mark.parametrize("text, value", [("18:00", 1080), ("1:02:30", 3750), ("75", 75), ("0:59.6", 60)])
    def test_pb_times(self, text, value):
        assert tio.parse_amount(text, "pb_target") == value

    @pytest.mark.parametrize("text", ["lots", "1.5", "1:2:3:4", "-5"])
    def test_rejects(self, text):
        with pytest.raises(tio.RowError):
            tio.parse_amount(text, "pb_target" if ":" in text else "kc_target")

    @pytest.mark.parametrize("seconds, text", [(1080, "18:00"), (3750, "1:02:30"), (59, "0:59")])
    def test_pb_times_export_readably_and_round_trip(self, seconds, text):
        assert tio.format_amount(seconds, "pb_target") == text
        assert tio.parse_amount(text, "pb_target") == seconds


class TestRowToPayload:
    def test_simple_row(self):
        p = tio.row_to_payload({"label": " Vorkath ", "type": "KC", "target": "Vorkath",
                                "amount": "100", "points": "4"})
        assert p == {"type": "kc_target", "label": "Vorkath", "target": "Vorkath",
                     "target_value": 100, "points": 4, "requires_confirmation": False,
                     "difficulty": None}

    def test_items_become_an_any_of_list(self):
        p = tio.row_to_payload({"label": "Hilt", "type": "item", "items": "Bandos hilt | Zamorak hilt"})
        assert p["config"] == {"kind": "any_of", "items": [{"item_name": "Bandos hilt"},
                                                            {"item_name": "Zamorak hilt"}]}

    def test_items_rule_all(self):
        p = tio.row_to_payload({"label": "Set", "type": "item", "items": "A|B", "items_rule": "All"})
        assert p["config"]["kind"] == "all_of"

    def test_advanced_json_passes_through(self):
        p = tio.row_to_payload({"label": "Raids pet", "type": "pet", "amount": "1",
                                "advanced": '{"categories": ["raids"]}'})
        assert p["config"] == {"categories": ["raids"]}

    def test_review_and_difficulty(self):
        p = tio.row_to_payload({"label": "A", "type": "custom", "needs_review": "Yes", "difficulty": "Fire"})
        assert p["requires_confirmation"] is True and p["difficulty"] == "fire"

    @pytest.mark.parametrize("row, words", [
        ({"type": "kc"}, "label is empty"),
        ({"label": "A"}, "type is empty"),
        ({"label": "A", "type": "vibes"}, "isn't a task type"),
        ({"label": "A", "type": "competition"}, "Competition"),
        ({"label": "A", "type": "kc", "points": "2.5"}, "whole number"),
        ({"label": "A", "type": "kc", "points": "-1"}, "whole number"),
        ({"label": "A", "type": "kc", "items": "Bones"}, "only applies to item tasks"),
        ({"label": "A", "type": "item", "items": "A", "items_rule": "most"}, "any or all"),
        ({"label": "A", "type": "item", "items_rule": "all"}, "only applies when"),
        ({"label": "A", "type": "item", "items": "A", "advanced": '{"kind": "any_of"}'}, "not both"),
        ({"label": "A", "type": "pet", "advanced": "{nope"}, "valid JSON"),
        ({"label": "A", "type": "pet", "advanced": "[1]"}, "JSON object"),
        ({"label": "A", "type": "kc", "needs_review": "maybe"}, "yes or no"),
        ({"label": "A", "type": "kc", "difficulty": "lava"}, "air, water"),
        ({"label": "x" * 256, "type": "kc"}, "255"),
    ])
    def test_row_errors_name_the_fix(self, row, words):
        with pytest.raises(tio.RowError, match=words):
            tio.row_to_payload(row)


# --- format: writing ----------------------------------------------------------------------------

def _task(**kw):
    base = dict(id=1, type="kc_target", label="Vorkath", target="Vorkath", target_value=100,
                points=4, requires_confirmation=False, difficulty=None, config=None)
    base.update(kw)
    return SimpleNamespace(**base)


class TestExport:
    def test_simple_task(self):
        assert tio.task_to_row(_task()) == {
            "label": "Vorkath", "type": "kc", "target": "Vorkath", "amount": "100", "points": "4",
            "items": "", "items_rule": "", "needs_review": "", "difficulty": "", "advanced": ""}

    def test_plain_item_lists_use_the_items_column(self):
        row = tio.task_to_row(_task(type="item_collection", target=None, target_value=1, config=json.dumps(
            {"kind": "any_of", "items": [{"item_name": "A"}, {"item_name": "B"}], "bingo_auto": True})))
        assert (row["items"], row["items_rule"], row["advanced"]) == ("A | B", "any", "")

    def test_everything_else_goes_to_advanced_without_designer_markers(self):
        row = tio.task_to_row(_task(type="pb_target", target_value=1080,
                                    config=json.dumps({"mode": "times", "need": 5, "bingo_auto": True})))
        assert row["amount"] == "18:00"
        assert json.loads(row["advanced"]) == {"mode": "times", "need": 5}

    def test_round_trip_through_csv(self):
        tasks = [
            _task(),
            _task(id=2, type="item_collection", label="Hilts", target=None, target_value=1, points=5,
                  config=json.dumps({"kind": "all_of", "items": [{"item_name": "A"}, {"item_name": "B"}]})),
            _task(id=3, type="ca_target", label="=Master CA", target=None, target_value=1, points=5,
                  requires_confirmation=True, difficulty="fire",
                  config=json.dumps({"task_names": ["One Hundred Tentacles"], "tiers": ["Master"]})),
            _task(id=4, type="pb_target", label="Colo", target="Fortis Colosseum", target_value=1080,
                  points=100, config=None),
        ]
        parsed = tio.parse_csv(tio.rows_to_csv([tio.task_to_row(t) for t in tasks]))
        payloads = [tio.row_to_payload(r) for _l, r in parsed.rows]
        for task, p in zip(tasks, payloads):
            assert p["type"] == task.type and p["label"] == task.label
            assert p["target"] == task.target and p["target_value"] == task.target_value
            assert p["points"] == task.points
            assert p["requires_confirmation"] == task.requires_confirmation
            assert p["difficulty"] == task.difficulty
            assert p.get("config") == (json.loads(task.config) if task.config else None)

    def test_formulas_are_neutralised_in_the_file(self):
        text = tio.rows_to_csv([tio.task_to_row(_task(label="=HYPERLINK(\"x\")"))])
        assert "'=HYPERLINK" in text
        assert text.startswith("\ufeff")

    def test_board_game_instances_and_the_race_task_are_not_exported(self):
        assert tio.is_exportable(_task())
        assert not tio.is_exportable(_task(type="competition"))
        assert not tio.is_exportable(_task(config=json.dumps(
            {"board_instance": True, "source_task_id": 5, "team_id": 2, "turn": 0})))
        assert tio.is_exportable(_task(config="not json"))

    def test_template_examples_all_parse(self):
        parsed = tio.parse_csv(tio.template_csv())
        assert len(parsed.rows) == len(tio.EXAMPLES)
        for _l, row in parsed.rows:
            tio.row_to_payload(row)

    def test_vocabulary_matches_the_models(self):
        from db.models.events import EVENT_TASK_DIFFICULTIES, EVENT_TASK_TYPES
        assert tio.DIFFICULTIES == tuple(EVENT_TASK_DIFFICULTIES)
        assert set(tio.IMPORT_TYPES) == set(EVENT_TASK_TYPES) - {"competition"}
        assert set(tio.TYPE_ALIASES.values()) == set(tio.IMPORT_TYPES)
        assert set(tio.EXPORT_TYPE) == set(tio.IMPORT_TYPES)
        assert all(tio.TYPE_ALIASES[name] == t for t, name in tio.EXPORT_TYPE.items())

    def test_format_spec(self):
        spec = tio.format_spec()
        assert [c["key"] for c in spec["columns"]] == tio.HEADERS
        assert {c["key"] for c in spec["columns"] if c["required"]} == {"label", "type"}
        assert spec["max_rows"] == tio.MAX_ROWS


# --- routes -------------------------------------------------------------------------------------

class _Q:
    def __init__(self, rows):
        self.rows = list(rows)

    def filter(self, *a, **k):
        return self

    def order_by(self, *a, **k):
        return self

    def first(self):
        return self.rows[0] if self.rows else None

    def all(self):
        return self.rows

    def __iter__(self):
        return iter(self.rows)


class _Session:
    def __init__(self, event, labels=(), tasks=()):
        self.event, self.labels, self.tasks = event, labels, tasks
        self.added, self.committed = [], False

    def query(self, what):
        if what is Event:
            return _Q([self.event] if self.event else [])
        if what is EventTask:
            return _Q(self.tasks)
        return _Q([(label,) for label in self.labels])

    def add(self, obj):
        self.added.append(obj)

    def flush(self):
        for i, obj in enumerate(self.added, start=100):
            if isinstance(obj, EventTask) and obj.id is None:
                obj.id = i

    def commit(self):
        self.committed = True


class _CM:
    def __init__(self, s):
        self.s = s

    def __enter__(self):
        return self.s

    def __exit__(self, *exc):
        return False


def _fake_validate(s, body):
    if body.get("target") == "Nobody":
        abort_problem(422, "Unknown NPC(s)", "Not found in the NPC database: Nobody")
    return {"target": body.get("target"), "target_value": body.get("target_value"),
            "config": json.dumps(body["config"]) if body.get("config") else None}


@pytest.fixture()
def client():
    import web_api
    return web_api.create_app().test_client()


def _wire(monkeypatch, session, *, past=False):
    bumped = []
    monkeypatch.setattr(routes, "current_user_id", lambda: 7)
    monkeypatch.setattr(routes, "db_session", lambda: _CM(session))
    monkeypatch.setattr(evr, "_assert_event_admin", lambda *a, **k: None)

    def _not_past(ev):
        if past:
            abort_problem(409, "Event has ended", "Past events are read-only.")
    monkeypatch.setattr(evr, "_assert_event_not_past", _not_past)
    monkeypatch.setattr(evr, "_bump", lambda event_id=None: bumped.append(event_id))
    monkeypatch.setattr(validation, "validate_task_payload", _fake_validate)
    return bumped


def _event():
    return SimpleNamespace(id=1, group_id=42, name="Winter Bingo 2026!")


IMPORT = "/api/v1/events/1/tasks/import"
FILE = _csv(HEADER, "Vorkath,kc,Vorkath,100,4", "Old one,kc,Zulrah,5,1",
            "Ghost,kc,Nobody,5,1", "Bad,vibes,,,", "vorkath,kc,Vorkath,1,1")


class TestImportRoute:
    async def test_preview_reports_every_row_and_writes_nothing(self, client, monkeypatch):
        s = _Session(_event(), labels=["Old one"])
        bumped = _wire(monkeypatch, s)
        r = await client.post(IMPORT, json={"csv": FILE})
        assert r.status_code == 200
        data = await r.get_json()
        assert [(row["line"], row["status"]) for row in data["rows"]] == [
            (2, "ok"), (3, "duplicate"), (4, "error"), (5, "error"), (6, "error")]
        assert "Nobody" in data["rows"][2]["message"]
        assert "isn't a task type" in data["rows"][3]["message"]
        assert "line 2" in data["rows"][4]["message"]
        assert data["summary"] == {"ok": 1, "duplicate": 1, "error": 3}
        assert data["applied"] is False and data["created"] == 0
        assert s.added == [] and not s.committed and bumped == []

    async def test_apply_creates_the_good_rows_privately_with_one_audit_entry(self, client, monkeypatch):
        s = _Session(_event(), labels=["Old one"])
        bumped = _wire(monkeypatch, s)
        r = await client.post(IMPORT, json={"csv": FILE, "apply": True})
        data = await r.get_json()
        assert data["created"] == 1 and data["applied"] is True
        tasks = [o for o in s.added if isinstance(o, EventTask)]
        assert len(tasks) == 1
        t = tasks[0]
        assert (t.label, t.type, t.points, t.visibility, t.event_id) == ("Vorkath", "kc_target", 4, "private", 1)
        audits = [o for o in s.added if not isinstance(o, EventTask)]
        assert len(audits) == 1 and audits[0].action == "event.task.import"
        assert s.committed and bumped == [1]

    async def test_apply_with_nothing_valid_commits_nothing(self, client, monkeypatch):
        s = _Session(_event())
        bumped = _wire(monkeypatch, s)
        r = await client.post(IMPORT, json={"csv": _csv(HEADER, "Bad,vibes,,,"), "apply": True})
        data = await r.get_json()
        assert data["created"] == 0 and not s.committed and bumped == []

    async def test_unreadable_file_is_a_422_with_the_reason(self, client, monkeypatch):
        _wire(monkeypatch, _Session(_event()))
        r = await client.post(IMPORT, json={"csv": "type,points\nkc,1\n"})
        assert r.status_code == 422
        assert "'label'" in (await r.get_json())["detail"]

    async def test_csv_must_be_text(self, client, monkeypatch):
        _wire(monkeypatch, _Session(_event()))
        r = await client.post(IMPORT, json={"csv": ["a"]})
        assert r.status_code == 422

    async def test_past_events_refuse_imports(self, client, monkeypatch):
        s = _Session(_event())
        _wire(monkeypatch, s, past=True)
        r = await client.post(IMPORT, json={"csv": FILE, "apply": True})
        assert r.status_code == 409 and s.added == []

    async def test_unknown_event(self, client, monkeypatch):
        _wire(monkeypatch, _Session(None))
        r = await client.post(IMPORT, json={"csv": FILE})
        assert r.status_code == 404


class TestExportRoute:
    async def test_exports_the_events_tasks_as_csv(self, client, monkeypatch):
        tasks = [EventTask(id=1, event_id=1, type="kc_target", label="Vorkath", target="Vorkath",
                           target_value=100, points=4, requires_confirmation=False),
                 EventTask(id=2, event_id=1, type="kc_target", label="Vorkath", target="Vorkath",
                           target_value=100, points=4, requires_confirmation=False,
                           config=json.dumps({"board_instance": True, "team_id": 3}))]
        _wire(monkeypatch, _Session(_event(), tasks=tasks))
        r = await client.get("/api/v1/events/1/tasks/export")
        data = await r.get_json()
        assert data["filename"] == "winter-bingo-2026-tasks.csv"
        assert data["count"] == 1
        parsed = tio.parse_csv(data["csv"])
        assert parsed.rows[0][1]["label"] == "Vorkath" and parsed.rows[0][1]["type"] == "kc"
        assert "no-store" in r.headers.get("Cache-Control", "")

    async def test_format_is_public(self, client):
        r = await client.get("/api/v1/event-tasks/import-format")
        assert r.status_code == 200
        assert (await r.get_json())["columns"][0]["key"] == "label"
