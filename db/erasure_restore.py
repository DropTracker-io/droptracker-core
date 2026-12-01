"""Put erased rows back from a data-removal export (the 7-day undo).

``services/data_removal.py`` writes every row an erase deletes or changes to a
gzip JSON-lines export before it runs (``db/player_erasure.export_rows`` for a
player, ``export_group_rows`` for a group). Each line is
``{"table": ..., "action": ..., "row": {...}}`` holding the row as it was
*before* the erase, so one rule restores every action:

* the row's primary key no longer exists (it was deleted): INSERT it;
* it still exists (it was moved to a placeholder, unlinked or nulled):
  UPDATE it back to the exported values.

Rows of a table without a single-column primary key are INSERT IGNOREd.

Foreign-key checks are off for the restore's own transaction only: the export
is one consistent snapshot, and lines are not in parent-first order (a
re-pointed event row comes before nothing that it needs, but drops can come
before the ``players`` row they hang off). Everything a restored row points at
outside the export (items, NPCs, other groups) was never touched by the erase.

What an export cannot bring back: screenshots and 3D models deleted from B2
and disk, Redis state (rebuilt by the caller), the anonymized Discord posts,
archived stat-snapshot days. Callers say so.

A unique key the restore collides with (the plugin re-created the player
under a new id, say) raises, and the caller's transaction rolls back whole.
"""
from __future__ import annotations

import datetime as _dt
import gzip
import json
from collections import defaultdict

from sqlalchemy import bindparam, text

BATCH = 1000

_DATETIME_TYPES = {"datetime", "timestamp"}
_BINARY_TYPES = {"binary", "varbinary", "tinyblob", "blob", "mediumblob", "longblob"}


def read_export(path: str):
    """Yield ``(table, action, row)`` from an export file."""
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            obj = json.loads(line)
            yield obj["table"], obj.get("action"), obj["row"]


class _Schema:
    """Per-table column facts, read once from information_schema."""

    def __init__(self, s):
        self.s = s
        self._cols: dict = {}
        self._pk: dict = {}

    def columns(self, table: str) -> dict:
        """{column: data_type} for the columns a restore may write (generated
        columns excluded). Empty when the table no longer exists."""
        if table not in self._cols:
            rows = self.s.execute(text(
                "SELECT column_name, data_type, extra FROM information_schema.columns "
                "WHERE table_schema = DATABASE() AND table_name = :t"
            ), {"t": table}).all()
            self._cols[table] = {
                r[0]: (r[1] or "").lower() for r in rows
                if "GENERATED" not in (r[2] or "").upper()
                and "VIRTUAL" not in (r[2] or "").upper()
                and "STORED" not in (r[2] or "").upper()
            }
        return self._cols[table]

    def pk(self, table: str) -> str | None:
        if table not in self._pk:
            rows = self.s.execute(text(
                "SELECT column_name FROM information_schema.key_column_usage "
                "WHERE table_schema = DATABASE() AND table_name = :t "
                "AND constraint_name = 'PRIMARY'"
            ), {"t": table}).scalars().all()
            self._pk[table] = rows[0] if len(rows) == 1 else None
        return self._pk[table]


def convert(value, data_type: str):
    """Undo ``player_erasure._jsonable`` for one value. Pure."""
    if value is None or not isinstance(value, str):
        return value
    if data_type in _DATETIME_TYPES:
        try:
            return _dt.datetime.fromisoformat(value)
        except ValueError:
            return value
    if data_type == "date":
        try:
            return _dt.date.fromisoformat(value[:10])
        except ValueError:
            return value
    if data_type in _BINARY_TYPES:
        try:
            return bytes.fromhex(value)
        except ValueError:
            return value.encode()
    return value


def _prepare(row: dict, cols: dict) -> dict:
    return {k: convert(v, cols[k]) for k, v in row.items() if k in cols}


def _flush(s, schema: _Schema, table: str, rows: list[dict], apply: bool, out: dict) -> None:
    cols = schema.columns(table)
    stats = out.setdefault(table, {"insert": 0, "update": 0, "skipped_columns": []})
    if not cols:
        stats["missing_table"] = True
        return
    gone = sorted({k for r in rows for k in r} - set(cols))
    if gone:
        stats["skipped_columns"] = sorted(set(stats["skipped_columns"]) | set(gone))
    pk = schema.pk(table)

    if pk is None:
        stats["insert"] += len(rows)
        if apply:
            _insert_many(s, table, [_prepare(r, cols) for r in rows], "INSERT IGNORE")
        return

    # One row per primary key: a row exported under two columns (a PvP kill
    # where the player is both sides) appears twice.
    by_pk: dict = {}
    for r in rows:
        if pk in r:
            by_pk[r[pk]] = r
    if not by_pk:
        return
    existing = set(s.execute(
        text(f"SELECT `{pk}` FROM `{table}` WHERE `{pk}` IN :ids")
        .bindparams(bindparam("ids", expanding=True)), {"ids": list(by_pk)}
    ).scalars().all())
    existing = {str(v) for v in existing}
    inserts = [r for k, r in by_pk.items() if str(k) not in existing]
    updates = [r for k, r in by_pk.items() if str(k) in existing]
    stats["insert"] += len(inserts)
    stats["update"] += len(updates)
    if not apply:
        return
    _insert_many(s, table, [_prepare(r, cols) for r in inserts], "INSERT")
    for r in updates:
        data = _prepare(r, cols)
        sets = [c for c in data if c != pk]
        if not sets:
            continue
        s.execute(text(
            f"UPDATE `{table}` SET " + ", ".join(f"`{c}` = :{_p(c)}" for c in sets)
            + f" WHERE `{pk}` = :__pk"
        ), {**{_p(c): data[c] for c in sets}, "__pk": data[pk]})


def _insert_many(s, table: str, rows: list[dict], verb: str) -> None:
    """One executemany per distinct column set (rows of one table normally
    share theirs)."""
    groups: dict = defaultdict(list)
    for data in rows:
        groups[tuple(data)].append(data)
    for names, batch in groups.items():
        s.execute(text(
            f"{verb} INTO `{table}` (" + ", ".join(f"`{c}`" for c in names) + ") VALUES ("
            + ", ".join(f":{_p(c)}" for c in names) + ")"
        ), [{_p(c): d[c] for c in names} for d in batch])


def _p(col: str) -> str:
    """A bind-parameter name for any column name."""
    return "c_" + "".join(ch if ch.isalnum() else "_" for ch in col)


def restore_rows(s, lines, *, apply: bool) -> dict:
    """Restore every exported row. ``lines`` yields ``(table, action, row)``.

    Returns ``{table: {"insert": n, "update": n, ...}}``. With ``apply`` the
    writes happen in ``s``'s transaction; the caller commits or rolls back.
    Foreign-key checks are switched off for this connection while it runs
    and always switched back on.
    """
    schema = _Schema(s)
    out: dict = {}
    pending: dict = defaultdict(list)
    if apply:
        s.execute(text("SET FOREIGN_KEY_CHECKS = 0"))
    try:
        for table, _action, row in lines:
            pending[table].append(row)
            if len(pending[table]) >= BATCH:
                _flush(s, schema, table, pending.pop(table), apply, out)
        for table, rows in pending.items():
            _flush(s, schema, table, rows, apply, out)
    finally:
        if apply:
            s.execute(text("SET FOREIGN_KEY_CHECKS = 1"))
    return out


def summarize(stats: dict) -> dict:
    """Totals for a status line: inserted / updated rows, and tables or
    columns the schema no longer has (those values were not restored)."""
    return {
        "inserted": sum(v.get("insert", 0) for v in stats.values()),
        "updated": sum(v.get("update", 0) for v in stats.values()),
        "missing_tables": sorted(t for t, v in stats.items() if v.get("missing_table")),
        "skipped_columns": {t: v["skipped_columns"] for t, v in stats.items()
                            if v.get("skipped_columns")},
    }
