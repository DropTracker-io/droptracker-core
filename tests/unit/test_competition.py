"""Unit tests for services/competition.py — the pure SOTW/BOTW scoring module
(config parsing, ledger folds with per-player bonus caps, standings merge,
display helpers). Loaded by file path so the conftest ``services`` stub never
interferes.
"""
from __future__ import annotations

import importlib.util
import os
import sys
from types import SimpleNamespace

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_PATH = os.path.join(_ROOT, "services", "competition.py")
_spec = importlib.util.spec_from_file_location("_competition_under_test", _PATH)
comp = importlib.util.module_from_spec(_spec)
sys.modules["_competition_under_test"] = comp
_spec.loader.exec_module(comp)


SOTW_CFG = {
    "kind": "competition",
    "metric_kind": "skill",
    "skill": "Mining",
    "ranking": {"mode": "points", "gained_per_point": 10_000},
    "bonus_rules": [
        {"id": 1, "type": "pet", "points": 50, "max_awards": 1,
         "pets": ["Rock golem"]},
    ],
}

BOTW_CFG = {
    "kind": "competition",
    "metric_kind": "boss",
    "npcs": ["Zulrah", "zulrah", "Vorkath"],   # dupe folds away
    "ranking": {"mode": "gained"},
    "bonus_rules": [
        {"id": 1, "type": "pet", "points": 100, "max_awards": 1,
         "pets": ["Pet snakeling"]},
        {"id": 2, "type": "time_under", "npc": "Zulrah",
         "threshold_ms": 60_000, "points": 5, "max_awards": 2},
        {"id": 3, "type": "time_under", "npc": "Zulrah",
         "threshold_ms": 50_400, "points": 15, "max_awards": 1},
    ],
}


def _row(player_id, qty, note=None, rid=None, created=None,
         matched_target=None, source_type=None):
    return SimpleNamespace(id=rid, player_id=player_id, quantity=qty,
                           note=note, created_at=created,
                           matched_target=matched_target,
                           source_type=source_type)


# ── config parsing ───────────────────────────────────────────────────────────

class TestConfig:
    def test_sotw_parses(self):
        cfg = comp.CompetitionConfig(SOTW_CFG)
        assert cfg.valid and cfg.metric_kind == "skill"
        assert cfg.skill == "mining"
        assert cfg.ranking_mode == "points" and cfg.gained_per_point == 10_000
        assert len(cfg.bonus_rules) == 1 and cfg.bonus_rules[0].pets == ("rock golem",)

    def test_botw_parses_and_dedupes_npcs(self):
        cfg = comp.CompetitionConfig(BOTW_CFG)
        assert cfg.valid and cfg.npcs == ("zulrah", "vorkath")
        assert cfg.ranking_mode == "gained"
        # Default rate for a boss race is 1 kill = 1 pt (points mode only).
        assert cfg.gained_per_point == 1
        assert {r.id for r in cfg.bonus_rules} == {1, 2, 3}

    def test_json_string_config_accepted(self):
        import json
        cfg = comp.CompetitionConfig(json.dumps(BOTW_CFG))
        assert cfg.valid and cfg.npcs[0] == "zulrah"

    def test_invalid_configs(self):
        assert not comp.CompetitionConfig(None).valid
        assert not comp.CompetitionConfig({}).valid
        assert not comp.CompetitionConfig({"metric_kind": "skill"}).valid
        assert not comp.CompetitionConfig({"metric_kind": "boss", "npcs": []}).valid

    def test_bad_bonus_rules_dropped(self):
        cfg = comp.CompetitionConfig({
            "metric_kind": "boss", "npcs": ["Zulrah"],
            "bonus_rules": [
                {"type": "pet", "points": 10},                    # no pets
                {"type": "time_under", "points": 5},              # no npc/threshold
                {"type": "nonsense", "points": 5},
                {"type": "time_under", "npc": "Zulrah",
                 "threshold_ms": 300, "points": 5},               # sub-tick
            ],
        })
        assert cfg.bonus_rules == ()

    def test_matcher_index_is_plain_data(self):
        idx = comp.CompetitionConfig(BOTW_CFG).matcher_index()
        assert idx["npcs"] == ["zulrah", "vorkath"]
        assert idx["pet_rules"] == {"pet snakeling": {
            "id": 1, "points": 100, "duplicate_pets": True}}
        assert [r["id"] for r in idx["time_rules"]] == [2, 3]


# ── bonus-note tags ──────────────────────────────────────────────────────────

class TestBonusNotes:
    def test_round_trip(self):
        note = comp.bonus_note("time_under", 2)
        assert note == "bonus:time_under:2"
        assert comp.parse_bonus_note(note) == ("time_under", 2)

    def test_tolerates_admin_suffix(self):
        assert comp.parse_bonus_note("bonus:pet:1 | Pet snakeling") == ("pet", 1)
        assert comp.parse_bonus_note("bonus:time_under:3 | 0:52.6") == ("time_under", 3)

    def test_rejects_junk(self):
        for junk in (None, "", "path:2", "bonus:", "bonus:pet", "bonus:pet:x",
                     "bonus::1", "bonus:has spaces:1", "bonus:" + "x" * 33 + ":1"):
            assert comp.parse_bonus_note(junk) is None

    def test_tolerates_a_rule_type_this_deploy_has_never_heard_of(self):
        # A row written by a newer deploy must still READ as a bonus row: an
        # unparsed row is folded into gained, so failing closed here would let
        # a forward-compatible ledger silently inflate the ranked metric.
        assert comp.parse_bonus_note("bonus:future_thing:3") == ("future_thing", 3)
        assert comp.parse_bonus_note("bonus:future_thing:3 | note") == ("future_thing", 3)

    def test_unknown_rule_type_pays_nothing_and_never_becomes_gained(self):
        cfg = comp.CompetitionConfig(BOTW_CFG)
        per = comp.fold_rows(
            [_row(5, 40),
             _row(5, 999, note="bonus:future_thing:9")], cfg)
        assert per[5]["gained"] == 40
        assert per[5]["bonus_points"] == 0


# ── ledger folds ─────────────────────────────────────────────────────────────

class TestFold:
    def test_gained_and_bonus_split_by_note(self):
        cfg = comp.CompetitionConfig(BOTW_CFG)
        rows = [
            _row(5, 3, rid=1),                                  # 3 kills
            _row(5, 5, note="bonus:time_under:2 | 0:55", rid=2),
            _row(6, 10, rid=3),
        ]
        per = comp.fold_rows(rows, cfg)
        assert per[5] == {"gained": 3, "bonus_points": 5,
                          "bonus": {2: {"type": "time_under", "count": 1,
                                        "awarded": 1, "points": 5}},
                          "by_npc": {"": 3}}
        assert per[6]["gained"] == 10 and per[6]["bonus_points"] == 0

    def test_gained_splits_by_boss(self):
        """A multi-boss race splits kills by each row's boss. Untagged rows
        (pre-tagging history) and unraced names fall under "" so the parts
        always sum to gained; bonus rows never count as kills."""
        cfg = comp.CompetitionConfig(BOTW_CFG)
        rows = [
            _row(5, 3, rid=1, matched_target="Zulrah"),
            _row(5, 2, rid=2, matched_target="VORKATH"),
            _row(5, 1, rid=3, matched_target="Zulrah"),
            _row(5, 4, rid=4),
            _row(5, 1, rid=5, matched_target="Hydra"),
            _row(5, 100, note="bonus:pet:1", rid=6, matched_target="Pet snakeling"),
        ]
        per = comp.fold_rows(rows, cfg)
        assert per[5]["by_npc"] == {"zulrah": 4, "vorkath": 2, "": 5}
        assert sum(per[5]["by_npc"].values()) == per[5]["gained"] == 11

    def test_skill_race_has_no_boss_split(self):
        cfg = comp.CompetitionConfig(SOTW_CFG)
        per = comp.fold_rows([_row(5, 50_000, rid=1, matched_target="x")], cfg)
        assert per[5]["by_npc"] == {}

    def test_per_player_cap_enforced_in_fold(self):
        cfg = comp.CompetitionConfig(BOTW_CFG)  # rule 2: max_awards 2
        rows = [
            _row(5, 5, note="bonus:time_under:2", rid=1),
            _row(5, 5, note="bonus:time_under:2", rid=2),
            _row(5, 5, note="bonus:time_under:2", rid=3),  # over the cap
        ]
        per = comp.fold_rows(rows, cfg)
        slot = per[5]["bonus"][2]
        assert slot["count"] == 3 and slot["awarded"] == 2
        assert per[5]["bonus_points"] == 10  # third row pays nothing

    def test_cap_self_heals_on_revoke(self):
        cfg = comp.CompetitionConfig(BOTW_CFG)
        rows = [
            _row(5, 5, note="bonus:time_under:2", rid=1),
            _row(5, 5, note="bonus:time_under:2", rid=3),
        ]
        # Rows are what SURVIVED (the revoked one is simply absent).
        per = comp.fold_rows(rows, cfg)
        assert per[5]["bonus"][2]["awarded"] == 2

    def test_award_order_is_deterministic(self):
        cfg = comp.CompetitionConfig(BOTW_CFG)
        rows = [
            _row(5, 5, note="bonus:time_under:2", rid=9),
            _row(5, 5, note="bonus:time_under:2", rid=2),
        ]
        per = comp.fold_rows(rows, cfg)
        assert per[5]["bonus_points"] == 10

    def test_bonus_award_count(self):
        rows = [
            _row(5, 5, note="bonus:time_under:2", rid=1),
            _row(5, 5, note="bonus:time_under:3", rid=2),
            _row(6, 5, note="bonus:time_under:2", rid=3),
            _row(5, 7, rid=4),
        ]
        assert comp.bonus_award_count(rows, 5, 2) == 1
        assert comp.bonus_award_count(rows, 5, 3) == 1
        assert comp.bonus_award_count(rows, 6, 2) == 1
        assert comp.bonus_award_count(rows, 6, 3) == 0


class TestManualBonus:
    """Organiser bonus points from the Review tab (``bonus:manual:0``)."""

    def test_manual_bonus_pays_quantity_uncapped(self):
        cfg = comp.CompetitionConfig(BOTW_CFG)
        tag = comp.bonus_note(comp.MANUAL_RULE_TYPE, comp.MANUAL_RULE_ID)
        rows = [
            _row(5, 3, rid=1),
            _row(5, 25, note=f"{tag} | missed pet", rid=2),
            _row(5, 10, note=tag, rid=3),
        ]
        per = comp.fold_rows(rows, cfg)
        assert per[5]["gained"] == 3
        assert per[5]["bonus_points"] == 35
        assert per[5]["bonus"][0] == {"type": "manual", "count": 2,
                                      "awarded": 2, "points": 35}

    def test_manual_gained_row_is_ranked_metric(self):
        cfg = comp.CompetitionConfig(BOTW_CFG)
        per = comp.fold_rows([_row(5, 40, note="manual | WOM missed it",
                                   rid=1, matched_target="Vorkath")], cfg)
        assert per[5]["gained"] == 40 and per[5]["bonus_points"] == 0
        assert per[5]["by_npc"] == {"vorkath": 40}

    def test_team_only_row_counts_for_no_one(self):
        """Why the award route requires a player on a race."""
        cfg = comp.CompetitionConfig(BOTW_CFG)
        assert comp.fold_rows([_row(None, 50, rid=1)], cfg) == {}

    def test_manual_bonus_detail(self):
        cfg = comp.CompetitionConfig(BOTW_CFG)
        detail = comp.bonus_detail(comp.MANUAL_RULE_ID, cfg, 3,
                                   time_text="missed pet", points=25)
        assert detail["type"] == "manual"
        assert detail["reason"] == "Manual award: missed pet"
        assert detail["points"] == 25
        assert detail["awarded_n"] <= detail["max_awards"]


# ── ranking / totals ─────────────────────────────────────────────────────────

class TestRanking:
    def test_points_conversion_floors(self):
        cfg = comp.CompetitionConfig(SOTW_CFG)
        assert comp.points_for_gained(0, cfg) == 0
        assert comp.points_for_gained(9_999, cfg) == 0
        assert comp.points_for_gained(25_000, cfg) == 2

    def test_player_points_and_rank_value(self):
        cfg = comp.CompetitionConfig(SOTW_CFG)  # points mode
        entry = {"gained": 25_000, "bonus_points": 50}
        assert comp.player_points(entry, cfg) == 52
        assert comp.rank_value(entry, cfg) == 52
        gained_cfg = comp.CompetitionConfig(BOTW_CFG)  # gained mode
        assert comp.rank_value({"gained": 312, "bonus_points": 99}, gained_cfg) == 312

    def test_team_totals(self):
        cfg = comp.CompetitionConfig(BOTW_CFG)
        per = {5: {"gained": 300, "bonus_points": 5},
               6: {"gained": 100, "bonus_points": 0}}
        gained_total, score_total = comp.team_totals(per, cfg)
        assert gained_total == 400
        assert score_total == 400  # gained mode ranks by gained


# ── standings ────────────────────────────────────────────────────────────────

class TestStandings:
    def test_ranked_by_mode_with_ties_stable(self):
        cfg = comp.CompetitionConfig(BOTW_CFG)
        per = {
            5: {"gained": 300, "bonus_points": 5, "bonus": {}},
            6: {"gained": 400, "bonus_points": 0, "bonus": {}},
            7: {"gained": 300, "bonus_points": 0, "bonus": {}},
        }
        names = {5: "Alice", 6: "Bob", 7: "Cara"}
        rows = comp.standings(per, cfg, names)
        assert [r["player_name"] for r in rows] == ["Bob", "Alice", "Cara"]
        assert [r["rank"] for r in rows] == [1, 2, 3]

    def test_wom_only_rows_merge_and_dedupe(self):
        cfg = comp.CompetitionConfig(BOTW_CFG)
        per = {5: {"gained": 300, "bonus_points": 0, "bonus": {}}}
        names = {5: "Alice"}
        wom_rows = [
            {"wom_player_id": 900, "display_name": "Stranger", "gained": 350},
            {"wom_player_id": 901, "display_name": "ALICE", "gained": 280},   # same name
            {"wom_player_id": 902, "display_name": "Resolved", "gained": 100,
             "player_id": 5},                                                  # same player
            "garbage",
        ]
        rows = comp.standings(per, cfg, names, wom_rows)
        assert [r["player_name"] for r in rows] == ["Stranger", "Alice"]
        stranger = rows[0]
        assert stranger["registered"] is False and stranger["bonus_points"] == 0
        assert stranger["wom_player_id"] == 900

    def test_points_mode_counts_bonus(self):
        cfg = comp.CompetitionConfig(SOTW_CFG)
        per = {
            5: {"gained": 100_000, "bonus_points": 0, "bonus": {}},   # 10 pts
            6: {"gained": 50_000, "bonus_points": 50, "bonus": {}},   # 55 pts
        }
        rows = comp.standings(per, cfg, {5: "A", 6: "B"})
        assert rows[0]["player_name"] == "B" and rows[0]["points"] == 55


# ── display helpers ──────────────────────────────────────────────────────────

class TestDisplay:
    def test_format_time_ms(self):
        assert comp.format_time_ms(91_800) == "1:31.8"
        assert comp.format_time_ms(52_000) == "0:52"
        assert comp.format_time_ms(60_000) == "1:00"

    def test_format_gained(self):
        assert comp.format_gained(2_481_034, "skill") == "2.48M XP"
        assert comp.format_gained(312, "boss") == "312 KC"
        assert comp.format_gained(1_500_000_000, "skill") == "1.5B XP"

    def test_score_text(self):
        assert comp.score_text(213, comp.CompetitionConfig(SOTW_CFG)) == "213 pts"
        assert comp.score_text(312, comp.CompetitionConfig(BOTW_CFG)) == "312 KC"

    def test_metric_line(self):
        assert "Mining" in comp.metric_line(comp.CompetitionConfig(SOTW_CFG))
        line = comp.metric_line(comp.CompetitionConfig(BOTW_CFG))
        assert "Zulrah" in line and "kills" in line
        assert comp.metric_line(comp.CompetitionConfig({})) is None

    def test_rule_label_and_bonus_detail(self):
        cfg = comp.CompetitionConfig(BOTW_CFG)
        time_rule = cfg.rules_by_id[2]
        assert "1:00" in comp.rule_label(time_rule)
        detail = comp.bonus_detail(2, cfg, awarded_n=2, time_text="0:55")
        assert detail["points"] == 5 and detail["cap_line"] == "Award 2 of 2"
        assert "0:55" in detail["reason"] and "1:00" in detail["reason"]
        pet_detail = comp.bonus_detail(1, cfg, awarded_n=1,
                                       matched_target="Pet snakeling")
        assert pet_detail["cap_line"] is None
        assert "Pet snakeling" in pet_detail["reason"]
        assert comp.bonus_detail(99, cfg, awarded_n=1)["points"] == 0

    def test_pet_rule_says_new_only_when_duplicates_are_off(self):
        rules = [{**r, "duplicate_pets": False} if r.get("type") == "pet" else r
                 for r in BOTW_CFG["bonus_rules"]]
        cfg = comp.CompetitionConfig({**BOTW_CFG, "bonus_rules": rules})
        rule = cfg.rules_by_id[1]
        assert rule.duplicate_pets is False
        assert comp.rule_label(rule).startswith("New pet")
        assert cfg.matcher_index()["pet_rules"]["pet snakeling"]["duplicate_pets"] is False
        detail = comp.bonus_detail(1, cfg, awarded_n=1, matched_target="Pet snakeling")
        assert detail["reason"] == "New pet: Pet snakeling"
        # Default: duplicates pay, so the label doesn't say "New".
        plain = comp.CompetitionConfig(BOTW_CFG)
        assert plain.rules_by_id[1].duplicate_pets is True
        assert comp.rule_label(plain.rules_by_id[1]).startswith("Pet")


# ── embedded task rules + milestones ─────────────────────────────────────────

SET_RULE = {
    "id": 1, "type": "task", "points": 25, "max_awards": 1,
    "progress_kind": "distinct", "need": 3,
    "task": {"type": "item_collection",
             "config": {"kind": "all_of",
                        "items": ["Tanzanite fang", "Magic fang",
                                  "Serpentine visage"]}},
}
# A weighted pool. The MATCHER applies the weight (item_match_quantity returns
# the item's points as the row quantity for a point_collection config), so the
# "points" fold sums those pre-weighted quantities flat — applying the weights a
# second time would square them. test_competition_engine.TestWeightedPoolEndToEnd
# pins the two halves together.
POOL_RULE = {
    "id": 2, "type": "task", "points": 10, "max_awards": 3,
    "progress_kind": "points", "need": 500,
    "task": {"type": "item_collection",
             "config": {"kind": "point_collection",
                        "items": [{"item_name": "Tanzanite fang", "points": 300},
                                  {"item_name": "Magic fang", "points": 200}]}},
}
MILESTONE_RULE = {"id": 3, "type": "milestone", "step": 100, "points": 10,
                  "max_awards": 5}

TASK_CFG = {
    "kind": "competition", "metric_kind": "boss", "npcs": ["Zulrah"],
    "ranking": {"mode": "points", "gained_per_point": 1},
    "bonus_rules": [SET_RULE, POOL_RULE, MILESTONE_RULE],
}


def _task_row(player_id, item, qty=1, rid=1, row_id=None):
    return _row(player_id, qty, note=f"bonus:task:{rid}", rid=row_id,
                matched_target=item)


class TestTaskRuleFold:
    def test_a_partly_collected_set_pays_nothing(self):
        cfg = comp.CompetitionConfig(TASK_CFG)
        per = comp.fold_rows([_task_row(1, "Tanzanite fang"),
                              _task_row(1, "Magic fang")], cfg)
        slot = per[1]["bonus"][1]
        assert slot["progress"] == 2 and slot["need"] == 3
        assert slot["awarded"] == 0 and per[1]["bonus_points"] == 0

    def test_completing_the_set_pays_the_rule_not_the_rows(self):
        cfg = comp.CompetitionConfig(TASK_CFG)
        per = comp.fold_rows([_task_row(1, "Tanzanite fang"),
                              _task_row(1, "Magic fang"),
                              _task_row(1, "Serpentine visage")], cfg)
        # 25 for the rule — NOT 3 (one per row) and not 75.
        assert per[1]["bonus_points"] == 25
        assert per[1]["bonus"][1]["awarded"] == 1

    def test_a_stack_of_one_listed_item_is_still_one_item(self):
        cfg = comp.CompetitionConfig(TASK_CFG)
        per = comp.fold_rows([_task_row(1, "Tanzanite fang", qty=50)], cfg)
        assert per[1]["bonus"][1]["progress"] == 1
        assert per[1]["bonus_points"] == 0

    def test_credit_units_never_leak_into_gained(self):
        cfg = comp.CompetitionConfig(TASK_CFG)
        per = comp.fold_rows([_row(1, 40),                      # 40 kills
                              _task_row(1, "Tanzanite fang", qty=300, rid=2)],
                             cfg)
        assert per[1]["gained"] == 40
        assert per[1]["bonus"][2]["progress"] == 300

    def test_weighted_pool_pays_per_need_and_repeats_to_its_cap(self):
        cfg = comp.CompetitionConfig(TASK_CFG)
        # 300 + 200 + 300 + 200 = 1000 points of loot = two 500-point awards.
        # Quantities are the weights the matcher already applied.
        rows = [_task_row(1, "Tanzanite fang", qty=300, rid=2, row_id=i)
                if i % 2 == 0 else _task_row(1, "Magic fang", qty=200, rid=2,
                                             row_id=i)
                for i in range(4)]
        per = comp.fold_rows(rows, cfg)
        slot = per[1]["bonus"][2]
        assert slot["progress"] == 1000 and slot["awarded"] == 2
        assert slot["points"] == 20

    def test_revoking_a_row_takes_the_award_back(self):
        cfg = comp.CompetitionConfig(TASK_CFG)
        full = [_task_row(1, "Tanzanite fang"), _task_row(1, "Magic fang"),
                _task_row(1, "Serpentine visage")]
        assert comp.fold_rows(full, cfg)[1]["bonus_points"] == 25
        assert comp.fold_rows(full[:-1], cfg)[1]["bonus_points"] == 0

    def test_a_deleted_rule_pays_nothing_rather_than_becoming_gained(self):
        cfg = comp.CompetitionConfig(
            {**TASK_CFG, "bonus_rules": [MILESTONE_RULE]})
        per = comp.fold_rows([_row(1, 50),
                              _task_row(1, "Tanzanite fang", qty=300)], cfg)
        assert per[1]["gained"] == 50 and per[1]["bonus"][1]["points"] == 0


class TestMilestoneFold:
    def test_pays_per_step_with_no_ledger_rows_of_its_own(self):
        cfg = comp.CompetitionConfig(TASK_CFG)
        per = comp.fold_rows([_row(1, 250)], cfg)
        slot = per[1]["bonus"][3]
        assert slot["awarded"] == 2 and slot["points"] == 20
        assert per[1]["bonus_points"] == 20

    def test_caps_at_max_awards(self):
        cfg = comp.CompetitionConfig(TASK_CFG)
        per = comp.fold_rows([_row(1, 100_000)], cfg)
        assert per[1]["bonus"][3]["awarded"] == 5
        assert per[1]["bonus_points"] == 50

    def test_below_one_step_pays_nothing_and_adds_no_slot(self):
        cfg = comp.CompetitionConfig(TASK_CFG)
        per = comp.fold_rows([_row(1, 99)], cfg)
        assert per[1]["bonus_points"] == 0 and 3 not in per[1]["bonus"]

    def test_counts_toward_the_ranked_total_in_points_mode(self):
        cfg = comp.CompetitionConfig(TASK_CFG)
        per = comp.fold_rows([_row(1, 250)], cfg)
        # 250 kills at 1/pt + two 10-point milestones.
        assert comp.rank_value(per[1], cfg) == 270


class TestTaskRuleShape:
    def test_a_saturating_progress_kind_can_only_pay_once(self):
        cfg = comp.CompetitionConfig(
            {**TASK_CFG,
             "bonus_rules": [{**SET_RULE, "max_awards": 5}]})
        assert cfg.rules_by_id[1].max_awards == 1

    def test_matcher_index_carries_the_embedded_task_verbatim(self):
        index = comp.CompetitionConfig(TASK_CFG).matcher_index()
        assert [r["id"] for r in index["task_rules"]] == [1, 2]
        assert index["task_rules"][0]["task"]["type"] == "item_collection"

    def test_a_rule_with_no_embedded_task_is_dropped(self):
        cfg = comp.CompetitionConfig(
            {**TASK_CFG, "bonus_rules": [{"id": 1, "type": "task",
                                          "points": 25}]})
        assert cfg.bonus_rules == ()


class TestRuleWording:
    def test_a_milestone_names_the_races_unit_not_the_steps_size(self):
        # A 1,000-KILL milestone on a boss race used to read "Every 1,000 XP"
        # because the unit was guessed from the step's magnitude.
        boss = comp.CompetitionConfig(
            {**BOTW_CFG, "bonus_rules": [{"id": 1, "type": "milestone",
                                          "step": 1000, "points": 10}]})
        assert comp.rule_label(boss.bonus_rules[0]) == "Every 1,000 kills"
        skill = comp.CompetitionConfig(
            {**SOTW_CFG, "bonus_rules": [{"id": 1, "type": "milestone",
                                          "step": 500, "points": 10}]})
        assert comp.rule_label(skill.bonus_rules[0]) == "Every 500 XP"

    def test_a_level_goal_rule_is_pinned_to_one_award_even_if_stored_otherwise(self):
        # Enforced in the SCORER as well as the validator, so a config written
        # before the pin is corrected on read.
        cfg = comp.CompetitionConfig({**SOTW_CFG, "bonus_rules": [{
            "id": 1, "type": "task", "points": 25, "max_awards": 9,
            "progress_kind": "count", "need": 1,
            "task": {"type": "skill_target", "target": "mining",
                     "target_value": 70}}]})
        assert cfg.rules_by_id[1].max_awards == 1


# ── unlimited awards ─────────────────────────────────────────────────────────

UNLIMITED_TIME_RULE = {"id": 2, "type": "time_under", "npc": "Zulrah",
                       "threshold_ms": 60_000, "points": 5, "max_awards": 3,
                       "unlimited": True}


class TestUnlimitedAwards:
    def test_lifts_the_cap_but_keeps_the_admins_number(self):
        cfg = comp.CompetitionConfig(
            {**BOTW_CFG, "bonus_rules": [UNLIMITED_TIME_RULE]})
        rule = cfg.rules_by_id[2]
        assert rule.unlimited is True
        assert rule.max_awards == comp.UNLIMITED_AWARDS
        assert rule.award_limit == 3  # restored when the toggle goes off

    def test_only_a_real_boolean_lifts_the_cap(self):
        for value in ("true", "false", 1, None):
            cfg = comp.CompetitionConfig({**BOTW_CFG, "bonus_rules": [
                {**UNLIMITED_TIME_RULE, "unlimited": value}]})
            assert cfg.rules_by_id[2].unlimited is False
            assert cfg.rules_by_id[2].max_awards == 3

    def test_discrete_rule_pays_past_the_old_hundred_cap(self):
        cfg = comp.CompetitionConfig(
            {**BOTW_CFG, "bonus_rules": [UNLIMITED_TIME_RULE]})
        rows = [_row(5, 5, note="bonus:time_under:2", rid=i) for i in range(1, 151)]
        slot = comp.fold_rows(rows, cfg)[5]["bonus"][2]
        assert slot["awarded"] == 150 and slot["points"] == 750

    def test_milestone_pays_every_step(self):
        cfg = comp.CompetitionConfig({**TASK_CFG, "bonus_rules": [
            {**MILESTONE_RULE, "unlimited": True}]})
        per = comp.fold_rows([_row(1, 100_000)], cfg)
        assert per[1]["bonus"][3]["awarded"] == 1_000
        assert per[1]["bonus_points"] == 10_000

    def test_repeatable_task_rule_pays_every_completion(self):
        cfg = comp.CompetitionConfig({**TASK_CFG, "bonus_rules": [
            {**POOL_RULE, "unlimited": True}]})
        # 400 Tanzanite fangs at 300 pts each = 120,000 pts of loot = 240 x 500.
        rows = [_row(1, 300, note="bonus:task:2", rid=i,
                     matched_target="Tanzanite fang") for i in range(1, 401)]
        slot = comp.fold_rows(rows, cfg)[1]["bonus"][2]
        assert slot["awarded"] == 240 and slot["points"] == 2_400

    def test_a_rule_that_can_only_pay_once_ignores_it(self):
        cfg = comp.CompetitionConfig({**TASK_CFG, "bonus_rules": [
            {**SET_RULE, "unlimited": True}]})
        rule = cfg.rules_by_id[1]
        assert rule.unlimited is False and rule.max_awards == 1

    def test_award_line_counts_up_with_no_ceiling(self):
        cfg = comp.CompetitionConfig(
            {**BOTW_CFG, "bonus_rules": [UNLIMITED_TIME_RULE]})
        lines = [comp.bonus_detail(2, cfg, awarded_n=n)["cap_line"]
                 for n in (1, 2, 3, 4, 11, 12, 13, 21, 102, 111, 1001)]
        assert lines == ["1st award", "2nd award", "3rd award", "4th award",
                         "11th award", "12th award", "13th award",
                         "21st award", "102nd award", "111th award",
                         "1,001st award"]
        detail = comp.bonus_detail(2, cfg, awarded_n=150)
        assert detail["unlimited"] is True and detail["awarded_n"] == 150


# ── team races ───────────────────────────────────────────────────────────────

TEAM_CFG = {**BOTW_CFG, "format": "teams"}
AVG_CFG = {**BOTW_CFG, "format": "teams", "team_scoring": "average"}


class TestTeamRaceConfig:
    def test_configs_written_before_team_races_are_individual_totals(self):
        cfg = comp.CompetitionConfig(BOTW_CFG)
        assert cfg.format == "individual" and cfg.team_scoring == "total"
        assert cfg.is_team_race is False and cfg.averages_teams is False

    def test_team_format_and_average_scoring_parse(self):
        cfg = comp.CompetitionConfig(AVG_CFG)
        assert cfg.is_team_race and cfg.averages_teams

    def test_unknown_values_fall_back_to_the_defaults(self):
        cfg = comp.CompetitionConfig({**BOTW_CFG, "format": "squads",
                                      "team_scoring": "median"})
        assert cfg.format == "individual" and cfg.team_scoring == "total"

    def test_averaging_only_applies_to_a_team_race(self):
        # An individual race's one roster team is scaffolding — never averaged.
        cfg = comp.CompetitionConfig({**BOTW_CFG, "team_scoring": "average"})
        assert cfg.averages_teams is False


class TestTeamScore:
    def _fold(self, *rows):
        return comp.fold_rows(list(rows), comp.CompetitionConfig(BOTW_CFG))

    def test_total_is_the_sum_of_members_ranked_values(self):
        per = self._fold(_row(1, 10, rid=1), _row(2, 5, rid=2))
        assert comp.team_score(per, comp.CompetitionConfig(TEAM_CFG), [1, 2, 3]) == 15

    def test_average_divides_by_everyone_on_or_ever_on_the_team(self):
        # Player 9 left the team but still has rows on it: their 6 kills stay
        # in the total, so they stay in the divisor. Player 3 is on the roster
        # with nothing yet — still a member.
        per = self._fold(_row(1, 10, rid=1), _row(9, 6, rid=2))
        cfg = comp.CompetitionConfig(AVG_CFG)
        assert comp.team_member_count(per, [1, 3]) == 3
        assert comp.team_score(per, cfg, [1, 3]) == round(16 / 3, 2)

    def test_an_empty_team_averages_to_zero(self):
        assert comp.team_score({}, comp.CompetitionConfig(AVG_CFG), []) == 0

    def test_an_individual_race_always_sums(self):
        per = self._fold(_row(1, 10, rid=1), _row(2, 5, rid=2))
        cfg = comp.CompetitionConfig({**BOTW_CFG, "team_scoring": "average"})
        assert comp.team_score(per, cfg, [1, 2, 3, 4]) == 15


class TestTeamStandings:
    def _teams(self):
        cfg = comp.CompetitionConfig(TEAM_CFG)
        folds = {
            1: comp.fold_rows([_row(10, 8, rid=1), _row(11, 3, rid=2)], cfg),
            2: comp.fold_rows([_row(20, 12, rid=3)], cfg),
            3: {},
        }
        teams = [
            {"team_id": 1, "name": "Red", "color": "#ff0000", "roster_ids": [10, 11, 12]},
            {"team_id": 2, "name": "Blue", "color": None, "roster_ids": [20]},
            {"team_id": 3, "name": "Green", "color": None, "roster_ids": []},
        ]
        names = {10: "Alice", 11: "Bob", 20: "Cara"}
        return teams, folds, cfg, names

    def test_total_scoring_ranks_by_summed_gains(self):
        teams, folds, cfg, names = self._teams()
        rows = comp.team_standings(teams, folds, cfg, names)
        assert [(r["name"], r["score"], r["rank"]) for r in rows] == [
            ("Blue", 12, 1), ("Red", 11, 2), ("Green", 0, 3)]
        red = rows[1]
        assert red["members"] == 3 and red["active"] == 2
        assert red["top_player"] == {"player_id": 10, "player_name": "Alice", "value": 8}
        assert red["average"] == round(11 / 3, 2)
        assert rows[2]["top_player"] is None

    def test_team_rows_break_down_by_boss_and_rule(self):
        cfg = comp.CompetitionConfig(BOTW_CFG)
        folds = {1: comp.fold_rows([
            _row(10, 3, rid=1, matched_target="Zulrah"),
            _row(11, 2, rid=2, matched_target="Vorkath"),
            _row(11, 1, rid=3, matched_target="Zulrah"),
            _row(10, 5, note="bonus:time_under:2 | 0:55", rid=4),
            _row(11, 5, note="bonus:time_under:2 | 0:58", rid=5),
            _row(11, 100, note="bonus:pet:1", rid=6),
        ], cfg)}
        teams = [{"team_id": 1, "name": "Red", "roster_ids": [10, 11]}]
        (red,) = comp.team_standings(teams, folds, cfg, {})
        assert red["by_npc"] == {"zulrah": 4, "vorkath": 2}
        assert red["bonus_by_rule"] == {2: 10, 1: 100}
        assert sum(red["bonus_by_rule"].values()) == red["bonus_points"]

    def test_average_scoring_can_reorder_the_teams(self):
        teams, folds, _cfg, names = self._teams()
        teams[1]["roster_ids"] = [20, 21, 22, 23]   # Blue: 12 over 4 = 3.0
        cfg = comp.CompetitionConfig(AVG_CFG)     # Red: 11 over 3 = 3.67
        rows = comp.team_standings(teams, folds, cfg, names)
        assert [r["name"] for r in rows] == ["Red", "Blue", "Green"]
        assert rows[0]["score"] == round(11 / 3, 2) and rows[0]["total"] == 11


class TestTeamAttribution:
    def test_rows_carry_the_players_team(self):
        cfg = comp.CompetitionConfig(TEAM_CFG)
        per = comp.fold_rows([_row(1, 4, rid=1)], cfg)
        wom = [
            {"wom_player_id": 7, "display_name": "Wom Only", "gained": 2,
             "team_name": "blue "},
            {"wom_player_id": 8, "display_name": "Elsewhere", "gained": 1,
             "team_name": "Purple"},
        ]
        rows = comp.standings(per, cfg, {1: "Alice"}, wom,
                              player_teams={1: 10}, team_names={10: "Red", 11: "Blue"})
        by_name = {r["player_name"]: r for r in rows}
        assert (by_name["Alice"]["team_id"], by_name["Alice"]["team_name"]) == (10, "Red")
        # A WOM-only row finds its team by (folded) WOM team name…
        assert (by_name["Wom Only"]["team_id"], by_name["Wom Only"]["team_name"]) == (11, "Blue")
        # …and keeps WOM's own label when the event has no such team.
        assert (by_name["Elsewhere"]["team_id"], by_name["Elsewhere"]["team_name"]) == (None, "Purple")

    def test_individual_rows_have_no_team(self):
        cfg = comp.CompetitionConfig(BOTW_CFG)
        per = comp.fold_rows([_row(1, 4, rid=1)], cfg)
        row = comp.standings(per, cfg, {1: "Alice"})[0]
        assert row["team_id"] is None and row["team_name"] is None


class TestTeamWording:
    def test_summed_team_scores_read_like_player_scores(self):
        assert comp.team_score_text(2_481_034, comp.CompetitionConfig(
            {**SOTW_CFG, "format": "teams", "ranking": {"mode": "gained"}})) == "2.48M XP"
        assert comp.team_score_text(312, comp.CompetitionConfig(TEAM_CFG)) == "312 KC"

    def test_averaged_team_scores_say_per_member(self):
        assert comp.team_score_text(12.5, comp.CompetitionConfig(AVG_CFG)) == "12.5 KC per member"
        assert comp.team_score_text(41_250.4, comp.CompetitionConfig(
            {**SOTW_CFG, "format": "teams", "team_scoring": "average",
             "ranking": {"mode": "gained"}})) == "41,250 XP per member"
        assert comp.team_score_text(275_400, comp.CompetitionConfig(
            {**SOTW_CFG, "format": "teams", "team_scoring": "average",
             "ranking": {"mode": "gained"}})) == "275.4K XP per member"
        assert comp.team_score_text(27.0, comp.CompetitionConfig(
            {**SOTW_CFG, "format": "teams", "team_scoring": "average"})) == "27 pts per member"

    def test_a_points_race_says_points_win(self):
        # Ticket #581: a points-ranked BOTW said "most kills gained wins"
        # while bonus rules decided the standings.
        pts = {**BOTW_CFG, "ranking": {"mode": "points"}}
        assert comp.metric_line(comp.CompetitionConfig(pts)) == \
            "**Boss** Zulrah, Vorkath — most points wins"
        assert comp.metric_line(comp.CompetitionConfig(SOTW_CFG)).endswith(
            "— most points wins")
        assert comp.metric_line(comp.CompetitionConfig(
            {**pts, "format": "teams", "team_scoring": "average"})).endswith(
            "the team with the most points per member wins")

    def test_the_metric_line_says_the_team_wins(self):
        assert comp.metric_line(comp.CompetitionConfig(BOTW_CFG)).endswith(
            "most kills gained wins")
        assert comp.metric_line(comp.CompetitionConfig(TEAM_CFG)).endswith(
            "the team with the most kills gained wins")
        assert comp.metric_line(comp.CompetitionConfig(AVG_CFG)).endswith(
            "the team with the most kills gained per member wins")


# ── drops priced one by one (suggestion #312) ────────────────────────────────

def _drops_cfg(mode, *, set_bonus=None, **rule):
    drops = {"mode": mode}
    if set_bonus:
        drops["set_bonus"] = set_bonus
    return comp.CompetitionConfig({
        "metric_kind": "boss", "npcs": ["Zulrah"],
        "ranking": {"mode": "points"},
        "bonus_rules": [{
            "id": 1, "type": "task", "points": 1, "need": 1,
            "progress_kind": "points", "max_awards": 1, "unlimited": True,
            "drops": drops,
            "task": {"type": "item_collection", "target_value": 1, "config": {
                "kind": "point_collection",
                "items": [{"item_name": "Jar of swamp", "points": 20},
                          {"item_name": "Abyssal cudgel", "points": 10}]}},
            **rule}]})


def _drop(item, points, rid):
    return _row(7, points, "bonus:task:1", rid=rid, created=rid,
                matched_target=item)


_JAR_CUDGEL_JAR = [("Jar of swamp", 20), ("Abyssal cudgel", 10),
                   ("Jar of swamp", 20)]


class TestDropScoring:
    def _slot(self, cfg, items=_JAR_CUDGEL_JAR):
        rows = [_drop(n, p, i + 1) for i, (n, p) in enumerate(items)]
        entry = comp.fold_rows(rows, cfg)[7]
        assert entry["bonus_points"] == entry["bonus"][1]["points"]
        return entry["bonus"][1]

    def test_every_drop_pays_its_own_points(self):
        slot = self._slot(_drops_cfg("every"))
        assert (slot["awarded"], slot["points"]) == (3, 50)

    def test_different_items_pay_once(self):
        slot = self._slot(_drops_cfg("distinct"))
        assert (slot["awarded"], slot["points"]) == (2, 30)

    def test_set_bonus_lands_with_the_last_item(self):
        cfg = _drops_cfg("distinct", set_bonus=100)
        partial = self._slot(cfg, _JAR_CUDGEL_JAR[:1])
        assert (partial["points"], partial["progress"], partial["need"]) == (20, 1, 2)
        assert self._slot(cfg)["points"] == 130

    def test_limit_counts_drops_not_points(self):
        cfg = _drops_cfg("every", unlimited=False, max_awards=2)
        assert self._slot(cfg)["points"] == 30

    def test_stack_is_one_drop_and_pays_per_item(self):
        cfg = _drops_cfg("every", unlimited=False, max_awards=1)
        assert self._slot(cfg, [("Jar of swamp", 60)])["points"] == 60
        assert self._slot(_drops_cfg("distinct"),
                          [("Jar of swamp", 60)])["points"] == 20

    def test_gate_skips_repeats_and_drops_past_the_limit(self):
        rule = _drops_cfg("distinct").rules_by_id[1]
        held = [_drop("Jar of swamp", 20, 1)]
        assert comp.task_rule_progress(held + [_drop("jar of swamp", 20, 2)], rule) \
            == comp.task_rule_progress(held, rule)
        capped = _drops_cfg("every", unlimited=False, max_awards=1).rules_by_id[1]
        assert comp.task_rule_progress(held + [_drop("Abyssal cudgel", 10, 2)], capped) \
            == comp.task_rule_progress(held, capped)

    def test_no_block_keeps_the_old_scoring(self):
        cfg = _drops_cfg("every", drops=None, points=25, need=50)
        assert cfg.rules_by_id[1].drop_mode is None
        slot = self._slot(cfg)
        assert (slot["awarded"], slot["points"]) == (1, 25)

    def test_award_wording_names_the_item(self):
        cfg = _drops_cfg("every", unlimited=False, max_awards=5)
        detail = comp.bonus_detail(1, cfg, 2, matched_target="Jar of swamp", points=20)
        assert (detail["reason"], detail["cap_line"], detail["points"]) == (
            "Jar of swamp", "Drop 2 of 5", 20)

    def test_limit_can_be_raised_mid_race(self):
        raw = {"metric_kind": "boss", "npcs": ["zulrah"], "bonus_rules": [{
            "id": 1, "type": "task", "points": 1, "max_awards": 2,
            "progress_kind": "points", "drops": {"mode": "every"},
            "task": {"type": "item_collection", "config": {
                "kind": "point_collection",
                "items": [{"item_name": "Jar of swamp", "points": 20}]}}}]}
        _cfg, _before, after = comp.raise_rule_cap(raw, 1, max_awards=5)
        assert after["max_awards"] == 5
