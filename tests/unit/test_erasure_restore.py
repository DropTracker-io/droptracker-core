"""db/erasure_restore: replaying a data-removal export (the 7-day undo)."""
from __future__ import annotations

import datetime as dt
import gzip
import importlib.util
import json
import pathlib
import sys
from types import SimpleNamespace

ROOT = pathlib.Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("erasure_restore_under_test",
                                               ROOT / "db/erasure_restore.py")
er = importlib.util.module_from_spec(_spec)
sys.modules["erasure_restore_under_test"] = er
_spec.loader.exec_module(er)


class FakeDB:
    """Just enough SQL for restore_rows: schema lookups, PK existence, writes."""

    def __init__(self, tables, existing=None):
        self.tables = tables          # {table: (pk, {col: type})}
        self.existing = existing or {}  # {table: set(pk values)}
        self.writes = []

    def execute(self, stmt, params=None):
        sql = str(stmt)
        if sql.startswith("SET FOREIGN_KEY_CHECKS"):
            self.writes.append(sql)
            return None
        if "information_schema.columns" in sql:
            t = self.tables.get(params["t"])
            rows = [(c, ty, "") for c, ty in (t[1].items() if t else [])]
            return SimpleNamespace(all=lambda: rows)
        if "key_column_usage" in sql:
            t = self.tables.get(params["t"])
            return SimpleNamespace(scalars=lambda: SimpleNamespace(
                all=lambda: [t[0]] if t and t[0] else []))
        if sql.startswith("SELECT"):
            table = sql.split("FROM `")[1].split("`")[0]
            have = [i for i in params["ids"] if i in self.existing.get(table, set())]
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: have))
        self.writes.append((sql.split(" ")[0] + (" IGNORE" if "IGNORE" in sql else ""),
                            sql, params))
        return None


def test_convert_round_trips_jsonable():
    assert er.convert("2026-11-30T12:00:00", "datetime") == dt.datetime(2026, 11, 30, 12)
    assert er.convert("2026-11-30", "date") == dt.date(2026, 11, 30)
    assert er.convert("00ff", "varbinary") == b"\x00\xff"
    assert er.convert("12.50", "decimal") == "12.50"
    assert er.convert(None, "datetime") is None
    assert er.convert(5, "int") == 5


def test_deleted_rows_insert_and_moved_rows_update():
    db = FakeDB({"players": ("player_id", {"player_id": "int", "player_name": "varchar"}),
                 "web_event_completions": ("id", {"id": "int", "player_id": "int",
                                                  "proof_url": "varchar"})},
                existing={"web_event_completions": {10}})
    lines = [("players", "delete", {"player_id": 5, "player_name": "Of Fury"}),
             ("web_event_completions", "reassign",
              {"id": 10, "player_id": 5, "proof_url": "https://x/p.png"})]
    stats = er.restore_rows(db, iter(lines), apply=True)
    assert stats["players"]["insert"] == 1 and stats["web_event_completions"]["update"] == 1
    kinds = [w[0] for w in db.writes if isinstance(w, tuple)]
    assert kinds == ["INSERT", "UPDATE"]
    upd = [w for w in db.writes if isinstance(w, tuple) and w[0] == "UPDATE"][0]
    assert upd[2]["c_player_id"] == 5 and upd[2]["c_proof_url"] == "https://x/p.png"
    # FK checks are always switched back on.
    assert db.writes[0] == "SET FOREIGN_KEY_CHECKS = 0"
    assert db.writes[-1] == "SET FOREIGN_KEY_CHECKS = 1"


def test_duplicate_pk_written_once_and_dry_run_writes_nothing():
    db = FakeDB({"pvp_kills": ("id", {"id": "int", "player_id": "int",
                                      "victim_player_id": "int"})})
    row = {"id": 1, "player_id": 5, "victim_player_id": 5}
    stats = er.restore_rows(db, iter([("pvp_kills", "delete", row)] * 2), apply=False)
    assert stats["pvp_kills"]["insert"] == 1 and db.writes == []


def test_dropped_table_and_column_are_reported_not_fatal():
    db = FakeDB({"drops": ("drop_id", {"drop_id": "int"})})
    lines = [("gone_table", "delete", {"id": 1}),
             ("drops", "delete", {"drop_id": 2, "old_col": "x"})]
    stats = er.restore_rows(db, iter(lines), apply=True)
    s = er.summarize(stats)
    assert s["missing_tables"] == ["gone_table"]
    assert s["skipped_columns"] == {"drops": ["old_col"]}
    ins = [w for w in db.writes if isinstance(w, tuple)][0]
    assert ins[2] == [{"c_drop_id": 2}]


def test_table_without_pk_uses_insert_ignore():
    db = FakeDB({"assoc": (None, {"a": "int", "b": "int"})})
    er.restore_rows(db, iter([("assoc", "delete", {"a": 1, "b": 2})]), apply=True)
    assert [w[0] for w in db.writes if isinstance(w, tuple)] == ["INSERT IGNORE"]


def test_read_export(tmp_path):
    path = tmp_path / "x.jsonl.gz"
    with gzip.open(path, "wt") as fh:
        fh.write(json.dumps({"table": "players", "action": "delete", "row": {"player_id": 1}}))
        fh.write("\n\n")
    assert list(er.read_export(str(path))) == [("players", "delete", {"player_id": 1})]
