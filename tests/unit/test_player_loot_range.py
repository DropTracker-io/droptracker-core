"""Unit tests for the loot tracker's custom date range
(`GET /players/{id}/loot?start=YYYY-MM-DD&end=YYYY-MM-DD`).

Whole months come from the shared month cache, part-months are their own bounded
reads, and the two are folded together. Session and wiring are the all-time
suite's fakes, plus the bounds each read was given.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

import pytest

from tests.unit.test_player_loot_alltime import _FakeSession, _drop_row, _scan_sql, _wire, client  # noqa: F401
from web_api.routes import profiles

TODAY = date(2026, 7, 15)


class TestParseLootRange:
    def test_absent_is_no_range(self):
        assert profiles._parse_loot_range("", "", TODAY) == (None, None, None)

    def test_valid_range(self):
        assert profiles._parse_loot_range("2026-06-05", "2026-07-02", TODAY) == (
            date(2026, 6, 5), date(2026, 7, 2), None)

    def test_single_day(self):
        assert profiles._parse_loot_range("2026-07-15", "2026-07-15", TODAY)[2] is None

    def test_end_is_capped_at_today(self):
        assert profiles._parse_loot_range("2026-07-01", "2026-07-31", TODAY)[1] == TODAY

    @pytest.mark.parametrize("start,end", [
        ("2026-07-01", ""),
        ("", "2026-07-01"),
        ("2026-07-02", "2026-07-01"),
        ("2026-07-16", "2026-07-20"),
        ("2026-02-30", "2026-07-01"),
        ("202607", "202607"),
    ])
    def test_unusable_ranges_are_rejected(self, start, end):
        assert profiles._parse_loot_range(start, end, TODAY)[2]


class TestRangeSegments:
    def test_part_months_at_both_ends_and_whole_months_between(self):
        assert profiles._range_segments(date(2026, 4, 20), date(2026, 7, 3), TODAY) == [
            (202604, ("2026-04-20 00:00:00", "2026-05-01 00:00:00")),
            (202605, None),
            (202606, None),
            (202607, ("2026-07-01 00:00:00", "2026-07-04 00:00:00")),
        ]

    def test_end_day_is_inclusive(self):
        assert profiles._range_segments(date(2026, 7, 4), date(2026, 7, 4), TODAY) == [
            (202607, ("2026-07-04 00:00:00", "2026-07-05 00:00:00"))]

    def test_month_to_date_uses_the_live_month(self):
        assert profiles._range_segments(date(2026, 7, 1), TODAY, TODAY) == [(202607, None)]

    def test_december_and_leap_february_are_whole(self):
        assert profiles._range_segments(date(2025, 12, 1), date(2025, 12, 31), TODAY) == [(202512, None)]
        assert profiles._range_segments(date(2024, 2, 1), date(2024, 2, 29), TODAY) == [(202402, None)]
        assert profiles._range_segments(date(2024, 2, 1), date(2024, 2, 28), TODAY)[0][1] is not None


class _BoundsSession(_FakeSession):
    def __init__(self, **kw):
        super().__init__(**kw)
        self.bounds = []

    def execute(self, statement, params=None):
        if params and "start" in params:
            self.bounds.append((params["start"], params["end"]))
        return super().execute(statement, params)


class TestPlayerLootRangeRoute:
    async def test_reads_only_the_asked_for_days_and_folds_them(self, client, monkeypatch):  # noqa: F811
        s = _BoundsSession(item_rows=[_drop_row()], kill_rows=[(8061, 3)])
        _wire(monkeypatch, s)

        r = await client.get("/api/v1/players/42/loot?start=2025-01-30&end=2025-02-02")
        assert r.status_code == 200
        body = await r.get_json()
        assert (body["start"], body["end"]) == ("2025-01-30", "2025-02-02")
        assert body["partition"] == 202502
        assert body["all_time"] is False
        assert body["npcs"][0]["kills"] == 6
        assert body["npcs"][0]["items"][0]["quantity"] == 8
        assert "category" in body["npcs"][0]
        assert sorted(set(s.bounds)) == [
            ("2025-01-30 00:00:00", "2025-02-01 00:00:00"),
            ("2025-02-01 00:00:00", "2025-02-03 00:00:00"),
        ]
        for sql in _scan_sql(s):
            assert "ix_drops_player_id_date_added" in sql
        assert s.sql[-1] == "SET SESSION max_statement_time = 0"

    async def test_starts_reading_at_the_first_tracked_month(self, client, monkeypatch):  # noqa: F811
        s = _BoundsSession(earliest=202501)
        _wire(monkeypatch, s)

        r = await client.get("/api/v1/players/42/loot?start=2020-01-01&end=2025-01-10")
        assert (await r.get_json())["start"] == "2020-01-01"
        assert set(s.bounds) == {("2025-01-01 00:00:00", "2025-01-11 00:00:00")}

    async def test_range_before_the_first_drop_is_empty(self, client, monkeypatch):  # noqa: F811
        s = _BoundsSession(earliest=202501)
        _wire(monkeypatch, s)

        r = await client.get("/api/v1/players/42/loot?start=2024-01-01&end=2024-01-10")
        assert r.status_code == 200
        assert (await r.get_json())["npcs"] == []
        assert not s.bounds

    async def test_finished_range_is_served_from_redis(self, client, monkeypatch):  # noqa: F811
        s = _BoundsSession(item_rows=[_drop_row()])
        _wire(monkeypatch, s)
        store = {}
        monkeypatch.setattr(profiles, "_month_cache_get", store.get)
        monkeypatch.setattr(profiles, "_month_cache_set", lambda k, v, ttl: store.__setitem__(k, v))

        url = "/api/v1/players/42/loot?start=2025-01-05&end=2025-01-06"
        first = await (await client.get(url)).get_json()
        reads = len(s.bounds)
        assert await (await client.get(url)).get_json() == first
        assert len(s.bounds) == reads

    async def test_plain_month_payload_has_no_range_fields(self, client, monkeypatch):  # noqa: F811
        s = _BoundsSession()
        _wire(monkeypatch, s)
        body = await (await client.get("/api/v1/players/42/loot?partition=202501")).get_json()
        assert "start" not in body and "end" not in body

    @pytest.mark.parametrize("qs", [
        "start=2025-01-05",
        "start=2025-01-05&end=2025-01-01",
        "start=nope&end=2025-01-01",
        f"start={datetime.utcnow().date() + timedelta(days=2)}&end={datetime.utcnow().date() + timedelta(days=3)}",
    ])
    async def test_bad_range_is_400(self, client, monkeypatch, qs):  # noqa: F811
        s = _BoundsSession()
        _wire(monkeypatch, s)
        assert (await client.get(f"/api/v1/players/42/loot?{qs}")).status_code == 400
        assert not s.sql
