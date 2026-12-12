"""Opt-in event reveal. Apply before deploying the API and workers."""

import sqlalchemy as sa
from alembic import op

revision = "web177a_event_reveal"
down_revision = "web176a_loot_rush"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("web_events", sa.Column("hide_until_start", sa.Boolean(),
                                         nullable=False, server_default=sa.false()))


def downgrade():
    op.drop_column("web_events", "hide_until_start")
