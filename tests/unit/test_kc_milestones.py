"""KC milestone crossing/seeding decisions (data/submissions/kc_milestones.py).

The pure half of the feature — what fires and what seeds silently. The trap
this guards against is the one the total-level milestones already hit: a
membership test ("is this KC a milestone?") re-announces on every submission
carrying the same KC, where a crossing test against the stored watermark
announces exactly once.
"""
import pytest

from data.submissions.kc_milestones import (
    KC_SEED_GAP_BOUND,
    highest_crossed_milestone,
    parse_kill_count,
    plugin_fields,
    should_seed_silently,
)


class TestParseKillCount:
    def test_positive_int(self):
        assert parse_kill_count(100) == 100
        assert parse_kill_count("250") == 250

    def test_zero_means_unknown(self):
        # The plugin sends 0 for "unknown", never a real KC of 0.
        assert parse_kill_count(0) is None
        assert parse_kill_count("0") is None

    def test_negative_and_garbage(self):
        assert parse_kill_count(-5) is None
        assert parse_kill_count(None) is None
        assert parse_kill_count("soon") is None
        assert parse_kill_count("") is None


class TestHighestCrossedMilestone:
    def test_simple_crossing(self):
        assert highest_crossed_milestone(99, 100, 100) == 100

    def test_crossing_is_prev_exclusive_new_inclusive(self):
        # prev < m <= new — landing exactly on the milestone fires it once,
        # and the next submission at the same KC does not.
        assert highest_crossed_milestone(100, 100, 100) is None
        assert highest_crossed_milestone(100, 101, 100) is None
        assert highest_crossed_milestone(100, 200, 100) == 200

    def test_multi_cross_announces_only_the_highest(self):
        # 99 -> 400 crosses 100, 200, 300, 400: one message about 400.
        assert highest_crossed_milestone(99, 400, 100) == 400

    def test_zero_interval_disables(self):
        assert highest_crossed_milestone(99, 100, 0) is None

    def test_no_op_on_regression_or_duplicate(self):
        assert highest_crossed_milestone(100, 100, 100) is None
        assert highest_crossed_milestone(200, 100, 100) is None

    def test_interval_from_config_string(self):
        # Group config values arrive as strings.
        assert highest_crossed_milestone(999, 1000, "1000") == 1000

    def test_garbage_interval_disables(self):
        assert highest_crossed_milestone(99, 100, "lots") is None
        assert highest_crossed_milestone(99, 100, None) is None


class TestShouldSeedSilently:
    def test_first_kill_is_not_a_seed(self):
        # (no row, kc=1) is the one announceable cold start.
        assert should_seed_silently(None, 1) is False

    def test_fresh_install_with_history_seeds(self):
        # A first-ever report of 500 KC is stale news, not 5 milestones.
        assert should_seed_silently(None, 500) is True
        assert should_seed_silently(None, 2) is True

    def test_normal_progress_does_not_seed(self):
        assert should_seed_silently(99, 100) is False
        assert should_seed_silently(100, 100 + KC_SEED_GAP_BOUND) is False

    def test_oversized_gap_reseeds(self):
        # Two consecutive reports hundreds of kills apart mean a divergent
        # counter (the Fortis Colosseum trap), a relink, or an outage — all
        # likelier than a legitimate grind between two plugin reports.
        assert should_seed_silently(100, 101 + KC_SEED_GAP_BOUND) is True


class TestRecordKillCountAfterACorrection:
    """A stored count can be corrected downward (web168a); a milestone it had
    already passed must not be announced a second time on the way back up."""

    def _record(self, monkeypatch, row, new_kc):
        import asyncio
        from types import SimpleNamespace  # noqa: F401
        from data.submissions import kc_milestones as kc

        async def locked(session, player_id, npc_id):
            return row

        monkeypatch.setattr(kc, "_lock_watermark_row", locked)
        return asyncio.run(kc.record_kill_count(object(), 7, 99, new_kc))

    def _row(self, kill_count, announced_kc=None):
        from types import SimpleNamespace
        return SimpleNamespace(kill_count=kill_count, announced_kc=announced_kc)

    def test_a_normal_advance_is_unchanged(self, monkeypatch):
        row = self._row(498)
        result = self._record(monkeypatch, row, 500)
        assert (result.previous, result.current, result.advanced) == (498, 500, True)
        assert row.kill_count == 500

    def test_climbing_back_past_an_announced_milestone_is_silent(self, monkeypatch):
        # Announced at 501 when the plugin ran high; corrected to the real 498.
        row = self._row(498, announced_kc=501)
        result = self._record(monkeypatch, row, 500)
        assert result.advanced is False and row.kill_count == 500

    def test_going_beyond_the_highest_ever_seen_announces_from_there(self, monkeypatch):
        row = self._row(498, announced_kc=501)
        result = self._record(monkeypatch, row, 600)
        assert (result.previous, result.current, result.advanced) == (501, 600, True)
        assert row.kill_count == 600

    def test_a_lower_report_changes_nothing(self, monkeypatch):
        row = self._row(498, announced_kc=501)
        result = self._record(monkeypatch, row, 490)
        assert result.advanced is False and row.kill_count == 498


class TestPluginFields:
    """What /load_config tells the plugin to screenshot (ticket #622)."""

    def test_defaults_match_the_announcement(self):
        assert plugin_fields([("notify_kc_milestones", "1")]) == {
            "kc_milestone_first": True, "kc_milestone_interval": 100}

    def test_off_unless_the_master_toggle_is_on(self):
        off = {"kc_milestone_first": False, "kc_milestone_interval": 0}
        assert plugin_fields([]) == off
        assert plugin_fields([("notify_first_kc", "1"), ("kc_milestone_interval", "50")]) == off

    def test_stored_values_first_row_wins(self):
        assert plugin_fields([
            ("notify_kc_milestones", "true"), ("notify_first_kc", "0"),
            ("kc_milestone_interval", "1"), ("kc_milestone_interval", "500"),
        ]) == {"kc_milestone_first": False, "kc_milestone_interval": 1}

    def test_unusable_interval_is_off(self):
        rows = [("notify_kc_milestones", "1"), ("kc_milestone_interval", "")]
        assert plugin_fields(rows)["kc_milestone_interval"] == 0
