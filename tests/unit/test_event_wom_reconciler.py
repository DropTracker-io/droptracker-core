"""Unit tests for services/event_wom_reconciler.py envelope building (from
recorded bulk-gained fixtures) and utils/wiseoldman.py metric mapping.

Both modules are loaded by file path so the conftest sys.modules stubs don't
interfere; the reconciler's lazy ``from services.event_engine import
QUEUE_KEY`` is satisfied with a stub queue name (nothing in the unit suite
imports the real module under that dotted name).
"""

import importlib.util
import json
import os
import sys
from datetime import datetime, timedelta
from unittest.mock import MagicMock

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")

sys.modules.setdefault("services.event_engine",
                       MagicMock(QUEUE_KEY="events:submissions"))


def _load(name, relpath):
    spec = importlib.util.spec_from_file_location(name, os.path.join(_ROOT, relpath))
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


recon = _load("_event_wom_reconciler_test", "services/event_wom_reconciler.py")
womutils = _load("_wiseoldman_under_test", "utils/wiseoldman.py")


with open(os.path.join(_FIXTURES, "wom_bulk_gained.json")) as fh:
    BULK_GAINED = json.load(fh)

# Row 0: WOM player 2188996 "btw fe male" — zulrah start=250 end=250,
# updatedAt/endDate 2026-07-14T13:35:36Z. Row 1: WOM player 399504 —
# zulrah unranked (-1).
ROW_RANKED, ROW_UNRANKED = BULK_GAINED[0], BULK_GAINED[1]


class _FakeRedis:
    def __init__(self):
        self.kv = {}
        self.hashes = {}
        self.pushed = []

    def get(self, key):
        return self.kv.get(key)

    def set(self, key, value, ex=None):
        self.kv[key] = str(value)

    def lpush(self, key, value):
        self.pushed.append(json.loads(value))

    def hgetall(self, key):
        return dict(self.hashes.get(key, {}))

    def hset(self, key, field=None, value=None, mapping=None):
        h = self.hashes.setdefault(key, {})
        if mapping:
            h.update({str(k): str(v) for k, v in mapping.items()})
        if field is not None:
            h[str(field)] = str(value)

    def expire(self, key, ttl):
        pass


def _target(**kw):
    base = dict(
        event_id=42,
        event_name="test event",
        window_start=datetime(2026, 7, 1),
        window_end=datetime(2026, 7, 20),
        wom_groups=[(5, 10713, None)],
        skills={"attack": "attack", "runecraft": "runecrafting"},
        boss_metrics={"zulrah"},
        participants_by_wom={
            2188996: (901, "btw fe male", datetime(2026, 6, 30), False),
        },
        participants_by_name={},
    )
    base.update(kw)
    return recon.ReconcileTarget(**base)


def _emit(target, row, *, clamp=None, force=False):
    r = _FakeRedis()
    stats = recon._new_stats()
    pushed = recon._emit_for_row(r, target, row, clamp_epoch=clamp,
                                 force=force, stats=stats)
    return r, stats, pushed


class TestEmitForRow:
    def test_emits_xp_and_kc_envelopes(self):
        r, stats, pushed = _emit(_target(), ROW_RANKED)
        assert pushed == 3  # attack + runecraft + zulrah
        kinds = sorted(e["kind"] for e in r.pushed)
        assert kinds == ["experience", "experience", "wom_kc"]
        by_skill = {e["data"].get("skill"): e for e in r.pushed
                    if e["kind"] == "experience"}
        metrics = {m["metric"]: m for m in ROW_RANKED["data"]}
        atk = by_skill["attack"]
        assert atk["player_id"] == 901
        assert atk["source"] == "wom" and atk["used_api"] is True
        assert atk["data"]["xp"] == metrics["attack"]["end"]
        assert atk["data"]["xp_start"] == metrics["attack"]["start"]
        assert atk["data"]["target_event_id"] == 42
        assert atk["data"]["level"] == 99  # 13.2M attack xp
        # DT skill key rides in the envelope; WOM slug only used for lookup.
        rc = by_skill["runecraft"]
        assert rc["data"]["xp"] == metrics["runecrafting"]["end"]
        kc = next(e for e in r.pushed if e["kind"] == "wom_kc")
        assert kc["data"]["boss_metric"] == "zulrah"
        assert kc["data"]["kc"] == 250 and kc["data"]["kc_start"] == 250
        # ts = the player's last snapshot inside the window (row endDate).
        assert atk["ts"] == recon._parse_wom_ts(ROW_RANKED["endDate"])
        assert atk["guid"] == f"wom:42:901:attack:{atk['ts']}"
        assert kc["guid"] == f"wom:42:901:kc:zulrah:{kc['ts']}"

    def test_unranked_metric_skipped(self):
        target = _target(participants_by_wom={
            399504: (902, "1b exp 1", datetime(2026, 6, 30), False)})
        r, _stats, _ = _emit(target, ROW_UNRANKED)
        assert not any(e["kind"] == "wom_kc" for e in r.pushed)  # zulrah = -1
        assert any(e["kind"] == "experience" for e in r.pushed)

    def test_unmatched_player_counted_and_skipped(self):
        target = _target(participants_by_wom={})
        r, stats, pushed = _emit(target, ROW_RANKED)
        assert pushed == 0 and r.pushed == []
        assert stats["players_unmatched"] == 1

    def test_name_fallback_matches_display_name(self):
        target = _target(
            participants_by_wom={},
            participants_by_name={
                "btw fe male": (901, "btw fe male", datetime(2026, 6, 30), False)})
        _r, stats, pushed = _emit(target, ROW_RANKED)
        assert pushed == 3 and stats["players_emitted"] == 1

    def test_womseen_gate_skips_unchanged_players(self):
        target = _target()
        r = _FakeRedis()
        stats = recon._new_stats()
        assert recon._emit_for_row(r, target, ROW_RANKED, clamp_epoch=None,
                                   force=False, stats=stats) == 3
        # Same snapshot again -> gated.
        stats2 = recon._new_stats()
        assert recon._emit_for_row(r, target, ROW_RANKED, clamp_epoch=None,
                                   force=False, stats=stats2) == 0
        assert stats2["players_stale"] == 1

    def test_force_bypasses_womseen_gate(self):
        target = _target()
        r = _FakeRedis()
        stats = recon._new_stats()
        recon._emit_for_row(r, target, ROW_RANKED, clamp_epoch=None,
                            force=False, stats=stats)
        assert recon._emit_for_row(r, target, ROW_RANKED, clamp_epoch=None,
                                   force=True, stats=stats) == 3

    def test_final_pass_clamps_ts_to_window_end(self):
        clamp = recon._parse_wom_ts("2026-07-10T00:00:00.000Z")
        r, _stats, _ = _emit(_target(), ROW_RANKED, clamp=clamp)
        assert all(e["ts"] == clamp for e in r.pushed)
        assert r.pushed[0]["guid"].endswith(str(clamp))


class TestHelpers:
    def test_level_for_xp_known_values(self):
        assert recon._level_for_xp(0) == 1
        assert recon._level_for_xp(83) == 2
        assert recon._level_for_xp(13_034_430) == 98
        assert recon._level_for_xp(13_034_431) == 99
        assert recon._level_for_xp(200_000_000) == 99

    def test_parse_wom_ts(self):
        assert recon._parse_wom_ts(None) is None
        assert recon._parse_wom_ts("garbage") is None
        epoch = recon._parse_wom_ts("2026-07-14T13:35:36.693Z")
        assert isinstance(epoch, int) and epoch > 1_780_000_000


class TestMetricMapping:
    def test_skill_mapping(self):
        assert womutils.wom_skill_metric("runecraft") == "runecrafting"
        assert womutils.wom_skill_metric("Attack") == "attack"
        assert womutils.wom_skill_metric("sailing") == "sailing"
        assert womutils.wom_skill_metric("not a skill") is None

    def test_boss_mapping_normalization_and_overrides(self):
        cases = {
            "Zulrah": "zulrah",
            "Theatre of Blood: Hard Mode": "theatre_of_blood_hard_mode",
            "Chambers of Xeric: Challenge Mode": "chambers_of_xeric_challenge_mode",
            "Tombs of Amascut: Expert Mode": "tombs_of_amascut_expert",
            "K'ril Tsutsaroth": "kril_tsutsaroth",
            "Kree'arra": "kreearra",
            "TzTok-Jad": "tztok_jad",
            "Barrows": "barrows_chests",
            "The Nightmare": "nightmare",
            "Phosani's Nightmare": "phosanis_nightmare",
            "Corrupted Hunllef": "the_corrupted_gauntlet",
            "The Whisperer": "the_whisperer",
            "Vet'ion": "vetion",
            "Yama": "yama",
            "Fractured Archive": "the_fractured_archive",
            "The Fractured Archive": "the_fractured_archive",
            "Lunar Chest": "lunar_chests",
            "Supply crate (Wintertodt)": "wintertodt",
            "Reward cart (Wintertodt)": "wintertodt",
            "Made Up Boss": None,
        }
        for name, slug in cases.items():
            assert womutils.wom_boss_metric(name) == slug, name

    def test_leading_article_needs_no_override(self, monkeypatch):
        # A new boss whose WOM slug adds or drops "the_" resolves on its own.
        monkeypatch.setattr(womutils, "_BOSS_METRIC_OVERRIDES", {})
        assert womutils.wom_boss_metric("Fractured Archive") == "the_fractured_archive"
        assert womutils.wom_boss_metric("Hueycoatl") == "the_hueycoatl"
        assert womutils.wom_boss_metric("The Nightmare") == "nightmare"
        assert womutils.wom_boss_metric("The Made Up Boss") is None

    def test_metric_families_do_not_cross(self):
        # A kc_target named like a skill must not resolve onto the skill
        # metric (bulk-gained rows carry both families in one list).
        assert womutils.wom_boss_metric("attack") is None
        assert womutils.wom_skill_metric("zulrah") is None


def _cands(target, rows, now, *, activity=None, active_interval=3600,
           flat=None, redis=None):
    latest = recon._latest_row_by_participant(target, rows)
    if activity is None:
        activity = recon._observe_activity(redis or _FakeRedis(), target, latest)
    return recon._select_update_candidates(
        target, latest, activity, now,
        active_interval=active_interval, flat_min_stale=flat)


class TestUpdateRotation:
    def test_interval_scales_with_active_roster(self):
        assert recon._active_interval(1) == recon.WOM_EVENT_UPDATE_MIN_INTERVAL
        assert recon._active_interval(4) == recon.WOM_EVENT_UPDATE_MIN_INTERVAL
        assert recon._active_interval(100) == 100 * recon.WOM_EVENT_UPDATE_SECONDS_PER_PLAYER
        assert recon._active_interval(1000) == recon.WOM_EVENT_UPDATE_MAX_INTERVAL

    def test_idle_interval_backoff(self):
        base = recon.WOM_EVENT_IDLE_BASE_INTERVAL
        assert recon._idle_interval(0, 1800) == 1800  # active cadence
        assert recon._idle_interval(1, 1800) == base
        assert recon._idle_interval(3, 1800) == base * 4
        assert recon._idle_interval(50, 1800) == recon.WOM_EVENT_IDLE_MAX_INTERVAL
        # Never faster than the active cadence.
        assert recon._idle_interval(1, 7200) == 7200

    def test_candidates_missing_from_rows_sort_stalest(self):
        # Player 902 has no snapshot inside the window (absent from rows) —
        # maximally stale, sorts ahead of 901 who was seen recently.
        target = _target(participants_by_wom={
            2188996: (901, "btw fe male", datetime(2026, 6, 30), False),
            555555: (902, "never updated", datetime(2026, 6, 30), False),
        })
        now = recon._parse_wom_ts(ROW_RANKED["player"]["updatedAt"]) + 10_000_000
        cands = _cands(target, [ROW_RANKED], now)
        assert [c[2] for c in cands] == [902, 901]
        assert cands[0][3] == "never updated"  # falls back to DT player name
        assert cands[1][3] == ROW_RANKED["player"]["username"]

    def test_fresh_players_not_candidates(self):
        target = _target()
        now = recon._parse_wom_ts(ROW_RANKED["player"]["updatedAt"]) + 60
        assert _cands(target, [ROW_RANKED], now) == []

    def test_stubs_sort_first(self):
        target = _target(participants_by_wom={
            2188996: (901, "btw fe male", datetime(2026, 6, 30), False),
            555555: (902, "wom stub", datetime(2026, 6, 30), True),
        })
        now = recon._parse_wom_ts(ROW_RANKED["player"]["updatedAt"]) + 10_000_000
        cands = _cands(target, [ROW_RANKED], now)
        assert [c[2] for c in cands] == [902, 901]
        assert cands[0][0] == 0  # stub priority tier


class TestActivityTiering:
    UPDATED = "player", "updatedAt"

    def _row_at(self, epoch_offset, *, zulrah_end=250):
        row = json.loads(json.dumps(ROW_RANKED))
        base = recon._parse_wom_ts(ROW_RANKED["player"]["updatedAt"])
        row["player"]["updatedAt"] = datetime.utcfromtimestamp(
            base + epoch_offset).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        for m in row["data"]:
            if m["metric"] == "zulrah":
                m["end"] = zulrah_end
        return row

    def test_progress_resets_streak_no_progress_increments(self):
        target = _target()
        r = _FakeRedis()
        # First observation: no prior entry -> streak 0 (active).
        act = recon._observe_activity(
            r, target, recon._latest_row_by_participant(target, [self._row_at(0)]))
        assert act[901][1] == 0
        # New snapshot, no relevant movement -> idle streak 1, then 2.
        act = recon._observe_activity(
            r, target, recon._latest_row_by_participant(target, [self._row_at(100)]))
        assert act[901][1] == 1
        act = recon._observe_activity(
            r, target, recon._latest_row_by_participant(target, [self._row_at(200)]))
        assert act[901][1] == 2
        # New snapshot with a zulrah kill -> active again.
        act = recon._observe_activity(
            r, target,
            recon._latest_row_by_participant(target, [self._row_at(300, zulrah_end=251)]))
        assert act[901][1] == 0

    def test_same_snapshot_does_not_touch_streak(self):
        target = _target()
        r = _FakeRedis()
        latest = recon._latest_row_by_participant(target, [self._row_at(0)])
        recon._observe_activity(r, target, latest)
        act = recon._observe_activity(r, target, latest)  # same updatedAt
        assert act[901][1] == 0

    def test_idle_players_wait_for_backoff(self):
        target = _target()
        r = _FakeRedis()
        base = recon._parse_wom_ts(ROW_RANKED["player"]["updatedAt"])
        recon._observe_activity(
            r, target, recon._latest_row_by_participant(target, [self._row_at(0)]))
        act = recon._observe_activity(
            r, target, recon._latest_row_by_participant(target, [self._row_at(100)]))
        assert act[901][1] == 1  # idle: due after IDLE_BASE, not active interval
        rows = [self._row_at(100)]
        now = base + 100 + 1900  # past a 1800s active interval, inside 3600 backoff
        assert _cands(target, rows, now, activity=act, active_interval=1800) == []
        now = base + 100 + recon.WOM_EVENT_IDLE_BASE_INTERVAL + 10
        cands = _cands(target, rows, now, activity=act, active_interval=1800)
        assert [c[2] for c in cands] == [901]
        assert cands[0][0] == 2  # idle priority tier sorts after active

    def test_flat_mode_ignores_streaks(self):
        target = _target()
        r = _FakeRedis()
        base = recon._parse_wom_ts(ROW_RANKED["player"]["updatedAt"])
        recon._observe_activity(
            r, target, recon._latest_row_by_participant(target, [self._row_at(0)]))
        act = recon._observe_activity(
            r, target, recon._latest_row_by_participant(target, [self._row_at(100)]))
        rows = [self._row_at(100)]
        now = base + 100 + 1900
        cands = _cands(target, rows, now, activity=act, flat=1800)
        assert [c[2] for c in cands] == [901]


class TestRequestUpdates:
    ACT_KEY = "events:42:womact"

    def _run(self, candidates, results, max_updates=40, *, redis=None,
             activity=None, latest=None):
        import asyncio
        from unittest.mock import AsyncMock, patch
        r = redis or _FakeRedis()
        activity = activity if activity is not None else {}
        # Default: every candidate has a bulk-gained row (in the WOM group),
        # so successes don't take the outside-the-group streak bump.
        if latest is None:
            latest = {c[2]: (c[1], c[3], {}) for c in candidates}
        mock = AsyncMock(side_effect=results)
        with patch.object(womutils, "request_player_update", mock):
            # _request_updates lazily imports from utils.wiseoldman
            sys.modules["utils.wiseoldman"] = womutils
            n = asyncio.run(recon._request_updates(
                r, candidates, max_updates=max_updates, act_key=self.ACT_KEY,
                activity=activity, latest=latest, active_interval=1800))
        return n, r, mock

    @staticmethod
    def _cand(pid, cooldown=600):
        return (1, 0, pid, f"p{pid}", cooldown)

    def test_respects_cap_and_sets_cooldowns(self):
        cands = [self._cand(pid) for pid in range(1, 6)]
        n, r, mock = self._run(cands, [True] * 5, max_updates=3)
        assert n == 3 and mock.await_count == 3
        assert r.kv.get("wom:eventupd:1") and r.kv.get("wom:eventupd:3")
        assert "wom:eventupd:4" not in r.kv

    def test_cooldown_skips_without_spending(self):
        cands = [self._cand(1), self._cand(2)]
        r = _FakeRedis()
        r.kv["wom:eventupd:1"] = "1"
        n, _r, mock = self._run(cands, [True], redis=r)
        assert n == 1 and mock.await_count == 1

    def test_three_consecutive_failures_abort_batch(self):
        cands = [self._cand(pid) for pid in range(1, 8)]
        n, _r, mock = self._run(cands, [False, False, False, True, True])
        assert n == 0 and mock.await_count == 3

    def test_failures_reset_on_success(self):
        cands = [self._cand(pid) for pid in range(1, 8)]
        n, _r, mock = self._run(cands, [False, False, True, False, False, True, False])
        assert n == 2 and mock.await_count == 7

    def test_failure_bumps_streak_in_ledger(self):
        cands = [self._cand(1)]
        activity = {1: (100, 0, "abc")}
        n, r, _mock = self._run(cands, [False], activity=activity)
        assert n == 0
        assert activity[1] == (100, 1, "abc")
        assert r.hashes[self.ACT_KEY]["1"] == "100:1:abc"

    def test_success_outside_wom_group_bumps_streak(self):
        # Successful update but the player never appears in bulk-gained rows
        # (not in the WOM group): decay them instead of active-cadence forever.
        cands = [self._cand(7)]
        n, r, _mock = self._run(cands, [True], latest={})
        assert n == 1
        assert r.hashes[self.ACT_KEY]["7"] == "0:1:"

    def test_success_in_group_leaves_ledger_alone(self):
        cands = [self._cand(1)]
        activity = {1: (100, 0, "abc")}
        n, r, _mock = self._run(cands, [True], activity=activity)
        assert n == 1
        assert activity[1] == (100, 0, "abc")
        assert self.ACT_KEY not in r.hashes


# ── recurring-schedule fetch bounds (web82a) ─────────────────────────────────

class TestScoringBounds:
    """WOM reports GAINS BETWEEN TWO INSTANTS, so a fetch span that crosses a
    closed period would hand the matcher XP/KC earned while the event was
    paused. Every fetch is therefore bounded to a single scoring window.
    """

    WEEKENDS = [(datetime(2026, 8, 1), datetime(2026, 8, 3)),
                (datetime(2026, 8, 8), datetime(2026, 8, 10))]

    def _target(self, windows=None):
        return recon.ReconcileTarget(
            event_id=1, event_name="e",
            window_start=datetime(2026, 8, 1), window_end=datetime(2026, 9, 1),
            windows=list(windows if windows is not None else self.WEEKENDS))

    def test_continuous_event_uses_the_whole_event_window(self):
        bounds = recon.scoring_bounds(self._target(windows=[]), datetime(2026, 8, 5))
        assert bounds == (datetime(2026, 8, 1), datetime(2026, 8, 5))

    def test_inside_a_window_fetches_from_that_window_start(self):
        bounds = recon.scoring_bounds(self._target(), datetime(2026, 8, 2, 12))
        assert bounds == (datetime(2026, 8, 1), datetime(2026, 8, 2, 12))

    def test_between_windows_fetches_nothing(self):
        assert recon.scoring_bounds(self._target(), datetime(2026, 8, 5)) is None

    def test_grace_period_captures_a_window_tail(self):
        # WOM snapshots lag the game: without this the last minutes of every
        # weekend would be lost the instant the window shut.
        just_closed = datetime(2026, 8, 3) + timedelta(minutes=10)
        assert recon.scoring_bounds(self._target(), just_closed) == self.WEEKENDS[0]

    def test_grace_expires(self):
        long_after = datetime(2026, 8, 3) + timedelta(
            seconds=recon.WINDOW_TAIL_GRACE_SECONDS + 60)
        assert recon.scoring_bounds(self._target(), long_after) is None

    def test_final_pass_falls_back_to_the_last_elapsed_window(self):
        bounds = recon.scoring_bounds(self._target(), datetime(2026, 9, 1), final=True)
        assert bounds == self.WEEKENDS[-1]

    def test_no_window_start_means_no_fetch(self):
        target = self._target()
        target.window_start = None
        assert recon.scoring_bounds(target, datetime(2026, 8, 2)) is None


class TestClosingEdges:
    def test_continuous_event_has_only_the_event_end(self):
        target = recon.ReconcileTarget(
            event_id=1, event_name="e", window_start=datetime(2026, 8, 1),
            window_end=datetime(2026, 9, 1))
        assert recon._closing_edges(target) == [("end", datetime(2026, 9, 1))]

    def test_each_scoring_window_gets_its_own_pre_close_pass(self):
        # A weekend's final hours are as final as the event's — the next window
        # re-baselines, so gains not fetched before the close are lost.
        target = recon.ReconcileTarget(
            event_id=1, event_name="e", window_start=datetime(2026, 8, 1),
            window_end=datetime(2026, 9, 1),
            windows=[(datetime(2026, 8, 1), datetime(2026, 8, 3)),
                     (datetime(2026, 8, 8), datetime(2026, 8, 10))])
        assert recon._closing_edges(target) == [
            ("w0", datetime(2026, 8, 3)),
            ("w1", datetime(2026, 8, 10)),
            ("end", datetime(2026, 9, 1)),
        ]


class TestParticipantNameFallback:
    """Roster rows without a wom_id match WOM by name, under OSRS name
    equivalence: WOM reports folded names ("itz baal") while a roster row can
    keep a display spelling ("Itz_Baal" from a WOM group import)."""

    @staticmethod
    def _indexed(*rows):
        index = {}
        for player_id, name, is_stub in rows:
            recon._index_participant_name(index, name, (player_id, name, None, is_stub))
        return index

    @pytest.mark.parametrize("stored, reported", [
        ("Itz_Baal", "itz baal"),
        ("X-tra", "x tra"),
        ("tzuk kal lag", "Tzuk-Kal-Lag"),
        ("Btw Fe  Male", "btw fe male"),
    ])
    def test_matches_across_separators(self, stored, reported):
        target = _target(participants_by_wom={},
                         participants_by_name=self._indexed((77, stored, False)))
        entry = recon._match_participant(target, {"id": 999, "displayName": reported})
        assert entry is not None and entry[0] == 77

    def test_username_is_used_when_display_name_is_missing(self):
        target = _target(participants_by_wom={},
                         participants_by_name=self._indexed((77, "Itz_Baal", False)))
        assert recon._match_participant(target, {"username": "itz baal"})[0] == 77

    def test_wom_id_still_wins_over_a_name(self):
        target = _target(participants_by_name=self._indexed((77, "btw fe male", False)))
        assert recon._match_participant(target, ROW_RANKED["player"])[0] == 901

    @pytest.mark.parametrize("order", ["stub_first", "real_first"])
    def test_a_real_row_keeps_the_key_over_its_stub(self, order):
        real, stub = (5, "Itz Baal", False), (6, "itz_baal", True)
        rows = (stub, real) if order == "stub_first" else (real, stub)
        target = _target(participants_by_wom={}, participants_by_name=self._indexed(*rows))
        assert recon._match_participant(target, {"displayName": "itz baal"})[0] == 5

    @pytest.mark.parametrize("name", ["", "-", None])
    def test_a_name_that_folds_to_nothing_matches_nothing(self, name):
        target = _target(participants_by_wom={},
                         participants_by_name=self._indexed((77, name, False)))
        assert target.participants_by_name == {}
        assert recon._match_participant(target, {"displayName": name}) is None


class TestPluginCoveredSkip:
    """The rotation is for progress the plugin missed: participants whose
    plugin was seen recently are not force-updated (tiered mode only)."""

    def _run(self, covered, *, min_stale=None):
        import asyncio
        from unittest.mock import AsyncMock, patch
        target = _target(participants_by_wom={
            2188996: (901, "btw fe male", datetime(2026, 6, 30), False),
            555555: (902, "no plugin", datetime(2026, 6, 30), False),
        })
        seen = AsyncMock(return_value=set(covered))
        upd = AsyncMock(return_value=True)
        with patch.object(recon, "plugin_recently_seen", seen), \
                patch.object(womutils, "request_player_update", upd):
            sys.modules["utils.wiseoldman"] = womutils
            out = asyncio.run(recon._freshness_for_target(
                _FakeRedis(), target, [], max_updates=10, min_stale=min_stale))
        return out, seen, upd

    def test_recent_plugin_users_are_skipped(self):
        out, seen, upd = self._run({901})
        assert seen.await_count == 1
        assert [c.args[0] for c in upd.await_args_list] == ["no plugin"]
        assert out["plugin_covered"] == 1 and out["player_updates"] == 1

    def test_no_plugin_users_all_updated(self):
        out, _seen, upd = self._run(set())
        assert upd.await_count == 2 and out["plugin_covered"] == 0

    def test_key_moment_flat_pass_updates_everyone(self):
        out, seen, upd = self._run({901}, min_stale=0)
        assert seen.await_count == 0
        assert upd.await_count == 2


class TestStatsSourceSwitch:
    """STATS_SOURCE_EVENTS: wom (default) | shadow | ours."""

    NOW = datetime(2026, 7, 10)

    def _run(self, monkeypatch, mode, wom_rows=None):
        import asyncio
        import utils.wiseoldman as wom_module

        calls = {"wom": 0, "shadow": 0, "ours": 0}

        async def fake_bulk(gid, start, end):
            calls["wom"] += 1
            return wom_rows if wom_rows is not None else [ROW_RANKED]

        def fake_shadow(target, rows, start, end):
            calls["shadow"] += 1
            calls["shadow_rows"] = len(rows)
            return 0

        def fake_ours(target, start, end, seen=None):
            calls["ours"] += 1
            return [{"player": {"id": 2188996, "username": "btw fe male",
                                "updatedAt": "2026-07-09T00:00:00.000Z"},
                     "endDate": "2026-07-09T00:00:00.000Z",
                     "data": [{"metric": "zulrah", "start": 250, "end": 260, "gained": 10}]}]

        if mode is None:
            monkeypatch.delenv("STATS_SOURCE_EVENTS", raising=False)
        else:
            monkeypatch.setenv("STATS_SOURCE_EVENTS", mode)
        monkeypatch.setattr(wom_module, "get_group_bulk_gained", fake_bulk, raising=False)
        monkeypatch.setattr(recon, "_shadow_compare_db", fake_shadow)
        monkeypatch.setattr(recon, "_snapshot_rows_db", fake_ours)
        r = _FakeRedis()
        stats = recon._new_stats()
        rows = asyncio.run(recon._reconcile_target(r, _target(), now=self.NOW, force=True, stats=stats))
        return calls, r, rows

    def test_default_reads_wom_and_compares_nothing(self, monkeypatch):
        calls, r, _ = self._run(monkeypatch, None)
        assert (calls["wom"], calls["shadow"], calls["ours"]) == (1, 0, 0)
        assert all(e["source"] == "wom" for e in r.pushed)

    def test_shadow_still_credits_from_wom_and_records_a_comparison(self, monkeypatch):
        baseline, r0, _ = self._run(monkeypatch, None)
        calls, r, _ = self._run(monkeypatch, "shadow")
        assert (calls["wom"], calls["shadow"], calls["ours"]) == (1, 1, 0)
        assert calls["shadow_rows"] == 1
        # Exactly the envelopes the default mode pushes: shadow changes no credit.
        assert r.pushed == r0.pushed

    def test_a_failing_comparison_does_not_touch_the_live_path(self, monkeypatch):
        import asyncio
        import utils.wiseoldman as wom_module

        async def fake_bulk(gid, start, end):
            return [ROW_RANKED]

        def boom(*args):
            raise RuntimeError("table missing")

        monkeypatch.setenv("STATS_SOURCE_EVENTS", "shadow")
        monkeypatch.setattr(wom_module, "get_group_bulk_gained", fake_bulk, raising=False)
        monkeypatch.setattr(recon, "_shadow_compare_db", boom)
        r = _FakeRedis()
        rows = asyncio.run(recon._reconcile_target(r, _target(), now=self.NOW, force=True,
                                                   stats=recon._new_stats()))
        assert len(rows) == 1

    def test_ours_builds_the_envelopes_from_our_store_without_calling_wom(self, monkeypatch):
        calls, r, rows = self._run(monkeypatch, "ours")
        assert (calls["wom"], calls["shadow"], calls["ours"]) == (0, 0, 1)
        (envelope,) = r.pushed
        assert envelope["kind"] == "wom_kc" and envelope["player_id"] == 901
        assert (envelope["data"]["kc"], envelope["data"]["kc_start"]) == (260, 250)

    def test_participants_and_relevant_metrics(self):
        target = _target(participants_by_name={"x": (902, "Name Only", None, True)},
                         effort_metrics={"vorkath"})
        assert recon._participants(target) == [
            {"player_id": 901, "name": "btw fe male", "wom_id": 2188996},
            {"player_id": 902, "name": "Name Only", "wom_id": None}]
        assert recon._relevant_slugs(target) == ["attack", "runecrafting", "vorkath", "zulrah"]


class TestKcActivityMetrics:
    """Kill-count tiles also read minigame counters the hiscores keep as
    activities (Guardians of the Rift); boss-only consumers do not."""

    def test_gotr_is_a_kc_metric_but_not_a_boss_metric(self):
        assert womutils.wom_kc_metric("Guardians of the Rift") == "guardians_of_the_rift"
        assert womutils.wom_boss_metric("Guardians of the Rift") is None

    def test_bosses_resolve_the_same_either_way(self):
        for name in ("TzTok-Jad", "Lunar Chest", "Zulrah", "Made Up Boss"):
            assert womutils.wom_kc_metric(name) == womutils.wom_boss_metric(name), name


class TestOurStore:
    """Events on our own stat store (STATS_SOURCE_EVENTS=ours)."""

    NOW = datetime(2026, 7, 10)

    def test_interval_follows_the_source(self, monkeypatch):
        monkeypatch.setenv("STATS_SOURCE_EVENTS", "ours")
        assert recon.reconcile_interval() == recon.OURS_RECONCILE_SECONDS
        monkeypatch.setenv("STATS_SOURCE_EVENTS", "wom")
        assert recon.reconcile_interval() == recon.WOM_RECONCILE_SECONDS
        assert recon.OURS_RECONCILE_SECONDS < recon.WOM_RECONCILE_SECONDS

    def test_a_row_matches_by_droptracker_id_without_wom_id_or_name(self):
        entry = (903, "No Wom", datetime(2026, 6, 30), False)
        target = _target(participants_by_wom={}, participants_by_name={},
                         participants_by_id={903: entry})
        row = {"player": {"id": None, "username": "renamed since",
                          "updatedAt": "2026-07-09T00:00:00.000Z"},
               "endDate": "2026-07-09T00:00:00.000Z", "dt_player_id": 903,
               "data": [{"metric": "zulrah", "start": 5, "end": 6, "gained": 1}]}
        r, stats, pushed = _emit(target, row)
        assert pushed == 1 and r.pushed[0]["player_id"] == 903
        assert stats["players_unmatched"] == 0

    def test_participants_include_players_known_only_by_id(self):
        entry = (903, "No Wom", None, False)
        target = _target(participants_by_id={
            901: (901, "btw fe male", None, False), 903: entry})
        assert recon._participants(target) == [
            {"player_id": 901, "name": "btw fe male", "wom_id": 2188996},
            {"player_id": 903, "name": "No Wom", "wom_id": None}]

    def _ours(self, monkeypatch, *, force, seen_epoch):
        import asyncio

        captured = {}

        def fake_rows(target, start, end, seen=None):
            captured["seen"] = seen
            return []

        monkeypatch.setenv("STATS_SOURCE_EVENTS", "ours")
        monkeypatch.setattr(recon, "_snapshot_rows_db", fake_rows)
        r = _FakeRedis()
        if seen_epoch is not None:
            r.set(recon._womseen_key(42, 901), seen_epoch)
        asyncio.run(recon._reconcile_target(r, _target(), now=self.NOW, force=force,
                                            stats=recon._new_stats()))
        return captured["seen"]

    def test_a_regular_pass_hands_over_the_last_emitted_readings(self, monkeypatch):
        assert self._ours(monkeypatch, force=False, seen_epoch=1752000000) == {901: 1752000000}
        assert self._ours(monkeypatch, force=False, seen_epoch=None) == {901: 0}

    def test_a_forced_pass_measures_everyone(self, monkeypatch):
        assert self._ours(monkeypatch, force=True, seen_epoch=1752000000) is None

    def test_key_moment_wom_updates_are_skipped(self, monkeypatch):
        import asyncio

        monkeypatch.setenv("STATS_SOURCE_EVENTS", "ours")
        spawned = []
        monkeypatch.setattr(recon, "_spawn_freshness", lambda *a, **k: spawned.append(a))
        monkeypatch.setattr(recon, "_cached_targets", [_target()])
        state = MagicMock(events={42: {}})
        r = _FakeRedis()
        asyncio.run(recon.run_key_moment_updates(state, r, now=datetime(2026, 7, 1, 0, 30)))
        assert spawned == [] and r.kv == {}


class TestOurStoreOnlyMeasuresNewReadings:
    """_snapshot_rows_db with ``seen``: one grouped query decides who is
    measured, so a pass every couple of minutes stays cheap."""

    def _run(self, monkeypatch, readings, seen):
        import types
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker

        import db.models.base as base
        from db.models import PlayerStatSnapshot

        engine = create_engine("sqlite://")
        PlayerStatSnapshot.__table__.create(engine)
        factory = sessionmaker(bind=engine)
        s = factory()
        for pid, taken_at, flagged in readings:
            s.add(PlayerStatSnapshot(player_id=pid, taken_at=taken_at, source="plugin",
                                     total_xp=1, total_level=1, skills="{}", flagged=flagged))
        s.commit()
        measured = []
        fake = types.ModuleType("services.player_stats")
        fake.bulk_gained_rows = lambda session, players, start, end: measured.extend(
            p["player_id"] for p in players) or []
        monkeypatch.setitem(sys.modules, "services.player_stats", fake)
        monkeypatch.setattr(base, "Session", factory)
        target = _target(participants_by_wom={}, participants_by_id={
            pid: (pid, f"p{pid}", None, False) for pid in (1, 2, 3, 4)})
        recon._snapshot_rows_db(target, datetime(2026, 7, 1), datetime(2026, 7, 20), seen)
        return sorted(measured)

    def test_only_players_with_a_newer_reading_in_the_window(self, monkeypatch):
        at = datetime(2026, 7, 5, 12, 0)
        epoch = recon._utc_epoch(at)
        readings = [
            (1, at, False),                        # already emitted from this one
            (2, at + timedelta(minutes=14), False),  # newer: measure
            (3, datetime(2026, 6, 20), False),     # only before the window
            (4, at + timedelta(hours=1), True),    # newer, but flagged
        ]
        seen = {1: epoch, 2: epoch, 3: 0, 4: epoch}
        assert self._run(monkeypatch, readings, seen) == [2]

    def test_without_seen_everyone_is_measured(self, monkeypatch):
        assert self._run(monkeypatch, [], None) == [1, 2, 3, 4]

    def test_utc_epoch_matches_the_wom_timestamp_parse(self):
        at = datetime(2026, 12, 18, 8, 14, 15)
        assert recon._utc_epoch(at) == recon._parse_wom_ts("2026-12-18T08:14:15.000Z")
