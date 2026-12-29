"""Lightning rounds (suggestion #306): the rules, and what they do to scores in
the real event engine for every event kind (real models, in-memory SQLite)."""
import importlib.util
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import db.models as M

_ROOT = Path(__file__).resolve().parents[2]
NOW = datetime.now().replace(microsecond=0)
_MODULES = ("event_lightning", "event_notifications", "competition", "loot_sweep", "event_partial_points",
            "conquest", "conquest_engine", "boardgame_engine", "event_engine")


@pytest.fixture
def svc(monkeypatch):
    pkg, out = sys.modules["services"], {}
    for name in _MODULES:
        spec = importlib.util.spec_from_file_location(f"services.{name}", _ROOT / "services" / f"{name}.py")
        mod = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, f"services.{name}", mod)
        monkeypatch.setattr(pkg, name, mod, raising=False)
        spec.loader.exec_module(mod)
        out[name] = mod
    engine = out["event_engine"]
    out["messages"], out["frames"] = [], []
    monkeypatch.setattr(engine, "_enqueue_notification",
                        lambda s, t, e, p, d: out["messages"].append((t, d)))
    monkeypatch.setattr(engine, "_publish", lambda eid, f: out["frames"].append(f))
    monkeypatch.setattr(engine, "is_event_ended", lambda *_a: False)
    monkeypatch.setattr(engine, "_apply_effort", lambda *_a, **_k: None)
    monkeypatch.setattr(engine, "_kc_dedupe", lambda *_a, **_k: True)
    return SimpleNamespace(**out)


@pytest.fixture
def s():
    eng = sa.create_engine("sqlite://", poolclass=StaticPool,
                           connect_args={"check_same_thread": False})
    names = [n for n in M.Event.metadata.tables if n.startswith("web_event") or n.startswith("web_conquest")]
    for n in names:
        try:
            M.Event.metadata.tables[n].create(eng)
        except Exception:
            pass  # a table none of these tests reads
    cols = ", ".join(c.name for c in M.Player.__table__.columns if c.name != "player_id")
    with eng.begin() as conn:  # the real model has MySQL-only columns
        conn.execute(sa.text(f"CREATE TABLE players (player_id INTEGER PRIMARY KEY, {cols})"))
        conn.execute(sa.text("INSERT INTO players (player_id, player_name) VALUES (1, 'Zed')"))
    sess = sessionmaker(bind=eng)()
    yield sess
    sess.close()


def _event(s, kind="standard", **over):
    ev = M.Event(name="E", status="active", kind=kind, starts_at=NOW - timedelta(days=1),
                 activated_at=NOW - timedelta(days=1), ends_at=NOW + timedelta(days=1), **over)
    s.add(ev)
    s.flush()
    teams = [M.EventTeam(event_id=ev.id, name=n, score=0) for n in ("Reds", "Blues")]
    s.add_all(teams)
    s.flush()
    return ev, *teams


def _task(s, ev, type_="kc_target", target="Callisto", need=10, points=10, **over):
    t = M.EventTask(event_id=ev.id, type=type_, label=f"{need} {target}", target=target,
                    target_value=need, points=points, **over)
    s.add(t)
    s.flush()
    return t


def _round(s, ev, *, start=-60, end=60, credit=1, points=1, first=0, tasks=(), targets=(), **over):
    r = M.EventLightningRound(
        event_id=ev.id, title="Double Callisto", starts_at=NOW + timedelta(minutes=start),
        ends_at=NOW + timedelta(minutes=end), credit_multiplier=credit, points_multiplier=points,
        first_points=first, scope=json.dumps({"task_ids": list(tasks), "targets": list(targets)}), **over)
    s.add(r)
    s.flush()
    return r


def _submit(svc, s, ev, task, team, *, kind="drop", at=NOW, guid=None, player=1, qty=1,
            target=None, npc=None, item=None, **data):
    """One matched submission through the engine's real record + apply path."""
    e = svc.event_engine
    event = e._attach_lightning(s, e._event_to_dict(ev))
    env = {"kind": kind, "guid": guid or f"g{_submit.n}", "ts": int(at.timestamp()),
           "used_api": True, "player_name": "Zed",
           "data": {"npc_name": npc, "item_name": item, **data}}
    _submit.n += 1
    out = e.record_match(s, MagicMock(), event, e._task_to_dict(task), team.id, player, qty, env,
                         cells=[], matched_target=target, matched_npc=npc)
    s.flush()
    return out


_submit.n = 0


def _last(s):
    return s.query(M.EventCompletion).filter(M.EventCompletion.source_type != "lightning") \
        .order_by(M.EventCompletion.id.desc()).first()


def _revoke(svc, s, completion):
    completion.status = "revoked"
    s.flush()
    return svc.event_engine.revoke_ledger_row(s, completion)


def _score(s, team):
    s.flush()
    s.refresh(team)
    return team.score


# ── rules ────────────────────────────────────────────────────────────────────
class TestRules:
    def _clean(self, svc, kind="standard", ranking=None, **over):
        body = {"title": "  Go ", "points_multiplier": 3, **over}
        return svc.event_lightning.clean_round(body, kind=kind, task_ids=[1, 2], ranking_mode=ranking)

    def test_clean(self, svc):
        out = self._clean(svc, scope={"task_ids": [2, 2], "targets": [
            {"type": "npc", "id": 6503, "name": "Callisto"}]})
        assert out["title"] == "Go" and out["points_multiplier"] == 3 and out["first_points"] == 0
        assert out["scope"]["task_ids"] == [2] and out["scope"]["targets"][0]["name"] == "Callisto"

    @pytest.mark.parametrize("over", [
        {"title": " "}, {"points_multiplier": 1}, {"points_multiplier": 11}, {"points_multiplier": 2.5},
        {"first_points": -1}, {"scope": {"task_ids": [9]}}, {"scope": {"targets": [{"type": "x", "name": "y"}]}},
        {"scope": "x"}])
    def test_refuses(self, svc, over):
        with pytest.raises(svc.event_lightning.LightningError):
            self._clean(svc, **over)

    def test_each_kind_offers_only_what_it_can_pay(self, svc):
        el = svc.event_lightning
        for kind in ("standard", "bingo", "board_game", "loot_sweep", "conquest"):
            assert len(el.effects_for(kind)) == 3, kind
        assert el.effects_for("loot_rush") == ("points_multiplier",)
        assert el.effects_for("luck_ladder") == ()
        with pytest.raises(el.LightningError):
            self._clean(svc, kind="luck_ladder")
        assert el.effects_for("botw", "gained") == ("credit_multiplier",)
        assert len(el.effects_for("sotw", "points")) == 3
        with pytest.raises(el.LightningError):
            self._clean(svc, kind="botw", ranking="gained")

    def test_dates(self, svc):
        el, day = svc.event_lightning, timedelta(days=1)
        el.check_dates(NOW, NOW + timedelta(hours=1), event_start=NOW - day, event_end=NOW + day)
        for a, b in ((NOW, NOW + timedelta(minutes=1)), (NOW - 2 * day, NOW), (NOW, NOW + 2 * day)):
            with pytest.raises(el.LightningError):
                el.check_dates(a, b, event_start=NOW - day, event_end=NOW + day)

    def test_only_started_rounds_are_visible_to_players(self, svc):
        rows = [SimpleNamespace(starts_at=NOW + timedelta(minutes=a), ends_at=NOW + timedelta(minutes=b))
                for a, b in ((-90, -30), (-10, 10), (30, 60))]
        see = svc.event_lightning.visible_rounds
        assert see(rows, NOW, organiser=False) == rows[:2] and see(rows, NOW, organiser=True) == rows


# ── task lists and bingo ─────────────────────────────────────────────────────
class TestTasks:
    def test_double_kills_only_at_that_boss_and_only_in_the_round(self, svc, s):
        ev, red, _b = _event(s)
        task = _task(s, ev, need=100)
        _round(s, ev, credit=2, targets=[{"type": "npc", "id": 1, "name": "Callisto"}])
        assert _submit(svc, s, ev, task, red, npc="Callisto")["progress"] == 2
        assert _submit(svc, s, ev, task, red, npc="Vet'ion")["progress"] == 3
        early = NOW - timedelta(hours=3)
        assert _submit(svc, s, ev, task, red, npc="Callisto", at=early)["progress"] == 4
        # Gains read from Wise Old Man can cover hours before the round.
        assert _submit(svc, s, ev, task, red, npc="Callisto", source="wom")["progress"] == 5

    def test_revoking_a_doubled_kill_takes_both_back(self, svc, s):
        ev, red, _b = _event(s)
        task = _task(s, ev, need=100)
        _round(s, ev, credit=2)
        _submit(svc, s, ev, task, red, npc="Callisto")
        assert _revoke(svc, s, _last(s))["progress"] == 0

    def test_triple_points_and_first_team_bonus(self, svc, s):
        ev, red, blue = _event(s)
        task = _task(s, ev, need=1, points=10)
        rnd = _round(s, ev, points=3, first=50)
        out = _submit(svc, s, ev, task, red)
        assert out["points"] == 80 and _score(s, red) == 80        # 10 x3 + 50
        _submit(svc, s, ev, task, blue)
        assert _score(s, blue) == 30                                # second gets no first bonus
        assert rnd.winner_team_id == red.id
        won = [d for t, d in svc.messages if t == "event_lightning"]
        assert len(won) == 1 and won[0]["team_name"] == "Reds"
        done = [d for t, d in svc.messages if t == "event_completion"]
        assert "3x points" in done[0]["note"] and "+50" in done[0]["note"]

    def test_revoke_takes_back_exactly_what_was_given_and_reopens_the_bonus(self, svc, s):
        ev, red, blue = _event(s)
        task = _task(s, ev, need=1, points=10)
        rnd = _round(s, ev, points=3, first=50)
        _submit(svc, s, ev, task, red)
        row = _last(s)
        _revoke(svc, s, row)
        assert _score(s, red) == 0 and rnd.winner_team_id is None
        _submit(svc, s, ev, task, blue)
        assert _score(s, blue) == 80
        # An admin putting the revoked row back: multiplier again, not the bonus.
        row.status = "confirmed"
        s.flush()
        svc.event_engine.apply_completion(s, row)
        assert _score(s, red) == 30

    def test_a_late_approval_still_gets_its_round(self, svc, s):
        ev, red, _b = _event(s)
        task = _task(s, ev, need=1, points=10, requires_confirmation=True)
        rnd = _round(s, ev, points=2)
        assert _submit(svc, s, ev, task, red)["kind"] == "pending" and _score(s, red) == 0
        rnd.ends_at = NOW - timedelta(minutes=1)
        row = _last(s)
        row.status = "confirmed"
        s.flush()
        svc.event_engine.apply_completion(s, row)
        assert _score(s, red) == 20

    def test_overlapping_rounds_do_not_stack(self, svc, s):
        ev, red, _b = _event(s)
        task = _task(s, ev, need=1, points=10)
        _round(s, ev, points=2)
        _round(s, ev, points=3)
        _submit(svc, s, ev, task, red)
        assert _score(s, red) == 30

    def test_a_personal_best_is_never_two(self, svc, s):
        ev, red, _b = _event(s)
        task = _task(s, ev, "pb_target", "Zulrah", need=60)
        _round(s, ev, credit=2, points=2)
        _submit(svc, s, ev, task, red, kind="pb", target="Zulrah", npc="Zulrah")
        assert _last(s).quantity == 1

    def test_scoped_to_one_task(self, svc, s):
        ev, red, _b = _event(s)
        a, b = _task(s, ev, need=1), _task(s, ev, need=1)
        _round(s, ev, points=2, tasks=[a.id])
        _submit(svc, s, ev, a, red)
        _submit(svc, s, ev, b, red)
        assert _score(s, red) == 30

    def test_repeatable_laps_and_losing_one(self, svc, s):
        ev, red, _b = _event(s)
        task = _task(s, ev, need=10, points=10, config=json.dumps({"repeatable": True}))
        _round(s, ev, points=2)
        _submit(svc, s, ev, task, red, qty=25)                      # two laps
        assert _score(s, red) == 40
        _submit(svc, s, ev, task, red, qty=5)                       # third lap
        assert _score(s, red) == 60
        _revoke(svc, s, _last(s))
        assert _score(s, red) == 40

    def test_live_points_edit_scales_the_bonus(self, svc, s):
        ev, red, _b = _event(s)
        task = _task(s, ev, need=1, points=10)
        _round(s, ev, points=3)
        _submit(svc, s, ev, task, red)
        task.points = 20
        s.flush()
        svc.event_engine.recompute_task_rollups(s, ev, task, old_points=10)
        assert _score(s, red) == 60

    def test_bingo_bonus_unwind_leaves_the_round_alone(self, svc, s):
        ev, red, _b = _event(s, has_bingo=True)
        task = _task(s, ev, need=1, points=10)
        _round(s, ev, points=3)
        _submit(svc, s, ev, task, red)
        svc.event_engine._unwind_bonuses(s, svc.event_engine._event_to_dict(ev), red.id)
        assert _score(s, red) == 30

    def test_player_shares_include_the_bonus(self, svc, s):
        ev, red, _b = _event(s)
        task = _task(s, ev, need=1, points=10)
        _round(s, ev, points=3)
        _submit(svc, s, ev, task, red)
        assert sum(p.points for p in s.query(M.EventPlayerPoints).all()) == 30

    def test_no_rounds_no_awards(self, svc, s):
        ev, red, _b = _event(s)
        _submit(svc, s, ev, _task(s, ev, need=1), red)
        assert _score(s, red) == 10 and s.query(M.EventLightningAward).count() == 0


# ── the other kinds ──────────────────────────────────────────────────────────
SWEEP = {"kind": "loot_sweep", "decay_percent": 20, "set_bonus_points": 0, "groups": [{
    "label": "Kree", "npcs": ["Kree'arra"], "bonus_points": 0,
    "items": [{"item_name": "Armadyl helmet", "points": 1, "max_awards": 5}]}]}


class TestLootSweep:
    def test_points_first_and_revoke(self, svc, s):
        ev, red, _b = _event(s, "loot_sweep")
        task = _task(s, ev, "loot_sweep", None, need=1, points=0, config=json.dumps(SWEEP))
        hit = dict(target="Armadyl helmet", npc="Kree'arra", item="Armadyl helmet")
        _submit(svc, s, ev, task, red, at=NOW - timedelta(hours=3), **hit)
        assert _score(s, red) == 1
        _round(s, ev, points=3, first=5)
        _submit(svc, s, ev, task, red, **hit)                      # 0.8 x3 + 5
        assert _score(s, red) == pytest.approx(8.4)
        progress = s.query(M.EventProgress).one()
        assert float(progress.progress) == pytest.approx(1.8)      # stays the pure ledger total
        _submit(svc, s, ev, task, red, **hit)                      # 0.6 x3
        assert _score(s, red) == pytest.approx(10.2)
        first = s.query(M.EventLightningAward).order_by(M.EventLightningAward.id).first()
        _revoke(svc, s, s.get(M.EventCompletion, first.completion_id))
        # Left: 1 + 0.8 from the ledger, 1.2 from the other row's round.
        assert _score(s, red) == pytest.approx(3.0)

    def test_double_drops_are_two_receipts(self, svc, s):
        ev, red, _b = _event(s, "loot_sweep")
        task = _task(s, ev, "loot_sweep", None, need=1, points=0, config=json.dumps(SWEEP))
        _round(s, ev, credit=2)
        _submit(svc, s, ev, task, red, target="Armadyl helmet", npc="Kree'arra", item="Armadyl helmet")
        assert _score(s, red) == pytest.approx(1.8)


def _race(s, ranking, fmt="individual"):
    ev, red, blue = _event(s, "botw")
    cfg = {"kind": "competition", "metric_kind": "boss", "npcs": ["Callisto"], "format": fmt,
           "ranking": {"mode": ranking, "gained_per_point": 1}, "bonus_rules": []}
    return ev, red, blue, _task(s, ev, "competition", None, need=1, points=0, config=json.dumps(cfg))


class TestCompetition:
    def test_double_kills_when_ranked_by_gains(self, svc, s):
        ev, red, _b, task = _race(s, "gained")
        _round(s, ev, credit=2)
        _submit(svc, s, ev, task, red, target="Callisto", npc="Callisto", qty=3)
        assert _score(s, red) == 6

    def test_points_go_through_the_ledger_and_back(self, svc, s):
        ev, red, _b, task = _race(s, "points")
        _round(s, ev, points=3, first=20)
        _submit(svc, s, ev, task, red, target="Callisto", npc="Callisto", qty=5)
        assert _score(s, red) == 35                                 # 5 x3 + 20
        # The standings every page shows are a fold of the ledger: same number.
        rows = s.query(M.EventCompletion).filter_by(status="auto").all()
        comp = svc.competition
        cfg = comp.CompetitionConfig(json.loads(task.config))
        entry = comp.fold_rows(rows, cfg)[1]
        assert comp.player_points(entry, cfg) == 35 and entry["gained"] == 5
        _revoke(svc, s, _last(s))
        assert _score(s, red) == 0


def test_board_game_pays_coins(svc, s, monkeypatch):
    ev, red, _b = _event(s, "board_game")
    task = _task(s, ev, need=1, points=10)
    _round(s, ev, points=3, first=25)
    calls = []
    monkeypatch.setattr(svc.boardgame_engine, "handle_board_completion",
                        lambda *a, **k: calls.append(k))
    _submit(svc, s, ev, task, red)
    assert calls == [{"coin_multiplier": 3, "coin_bonus": 25}]
    assert _score(s, red) == 30                                     # coins are not points


def test_conquest_troops_first_bonus_and_revoke(svc, s):
    ev, red, _b = _event(s, "conquest")
    s.add(M.ConquestMap(event_id=ev.id, settings="{}", revision=0, seeded_at=NOW))
    tile = M.ConquestTile(event_id=ev.id, idx=0, label="Callisto", x=.5, y=.5)
    s.add(tile)
    task = _task(s, ev, need=10, points=0)
    s.flush()
    s.add(M.ConquestRule(event_id=ev.id, tile_id=tile.id, task_id=task.id, troops=1))
    _round(s, ev, points=3, first=7)
    out = _submit(svc, s, ev, task, red, npc="Callisto", qty=10)
    assert out["troops"] == 3
    assert svc.conquest_engine.compute_standings(s, ev)[red.id].score >= 7
    before = svc.conquest_engine.compute_standings(s, ev)[red.id].score
    assert _revoke(svc, s, _last(s))["troop_debt"] == 3
    assert svc.conquest_engine.compute_standings(s, ev)[red.id].score == pytest.approx(before - 7, abs=.05)


def test_loot_rush_multiplier(svc, s):
    ev, *_ = _event(s, "loot_rush")
    _round(s, ev, points=3, targets=[{"type": "npc", "id": 6503, "name": "Callisto"}])
    el = svc.event_lightning
    rounds = el.load_snapshots(s, [ev.id])[ev.id]
    assert el.loot_multiplier(rounds, NOW, 6503, 1) == 3
    assert el.loot_multiplier(rounds, NOW, 1, 1) == 1
    assert el.loot_multiplier(rounds, NOW + timedelta(hours=2), 6503, 1) == 1


# ── announcements, templates, deleted tasks ──────────────────────────────────
def test_announced_once_and_never_early(svc, s, monkeypatch):
    monkeypatch.setitem(sys.modules, "services.event_lifecycle",
                        SimpleNamespace(_representative_player_id=lambda *_a: 1))
    ev, *_ = _event(s)
    task = _task(s, ev)
    _round(s, ev, credit=2, tasks=[task.id])
    _round(s, ev, points=2, start=30, end=60)
    el = svc.event_lightning
    assert el.announce_started(s, ev, NOW) == 1 and el.announce_started(s, ev, NOW) == 0
    (_t, data), = svc.messages
    text = el.compose(data)
    assert "x2" in text["detail"] and "10 Callisto" in text["detail"]
    ev.tasks_visibility = "admins"
    assert el._scope_line(s, svc.event_engine._event_to_dict(ev), s.query(M.EventLightningRound).first()) is None


def test_template_round_trip_moves_the_dates(svc, s):
    ev, *_ = _event(s)
    a, b = _task(s, ev), _task(s, ev)
    _round(s, ev, credit=2, tasks=[a.id])
    _round(s, ev, points=2, tasks=[b.id])
    el = svc.event_lightning
    specs = json.loads(json.dumps(el.to_template(s, ev, {a.id: 0, b.id: 1})))
    new = M.Event(name="N", status="draft", kind="standard", starts_at=NOW + timedelta(days=7),
                  ends_at=NOW + timedelta(days=9))
    s.add(new)
    s.flush()
    # Task 1 didn't survive, so the round about it doesn't either.
    assert el.from_template(s, new, specs, {0: 77}) == 1
    got = s.query(M.EventLightningRound).filter_by(event_id=new.id).one()
    assert el.scope_of(got)["task_ids"] == [77] and got.announced_at is None
    assert got.starts_at - new.starts_at == timedelta(hours=23)


def test_deleting_a_task_never_widens_a_round(svc, s):
    ev, red, _b = _event(s)
    a, b = _task(s, ev, need=1), _task(s, ev, need=1)
    only = _round(s, ev, points=3, tasks=[a.id])
    both = _round(s, ev, points=2, tasks=[a.id, b.id])
    _submit(svc, s, ev, a, red)
    assert svc.event_lightning.drop_task(s, ev.id, a.id) == {red.id: 20}
    ids = {r.id for r in s.query(M.EventLightningRound).all()}
    assert ids == {both.id} and only.id not in ids
    assert svc.event_lightning.scope_of(both)["task_ids"] == [b.id]


# ── the API ──────────────────────────────────────────────────────────────────
@pytest.fixture
def api(svc, s, monkeypatch):
    """The real routes over the test database, as organiser or player."""
    import asyncio

    import web_api
    from web_api.routes import event_lightning as r

    state = SimpleNamespace(organiser=True, tasks=True)
    monkeypatch.setitem(sys.modules, "services.event_lifecycle",
                        SimpleNamespace(_representative_player_id=lambda *_a: 1))
    M.AuditLog.__table__.create(s.get_bind())

    class _Ctx:
        def __enter__(self):
            return s

        def __exit__(self, *_a):
            return False

    def _gate(*_a):
        if not state.organiser:
            r.abort_problem(403, "No", "No.")
    for name, value in {
        "db_session": _Ctx, "current_user_id": lambda: 0, "optional_user_id": lambda: 0,
        "_bump": lambda *_a: None, "_is_restricted": lambda _ev: False,
        "_load_event_or_404": lambda sess, eid: sess.get(M.Event, eid),
        "_is_event_admin": lambda *_a: state.organiser, "_assert_event_admin": _gate,
        "_tasks_visible": lambda *_a: state.tasks,
        "EventTask": M.EventTask, "EventTeam": M.EventTeam, "Player": M.Player,
    }.items():
        monkeypatch.setattr(r, name, value)

    def call(method, ev, path="", body=None):
        async def _go():
            client = web_api.create_app().test_client()
            resp = await getattr(client, method)(
                f"/api/v1/events/{ev.id}/lightning{path}", **({"json": body} if body is not None else {}))
            return resp.status_code, await resp.get_json()
        return asyncio.new_event_loop().run_until_complete(_go())
    state.call = call
    return state


def _ts(minutes):
    return int((NOW + timedelta(minutes=minutes)).timestamp())


class TestApi:
    BODY = {"title": "Double Callisto", "credit_multiplier": 2}

    def test_upcoming_rounds_are_only_sent_to_organisers(self, api, s):
        ev, *_ = _event(s)
        task = _task(s, ev)
        status, out = api.call("post", ev, body={
            **self.BODY, "starts_at": _ts(60), "ends_at": _ts(120), "scope": {"task_ids": [task.id]}})
        assert status == 200 and out["rounds"][0]["status"] == "upcoming"
        api.organiser = False
        status, out = api.call("get", ev)
        # Nothing about it: not the title, the time, or that there is one ahead.
        assert status == 200 and out["rounds"] == [] and out["surprise_rounds"] is True
        assert "Callisto" not in json.dumps(out)
        assert api.call("post", ev, body=self.BODY)[0] == 403

    def test_start_now_announces_and_end_stops_it(self, api, s, svc):
        ev, *_ = _event(s)
        status, out = api.call("post", ev, body={**self.BODY, "start_now": True, "ends_at": _ts(60)})
        assert status == 200 and out["rounds"][0]["status"] == "active"
        assert [t for t, _d in svc.messages] == ["event_lightning"]
        rid = out["rounds"][0]["id"]
        assert api.call("delete", ev, f"/{rid}")[0] == 409
        assert api.call("patch", ev, f"/{rid}", {"title": "x", "ends_at": _ts(90)})[1]["rounds"][0]["title"] \
            == "Double Callisto"                       # a running round only moves its end
        status, out = api.call("post", ev, f"/{rid}/end")
        assert status == 200 and out["rounds"][0]["status"] == "ended"

    def test_starting_a_planned_round_keeps_its_length(self, api, s):
        ev, *_ = _event(s)
        _s, out = api.call("post", ev, body={**self.BODY, "starts_at": _ts(300), "ends_at": _ts(360)})
        status, out = api.call("post", ev, f"/{out['rounds'][0]['id']}/start")
        got = out["rounds"][0]
        assert status == 200 and got["status"] == "active" and got["ends_at"] - got["starts_at"] == 3600

    def test_edit_and_delete_a_planned_round(self, api, s):
        ev, *_ = _event(s)
        _s, out = api.call("post", ev, body={**self.BODY, "starts_at": _ts(60), "ends_at": _ts(120)})
        rid = out["rounds"][0]["id"]
        _s, out = api.call("patch", ev, f"/{rid}", {"points_multiplier": 3})
        assert (out["rounds"][0]["points_multiplier"], out["rounds"][0]["credit_multiplier"]) == (3, 2)
        assert api.call("delete", ev, f"/{rid}")[1]["rounds"] == []

    @pytest.mark.parametrize("body", [
        {"starts_at": -5, "ends_at": 60}, {"starts_at": 60, "ends_at": 61}, {"starts_at": 60, "ends_at": 5000},
        {"ends_at": 60}])
    def test_bad_dates(self, api, s, body):
        ev, *_ = _event(s)
        assert api.call("post", ev, body={**self.BODY, **{k: _ts(v) for k, v in body.items()}})[0] == 422

    def test_not_for_drafts_or_finished_events(self, api, s):
        ev, *_ = _event(s)
        ev.status = "draft"
        assert api.call("post", ev, body={**self.BODY, "start_now": True, "ends_at": _ts(60)})[0] == 409
        ev.status = "past"
        assert api.call("post", ev, body={**self.BODY, "starts_at": _ts(60), "ends_at": _ts(120)})[0] == 409

    def test_hidden_task_names_stay_hidden(self, api, s):
        ev, *_ = _event(s)
        task = _task(s, ev)
        _round(s, ev, credit=2, tasks=[task.id])
        api.organiser = api.tasks = False
        got = api.call("get", ev)[1]["rounds"][0]
        assert got["task_ids"] == [] and got["task_labels"] == []
