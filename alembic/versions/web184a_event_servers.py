"""Event servers (event_servers).

Discord servers run by site staff for global events (the DropTracker
Invitational first). See db/models/event_server.py.
"""

import sqlalchemy as sa
from alembic import op

revision = "web184a_event_servers"
down_revision = "web183a_lootboard_seasons"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "event_servers",
        sa.Column("guild_id", sa.String(32), primary_key=True),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("channels", sa.Text(), nullable=True),
        sa.Column("team_voice", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_by", sa.Integer(),
                  sa.ForeignKey("users.user_id", ondelete="SET NULL"), nullable=True),
        mysql_charset="utf8mb4",
    )


def downgrade():
    op.drop_table("event_servers")
