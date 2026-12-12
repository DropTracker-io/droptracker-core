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


@pytest.mark.parametrize("args", [{"group_id": 8}, {"event_id": 6}])
def test_wrong_group_or_event(modules, db, args):
    with pytest.raises(PermissionError):
        save(modules, db, **args)
    assert db.query(EventLootRush).count() == 0


@pytest.mark.parametrize("actor", [0, -3, 2])
def test_any_integer_actor_is_recorded(modules, db, actor):
    # User 0 is a real account and IDs also run negative; the route authorizes.
    save(modules, db, actor_id=actor)
    assert db.get(EventLootRush, 5).updated_by == actor


@pytest.mark.parametrize("actor", [None, "1", 1.0, True])
def test_non_integer_actor_rejected(modules, db, actor):
    with pytest.raises(ValueError):
        save(modules, db, actor_id=actor)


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


def test_undated_draft_can_save_rules(modules, db):
    db.execute(sa.text("UPDATE web_events SET starts_at=NULL, ends_at=NULL"))
    assert save(modules, db).npc_ids == {11, 12}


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
            event_id=5, drop_id=17, revision=0, outcome="credited", received_at=datetime(2026, 1, 1)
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


