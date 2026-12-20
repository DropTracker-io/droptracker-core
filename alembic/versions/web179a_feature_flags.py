"""Feature flags: per-flag rollout state and user/group targets.

Additive (two new tables). Apply before deploying the API; flags with no row
read their code default, so nothing changes until a flag is set.
"""

import sqlalchemy as sa
from alembic import op

revision = "web179a_feature_flags"
down_revision = "web178a_points_api_keys"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "feature_flags",
        sa.Column("key", sa.String(64), primary_key=True),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("staff", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("rollout_percent", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_by", sa.Integer(),
                  sa.ForeignKey("users.user_id", ondelete="SET NULL"), nullable=True),
    )
    op.create_table(
        "feature_flag_targets",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("flag_key", sa.String(64),
                  sa.ForeignKey("feature_flags.key", ondelete="CASCADE"), nullable=False),
        sa.Column("target_type", sa.String(8), nullable=False),
        sa.Column("target_id", sa.Integer(), nullable=False),
        sa.Column("note", sa.String(120), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("created_by", sa.Integer(),
                  sa.ForeignKey("users.user_id", ondelete="SET NULL"), nullable=True),
        sa.UniqueConstraint("flag_key", "target_type", "target_id", name="uq_ffs_target"),
    )
    op.create_index("idx_fft_target", "feature_flag_targets", ["target_type", "target_id"])


def downgrade():
    op.drop_index("idx_fft_target", table_name="feature_flag_targets")
    op.drop_table("feature_flag_targets")
    op.drop_table("feature_flags")
