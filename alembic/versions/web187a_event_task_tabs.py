"""Event task tabs: tasks split into named tabs on the event page (web187a).

web_events gains ``task_tabs`` (JSON list of {key, label}) and
``task_tabs_enabled``; web_event_tasks gains ``tab`` (a key from that list).
Additive and nullable/defaulted: existing events stay untabbed.

Revision ID: web187a_event_task_tabs
Revises: web186a_event_sites
"""
import sqlalchemy as sa
from alembic import op

revision = "web187a_event_task_tabs"
down_revision = "web186a_event_sites"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("web_events", sa.Column("task_tabs", sa.Text(), nullable=True))
    op.add_column(
        "web_events",
        sa.Column("task_tabs_enabled", sa.Boolean(), nullable=False, server_default="0"),
    )
    op.add_column("web_event_tasks", sa.Column("tab", sa.String(24), nullable=True))


def downgrade():
    op.drop_column("web_event_tasks", "tab")
    op.drop_column("web_events", "task_tabs_enabled")
    op.drop_column("web_events", "task_tabs")
