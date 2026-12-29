"""Discord views use the stored results, with no live Discord or Redis access."""

from datetime import datetime

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

from db.models import Event, EventLootRush
from tests.unit.test_loot_rush_setup import load

RULES = {
    "version": 1,
    "credit": "recorded_shares",
    "ranking": "largest_drop",
    "competitors": "team",
    "sources": {"mode": "selected", "npc_ids": [1, 2]},
}


def snapshot(*names, final=False):
    return {
        "rules": RULES,
        "pending_count": 0 if final else 3,
        "standings": [
            {
                "competitor_id": i + 1,
                "name": name,
                "rank": 1 if i < 2 else i + 1,
                "gp": "9007199254740993" if i < 2 else "99",
            }
            for i, name in enumerate(names)
        ],
    }


@pytest.fixture(scope="module")
def modules():
    with pytest.MonkeyPatch.context() as mp:
        load("utils/event_window.py", "utils.event_window", mp)
        for name in (
            "loot_rush",
            "split_credits",
            "event_lightning",
            "loot_rush_runtime",
            "event_notifications",
            "event_message_layouts",
            "loot_rush_discord",
        ):
            mod = load(f"services/{name}.py", f"services.{name}", mp)
            if name == "event_notifications":
                notifications = mod
            if name == "event_message_layouts":
                layouts = mod
        yield mod, notifications, layouts


@pytest.fixture
def db():
    engine = sa.create_engine("sqlite://")
    Event.__table__.create(engine)
    EventLootRush.__table__.create(engine)
    with Session(engine) as s:
        schema = """
        CREATE TABLE guilds(guild_id TEXT,group_id INTEGER);
        CREATE TABLE users(user_id INTEGER,discord_id TEXT);
        CREATE TABLE players(player_id INTEGER,user_id INTEGER);
        CREATE TABLE group_admins(group_id INTEGER,user_id INTEGER);
        CREATE TABLE user_group_association(group_id INTEGER,user_id INTEGER,player_id INTEGER);
        INSERT INTO guilds VALUES ('100',7),('200',8);
        INSERT INTO users VALUES (1,'11'),(2,'22'),(3,'33'),(4,'44');
        INSERT INTO players VALUES (50,2);
        INSERT INTO user_group_association VALUES(7,1,NULL),(7,NULL,50),(8,4,NULL);
        INSERT INTO group_admins VALUES(7,3)
        """
        for stmt in schema.split(";"):
            s.execute(sa.text(stmt))
        s.add(
            Event(
                id=6,
                group_id=7,
                kind="loot_rush",
                status="active",
                visibility="private",
                mode="standard",
                name="Weekend rush",
                starts_at=datetime(2026, 1, 1),
            )
        )
        s.add(
            EventLootRush(
                event_id=6,
                config=RULES,
                updated_by=1,
                live_standings=snapshot("Red", "Blue", "Green"),
            )
        )
        s.flush()
        yield s
    engine.dispose()


@pytest.mark.parametrize("viewer", [11, 22, 33])
def test_private_members_claims_and_admins(modules, db, viewer):
    r, _, _ = modules
    result = r.command_view(db, 100, viewer, None, 1, "en")
    assert result["url"].endswith("/events/6")
    text = result["description"]
    assert text.count("🥇") == 2 and "🥉" in text
    assert "9,007,199,254,740,993 GP" in text and "3 pending" in text
    assert "Jackpot" in text and "Selected bosses" in text and "Recorded shares" in text


@pytest.mark.parametrize(
    "guild,viewer,event,page",
    [
        (None, 11, 6, 1),
        (100, 44, 6, 1),
        (100, 99, None, 1),
        (200, 11, 6, 1),
        (100, 11, 7, 1),
        (100, 11, 6, 0),
        (100, 11, 6, 2),
        (100, 11, -1, 1),
        (100, 11, True, 1),
    ],
)
def test_no_disclosure(modules, db, guild, viewer, event, page):
    assert modules[0].command_view(db, guild, viewer, event, page, "en") is None


@pytest.mark.parametrize(
    "field,value",
    [
        ("kind", "botw"),
        ("status", "draft"),
        ("discord_guild_id", "200"),
        ("mode", "clan_vs_clan"),
        ("group_id", None),
    ],
)
def test_scope(modules, db, field, value):
    setattr(db.get(Event, 6), field, value)
    db.flush()
    assert modules[0].command_view(db, 100, 11, 6, 1, "en") is None


def test_public_pagination_and_no_mentions(modules, db):
    r, _, _ = modules
    event = db.get(Event, 6)
    event.visibility = "public"
    event.name = "@everyone {name}"
    record = db.get(EventLootRush, 6)
    record.live_standings = snapshot(*(["x" * 80] * 10 + ["<@&123>\n**hey**"]))
    db.flush()
    result = r.command_view(db, 100, 99, None, 2, "en")
    assert "Page 2/2" in result["description"]
    assert "#11" in result["description"] and "hey" in result["description"]
    assert "@" not in str(result) and "**hey**" not in str(result)
    assert len(r.lines(r.board_view(db, event)[1], 10).encode("utf-16-le")) <= 2048


def test_close_uses_only_frozen_results(modules, db):
    r, en, layouts = modules
    event = db.get(Event, 6)
    event.status = "past"
    db.flush()
    assert r.command_view(db, 100, 11, None, 1, "en") is None
    assert "Red" not in r.command_view(db, 100, 11, 6, 1, "en")["description"]
    db.get(EventLootRush, 6).final_standings = snapshot("Frozen", final=True)
    db.flush()
    view = r.command_view(db, 100, 11, 6, 1, "en")
    assert "Frozen" in view["description"] and "pending" not in view["description"]
    data = {"event_id": 6, "team_count": 12}
    rows = r.announcement(db, event, "en", data)
    context = layouts.notification_context("event_ended", data)
    spec = layouts.render_message_spec(
        layouts.DEFAULT_LAYOUTS["event_ended"], context, standings=rows, deep_link=False
    )
    legacy = en.event_embed_spec("event_ended", data, rows)
    for output in (spec, legacy):
        assert "Frozen" in str(output) and "Red" not in str(output)
        assert "9,007,199,254,740,993 GP" in str(output) and "pts" not in str(output)
        assert "/loot-rush event_id:6" in str(output)


def test_start_before_first_sweep_and_empty_event(modules, db):
    r, en, layouts = modules
    row = db.get(EventLootRush, 6)
    row.live_standings = None
    event = db.get(Event, 6)
    data = {"event_id": 6, "team_count": 1}
    r.announcement(db, event, "en", data)
    assert "team_count" not in data
    assert "Jackpot" in str(en.event_embed_spec("event_started", data))
    row.live_standings = snapshot()
    summary, rows, count = r.board_view(db, event)
    assert count == 0 and "Jackpot" in summary
    assert "No qualifying drops" in layouts.standings_lines(rows, 10)
    assert "pts" in layouts.standings_lines([{"name": "Other", "score": 22}], 10)
