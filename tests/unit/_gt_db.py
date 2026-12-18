"""SQLite fixture for the GuildTracker link tests (dev-tracker #47).

Core tables (users, players, ...) are hand-written DDL with just the columns
the link code reads: their real models use MySQL-only types. The link's own
tables are created from the real models.
"""
from datetime import datetime

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from db.models.base import Base
import db.models.guildtracker  # noqa: F401  (register tables)
import db.models.main_account  # noqa: F401

LINK_TABLES = ("guildtracker_links", "guildtracker_state", "guildtracker_name_issues",
               "guildtracker_name_state", "voice_point_carry", "voice_point_pieces",
               "user_main_choices", "user_group_mains")

CORE_DDL = (
    "CREATE TABLE users (user_id INTEGER PRIMARY KEY, discord_id VARCHAR(35), hidden INTEGER NULL)",
    "CREATE TABLE players (player_id INTEGER PRIMARY KEY, player_name VARCHAR(20), "
    "user_id INTEGER NULL, hidden INTEGER NULL, date_added DATETIME NULL, world VARCHAR(16) NULL)",
    "CREATE TABLE `groups` (group_id INTEGER PRIMARY KEY, group_name VARCHAR(30), guild_id VARCHAR(255))",
    "CREATE TABLE user_group_association (id INTEGER PRIMARY KEY AUTOINCREMENT, "
    "player_id INTEGER NULL, user_id INTEGER NULL, group_id INTEGER NOT NULL)",
    "CREATE TABLE player_last_seen (player_id INTEGER PRIMARY KEY, last_seen_at DATETIME NOT NULL)",
    "CREATE TABLE player_points (id INTEGER PRIMARY KEY AUTOINCREMENT, player_id INTEGER NOT NULL, "
    "group_id INTEGER NULL, amount INTEGER NOT NULL, reason VARCHAR(125), entry_type INTEGER NULL, "
    "entry_id INTEGER NULL, date_added DATETIME, date_updated DATETIME)",
    "CREATE TABLE group_configurations (id INTEGER PRIMARY KEY AUTOINCREMENT, group_id INTEGER NOT NULL, "
    "config_key VARCHAR(60), config_value VARCHAR(255), long_value TEXT NULL)",
)


def make_session() -> Session:
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    with engine.begin() as conn:
        for ddl in CORE_DDL:
            conn.execute(text(ddl))
    Base.metadata.create_all(engine, tables=[Base.metadata.tables[t] for t in LINK_TABLES])
    return Session(engine)


def user(s, uid, discord_id=None, hidden=0):
    s.execute(text("INSERT INTO users (user_id, discord_id, hidden) VALUES (:u, :d, :h)"),
              {"u": uid, "d": discord_id, "h": hidden})


def player(s, pid, name, uid=None, hidden=0, added=None, world="main"):
    s.execute(text("INSERT INTO players (player_id, player_name, user_id, hidden, date_added, world) "
                   "VALUES (:p, :n, :u, :h, :a, :w)"),
              {"p": pid, "n": name, "u": uid, "h": hidden, "a": added or datetime(2024, 1, 1), "w": world})


def group(s, gid, guild_id=None, name=None):
    s.execute(text("INSERT INTO `groups` (group_id, group_name, guild_id) VALUES (:g, :n, :d)"),
              {"g": gid, "n": name or f"G{gid}", "d": guild_id})


def join(s, pid, gid, uid=None):
    s.execute(text("INSERT INTO user_group_association (player_id, user_id, group_id) VALUES (:p, :u, :g)"),
              {"p": pid, "u": uid, "g": gid})


def leave(s, pid, gid):
    s.execute(text("DELETE FROM user_group_association WHERE player_id = :p AND group_id = :g"),
              {"p": pid, "g": gid})


def seen(s, pid, when):
    s.execute(text("INSERT INTO player_last_seen (player_id, last_seen_at) VALUES (:p, :t)"),
              {"p": pid, "t": when})


def config(s, gid, key, value, long_value=None):
    s.execute(text("INSERT INTO group_configurations (group_id, config_key, config_value, long_value) "
                   "VALUES (:g, :k, :v, :l)"), {"g": gid, "k": key, "v": value, "l": long_value})


def points(s, gid=None):
    q = "SELECT player_id, group_id, amount, reason, entry_type, date_added FROM player_points"
    params = {}
    if gid is not None:
        q += " WHERE group_id = :g"
        params["g"] = gid
    return [tuple(r) for r in s.execute(text(q + " ORDER BY id"), params).fetchall()]


GT_SERVICES = ("guildtracker_link", "voice_points", "guildtracker_names", "guildtracker_events",
               "guildtracker_worker")


def load_services(monkeypatch, names=GT_SERVICES):
    """``services`` is a stub package in the unit suite: load the real link
    modules by path and register them (module + attribute on the stub), so
    their lazy ``from services import x`` / ``from services.x import y`` find
    each other. Returns {name: module}."""
    import importlib.util
    import os
    import sys

    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    pkg = sys.modules["services"]
    out = {}
    for name in names:
        spec = importlib.util.spec_from_file_location(f"services.{name}",
                                                      os.path.join(root, "services", f"{name}.py"))
        mod = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, f"services.{name}", mod)
        monkeypatch.setattr(pkg, name, mod, raising=False)
        spec.loader.exec_module(mod)
        out[name] = mod
    return out
