"""Loot Rush runtime on the real migration and SQL (SQLite): incremental
intake, settle delay, the clan split rule, change hooks, the reconcile safety
net, staff review, finalization and ledger pruning."""

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
import sqlalchemy as sa

from db.models import (
    EventLightningRound,
    EventLootRush,
    EventLootRushCredit,
    EventLootRushDrop,
)
from tests.unit.test_loot_rush_setup import CONFIG, db, load, modules, save  # noqa: F401

# The ledger's settle clock is the database's wall clock, so ticks run in the
# real present. The event window itself sits in January 2026.
START = datetime(2026, 1, 1)
END = datetime(2026, 1, 1, 1)


def later(minutes=10):
    return datetime.now() + timedelta(minutes=minutes)


SCHEMA = """
UPDATE web_events SET status='active' WHERE id=6;
CREATE TABLE web_event_team_members(event_id INTEGER,player_id INTEGER,team_id INTEGER,joined_at DATETIME);
CREATE TABLE web_event_teams(event_id INTEGER,id INTEGER,name TEXT);
CREATE TABLE players(player_id INTEGER,player_name TEXT);
CREATE TABLE items(item_id INTEGER PRIMARY KEY,item_name TEXT);
INSERT INTO items VALUES (4151,'Abyssal whip'),(995,'Coins');
CREATE TABLE drops(drop_id INTEGER PRIMARY KEY,player_id INTEGER,npc_id INTEGER,value BIGINT,
  quantity INTEGER,date_added DATETIME,source TEXT,hidden BOOLEAN DEFAULT 0,item_id INTEGER DEFAULT 4151);
CREATE TABLE drop_splits(id INTEGER PRIMARY KEY,group_id INTEGER,drop_id INTEGER,player_id INTEGER,
  split_value BIGINT,date_added DATETIME DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE drop_group_moderation(id INTEGER PRIMARY KEY,group_id INTEGER,drop_id INTEGER,status TEXT);
CREATE TABLE web_event_windows(id INTEGER PRIMARY KEY,event_id INTEGER,starts_at DATETIME,ends_at DATETIME);
CREATE TABLE audit_log(id INTEGER PRIMARY KEY, actor_user_id INTEGER, group_id INTEGER,
  event_id INTEGER,action TEXT,target TEXT,before TEXT,after TEXT,created_at DATETIME);
INSERT INTO web_event_teams VALUES (6,10,'Red'),(6,20,'Blue');
INSERT INTO players VALUES (1,'One'),(2,'Two'),(3,'Three'),(99,'Outsider');
INSERT INTO web_event_team_members VALUES (6,1,10,'2026-01-01 00:00:00'),
  (6,2,10,'2026-01-01 00:00:00'),(6,3,20,'2026-01-01 00:02:00');
INSERT INTO drops(drop_id,player_id,npc_id,value,quantity,date_added,source,hidden) VALUES (100,1,12,500,2,'2026-01-01 00:05:00',NULL,0)
"""


@pytest.fixture
def pilot(modules, db, monkeypatch):  # noqa: F811
    load("utils/event_window.py", "utils.event_window", monkeypatch)
    load("services/event_lightning.py", "services.event_lightning", monkeypatch)
    EventLightningRound.__table__.create(db.connection())
    runtime = load("services/loot_rush_runtime.py", "services.loot_rush_runtime", monkeypatch)
    save(modules, db, dict(CONFIG, credit="recorded_shares"), group_id=8, event_id=6)
    for sql in SCHEMA.split(";"):
        db.execute(sa.text(sql))
    ev = SimpleNamespace(
        id=6,
        group_id=8,
        kind="loot_rush",
        status="active",
        mode="standard",
        starts_at=START,
        ends_at=END,
        activated_at=None,
        submission_policy="confirm_non_api",
        requires_confirmation=False,
        schedule_config=None,
    )
    return runtime, ev


def configure(db, **changes):  # noqa: F811
    row = db.get(EventLootRush, 6)
    row.config = dict(row.config, **changes)
    db.flush()


def gp(result):
    return {r["name"]: int(r["gp"]) for r in result["standings"]}


def credits(db):  # noqa: F811
    return {
        (c.drop_id, c.player_id): (c.team_id, c.gp) for c in db.query(EventLootRushCredit).all()
    }


def decision(db, drop_id=100):  # noqa: F811
    db.expire_all()
    return db.get(EventLootRushDrop, (6, drop_id))


def settle(r, db, e):  # noqa: F811
    """Tick once the settle delay has passed, after the first reconcile."""
    return r.tick(db, e, later())


def test_intake_waits_for_settle_then_credits_full_value(pilot, db):
    r, e = pilot
    configure(db, credit="full_value", competitors="individual", ranking="total_gp")
    r.note_drop(db, 6, 100, START)
    r.note_drop(db, 6, 100, START)  # a replayed envelope is a no-op
    first = r.tick(db, e, datetime.now())
    assert decision(db).outcome == "new" and gp(first)["One"] == 0
    assert gp(settle(r, db, e)) == {"One": 1000, "Two": 0, "Three": 0}
    assert credits(db) == {(100, 1): (None, 1000)}


def test_a_lightning_round_multiplies_the_drops_inside_it(pilot, db):
    r, e = pilot
    configure(db, credit="full_value", competitors="individual", ranking="total_gp")
    db.execute(sa.text("INSERT INTO drops(drop_id,player_id,npc_id,value,quantity,date_added,source,hidden) VALUES (101,1,12,300,1,'2026-01-01 00:40:00',NULL,0)"))
    assert gp(settle(r, db, e))["One"] == 1300
    untouched = decision(db, 101).fingerprint
    # Added after the drops were in (a late start, or a restored template): the
    # next reconcile re-prices what it covers and nothing else.
    db.add(EventLightningRound(event_id=6, title="Triple", starts_at=START,
                               ends_at=START + timedelta(minutes=10), points_multiplier=3))
    db.flush()
    assert gp(r.tick(db, e, later(7 * 60)))["One"] == 3300
    assert decision(db, 101).fingerprint == untouched


def test_recorded_shares_mirror_the_clan_split_ledger(pilot, db):
    r, e = pilot
    configure(db, competitors="team", ranking="total_gp")
    # Another clan's split rows never count; this clan's 4-way split does,
    # including a share to an outsider the clan can't credit.
    db.execute(
        sa.text(
            "INSERT INTO drop_splits(group_id,drop_id,player_id,split_value) VALUES "
            "(7,100,2,500),(8,100,2,250),(8,100,3,250)"
        )
    )
    r.note_drop(db, 6, 100)
    result = settle(r, db, e)
    assert gp(result) == {"Red": 500, "Blue": 250}
    for team, amount in [(10, "500"), (20, "250")]:
        assert r.collection_view(db, e, team)["items"] == [
            {"item_id": 4151, "name": "Abyssal whip", "quantity": "2", "gp": amount, "best_gp": amount}
        ]
    assert credits(db) == {(100, 1): (10, 250), (100, 2): (10, 250), (100, 3): (20, 250)}
    assert result["pending_count"] == 0


def test_no_split_rows_means_the_looter_keeps_everything(pilot, db):
    r, e = pilot
    configure(db, competitors="individual", ranking="largest_drop")
    r.note_drop(db, 6, 100)
    assert gp(settle(r, db, e))["One"] == 1000
    assert decision(db).outcome == "credited"


def test_outside_looter_share_is_found_by_the_split_scan(pilot, db):
    r, e = pilot
    configure(db, competitors="team", ranking="total_gp")
    db.execute(sa.text("UPDATE drops SET player_id=99"))
    db.execute(
        sa.text("INSERT INTO drop_splits(group_id,drop_id,player_id,split_value) VALUES (8,100,3,333)")
    )
    # No intake for an outsider's drop: the first tick's reconcile finds it.
    assert gp(settle(r, db, e)) == {"Red": 0, "Blue": 333}
    assert credits(db) == {(100, 3): (20, 333)}


def test_hide_and_unhide_hooks(pilot, db):
    r, e = pilot
    configure(db, credit="full_value", competitors="individual")
    r.note_drop(db, 6, 100)
    settle(r, db, e)
    db.execute(sa.text("UPDATE drops SET hidden=1"))
    r.mark_drops_changed(db, [100])
    assert gp(settle(r, db, e))["One"] == 0 and decision(db).reason == "hidden"
    db.execute(sa.text("UPDATE drops SET hidden=0"))
    r.mark_drops_changed(db, [100])
    assert gp(settle(r, db, e))["One"] == 1000


def test_clan_moderation_pends_then_counts(pilot, db):
    r, e = pilot
    configure(db, credit="full_value", competitors="individual")
    db.execute(sa.text("INSERT INTO drop_group_moderation(group_id,drop_id,status) VALUES (8,100,'pending')"))
    r.note_drop(db, 6, 100)
    result = settle(r, db, e)
    assert result["pending_count"] == 1 and gp(result)["One"] == 0
    assert r.collection_view(db, e, 1)["items"] == []
    db.execute(sa.text("UPDATE drop_group_moderation SET status='approved'"))
    r.mark_drops_changed(db, [100])
    result = settle(r, db, e)
    assert result["pending_count"] == 0 and gp(result)["One"] == 1000
    db.execute(sa.text("UPDATE drop_group_moderation SET status='rejected'"))
    r.mark_drops_changed(db, [100])
    assert gp(settle(r, db, e))["One"] == 0


def test_reconcile_catches_what_a_hook_missed(pilot, db):
    r, e = pilot
    configure(db, credit="full_value", competitors="individual")
    r.note_drop(db, 6, 100)
    settle(r, db, e)
    db.execute(sa.text("UPDATE drops SET hidden=1"))  # changed with no hook
    assert gp(settle(r, db, e))["One"] == 1000  # not seen until the reconcile
    db.get(EventLootRush, 6).reconciled_at = datetime(2026, 1, 1)
    db.flush()
    assert gp(settle(r, db, e))["One"] == 0
    db.execute(sa.text("UPDATE drops SET hidden=0"))
    db.get(EventLootRush, 6).reconciled_at = datetime(2026, 1, 1)
    db.flush()
    assert gp(settle(r, db, e))["One"] == 1000
    db.execute(sa.text("DELETE FROM drops"))  # deleted outright, no hook
    db.get(EventLootRush, 6).reconciled_at = datetime(2026, 1, 1)
    db.flush()
    assert gp(settle(r, db, e))["One"] == 0
    assert decision(db).reason == "removed" and not credits(db)


def test_staff_review_of_a_confirmation(pilot, db):
    r, e = pilot
    configure(db, credit="full_value", competitors="individual")
    db.execute(sa.text("UPDATE drops SET source='manual'"))
    r.note_drop(db, 6, 100)
    assert settle(r, db, e)["pending_count"] == 1
    queue = r.review_queue(db, e)
    assert queue[0]["drop_id"] == 100 and queue[0]["reason"] == "confirmation"
    assert queue[0]["player_name"] == "One" and queue[0]["gp"] == "1000"
    body = {"drop_id": 100, "revision": queue[0]["revision"], "decision": "approve"}
    with pytest.raises(ValueError):
        r.review(db, e, 0, dict(body, gp=123), later())
    result = r.review(db, e, 0, body, later())
    assert result["pending_count"] == 0 and gp(result)["One"] == 1000
    assert db.scalar(sa.text("SELECT actor_user_id FROM audit_log")) == 0
    with pytest.raises(ValueError, match="changed"):
        r.review(db, e, 0, body, later())  # stale revision
    revision = decision(db).revision
    result = r.review(db, e, 0, dict(body, revision=revision, decision="exclude"), later())
    assert gp(result)["One"] == 0
    # The policy forbidding manual drops excludes it outright on reconcile.
    e.submission_policy = "api_only"
    db.get(EventLootRush, 6).reconciled_at = datetime(2026, 1, 1)
    db.flush()
    assert settle(r, db, e)["pending_count"] == 0
    assert decision(db).reason == "submission policy"


def test_largest_drop_recomputes_when_the_best_drop_goes(pilot, db):
    r, e = pilot
    configure(db, credit="full_value", competitors="individual", ranking="largest_drop")
    db.execute(sa.text("INSERT INTO drops(drop_id,player_id,npc_id,value,quantity,date_added,source,hidden) VALUES (101,1,12,300,1,'2026-01-01 00:06:00',NULL,0)"))
    r.note_drop(db, 6, 100)
    r.note_drop(db, 6, 101)
    assert gp(settle(r, db, e))["One"] == 1000
    db.execute(sa.text("UPDATE drops SET hidden=1 WHERE drop_id=100"))
    r.mark_drops_changed(db, [100])
    assert gp(settle(r, db, e))["One"] == 300
    assert db.get(EventLootRush, 6).tallies == {"1": "300"}


def test_huge_values_stay_exact(pilot, db):
    r, e = pilot
    configure(db, credit="full_value", competitors="individual")
    db.execute(sa.text("UPDATE drops SET value=5000000000000001"))
    r.note_drop(db, 6, 100)
    assert settle(r, db, e)["standings"][0]["gp"] == "10000000000000002"


def test_windows_join_cutoff_and_sources(pilot, db):
    r, e = pilot
    configure(db, credit="full_value", competitors="individual")
    db.execute(
        sa.text("""INSERT INTO drops(drop_id,player_id,npc_id,value,quantity,date_added,source,hidden) VALUES
    (101,1,11,50,1,'2026-01-01 00:00:00.000000',NULL,0),
    (102,1,11,70,1,'2026-01-01 01:00:00.000000',NULL,0),
    (103,3,11,90,1,'2026-01-01 00:01:00',NULL,0),
    (104,1,13,80,1,'2026-01-01 00:03:00',NULL,0)""")
    )
    # 102 ends the window, 103 predates Three joining, 104 is another source.
    assert gp(settle(r, db, e)) == {"One": 1050, "Two": 0, "Three": 0}
    e.schedule_config = "{}"
    db.execute(
        sa.text(
            "INSERT INTO web_event_windows(event_id,starts_at,ends_at) "
            "VALUES(6,'2026-01-01 00:00:00','2026-01-01 00:05:00')"
        )
    )
    db.get(EventLootRush, 6).reconciled_at = datetime(2026, 1, 1)
    db.flush()
    assert gp(settle(r, db, e))["One"] == 50


def test_departures_keep_credit_and_late_joiners_are_discovered(pilot, db):
    r, e = pilot
    configure(db, credit="full_value", competitors="team")
    r.note_drop(db, 6, 100)
    settle(r, db, e)
    db.execute(sa.text("DELETE FROM web_event_team_members WHERE player_id=1"))
    settle(r, db, e)
    # The sweep stamps the departure with the wall clock; pin it inside the
    # (January) event window for this test.
    row = db.get(EventLootRush, 6)
    roster = dict(row.roster)
    assert roster["1"][4] is not None
    roster["1"] = roster["1"][:4] + [int(datetime(2026, 1, 1, 0, 20).timestamp())]
    row.roster = roster
    db.flush()
    # A later team edit cannot move One's GP; their later drops do not count.
    db.execute(sa.text("INSERT INTO drops(drop_id,player_id,npc_id,value,quantity,date_added,source,hidden) VALUES (105,1,12,9000,2,'2026-01-01 00:30:00',NULL,0)"))
    r.note_drop(db, 6, 105)
    assert gp(settle(r, db, e)) == {"Red": 1000, "Blue": 0}
    # Someone added after the fact: their in-window drops are found at once.
    db.execute(sa.text("INSERT INTO web_event_team_members VALUES (6,99,20,'2026-01-01 00:00:00')"))
    db.execute(sa.text("INSERT INTO drops(drop_id,player_id,npc_id,value,quantity,date_added,source,hidden) VALUES (106,99,11,40,1,'2026-01-01 00:10:00',NULL,0)"))
    assert gp(settle(r, db, e)) == {"Red": 1000, "Blue": 40}


def test_finalize_freezes_and_never_waits_on_pending(pilot, db, monkeypatch):
    r, e = pilot
    configure(db, credit="full_value", competitors="individual")
    db.execute(sa.text("INSERT INTO drops(drop_id,player_id,npc_id,value,quantity,date_added,source,hidden) VALUES (101,2,12,7,1,'2026-01-01 00:07:00','manual',0)"))
    r.note_drop(db, 6, 100)
    r.note_drop(db, 6, 101)
    final = r.finalize(db, e, END)  # no settle wait at the end
    assert final["status"] == "final" and final["pending_count"] == 1
    assert gp(final) == {"One": 1000, "Two": 0, "Three": 0}
    assert r.finalize(db, e, END) == final  # idempotent
    assert r.tick(db, e, later()) is None
    e.status = "past"
    db.execute(sa.text("DELETE FROM drops"))
    assert r.standings(db, e) == final
    assert r.placements(db, e, 5) == [
        {"team_id": None, "name": "One", "rank": 1, "score": 1000, "score_text": "1,000 GP"}
    ]
    with pytest.raises(ValueError):
        r.review_queue(db, e)
    awards = load("services/event_point_awards.py", "_lr_awards", monkeypatch)
    assert awards.award_auto(None, e) == []


def test_early_close_ends_at_close_time(pilot, db):
    r, e = pilot
    early = datetime(2026, 1, 1, 0, 3)
    result = r.finalize(db, e, early)
    assert result["ends_at"] == int(early.timestamp()) and not result["pending_count"]
    assert all(v["rank"] is None for v in result["standings"])


def test_prune_after_retention(pilot, db):
    r, e = pilot
    configure(db, credit="full_value", competitors="individual")
    r.note_drop(db, 6, 100)
    final = r.finalize(db, e, END)
    r.prune(db, END + timedelta(days=r.RETENTION_DAYS - 1))
    assert db.query(EventLootRushDrop).count() == 1
    when = END + timedelta(days=r.RETENTION_DAYS + 1)
    r.prune(db, when)
    assert db.query(EventLootRushDrop).count() == 0 and not credits(db)
    r.prune(db, when)
    row = db.get(EventLootRush, 6)
    assert row.pruned_at == when and row.final_standings == final


def test_activation_needs_rules_and_split_tracking(pilot, db):
    r, e = pilot
    r.validate_activation(db, e)
    db.execute(sa.text("DELETE FROM group_configurations"))
    with pytest.raises(ValueError, match="split tracking"):
        r.validate_activation(db, e)
    e.id = 5
    with pytest.raises(ValueError, match="rules"):
        r.validate_activation(db, e)


def test_a_drop_still_committing_is_retried_not_dropped(pilot, db):
    r, e = pilot
    configure(db, credit="full_value", competitors="individual")
    db.execute(sa.text("DELETE FROM drops"))
    r.note_drop(db, 6, 100, datetime.now())  # envelope ahead of its drop row
    settle(r, db, e)
    assert decision(db).outcome == "new" and decision(db).dirty
    db.execute(sa.text("INSERT INTO drops(drop_id,player_id,npc_id,value,quantity,date_added,source,hidden) VALUES (100,1,12,500,2,'2026-01-01 00:05:00',NULL,0)"))
    assert gp(settle(r, db, e))["One"] == 1000


def test_pending_count_follows_moderation_without_gp_moving(pilot, db):
    r, e = pilot
    configure(db, credit="full_value", competitors="individual")
    db.execute(sa.text("INSERT INTO drop_group_moderation(group_id,drop_id,status) VALUES (8,100,'pending')"))
    r.note_drop(db, 6, 100)
    assert settle(r, db, e)["pending_count"] == 1
    db.execute(sa.text("UPDATE drop_group_moderation SET status='rejected'"))
    r.mark_drops_changed(db, [100])
    assert settle(r, db, e)["pending_count"] == 0


def tracking_edit(db, e, scope="all", revision=0, slots=None, reveal="slot", at=600):  # noqa: F811
    from services.loot_rush_setup import save_tracking

    e.ended_at = None
    return save_tracking(
        db,
        e,
        1,
        {
            "scope": scope,
            "revision": revision,
            "reveal": reveal,
            "slots": slots or [],
            "rules": {
                **CONFIG,
                "competitors": "individual",
                "sources": {"mode": "selected", "npc_ids": [13]},
            },
        },
        START + timedelta(seconds=at),
    )


def slot(start, end, npc):
    origin = int(START.timestamp())
    return {
        "start": origin + start,
        "end": origin + end,
        "sources": {"mode": "selected", "npc_ids": [npc]},
    }


def test_rotation_reveal_gaps_and_final_replay(pilot, db):
    from services.loot_rush import public_tracking

    r, e = pilot
    configure(db, credit="full_value")
    e.allow_live_edits = True
    slots = [slot(0, 600, 11), slot(900, 3600, 13)]
    config = tracking_edit(db, e, slots=slots)
    start = int(START.timestamp())
    assert public_tracking(config, start, start)["rules"]["sources"]["npc_ids"] == [
        11,
        12,
    ]
    assert len(public_tracking(config, start, start)["rotation"]) == 1
    assert public_tracking(config, start + 600, start)["paused"]
    assert len(public_tracking(config, start + 900, start)["rotation"]) == 2
    db.execute(
        sa.text(
            "INSERT INTO drops(drop_id,player_id,npc_id,value,quantity,date_added,source,hidden) VALUES "
            "(101,1,12,222,1,'2026-01-01 00:10:00',NULL,0),"
            "(102,2,13,333,1,'2026-01-01 00:14:59',NULL,0),"
            "(103,2,13,444,1,'2026-01-01 00:15:00',NULL,0)"
        )
    )
    first = r.tick(db, e, START + timedelta(seconds=301))
    assert "_tracking" not in first["rules"] and len(first["rotation"]) == 1
    assert r.tick(db, e, START + timedelta(seconds=600))["paused"]
    assert len(r.tick(db, e, START + timedelta(seconds=900))["rotation"]) == 2
    assert gp(r.finalize(db, e, END)) == {"One": 1000, "Two": 444, "Three": 0}


def test_live_changes_preserve_or_recalculate_by_drop_time(pilot, db):
    r, e = pilot
    configure(db, credit="full_value")
    e.allow_live_edits = True
    db.execute(
        sa.text(
            "INSERT INTO drops(drop_id,player_id,npc_id,value,quantity,date_added,source,hidden) VALUES "
            "(101,2,13,200,1,'2026-01-01 00:09:59',NULL,0),"
            "(102,2,13,300,1,'2026-01-01 00:10:00',NULL,0)"
        )
    )
    tracking_edit(db, e, scope="future")
    assert gp(settle(r, db, e)) == {"One": 1000, "Two": 300, "Three": 0}
    with pytest.raises(ValueError, match="Reload"):
        tracking_edit(db, e)
    tracking_edit(db, e, revision=1)
    assert gp(settle(r, db, e)) == {"One": 0, "Two": 500, "Three": 0}
    assert gp(r.finalize(db, e, END)) == {"One": 0, "Two": 500, "Three": 0}
    assert db.scalar(sa.text("SELECT COUNT(*) FROM audit_log")) == 2


def test_rotation_validation_and_event_reveal(pilot, db):
    from services.loot_rush import public_tracking

    _, e = pilot
    configure(db, credit="full_value")
    e.allow_live_edits = False
    with pytest.raises(ValueError, match="locked"):
        tracking_edit(db, e)
    e.allow_live_edits = True
    with pytest.raises(ValueError, match="locked"):
        tracking_edit(db, e, at=3600)
    for slots in [
        [slot(0, 800, 11), slot(750, 900, 13)],
        [slot(0, 3601, 11)],
        [slot(0, 1, 99)],
    ]:
        with pytest.raises(ValueError):
            tracking_edit(db, e, slots=slots)
    config = tracking_edit(db, e, slots=[slot(1800, 3600, 13)], reveal="event")
    start = int(START.timestamp())
    hidden = public_tracking(config, start - 1, start)
    assert hidden["rotation"] == [] and "npc_ids" not in hidden["rules"]["sources"]
    view = public_tracking(config, start, start)
    assert view["paused"] and len(view["rotation"]) == 1


def test_draft_rotation_round_trip_and_activation_guard(pilot, db):
    from services.loot_rush_setup import tracking_config

    r, e = pilot
    db.execute(sa.text("UPDATE web_events SET status='draft' WHERE id=6"))
    e.status = "draft"
    config = tracking_edit(db, e, scope="draft", slots=[slot(0, 600, 11), slot(600, 3600, 13)])
    assert tracking_config(config)["slots"][0]["sources"]["npc_ids"] == [11, 12]
    assert r.standings(db, e) is None
    r.validate_activation(db, e)
    e.ends_at -= timedelta(seconds=1)
    with pytest.raises(ValueError, match="rotation"):
        r.validate_activation(db, e)


def test_late_submission_across_multiple_edits(pilot, db):
    r, e = pilot
    configure(db, credit="full_value")
    e.allow_live_edits = True
    tracking_edit(db, e, scope="future")
    tracking_edit(db, e, scope="future", revision=1, slots=[slot(0, 3600, 11)], at=1200)
    # All arrived late, but only the drop between the two cutoffs qualifies.
    db.execute(sa.text("INSERT INTO drops(drop_id,player_id,npc_id,value,quantity,date_added,source,hidden) VALUES "
                       "(101,2,13,200,1,'2026-01-01 00:09:59',NULL,0),"
                       "(102,2,13,300,1,'2026-01-01 00:10:00',NULL,0),"
                       "(103,2,13,400,1,'2026-01-01 00:20:00',NULL,0)"))
    assert gp(r.finalize(db, e, END)) == {"One": 1000, "Two": 300, "Three": 0}


def test_collection_only_credited_stacks_and_frozen_details(pilot, db):
    r, e = pilot
    configure(db, competitors="individual", ranking="largest_drop", credit="full_value")
    db.execute(sa.text("""
        INSERT INTO drops VALUES
        (101,1,12,100,3,'2026-01-01 00:06:00',NULL,0,4151),
        (102,1,12,1,42,'2026-01-01 00:06:00',NULL,0,995),
        (103,1,12,42,1,'2026-01-01 00:06:00',NULL,0,800),
        (104,1,12,10,1,'2026-01-01 00:06:00',NULL,0,700),
        (105,1,12,9000,1,'2026-01-01 00:06:00',NULL,1,600),
        (106,1,99,9000,1,'2026-01-01 00:06:00',NULL,0,500),
        (107,1,12,9000,1,'2026-01-01 01:06:00',NULL,0,400)
    """))
    for drop in range(100, 108):
        r.note_drop(db, 6, drop)
    settle(r, db, e)
    row = r.collection_view(db, e)["standings"][0]
    assert row["gp"] == "1000" and row["item_count"] == 4
    assert [i["item_id"] for i in row["items"]] == [4151, 800, 995]
    assert row["items"][0] == {
        "item_id": 4151, "name": "Abyssal whip", "quantity": "5", "gp": "1300", "best_gp": "1000",
    }
    assert r.collection_view(db, e, 99) is None
    items = r.collection_view(db, e, 1)["items"]
    assert items == row["items"] + [
        {"item_id": 700, "name": "Item #700", "quantity": "1", "gp": "10", "best_gp": "10"}
    ]
    r.finalize(db, e, END)
    e.status = "past"
    r.prune(db, END + timedelta(days=r.RETENTION_DAYS + 1))
    db.execute(sa.text("DELETE FROM drops"))
    assert r.collection_view(db, e)["standings"][0] == row
    assert r.collection_view(db, e, 1)["items"] == items
