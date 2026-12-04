"""Projected partial points on the standings payloads (web169a, suggestion #261).

The pure helpers the event routes use to fold the projection into a team
row's score (or set it beside it) and to rank on the folded score.
"""
from __future__ import annotations

from types import SimpleNamespace

import web_api.routes.events as evr


def _team(tid, score):
    return SimpleNamespace(id=tid, score=score)


class TestPartialFields:
    def test_nothing_projected_is_the_plain_score(self):
        assert evr._partial_fields(20, 0, "folded") == {"score": 20}
        assert evr._partial_fields(20, 0, "separate") == {"score": 20}

    def test_folded_adds_it_in(self):
        assert evr._partial_fields(20, 6, "folded") == {
            "score": 26, "score_banked": 20, "partial_projected": 6}

    def test_separate_keeps_the_banked_score(self):
        assert evr._partial_fields(20, 6, "separate") == {
            "score": 20, "score_banked": 20, "partial_projected": 6}

    def test_unknown_mode_reads_as_folded(self):
        assert evr._partial_display(None) == "folded"
        assert evr._partial_display("bogus") == "folded"
        assert evr._partial_display("separate") == "separate"


class TestRank:
    def test_folded_projection_can_reorder(self):
        a, b = _team(1, 20), _team(2, 18)
        assert [t.id for t in evr._rank_with_partial([a, b], {2: 5}, "folded")] == [2, 1]

    def test_separate_keeps_the_stored_order(self):
        a, b = _team(1, 20), _team(2, 18)
        assert [t.id for t in evr._rank_with_partial([a, b], {2: 5}, "separate")] == [1, 2]

    def test_ties_break_on_id(self):
        a, b = _team(1, 20), _team(2, 18)
        assert [t.id for t in evr._rank_with_partial([a, b], {2: 2}, "folded")] == [1, 2]


def test_projection_skipped_when_setting_off():
    ev = SimpleNamespace(id=1, partial_points=False)
    assert evr._projected_partial(None, ev) == {}
