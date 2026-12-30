"""Bot uptime history (web197a): the durable copy of the per-minute record in
Redis behind the homepage's bot card (services/bot_presence.py)."""
import sqlalchemy as sa
from alembic import op

revision = "web197a_bot_uptime_days"
down_revision = "web196a_clan_log_optional"
branch_labels = depends_on = None


def upgrade():
    op.create_table(
        "bot_uptime_days",
        sa.Column("day", sa.Date(), primary_key=True),
        sa.Column("first_minute", sa.SmallInteger(), nullable=False, server_default="0"),
        sa.Column("up", sa.LargeBinary(180), nullable=False),
    )


def downgrade():
    op.drop_table("bot_uptime_days")
