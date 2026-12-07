"""Players opting out of a clan for good (ticket #571, db/group_opt_outs.py).

A player's membership is otherwise written for them (the WOM roster sync, RSN
claims). An opt-out row makes ``Player.add_group`` refuse, so leaving sticks.

Runs the real mappers against an in-memory SQLite database holding just the
tables the membership code touches (same harness as test_leave_group_user_row).
"""


import re

import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.dialects import mysql
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker


# MySQL-only column types on these tables, rendered as their SQLite cousins.
@compiles(mysql.TINYINT, "sqlite")
@compiles(mysql.SMALLINT, "sqlite")
@compiles(mysql.MEDIUMINT, "sqlite")
@compiles(mysql.BIGINT, "sqlite")
def _sqlite_int(_type, _compiler, **_kw):
    return "INTEGER"


@compiles(mysql.MEDIUMTEXT, "sqlite")
@compiles(mysql.LONGTEXT, "sqlite")
def _sqlite_text(_type, _compiler, **_kw):
    return "TEXT"

from db.models.associations import user_group_association
from db.models.group import Group
from db.models.player import Player
from db.models.user import User
from db.models.web import GroupAdmin
from db.models.group_opt_out import PlayerGroupOptOut
from db import group_opt_outs as go


@pytest.fixture
def sess():
    engine = create_engine("sqlite://")

    @event.listens_for(engine, "connect")
    def _mysql_collation(dbapi_connection, _record):
        dbapi_connection.create_collation(
            "utf8mb4_general_ci", lambda a, b: (a.lower() > b.lower()) - (a.lower() < b.lower()))
        # players.player_name_norm is generated with MariaDB's REGEXP_REPLACE.
        dbapi_connection.create_function(
            "REGEXP_REPLACE", 3, lambda s, pat, rep: re.sub(
                pat.replace("[[:space:]]", r"\s"), rep, s) if s is not None else None,
            deterministic=True)

    for table in (User.__table__, Group.__table__, Player.__table__,
                  user_group_association, GroupAdmin.__table__,
                  PlayerGroupOptOut.__table__):
        table.create(engine)
    s = sessionmaker(bind=engine)()
    yield s
    s.close()


def _rows(sess, group_id):
    return sorted(sess.execute(
        select(user_group_association.c.player_id, user_group_association.c.user_id)
        .where(user_group_association.c.group_id == group_id)
    ).all(), key=str)


def _group(group_id, name):
    g = Group(group_name=name, wom_id=group_id * 10, guild_id=None)
    g.group_id = group_id
    return g


@pytest.fixture
def world(sess):
    """User 4826 owns main (6945) and alt (6946); both are in clan 50.
    User 77 owns stranger (7000). The global group (2) holds everyone."""
    user = User(user_id=4826, discord_id="706197061443518574", username="mia", auth_token="t0k3n")
    other_user = User(user_id=77, discord_id="1", username="x", auth_token="t")
    clan, glob = _group(50, "AstralStar"), _group(2, "DropTracker.io")
    sess.add_all([user, other_user, clan, glob])
    main = Player(player_name="Mia", wom_id=1602128, user=user)
    main.player_id = 6945
    alt = Player(player_name="MiaAlt", wom_id=1602129, user=user)
    alt.player_id = 6946
    stranger = Player(player_name="Stranger", wom_id=99, user=other_user)
    stranger.player_id = 7000
    sess.add_all([main, alt, stranger])
    sess.commit()
    for p in (main, alt, stranger):
        p.add_group(clan)
        p.add_group(glob)
    return {"user": user, "clan": clan, "glob": glob, "main": main, "alt": alt,
            "stranger": stranger}


def test_leave_removes_membership_and_records_opt_out(sess, world):
    out = go.leave_group(sess, user_id=4826, player_id=6945, group_id=50)
    assert out == {"opted_out": True, "was_member": True}
    assert (6945, None) not in _rows(sess, 50)
    assert go.is_opted_out(sess, 6945, 50)
    # The alt is still in, so the user stays a member through it.
    assert (None, 4826) in _rows(sess, 50)


def test_sync_cannot_re_add_an_opted_out_player(sess, world):
    go.leave_group(sess, user_id=4826, player_id=6945, group_id=50)
    assert world["main"].add_group(world["clan"]) is False
    assert (6945, None) not in _rows(sess, 50)


def test_last_account_leaving_takes_the_user_row_and_it_stays_gone(sess, world):
    go.leave_group(sess, user_id=4826, player_id=6945, group_id=50)
    go.leave_group(sess, user_id=4826, player_id=6946, group_id=50)
    assert _rows(sess, 50) == [(7000, None), (None, 77)]
    # Neither account can bring the user row back through add_group.
    world["main"].add_group(world["clan"])
    world["alt"].add_group(world["clan"])
    assert _rows(sess, 50) == [(7000, None), (None, 77)]


def test_leave_is_idempotent_and_works_when_not_a_member(sess, world):
    go.leave_group(sess, user_id=4826, player_id=6945, group_id=50)
    again = go.leave_group(sess, user_id=4826, player_id=6945, group_id=50)
    assert again == {"opted_out": True, "was_member": False}
    assert sess.query(PlayerGroupOptOut).count() == 1


def test_cannot_touch_someone_elses_account(sess, world):
    with pytest.raises(go.OptOutError) as err:
        go.leave_group(sess, user_id=4826, player_id=7000, group_id=50)
    assert err.value.code == "not_found"
    with pytest.raises(go.OptOutError):
        go.rejoin_group(sess, user_id=4826, player_id=7000, group_id=50)
    assert (7000, None) in _rows(sess, 50)


def test_user_id_zero_is_a_real_owner(sess, world):
    owner = User(user_id=0, discord_id="0", username="owner", auth_token="o")
    sess.add(owner)
    p = Player(player_name="Owner", wom_id=5, user=owner)
    p.player_id = 8000
    sess.add(p)
    sess.commit()
    p.add_group(world["clan"])
    assert go.leave_group(sess, user_id=0, player_id=8000, group_id=50)["was_member"] is True


def test_global_group_cannot_be_left(sess, world):
    with pytest.raises(go.OptOutError) as err:
        go.leave_group(sess, user_id=4826, player_id=6945, group_id=2)
    assert err.value.code == "not_allowed"
    assert (6945, None) in _rows(sess, 2)


def test_unknown_group(sess, world):
    with pytest.raises(go.OptOutError) as err:
        go.leave_group(sess, user_id=4826, player_id=6945, group_id=999)
    assert err.value.code == "not_found"


def test_rejoin_clears_the_opt_out_and_lets_the_sync_add_again(sess, world):
    go.leave_group(sess, user_id=4826, player_id=6945, group_id=50)
    assert go.rejoin_group(sess, user_id=4826, player_id=6945, group_id=50) == {"cleared": True}
    assert not go.is_opted_out(sess, 6945, 50)
    # Rejoining doesn't add by itself...
    assert (6945, None) not in _rows(sess, 50)
    # ...the next roster sync does.
    assert world["main"].add_group(world["clan"]) is True
    assert (6945, None) in _rows(sess, 50)
    assert go.rejoin_group(sess, user_id=4826, player_id=6945, group_id=50) == {"cleared": False}


def test_opt_out_is_per_group(sess, world):
    other = _group(51, "Other")
    sess.add(other)
    sess.commit()
    go.leave_group(sess, user_id=4826, player_id=6945, group_id=50)
    assert world["main"].add_group(other) is True


def test_memberships_for_user(sess, world):
    go.leave_group(sess, user_id=4826, player_id=6945, group_id=50)
    out = go.memberships_for_user(sess, 4826)
    assert [p["name"] for p in out] == ["Mia", "MiaAlt"]
    main, alt = out
    assert main["groups"] == []  # global group left out
    assert [(g["id"], g["name"]) for g in main["opted_out"]] == [(50, "AstralStar")]
    assert alt["groups"] == [{"id": 50, "name": "AstralStar"}]
    assert alt["opted_out"] == []
    assert go.memberships_for_user(sess, 12345) == []


def test_opted_out_player_ids(sess, world):
    go.leave_group(sess, user_id=4826, player_id=6945, group_id=50)
    assert go.opted_out_player_ids(sess, 50) == {6945}
    assert go.opted_out_player_ids(sess, 50, [6946]) == set()
    assert go.opted_out_player_ids(sess, 50, []) == set()


def test_lookup_failure_fails_open(sess, world, monkeypatch):
    """A broken opt-out lookup must not stop every clan's roster sync."""
    other = _group(52, "Third")
    sess.add(other)
    sess.commit()

    def boom(*_a, **_k):
        raise RuntimeError("table missing")

    monkeypatch.setattr(go, "is_opted_out", boom)
    assert world["main"].add_group(other) is True
