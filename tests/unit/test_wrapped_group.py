"""Clan Wrapped and the event history both stories share: the pure halves of
services/wrapped_group.py and services/wrapped_events.py.

Covers what decides what a clan (or a player) is told about its year: event
placings, how credited drops are summarised, which events count, how rare
moments rank, the yearly awards fold, the clan rank and which slides make the
story. The SQL halves need a live DB.

Loaded from the file path like test_wrapped.py. wrapped_group imports
``services.recap`` and ``services.wrapped``; the conftest stub for
``services`` is a mock, so the real modules are plugged into it just for the
load.
"""

import importlib.util
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, os.path.join(_ROOT, rel))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


events = _load("_wrapped_events_under_test", "services/wrapped_events.py")
_recap = _load("_recap_for_group_test", "services/recap.py")
_wrapped = _load("_wrapped_for_group_test", "services/wrapped.py")

_services = sys.modules["services"]
_saved = {k: getattr(_services, k, None) for k in ("recap", "wrapped")}
_services.recap, _services.wrapped = _recap, _wrapped
try:
    group = _load("_wrapped_group_under_test", "services/wrapped_group.py")
finally:
    for k, v in _saved.items():
        setattr(_services, k, v)


# --------------------------------------------------------------------------- #
# wrapped_events
# --------------------------------------------------------------------------- #
class TestPlaces:
    def test_competition_ranking_shares_ties(self):
        assert events.places({1: 50, 2: 30, 3: 30, 4: 10}) == {1: 1, 2: 2, 3: 2, 4: 4}

    def test_single_team(self):
        assert events.places({9: 0}) == {9: 1}


class TestSummarizeDrops:
    ROWS = [
        {"item_id": 1, "name": "Twisted bow", "value": 1_400_000_000, "player_id": 10},
        {"item_id": 2, "name": "Rondache", "value": 5_000_000, "player_id": 11},
        {"item_id": 2, "name": "Rondache", "value": 5_400_000, "player_id": 12},
        {"item_id": 3, "name": "Crown", "value": 3_000_000, "player_id": 10},
        {"item_id": 4, "name": "Bones", "value": 100, "player_id": 10},
    ]

    def test_counts_every_drop_and_groups_items(self):
        out = events.summarize_drops(self.ROWS, names={10: "a", 11: "b", 12: "c"})
        assert out["count"] == 5
        assert out["value"] == sum(r["value"] for r in self.ROWS)
        assert [t["name"] for t in out["top"]] == ["Twisted bow", "Rondache", "Crown"]
        rondache = out["top"][1]
        assert rondache["count"] == 2
        # The most valuable copy names who got it.
        assert rondache["value"] == 5_400_000 and rondache["player"] == "c"

    def test_no_names_means_no_player_field(self):
        out = events.summarize_drops(self.ROWS[:1])
        assert "player" not in out["top"][0]

    def test_empty(self):
        assert events.summarize_drops([]) == {"count": 0, "value": 0, "top": []}


class TestTestEvents:
    def test_named_tests_are_skipped(self):
        for name in ("Bingo Test", "Bingo Extravaganza (Droptracker Test)", "Board Tester",
                     "Bingo Testing", "Weekend Warrior Stress Test", "test"):
            assert events.is_test_event(name), name

    def test_real_names_are_kept(self):
        for name in ("Turkey Gobbler", "Contest of Champions", "Protest Bingo", None, ""):
            assert not events.is_test_event(name), name


def test_kind_labels():
    assert events.kind_label("botw") == "Boss of the Week"
    assert events.kind_label("something_new")  # never blank


# --------------------------------------------------------------------------- #
# wrapped_group
# --------------------------------------------------------------------------- #
class TestMomentScore:
    def test_mega_rare_beats_any_table_odds(self):
        mega = group.moment_score(None, True, False, False, False, 1)
        rare = group.moment_score(30_000, False, False, False, False, 1)
        assert mega > rare

    def test_ironman_and_first_lift_the_same_drop(self):
        plain = group.moment_score(5_000, False, False, False, False, 10_000_000)
        iron = group.moment_score(5_000, False, True, False, False, 10_000_000)
        iron_first = group.moment_score(5_000, False, True, True, True, 10_000_000)
        assert plain < iron < iron_first

    def test_no_bonus_lifts_a_rare_drop_over_a_mega_rare(self):
        iron_first_gilded = group.moment_score(32_258, False, True, True, True, 50_000_000)
        main_tbow = group.moment_score(None, True, False, False, False, 1_400_000_000)
        assert main_tbow > iron_first_gilded

    def test_value_is_only_a_tie_breaker(self):
        # A rarer cheap drop outranks a commoner expensive one.
        assert (group.moment_score(8_000, False, False, False, False, 1_000)
                > group.moment_score(600, False, False, False, False, 2_000_000_000))


class TestMemberYearLoot:
    def test_floored_clan_sums_monthly_top_members(self):
        months = [
            ("2026-01", {"item_floor": 1_000_000,
                         "top_members": [{"player_id": 1, "loot": 10}, {"player_id": 2, "loot": 5}]}),
            ("2026-02", {"item_floor": 1_000_000,
                         "top_members": [{"player_id": 1, "loot": 7}]}),
        ]
        assert group._member_year_loot([1, 2], months) == {1: 17, 2: 5}


class TestAwards:
    def test_folds_months_and_skips_unknown_and_zero(self):
        def month(entries_by_key):
            return {"standouts": {"categories": [
                {"key": k, "label": k.title(), "entries": [
                    {"player_id": p, "value": v} for p, v in entries]}
                for k, entries in entries_by_key.items()]}}

        months = [
            ("2026-01", month({"pbs": [(1, 10), (2, 8)], "loot": [(1, 999)]})),
            ("2026-02", month({"pbs": [(2, 5)], "pets": [(3, 0)]})),
        ]
        out = group._fold_awards(months, {1: "one", 2: "two"})
        assert [a["key"] for a in out] == ["pbs"]          # loot isn't an award, 0 pets dropped
        assert out[0]["player_id"] == 2 and out[0]["value"] == 13 and out[0]["name"] == "two"


class TestRanks:
    def test_rank_by_loot(self):
        payloads = {g: {"facts": {"loot": {"total": t}}} for g, t in ((1, 5), (2, 50), (3, 20))}
        group.apply_ranks(payloads)
        assert [payloads[g]["facts"]["rank"]["position"] for g in (2, 3, 1)] == [1, 2, 3]
        assert payloads[2]["facts"]["rank"]["of"] == 3
        assert payloads[2]["facts"]["rank"]["top_percent"] > 0


def _facts(**over):
    f = {
        "clan": {"members_active": 50},
        "loot": {"by_month": [{"period": f"2026-{m:02d}", "loot": 1} for m in range(1, 13)],
                 "biggest_drops": [{"item": "Twisted bow"}], "top_npcs": [{"npc_id": 1}],
                 "raid_share": 0.1, "ehb": 100},
        "members": [{"player_id": 1}, {"player_id": 2}],
        "moments": [{"mega": True}, {"mega": False}],
        "clan_log": {"count": 5},
        "pets": {"total": 3, "kinds": 2, "list": [{"pet": "Olmlet", "count": 2}, {"pet": "Vorki", "count": 1}]},
        "achievements": {"pbs": 3, "pets": 1},
        "awards": [{"key": "pbs"}, {"key": "cas"}],
        "events": [{"participants": 30, "hosted": True}, {"participants": 10}],
        "habits": {"prime_hour": 20, "night_share": 0.1},
    }
    f.update(over)
    return f


class TestSlides:
    def test_full_story_keeps_bookends_and_order(self):
        slides = group.build_slides(_facts())
        kinds = [s["kind"] for s in slides]
        assert kinds[:2] == ["intro", "total_loot"] and kinds[-2:] == ["persona", "summary"]
        assert len(slides) <= group.MAX_SLIDES
        # One slide per event, in order, each carrying its index.
        assert [s["index"] for s in slides if s["kind"] == "event"] == [0, 1]

    def test_quiet_clan_gets_only_what_it_has(self):
        f = _facts(moments=[], clan_log={}, pets={}, awards=[], events=[], members=[],
                   loot={"by_month": [], "biggest_drops": [], "top_npcs": []}, habits={},
                   achievements={})
        assert [s["kind"] for s in group.build_slides(f)] == [
            "intro", "total_loot", "persona", "summary"]

    def test_one_event_gets_its_slide_but_no_overview(self):
        kinds = [s["kind"] for s in group.build_slides(_facts(events=[{"participants": 12}]))]
        assert "event" in kinds and "events" not in kinds

    def test_slide_cap(self):
        many = _facts(events=[{"participants": 40}] * 6)
        assert len(group.build_slides(many)) <= group.MAX_SLIDES


class TestPersona:
    def test_raid_clan(self):
        p = group.pick_persona(_facts(loot={"raid_share": 0.6}, events=[], achievements={}))
        assert p["key"] == "raid_clan"

    def test_fallback(self):
        p = group.pick_persona({"clan": {"members_active": 10}})
        assert p["key"] == "fellowship"


class TestMonthCards:
    def test_a_failing_month_is_skipped_not_fatal(self, monkeypatch):
        calls = []

        def compute(session, gid, period):
            calls.append(period)
            if period == "2026-02":
                raise TimeoutError("read timed out")
            return {"totals": {"drops": 100}}

        monkeypatch.setattr(group.recap, "load_snapshot", lambda *a: None)
        monkeypatch.setattr(group.recap, "compute_group_month", compute)

        class _S:
            def rollback(self):
                calls.append("rollback")

        skipped = []
        from datetime import date
        months = group._month_cards(_S(), 7, 2026, date(2026, 3, 15), False, skipped)
        assert [p for p, _ in months] == ["2026-01", "2026-03"]
        assert skipped == ["2026-02"]
        assert "rollback" in calls

    def test_a_synthetic_group_still_stops_the_story(self, monkeypatch):
        import pytest

        def compute(session, gid, period):
            raise group.recap.RosterTooLarge("too big")

        monkeypatch.setattr(group.recap, "load_snapshot", lambda *a: None)
        monkeypatch.setattr(group.recap, "compute_group_month", compute)
        with pytest.raises(group.recap.RosterTooLarge):
            group._month_cards(object(), 2, 2026, None, False, [])


class TestPickMoments:
    @staticmethod
    def _m(pid, item, iron):
        return {"player_id": pid, "item_id": item, "account_type": "ironman" if iron else None}

    def test_ironmen_fill_at_most_half(self):
        scored = [self._m(i, 100 + i, True) for i in range(6)] + [self._m(50 + i, 200 + i, False) for i in range(6)]
        kept = group.pick_moments(scored, kept_n=6)
        assert len(kept) == 6
        assert sum(1 for m in kept if m["account_type"]) == 3

    def test_one_per_item_and_player(self):
        scored = [self._m(1, 10, False), self._m(1, 11, False), self._m(2, 10, False), self._m(3, 12, False)]
        kept = group.pick_moments(scored, kept_n=5)
        assert [(m["player_id"], m["item_id"]) for m in kept] == [(1, 10), (3, 12)]


def test_grind_score_rewards_dryness():
    assert group.grind_score(10, False) > group.grind_score(3, False)
    assert group.grind_score(3, True) > group.grind_score(3, False)


skills = _load("_wrapped_skills_under_test", "services/wrapped_skills.py")


class TestSkills:
    def test_xp_table(self):
        assert skills.XP_99 == 13_034_431
        assert skills.level_for_xp(0) == 1
        assert skills.level_for_xp(83) == 2
        assert skills.level_for_xp(13_034_430) == 98
        assert skills.level_for_xp(200_000_000) == 99

    def test_player_year_levels_and_99s(self):
        months = {
            "2026-01": {"overall": [1_000_000, 0, 0], "slayer": [1_000_000, 12_500_000, 13_500_000]},
            "2026-03": {"overall": [500_000, 0, 0], "slayer": [500_000, 13_500_000, 14_000_000],
                        "agility": [83, 0, 83]},
            "2026-04": {"sailing": [10, -1, 10]},   # unranked at the start: unknown
        }
        y = skills.player_year(months)
        assert y["xp"] == 1_500_000
        assert y["nines"] == [("slayer", "2026-01")]
        assert y["levels"] == 1 + 1          # slayer 98 -> 99, agility 1 -> 2

    def test_maxed_needs_every_skill_now_and_a_99_this_year(self):
        all99 = {"skills": {s: [skills.XP_99, 99] for s in skills.SKILLS}}
        per = {
            1: {"2026-05": {"overall": [9, 0, 0], "sailing": [9, skills.XP_99 - 9, skills.XP_99]}},
            2: {"2026-05": {"overall": [9, 0, 0], "attack": [9, 0, 9]}},  # no 99 this year
        }
        out = skills.summarize_clan(per, {1: "maxer", 2: "old max"}, {1: all99, 2: all99}, {})
        assert out["maxed"] == [{"name": "maxer", "month": "2026-05"}]
        assert out["new_99s"]["count"] == 1 and out["new_99s"]["top_skill"] == "Sailing"

    def test_not_maxed_without_levels_we_hold(self):
        per = {1: {"2026-05": {"overall": [9, 0, 0], "sailing": [9, skills.XP_99 - 9, skills.XP_99]}}}
        assert skills.summarize_clan(per, {1: "x"}, {}, {})["maxed"] == []

    def test_skills_rank_by_clan_xp(self):
        per = {
            1: {"2026-01": {"overall": [300, 0, 0], "slayer": [200, 0, 200], "agility": [100, 0, 100]}},
            2: {"2026-01": {"overall": [500, 0, 0], "agility": [500, 0, 500]}},
        }
        out = skills.summarize_clan(per, {1: "a", 2: "b"}, {}, {})
        assert [x["slug"] for x in out["skills"]] == ["agility", "slayer"]
        assert out["skills"][0]["top"] == {"name": "b", "xp": 500}
        assert out["xp"] == 800 and out["top_xp"][0]["name"] == "b"


bf = _load("_backfill_under_test", "scripts/backfill_wom_year.py")


class TestBackfillPlan:
    MONTHS = [f"2026-{m:02d}" for m in range(1, 12)]

    def test_fetches_empty_and_thin_months_only(self):
        cov = {"2026-09": 271, "2026-10": 276, "2026-11": 1}
        todo = bf.months_to_fetch(cov, self.MONTHS, set())
        assert "2026-11" in todo and "2026-09" not in todo and "2026-10" not in todo
        assert todo[:8] == self.MONTHS[:8]

    def test_never_refetches_what_it_already_fetched(self):
        cov = {"2026-11": 1, "2026-10": 276}
        assert "2026-11" not in bf.months_to_fetch(cov, self.MONTHS, {"2026-11"})

    def test_a_small_clan_is_not_thin(self):
        cov = {"2026-01": 3, "2026-02": 1}
        assert bf.months_to_fetch(cov, ["2026-01", "2026-02"], set()) == []

    def test_current_month_is_never_fetched(self):
        from datetime import date
        assert bf.closed_months(2026, date(2026, 12, 17))[-1] == "2026-11"
        assert bf.closed_months(2026, date(2027, 1, 2))[-1] == "2026-12"


# --------------------------------------------------------------------------- #
# Spares and available pages (the clan designer's raw material)
# --------------------------------------------------------------------------- #

def test_spares_follow_the_shown_entries_without_repeating_items_or_players():
    scored = [{"player_id": p, "item_id": i, "account_type": None, "score": 10 - n}
              for n, (p, i) in enumerate([(1, 100), (2, 101), (1, 102), (3, 100), (4, 103), (5, 104)])]
    out = group.with_spares(scored, 2)
    shown, spares = out[:2], out[2:]
    assert [(m["player_id"], m["item_id"]) for m in shown] == [(1, 100), (2, 101)]
    assert all(m["player_id"] not in (1, 2) and m["item_id"] not in (100, 101) for m in spares)
    assert [(m["player_id"], m["item_id"]) for m in spares] == [(4, 103), (5, 104)]


def test_available_pages_include_every_page_with_data_and_more_events():
    facts = {"events": [{"participants": 10}] * 6}
    avail = group.available_slides(facts)
    events = [s for s in avail if s["kind"] == "event"]
    assert len(events) == 6
    built = [s for s in group.build_slides(facts) if s["kind"] == "event"]
    assert len(built) <= group.EVENT_SLIDES_MAX
