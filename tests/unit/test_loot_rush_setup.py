"""Exercise the real migration and SQL queries on a disposable event schema."""

import importlib.util
import io
import sys
from datetime import datetime
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.orm import Session

from db.models import EventLootRush, EventLootRushCredit, EventLootRushDrop

ROOT = Path(__file__).resolve().parents[2]
CONFIG = {
    "version": 1,
    "credit": "full_value",
    "ranking": "total_gp",
    "sources": {"mode": "selected", "npc_ids": [11]},
}
MIGRATION = "alembic/versions/web176a_loot_rush.py"


def load(path, name, monkeypatch):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def modules():
    # conftest stubs the services package. Restore the stubs after this module.
    with pytest.MonkeyPatch.context() as mp:
        for name in ("loot_rush", "split_credits", "loot_rush_setup"):
            setup = load(f"services/{name}.py", f"services.{name}", mp)
        yield setup, load(MIGRATION, "_lr_migration", mp)


@pytest.fixture
def db(modules):
    _, migration = modules
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        conn.exec_driver_sql("PRAGMA foreign_keys=ON")
        conn.exec_driver_sql(
            "CREATE TABLE users(user_id INTEGER PRIMARY KEY, is_superadmin BOOLEAN)"
        )
        conn.exec_driver_sql("INSERT INTO users VALUES (1,1),(2,0)")
        conn.exec_driver_sql("CREATE TABLE npc_list(npc_id INTEGER PRIMARY KEY, npc_name TEXT)")
        conn.exec_driver_sql("INSERT INTO npc_list VALUES (11,'Boss'),(12,'Boss'),(13,'Other')")
        conn.exec_driver_sql(
            "CREATE TABLE group_configurations(group_id INTEGER, config_key TEXT, config_value TEXT)"
        )
        conn.exec_driver_sql("INSERT INTO group_configurations VALUES (8,'split_gp_tracking','1')")
        conn.exec_driver_sql("""CREATE TABLE web_events(
            id INTEGER PRIMARY KEY, group_id INTEGER, status TEXT, kind TEXT, mode TEXT,
            starts_at DATETIME, ends_at DATETIME, activated_at DATETIME, ended_at DATETIME)""")
        conn.exec_driver_sql("""INSERT INTO web_events VALUES
            (5,7,'draft','loot_rush','standard','2026-01-01 00:00:00','2026-01-01 01:00:00',NULL,NULL),
            (6,8,'draft','loot_rush','standard','2026-01-01 00:00:00','2026-01-01 01:00:00',NULL,NULL)""")
        with Operations.context(MigrationContext.configure(conn)):
            migration.upgrade()
        with Session(bind=conn) as session:
            yield session
    engine.dispose()


def save(modules, db, config=CONFIG, **changes):
    params = {"actor_id": 1, "group_id": 7, "event_id": 5, "config": config}
    return modules[0].save_draft(db, **(params | changes))


def test_variants_and_update(modules, db):
    rules = save(modules, db)
    assert rules.npc_ids == {11, 12}
    assert rules.start == int(datetime(2026, 1, 1).timestamp()) and rules.end == rules.start + 3600
    assert db.get(EventLootRush, 5).config["sources"]["npc_ids"] == [11, 12]
    cfg = dict(CONFIG, competitors="team", ranking="largest_drop", sources={"mode": "all"})
    assert save(modules, db, cfg).npc_ids is None
    row = db.query(EventLootRush).one()
    assert row.config == cfg and row.updated_by == 1


def test_recorded_shares_are_clan_specific(modules, db):
    cfg = dict(CONFIG, credit="recorded_shares")
    with pytest.raises(ValueError, match="split tracking"):
        save(modules, db, cfg)
    assert save(modules, db, cfg, event_id=6, group_id=8).credit == "recorded_shares"


@pytest.mark.parametrize(
    "args", [{"actor_id": 2}, {"actor_id": 99}, {"group_id": 8}, {"event_id": 6}]
)
def test_permissions(modules, db, args):
    with pytest.raises(PermissionError):
        save(modules, db, **args)
    assert db.query(EventLootRush).count() == 0


@pytest.mark.parametrize(
    "assignment",
    [
        "kind='botw'",
        "mode='clan_vs_clan'",
        "status='active'",
        "status='past'",
        "activated_at=starts_at",
        "ended_at=ends_at",
        "ends_at=starts_at",
        "starts_at=NULL",
    ],
)
def test_locked_or_invalid_event(modules, db, assignment):
    db.execute(sa.text("UPDATE web_events SET " + assignment))
    with pytest.raises(ValueError):
        save(modules, db)


@pytest.mark.parametrize(
    "change",
    [
        {"version": True},
        {"version": 2},
        {"credit": "raid_size"},
        {"ranking": "kc"},
        {"competitors": "clan"},
        {"group_id": 7},
        {"gp": 10},
        {"sources": None},
        {"sources": {"mode": "all", "npc_ids": [11]}},
        *[
            {"sources": {"mode": "selected", "npc_ids": ids}}
            for ids in ([], [True], [0], [-1], [11, 11], ["11"], [11, 99], None, [2**31])
        ],
    ],
)
def test_invalid_config_preserves_settings(modules, db, change):
    save(modules, db)
    before = db.get(EventLootRush, 5).config
    with pytest.raises(ValueError):
        save(modules, db, CONFIG | change)
    assert db.get(EventLootRush, 5).config == before


def test_frozen(modules, db):
    save(modules, db)
    db.get(EventLootRush, 5).finalized_at = datetime(2026, 1, 2)
    db.flush()
    with pytest.raises(ValueError, match="final"):
        save(modules, db)


def test_ledger_constraints_and_cascade(modules, db):
    save(modules, db)
    save(modules, db, group_id=8, event_id=6)
    db.add(
        EventLootRushDrop(
            event_id=5, drop_id=17, revision=0, outcome="split", received_at=datetime(2026, 1, 1)
        )
    )
    db.flush()
    credit = {"event_id": 5, "drop_id": 17, "player_id": 1, "team_id": 9, "gp": 3_000_000_000}
    db.execute(sa.insert(EventLootRushCredit), [credit, dict(credit, player_id=2)])
    for bad in (credit, dict(credit, event_id=6), dict(credit, player_id=3, gp=-1)):
        with pytest.raises(sa.exc.IntegrityError), db.begin_nested():
            db.execute(sa.insert(EventLootRushCredit), bad)
    assert db.scalar(sa.select(sa.func.sum(EventLootRushCredit.gp))) == 6_000_000_000
    db.execute(sa.text("DELETE FROM web_events WHERE id=5"))
    assert db.query(EventLootRushCredit).count() == db.query(EventLootRushDrop).count() == 0
    assert db.query(EventLootRush).one().event_id == 6


def test_rollback_and_reapply(modules, db):
    save(modules, db)
    conn = db.connection()
    tables = set(sa.inspect(conn).get_table_names())
    with Operations.context(MigrationContext.configure(conn)):
        modules[1].downgrade()
        assert set(sa.inspect(conn).get_table_names()) == {
            "web_events",
            "users",
            "npc_list",
            "group_configurations",
        }
        assert conn.exec_driver_sql("SELECT count(*) FROM web_events").scalar() == 2
        modules[1].upgrade()
    assert set(sa.inspect(conn).get_table_names()) == tables
    for model in (EventLootRush, EventLootRushDrop, EventLootRushCredit):
        info = sa.inspect(conn)
        assert {c["name"] for c in info.get_columns(model.__tablename__)} == set(
            model.__table__.columns.keys()
        )
        assert {i["name"] for i in info.get_indexes(model.__tablename__)} == {
            i.name for i in model.__table__.indexes
        }


def test_mysql_ddl(modules):
    buf = io.StringIO()
    context = MigrationContext.configure(
        dialect_name="mysql", opts={"as_sql": True, "output_buffer": buf}
    )
    with Operations.context(context):
        modules[1].upgrade()
        modules[1].downgrade()
    sql = buf.getvalue()
    assert sql.count("CREATE TABLE") == sql.count("DROP TABLE") == 3
    assert "gp BIGINT" in sql and "ON DELETE CASCADE" in sql


@pytest.mark.parametrize("ranking", ["total_gp", "largest_drop"])
@pytest.mark.parametrize("competitors", ["individual", "team"])
@pytest.mark.parametrize("credit", ["full_value", "recorded_shares"])
@pytest.mark.parametrize(
    ("sources", "expected"),
    [
        ({"mode": "all"}, None),
        ({"mode": "selected", "npc_ids": [11]}, {11, 12}),
        ({"mode": "selected", "npc_ids": [13, 12]}, {11, 12, 13}),
    ],
)
def test_config_round_trip(modules, db, ranking, competitors, credit, sources, expected):
    config = dict(CONFIG, ranking=ranking, competitors=competitors, credit=credit, sources=sources)
    rules = save(modules, db, config, event_id=6, group_id=8)
    assert rules.npc_ids == expected
    assert (rules.ranking, rules.competitors, rules.credit) == (ranking, competitors, credit)
    db.expire_all()
    stored = db.get(EventLootRush, 6).config
    assert save(modules, db, stored, event_id=6, group_id=8) == rules


def test_setup_respects_caller_rollback(modules, db):
    tx = db.begin_nested()
    save(modules, db)
    tx.rollback()
    assert db.get(EventLootRush, 5) is None


@pytest.fixture
def pilot(modules, db, monkeypatch):
    from types import SimpleNamespace

    load("utils/event_window.py", "utils.event_window", monkeypatch)
    runtime = load("services/loot_rush_runtime.py", "services.loot_rush_runtime", monkeypatch)
    save(
        modules,
        db,
        dict(CONFIG, credit="recorded_shares", competitors="team", ranking="largest_drop"),
        group_id=8,
        event_id=6,
    )
    schema = """
    UPDATE web_events SET status='active' WHERE id=6;
    CREATE TABLE web_event_team_members(event_id INTEGER,player_id INTEGER,team_id INTEGER,joined_at DATETIME);
    CREATE TABLE web_event_teams(event_id INTEGER,id INTEGER,name TEXT);
    CREATE TABLE players(player_id INTEGER,player_name TEXT);
    CREATE TABLE drops(drop_id INTEGER PRIMARY KEY,player_id INTEGER,npc_id INTEGER,value BIGINT,
      quantity INTEGER,date_added DATETIME,source TEXT,hidden BOOLEAN DEFAULT 0);
    CREATE TABLE drop_splits(group_id INTEGER,drop_id INTEGER,player_id INTEGER,split_value BIGINT);
    CREATE TABLE drop_group_moderation(group_id INTEGER,drop_id INTEGER,status TEXT);
    CREATE TABLE web_event_windows(event_id INTEGER,starts_at DATETIME,ends_at DATETIME);
    CREATE TABLE audit_log(id INTEGER PRIMARY KEY, actor_user_id INTEGER, group_id INTEGER,
      event_id INTEGER,action TEXT,target TEXT,before TEXT,after TEXT,created_at DATETIME);
    INSERT INTO web_event_teams VALUES (6,10,'Red'),(6,20,'Blue');
    INSERT INTO players VALUES (1,'One'),(2,'Two'),(3,'Three');
    INSERT INTO web_event_team_members VALUES (6,1,10,'2026-01-01 00:00:00'),
      (6,2,10,'2026-01-01 00:00:00'),(6,3,20,'2026-01-01 00:02:00');
    INSERT INTO drops VALUES (100,1,12,500,2,'2026-01-01 00:05:00',NULL,0)
    """
    for sql in schema.split(";"):
        db.execute(sa.text(sql))
    ev = SimpleNamespace(
        id=6,
        group_id=8,
        kind="loot_rush",
        status="active",
        mode="standard",
        starts_at=datetime(2026, 1, 1),
        ends_at=datetime(2026, 1, 1, 1),
        activated_at=None,
        submission_policy="confirm_non_api",
        requires_confirmation=False,
        schedule_config=None,
    )
    return runtime, ev, ev.ends_at


def test_replay_late_splits_and_freeze(pilot, db):
    r, e, t = pilot
    r.validate_activation(db, e)
    db.execute(sa.text("INSERT INTO drop_splits VALUES (7,100,2,500)"))
    first = r.refresh(db, e, t)
    assert first["pending_count"] == 1 and not r.placements(db, e, 5)
    with pytest.raises(ValueError, match="pending"):
        r.refresh(db, e, t, final=True)
    assert not db.get(EventLootRush, 6).finalized_at
    db.execute(sa.text("INSERT INTO drop_splits VALUES (8,100,2,250),(8,100,3,250)"))
    live = r.refresh(db, e, t)
    assert [v["gp"] for v in live["standings"]] == ["500", "250"]
    assert r.refresh(db, e, t) == live and db.get(EventLootRushDrop, (6, 100)).revision == 2
    db.execute(sa.text("UPDATE web_event_team_members SET team_id=20 WHERE player_id=2"))
    assert r.refresh(db, e, t) == live
    frozen = r.refresh(db, e, t, final=True)
    e.status = "past"
    db.execute(sa.text("DELETE FROM drops"))
    assert r.standings(db, e) == frozen and r.placements(db, e, 5)[0]["score_text"] == "500 GP"
    with pytest.raises(ValueError):
        r.refresh(db, e, t)
    assert "drop_id" not in str(frozen)


def test_outside_looter_and_moderation(pilot, db):
    r, e, t = pilot
    db.execute(sa.text("UPDATE drops SET player_id=99"))
    db.execute(sa.text("INSERT INTO drop_splits VALUES (8,100,3,333),(7,100,1,500)"))
    assert r.refresh(db, e, t)["standings"][0]["name"] == "Blue"
    assert db.query(EventLootRushCredit).one().gp == 333
    db.execute(
        sa.text("INSERT INTO drop_group_moderation VALUES (7,100,'excluded'),(8,100,'pending')")
    )
    assert r.refresh(db, e, t)["pending_count"] == 1
    db.execute(sa.text("UPDATE drop_group_moderation SET status='approved' WHERE group_id=8"))
    assert r.refresh(db, e, t)["standings"][0]["gp"] == "333"
    db.execute(sa.text("DELETE FROM drop_splits"))
    assert r.refresh(db, e, t)["pending_count"] == 0
    assert not db.query(EventLootRushCredit).count()


def test_solo_and_rebuild(pilot, db):
    r, e, t = pilot
    r.record_solo(db, 6, 2, 100)
    assert r.refresh(db, e, t)["pending_count"] == 1
    r.record_solo(db, 6, 1, 100)
    r.record_solo(db, 6, 1, 100)
    assert r.refresh(db, e, t)["standings"][0]["gp"] == "1000"
    db.execute(sa.text("UPDATE drops SET hidden=1"))
    assert r.refresh(db, e, t)["standings"][0]["rank"] is None
    db.execute(sa.text("UPDATE drops SET hidden=0,value=5000000000000001"))
    assert r.refresh(db, e, t)["standings"][0]["gp"] == "10000000000000002"
    db.execute(sa.text("DELETE FROM drops"))
    r.refresh(db, e, t)
    assert not db.query(EventLootRushCredit).count()


@pytest.mark.parametrize(
    "shares",
    [
        "(8,100,2,600)",
        "(8,100,1,300)",
        "(8,100,2,300),(8,100,2,300)",
        "(8,100,2,-1)",
        "(8,100,2,200),(8,100,3,300)",
    ],
)
def test_bad_shares(pilot, db, shares):
    r, e, t = pilot
    db.execute(sa.text("INSERT INTO drop_splits VALUES " + shares))
    assert r.refresh(db, e, t)["pending_count"] == 1 and not db.query(EventLootRushCredit).count()


def test_review_guard(pilot, db):
    r, e, t = pilot
    db.execute(sa.text("UPDATE drops SET source='manual'"))
    r.refresh(db, e, t)
    with pytest.raises(PermissionError):
        r.review_queue(db, e, 2)
    assert r.review_queue(db, e, 1) == [{"drop_id": 100, "revision": 1, "reason": "confirmation"}]
    body = {"drop_id": 100, "revision": 1, "decision": "solo"}
    with pytest.raises(PermissionError):
        r.review(db, e, 2, body, t)
    with pytest.raises(ValueError):
        r.review(db, e, 1, dict(body, gp=123), t)
    assert r.review(db, e, 1, body, t)["pending_count"] == 0
    assert db.scalar(sa.text("SELECT actor_user_id FROM audit_log")) == 1
    with pytest.raises(ValueError):
        r.review(db, e, 1, body, t)
    db.execute(sa.text("UPDATE drops SET value=600"))
    assert r.refresh(db, e, t)["pending_count"] == 1
    e.submission_policy = "api_only"
    assert r.refresh(db, e, t)["pending_count"] == 0 and not r.placements(db, e, 5)


def test_windows_and_join_cutoff(pilot, db):
    r, e, t = pilot
    row = db.get(EventLootRush, 6)
    row.config = dict(row.config, credit="full_value", ranking="total_gp", competitors="individual")
    db.flush()
    db.execute(
        sa.text("""INSERT INTO drops VALUES
    (101,1,11,50,1,'2026-01-01 00:00:00.000000',NULL,0),
    (102,1,11,70,1,'2026-01-01 01:00:00.000000',NULL,0),
    (103,3,11,90,1,'2026-01-01 00:01:00',NULL,0),
    (104,1,13,80,1,'2026-01-01 00:03:00',NULL,0)""")
    )
    assert r.refresh(db, e, t)["standings"][0]["gp"] == "1050"
    e.schedule_config = "{}"
    db.execute(
        sa.text(
            "INSERT INTO web_event_windows VALUES(6,'2026-01-01 00:00:00','2026-01-01 00:05:00')"
        )
    )
    assert r.refresh(db, e, t)["standings"][0]["gp"] == "50"


def test_observed_departure_and_tracking_disabled(pilot, db):
    r, e, t = pilot
    r.record_solo(db, 6, 1, 100)
    r.refresh(db, e, datetime(2026, 1, 1, 0, 10))
    db.execute(sa.text("DELETE FROM web_event_team_members WHERE player_id=1"))
    r.refresh(db, e, datetime(2026, 1, 1, 0, 15))
    db.execute(sa.text("INSERT INTO drops VALUES (105,1,12,9000,2,'2026-01-01 00:30:00',NULL,0)"))
    r.record_solo(db, 6, 1, 105)
    assert r.refresh(db, e, t)["standings"][0]["gp"] == "1000"
    db.execute(sa.text("DELETE FROM group_configurations"))
    with pytest.raises(ValueError):
        r.validate_activation(db, e)
    assert r.refresh(db, e, t)["pending_count"] == 1


def test_early_close_and_no_auto_awards(pilot, db, monkeypatch):
    r, e, _t = pilot
    awards = load("services/event_point_awards.py", "_lr_awards", monkeypatch)
    assert awards.award_auto(None, e) == []
    early = datetime(2026, 1, 1, 0, 3)
    result = r.refresh(db, e, early, final=True)
    assert result["ends_at"] == int(early.timestamp()) and not result["pending_count"]
    assert all(v["rank"] is None for v in result["standings"])
