"""Unit tests for the pure matcher layer of services/event_engine.py (Task 17).

The engine module is loaded directly from its file path (its module-level
imports are stdlib + sqlalchemy.exc only) so the conftest sys.modules stubs
for db/redis/services never interfere.
"""

import importlib.util
import json
import os
import sys
from datetime import datetime, timedelta

import pytest

_ENGINE_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "services", "event_engine.py",
)
_spec = importlib.util.spec_from_file_location("_event_engine_under_test", _ENGINE_PATH)
engine = importlib.util.module_from_spec(_spec)
sys.modules["_event_engine_under_test"] = engine  # dataclass needs the registry
_spec.loader.exec_module(engine)


def _task(**kw):
    base = {
        "id": 1, "event_id": 10, "type": "item_collection", "label": "t",
        "target": None, "target_value": None, "points": 0,
        "requires_confirmation": False, "config": {},
    }
    base.update(kw)
    return base


def _env(kind, data, guid="g-1", player_id=5, ts=1751600000):
    return {"v": 1, "kind": kind, "guid": guid, "player_id": player_id,
            "ts": ts, "data": data}


# ── item_collection ───────────────────────────────────────────────────────────

class TestItemCollection:
    def test_exact_target_match_drop(self):
        t = _task(target="Abyssal whip", target_value=1)
        m = engine.match_task(t, _env("drop", {"item_name": "Abyssal whip", "quantity": 1}))
        assert m == {"mode": "count", "quantity": 1, "matched_target": "Abyssal whip"}

    def test_case_and_whitespace_insensitive(self):
        t = _task(target="Abyssal Whip")
        m = engine.match_task(t, _env("drop", {"item_name": "  abyssal   WHIP ", "quantity": 2}))
        assert m == {"mode": "count", "quantity": 2, "matched_target": "abyssal   WHIP"}

    def test_clog_matches_with_quantity_one(self):
        t = _task(target="Dragon pickaxe")
        m = engine.match_task(t, _env("clog", {"item_name": "dragon pickaxe", "kc": 100}))
        assert m == {"mode": "count", "quantity": 1, "matched_target": "dragon pickaxe"}

    def test_non_matching_item(self):
        t = _task(target="Abyssal whip")
        assert engine.match_task(t, _env("drop", {"item_name": "Dragon whip"})) is None

    def test_wrong_kind_no_match(self):
        t = _task(target="Abyssal whip")
        assert engine.match_task(t, _env("pb", {"item_name": "Abyssal whip"})) is None

    def test_any_of_config_list_of_strings(self):
        t = _task(config={"kind": "any_of", "any_of": ["Bandos chestplate", "Bandos tassets"]})
        m = engine.match_task(t, _env("drop", {"item_name": "bandos tassets", "quantity": 1}))
        assert m == {"mode": "count", "quantity": 1, "matched_target": "bandos tassets"}

    def test_all_of_config_items_best_effort(self):
        t = _task(config={"kind": "all_of", "items": [
            {"item_name": "Ahrim's staff", "quantity": 1},
            {"item_name": "Ahrim's hood", "quantity": 1},
        ]}, target_value=2)
        m = engine.match_task(t, _env("drop", {"item_name": "AHRIM'S HOOD", "quantity": 1}))
        assert m == {"mode": "count", "quantity": 1, "matched_target": "AHRIM'S HOOD"}

    def test_point_collection_credits_item_points(self):
        t = _task(config={"kind": "point_collection", "items": [
            {"item_name": "Ahrim's staff", "points": 2.0},
            {"item_name": "Dharok's greataxe", "points": 4.5},
        ]}, target_value=10)
        m = engine.match_task(t, _env("drop", {"item_name": "dharok's greataxe", "quantity": 2}))
        assert m == {"mode": "count", "quantity": 9, "matched_target": "dharok's greataxe"}  # round(4.5 * 2)

    def test_assembly_config_matches_listed_items(self):
        t = _task(config={"kind": "assembly", "items": [{"item_name": "Godsword shard 1"}]})
        m = engine.match_task(t, _env("drop", {"item_name": "Godsword shard 1"}))
        assert m == {"mode": "count", "quantity": 1, "matched_target": "Godsword shard 1"}

    def test_drop_quantity_folded(self):
        t = _task(target="Cannonball")
        m = engine.match_task(t, _env("drop", {"item_name": "Cannonball", "quantity": 250}))
        assert m == {"mode": "count", "quantity": 250, "matched_target": "Cannonball"}


class TestItemSourceRestriction:
    """Optional source-NPC restriction (config.source_npcs single / config.item_npcs
    per-item): a restricted item only credits from a DROP by a listed NPC; a clog
    (source string, not a "drop from this NPC") never satisfies a restricted item."""

    # ── single item: config.source_npcs ──
    def _single(self, **kw):
        return _task(target="Twisted bow", target_value=1,
                     config={"source_npcs": ["Chambers of Xeric"]}, **kw)

    def test_single_drop_from_allowed_npc_matches(self):
        m = engine.match_task(self._single(), _env("drop", {
            "item_name": "Twisted bow", "npc_name": "chambers of xeric", "quantity": 1}))
        assert m == {"mode": "count", "quantity": 1, "matched_target": "Twisted bow"}

    def test_single_drop_from_other_npc_no_match(self):
        assert engine.match_task(self._single(), _env("drop", {
            "item_name": "Twisted bow", "npc_name": "Zulrah", "quantity": 1})) is None

    def test_single_clog_never_matches_when_restricted(self):
        assert engine.match_task(self._single(), _env("clog", {
            "item_name": "Twisted bow", "npc_name": "Chambers of Xeric"})) is None

    def test_unrestricted_single_clog_still_matches(self):
        t = _task(target="Twisted bow", target_value=1, config={})
        assert engine.match_task(t, _env("clog", {"item_name": "Twisted bow"})) == {
            "mode": "count", "quantity": 1, "matched_target": "Twisted bow"}

    # ── multi item: config.item_npcs (flat per-item map) ──
    def _list(self, **kw):
        return _task(config={
            "kind": "any_of",
            "items": [{"item_name": "Twisted bow"}, {"item_name": "Kodai insignia"}],
            "item_npcs": {"Twisted bow": ["Chambers of Xeric"]},
        }, target_value=1, **kw)

    def test_list_restricted_item_from_allowed_npc(self):
        m = engine.match_task(self._list(), _env("drop", {
            "item_name": "Twisted bow", "npc_name": "Chambers of Xeric", "quantity": 1}))
        assert m == {"mode": "count", "quantity": 1, "matched_target": "Twisted bow"}

    def test_list_restricted_item_from_other_npc_no_match(self):
        assert engine.match_task(self._list(), _env("drop", {
            "item_name": "Twisted bow", "npc_name": "Vorkath", "quantity": 1})) is None

    def test_list_unrestricted_item_from_any_npc(self):
        # Kodai insignia carries no item_npcs entry -> any source counts.
        m = engine.match_task(self._list(), _env("drop", {
            "item_name": "Kodai insignia", "npc_name": "Vorkath", "quantity": 1}))
        assert m == {"mode": "count", "quantity": 1, "matched_target": "Kodai insignia"}

    def test_list_restricted_item_clog_no_match(self):
        assert engine.match_task(self._list(), _env("clog", {
            "item_name": "Twisted bow", "npc_name": "Chambers of Xeric"})) is None

    def test_list_unrestricted_item_clog_still_matches(self):
        assert engine.match_task(self._list(), _env("clog", {
            "item_name": "Kodai insignia"})) == {
            "mode": "count", "quantity": 1, "matched_target": "Kodai insignia"}

    # ── precomputed (state-load) frozensets are honored as-is ──
    def test_precomputed_index_honored(self):
        t = _task(config={"kind": "any_of", "items": [{"item_name": "Twisted bow"}]},
                  item_source_index={"twisted bow": frozenset({"chambers of xeric"})},
                  task_source_npcs=frozenset())
        assert engine.match_task(t, _env("drop", {
            "item_name": "Twisted bow", "npc_name": "Chambers of Xeric"})) == {
            "mode": "count", "quantity": 1, "matched_target": "Twisted bow"}
        assert engine.match_task(t, _env("drop", {
            "item_name": "Twisted bow", "npc_name": "Zulrah"})) is None

    def test_precomputed_task_source_npcs_for_single(self):
        t = _task(target="Twisted bow", target_value=1, config={},
                  item_source_index={}, task_source_npcs=frozenset({"chambers of xeric"}))
        assert engine.match_task(t, _env("drop", {
            "item_name": "Twisted bow", "npc_name": "Chambers of Xeric"}))["quantity"] == 1
        assert engine.match_task(t, _env("drop", {
            "item_name": "Twisted bow", "npc_name": "Kraken"})) is None

    def test_malformed_item_npcs_value_does_not_crash(self):
        # A non-list npcs value (a bad seed/template/DB-edited config) must not
        # raise during matching and leaves the item UNRESTRICTED, rather than
        # wedging the consumer or silently never crediting.
        for bad in ("Chambers of Xeric", 5, {"x": 1}):
            t = _task(config={"kind": "any_of", "items": [{"item_name": "Twisted bow"}],
                              "item_npcs": {"Twisted bow": bad}})
            m = engine.match_task(t, _env("drop", {
                "item_name": "Twisted bow", "npc_name": "Vorkath", "quantity": 1}))
            assert m == {"mode": "count", "quantity": 1, "matched_target": "Twisted bow"}, bad


# ── kc_target ─────────────────────────────────────────────────────────────────

class TestKcTarget:
    def test_matching_npc_drop(self):
        t = _task(type="kc_target", target="Zulrah", target_value=50)
        m = engine.match_task(t, _env("drop", {"item_name": "x", "npc_name": "zulrah", "kill_count": 12}))
        assert m == {"mode": "kc", "quantity": 1}

    def test_wrong_npc(self):
        t = _task(type="kc_target", target="Zulrah", target_value=50)
        assert engine.match_task(t, _env("drop", {"npc_name": "Vorkath"})) is None

    def test_clog_does_not_count_kc(self):
        t = _task(type="kc_target", target="Zulrah", target_value=50)
        assert engine.match_task(t, _env("clog", {"npc_name": "Zulrah"})) is None

    def test_missing_target_never_matches(self):
        t = _task(type="kc_target", target=None, target_value=50)
        assert engine.match_task(t, _env("drop", {"npc_name": ""})) is None


class TestKcTargetMultiNpc:
    """config.npcs extends the target — a kill of ANY listed NPC counts."""

    def _dks(self, **kw):
        return _task(
            type="kc_target", target="Dagannoth Rex", target_value=50,
            config={"npcs": ["Dagannoth Rex", "Dagannoth Prime", "Dagannoth Supreme"]},
            **kw)

    def test_any_listed_npc_matches(self):
        t = self._dks()
        for npc in ("Dagannoth Rex", "dagannoth PRIME", "Dagannoth Supreme"):
            m = engine.match_task(t, _env("drop", {"npc_name": npc, "kill_count": 3}))
            assert m == {"mode": "kc", "quantity": 1}, npc

    def test_unlisted_npc_no_match(self):
        assert engine.match_task(
            self._dks(), _env("drop", {"npc_name": "Zulrah"})) is None

    def test_precomputed_kc_npcs_wins_over_config(self):
        # State-load dicts carry kc_npcs; the matcher must honor them as-is.
        t = _task(type="kc_target", target="Dagannoth Rex", target_value=50,
                  kc_npcs=["dagannoth rex", "dagannoth prime"])
        assert engine.match_task(
            t, _env("drop", {"npc_name": "Dagannoth Prime"})) == {"mode": "kc", "quantity": 1}
        assert engine.match_task(
            t, _env("drop", {"npc_name": "Dagannoth Supreme"})) is None

    def test_state_scope_single_npc_is_bare_task_id(self):
        # Legacy key shape: deployed single-NPC watermarks must survive. It is
        # a STRING, not an int — callers append the recurring-window suffix to
        # this scope, and `int + str` raised, which dead-lettered every WOM KC
        # update for a single-NPC task instead of crediting it. The rendered
        # Redis key is identical either way (all consumers interpolate it).
        t = _task(id=42, type="kc_target", target="Zulrah")
        assert engine._kc_state_scope(t, "zulrah") == "42"

    def test_state_scope_concatenates_with_a_window_suffix(self):
        """Every scope must survive `scope + window_scope(seq)`."""
        single = _task(id=42, type="kc_target", target="Zulrah")
        multi = self._dks()
        multi["id"] = 42
        for scope in (engine._kc_state_scope(single, "zulrah"),
                      engine._kc_state_scope(multi, "dagannoth prime")):
            assert scope + engine.window_scope(None) == scope
            assert scope + engine.window_scope(3) == f"{scope}:w3"

    def test_state_scope_multi_npc_is_per_npc(self):
        t = self._dks()
        t["id"] = 42
        assert engine._kc_state_scope(t, "dagannoth prime") == "42:dagannoth_prime"
        assert (engine._kc_state_scope(t, "dagannoth rex")
                != engine._kc_state_scope(t, "dagannoth prime"))

    def test_wom_kc_matches_any_precomputed_metric(self):
        t = self._dks(wom_metrics={"dagannoth_rex": "dagannoth rex",
                                   "dagannoth_prime": "dagannoth prime"})
        m = engine.match_task(t, _env("wom_kc", {"boss_metric": "dagannoth_prime", "kc": 120}))
        assert m == {"mode": "kc_abs", "quantity": 0}
        assert engine.match_task(
            t, _env("wom_kc", {"boss_metric": "dagannoth_supreme", "kc": 9})) is None


# ── pb_target ─────────────────────────────────────────────────────────────────

class TestPbTarget:
    def test_time_under_target_matches(self):
        t = _task(type="pb_target", target="Zulrah", target_value=60)  # 60s
        m = engine.match_task(t, _env("pb", {"npc_name": "Zulrah", "time_ms": 59_400}))
        assert m == {"mode": "first", "quantity": 1}

    def test_time_equal_target_matches(self):
        t = _task(type="pb_target", target="Zulrah", target_value=60)
        m = engine.match_task(t, _env("pb", {"npc_name": "Zulrah", "time_ms": 60_000}))
        assert m == {"mode": "first", "quantity": 1}

    def test_time_over_target_no_match(self):
        t = _task(type="pb_target", target="Zulrah", target_value=60)
        assert engine.match_task(t, _env("pb", {"npc_name": "Zulrah", "time_ms": 60_001})) is None

    def test_zero_time_no_match(self):
        t = _task(type="pb_target", target="Zulrah", target_value=60)
        assert engine.match_task(t, _env("pb", {"npc_name": "Zulrah", "time_ms": 0})) is None

    def test_no_target_value_no_match(self):
        t = _task(type="pb_target", target="Zulrah", target_value=None)
        assert engine.match_task(t, _env("pb", {"npc_name": "Zulrah", "time_ms": 1000})) is None


# ── xp_target / skill_target ──────────────────────────────────────────────────

class TestExperienceTargets:
    def test_xp_target_matches_skill(self):
        t = _task(type="xp_target", target="Slayer", target_value=1_000_000)
        m = engine.match_task(t, _env("experience", {"skill": "slayer", "xp": 5_000_000, "level": 90}))
        assert m == {"mode": "xp", "quantity": 0}

    def test_xp_target_wrong_skill(self):
        t = _task(type="xp_target", target="Slayer", target_value=1_000_000)
        assert engine.match_task(t, _env("experience", {"skill": "attack", "xp": 1})) is None

    def test_skill_target_level_reached(self):
        t = _task(type="skill_target", target="Agility", target_value=90)
        m = engine.match_task(t, _env("experience", {"skill": "Agility", "xp": 1, "level": 90}))
        assert m == {"mode": "first", "quantity": 1}

    def test_skill_target_level_below(self):
        t = _task(type="skill_target", target="Agility", target_value=90)
        assert engine.match_task(t, _env("experience", {"skill": "Agility", "level": 89})) is None

    def test_skill_target_ignores_drops(self):
        t = _task(type="skill_target", target="Agility", target_value=90)
        assert engine.match_task(t, _env("drop", {"skill": "Agility", "level": 99})) is None


# ── loot_value ────────────────────────────────────────────────────────────────

class TestLootValue:
    def test_any_source_folds_total_value(self):
        t = _task(type="loot_value", target_value=10_000_000)
        m = engine.match_task(t, _env("drop", {"item_name": "Coins", "npc_name": "Zulrah",
                                               "total_value": 250_000}))
        assert m == {"mode": "count", "quantity": 250_000}

    def test_target_npc_scopes_credit(self):
        t = _task(type="loot_value", target="Zulrah", target_value=10_000_000)
        env = {"item_name": "x", "npc_name": "Vorkath", "total_value": 100}
        assert engine.match_task(t, _env("drop", env)) is None
        env["npc_name"] = "zulrah"
        assert engine.match_task(t, _env("drop", env)) == {"mode": "count", "quantity": 100}

    def test_config_source_npcs_scope(self):
        t = _task(type="loot_value", target_value=1_000,
                  config={"source_npcs": ["Zulrah", "Vorkath"]})
        assert engine.match_task(t, _env("drop", {"npc_name": "Vorkath", "total_value": 5})) \
            == {"mode": "count", "quantity": 5}
        assert engine.match_task(t, _env("drop", {"npc_name": "Kraken", "total_value": 5})) is None

    def test_zero_value_and_wrong_kind_no_match(self):
        t = _task(type="loot_value", target_value=1_000)
        assert engine.match_task(t, _env("drop", {"npc_name": "Zulrah", "total_value": 0})) is None
        assert engine.match_task(t, _env("clog", {"npc_name": "Zulrah", "total_value": 50})) is None


# ── non-evaluated types ───────────────────────────────────────────────────────

class TestManualOnlyTypes:
    def test_ehp_ehb_custom_never_match(self):
        for task_type in ("ehp_target", "ehb_target", "custom"):
            t = _task(type=task_type, target="anything", target_value=1)
            for kind in ("drop", "pb", "clog", "ca", "experience"):
                assert engine.match_task(t, _env(kind, {"item_name": "anything",
                                                        "npc_name": "anything",
                                                        "skill": "anything",
                                                        "level": 99})) is None


# ── thresholds & config parsing ───────────────────────────────────────────────

class TestHelpers:
    def test_threshold_defaults_to_one(self):
        assert engine.completion_threshold(_task(target_value=None)) == 1
        assert engine.completion_threshold(_task(target_value=0)) == 1

    def test_threshold_uses_target_value(self):
        assert engine.completion_threshold(_task(type="kc_target", target_value=50)) == 50
        assert engine.completion_threshold(_task(type="xp_target", target_value=13_034_431)) == 13_034_431

    def test_first_match_types_threshold_one(self):
        assert engine.completion_threshold(_task(type="pb_target", target_value=60)) == 1
        assert engine.completion_threshold(_task(type="skill_target", target_value=99)) == 1

    def test_parse_task_config_variants(self):
        assert engine.parse_task_config(None) == {}
        assert engine.parse_task_config("") == {}
        assert engine.parse_task_config("not json") == {}
        assert engine.parse_task_config('{"kind": "any_of"}') == {"kind": "any_of"}
        assert engine.parse_task_config({"kind": "all_of"}) == {"kind": "all_of"}
        assert engine.parse_task_config("[1, 2]") == {}

    def test_item_match_quantity_none_for_missing_name(self):
        assert engine.item_match_quantity(_task(target="Abyssal whip"), None) is None
        assert engine.item_match_quantity(_task(target="Abyssal whip"), "") is None


# ── all_of / assembly distinct-item progress ─────────────────────────────────

class _Row:
    """Minimal EventCompletion stand-in for the pure rollup."""
    def __init__(self, matched_target=None, quantity=1, source_type="drop",
                 note=None, player_id=None):
        self.matched_target = matched_target
        self.quantity = quantity
        self.source_type = source_type
        self.note = note
        self.player_id = player_id


class TestDistinctItemProgress:
    def test_quantity_does_not_inflate_progress(self):
        # The original bug: one 1,338-coins drop completed a 3-item collect-all.
        rows = [_Row("Coins", quantity=1338)]
        assert engine._distinct_progress_from_rows(rows, threshold=3) == 1

    def test_distinct_items_counted_once_each(self):
        rows = [
            _Row("Bones", quantity=5),
            _Row("Coins", quantity=1338),
            _Row("bones", quantity=2),   # same item, different casing
        ]
        assert engine._distinct_progress_from_rows(rows, threshold=3) == 2

    def test_completes_with_all_items(self):
        rows = [_Row("Bones"), _Row("Coins"), _Row("Bronze axe")]
        assert engine._distinct_progress_from_rows(rows, threshold=3) == 3

    def test_manual_wildcard_rows_fill_by_quantity(self):
        # "Mark complete" awards have no matched item; their quantity fills.
        rows = [_Row("Bones"), _Row(None, quantity=2, source_type="manual")]
        assert engine._distinct_progress_from_rows(rows, threshold=3) == 3

    def test_wildcards_capped_at_threshold(self):
        rows = [_Row(None, quantity=50, source_type="manual"), _Row("Bones")]
        assert engine._distinct_progress_from_rows(rows, threshold=3) == 3

    def test_bonus_rows_ignored(self):
        rows = [_Row(None, quantity=10, source_type="bonus")]
        assert engine._distinct_progress_from_rows(rows, threshold=3) == 0

    def test_list_kind_helper(self):
        assert engine._list_kind(_task(config={"kind": "all_of"})) == "all_of"
        assert engine._list_kind(_task(config={})) is None
        assert engine._list_kind(_task(config=None)) is None

    def test_distinct_kinds(self):
        # any_of_distinct shares the all_of fold; plain any_of never does
        # (it folds quantities — two Boaters are two).
        assert set(engine.DISTINCT_ITEM_KINDS) == {"all_of", "assembly", "any_of_distinct"}
        assert "any_of" not in engine.DISTINCT_ITEM_KINDS


# ── any_of_distinct: any N DIFFERENT items (ticket #446) ────────────────────

HILT_TASK = {
    "kind": "any_of_distinct",
    "items": ["Armadyl hilt", "Bandos hilt", "Saradomin hilt", "Zamorak hilt"],
}


class TestAnyOfDistinct:
    def test_listed_items_match(self):
        task = _task(target_value=3, config=HILT_TASK)
        out = engine.match_task(task, _env("drop", {"item_name": "Bandos hilt"}))
        assert out == {"mode": "count", "quantity": 1, "matched_target": "Bandos hilt"}
        assert engine.match_task(task, _env("drop", {"item_name": "Dragon bones"})) is None

    def test_repeat_of_an_item_counts_once(self):
        # The ticket: two Mooletas toward "4 of 8 hilts" must be 1/4, not 2/4.
        rows = [_Row("Bandos hilt"), _Row("Bandos hilt"), _Row("bandos hilt")]
        assert engine._distinct_progress_from_rows(rows, threshold=3) == 1

    def test_completes_at_goal_not_list_size(self):
        rows = [_Row("Bandos hilt"), _Row("Zamorak hilt"), _Row("Armadyl hilt")]
        assert engine._distinct_progress_from_rows(rows, threshold=3) == 3
        task = _task(target_value=3, config=HILT_TASK)
        assert engine.completion_threshold(task) == 3

    def test_stack_counts_once(self):
        rows = [_Row("Saradomin hilt", quantity=2)]
        assert engine._distinct_progress_from_rows(rows, threshold=3) == 1


# ── grouped (all-of + any-of) progress ───────────────────────────────────────

GODSWORD = {
    "kind": "groups",
    "groups": [
        {"mode": "all_of",
         "items": ["Godsword shard 1", "Godsword shard 2", "Godsword shard 3"]},
        {"mode": "any_of", "need": 1,
         "items": ["Armadyl hilt", "Bandos hilt", "Saradomin hilt", "Zamorak hilt"]},
    ],
}
# Threshold = 3 (all shards) + 1 (any hilt).
GODSWORD_THRESHOLD = 4


class TestGroupedItemProgress:
    def test_groups_items_are_matchable(self):
        task = _task(config=GODSWORD)
        assert engine.item_match_quantity(task, "Godsword shard 2") == 1
        assert engine.item_match_quantity(task, "bandos hilt", 1) == 1
        assert engine.item_match_quantity(task, "Abyssal whip") is None

    def test_all_shards_without_hilt_is_incomplete(self):
        rows = [_Row("Godsword shard 1"), _Row("Godsword shard 2"), _Row("Godsword shard 3")]
        assert engine._grouped_progress_from_rows(rows, GODSWORD, GODSWORD_THRESHOLD) == 3

    def test_two_hilts_only_fill_the_hilt_group_once(self):
        rows = [_Row("Armadyl hilt"), _Row("Zamorak hilt")]
        assert engine._grouped_progress_from_rows(rows, GODSWORD, GODSWORD_THRESHOLD) == 1

    def test_duplicate_shards_do_not_inflate(self):
        rows = [_Row("Godsword shard 1", quantity=3), _Row("Godsword shard 1")]
        assert engine._grouped_progress_from_rows(rows, GODSWORD, GODSWORD_THRESHOLD) == 1

    def test_complete_godsword(self):
        rows = [
            _Row("Godsword shard 1"), _Row("Godsword shard 2"),
            _Row("Godsword shard 3"), _Row("Saradomin hilt"),
        ]
        assert engine._grouped_progress_from_rows(rows, GODSWORD, GODSWORD_THRESHOLD) == 4

    def test_any_of_group_folds_quantities(self):
        config = {
            "kind": "groups",
            "groups": [{"mode": "any_of", "need": 2,
                        "items": ["Boater", "Red boater", "Orange boater"]}],
        }
        assert engine._grouped_progress_from_rows([_Row("Boater")], config, 2) == 1
        assert engine._grouped_progress_from_rows(
            [_Row("Boater"), _Row("Boater")], config, 2) == 2
        assert engine._grouped_progress_from_rows(
            [_Row("Red boater", quantity=2)], config, 2) == 2

    def test_wildcard_manual_awards_fill_any_group(self):
        rows = [_Row(None, quantity=4, source_type="manual")]
        assert engine._grouped_progress_from_rows(rows, GODSWORD, GODSWORD_THRESHOLD) == 4

    def test_bonus_rows_ignored(self):
        rows = [_Row(None, quantity=10, source_type="bonus")]
        assert engine._grouped_progress_from_rows(rows, GODSWORD, GODSWORD_THRESHOLD) == 0


# ── any_path (either-or "dryness protection") progress ───────────────────────

# Suggestion #52's motivating case: the full Justiciar set OR any 5
# Justiciar items (duplicates folding). Threshold is a percentage.
JUSTICIAR = {
    "kind": "any_path",
    "paths": [
        {"label": "Full set",
         "groups": [{"mode": "all_of",
                     "items": ["Justiciar faceguard", "Justiciar chestguard",
                               "Justiciar legguards"]}]},
        {"label": "Any 5 pieces",
         "groups": [{"mode": "any_of", "need": 5,
                     "items": ["Justiciar faceguard", "Justiciar chestguard",
                               "Justiciar legguards"]}]},
    ],
}
ANY_PATH_THRESHOLD = 100


class TestAnyPathProgress:
    def test_path_items_are_matchable(self):
        task = _task(config=JUSTICIAR)
        assert engine.item_match_quantity(task, "Justiciar faceguard") == 1
        assert engine.item_match_quantity(task, "justiciar  LEGGUARDS", 2) == 2
        assert engine.item_match_quantity(task, "Abyssal whip") is None

    def test_progress_is_the_closest_path_percentage(self):
        # Two distinct pieces: full-set path 2/3 (66%) beats any-5 at 2/5 (40%).
        rows = [_Row("Justiciar faceguard"), _Row("Justiciar chestguard")]
        assert engine._anypath_progress_from_rows(
            rows, JUSTICIAR, ANY_PATH_THRESHOLD) == 66

    def test_full_set_completes(self):
        rows = [_Row("Justiciar faceguard"), _Row("Justiciar chestguard"),
                _Row("Justiciar legguards")]
        assert engine._anypath_progress_from_rows(
            rows, JUSTICIAR, ANY_PATH_THRESHOLD) == 100

    def test_duplicates_complete_via_the_any_of_path(self):
        # 5× the same piece never finishes the set, but the any-5 path folds
        # quantities — this is exactly the dryness-protection semantics.
        rows = [_Row("Justiciar faceguard", quantity=5)]
        assert engine._anypath_progress_from_rows(
            rows, JUSTICIAR, ANY_PATH_THRESHOLD) == 100

    def test_one_drop_advances_every_path_that_lists_it(self):
        rows = [_Row("Justiciar faceguard", quantity=4)]
        # Full set: 1/3 → 33%; any-5: 4/5 → 80%.
        assert engine._anypath_progress_from_rows(
            rows, JUSTICIAR, ANY_PATH_THRESHOLD) == 80

    def test_never_completes_one_drop_early(self):
        rows = [_Row("Justiciar faceguard", quantity=4)]
        assert engine._anypath_progress_from_rows(
            rows, JUSTICIAR, ANY_PATH_THRESHOLD) < 100

    def test_wildcard_manual_awards_advance_paths(self):
        rows = [_Row(None, quantity=3, source_type="manual")]
        assert engine._anypath_progress_from_rows(
            rows, JUSTICIAR, ANY_PATH_THRESHOLD) == 100

    def test_bonus_rows_ignored(self):
        rows = [_Row(None, quantity=10, source_type="bonus")]
        assert engine._anypath_progress_from_rows(
            rows, JUSTICIAR, ANY_PATH_THRESHOLD) == 0

    def test_empty_or_garbage_paths_yield_zero(self):
        assert engine._anypath_progress_from_rows(
            [_Row("Justiciar faceguard")], {"kind": "any_path", "paths": []},
            ANY_PATH_THRESHOLD) == 0
        assert engine._anypath_progress_from_rows(
            [_Row("Justiciar faceguard")],
            {"kind": "any_path", "paths": ["nonsense", {"groups": []}]},
            ANY_PATH_THRESHOLD) == 0


# ── any_path points paths (v2: "Full set OR 500 pts of listed items") ────────

# The full Bandos set OR 500 pts of listed items (weighted). Threshold percent.
BANDOS_POINTS = {
    "kind": "any_path",
    "paths": [
        {"label": "Full set",
         "groups": [{"mode": "all_of",
                     "items": ["Bandos chestplate", "Bandos tassets",
                               "Bandos boots"]}]},
        {"label": "500 points", "kind": "points", "need": 500,
         "items": [{"item_name": "Bandos hilt", "points": 250},
                   {"item_name": "Bandos chestplate", "points": 50}]},
    ],
}


class TestPointsPathProgress:
    def test_points_path_items_are_matchable(self):
        # The base item match fires for a points-path-only item (config kind is
        # any_path, so it credits the raw quantity — the weight is folded later).
        task = _task(config=BANDOS_POINTS)
        assert engine.item_match_quantity(task, "Bandos hilt") == 1
        assert engine.item_match_quantity(task, "bandos  HILT", 2) == 2
        assert engine.item_match_quantity(task, "Abyssal whip") is None

    def test_points_fold_weights_each_row(self):
        rows = [_Row("Bandos hilt"), _Row("Bandos chestplate", quantity=2)]
        weights = engine._path_point_weights(BANDOS_POINTS["paths"][1])
        assert engine._points_fold(rows, weights) == 250 + 50 * 2

    def test_progress_is_the_closest_path_percentage(self):
        # One hilt = 250/500 pts on the points path (50%); the set path has 0/3
        # of its OTHER pieces but 1/3 of the chestplate... hilt isn't in the set,
        # so the set stays 0 → points path leads at 50%.
        rows = [_Row("Bandos hilt")]
        assert engine._anypath_progress_from_rows(
            rows, BANDOS_POINTS, ANY_PATH_THRESHOLD) == 50

    def test_points_path_completes_at_goal(self):
        rows = [_Row("Bandos hilt", quantity=2)]  # 500 pts exactly
        assert engine._anypath_progress_from_rows(
            rows, BANDOS_POINTS, ANY_PATH_THRESHOLD) == 100

    def test_points_never_completes_one_drop_early(self):
        rows = [_Row("Bandos hilt")]  # 250/500 pts
        assert engine._anypath_progress_from_rows(
            rows, BANDOS_POINTS, ANY_PATH_THRESHOLD) < 100

    def test_a_shared_item_advances_both_paths(self):
        # The chestplate is on both paths: 1/3 of the set (33%) and 50 pts (10%).
        rows = [_Row("Bandos chestplate")]
        assert engine._anypath_progress_from_rows(
            rows, BANDOS_POINTS, ANY_PATH_THRESHOLD) == 33

    def test_wildcard_manual_award_completes_points_path(self):
        # A manual mark-complete award rides the percent scale (like a metric).
        rows = [_Row(None, quantity=100, source_type="manual")]
        assert engine._anypath_progress_from_rows(
            rows, BANDOS_POINTS, ANY_PATH_THRESHOLD) == 100

    def test_bonus_rows_ignored(self):
        rows = [_Row("Bandos hilt", quantity=5, source_type="bonus")]
        assert engine._anypath_progress_from_rows(
            rows, BANDOS_POINTS, ANY_PATH_THRESHOLD) == 0


# ── any_path metric paths (v2: "boss pet OR 5,000 KC / 10M GP") ──────────────

GWD_OR = {
    "kind": "any_path",
    "paths": [
        {"label": "Any GWD hilt",
         "groups": [{"mode": "any_of", "need": 1,
                     "items": ["Armadyl hilt", "Bandos hilt"]}]},
        {"label": "500 GWD kills", "metric": "kc",
         "npcs": ["Kree'arra", "General Graardor"], "need": 500},
        {"label": "10M from GWD", "metric": "loot_value",
         "npcs": ["Kree'arra", "General Graardor"], "need": 10_000_000},
    ],
}


class TestMetricPathMatching:
    def test_drop_from_listed_npc_matches_kc_and_gp_paths(self):
        t = _task(config=GWD_OR)
        matches = engine.match_task_all(t, _env("drop", {
            "item_name": "Rune platebody", "quantity": 1,
            "npc_name": "Kree'arra", "total_value": 39_000}))
        # Not a listed item → no item match; both metric paths credit.
        assert matches == [
            {"mode": "kc", "quantity": 1, "path": 1},
            {"mode": "count", "quantity": 39_000, "path": 2},
        ]

    def test_listed_item_drop_matches_all_three_paths(self):
        t = _task(config=GWD_OR)
        matches = engine.match_task_all(t, _env("drop", {
            "item_name": "Armadyl hilt", "quantity": 1,
            "npc_name": "Kree'arra", "total_value": 25_000_000}))
        assert [(m["mode"], m.get("path")) for m in matches] == [
            ("count", None), ("kc", 1), ("count", 2)]
        assert matches[0]["matched_target"] == "Armadyl hilt"

    def test_drop_from_unlisted_npc_ignores_metric_paths(self):
        t = _task(config=GWD_OR)
        assert engine.match_task_all(t, _env("drop", {
            "item_name": "Rune platebody", "quantity": 1,
            "npc_name": "Zulrah", "total_value": 39_000})) == []

    def test_zero_value_drop_still_counts_the_kill(self):
        t = _task(config=GWD_OR)
        assert engine.match_task_all(t, _env("drop", {
            "item_name": "Ashes", "quantity": 1,
            "npc_name": "General Graardor", "total_value": 0})) == [
            {"mode": "kc", "quantity": 1, "path": 1}]

    def test_unscoped_gp_path_takes_any_drop(self):
        cfg = {"kind": "any_path", "paths": [
            {"groups": [{"mode": "any_of", "need": 1, "items": ["Armadyl hilt"]}]},
            {"metric": "loot_value", "need": 1_000_000},
        ]}
        assert engine.match_task_all(_task(config=cfg), _env("drop", {
            "item_name": "Rune platebody", "npc_name": "Zulrah",
            "total_value": 5_000})) == [
            {"mode": "count", "quantity": 5_000, "path": 1}]

    def test_wom_kc_matches_kc_path_via_precomputed_metrics(self):
        # State-load dicts carry resolved wom metrics per kc path; the
        # reconciler's absolute-KC envelope folds through the path watermark.
        t = _task(config=GWD_OR, metric_paths=[
            {"idx": 1, "metric": "kc", "need": 500,
             "npcs": frozenset({"kree'arra", "general graardor"}),
             "wom_metrics": {"kreearra": "kree'arra"}},
            {"idx": 2, "metric": "loot_value", "need": 10_000_000,
             "npcs": frozenset({"kree'arra", "general graardor"})},
        ])
        assert engine.match_task_all(t, _env("wom_kc", {
            "boss_metric": "kreearra", "kc": 210})) == [
            {"mode": "kc_abs", "quantity": 0, "path": 1}]
        # A boss outside the path's metric map stays unmatched.
        assert engine.match_task_all(t, _env("wom_kc", {
            "boss_metric": "zulrah", "kc": 99})) == []

    def test_non_any_path_task_defers_to_single_match(self):
        t = _task(type="kc_target", target="Zulrah", target_value=50)
        env = _env("drop", {"item_name": "x", "npc_name": "Zulrah"})
        assert engine.match_task_all(t, env) == [engine.match_task(t, env)]

    def test_pet_submission_credits_pet_flagged_item_path_only(self):
        cfg = {"kind": "any_path", "pet_items": ["Pet kree'arra"], "paths": [
            {"groups": [{"mode": "any_of", "need": 1, "items": ["Pet kree'arra"]}]},
            {"metric": "kc", "npcs": ["Kree'arra"], "need": 500},
        ]}
        matches = engine.match_task_all(
            _task(config=cfg), _env("pet", {"pet_name": "Pet kree'arra"}))
        assert len(matches) == 1
        assert matches[0]["mode"] == "count" and "path" not in matches[0]

    def test_match_kc_scope_is_per_path_and_npc(self):
        t = _task(config=GWD_OR)
        assert engine._match_kc_scope(
            t, {"mode": "kc", "path": 1}, "kree'arra") == "1:p1:kree'arra"
        # kc_target matches (no path) keep the legacy shape — as a string, so
        # the caller's `+ window_scope(...)` cannot raise.
        kc = _task(type="kc_target", target="Zulrah", config={})
        assert engine._match_kc_scope(kc, {"mode": "kc"}, "zulrah") == "1"


class TestMetricPathProgress:
    def test_kc_rows_fold_into_their_own_path(self):
        rows = [_Row(None, quantity=250, note="path:1")]
        assert engine._anypath_progress_from_rows(rows, GWD_OR, ANY_PATH_THRESHOLD) == 50

    def test_metric_rows_never_leak_into_item_paths(self):
        # 3 kills = 0% (floored); a wildcard leak would score the 1-hilt path 100.
        rows = [_Row(None, quantity=3, note="path:1")]
        assert engine._anypath_progress_from_rows(rows, GWD_OR, ANY_PATH_THRESHOLD) == 0

    def test_item_rows_do_not_feed_metric_paths(self):
        cfg = {"kind": "any_path", "paths": [
            {"metric": "kc", "npcs": ["Kree'arra"], "need": 2},
            {"metric": "loot_value", "need": 1_000_000},
        ]}
        rows = [_Row("Armadyl hilt", quantity=5)]
        assert engine._anypath_progress_from_rows(rows, cfg, ANY_PATH_THRESHOLD) == 0

    def test_wildcard_awards_are_percent_points_on_metric_paths(self):
        # Manual awards carry no path tag; on the percent-scaled task they
        # advance metric paths as percent points — the admin "mark complete"
        # award (threshold − done) must finish a metric-only task.
        cfg = {"kind": "any_path", "paths": [
            {"metric": "kc", "npcs": ["Kree'arra"], "need": 5000},
            {"metric": "loot_value", "need": 1_000_000},
        ]}
        partial = [_Row(None, quantity=5, source_type="manual")]
        assert engine._anypath_progress_from_rows(partial, cfg, ANY_PATH_THRESHOLD) == 5
        complete = [_Row(None, quantity=2500, note="path:0"),   # 50% of the KC path
                    _Row(None, quantity=50, source_type="manual")]
        assert engine._anypath_progress_from_rows(complete, cfg, ANY_PATH_THRESHOLD) == 100

    def test_gp_path_completes_at_need(self):
        rows = [_Row(None, quantity=6_000_000, note="path:2"),
                _Row(None, quantity=4_000_000, note="path:2")]
        assert engine._anypath_progress_from_rows(rows, GWD_OR, ANY_PATH_THRESHOLD) == 100

    def test_mixed_progress_takes_the_closest_path(self):
        rows = [_Row("Bandos hilt"),                      # item path done (100)
                _Row(None, quantity=100, note="path:1")]  # kc 20%
        assert engine._anypath_progress_from_rows(rows, GWD_OR, ANY_PATH_THRESHOLD) == 100

    def test_untagged_wildcards_still_credit_item_paths(self):
        rows = [_Row(None, quantity=1, source_type="manual")]
        assert engine._anypath_progress_from_rows(rows, GWD_OR, ANY_PATH_THRESHOLD) == 100

    def test_bonus_rows_ignored_even_when_tagged(self):
        rows = [_Row(None, quantity=500, source_type="bonus", note="path:1")]
        assert engine._anypath_progress_from_rows(rows, GWD_OR, ANY_PATH_THRESHOLD) == 0

    def test_row_path_idx_parsing(self):
        assert engine._row_path_idx(_Row(note="path:2")) == 2
        assert engine._row_path_idx(_Row(note="path:x")) is None
        assert engine._row_path_idx(_Row(note="an admin note")) is None
        assert engine._row_path_idx(_Row()) is None

    def test_row_path_idx_parses_combined_admin_note(self):
        # Manual path awards carry the admin's reason alongside the tag.
        assert engine._row_path_idx(_Row(note="path:1 | joined mid-event")) == 1
        assert engine._row_path_idx(_Row(note=engine._path_note(3, "x"))) == 3
        # Free text that merely starts with "path:" is not a tag.
        assert engine._row_path_idx(_Row(note="path: see screenshot")) is None

    def test_path_note_roundtrip(self):
        assert engine._path_note(2) == "path:2"
        assert engine._path_note(2, "credited by hand") == "path:2 | credited by hand"

    def test_display_note_strips_engine_tag(self):
        assert engine.display_note(None) is None
        assert engine.display_note("") is None
        assert engine.display_note("an admin note") == "an admin note"
        assert engine.display_note("path:2") is None
        assert engine.display_note("path:2 | joined mid-event") == "joined mid-event"
        # Free text that merely starts with "path:" survives untouched.
        assert engine.display_note("path: see screenshot") == "path: see screenshot"

    def test_tagged_metric_row_with_admin_note_still_folds_to_its_path(self):
        rows = [_Row(None, quantity=250, note="path:1 | manual credit")]
        assert engine._anypath_progress_from_rows(rows, GWD_OR, ANY_PATH_THRESHOLD) == 50


# ── DT2 vestige pity rolls (Gold ring counts as the vestige) ──────────────────

class TestVestigeRings:
    def test_ring_credits_target_vestige_one_unit_per_drop(self):
        # The second successful roll drops a 2-ring STACK — still one vestige.
        t = _task(target="Ultor vestige", target_value=1)
        m = engine.match_task(t, _env("drop", {
            "item_name": "Gold ring", "quantity": 2, "npc_name": "Vardorvis"}))
        assert m == {"mode": "count", "quantity": 1,
                     "matched_target": "Ultor vestige"}

    def test_ring_from_awakened_variant_counts(self):
        t = _task(target="Venator vestige")
        m = engine.match_task(t, _env("drop", {
            "item_name": "Gold ring", "quantity": 1,
            "npc_name": "Leviathan (Awakened)"}))
        assert m is not None and m["matched_target"] == "Venator vestige"

    def test_ring_from_the_wrong_boss_does_not_credit(self):
        t = _task(target="Ultor vestige")
        assert engine.match_task(t, _env("drop", {
            "item_name": "Gold ring", "quantity": 1,
            "npc_name": "The Leviathan"})) is None

    def test_ring_ignored_when_no_vestige_listed(self):
        t = _task(target="Abyssal whip")
        assert engine.match_task(t, _env("drop", {
            "item_name": "Gold ring", "quantity": 2, "npc_name": "Vardorvis"})) is None

    def test_listed_gold_ring_keeps_literal_stack_semantics(self):
        # A task genuinely about gold rings is untouched by the alias.
        t = _task(config={"kind": "any_of", "items": ["Gold ring"]}, target_value=5)
        m = engine.match_task(t, _env("drop", {
            "item_name": "Gold ring", "quantity": 2, "npc_name": "Vardorvis"}))
        assert m == {"mode": "count", "quantity": 2, "matched_target": "Gold ring"}

    def test_ring_credits_vestige_in_any_of_list_case_insensitive(self):
        t = _task(config={"kind": "any_of",
                          "items": ["Ultor vestige", "Magus vestige"]},
                  target_value=2)
        m = engine.match_task(t, _env("drop", {
            "item_name": "gold RING", "quantity": 2, "npc_name": "duke sucellus"}))
        assert m == {"mode": "count", "quantity": 1,
                     "matched_target": "Magus vestige"}

    def test_ring_credits_point_collection_at_the_vestige_weight(self):
        t = _task(config={"kind": "point_collection",
                          "items": [{"item_name": "Bellator vestige", "points": 40}]},
                  target_value=100)
        m = engine.match_task(t, _env("drop", {
            "item_name": "Gold ring", "quantity": 2, "npc_name": "The Whisperer"}))
        assert m == {"mode": "count", "quantity": 40,
                     "matched_target": "Bellator vestige"}

    def test_clog_gold_ring_never_aliases(self):
        # Rings have no vestige clog: only DROPS carry the pity signal.
        t = _task(target="Ultor vestige")
        assert engine.match_task(t, _env("clog", {
            "item_name": "Gold ring", "npc_name": "Vardorvis"})) is None

    def test_ring_credits_vestige_inside_any_path_item_path(self):
        cfg = {"kind": "any_path", "paths": [
            {"groups": [{"mode": "any_of", "need": 1, "items": ["Ultor vestige"]}]},
            {"metric": "kc", "npcs": ["Vardorvis"], "need": 500},
        ]}
        matches = engine.match_task_all(_task(config=cfg), _env("drop", {
            "item_name": "Gold ring", "quantity": 2, "npc_name": "Vardorvis",
            "total_value": 0}))
        assert [(m["mode"], m.get("path"), m.get("matched_target"))
                for m in matches] == [("count", None, "Ultor vestige"),
                                      ("kc", 1, None)]

    # config.vestige_rings = false: the task's own "rings don't count" switch.

    def test_rings_off_task_ignores_the_ring(self):
        t = _task(target="Ultor vestige", config={"vestige_rings": False})
        assert engine.match_task(t, _env("drop", {
            "item_name": "Gold ring", "quantity": 1, "npc_name": "Vardorvis"})) is None

    def test_rings_off_task_still_counts_the_vestige_itself(self):
        t = _task(target="Ultor vestige", config={"vestige_rings": False})
        m = engine.match_task(t, _env("drop", {
            "item_name": "Ultor vestige", "quantity": 1, "npc_name": "Vardorvis"}))
        assert m == {"mode": "count", "quantity": 1,
                     "matched_target": "Ultor vestige"}

    def test_rings_off_applies_to_list_kinds(self):
        t = _task(config={"kind": "point_collection", "vestige_rings": False,
                          "items": [{"item_name": "Bellator vestige", "points": 40}]},
                  target_value=100)
        assert engine.match_task(t, _env("drop", {
            "item_name": "Gold ring", "quantity": 2,
            "npc_name": "The Whisperer"})) is None

    def test_explicit_true_is_the_default(self):
        t = _task(target="Magus vestige", config={"vestige_rings": True})
        m = engine.match_task(t, _env("drop", {
            "item_name": "Gold ring", "quantity": 1, "npc_name": "Duke Sucellus"}))
        assert m is not None and m["matched_target"] == "Magus vestige"

    def test_rings_off_keeps_a_listed_gold_ring_counting(self):
        # The switch is about the vestige alias only: a list that names Gold
        # ring itself still takes the ring as a ring.
        t = _task(config={"kind": "any_of", "vestige_rings": False,
                          "items": ["Gold ring", "Ultor vestige"]}, target_value=3)
        m = engine.match_task(t, _env("drop", {
            "item_name": "Gold ring", "quantity": 2, "npc_name": "Vardorvis"}))
        assert m == {"mode": "count", "quantity": 2, "matched_target": "Gold ring"}

    def test_competition_rule_with_rings_off_ignores_the_ring(self):
        def _comp(rule_config):
            embedded = _task(target="Magus vestige", target_value=1,
                             config=rule_config)
            return {"id": 1, "event_id": 10, "type": "competition",
                    "config": {}, "competition": {"task_rules": [
                        {"id": 3, "kinds": ["drop", "clog"], "task": embedded}]}}

        ring = _env("drop", {"item_name": "Gold ring", "quantity": 1,
                             "npc_name": "Duke Sucellus", "total_value": 0})
        on = engine.match_task_all(_comp({}), ring)
        assert [m["bonus"] for m in on] == [{"rule_id": 3, "type": "task"}]
        assert engine.match_task_all(_comp({"vestige_rings": False}), ring) == []


# ── pb completion requirements (times / unique_players / whole_team) ─────────

class TestPbCompletionModes:
    def _pb_env(self, ms=65_000):
        return _env("pb", {"npc_name": "Zulrah", "time_ms": ms})

    def test_legacy_stays_first_mode(self):
        t = _task(type="pb_target", target="Zulrah", target_value=70, config={})
        assert engine.match_task(t, self._pb_env()) == {"mode": "first", "quantity": 1}

    def test_times_one_stays_first_mode(self):
        t = _task(type="pb_target", target="Zulrah", target_value=70,
                  config={"mode": "times", "need": 1})
        assert engine.match_task(t, self._pb_env()) == {"mode": "first", "quantity": 1}

    def test_counted_modes_are_count_matches(self):
        for cfg in ({"mode": "times", "need": 5},
                    {"mode": "unique_players", "need": 3},
                    {"mode": "whole_team"}):
            t = _task(type="pb_target", target="Zulrah", target_value=70, config=cfg)
            assert engine.match_task(t, self._pb_env()) == {"mode": "count", "quantity": 1}

    def test_slow_kill_still_no_match(self):
        t = _task(type="pb_target", target="Zulrah", target_value=70,
                  config={"mode": "times", "need": 5})
        assert engine.match_task(t, self._pb_env(ms=71_000)) is None

    def test_threshold_per_mode(self):
        assert engine.completion_threshold(
            {"type": "pb_target", "target_value": 70}) == 1
        assert engine.completion_threshold(
            {"type": "pb_target", "target_value": 70,
             "config": {"mode": "times", "need": 5}}) == 5
        assert engine.completion_threshold(
            {"type": "pb_target", "target_value": 70,
             "config": {"mode": "unique_players", "need": 4}}) == 4
        # whole_team resolves per team at apply time; the pure fallback is 1.
        assert engine.completion_threshold(
            {"type": "pb_target", "target_value": 70,
             "config": {"mode": "whole_team"}}) == 1

    def test_pb_mode_parses_string_configs_and_garbage(self):
        assert engine._pb_mode(
            {"config": '{"mode": "unique_players", "need": 3}'}) == ("unique_players", 3)
        assert engine._pb_mode({"config": None}) == ("times", 1)
        assert engine._pb_mode({"config": {"mode": "nonsense", "need": "x"}}) == ("times", 1)

    def test_distinct_players_fold(self):
        rows = [_Row(player_id=1), _Row(player_id=1), _Row(player_id=2),
                _Row(None, quantity=2, source_type="manual"),  # admin wildcard
                _Row(player_id=9, source_type="bonus")]
        assert engine._distinct_players_from_rows(rows, 10) == 4
        assert engine._distinct_players_from_rows(rows, 3) == 3


# ── kc dedupe: kill_count keying + cooldown fallback ─────────────────────────

class _FakeRedis:
    def __init__(self):
        self.sets = {}
        self.kv = {}

    def sadd(self, key, member):
        s = self.sets.setdefault(key, set())
        if member in s:
            return 0
        s.add(member)
        return 1

    def expire(self, key, ttl):
        return True

    def get(self, key):
        return self.kv.get(key)

    def set(self, key, value, ex=None):
        self.kv[key] = str(value)

    def exists(self, key):
        return 1 if key in self.kv else 0

    def delete(self, key):
        self.kv.pop(key, None)


class TestKcDedupe:
    def test_same_kill_count_counts_once(self):
        r = _FakeRedis()
        env = _env("drop", {"npc_name": "Zulrah", "kill_count": 12})
        assert engine._kc_dedupe(r, 2, 9, 5, env) is True
        assert engine._kc_dedupe(r, 2, 9, 5, env) is False  # second stack, same kill

    def test_new_kill_count_counts_again(self):
        r = _FakeRedis()
        assert engine._kc_dedupe(r, 2, 9, 5, _env("drop", {"npc_name": "Zulrah", "kill_count": 12})) is True
        assert engine._kc_dedupe(r, 2, 9, 5, _env("drop", {"npc_name": "Zulrah", "kill_count": 13})) is True

    def test_zero_kill_count_uses_cooldown_not_collapse(self):
        # The plugin sends 0 when KC is unavailable — two kills far apart must
        # BOTH count (0 must not dedupe them into one).
        r = _FakeRedis()
        assert engine._kc_dedupe(r, 2, 9, 5, _env("drop", {"npc_name": "Zulrah", "kill_count": 0}, ts=1000)) is True
        assert engine._kc_dedupe(r, 2, 9, 5, _env("drop", {"npc_name": "Zulrah", "kill_count": 0}, ts=1100)) is True

    def test_missing_kill_count_stacks_within_cooldown_count_once(self):
        # The original bug: one kill dropping 3 stacks (each its own guid,
        # 1-2s apart) counted as 3 kills.
        r = _FakeRedis()
        assert engine._kc_dedupe(r, 2, 9, 5, _env("drop", {"npc_name": "Zulrah"}, guid="a", ts=1000)) is True
        assert engine._kc_dedupe(r, 2, 9, 5, _env("drop", {"npc_name": "Zulrah"}, guid="b", ts=1001)) is False
        assert engine._kc_dedupe(r, 2, 9, 5, _env("drop", {"npc_name": "Zulrah"}, guid="c", ts=1002)) is False
        # ...and the next real kill (past the cooldown) counts.
        assert engine._kc_dedupe(r, 2, 9, 5, _env("drop", {"npc_name": "Zulrah"}, guid="d", ts=1065)) is True

    def test_string_kill_count_coerced(self):
        # Embed field values arrive as strings.
        r = _FakeRedis()
        env = _env("drop", {"npc_name": "Zulrah", "kill_count": "12"})
        assert engine._kc_dedupe(r, 2, 9, 5, env) is True
        assert engine._kc_dedupe(r, 2, 9, 5, env) is False

    def test_players_deduped_independently(self):
        r = _FakeRedis()
        assert engine._kc_dedupe(r, 2, 9, 5, _env("drop", {"npc_name": "Zulrah"}, ts=1000, player_id=5)) is True
        assert engine._kc_dedupe(r, 2, 9, 6, _env("drop", {"npc_name": "Zulrah"}, ts=1001, player_id=6)) is True


# ── submission_policy (api_only / confirm_non_api / all) ─────────────────────

def _event(**kw):
    base = {
        "id": 10, "name": "ev", "group_id": 1,
        "requires_confirmation": False, "submission_policy": "all",
        "has_bingo": False, "board_size": 5,
        "bonus_line_points": 0, "bonus_blackout_points": 0,
        "window_start": None, "window_end": None,
    }
    base.update(kw)
    return base


class TestSubmissionPolicy:
    def test_all_accepts_both_sources(self):
        ev = _event(submission_policy="all")
        assert engine.accepts_submission_source(ev, {"used_api": True}) is True
        assert engine.accepts_submission_source(ev, {"used_api": False}) is True
        assert engine.accepts_submission_source(ev, {}) is True  # legacy envelope

    def test_api_only_rejects_non_api(self):
        ev = _event(submission_policy="api_only")
        assert engine.accepts_submission_source(ev, {"used_api": True}) is True
        assert engine.accepts_submission_source(ev, {"used_api": False}) is False
        assert engine.accepts_submission_source(ev, {}) is False  # legacy envelope

    def test_confirm_non_api_accepts_but_holds(self):
        ev = _event(submission_policy="confirm_non_api")
        task = _task()
        assert engine.accepts_submission_source(ev, {"used_api": False}) is True
        assert engine.completion_status(ev, task, {"used_api": True}) == "auto"
        assert engine.completion_status(ev, task, {"used_api": False}) == "pending"
        assert engine.completion_status(ev, task, {}) == "pending"  # legacy envelope

    def test_requires_confirmation_still_forces_pending(self):
        env = {"used_api": True}
        assert engine.completion_status(
            _event(requires_confirmation=True), _task(), env) == "pending"
        assert engine.completion_status(
            _event(), _task(requires_confirmation=True), env) == "pending"

    def test_all_policy_auto_for_non_api(self):
        assert engine.completion_status(_event(), _task(), {"used_api": False}) == "auto"

    def test_handle_envelope_skips_api_only_event_for_non_api(self):
        # End-to-end through handle_envelope: the api_only event is skipped
        # before any task matching / DB work (session=None would blow up
        # if a match were recorded).
        state = engine.MatcherState(
            events={10: _event(submission_policy="api_only")},
            tasks_by_event={10: [_task(target="Twisted bow")]},
            participants={5: [(10, 77, None)]},
        )
        env = _env("drop", {"item_name": "Twisted bow", "quantity": 1})
        env["used_api"] = False
        assert engine.handle_envelope(None, _FakeRedis(), state, env) == []


# ── loot_value minimum drop value (t58) ──────────────────────────────────────

def _gp_task(min_value=None, strict=False, **kw):
    config = {}
    if min_value is not None:
        config["min_value"] = min_value
    if strict:
        config["min_value_strict"] = True
    return _task(type="loot_value", target_value=1_000_000_000, config=config, **kw)


def _drop(value, npc="Zulrah"):
    return _env("drop", {"item_name": "Bones", "npc_name": npc, "total_value": value})


class TestLootValueMinimum:
    """``config.min_value`` keeps sub-threshold drops counting toward the GP
    total but out of the review queue; ``min_value_strict`` opts into not
    counting them at all. Unset = the pre-t58 behaviour, exactly."""

    REVIEW_EVERYTHING = dict(requires_confirmation=True,
                             submission_policy="confirm_non_api")

    def test_below_threshold_still_counts(self):
        assert engine.match_task(_gp_task(100_000), _drop(500)) \
            == {"mode": "count", "quantity": 500}

    def test_below_threshold_skips_review(self):
        ev = _event(**self.REVIEW_EVERYTHING)
        t = _gp_task(100_000, requires_confirmation=True)
        assert engine.completion_status(ev, t, _drop(99_999)) == "auto"

    def test_at_or_above_threshold_follows_review_policy(self):
        ev = _event(**self.REVIEW_EVERYTHING)
        t = _gp_task(100_000, requires_confirmation=True)
        assert engine.completion_status(ev, t, _drop(100_000)) == "pending"
        assert engine.completion_status(ev, t, _drop(5_000_000)) == "pending"

    def test_unset_reviews_every_drop_as_before(self):
        ev = _event(**self.REVIEW_EVERYTHING)
        for task in (_gp_task(), _gp_task(0), _gp_task("junk")):
            assert engine.completion_status(ev, task, _drop(1)) == "pending"
            assert engine.match_task(task, _drop(1)) == {"mode": "count", "quantity": 1}

    def test_threshold_does_not_force_review_on_an_open_event(self):
        # The gate only ever removes review, never adds it.
        assert engine.completion_status(_event(), _gp_task(100_000), _drop(50_000)) == "auto"
        assert engine.completion_status(_event(), _gp_task(100_000), _drop(50_000_000)) == "auto"

    def test_other_task_types_are_untouched(self):
        # A min_value on a non-loot_value task is meaningless, not a bypass.
        ev = _event(**self.REVIEW_EVERYTHING)
        t = _task(target="Bones", config={"min_value": 100_000})
        assert engine.completion_status(ev, t, _drop(1)) == "pending"

    def test_valueless_envelopes_still_review(self):
        ev = _event(**self.REVIEW_EVERYTHING)
        t = _gp_task(100_000, requires_confirmation=True)
        assert engine.completion_status(ev, t, _env("clog", {"item_name": "Bones"})) == "pending"
        assert engine.completion_status(ev, t, {"used_api": False}) == "pending"

    def test_strict_mode_discards_sub_threshold_drops(self):
        t = _gp_task(100_000, strict=True)
        assert engine.match_task(t, _drop(99_999)) is None
        assert engine.match_task(t, _drop(100_000)) == {"mode": "count", "quantity": 100_000}

    def test_strict_flag_alone_is_inert(self):
        # No threshold to be strict about — every drop counts.
        t = _gp_task(strict=True)
        assert engine.match_task(t, _drop(1)) == {"mode": "count", "quantity": 1}

    def test_metric_path_threshold_is_per_path(self):
        cfg = {"kind": "any_path", "paths": [
            {"metric": "loot_value", "need": 10_000_000, "min_value": 100_000},
            {"metric": "loot_value", "need": 10_000_000},
        ]}
        t = _task(config=cfg, requires_confirmation=True)
        ev = _event(**self.REVIEW_EVERYTHING)
        # Both paths credit the junk drop; only the one with the floor skips review.
        assert engine.match_task_all(t, _drop(500)) == [
            {"mode": "count", "quantity": 500, "path": 0},
            {"mode": "count", "quantity": 500, "path": 1},
        ]
        assert engine.completion_status(ev, t, _drop(500), 0) == "auto"
        assert engine.completion_status(ev, t, _drop(500), 1) == "pending"
        assert engine.completion_status(ev, t, _drop(500_000), 0) == "pending"

    def test_metric_path_strict_mode_drops_the_path_only(self):
        cfg = {"kind": "any_path", "paths": [
            {"metric": "loot_value", "need": 10_000_000,
             "min_value": 100_000, "min_value_strict": True},
            {"metric": "kc", "npcs": ["Zulrah"], "need": 500},
        ]}
        assert engine.match_task_all(_task(config=cfg), _drop(500)) == [
            {"mode": "kc", "quantity": 1, "path": 1}]


# ── bingo events only track tasks bound to a board tile ──────────────────────

class TestBingoBoardScoping:
    """A bingo event's task list may hold more tasks than the board has tiles
    (e.g. leftovers picked at creation but never placed). Those unbound tasks
    must not track completion — otherwise they fire completion messages while
    no tile is marked. Matching is restricted to cell-bound tasks; session=None
    proves the unbound task is skipped before any DB work."""

    def test_unbound_task_in_bingo_event_is_skipped(self):
        state = engine.MatcherState(
            events={10: _event(has_bingo=True)},
            tasks_by_event={10: [_task(id=1, target="Twisted bow")]},
            cells_by_task={},  # no cell bound to task 1 → off the board
            participants={5: [(10, 77, None)]},
        )
        env = _env("drop", {"item_name": "Twisted bow", "quantity": 1})
        assert engine.handle_envelope(None, _FakeRedis(), state, env) == []

    def test_standard_event_still_tracks_unbound_tasks(self):
        # has_bingo False → the bingo restriction never applies, so a task with
        # no cell binding still matches (reaching record_match, which needs a
        # real session — hence the AttributeError, proving the match was NOT
        # skipped by the bingo gate).
        state = engine.MatcherState(
            events={10: _event(has_bingo=False)},
            tasks_by_event={10: [_task(id=1, target="Twisted bow")]},
            cells_by_task={},
            participants={5: [(10, 77, None)]},
        )
        env = _env("drop", {"item_name": "Twisted bow", "quantity": 1})
        import pytest
        with pytest.raises(AttributeError):
            engine.handle_envelope(None, _FakeRedis(), state, env)


# ── ended-event tombstone: an end (manual included) stops matching NOW ───────

class TestEndedTombstone:
    """The matcher state snapshot can be a refresh-interval stale, and a
    PREMATURE manual end can't rely on the window check (ends_at is still in
    the future) — the Redis tombstone stamped by end_event is what makes the
    end take effect immediately. session=None proves a gated envelope is
    skipped before any DB work."""

    def _state(self):
        return engine.MatcherState(
            events={10: _event()},
            tasks_by_event={10: [_task(target="Twisted bow")]},
            participants={5: [(10, 77, None)]},
        )

    def test_tombstoned_event_is_skipped(self):
        r = _FakeRedis()
        engine.set_ended_tombstone(r, 10)
        env = _env("drop", {"item_name": "Twisted bow", "quantity": 1})
        assert engine.handle_envelope(None, r, self._state(), env) == []

    def test_clearing_the_tombstone_reopens_matching(self):
        r = _FakeRedis()
        engine.set_ended_tombstone(r, 10)
        engine.clear_ended_tombstone(r, 10)
        env = _env("drop", {"item_name": "Twisted bow", "quantity": 1})
        import pytest
        # Reaches record_match (needs a real session) → not gated.
        with pytest.raises(AttributeError):
            engine.handle_envelope(None, r, self._state(), env)

    def test_fails_open_without_exists_support(self):
        # A conn that can't answer (stub, Redis error) must read as "not
        # ended" — a false positive here would consume the envelope and drop
        # earned credit.
        class _NoExists:
            pass

        assert engine.is_event_ended(_NoExists(), 10) is False
        assert engine.is_event_ended(None, 10) is False


# ── t274: windows are judged by the envelope's receive time ────────────────

class TestReceiveTimeWindow:
    """Producers stamp ``ts`` with the server's receive time (t274), so an
    outage replay is judged as of when it reached us, not when it was
    processed. session=None: a rejected envelope returns [] before any DB
    work; an accepted one reaches record_match and raises AttributeError."""

    START = datetime(2026, 10, 1, 12, 0)
    END = datetime(2026, 10, 1, 18, 0)

    def _state(self, joined_at=None):
        return engine.MatcherState(
            events={10: _event(window_start=self.START, window_end=self.END)},
            tasks_by_event={10: [_task(target="Twisted bow")]},
            participants={5: [(10, 77, joined_at)]},
        )

    def _env_at(self, when):
        return _env("drop", {"item_name": "Twisted bow", "quantity": 1},
                    ts=int(when.timestamp()))

    def test_earned_before_the_start_is_not_credited(self):
        env = self._env_at(self.START - timedelta(minutes=30))
        assert engine.handle_envelope(None, _FakeRedis(), self._state(), env) == []

    def test_earned_inside_but_processed_after_the_end_is_credited(self):
        # The event is still loaded (its end is being held); the drop was
        # received at 17:30, processed whenever.
        env = self._env_at(self.END - timedelta(minutes=30))
        with pytest.raises(AttributeError):
            engine.handle_envelope(None, _FakeRedis(), self._state(), env)

    def test_received_after_the_end_is_not_credited(self):
        env = self._env_at(self.END + timedelta(minutes=1))
        assert engine.handle_envelope(None, _FakeRedis(), self._state(), env) == []

    def test_received_before_joining_is_not_credited(self):
        joined = self.START + timedelta(hours=2)
        env = self._env_at(joined - timedelta(minutes=5))
        assert engine.handle_envelope(
            None, _FakeRedis(), self._state(joined_at=joined), env) == []


# ── t274: late arrivals for ended events are kept, not scored ───────────────

class _LateRedis:
    """Enough Redis for capture_late + the tombstone check."""

    def __init__(self):
        self.kv, self.sets, self.lists = {}, {}, {}

    def exists(self, key):
        return 1 if key in self.kv else 0

    def get(self, key):
        return self.kv.get(key)

    def set(self, key, value, ex=None, nx=False):
        if nx and key in self.kv:
            return None
        self.kv[key] = str(value)
        return True

    def sadd(self, key, member):
        s = self.sets.setdefault(key, set())
        if member in s:
            return 0
        s.add(member)
        return 1

    def pipeline(self):
        outer = self

        class P:
            def __init__(self):
                self.ops = []

            def __getattr__(self, name):
                return lambda *a, **k: self.ops.append((name, a))

            def execute(self):
                for name, a in self.ops:
                    if name == "rpush":
                        outer.lists.setdefault(a[0], []).extend(a[1:])
        return P()


class TestLateArrivals:
    START = datetime(2026, 10, 1, 12, 0)
    END = datetime(2026, 10, 1, 18, 0)

    def _ended_state(self, joined_at=None):
        ev = _event(window_start=self.START, window_end=self.END)
        return engine.MatcherState(
            ended_events={10: ev},
            ended_tasks_by_event={10: [_task(target="Twisted bow")]},
            ended_participants={5: [(10, 77, joined_at)]},
        )

    def _env_at(self, when, item="Twisted bow", guid="g-1"):
        return _env("drop", {"item_name": item, "quantity": 1}, guid=guid,
                    ts=int(when.timestamp()))

    def _kept(self, r):
        return [json.loads(x) for x in r.lists.get("events:late:10", [])]

    def test_earned_inside_the_window_is_kept_not_scored(self):
        r = _LateRedis()
        env = self._env_at(self.END - timedelta(minutes=10))
        assert engine.handle_envelope(None, r, self._ended_state(), env) == []
        kept = self._kept(r)
        assert len(kept) == 1 and kept[0]["team_id"] == 77
        assert kept[0]["envelope"]["guid"] == "g-1"
        assert "events:late:10:notified" in r.kv

    def test_a_replayed_duplicate_is_kept_once(self):
        r = _LateRedis()
        env = self._env_at(self.END - timedelta(minutes=10))
        engine.handle_envelope(None, r, self._ended_state(), env)
        engine.handle_envelope(None, r, self._ended_state(), env)
        assert len(self._kept(r)) == 1

    def test_only_the_first_capture_notifies(self):
        r = _LateRedis()
        first = engine.capture_late(r, 10, 77, self._env_at(self.START, guid="a"))
        second = engine.capture_late(r, 10, 77, self._env_at(self.START, guid="b"))
        assert first is True and second is False

    def test_outside_the_window_or_before_joining_is_ignored(self):
        r = _LateRedis()
        after = self._env_at(self.END + timedelta(minutes=1))
        before = self._env_at(self.START - timedelta(minutes=1))
        engine.handle_envelope(None, r, self._ended_state(), after)
        engine.handle_envelope(None, r, self._ended_state(), before)
        joined = self.START + timedelta(hours=3)
        early = self._env_at(joined - timedelta(minutes=5))
        engine.handle_envelope(None, r, self._ended_state(joined_at=joined), early)
        assert self._kept(r) == []

    def test_a_drop_no_task_wanted_is_ignored(self):
        r = _LateRedis()
        env = self._env_at(self.END - timedelta(minutes=10), item="Bones")
        engine.handle_envelope(None, r, self._ended_state(), env)
        assert self._kept(r) == []

    def test_wom_and_effort_only_envelopes_are_never_late(self):
        ev = _event(window_start=self.START, window_end=self.END)
        t = [_task(target="Twisted bow")]
        wom = dict(self._env_at(self.START), source="wom")
        effort = _env("drop", {"item_name": "Twisted bow", "effort_only": True},
                      ts=int(self.START.timestamp()))
        assert not engine._late_match(ev, t, wom, self.START, None)
        assert not engine._late_match(ev, t, effort, self.START, None)

    def test_tombstoned_live_event_keeps_the_late_arrival(self):
        # The snapshot still lists the event as live; the end tombstone is up.
        r = _LateRedis()
        engine.set_ended_tombstone(r, 10)
        state = engine.MatcherState(
            events={10: _event(window_start=self.START, window_end=self.END)},
            tasks_by_event={10: [_task(target="Twisted bow")]},
            participants={5: [(10, 77, None)]},
        )
        env = self._env_at(self.END - timedelta(minutes=10))
        assert engine.handle_envelope(None, r, state, env) == []
        assert len(self._kept(r)) == 1

    def test_no_redis_keeps_nothing_and_never_raises(self):
        env = self._env_at(self.END - timedelta(minutes=10))
        assert engine.capture_late(None, 10, 77, env) is None
        assert engine.handle_envelope(None, None, self._ended_state(), env) == []

    def test_prestart_replays_skip_the_ended_view(self):
        r = _LateRedis()
        env = dict(self._env_at(self.END - timedelta(minutes=10)), only_event_id=99)
        engine.handle_envelope(None, r, self._ended_state(), env)
        assert self._kept(r) == []


# ── WOM reconciler envelopes (kind=wom_kc, source=wom) ───────────────────────

class TestWomKcMatch:
    def test_wom_kc_matches_precomputed_metric(self):
        t = _task(type="kc_target", target="Zulrah", target_value=50,
                  wom_metric="zulrah")
        m = engine.match_task(t, _env("wom_kc", {"boss_metric": "zulrah", "kc": 250}))
        assert m == {"mode": "kc_abs", "quantity": 0}

    def test_wom_kc_metric_mismatch(self):
        t = _task(type="kc_target", target="Zulrah", wom_metric="zulrah")
        assert engine.match_task(
            t, _env("wom_kc", {"boss_metric": "vorkath", "kc": 10})) is None

    def test_wom_kc_task_without_metric_stays_plugin_only(self):
        t = _task(type="kc_target", target="Some Custom Boss")  # no wom_metric
        assert engine.match_task(
            t, _env("wom_kc", {"boss_metric": "some_custom_boss"})) is None

    def test_drop_matching_unchanged_for_kc_target(self):
        t = _task(type="kc_target", target="Zulrah", wom_metric="zulrah")
        m = engine.match_task(t, _env("drop", {"npc_name": "Zulrah", "kill_count": 12}))
        assert m == {"mode": "kc", "quantity": 1}

    def test_wom_kc_never_matches_other_task_types(self):
        assert engine.match_task(
            _task(type="loot_value"), _env("wom_kc", {"boss_metric": "zulrah"})) is None
        assert engine.match_task(
            _task(target="Zulrah"), _env("wom_kc", {"boss_metric": "zulrah"})) is None


class TestWomSourcePolicy:
    def test_api_only_accepts_wom_source(self):
        env = {"used_api": False, "source": "wom"}
        assert engine.accepts_submission_source(
            _event(submission_policy="api_only"), env) is True

    def test_api_only_still_rejects_non_api(self):
        assert engine.accepts_submission_source(
            _event(submission_policy="api_only"), {"used_api": False}) is False

    def test_confirm_non_api_auto_for_wom(self):
        env = {"used_api": False, "source": "wom"}
        assert engine.completion_status(
            _event(submission_policy="confirm_non_api"), _task(), env) == "auto"

    def test_confirm_non_api_still_pends_non_api(self):
        assert engine.completion_status(
            _event(submission_policy="confirm_non_api"), _task(),
            {"used_api": False}) == "pending"

    def test_requires_confirmation_still_pends_wom(self):
        env = {"used_api": True, "source": "wom"}
        assert engine.completion_status(
            _event(requires_confirmation=True), _task(), env) == "pending"


# ── pet_collection ────────────────────────────────────────────────────────────

class TestPetCollection:
    def test_specific_pet_match(self):
        t = _task(type="pet_collection", target="Baby mole", target_value=1)
        m = engine.match_task(t, _env("pet", {"pet_name": "Baby mole"}))
        assert m == {"mode": "count", "quantity": 1, "matched_target": "Baby mole"}

    def test_specific_pet_case_insensitive(self):
        t = _task(type="pet_collection", target="baby MOLE")
        m = engine.match_task(t, _env("pet", {"pet_name": "Baby mole"}))
        assert m["mode"] == "count" and m["quantity"] == 1

    def test_specific_pet_mismatch(self):
        t = _task(type="pet_collection", target="Baby mole")
        assert engine.match_task(t, _env("pet", {"pet_name": "Beaver"})) is None

    def test_category_boss(self):
        t = _task(type="pet_collection", target=None, config={"categories": ["boss"]})
        assert engine.match_task(t, _env("pet", {"pet_name": "Baby mole"})) is not None
        assert engine.match_task(t, _env("pet", {"pet_name": "Beaver"})) is None

    def test_category_skilling(self):
        t = _task(type="pet_collection", target=None, config={"categories": ["skilling"]})
        assert engine.match_task(t, _env("pet", {"pet_name": "Beaver"})) is not None

    def test_any_pet_matches_and_excludes_misc(self):
        t = _task(type="pet_collection", target=None, config={})
        assert engine.match_task(t, _env("pet", {"pet_name": "Vorki"})) is not None
        # misc pets are opt-in — never counted by a bare "any pet" task.
        assert engine.match_task(t, _env("pet", {"pet_name": "Chompy chick"})) is None

    def test_misc_pet_counts_when_categorized(self):
        t = _task(type="pet_collection", target=None, config={"categories": ["misc"]})
        assert engine.match_task(t, _env("pet", {"pet_name": "Chompy chick"})) is not None

    def test_pet_list_membership(self):
        # Explicit allow list (customized category preset): only listed names.
        t = _task(type="pet_collection", target=None,
                  config={"pets": ["Baby mole", "Beaver"]})
        assert engine.match_task(t, _env("pet", {"pet_name": "Baby mole"})) is not None
        assert engine.match_task(t, _env("pet", {"pet_name": "Vorki"})) is None

    def test_pet_list_case_insensitive(self):
        t = _task(type="pet_collection", target=None, config={"pets": ["baby MOLE"]})
        m = engine.match_task(t, _env("pet", {"pet_name": "Baby mole"}))
        assert m == {"mode": "count", "quantity": 1, "matched_target": "Baby mole"}

    def test_pet_list_includes_misc_when_listed(self):
        # Listing a misc pet is deliberate — it counts (unlike bare any-pet).
        t = _task(type="pet_collection", target=None, config={"pets": ["Chompy chick"]})
        assert engine.match_task(t, _env("pet", {"pet_name": "Chompy chick"})) is not None

    def test_wrong_kind_no_match(self):
        t = _task(type="pet_collection", target="Baby mole")
        assert engine.match_task(t, _env("drop", {"item_name": "Baby mole"})) is None

    def test_missing_pet_name(self):
        t = _task(type="pet_collection", target=None, config={})
        assert engine.match_task(t, _env("pet", {})) is None


# ── pets mixed into item_collection lists (config.pet_items) ──────────────────

class TestItemListPets:
    """Names flagged in ``config.pet_items`` credit from a `pet` submission by
    name and NEVER from a same-named drop/clog (which would double-credit
    alongside the pet echo). Unflagged lists ignore pet submissions entirely."""

    PET_LIST = {"kind": "all_of",
                "items": ["Dragon axe", "Phoenix"],
                "pet_items": ["Phoenix"]}

    def test_pet_submission_credits_flagged_name(self):
        t = _task(config=dict(self.PET_LIST), target_value=2)
        m = engine.match_task(t, _env("pet", {"pet_name": "phoenix"}))
        assert m == {"mode": "count", "quantity": 1, "matched_target": "phoenix"}

    def test_pet_submission_ignores_unflagged_name(self):
        t = _task(config=dict(self.PET_LIST), target_value=2)
        assert engine.match_task(t, _env("pet", {"pet_name": "Dragon axe"})) is None

    def test_drop_and_clog_skip_pet_flagged_name(self):
        t = _task(config=dict(self.PET_LIST), target_value=2)
        assert engine.match_task(t, _env("drop", {"item_name": "Phoenix", "quantity": 1})) is None
        assert engine.match_task(t, _env("clog", {"item_name": "Phoenix"})) is None

    def test_plain_item_still_credits_from_drop(self):
        t = _task(config=dict(self.PET_LIST), target_value=2)
        m = engine.match_task(t, _env("drop", {"item_name": "Dragon axe", "quantity": 1}))
        assert m == {"mode": "count", "quantity": 1, "matched_target": "Dragon axe"}

    def test_pet_submission_without_flags_no_match(self):
        t = _task(config={"kind": "all_of", "items": ["Dragon axe"]}, target_value=1)
        assert engine.match_task(t, _env("pet", {"pet_name": "Dragon axe"})) is None

    def test_pet_weight_in_point_collection(self):
        t = _task(config={"kind": "point_collection",
                          "items": [{"item_name": "Zulrah's scales", "points": 1},
                                    {"item_name": "Pet snakeling", "points": 50}],
                          "pet_items": ["Pet snakeling"]},
                  target_value=100)
        m = engine.match_task(t, _env("pet", {"pet_name": "Pet snakeling"}))
        assert m == {"mode": "count", "quantity": 50, "matched_target": "Pet snakeling"}

    def test_pet_in_groups_config(self):
        t = _task(config={"kind": "groups",
                          "groups": [{"mode": "all_of", "items": ["Kq head"]},
                                     {"mode": "any_of", "need": 1, "items": ["Kalphite princess"]}],
                          "pet_items": ["Kalphite princess"]},
                  target_value=2)
        m = engine.match_task(t, _env("pet", {"pet_name": "Kalphite princess"}))
        assert m == {"mode": "count", "quantity": 1, "matched_target": "Kalphite princess"}


# ── duplicate pets (is_new_pet) ───────────────────────────────────────────────

class TestDuplicatePets:
    """The producer emits EVERY pet submission, duplicates included. Task types
    that count acquisitions screen them out; item_collection must not, because
    an any_of tile needing more units than it lists distinct items ("get 5 of
    these 4") is unsatisfiable without duplicates. Regression: a duplicate Dom
    was dropped at the producer and never credited a 5-of-4 tile."""

    GLOWY = {"kind": "any_of",
             "items": ["Mokhaiotl cloth", "Eye of ayak (uncharged)",
                       "Avernic treads", "Dom"],
             "pet_items": ["Dom"]}

    def test_item_collection_credits_duplicate_pet(self):
        t = _task(config=dict(self.GLOWY), target_value=5)
        m = engine.match_task(
            t, _env("pet", {"pet_name": "Dom", "is_new_pet": False}))
        assert m == {"mode": "count", "quantity": 1, "matched_target": "Dom"}

    def test_item_collection_credits_new_pet(self):
        t = _task(config=dict(self.GLOWY), target_value=5)
        m = engine.match_task(
            t, _env("pet", {"pet_name": "Dom", "is_new_pet": True}))
        assert m == {"mode": "count", "quantity": 1, "matched_target": "Dom"}

    def test_pet_collection_refuses_duplicate(self):
        t = _task(type="pet_collection", target=None, config={"categories": ["boss"]})
        assert engine.match_task(
            t, _env("pet", {"pet_name": "Vorki", "is_new_pet": False})) is None
        assert engine.match_task(
            t, _env("pet", {"pet_name": "Vorki", "is_new_pet": True})) is not None

    def test_pet_collection_refuses_duplicate_of_specific_target(self):
        t = _task(type="pet_collection", target="Baby mole", target_value=1)
        assert engine.match_task(
            t, _env("pet", {"pet_name": "Baby mole", "is_new_pet": False})) is None

    def test_pet_collection_refuses_duplicate_from_allow_list(self):
        t = _task(type="pet_collection", target=None,
                  config={"pets": ["Nexling", "Vorki"]})
        assert engine.match_task(
            t, _env("pet", {"pet_name": "Nexling", "is_new_pet": False})) is None

    # loot_sweep's duplicate refusal is covered in test_loot_sweep_engine.py,
    # which already builds tasks through LootSweepConfig.matcher_index().

    def test_missing_flag_reads_as_new(self):
        # Pre-upgrade envelopes carry no flag; they were new by construction.
        t = _task(type="pet_collection", target="Baby mole")
        assert engine.match_task(t, _env("pet", {"pet_name": "Baby mole"})) is not None


class TestDuplicatePetsSwitch:
    """config.duplicate_pets: the organizer's per-task call. Absent keeps each
    type's old behaviour (utils.duplicate_pets)."""

    DUPE = {"pet_name": "Vorki", "is_new_pet": False}

    def test_pet_collection_counts_duplicates_when_switched_on(self):
        for config, target in (({"duplicate_pets": True}, "Vorki"),
                               ({"categories": ["boss"], "duplicate_pets": True}, None),
                               ({"pets": ["Vorki"], "duplicate_pets": True}, None)):
            t = _task(type="pet_collection", target=target, config=config)
            assert engine.match_task(t, _env("pet", dict(self.DUPE))) == {
                "mode": "count", "quantity": 1, "matched_target": "Vorki"}

    def test_pet_collection_switch_still_needs_a_listed_pet(self):
        t = _task(type="pet_collection", target=None,
                  config={"pets": ["Nexling"], "duplicate_pets": True})
        assert engine.match_task(t, _env("pet", dict(self.DUPE))) is None

    def test_explicit_false_on_pet_collection_is_the_default(self):
        t = _task(type="pet_collection", target="Vorki",
                  config={"duplicate_pets": False})
        assert engine.match_task(t, _env("pet", dict(self.DUPE))) is None

    def test_non_boolean_value_keeps_the_default(self):
        t = _task(type="pet_collection", target="Vorki",
                  config={"duplicate_pets": "true"})
        assert engine.match_task(t, _env("pet", dict(self.DUPE))) is None

    def test_item_list_refuses_duplicates_when_switched_off(self):
        t = _task(config={**TestDuplicatePets.GLOWY, "duplicate_pets": False},
                  target_value=5)
        assert engine.match_task(
            t, _env("pet", {"pet_name": "Dom", "is_new_pet": False})) is None
        # A new pet still counts.
        assert engine.match_task(
            t, _env("pet", {"pet_name": "Dom", "is_new_pet": True})) == {
                "mode": "count", "quantity": 1, "matched_target": "Dom"}

    def test_switch_never_blocks_a_new_pet(self):
        t = _task(type="pet_collection", target="Vorki",
                  config={"duplicate_pets": False})
        assert engine.match_task(
            t, _env("pet", {"pet_name": "Vorki", "is_new_pet": True})) is not None


# ── slayer_target ─────────────────────────────────────────────────────────────

class TestSlayerTarget:
    """One unit per completed task; which masters count is the task's call."""

    @staticmethod
    def _completion(master_id=5, master_name="Duradel", task_name="Abyssal demons", **extra):
        data = {"task_name": task_name, "master_id": master_id, "master_name": master_name,
                "is_boss": False}
        data.update(extra)
        return _env("slayer", data)

    def test_default_excludes_the_reset_masters(self):
        t = _task(type="slayer_target", target_value=25, config={})
        assert engine.match_task(t, self._completion(master_id=1, master_name="Turael")) is None
        assert engine.match_task(t, self._completion(master_id=9, master_name="Spria")) is None
        assert engine.match_task(t, self._completion(master_id=5)) == {
            "mode": "count", "quantity": 1, "matched_target": "Abyssal demons (Duradel)",
        }

    def test_stored_exclude_list_is_honoured(self):
        t = _task(type="slayer_target", config={"exclude_masters": [1, 9]})
        assert engine.match_task(t, self._completion(master_id=9)) is None
        assert engine.match_task(t, self._completion(master_id=7)) is not None

    def test_explicit_empty_exclusion_counts_every_master(self):
        t = _task(type="slayer_target", config={"exclude_masters": []})
        assert engine.match_task(t, self._completion(master_id=1, master_name="Turael")) == {
            "mode": "count", "quantity": 1, "matched_target": "Abyssal demons (Turael)",
        }

    def test_unknown_master_is_credited_only_when_nothing_is_excluded(self):
        # A deny-list in force: no master on the envelope cannot prove itself.
        t = _task(type="slayer_target", config={})
        assert engine.match_task(t, self._completion(master_id=None, master_name=None)) is None
        assert engine.match_task(t, self._completion(master_id="", master_name=None)) is None
        # Nothing excluded: it counts.
        t = _task(type="slayer_target", config={"exclude_masters": []})
        assert engine.match_task(t, self._completion(master_id=None, master_name=None)) == {
            "mode": "count", "quantity": 1, "matched_target": "Abyssal demons",
        }

    def test_allow_list_mode(self):
        t = _task(type="slayer_target", config={"masters": [5, 8]})
        assert engine.match_task(t, self._completion(master_id=5)) is not None
        assert engine.match_task(t, self._completion(master_id="8")) is not None
        assert engine.match_task(t, self._completion(master_id=6, master_name="Nieve")) is None
        assert engine.match_task(t, self._completion(master_id=None)) is None

    def test_allow_list_wins_over_a_stale_exclude_list(self):
        t = _task(type="slayer_target", config={"masters": [1], "exclude_masters": [1]})
        assert engine.match_task(t, self._completion(master_id=1, master_name="Turael")) is not None

    def test_task_name_allow_list(self):
        t = _task(type="slayer_target", config={"tasks": ["Abyssal demons", "Cave kraken"]})
        assert engine.match_task(t, self._completion(task_name="  abyssal  DEMONS ")) is not None
        assert engine.match_task(t, self._completion(task_name="Zulrah")) is None

    def test_boss_only(self):
        t = _task(type="slayer_target", config={"boss_only": True})
        assert engine.match_task(t, self._completion(is_boss=False)) is None
        assert engine.match_task(t, self._completion(task_name="Zulrah", is_boss=True)) is not None
        assert engine.match_task(t, self._completion(task_name="Zulrah", is_boss="true")) is not None

    def test_wrong_kind_or_missing_name(self):
        t = _task(type="slayer_target", config={"exclude_masters": []})
        assert engine.match_task(t, _env("ca", {"task_name": "Abyssal demons", "master_id": 5})) is None
        assert engine.match_task(t, _env("slayer", {"master_id": 5})) is None

    def test_precomputed_sets_are_used_when_present(self):
        # _task_to_dict precomputes these once per state load; the matcher
        # must read them rather than re-deriving from config.
        t = _task(type="slayer_target", config={},
                  slayer_master_sets=(None, frozenset({5})), slayer_task_name_set=frozenset())
        assert engine.match_task(t, self._completion(master_id=5)) is None
        assert engine.match_task(t, self._completion(master_id=1, master_name="Turael")) is not None

    def test_enrich_precompute_builds_the_sets(self):
        d = engine._enrich_matcher_precompute({"type": "slayer_target",
                                               "config": {"masters": ["5", 7], "tasks": ["Cave Kraken"]}})
        assert d["slayer_master_sets"] == (frozenset({5, 7}), frozenset())
        assert d["slayer_task_name_set"] == frozenset({"cave kraken"})
        d = engine._enrich_matcher_precompute({"type": "slayer_target", "config": {}})
        assert d["slayer_master_sets"] == (None, frozenset({1, 9}))

    def test_is_an_auto_task_type(self):
        assert "slayer_target" in engine.AUTO_TASK_TYPES


# ── t274: recently-ended view + the shared roster loader ────────────────────

class _ModelSession:
    """Fake session that answers query(<model>) from a per-model row list.
    Filters are opaque under the db stubs, so each list is pre-filtered."""

    def __init__(self, rows_by_model):
        self.rows_by_model = rows_by_model
        self.queried = []

    def query(self, *cols):
        key = cols[0]
        self.queried.append(key)
        rows = self.rows_by_model.get(id(key), [])

        class Q:
            def filter(self, *a, **k):
                return self

            def all(self):
                return list(rows)
        return Q()


def _ns(**kw):
    from types import SimpleNamespace
    return SimpleNamespace(**kw)


def _past_event(eid, ended_at):
    return _ns(id=eid, name=f"E{eid}", group_id=1, requires_confirmation=False,
               submission_policy="all", message_config=None, has_bingo=False,
               kind="standard", board_size=5, bonus_line_points=0,
               bonus_blackout_points=0, starts_at=ended_at - timedelta(days=1),
               activated_at=None, ends_at=ended_at, ended_at=ended_at,
               schedule_config=None, status="past")


def _task_row(tid, eid, type_="item_collection"):
    return _ns(id=tid, event_id=eid, type=type_, label="t", target="Twisted bow",
               target_value=None, points=1, requires_confirmation=False,
               config=None, difficulty=None)


class _Col:
    """Column stand-in: comparisons build an (ignored) filter expression."""

    def __eq__(self, other):
        return True

    __ge__ = __le__ = __gt__ = __lt__ = __eq__
    __hash__ = object.__hash__

    def isnot(self, other):
        return True

    def in_(self, other):
        return True


class _EventModel:
    status = _Col()
    ended_at = _Col()


@pytest.fixture()
def _event_model(monkeypatch):
    models = sys.modules["db.models"]
    monkeypatch.setattr(models, "Event", _EventModel, raising=False)
    return models


class TestEndedRecentView:
    @pytest.fixture(autouse=True)
    def _models(self, _event_model):
        pass

    def test_loads_events_with_auto_tasks_and_their_rosters(self):
        models = sys.modules["db.models"]
        now = datetime(2026, 10, 5, 12, 0)
        ended = now - timedelta(days=1)
        session = _ModelSession({
            id(models.Event): [_past_event(10, ended), _past_event(11, ended)],
            # Event 11 has only a manual task: nothing could ever match late.
            id(models.EventTask): [_task_row(1, 10), _task_row(2, 11, type_="manual")],
            id(models.EventTeam): [_ns(id=77, event_id=10, auto_clan=False, group_id=None)],
            id(models.EventTeamMember): [_ns(team_id=77, player_id=5, joined_at=None)],
        })
        state = engine.MatcherState()
        engine._load_ended_recent(session, state, now, use_cache=False)
        assert list(state.ended_events) == [10]
        assert state.ended_events[10]["window_end"] == ended
        assert [t["id"] for t in state.ended_tasks_by_event[10]] == [1]
        assert state.ended_participants == {5: [(10, 77, None)]}

    def test_nothing_ended_skips_the_roster_queries(self):
        models = sys.modules["db.models"]
        session = _ModelSession({})
        state = engine.MatcherState()
        engine._load_ended_recent(session, state, datetime(2026, 10, 5), use_cache=False)
        assert state.ended_events == {} and state.ended_participants == {}
        assert models.EventTeam not in session.queried

    def test_load_participants_explicit_rows(self):
        models = sys.modules["db.models"]
        joined = datetime(2026, 10, 1)
        session = _ModelSession({id(models.EventTeamMember): [
            _ns(team_id=7, player_id=5, joined_at=joined),
            _ns(team_id=8, player_id=6, joined_at=None)]})
        teams = [_ns(id=7, event_id=1, auto_clan=False, group_id=None),
                 _ns(id=8, event_id=2, auto_clan=False, group_id=None)]
        assert engine._load_participants(session, teams) == {
            5: [(1, 7, joined)], 6: [(2, 8, None)]}
        assert engine._load_participants(_ModelSession({}), []) == {}


class TestLoadMatcherStateRuns:
    """Regression (t274 deploy, 2026-10-05): extracting the roster loader left
    load_matcher_state referencing a name that moved into the helper, and only
    tests/integration ever ran it, so every state refresh in production raised
    NameError. Drive the whole function through a fake session."""

    def test_active_event_with_a_team_loads(self, _event_model, monkeypatch):
        models = sys.modules["db.models"]
        monkeypatch.setattr(engine, "_load_prestart", lambda *a, **k: None)
        monkeypatch.setattr(engine, "_load_ended_recent", lambda *a, **k: None)
        monkeypatch.setattr(engine, "load_effort_npcs", lambda *a, **k: {})
        monkeypatch.setattr(engine, "_refresh_done_tasks", lambda *a, **k: {})
        monkeypatch.setattr(engine, "_EFFORT_ENABLED", True)
        active = _past_event(10, datetime(2026, 10, 6))
        active.status = "active"
        session = _ModelSession({
            id(_EventModel): [active],
            id(models.EventTask): [_task_row(1, 10)],
            id(models.EventTeam): [_ns(id=77, event_id=10, name="Reds",
                                       auto_clan=False, group_id=None)],
            id(models.EventTeamMember): [_ns(team_id=77, player_id=5, joined_at=None)],
        })
        state = engine.load_matcher_state(session, now=datetime(2026, 10, 5))
        assert list(state.events) == [10]
        assert state.participants == {5: [(10, 77, None)]}
        assert state.team_names == {77: "Reds"}


# ── count each drop once (config.per_drop_items) ─────────────────────────────

class TestPerDropItems:
    def test_single_target_stack_is_one(self):
        t = _task(target="Hueycoatl hide", target_value=10,
                  config={"per_drop_items": ["Hueycoatl hide"]})
        m = engine.match_task(t, _env("drop", {"item_name": "Hueycoatl hide", "quantity": 3}))
        assert m["quantity"] == 1

    def test_list_item_flagged_others_not(self):
        t = _task(config={"kind": "any_of", "items": ["Echo crystal", "Sunfire splinters"],
                          "per_drop_items": ["Echo crystal"]})
        echo = engine.match_task(t, _env("drop", {"item_name": "Echo crystal", "quantity": 4}))
        splinters = engine.match_task(
            t, _env("drop", {"item_name": "Sunfire splinters", "quantity": 4}))
        assert echo["quantity"] == 1 and splinters["quantity"] == 4

    def test_point_collection_pays_points_once(self):
        t = _task(config={"kind": "point_collection",
                          "items": [{"item_name": "Hueycoatl hide", "points": 5}],
                          "per_drop_items": ["hueycoatl hide"]})
        m = engine.match_task(t, _env("drop", {"item_name": "Hueycoatl hide", "quantity": 3}))
        assert m["quantity"] == 5

    def test_precomputed_set_is_used(self):
        t = _task(target="Hueycoatl hide", config={"per_drop_items": ["Hueycoatl hide"]},
                  per_drop_set=frozenset())
        m = engine.match_task(t, _env("drop", {"item_name": "Hueycoatl hide", "quantity": 3}))
        assert m["quantity"] == 3  # the state-load snapshot wins

    def test_unflagged_task_unchanged(self):
        t = _task(target="Hueycoatl hide")
        m = engine.match_task(t, _env("drop", {"item_name": "Hueycoatl hide", "quantity": 3}))
        assert m["quantity"] == 3


# ── any_of_distinct requirement groups (suggestion #216) ─────────────────────

# Koeppy's case: a full Barrows set OR any N DIFFERENT Barrows items, where a
# second Torag's helm must not count twice toward the uniques.
BARROWS_DISTINCT = {
    "kind": "any_path",
    "paths": [
        {"label": "Full set",
         "groups": [{"mode": "all_of",
                     "items": ["Torag's helm", "Torag's platebody",
                               "Torag's platelegs", "Torag's hammers"]}]},
        {"label": "Any 3 different",
         "groups": [{"mode": "any_of_distinct", "need": 3,
                     "items": ["Torag's helm", "Dharok's helm", "Ahrim's hood",
                               "Karil's coif", "Guthan's helm"]}]},
    ],
}


class TestDistinctRequirementGroups:
    def test_duplicates_count_once_in_a_distinct_path(self):
        # Three Torag's helms: full set 1/4 (25%), any-3-different 1/3 (33%).
        rows = [_Row("Torag's helm", quantity=3)]
        assert engine._anypath_progress_from_rows(
            rows, BARROWS_DISTINCT, ANY_PATH_THRESHOLD) == 33

    def test_separate_duplicate_rows_count_once(self):
        rows = [_Row("Torag's helm"), _Row("Torag's helm"), _Row("Dharok's helm")]
        assert engine._anypath_progress_from_rows(
            rows, BARROWS_DISTINCT, ANY_PATH_THRESHOLD) == 66

    def test_distinct_path_completes_on_n_different_items(self):
        rows = [_Row("Torag's helm"), _Row("Dharok's helm"), _Row("Karil's coif")]
        assert engine._anypath_progress_from_rows(
            rows, BARROWS_DISTINCT, ANY_PATH_THRESHOLD) == 100

    def test_full_set_path_still_completes(self):
        rows = [_Row("Torag's helm"), _Row("Torag's platebody"),
                _Row("Torag's platelegs"), _Row("Torag's hammers")]
        assert engine._anypath_progress_from_rows(
            rows, BARROWS_DISTINCT, ANY_PATH_THRESHOLD) == 100

    def test_groups_kind_folds_distinct_group(self):
        config = {"kind": "groups", "groups": [
            {"mode": "all_of", "items": ["Godsword shard 1"]},
            {"mode": "any_of_distinct", "need": 2,
             "items": ["Armadyl hilt", "Bandos hilt", "Zamorak hilt"]},
        ]}
        rows = [_Row("Godsword shard 1"), _Row("Bandos hilt", quantity=2)]
        assert engine._grouped_progress_from_rows(rows, config, 3) == 2
        rows.append(_Row("Zamorak hilt"))
        assert engine._grouped_progress_from_rows(rows, config, 3) == 3

    def test_parse_caps_need_at_item_count(self):
        groups = engine._parse_requirement_groups({"groups": [
            {"mode": "any_of_distinct", "need": 9, "items": ["A", "B"]}]})
        assert groups == [("any_of_distinct", {"a", "b"}, 2)]

    def test_plain_any_of_still_folds_duplicates(self):
        config = {"kind": "groups", "groups": [
            {"mode": "any_of", "need": 3, "items": ["Torag's helm", "Dharok's helm"]}]}
        assert engine._grouped_progress_from_rows(
            [_Row("Torag's helm", quantity=3)], config, 3) == 3


def test_loot_rush_notes_roster_drops_from_selected_sources(monkeypatch):
    from types import SimpleNamespace

    noted = []
    monkeypatch.setitem(sys.modules, "services.loot_rush_runtime", SimpleNamespace(
        note_drop=lambda session, event_id, drop_id, when: noted.append((event_id, drop_id))))
    events = {
        10: _event(id=10, kind="loot_rush", loot_rush_npcs=None),  # every source
        11: _event(id=11, kind="loot_rush", loot_rush_npcs=frozenset({7})),
        12: _event(id=12, kind="loot_rush"),  # no saved rules: notes nothing
    }
    state = engine.MatcherState(
        events=events, tasks_by_event={k: [] for k in events},
        participants={5: [(10, 77, None), (11, 78, None), (12, 79, None)]},
    )
    for data in [{"source_id": 42, "npc_id": 7}, {"source_id": 43, "npc_id": 8}]:
        assert engine.handle_envelope(None, _FakeRedis(), state, _env("drop", data)) == []
    assert engine.handle_envelope(None, _FakeRedis(), state, _env("pb", {"npc_id": 7})) == []
    assert noted == [(10, 42), (11, 42), (10, 43)]


class TestKcTaskMetrics:
    """_task_wom_metrics: a kill-count tile reads activity counters too
    (Guardians of the Rift); a competition race stays on boss metrics."""

    def _fake_wom(self, monkeypatch):
        import types

        fake = types.ModuleType("utils.wiseoldman")
        fake.wom_boss_metric = lambda n: {"TzTok-Jad": "tztok_jad"}.get(n)
        fake.wom_kc_metric = lambda n: {"TzTok-Jad": "tztok_jad",
                                        "Guardians of the Rift": "guardians_of_the_rift"}.get(n)
        monkeypatch.setitem(sys.modules, "utils.wiseoldman", fake)

    def test_kc_target_includes_activity_counters(self, monkeypatch):
        self._fake_wom(monkeypatch)
        assert engine._task_wom_metrics("kc_target", ["Guardians of the Rift", "TzTok-Jad"]) == {
            "guardians_of_the_rift": "Guardians of the Rift", "tztok_jad": "TzTok-Jad"}

    def test_competition_stays_on_bosses(self, monkeypatch):
        self._fake_wom(monkeypatch)
        assert engine._task_wom_metrics("competition", ["Guardians of the Rift", "TzTok-Jad"]) == {
            "tztok_jad": "TzTok-Jad"}

    def test_a_gotr_tile_accepts_its_hiscores_counter(self):
        task = {"id": 6223, "type": "kc_target", "target": "Guardians of the Rift",
                "wom_metrics": {"guardians_of_the_rift": "guardians of the rift"}}
        out = engine.match_task(task, _env("wom_kc", {"boss_metric": "guardians_of_the_rift", "kc": 20}))
        assert out == {"mode": "kc_abs", "quantity": 0}
