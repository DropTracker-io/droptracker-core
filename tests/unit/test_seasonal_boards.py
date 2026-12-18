"""utils/seasonal_boards: which days a season runs, who gets it, and the
fallbacks that keep a group on its own style."""

from datetime import date
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from utils import seasonal_boards as sb


class TestActiveSeason:
    @pytest.mark.parametrize("day", [date(2026, 12, 19), date(2026, 12, 25), date(2026, 12, 31)])
    def test_christmas_window_inclusive(self, day):
        assert sb.active_season(day).key == "christmas"

    @pytest.mark.parametrize("day", [date(2026, 12, 18), date(2027, 1, 1), date(2026, 7, 4)])
    def test_outside_window(self, day):
        assert sb.active_season(day) is None

    def test_windows_do_not_wrap_the_year(self):
        for season in sb.SEASONS:
            assert season.start <= season.end, season.key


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


def _session_returning(row):
    session = MagicMock()
    session.query.return_value.filter.return_value.order_by.return_value.first.return_value = row
    return session


class TestSeasonalStyle:
    XMAS = date(2026, 12, 24)

    def test_opted_out_never_queries(self):
        session = _session_returning(None)
        assert sb.seasonal_style(session, {"seasonal_boards": "0"}, self.XMAS) is None
        session.query.assert_not_called()

    def test_out_of_season_never_queries(self):
        session = _session_returning(None)
        assert sb.seasonal_style(session, {"seasonal_boards": "1"}, date(2026, 11, 1)) is None
        session.query.assert_not_called()

    def test_in_season_returns_row(self, tmp_path):
        art = tmp_path / "christmas.png"
        art.write_bytes(b"png")
        row = SimpleNamespace(id=81, local_url=str(art))
        assert sb.seasonal_style(_session_returning(row), {"seasonal_boards": "1"}, self.XMAS) is row

    def test_missing_row_falls_back(self):
        assert sb.seasonal_style(_session_returning(None), {"seasonal_boards": "1"}, self.XMAS) is None

    def test_missing_art_falls_back(self, tmp_path):
        row = SimpleNamespace(id=81, local_url=str(tmp_path / "gone.png"))
        assert sb.seasonal_style(_session_returning(row), {"seasonal_boards": "1"}, self.XMAS) is None
