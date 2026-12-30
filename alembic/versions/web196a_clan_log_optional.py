"""Clan Log: optional sections (web196a, suggestion #112).

Every collection log page can sit on a clan's board, but most are off until
the clan turns them on. ``optional`` marks those sections. Apply before the
code that reads it, and seed the new sections only after that code is live:
older code shows every enabled section to every clan.
"""
import sqlalchemy as sa
from alembic import op

revision = "web196a_clan_log_optional"
down_revision = "web195a_luck_ladder"
branch_labels = depends_on = None


def upgrade():
    op.add_column("clan_log_sections", sa.Column(
        "optional", sa.Boolean(), nullable=False, server_default="0"))


def downgrade():
    # Without the flag these would show on every board.
    op.execute("UPDATE clan_log_sections SET enabled = 0 WHERE optional = 1")
    op.drop_column("clan_log_sections", "optional")
