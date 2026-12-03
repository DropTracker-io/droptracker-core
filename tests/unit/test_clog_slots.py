"""utils/clog_slots.py: the slot count after a new unlock (bug #264)."""
import importlib.util
import os

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_spec = importlib.util.spec_from_file_location(
    "_clog_slots_ut", os.path.join(_ROOT, "utils", "clog_slots.py"))
cs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cs)

NOW = 1_800_000_000.0


def _anchor(n, item="Old item", ts=NOW - 3600, truth=False):
    return {"n": n, "item": item, "ts": ts, "truth": truth}


class TestPluginReading:
    def test_parses_the_slots_field(self):
        assert cs.plugin_reading({"slots": "813/1612"}) == (813, 1612)

    def test_unreadable_values_are_none(self):
        for raw in (None, "unknown", "0/1612", "5/0", "a/b", 813):
            assert cs.plugin_reading({"slots": raw}) is None


class TestEstimate:
    def test_no_history_keeps_the_old_guess(self):
        assert cs.estimate(1173, 1738, None, "Mask of Ranul", NOW) == 1174

    def test_an_already_current_varp_is_not_counted_twice(self):
        # Diva, bug #264: the game said 1174, the varp already read 1174.
        assert cs.estimate(1174, 1738, _anchor(1173), "Mask of Ranul", NOW) == 1174

    def test_a_stale_varp_follows_the_chain(self):
        # Three unlocks in 16 seconds all read 524.
        a = None
        out = []
        for item in ("A", "B", "C"):
            n = cs.estimate(524, 1738, a, item, NOW)
            out.append(n)
            a = _anchor(n, item, NOW)
        assert out == [525, 526, 527]

    def test_missed_unlocks_are_caught_up_by_the_varp(self):
        # Plugin was off for a few unlocks: the varp is ahead of the chain.
        assert cs.estimate(530, 1738, _anchor(520), "X", NOW) == 530

    def test_a_fresh_broadcast_of_the_same_unlock_wins(self):
        truth = _anchor(1174, "Mask of Ranul", NOW - 5, truth=True)
        assert cs.estimate(1174, 1738, truth, "mask of ranul", NOW) == 1174
        assert cs.estimate(1170, 1738, truth, "Mask of Ranul", NOW) == 1174

    def test_a_broadcast_of_an_earlier_unlock_anchors_the_chain(self):
        truth = _anchor(1174, "Mask of Ranul", NOW - 60, truth=True)
        assert cs.estimate(1170, 1738, truth, "Something else", NOW) == 1175

    def test_an_old_same_item_broadcast_is_only_an_anchor(self):
        truth = _anchor(1174, "Mask of Ranul", NOW - cs.TRUTH_FRESH_SECONDS - 1, truth=True)
        assert cs.estimate(1174, 1738, truth, "Mask of Ranul", NOW) == 1175

    def test_never_past_the_total(self):
        assert cs.estimate(1738, 1738, _anchor(1738), "X", NOW) == 1738

    def test_a_corrupt_anchor_falls_back(self):
        assert cs.estimate(100, 1738, {"n": "junk"}, "X", NOW) == 101


class TestShouldTakeTruth:
    def test_takes_truth_with_no_anchor(self):
        assert cs.should_take_truth(None, "X", NOW)

    def test_corrects_the_same_unlock_posted_first(self):
        # The plugin's copy posted 1175 a few seconds before the broadcast.
        assert cs.should_take_truth(_anchor(1175, "Mask of Ranul", NOW + 3), "Mask of Ranul", NOW)

    def test_does_not_rewind_past_a_later_unlock(self):
        assert not cs.should_take_truth(_anchor(1176, "Next item", NOW + 30), "Mask of Ranul", NOW)


class TestRedisFailOpen:
    def test_helpers_never_raise_without_redis(self, monkeypatch):
        def boom():
            raise RuntimeError("no redis")
        monkeypatch.setattr(cs, "_redis", boom)
        assert cs.load_anchor("main", 1) is None
        cs.save_anchor("main", 1, 5, "X")
        cs.record_truth("main", 1, 5, "X", NOW)
