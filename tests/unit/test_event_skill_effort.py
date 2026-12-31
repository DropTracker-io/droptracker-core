"""Skilling effort (suggestion #321): XP tasks earn EHE.

The pure rules in services/event_effort.py, the pricing in
services/event_skill_effort.py, and both read against the real event models on
in-memory SQLite, down to the shape the event pages receive.
"""
import importlib
import importlib.util
import json
import os
import sys
from datetime import datetime, timedelta

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import sessionmaker

from utils import efficiency

# ``services`` is a stub package here: its attributes are mocks, its
# submodules are the real files.
ee = importlib.import_module("services.event_effort")
se = importlib.import_module("services.event_skill_effort")



def _load(name, filename):
    path = os.path.join(os.path.dirname(ee.__file__), filename)
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


T0 = ee.SKILL_EFFORT_SINCE + timedelta(days=1)
XP_99 = 13_100_000


def _row(player=1, task=10, skill="mining", xp=1000, guid="g1", extra=0, at=T0, team=5):
    return {"player_id": player, "team_id": team, "task_id": task, "skill": skill,
            "quantity": xp, "extra": extra, "guid": guid, "at": at}


def _credit(skills, bosses=()):
    rows = ee.credit_skill_hours(
        [{"skill": s, "xp": 1, "hours": h} for s, h in skills.items()],
        [{"name": n, "ehb_hours": h} for n, h in bosses])
    return {r["skill"]: round(r["hours"], 6) for r in rows}


class TestWhichEvents:
    def test_only_events_activated_after_release(self):
        assert ee.skill_effort_applies("bingo", ee.SKILL_EFFORT_SINCE)
        assert not ee.skill_effort_applies("bingo", ee.SKILL_EFFORT_SINCE - timedelta(seconds=1))
        assert not ee.skill_effort_applies("bingo", None)

    @pytest.mark.parametrize("kind", ["sotw", "botw"])
    def test_races_record_no_effort(self, kind):
        assert not ee.skill_effort_applies(kind, T0)


class TestFoldXp:
    def test_reports_add_up(self):
        out = ee.fold_xp_rows([_row(guid="a", xp=100), _row(guid="b", xp=50, at=T0 + timedelta(hours=1))])
        assert out[1]["mining"]["xp"] == 150
        assert out[1]["mining"]["last_at"] == T0 + timedelta(hours=1)

    def test_two_tasks_on_one_skill_count_the_xp_once(self):
        out = ee.fold_xp_rows([_row(task=10), _row(task=11)])
        assert out[1]["mining"]["xp"] == 1000
        assert out[1]["mining"]["tasks"] == {10, 11}

    def test_loot_sweep_suffix_is_the_same_report(self):
        guid = "1798117323-3202111683955706125-706362924898734856:construction"
        assert len(guid) > 60
        out = ee.fold_xp_rows([_row(guid=guid), _row(task=11, guid=f"{guid[:60]}#m0")])
        assert out[1]["mining"]["xp"] == 1000

    def test_lightning_bonus_is_not_trained_xp(self):
        assert ee.fold_xp_rows([_row(xp=3000, extra=2000)])[1]["mining"]["xp"] == 1000

    def test_players_are_separate_and_junk_is_skipped(self):
        out = ee.fold_xp_rows([_row(player=1), _row(player=2), _row(player=None),
                               _row(skill=None), _row(xp=0), _row(xp="x")])
        assert {pid: s["mining"]["xp"] for pid, s in out.items()} == {1: 1000, 2: 1000}


class TestOverlapWithKills:
    def test_boss_hours_cover_combat_xp(self):
        assert _credit({"strength": 2.0}, [("Cerberus", 5.0)]) == {"strength": 0.0}

    def test_combat_xp_beyond_the_kills_counts(self):
        assert _credit({"strength": 6.0}, [("Cerberus", 5.0)]) == {"strength": 1.0}

    def test_combat_offset_is_taken_once_across_skills(self):
        out = _credit({"strength": 3.0, "ranged": 3.0}, [("Cerberus", 2.0)])
        assert out == {"strength": 2.0, "ranged": 2.0}

    def test_slayer_and_its_combat_xp_are_one_session(self):
        assert _credit({"slayer": 4.0, "strength": 1.0}) == {"slayer": 4.0, "strength": 0.0}
        assert _credit({"slayer": 1.0, "strength": 4.0}) == {"slayer": 0.0, "strength": 4.0}

    def test_boss_hours_leave_other_skills_alone(self):
        assert _credit({"agility": 3.0, "prayer": 1.0}, [("Zulrah", 9.0)]) == {
            "agility": 3.0, "prayer": 1.0}

    def test_skilling_content_offsets_its_own_skills_only(self):
        out = _credit({"firemaking": 3.0, "strength": 1.0}, [("Reward cart (Wintertodt)", 2.0)])
        assert out == {"firemaking": 1.0, "strength": 1.0}

    def test_clues_offset_nothing(self):
        assert _credit({"strength": 1.0}, [("Clue Scroll (Elite)", 8.0)]) == {"strength": 1.0}

    def test_pickpocket_targets_offset_thieving_and_combat(self):
        assert _credit({"thieving": 3.0, "attack": 3.0}, [("Guard", 1.0)]) == {
            "thieving": 2.0, "attack": 2.0}

    @pytest.mark.parametrize("junk", [None, "x", -3, float("inf"), float("nan")])
    def test_junk_hours_are_zero(self, junk):
        assert _credit({"mining": junk}) == {"mining": 0.0}


class TestSummary:
    def _kills(self):
        return [{"npc_id": 1, "npc_name": "Zulrah", "boss_metric": "zulrah", "kills": 46,
                 "last_at": T0, "frozen_at": None}]

    def test_without_skill_rows_nothing_changes(self):
        out = ee.rows_to_summary(self._kills(), {"zulrah": 46.0})
        assert out["ehb_hours"] == 1.0 and out["kills"] == 46
        assert out["skill_hours"] == 0 and out["skills"] == []

    def test_one_number_with_kills_kept_apart(self):
        late = T0 + timedelta(days=1)
        out = ee.rows_to_summary(self._kills(), {"zulrah": 46.0}, None, [
            {"skill": "mining", "xp": 5, "hours": 2.0, "last_at": late, "frozen": True}])
        assert out["ehb_hours"] == 3.0 and out["skill_hours"] == 2.0
        assert out["kills"] == 46 and len(out["bosses"]) == 1 and out["frozen"] == 0
        assert out["last_at"] == late
        assert out["ehb_estimated_hours"] == 0


class TestPricing:
    def _reading(self, xp=XP_99, account_type=None, **skills):
        base = {s: xp for s in ("attack", "strength", "defence", "hitpoints", "ranged",
                                "magic", "prayer", "mining", "runecraft", "slayer")}
        return {"skills": {**base, **skills}, "activities": {}, "account_type": account_type}

    def test_priced_at_the_players_level(self):
        rate = efficiency.algorithm("main")._methods["mining"][-1]["rate"]
        high = se.price_xp({"mining": 126_000}, self._reading())["mining"]
        low = se.price_xp({"mining": 126_000}, self._reading(mining=100_000))["mining"]
        assert high == pytest.approx(126_000 / rate)
        assert low > high

    def test_ironman_rates_and_our_runecraft_spelling(self):
        main = se.price_xp({"runecraft": 100_000}, self._reading())["runecraft"]
        iron = se.price_xp({"runecraft": 100_000}, self._reading(account_type="ironman"))["runecraft"]
        assert main > 0 and iron > 0 and main != iron

    def test_zero_time_skill_is_next_to_nothing(self):
        assert 0 <= se.price_xp({"magic": 1_000_000}, self._reading())["magic"] < 0.01

    def test_zero_rate_bracket_does_not_divide(self):
        # Ironman Construction has a stretch with no rate at all.
        assert efficiency.skill_hours("construction", 37_224, 101_333, "ironman") == 0

    def test_unknown_start_is_unpriced_not_level_one(self):
        assert se.price_xp({"mining": 50_000}, None) == {"mining": 0.0}
        assert se.price_xp({"mining": 50_000}, self._reading(mining=0)) == {"mining": 0.0}

    def test_every_table_stays_finite(self):
        for kind in efficiency.tables()["ehp"]:
            for skill in efficiency.algorithm(kind).real_skills:
                hours = efficiency.skill_hours(skill, 0, 10 ** 12, kind)
                assert 0 <= hours < 100_000, (kind, skill)
        assert efficiency.skill_hours("overall", 0, 1000) == 0
        assert efficiency.skill_hours("mining", 2000, 1000) == 0


@pytest.fixture
def db(monkeypatch):
    m = importlib.import_module("db.models")
    eng = sa.create_engine("sqlite://")
    m.Event.metadata.create_all(eng, tables=[
        m.Event.__table__, m.EventTask.__table__, m.EventTeam.__table__,
        m.EventProgress.__table__, m.EventCompletion.__table__, m.EventEffort.__table__,
        m.EventLightningAward.__table__, m.NpcList.__table__, m.NpcEhbRate.__table__])
    s = sessionmaker(bind=eng)()
    s.add(m.Event(id=1, name="Bingo", status="active", kind="bingo", starts_at=T0, activated_at=T0))
    s.add(m.EventTeam(id=5, event_id=1, name="A"))
    s.flush()
    monkeypatch.setattr(se, "_starting_stats", lambda _s, _e, pids, _t: {
        pid: {"skills": {s: XP_99 for s in ("mining", "agility", "strength", "slayer", "hitpoints")},
              "activities": {}, "account_type": None} for pid in pids})
    yield s, m
    s.close()


def _task(s, m, tid, target="Mining", **over):
    s.add(m.EventTask(**{"id": tid, "event_id": 1, "type": "xp_target", "label": target or "Sweep",
                         "target": target, "target_value": 10 ** 6, **over}))


def _done(s, m, task, xp, guid, player=1, **over):
    row = m.EventCompletion(**{"event_id": 1, "task_id": task, "team_id": 5, "player_id": player,
                               "status": "auto", "quantity": xp, "source_type": "experience",
                               "submission_guid": guid, "created_at": T0, **over})
    s.add(row)
    s.flush()
    return row


class TestFromTheLedger:
    def _xp(self, s, players=(1, 2)):
        return {pid: {r["skill"]: r["xp"] for r in rows}
                for pid, rows in se.skill_rows_by_player(s, 1, players).items()}

    def test_sums_credited_rows_only(self, db):
        s, m = db
        _task(s, m, 10)
        _done(s, m, 10, 100, "a")
        _done(s, m, 10, 50, "b", status="confirmed")
        _done(s, m, 10, 900, "c", status="pending")
        _done(s, m, 10, 900, "d", status="revoked")
        _done(s, m, 10, 900, None, status="manual", source_type="manual")
        _done(s, m, 10, 70, "e", player=2)
        assert self._xp(s) == {1: {"mining": 150}, 2: {"mining": 70}}
        assert self._xp(s, [2]) == {2: {"mining": 70}}

    def test_shared_skill_counts_each_report_once(self, db):
        s, m = db
        _task(s, m, 10)
        _task(s, m, 11)
        _done(s, m, 10, 100, "a")
        _done(s, m, 11, 100, "a")
        _done(s, m, 11, 40, "b")  # the first task was finished by then
        assert self._xp(s) == {1: {"mining": 140}}

    @pytest.mark.parametrize("shared", [False, True])
    def test_lightning_extra_is_taken_off(self, db, shared):
        s, m = db
        _task(s, m, 10)
        if shared:
            _task(s, m, 11)
        row = _done(s, m, 10, 300, "a")
        s.add(m.EventLightningAward(round_id=1, event_id=1, task_id=10, team_id=5, player_id=1,
                                    completion_id=row.id, extra_credit=200))
        s.flush()
        assert self._xp(s) == {1: {"mining": 100}}

    def test_loot_sweep_xp_entry(self, db, monkeypatch):
        monkeypatch.setitem(sys.modules, "services.loot_sweep",
                            _load("_loot_sweep_skill_effort", "loot_sweep.py"))
        s, m = db
        _task(s, m, 10, type="loot_sweep", target=None, config=json.dumps({"groups": [
            {"name": "Skills", "items": [{"item_name": "Agility laps", "source": "xp",
                                          "skill": "agility", "per": 1000, "points": 1}]}]}))
        _done(s, m, 10, 5000, "a#m0", matched_target="Agility laps")
        assert self._xp(s) == {1: {"agility": 5000}}

    def test_frozen_once_every_task_on_the_skill_is_done(self, db):
        s, m = db
        _task(s, m, 10)
        _task(s, m, 11)
        _done(s, m, 10, 100, "a")
        s.add(m.EventProgress(event_id=1, task_id=10, team_id=5, progress=1, completed=True))
        s.flush()
        assert se.skill_rows_by_player(s, 1, [1])[1][0]["frozen"] is False
        s.add(m.EventProgress(event_id=1, task_id=11, team_id=5, progress=1, completed=True))
        s.flush()
        assert se.skill_rows_by_player(s, 1, [1])[1][0]["frozen"] is True

    def test_events_already_running_at_release_are_untouched(self, db):
        s, m = db
        _task(s, m, 10)
        _done(s, m, 10, 100, "a")
        s.query(m.Event).update({"activated_at": ee.SKILL_EFFORT_SINCE - timedelta(days=1)})
        assert se.skill_rows_by_player(s, 1, [1]) == {}

    def test_event_page_shape(self, db):
        from web_api import event_effort as page

        s, m = db
        _task(s, m, 10)
        _done(s, m, 10, 1_260_000, "a")
        out = page.effort_by_player(s, 1, [1, 2])
        assert set(out) == {1}
        me = out[1]
        assert me["ehb_hours"] == me["skill_hours"] == me["skills"][0]["hours"] > 1
        assert me["kills"] == 0 and me["bosses"] == [] and me["last_at"] == int(T0.timestamp())
        assert set(me["skills"][0]) == {"skill", "xp", "hours", "full_hours", "frozen", "last_at"}
        json.dumps(out)

        report = page.effort_report(s, 1, [{"player_id": 1}, {"player_id": 2}], now=T0)
        assert {p["player_id"]: p["never_active"] for p in report["players"]} == {1: False, 2: True}
        assert report["totals"]["skill_hours"] == me["skill_hours"]

    def test_award_waits_when_xp_cannot_be_priced(self, db, monkeypatch):
        epa = _load("_epa_skill_effort", "event_point_awards.py")
        import utils.wiseoldman as wom

        monkeypatch.setattr(wom, "get_ehb_rates_sync", lambda: {"zulrah": 46.0}, raising=False)
        s, m = db
        _task(s, m, 10)
        _done(s, m, 10, 1_260_000, "a")
        hours, known = epa._ehe_hours(s, 1, [1])
        assert known is True and hours[1] > 1

        def broken(*_a):
            raise RuntimeError("no database")

        monkeypatch.setattr(se, "skill_rows_by_player", broken)
        assert epa._ehe_hours(s, 1, [1]) == ({}, False)
