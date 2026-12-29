from datetime import datetime
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from db.models.events import EventLuckLadder
from tests.unit.test_loot_rush_setup import db, load, modules  # noqa: F401

NOW = datetime(2026, 1, 1, 0, 50)


@pytest.fixture
def ladder(db, monkeypatch):
    load("utils/event_window.py", "utils.event_window", monkeypatch)
    load("services/luck_ladder.py", "services.luck_ladder", monkeypatch)
    runtime = load("services/luck_ladder_runtime.py", "services.luck_ladder_runtime", monkeypatch)
    migration = load("alembic/versions/web195a_luck_ladder.py", "_ll_migration", monkeypatch)
    for sql in """
        UPDATE npc_list SET npc_name='Clue Scroll (Hard)' WHERE npc_id=12;
        INSERT INTO npc_list VALUES (14,'Boss');
        UPDATE web_events SET kind='luck_ladder' WHERE id=6;
        CREATE TABLE web_event_types(key TEXT PRIMARY KEY,label TEXT,description TEXT,
            enabled BOOLEAN,admin_only BOOLEAN,sort INTEGER,created_at DATETIME,updated_at DATETIME);
        CREATE TABLE web_event_type_test_groups(id INTEGER PRIMARY KEY,type_key TEXT,group_id INTEGER,
            added_by_user_id INTEGER,created_at DATETIME);
        CREATE TABLE web_event_team_members(event_id INTEGER,player_id INTEGER,team_id INTEGER,joined_at DATETIME);
        CREATE TABLE web_event_teams(event_id INTEGER,id INTEGER,name TEXT);
        CREATE TABLE players(player_id INTEGER,player_name TEXT);
        CREATE TABLE items(item_id INTEGER PRIMARY KEY,item_name TEXT);
        CREATE TABLE drops(drop_id INTEGER PRIMARY KEY,player_id INTEGER,npc_id INTEGER,value BIGINT,
            quantity INTEGER,kill_count INTEGER,item_id INTEGER, date_added DATETIME,source TEXT,hidden BOOLEAN);
        CREATE TABLE drop_group_moderation(group_id INTEGER,drop_id INTEGER,status TEXT);
        CREATE TABLE web_event_windows(event_id INTEGER,starts_at DATETIME,ends_at DATETIME);
        CREATE TABLE audit_log(id INTEGER PRIMARY KEY,actor_user_id INTEGER,group_id INTEGER,
            event_id INTEGER,action TEXT,target TEXT,before TEXT,after TEXT,created_at DATETIME);
        INSERT INTO web_event_teams VALUES (6,10,'Red'),(6,20,'Blue');
        INSERT INTO players VALUES (1,'One'),(2,'Two'),(3,'Three'),(4,'Four');
        INSERT INTO web_event_team_members VALUES (6,1,10,'2026-01-01 00:00:00'),
            (6,2,10,'2026-01-01 00:00:00'),(6,3,10,'2026-01-01 00:00:00'),
            (6,4,20,'2026-01-01 00:02:00');
        INSERT INTO items VALUES (995,'Coins'),(4151,'Whip')
    """.split(";"):
        db.execute(sa.text(sql))
    with Operations.context(MigrationContext.configure(db.connection())):
        migration.upgrade()
    ev = SimpleNamespace(id=6, kind="luck_ladder", group_id=8, status="draft", mode="standard",
                         formation_mode="solo", starts_at=datetime(2026, 1, 1),
                         ends_at=datetime(2026, 1, 1, 1), activated_at=None,
                         schedule_config=None, submission_policy="confirm_non_api",
                         requires_confirmation=False)
    yield runtime, ev
    with Operations.context(MigrationContext.configure(db.connection())):
        migration.downgrade()


def save(db, ladder, targets=(1,), quota="shared", ranking="richest", revision=0):
    r, e = ladder
    config = dict(ranking=ranking, quota=quota,
                  bosses=[dict(id=11 + i, target=n) for i, n in enumerate(targets)])
    r.update(db, e, 1, dict(config=config, revision=revision), NOW)
    r.validate_activation(db, e)
    e.status = "active"


def drop(db, pid, kc, value, boss=11, item=995, minute=5, source=None):
    db.execute(sa.text("INSERT INTO drops VALUES(NULL,:pid,:boss,:value,1,:kc,:item,:ts,:source,0)"),
               dict(pid=pid, boss=boss, value=value, kc=kc, item=item,
                    ts=datetime(2026, 1, 1, 0, minute), source=source))


def rows(db, ladder):
    r, e = ladder
    r.tick(db, e, NOW)
    return db.get(EventLuckLadder, 6).board["standings"]


def test_shared_raid_consumes_three_personal_kcs_and_last_kill_keeps_all_items(db, ladder):
    ladder[1].formation_mode = "admin_assign"
    save(db, ladder, (3,))
    for pid in [1, 2, 3]:
        drop(db, pid, 15, 10)
    drop(db, 1, 16, 1000)
    drop(db, 3, 15, 5, item=4151)
    row = rows(db, ladder)[0]
    assert row["gp"] == "35" and row["done"] == 3 and row["rank"] == 1
    assert [i["quantity"] for i in row["items"]] == ["3", "1"]
    assert [m["gp"] for m in row["bosses"][0]["members"]] == ["10", "10", "15"]
    assert rows(db, ladder)[0] == row


def test_player_quota_cannot_be_filled_by_one_teammate(db, ladder):
    ladder[1].formation_mode = "admin_assign"
    save(db, ladder, quota="player")
    for kc in [1, 2, 3]:
        drop(db, 1, kc, 10)
    row = rows(db, ladder)[0]
    assert row["target"] == 3 and row["done"] == 1 and row["rank"] is None
    for pid in [2, 3]:
        drop(db, pid, 20, 50)
    assert rows(db, ladder)[0]["gp"] == "110"


@pytest.mark.parametrize("ranking,winners", [("richest", [3, 1, 1]), ("driest", [1, 2, 2])])
def test_complete_only_ties_and_zero_gp(db, ladder, ranking, winners):
    save(db, ladder, (1, 2), ranking=ranking)
    for pid in (1, 2, 3):
        drop(db, pid, 4, 0 if pid == 1 else 10)
        drop(db, pid, 5, 99999)
        for kc in (7, 8):
            drop(db, pid, kc, 0, boss=12)
    drop(db, 4, 1, 1000000)
    result = {r["id"]: r for r in rows(db, ladder)}
    assert [result[p]["rank"] for p in (1, 2, 3)] == winners
    assert result[4]["rank"] is None and result[1]["gp"] == "0"


def test_edit_replays_caps_and_rejects_stale_writes(db, ladder):
    save(db, ladder)
    for kc in (1, 2):
        drop(db, 1, kc, 7)
    assert rows(db, ladder)[0]["gp"] == "7"
    save(db, ladder, (3,), revision=1)
    assert rows(db, ladder)[0]["rank"] is None
    save(db, ladder, (2,), revision=2)
    assert rows(db, ladder)[0]["gp"] == "14"
    with pytest.raises(ValueError):
        save(db, ladder, (1,), revision=2)
    assert db.scalar(sa.text("SELECT COUNT(*) FROM audit_log")) == 3


def test_review_after_end_uses_frozen_evidence(db, ladder):
    r, e = ladder
    save(db, ladder, (3,))
    for kc in (10, 12, None):
        drop(db, 1, kc, 10)
    r.tick(db, e, NOW, final=True)
    e.status = "past"
    row = db.get(EventLuckLadder, 6)
    assert not r.placements(db, e, 5) and len(row.queue) == 2
    drop(db, 1, 13, 900)
    for action in ["verify", 13]:
        r.update(db, e, 1, dict(revision=row.revision, token=row.queue[0]["token"], decision=action))
    assert row.frozen is None and r.placements(db, e, 5)[0]["score"] == 30
    with pytest.raises(ValueError):
        save(db, ladder, revision=row.revision)


def test_exclusions_and_confirmations(db, ladder):
    save(db, ladder)
    drop(db, 4, 1, 10, minute=1)
    drop(db, 1, 2, 100)
    drop(db, 1, 3, 100)
    drop(db, 1, 4, 100, boss=13)
    drop(db, 1, 5, 100, minute=51)
    drop(db, 1, 6, 5, source="manual")
    db.execute(sa.text("UPDATE drops SET hidden=1 WHERE drop_id=2"))
    db.execute(sa.text("INSERT INTO drop_group_moderation VALUES (8,3,'excluded')"))
    assert not any(r["done"] for r in rows(db, ladder))
    row = db.get(EventLuckLadder, 6)
    r, e = ladder
    r.update(db, e, 1, dict(revision=1, token=row.queue[0]["token"], decision="approve"), NOW)
    assert rows(db, ladder)[0]["gp"] == "5"


@pytest.mark.parametrize("targets", [(), (0,), (-1,), (True,), (1.5,)])
def test_invalid_targets(db, ladder, targets):
    with pytest.raises(ValueError):
        save(db, ladder, targets)


@pytest.mark.parametrize("mode,expected,source", [
    ("highest", "110", "Boss"), ("lowest", "100", "Clue Scroll (Hard)"),
    ("richest", "210", None), ("driest", "210", None),
])
def test_whole_kills_and_caskets_share_one_standing(db, ladder, mode, expected, source):
    save(db, ladder, (1, 1), ranking=mode)
    drop(db, 1, 7, 60, boss=14)
    drop(db, 1, 7, 50, item=4151)
    drop(db, 1, 7, 99, boss=12)
    drop(db, 1, 7, 1, boss=12, item=4151)
    drop(db, 1, 8, 999, boss=12)
    result = rows(db, ladder)[0]
    assert result["score"] == expected and result["gp"] == "210"
    if source:
        assert result["highlight"]["source"] == source
        assert len(result["highlight"]["items"]) == 2


def test_discord_uses_scoring_attempt_and_safe_labels(db, ladder, monkeypatch):
    load("services/loot_rush_discord.py", "services.loot_rush_discord", monkeypatch)
    save(db, ladder, (2,), ranking="lowest")
    db.execute(sa.text("UPDATE players SET player_name='@everyone' WHERE player_id=1"))
    drop(db, 1, 11, 100)
    drop(db, 1, 12, 2)
    rows(db, ladder)
    r, e = ladder
    title, lines, count = r.board_view(db, e, 1, "en")
    assert count == 1 and "Lowest" in title and len(lines) == 1
    assert "2 GP" in lines[0]["loot_rush_line"] and "@everyone" not in str(lines)


def test_source_windows_and_review_tokens(db, ladder):
    r, e = ladder
    e.schedule_config = {"active": True}
    db.execute(sa.text("""INSERT INTO web_event_windows VALUES
        (6,'2026-01-01 00:00:00','2026-01-01 00:10:00'),
        (6,'2026-01-01 00:20:00','2026-01-01 00:40:00')"""))
    save(db, ladder, (2,))
    drop(db, 1, 1, 7)
    drop(db, 1, 2, 999, minute=10)
    drop(db, 1, 8, 3, minute=20)
    assert rows(db, ladder)[0]["rank"] == 1
    assert r.placements(db, e, 1)[0]["score"] == 10
    with pytest.raises(ValueError):
        r.update(db, e, 1, dict(revision=1, token="stale", decision="verify"), NOW)


def test_enabled_for_ordinary_clans_without_test_group_membership(db, ladder, monkeypatch):
    registry = load("services/event_types.py", "_ladder_registry", monkeypatch)
    entry, = registry.creatable_kinds(db, is_superadmin=False, group_id=8)
    assert entry["key"] == "luck_ladder" and entry["enabled"]
    assert not entry["admin_only"] and entry["creatable"]
    assert not registry.creation_restricted(db, "luck_ladder", group_id=7)
    # A site admin can still pause new events using the normal registry.
    db.execute(sa.text("UPDATE web_event_types SET enabled=0 WHERE key='luck_ladder'"))
    registry.invalidate_cache()
    assert registry.creation_restricted(db, "luck_ladder", group_id=8)


def test_later_ticks_only_look_at_new_rows_and_still_apply_changes(db, ladder, monkeypatch):
    r, e = ladder
    save(db, ladder, (2,))
    drop(db, 1, 1, 7, minute=30)
    assert rows(db, ladder)[0]["done"] == 1
    monkeypatch.setattr(r, "ID_OVERLAP", 0)
    # Received earlier in the game, stored later: found by its row, not its time.
    drop(db, 1, 2, 5, minute=10)
    drop(db, 99, 2, 5, minute=10)
    assert rows(db, ladder)[0]["gp"] == "12"
    # A known drop that is hidden stops counting; a late joiner brings theirs.
    db.execute(sa.text("UPDATE drops SET hidden=1 WHERE drop_id=2"))
    db.execute(sa.text("INSERT INTO players VALUES (99,'Late')"))
    db.execute(sa.text("INSERT INTO web_event_team_members VALUES (6,99,20,'2026-01-01 00:00:00')"))
    result = {x["id"]: x["gp"] for x in rows(db, ladder)}
    assert result[1] == "7" and result[99] == "5"
    # A row that only now names the boss is picked up by the final full scan.
    drop(db, 1, 3, 50, boss=13)
    rows(db, ladder)
    db.execute(sa.text("UPDATE drops SET npc_id=11 WHERE npc_id=13"))
    assert {x["id"]: x["gp"] for x in rows(db, ladder)}[1] == "7"
    r.tick(db, e, NOW, final=True)
    final = {x["id"]: x["gp"] for x in db.get(EventLuckLadder, 6).board["standings"]}
    assert final[1] == "57" and e.id not in r._scans
