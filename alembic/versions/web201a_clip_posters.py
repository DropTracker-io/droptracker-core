"""Preview pictures of recorder clips, and clips without an owner (web201a).

Existing clips become "wanted" like new ones, so the render machines work
through them by themselves. A small table, so this is safe to apply live, and
the code before it ignores the columns. Apply it BEFORE that code changes:
every read of a clip names them.

``user_id`` may be NULL now: a clan member nobody has claimed can save clips
too (``db.clip_access``).

Revision ID: web201a_clip_posters
Revises: web200a_discord_event_lead
"""
import sqlalchemy as sa
from alembic import op

revision = "web201a_clip_posters"
down_revision = "web200a_discord_event_lead"
branch_labels = depends_on = None


def upgrade():
    op.alter_column("player_clips", "user_id", existing_type=sa.Integer(), nullable=True)
    op.add_column("player_clips", sa.Column("poster", sa.String(8), nullable=False, server_default="wanted"))
    op.add_column("player_clips", sa.Column("poster_tries", sa.Integer(), nullable=False, server_default="0"))
    op.add_column("player_clips", sa.Column("poster_at", sa.DateTime(), nullable=True))
    op.create_index("ix_player_clips_poster", "player_clips", ["poster", "created_at"])


def downgrade():
    op.drop_index("ix_player_clips_poster", table_name="player_clips")
    op.drop_column("player_clips", "poster_at")
    op.drop_column("player_clips", "poster_tries")
    op.drop_column("player_clips", "poster")
    # Fails while there are clips without an owner: delete those first.
    op.alter_column("player_clips", "user_id", existing_type=sa.Integer(), nullable=False)
