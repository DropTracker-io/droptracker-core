"""clip_renders, clip_posts, clip_machine_runs: videos of recorder clips (web193a).

New, empty tables, so this is safe to apply live. Guarded, so a re-run is
harmless.

Revision ID: web193a_clip_videos
Revises: web192a_player_clips
"""
from alembic import op
import sqlalchemy as sa

revision = "web193a_clip_videos"
down_revision = "web192a_player_clips"
branch_labels = None
depends_on = None


def upgrade():
    has = sa.inspect(op.get_bind()).has_table
    if not has("clip_renders"):
        op.create_table(
            "clip_renders",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("clip_id", sa.String(23), nullable=False),
            sa.Column("player_id", sa.Integer(), nullable=False),
            sa.Column("names", sa.Boolean(), nullable=False, server_default=sa.text("0")),
            sa.Column("reason", sa.String(10), nullable=False),
            sa.Column("status", sa.String(10), nullable=False),
            sa.Column("tries", sa.Integer(), nullable=False, server_default=sa.text("0")),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("claimed_at", sa.DateTime(), nullable=True),
            sa.Column("finished_at", sa.DateTime(), nullable=True),
            sa.Column("seconds", sa.Integer(), nullable=True),
            sa.Column("bytes", sa.Integer(), nullable=True),
            sa.Column("error", sa.String(300), nullable=True),
            sa.UniqueConstraint("clip_id", "names", name="uq_clip_renders_clip_names"),
        )
        op.create_index("ix_clip_renders_status", "clip_renders", ["status", "id"])
        op.create_index("ix_clip_renders_player_id", "clip_renders", ["player_id"])
    if not has("clip_posts"):
        op.create_table(
            "clip_posts",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("group_id", sa.Integer(), nullable=False),
            sa.Column("player_id", sa.Integer(), nullable=False),
            sa.Column("channel_id", sa.String(20), nullable=False),
            sa.Column("message_id", sa.String(20), nullable=False),
            sa.Column("guids", sa.Text(), nullable=False),
            sa.Column("clip_id", sa.String(23), nullable=True),
            sa.Column("status", sa.String(10), nullable=False),
            sa.Column("tries", sa.Integer(), nullable=False, server_default=sa.text("0")),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("error", sa.String(300), nullable=True),
        )
        op.create_index("ix_clip_posts_status", "clip_posts", ["status", "id"])
        op.create_index("ix_clip_posts_group_id", "clip_posts", ["group_id"])
        op.create_index("ix_clip_posts_player_id", "clip_posts", ["player_id"])
    if not has("clip_machine_runs"):
        op.create_table(
            "clip_machine_runs",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("machine_id", sa.String(20), nullable=False),
            sa.Column("started_at", sa.DateTime(), nullable=False),
            sa.Column("stopped_at", sa.DateTime(), nullable=True),
            sa.UniqueConstraint("machine_id", "started_at", name="uq_clip_machine_runs_start"),
        )
        op.create_index("ix_clip_machine_runs_started_at", "clip_machine_runs", ["started_at"])


def downgrade():
    has = sa.inspect(op.get_bind()).has_table
    for table in ("clip_machine_runs", "clip_posts", "clip_renders"):
        if has(table):
            op.drop_table(table)
