"""How many minutes before the start the bot creates the Discord event for the
"on_activate" policy (suggestion #312). NULL = the default (10). Apply before
upgrading the bot, the events worker and the API."""
import sqlalchemy as sa
from alembic import op

revision = "web200a_discord_event_lead"
down_revision = "web199a_lead_change_layout"
branch_labels = depends_on = None


def upgrade():
    op.add_column("web_events", sa.Column("discord_event_lead", sa.Integer(), nullable=True))


def downgrade():
    op.drop_column("web_events", "discord_event_lead")
