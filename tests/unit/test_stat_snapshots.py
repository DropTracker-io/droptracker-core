"""player_stat_snapshots: the one writer, and the baseline lookups."""
from datetime import datetime

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from db.models import PlayerStatSnapshot
from utils.stat_snapshots import (
    SOURCE_HISCORES,
    SOURCE_PLUGIN,
    decode_skills,
    earliest_snapshot,
    record_plugin_snapshot,
    same_bucket,
    snapshot_at,
    xp_baselines,
)
from utils.xp_history import SKILLS, gains_since

PID = 7


@pytest.fixture
def s():
    engine = create_engine("sqlite://")
    PlayerStatSnapshot.__table__.create(engine)
    session = sessionmaker(bind=engine)()
    yield session
    session.close()


def _rows(s):
    return s.query(PlayerStatSnapshot).order_by(PlayerStatSnapshot.taken_at).all()


def _xp(**over):
    return {**{skill: 0 for skill in SKILLS}, "hitpoints": 1154, **over}


class TestWriter:
    def test_first_sync_writes_a_row(self, s):
        assert record_plugin_snapshot(s, PID, _xp(attack=100), account_type=1,
                                      now=datetime(2026, 11, 10, 12, 0))
        (row,) = _rows(s)
        assert (row.source, row.account_type, row.total_xp) == (SOURCE_PLUGIN, 1, 1254)
        assert decode_skills(row.skills)["attack"] == 100
        assert row.total_level == len(SKILLS) - 1 + 10 + 1  # attack 100 xp is level 2

    def test_unchanged_xp_writes_nothing_however_long_after(self, s):
        record_plugin_snapshot(s, PID, _xp(attack=100), now=datetime(2026, 11, 10, 12, 0))
        assert not record_plugin_snapshot(s, PID, _xp(attack=100), now=datetime(2026, 11, 12, 9, 0))
        assert len(_rows(s)) == 1

    def test_syncs_in_one_window_share_a_row_holding_the_closing_values(self, s):
        record_plugin_snapshot(s, PID, _xp(attack=100), now=datetime(2026, 11, 10, 12, 1))
        assert record_plugin_snapshot(s, PID, _xp(attack=150), now=datetime(2026, 11, 10, 12, 14))
        (row,) = _rows(s)
        assert row.taken_at == datetime(2026, 11, 10, 12, 14)
        assert decode_skills(row.skills)["attack"] == 150

    def test_a_new_window_gets_a_new_row(self, s):
        record_plugin_snapshot(s, PID, _xp(attack=100), now=datetime(2026, 11, 10, 12, 14))
        record_plugin_snapshot(s, PID, _xp(attack=150), now=datetime(2026, 11, 10, 12, 15))
        assert [decode_skills(r.skills)["attack"] for r in _rows(s)] == [100, 150]

    def test_a_pinned_row_is_never_overwritten(self, s):
        record_plugin_snapshot(s, PID, _xp(attack=100), now=datetime(2026, 11, 10, 12, 1))
        _rows(s)[0].pinned = True
        s.flush()
        record_plugin_snapshot(s, PID, _xp(attack=150), now=datetime(2026, 11, 10, 12, 5))
        assert [(r.pinned, decode_skills(r.skills)["attack"]) for r in _rows(s)] == [(True, 100), (False, 150)]

    def test_a_row_that_never_carried_xp_is_not_history(self, s):
        assert not record_plugin_snapshot(s, PID, {skill: 0 for skill in SKILLS})
        assert _rows(s) == []

    def test_a_clock_stepping_back_writes_nothing(self, s):
        record_plugin_snapshot(s, PID, _xp(attack=100), now=datetime(2026, 11, 10, 12, 30))
        assert not record_plugin_snapshot(s, PID, _xp(attack=150), now=datetime(2026, 11, 10, 12, 0))
        assert len(_rows(s)) == 1

    def test_players_do_not_share_history(self, s):
        record_plugin_snapshot(s, PID, _xp(attack=100), now=datetime(2026, 11, 10, 12, 0))
        assert record_plugin_snapshot(s, PID + 1, _xp(attack=100), now=datetime(2026, 11, 10, 12, 0))

    def test_a_missing_table_costs_the_caller_nothing(self):
        engine = create_engine("sqlite://")
        session = sessionmaker(bind=engine)()
        assert record_plugin_snapshot(session, PID, _xp(attack=1)) is False
        # The surrounding transaction is still usable.
        assert session.execute(__import__("sqlalchemy").text("SELECT 1")).scalar() == 1

    def test_windows_are_wall_clock_quarters(self):
        assert same_bucket(datetime(2026, 1, 1, 0, 0), datetime(2026, 1, 1, 0, 14, 59))
        assert not same_bucket(datetime(2026, 1, 1, 0, 14), datetime(2026, 1, 1, 0, 15))
        assert not same_bucket(datetime(2026, 1, 1, 0, 5), datetime(2026, 1, 2, 0, 5))


class TestReaders:
    def _seed(self, s):
        for when, attack in ((datetime(2026, 10, 1, 9), 100),
                             (datetime(2026, 11, 2, 9), 300),
                             (datetime(2026, 11, 9, 11), 450)):
            record_plugin_snapshot(s, PID, _xp(attack=attack), now=when)

    def test_snapshot_at_is_the_latest_row_at_or_before(self, s):
        self._seed(s)
        assert snapshot_at(s, PID, datetime(2026, 9, 1)) is None
        assert snapshot_at(s, PID, datetime(2026, 11, 2, 9)).total_xp == 1154 + 300
        assert snapshot_at(s, PID, datetime(2026, 11, 5)).total_xp == 1154 + 300

    def test_flagged_rows_are_never_a_baseline(self, s):
        self._seed(s)
        s.add(PlayerStatSnapshot(player_id=PID, taken_at=datetime(2026, 9, 1), source=SOURCE_HISCORES,
                                 skills="{}", flagged=True))
        s.flush()
        assert earliest_snapshot(s, PID).taken_at == datetime(2026, 10, 1, 9)
        assert snapshot_at(s, PID, datetime(2026, 9, 15)) is None

    def test_any_source_can_be_the_baseline(self, s):
        self._seed(s)
        s.add(PlayerStatSnapshot(player_id=PID, taken_at=datetime(2026, 11, 3), source=SOURCE_HISCORES,
                                 skills='{"attack":320,"hitpoints":1154}'))
        s.flush()
        assert snapshot_at(s, PID, datetime(2026, 11, 3, 12)).source == SOURCE_HISCORES

    def test_profile_gains_end_to_end(self, s):
        self._seed(s)
        now = datetime(2026, 11, 10, 12)
        baselines, earliest = xp_baselines(s, PID, now)
        out = gains_since(_xp(attack=500), baselines, earliest, now)
        assert out["day"]["skills"] == {"attack": 50}
        assert out["week"]["skills"] == {"attack": 200}
        assert out["month"]["skills"] == {"attack": 400}
        assert not any(out[p]["partial"] for p in out)

    def test_history_shorter_than_the_period_is_partial(self, s):
        record_plugin_snapshot(s, PID, _xp(attack=400), now=datetime(2026, 11, 8, 20))
        now = datetime(2026, 11, 10, 12)
        baselines, earliest = xp_baselines(s, PID, now)
        out = gains_since(_xp(attack=500), baselines, earliest, now)
        assert out["week"]["partial"] and out["week"]["skills"] == {"attack": 100}
        assert out["day"]["partial"] is False

    def test_no_rows_no_gains(self, s):
        now = datetime(2026, 11, 10, 12)
        baselines, earliest = xp_baselines(s, PID, now)
        assert gains_since(_xp(), baselines, earliest, now) == {"day": None, "week": None, "month": None}


class TestXpSnapshotSubmissionsFeedTheHistory:
    """The plugin's login/logout XP snapshots reach player_stat_snapshots."""

    def _exp_row(self, **xp):
        from types import SimpleNamespace

        return SimpleNamespace(**{**{skill: 0 for skill in SKILLS}, "hitpoints": 1154, **xp})

    def _hook(self):
        import importlib

        return importlib.import_module("data.submissions.experience")._record_stat_snapshot

    def test_a_snapshot_writes_a_plugin_row(self, s):
        assert self._hook()(s, PID, self._exp_row(attack=5000)) is True
        (row,) = _rows(s)
        assert row.source == SOURCE_PLUGIN and decode_skills(row.skills)["attack"] == 5000

    def test_an_unchanged_snapshot_writes_nothing(self, s):
        hook = self._hook()
        hook(s, PID, self._exp_row(attack=5000))
        assert hook(s, PID, self._exp_row(attack=5000)) is False
        assert len(_rows(s)) == 1

    def test_it_never_raises_into_the_submission(self):
        class Broken:
            def flush(self):
                raise RuntimeError("database went away")

        assert self._hook()(Broken(), PID, self._exp_row(attack=5000)) is False


from utils.stat_snapshots import client_boss_names, client_boss_scores  # noqa: E402


class TestClientBossNames:
    def test_each_name_is_shown_beside_what_it_resolves_to(self):
        names = client_boss_names({"zulrah": 5, "the nightmare": 2, "agility pyramid": 9})
        assert names["zulrah"] == "zulrah" and names["the nightmare"] == "nightmare"
        assert names["agility pyramid"] is None

    def test_scores_use_the_same_resolution(self):
        scores = client_boss_scores({"zulrah": 5, "the nightmare": 2, "agility pyramid": 9})
        assert scores == {"zulrah": 5, "nightmare": 2}


class TestSettledBossCount:
    """A plugin count the hiscores have since shown to be too high."""

    READ = datetime(2026, 12, 2, 12, 0)

    def _count(self, plugin, hours_before_reading, hiscores):
        from datetime import timedelta
        from utils.stat_snapshots import settled_boss_count
        return settled_boss_count(plugin, self.READ - timedelta(hours=hours_before_reading), hiscores, self.READ)

    def test_a_count_that_sat_above_the_hiscores_gives_way(self):
        assert self._count(333, 500, 316) == 316

    def test_a_count_raised_this_session_stands(self):
        # The hiscores only catch up at logout: ahead mid-session is not wrong.
        assert self._count(120, 2, 117) == 120

    def test_a_count_at_or_below_the_hiscores_is_never_raised(self):
        assert self._count(40, 500, 44) == 40 and self._count(44, 500, 44) == 44

    def test_a_boss_the_hiscores_did_not_rank_stands(self):
        assert self._count(30, 500, None) == 30 and self._count(30, 500, 0) == 30

    def test_nothing_to_judge_by_stands(self):
        from utils.stat_snapshots import settled_boss_count
        assert settled_boss_count(30, None, 20, self.READ) == 30
        assert settled_boss_count(30, self.READ, 20, None) == 30


class TestCorrectingStoredBossCounts:
    """The stored count comes down; what was announced is remembered."""

    READ = datetime(2026, 12, 2, 12, 0)

    class _Query:
        def __init__(self, rows):
            self._rows = rows

        def join(self, *a, **k):
            return self

        def filter(self, *a, **k):
            return self

        def all(self):
            return self._rows

    class _Session:
        def __init__(self, rows):
            self._rows, self.flushed = rows, 0

        def query(self, *a):
            return TestCorrectingStoredBossCounts._Query(self._rows)

        def flush(self):
            self.flushed += 1

    def _row(self, kc, hours_before, announced=None):
        from datetime import timedelta
        from types import SimpleNamespace
        return SimpleNamespace(kill_count=kc, announced_kc=announced,
                               updated_at=self.READ - timedelta(hours=hours_before))

    def _run(self, rows, hiscores):
        from utils.stat_snapshots import correct_plugin_boss_counts
        session = self._Session(rows)
        metric = lambda name: None if name == "Goblin" else name.lower().replace(" ", "_")
        return correct_plugin_boss_counts(session, 7, hiscores, self.READ, metric), session

    def test_a_count_that_sat_above_the_hiscores_comes_down_and_is_remembered(self):
        spindel = self._row(333, 500)
        changed, session = self._run([(spindel, "Spindel")], {"spindel": 316})
        assert changed == [("Spindel", 333, 316)] and session.flushed == 1
        assert (spindel.kill_count, spindel.announced_kc) == (316, 333)

    def test_the_highest_ever_seen_is_never_lowered(self):
        spindel = self._row(333, 500, announced=340)
        self._run([(spindel, "Spindel")], {"spindel": 316})
        assert (spindel.kill_count, spindel.announced_kc) == (316, 340)

    def test_ahead_mid_session_right_or_low_counts_are_left_alone(self):
        fresh, right, low = self._row(120, 2), self._row(44, 500), self._row(40, 500)
        changed, session = self._run(
            [(fresh, "Vorkath"), (right, "Zulrah"), (low, "Kraken")],
            {"vorkath": 117, "zulrah": 44, "kraken": 60})
        assert changed == [] and session.flushed == 0
        assert (fresh.kill_count, right.kill_count, low.kill_count) == (120, 44, 40)

    def test_nothing_to_judge_by_is_left_alone(self):
        goblin, sol, unranked = self._row(9, 500), self._row(24, 500), self._row(30, 500)
        changed, _ = self._run([(goblin, "Goblin"), (sol, "Sol Heredit"), (unranked, "Scorpia")],
                               {"sol_heredit": 3})
        assert changed == []


class TestStaleClientCountIsNotAnOpening:
    """A client's stored kill count can sit far below the real one (Zulrah 44
    vs the hiscores' 77, 2026-12-18). As a window's opening it would turn the
    next hiscores reading into dozens of phantom kills."""

    START, END = datetime(2026, 12, 18, 8, 0), datetime(2026, 12, 20, 8, 0)

    def _add(self, s, taken_at, source, activities):
        import json as _json
        s.add(PlayerStatSnapshot(player_id=PID, taken_at=taken_at, source=source,
                                 total_xp=1, total_level=1, skills="{}",
                                 activities=_json.dumps(activities)))
        s.flush()

    def test_opening_is_raised_to_an_earlier_hiscores_reading(self, s):
        from utils.stat_snapshots import first_values_in_window
        self._add(s, datetime(2026, 12, 17, 22, 7), SOURCE_HISCORES, {"zulrah": 77, "tztok_jad": 12})
        self._add(s, datetime(2026, 12, 18, 8, 14), SOURCE_PLUGIN, {"zulrah": 44, "tztok_jad": 13})
        opening = first_values_in_window(s, PID, self.START, self.END)
        assert opening["activities"]["zulrah"] == 77
        # A client count above the floor is the newer truth and stays.
        assert opening["activities"]["tztok_jad"] == 13

    def test_a_reading_before_the_window_never_adds_a_baseline(self, s):
        from utils.stat_snapshots import first_values_in_window
        self._add(s, datetime(2026, 12, 17, 22, 7), SOURCE_HISCORES, {"zulrah": 77, "vorkath": 50})
        self._add(s, datetime(2026, 12, 18, 8, 14), SOURCE_PLUGIN, {"zulrah": 44})
        opening = first_values_in_window(s, PID, self.START, self.END)
        assert "vorkath" not in opening["activities"]

    def test_only_a_hiscores_reading_taken_before_the_opening_is_a_floor(self, s):
        from utils.stat_snapshots import first_values_in_window
        # The hiscores reading comes AFTER the plugin's: kills in between are
        # real, so it must not lift the opening.
        self._add(s, datetime(2026, 12, 18, 8, 14), SOURCE_PLUGIN, {"tztok_jad": 12})
        self._add(s, datetime(2026, 12, 18, 9, 30), SOURCE_HISCORES, {"tztok_jad": 13})
        opening = first_values_in_window(s, PID, self.START, self.END)
        assert opening["activities"]["tztok_jad"] == 12
