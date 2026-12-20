"""Event tasks set aside: a holding area in the board designers (web188a).

web_event_tasks gains ``set_aside``. A set-aside task stays in the event (the
managers can drag it back onto the board) but a board-game difficulty tile
never draws it, and the designers list it in their holding area instead of the
task palette (suggestion #284). Additive, defaulted false: nothing changes for
existing tasks.

Revision ID: web188a_event_task_set_aside
Revises: web187a_event_task_tabs
"""
import sqlalchemy as sa
from alembic import op

revision = "web188a_event_task_set_aside"
down_revision = "web187a_event_task_tabs"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "web_event_tasks",
        sa.Column("set_aside", sa.Boolean(), nullable=False, server_default="0"),
    )


def downgrade():
    op.drop_column("web_event_tasks", "set_aside")
