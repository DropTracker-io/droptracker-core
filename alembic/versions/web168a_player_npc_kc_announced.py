"""player_npc_kc.announced_kc: let a stored kill count be corrected (web168a).

``kill_count`` did two jobs. It was the player's kill count at a boss, and it
was the memory of how far kill-count milestones had been announced, which is
why it could only ever rise. The plugin's count is an estimate, so some stored
counts sat above the game's own (179 of 80,091 on 2026-12-02), and they could
not be brought down without announcing a milestone a second time.

``announced_kc`` takes the second job: the highest count ever seen for the
pair. NULL means it has never been above ``kill_count``.

Purely additive: one nullable column.

Revision ID: web168a_player_npc_kc_announced
Revises: web167a_dev_inbox
"""
from alembic import op
import sqlalchemy as sa

revision = "web168a_player_npc_kc_announced"
down_revision = "web167a_dev_inbox"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("player_npc_kc", sa.Column("announced_kc", sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column("player_npc_kc", "announced_kc")
