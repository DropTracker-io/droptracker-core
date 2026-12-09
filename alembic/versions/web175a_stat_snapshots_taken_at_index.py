"""Index player_stat_snapshots.taken_at (web175a).

The primary key leads with player_id, so every query by time alone read the
whole table: the nightly retention job's ``MIN(taken_at)`` ran past pymysql's
30s read timeout and failed every night from 2026-12-05, and its per-day
``day_rows`` range scan would have done the same once rows aged past the
90-day hot window. Built online (INPLACE, LOCK=NONE) so state-sync writes
continue while it builds.

Revision ID: web175a_stat_snapshots_taken_at_index
Revises: web174a_player_state_quest_points
"""
from alembic import op

revision = "web175a_stat_snapshots_taken_at_index"
down_revision = "web174a_player_state_quest_points"
branch_labels = None
depends_on = None

TABLE = "player_stat_snapshots"
INDEX = "ix_player_stat_snapshots_taken_at"


def upgrade() -> None:
    op.execute(f"ALTER TABLE {TABLE} ADD INDEX {INDEX} (taken_at), ALGORITHM=INPLACE, LOCK=NONE")


def downgrade() -> None:
    op.execute(f"ALTER TABLE {TABLE} DROP INDEX {INDEX}")
