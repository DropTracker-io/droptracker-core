"""Clan join dates: ours, moved back to WOM's only where WOM's are older (ticket #574)."""
from datetime import datetime, timezone

from db.member_join_dates import earlier_dates, join_dates

OURS = datetime(2026, 12, 20, 10, 0, 0)


def test_row_without_a_date_takes_woms():
    wom = {501: datetime(2026, 12, 3, 8, 30, 0, tzinfo=timezone.utc)}
    assert earlier_dates([(1, 501, None)], wom) == [(1, datetime(2026, 12, 3, 8, 30, 0))]


def test_older_wom_date_replaces_ours():
    wom = {501: datetime(2026, 10, 7, 6, 18, 20, 123000, tzinfo=timezone.utc)}
    assert earlier_dates([(1, 501, OURS)], wom) == [(1, datetime(2026, 10, 7, 6, 18, 20))]


def test_our_date_stands_when_wom_is_newer_or_equal():
    wom = {501: datetime(2026, 12, 24, tzinfo=timezone.utc), 502: OURS.replace(tzinfo=timezone.utc)}
    assert earlier_dates([(1, 501, OURS), (2, 502, OURS)], wom) == []


def test_members_wom_does_not_date_are_left_alone():
    assert earlier_dates([(1, 501, None), (2, None, None), (3, 503, None)], {503: None}) == []


def test_join_dates_are_empty_before_the_migration():
    class NoColumn:
        def execute(self, *_a, **_k):
            raise RuntimeError("Unknown column 'joined_at'")

    assert join_dates(NoColumn(), 7) == {}
