"""player_clips: clips uploaded by the RuneLite plugin's recorder (web192a).

A new, empty table, so this is safe to apply live. Guarded, so a re-run is
harmless.

Revision ID: web192a_player_clips
Revises: web191a_membership_joined_at
"""
from alembic import op
import sqlalchemy as sa

revision = "web192a_player_clips"
down_revision = "web191a_membership_joined_at"
branch_labels = None
depends_on = None

TABLE = "player_clips"


def upgrade():
    if sa.inspect(op.get_bind()).has_table(TABLE):
        return
    op.create_table(
        TABLE,
        sa.Column("id", sa.String(23), primary_key=True),
        sa.Column("player_id", sa.Integer(), sa.ForeignKey("players.player_id"), nullable=False),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.user_id"), nullable=False),
        sa.Column("custom", sa.Boolean(), nullable=False, server_default=sa.text("0")),
        sa.Column("moments", sa.Text(), nullable=False),
        sa.Column("guid", sa.String(120), nullable=True),
        sa.Column("seconds", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("bytes", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_player_clips_player_created", TABLE, ["player_id", "created_at"])
    op.create_index("ix_player_clips_user_id", TABLE, ["user_id"])
    op.create_index("ix_player_clips_guid", TABLE, ["guid"])


def downgrade():
    if sa.inspect(op.get_bind()).has_table(TABLE):
        op.drop_table(TABLE)
