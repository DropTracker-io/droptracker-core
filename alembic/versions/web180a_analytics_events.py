"""Product analytics events table (services/product_analytics.py).

Additive (one new table, no foreign keys). Nothing writes to it until the
flusher timer runs and something calls track().
"""

import sqlalchemy as sa
from alembic import op

revision = "web180a_analytics_events"
down_revision = "web179a_feature_flags"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "analytics_events",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("ts", sa.DateTime(), nullable=False),
        sa.Column("name", sa.String(40), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=True),
        sa.Column("group_id", sa.Integer(), nullable=True),
        sa.Column("anon_id", sa.String(32), nullable=True),
        sa.Column("source", sa.String(12), nullable=False),
        sa.Column("props", sa.String(1000), nullable=True),
    )
    op.create_index("idx_ae_name_ts", "analytics_events", ["name", "ts"])
    op.create_index("idx_ae_group_ts", "analytics_events", ["group_id", "ts"])
    op.create_index("idx_ae_user_ts", "analytics_events", ["user_id", "ts"])
    op.create_index("idx_ae_ts", "analytics_events", ["ts"])


def downgrade():
    op.drop_table("analytics_events")
