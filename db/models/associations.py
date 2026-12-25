from sqlalchemy import Table, Column, Integer, ForeignKey, UniqueConstraint

from .base import Base


user_group_association = Table(
    'user_group_association', Base.metadata,
    Column('id', Integer, primary_key=True, autoincrement=True),
    Column('player_id', Integer, ForeignKey('players.player_id'), nullable=True),
    Column('user_id', Integer, ForeignKey('users.user_id'), nullable=True),
    Column('group_id', Integer, ForeignKey('groups.group_id'), nullable=False),
    # The table also has `joined_at` (web191a, filled by the database on
    # insert). It is deliberately not mapped: it is read and written only with
    # SQL in db/member_join_dates.py, so code that loads this table keeps
    # working on a database the migration has not reached yet.
    UniqueConstraint('player_id', 'user_id', 'group_id', name='uq_user_group_player')
)


