"""Records, achievements, name changes and group activity (web170a).

What the Wise Old Man shaped API (data_api/routes/wom.py) serves beyond raw
stats: a player's best gains per period, the achievements they hold, the
names they have had, and who joined or left a clan. See
db/models/stat_derived.py.

Purely additive: four new tables, nothing existing changes.

Revision ID: web170a_stat_derived
Revises: web169a_event_partial_points_display
"""
from alembic import op
import sqlalchemy as sa

revision = "web170a_stat_derived"
down_revision = "web169a_event_partial_points_display"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "player_records",
        sa.Column("player_id", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("period", sa.String(8), primary_key=True),
        sa.Column("metric", sa.String(40), primary_key=True),
        sa.Column("value", sa.Float(53), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_player_records_board", "player_records", ["period", "metric", "value"])
    op.create_table(
        "player_achievements",
        sa.Column("player_id", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("name", sa.String(64), primary_key=True),
        sa.Column("metric", sa.String(40), nullable=False),
        sa.Column("measure", sa.String(12), nullable=False),
        sa.Column("threshold", sa.BigInteger(), nullable=False),
        sa.Column("achieved_at", sa.DateTime(), nullable=True),
        sa.Column("accuracy", sa.BigInteger(), nullable=True),
        sa.Column("recorded_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_player_achievements_recent", "player_achievements", ["achieved_at"])
    op.create_table(
        "player_name_changes",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("player_id", sa.Integer(), nullable=False),
        sa.Column("old_name", sa.String(20), nullable=False),
        sa.Column("new_name", sa.String(20), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_player_name_changes_player", "player_name_changes", ["player_id", "created_at"])
    op.create_index("ix_player_name_changes_recent", "player_name_changes", ["created_at"])
    op.create_table(
        "group_activity",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("group_id", sa.Integer(), nullable=False),
        sa.Column("player_id", sa.Integer(), nullable=False),
        sa.Column("type", sa.String(12), nullable=False),
        sa.Column("role", sa.String(40), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_group_activity_group", "group_activity", ["group_id", "created_at"])


def downgrade() -> None:
    op.drop_table("group_activity")
    op.drop_table("player_name_changes")
    op.drop_table("player_achievements")
    op.drop_table("player_records")
