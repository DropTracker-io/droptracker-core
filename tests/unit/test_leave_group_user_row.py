"""Leaving a clan takes the user's own membership row with it (ticket #557).

``Player.add_group`` writes two ``user_group_association`` rows: the player's,
and one for the player's user (``user_id`` set, ``player_id`` NULL).
``Player.remove_group`` used to delete only the player's, so a user whose
account left a clan stayed in it for good: the site's My groups listed it and
Nitro boost credit went to it.

Runs the real mappers against an in-memory SQLite database holding just the
tables the membership code touches.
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
    return sess.execute(
        select(user_group_association.c.player_id, user_group_association.c.user_id)
        .where(user_group_association.c.group_id == group_id)
    ).all()


def _group(group_id, name):
    g = Group(group_name=name, wom_id=group_id * 10, guild_id=None)
    g.group_id = group_id
    return g


def _setup(sess, *, players=1):
    user = User(user_id=4826, discord_id="706197061443518574", username="mia", auth_token="t0k3n")
    clan = _group(50, "AstralStar")
    sess.add_all([user, clan])
    made = []
    for i in range(players):
        p = Player(player_name=f"Mia{i}", wom_id=1602128 + i, user=user)
        p.player_id = 6945 + i
        sess.add(p)
        made.append(p)
    sess.commit()
    for p in made:
        p.add_group(clan)
    return user, clan, made


def test_add_group_writes_the_user_row_too(sess):
    _, clan, _ = _setup(sess)
    assert sorted(_rows(sess, clan.group_id), key=str) == sorted(
        [(6945, None), (None, 4826)], key=str)


def test_leaving_removes_the_user_row(sess):
    user, clan, (player,) = _setup(sess)
    assert player.remove_group(clan) is True
    assert _rows(sess, clan.group_id) == []
    assert [g.group_id for g in user.groups] == []


def test_user_row_kept_while_another_of_their_accounts_is_still_in(sess):
    user, clan, (main, alt) = _setup(sess, players=2)
    main.remove_group(clan)
    assert sorted(_rows(sess, clan.group_id), key=str) == sorted(
        [(alt.player_id, None), (None, 4826)], key=str)
    alt.remove_group(clan)
    assert _rows(sess, clan.group_id) == []


def test_user_row_kept_for_a_group_admin(sess):
    user, clan, (player,) = _setup(sess)
    sess.add(GroupAdmin(group_id=clan.group_id, user_id=user.user_id, role="owner"))
    sess.commit()
    player.remove_group(clan)
    assert _rows(sess, clan.group_id) == [(None, 4826)]


def test_other_groups_user_rows_untouched(sess):
    user, clan, (player,) = _setup(sess)
    other = _group(51, "Other")
    sess.add(other)
    sess.commit()
    player.add_group(other)
    player.remove_group(clan)
    assert sorted(_rows(sess, other.group_id), key=str) == sorted(
        [(player.player_id, None), (None, 4826)], key=str)


def test_unclaimed_player_leaving_touches_no_user_row(sess):
    _, clan, (player,) = _setup(sess)
    player.user = None
    player.user_id = None
    sess.commit()
    player.remove_group(clan)
    assert _rows(sess, clan.group_id) == [(None, 4826)]
