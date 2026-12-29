"""Submit cards (suggestion #307) and lightning rounds (suggestion #306) (web194a).

New, empty tables, so this is safe to apply live. The single Submit card a clan
could have before lives in group_configurations; the core bot moves it over
on its first pass (services/submit_panel_discord.import_settings).

Revision ID: web194a_cards_lightning
Revises: web193a_clip_videos
"""
from alembic import op
import sqlalchemy as sa

revision = "web194a_cards_lightning"
down_revision = "web193a_clip_videos"
branch_labels = None
depends_on = None


def _submit_cards():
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


def _rounds():
    op.create_table(
        "web_event_lightning_rounds",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("event_id", sa.Integer(),
                  sa.ForeignKey("web_events.id", ondelete="CASCADE"), nullable=False),
        sa.Column("title", sa.String(100), nullable=False),
        sa.Column("description", sa.String(500), nullable=False, server_default=""),
        sa.Column("starts_at", sa.DateTime(), nullable=False),
        sa.Column("ends_at", sa.DateTime(), nullable=False),
        sa.Column("credit_multiplier", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("points_multiplier", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("first_points", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("scope", sa.Text(), nullable=True),
        sa.Column("announced_at", sa.DateTime(), nullable=True),
        sa.Column("winner_team_id", sa.Integer(), nullable=True),
        sa.Column("winner_player_id", sa.Integer(), nullable=True),
        sa.Column("winner_completion_id", sa.Integer(), nullable=True),
        sa.Column("created_by", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_event_lightning_round", "web_event_lightning_rounds",
                    ["event_id", "starts_at"])


def _awards():
    op.create_table(
        "web_event_lightning_awards",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("round_id", sa.Integer(),
                  sa.ForeignKey("web_event_lightning_rounds.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("event_id", sa.Integer(), nullable=False),
        sa.Column("task_id", sa.Integer(), nullable=False),
        sa.Column("team_id", sa.Integer(), nullable=True),
        sa.Column("player_id", sa.Integer(), nullable=True),
        sa.Column("completion_id", sa.Integer(), nullable=False),
        sa.Column("extra_credit", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("points", sa.Float(), nullable=False, server_default="0"),
        sa.Column("first_points", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("laps", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("troops", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("bonus_completion_id", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("uq_event_lightning_award", "web_event_lightning_awards",
                    ["round_id", "completion_id"], unique=True)
    op.create_index("ix_event_lightning_award_completion", "web_event_lightning_awards",
                    ["completion_id"])
    op.create_index("ix_event_lightning_award_task", "web_event_lightning_awards",
                    ["event_id", "task_id", "team_id"])


# In creation order: awards point at rounds.
TABLES = (("group_submit_cards", _submit_cards),
          ("web_event_lightning_rounds", _rounds),
          ("web_event_lightning_awards", _awards))


def upgrade():
    present = sa.inspect(op.get_bind())
    for name, create in TABLES:
        if not present.has_table(name):
            create()


def downgrade():
    present = sa.inspect(op.get_bind())
    for name, _create in reversed(TABLES):
        if present.has_table(name):
            op.drop_table(name)
