"""group_submit_cards: a clan's own Submit cards, up to ten (web194a, suggestion #307).

A new, empty table, so this is safe to apply live. The single card a clan
could have before lives in group_configurations; the core bot moves it over
on its first pass (services/submit_panel_discord.import_settings).

Revision ID: web194a_submit_cards
Revises: web193a_clip_videos
"""
from alembic import op
import sqlalchemy as sa

revision = "web194a_submit_cards"
down_revision = "web193a_clip_videos"
branch_labels = None
depends_on = None


def upgrade():
    if sa.inspect(op.get_bind()).has_table("group_submit_cards"):
        return
    op.create_table(
        "group_submit_cards",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("group_id", sa.Integer(),
                  sa.ForeignKey("groups.group_id", ondelete="CASCADE"), nullable=False),
        sa.Column("channel_id", sa.String(32), nullable=False),
        sa.Column("title", sa.String(100), nullable=False, server_default=""),
        sa.Column("message", sa.String(1000), nullable=False, server_default=""),
        sa.Column("button_label", sa.String(80), nullable=False, server_default=""),
        sa.Column("color", sa.String(7), nullable=False, server_default=""),
        sa.Column("posted_channel_id", sa.String(32), nullable=True),
        sa.Column("posted_message_id", sa.String(32), nullable=True),
        sa.Column("posted_variant", sa.String(32), nullable=True),
        sa.Column("deleted_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_group_submit_cards_group", "group_submit_cards", ["group_id"])


def downgrade():
    if sa.inspect(op.get_bind()).has_table("group_submit_cards"):
        op.drop_table("group_submit_cards")
