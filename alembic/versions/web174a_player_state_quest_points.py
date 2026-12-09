"""Quest points as the game reports them, from account sync (ticket #574, web174a).

The plugin (6.1.32+) sends the quest-point varp with each state snapshot. Until
now the Data API could only read quest points out of quest-completion
notifications, so a player who had not finished a quest with the plugin running
got a full quest list and a null ``quest_points``. Both columns are nullable: an
older client sends nothing, and nothing is the honest value for it.

Revision ID: web174a_player_state_quest_points
Revises: web173a_player_group_opt_outs
"""
from alembic import op
import sqlalchemy as sa

revision = "web174a_player_state_quest_points"
down_revision = "web173a_player_group_opt_outs"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("player_state", sa.Column("quest_points", sa.SmallInteger(), nullable=True))
    op.add_column("player_state", sa.Column("quest_points_at", sa.DateTime(), nullable=True))


def downgrade() -> None:
    op.drop_column("player_state", "quest_points_at")
    op.drop_column("player_state", "quest_points")
