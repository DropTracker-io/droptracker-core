"""utils/seasonal_boards: which days a season runs (including across New
Year), which season wins an overlap, who gets it, and the fallbacks that keep
a group on its own style."""

from datetime import date
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from utils import seasonal_boards as sb


def season(id=1, month=12, day=25, before=6, after=6, enabled=True, style_id=81):
    return SimpleNamespace(id=id, month=month, day=day, days_before=before,
                           days_after=after, enabled=enabled, style_id=style_id)


XMAS = season()
HALLOWEEN = season(id=2, month=10, day=31, style_id=6)


class TestWindows:
    @pytest.mark.parametrize("day", [date(2026, 12, 19), date(2026, 12, 25), date(2026, 12, 31)])
    def test_christmas_inclusive(self, day):
        assert sb.current_window(XMAS, day) is not None

    @pytest.mark.parametrize("day", [date(2026, 12, 18), date(2027, 1, 1)])
    def test_christmas_outside(self, day):
        assert sb.current_window(XMAS, day) is None

    @pytest.mark.parametrize("day,inside", [
        (date(2026, 10, 24), False), (date(2026, 10, 25), True),
        (date(2026, 11, 6), True), (date(2026, 11, 7), False),
    ])
    def test_halloween_crosses_month(self, day, inside):
        assert (sb.current_window(HALLOWEEN, day) is not None) == inside

    def test_window_crosses_new_year_from_both_sides(self):
        ny = season(month=1, day=1, before=3, after=3)
        assert sb.current_window(ny, date(2026, 12, 29)).holiday == date(2027, 1, 1)
        assert sb.current_window(ny, date(2027, 1, 4)).holiday == date(2027, 1, 1)
        assert sb.current_window(ny, date(2027, 1, 5)) is None

    def test_leap_day_falls_back_to_28th(self):
        leap = season(month=2, day=29, before=0, after=0)
        assert sb.current_window(leap, date(2027, 2, 28)) is not None
        assert sb.current_window(leap, date(2028, 2, 29)) is not None

    def test_next_window(self):
        w = sb.next_window(XMAS, date(2026, 7, 1))
        assert (w.start, w.end) == (date(2026, 12, 19), date(2026, 12, 31))
        assert sb.next_window(XMAS, date(2027, 1, 1)).start == date(2027, 12, 19)
        assert sb.next_window(XMAS, date(2026, 12, 20)).start == date(2026, 12, 19)


class TestPickSeason:
    def test_disabled_season_never_shows(self):
        assert sb.pick_season([season(enabled=False)], date(2026, 12, 25)) is None

    def test_nearest_holiday_wins_overlap(self):
        ny = season(id=3, month=1, day=1, before=10, after=3)
        assert sb.pick_season([XMAS, ny], date(2026, 12, 24)) is XMAS
        assert sb.pick_season([XMAS, ny], date(2026, 12, 30)) is ny

    def test_tie_goes_to_lowest_id(self):
        a, b = season(id=5), season(id=4)
        assert sb.pick_season([a, b], date(2026, 12, 25)) is b


class TestValidateWindow:
    def test_ok(self):
        assert sb.validate_window(2, 29, 0, 90) is None

    @pytest.mark.parametrize("args", [
        (13, 1, 6, 6), (0, 1, 6, 6), (4, 31, 6, 6), (12, 25, -1, 6),
        (12, 25, 6, 91), ("12", 25, 6, 6), (12, 25, True, 6),
    ])
    def test_rejects(self, args):
        assert sb.validate_window(*args)


class TestWantsSeasonal:
    @pytest.mark.parametrize("value", ["1", "true", "True", "on", True])
    def test_on(self, value):
        assert sb.wants_seasonal({"seasonal_boards": value})

    @pytest.mark.parametrize("value", ["0", "", None, "false", False])
    def test_off(self, value):
        assert not sb.wants_seasonal({"seasonal_boards": value})

    def test_missing_key_is_off(self):
        assert not sb.wants_seasonal({})
        assert not sb.wants_seasonal(None)


def _session(seasons, style):
    session = MagicMock()
    q = session.query.return_value
    q.filter.return_value.all.return_value = seasons
    q.filter.return_value.first.return_value = style
    return session


class TestSeasonalStyle:
    DAY = date(2026, 12, 24)

    def test_opted_out_never_queries(self):
        session = _session([XMAS], None)
        assert sb.seasonal_style(session, {"seasonal_boards": "0"}, self.DAY) is None
        session.query.assert_not_called()

    def test_in_season_returns_style(self, tmp_path):
        art = tmp_path / "christmas.png"
        art.write_bytes(b"png")
        style = SimpleNamespace(id=81, local_url=str(art))
        assert sb.seasonal_style(_session([XMAS], style), {"seasonal_boards": "1"}, self.DAY) is style

    def test_out_of_season(self, tmp_path):
        style = SimpleNamespace(id=81, local_url=str(tmp_path))
        assert sb.seasonal_style(_session([XMAS], style), {"seasonal_boards": "1"},
                                 date(2026, 11, 20)) is None

    def test_missing_art_falls_back(self, tmp_path):
        style = SimpleNamespace(id=81, local_url=str(tmp_path / "gone.png"))
        assert sb.seasonal_style(_session([XMAS], style), {"seasonal_boards": "1"}, self.DAY) is None

    def test_database_error_falls_back(self):
        session = MagicMock()
        session.query.side_effect = RuntimeError("table missing")
        assert sb.seasonal_style(session, {"seasonal_boards": "1"}, self.DAY) is None
