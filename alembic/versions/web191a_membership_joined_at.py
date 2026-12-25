"""user_group_association.joined_at: when a member joined a clan (web191a, ticket #574).

The WOM-shaped API answered every membership's createdAt with the clan's own
creation date because nothing recorded when a member joined. The column
defaults to the insert time, so every new membership dates itself. Existing
rows stay NULL (unknown) except where the roster log (group_activity, since
2026-12-05) saw the join; the WOM roster sync then moves dates back to WOM's
where those are older (db/member_join_dates.py).

Adding a nullable column is instant on MariaDB, so this is safe to apply live.
Guarded, so a re-run is harmless.

Revision ID: web191a_membership_joined_at
Revises: web190a_community_listing_sections
"""
from alembic import op
import sqlalchemy as sa

revision = "web191a_membership_joined_at"
down_revision = "web190a_community_listing_sections"
branch_labels = None
depends_on = None

TABLE = "user_group_association"


def _has_column(bind) -> bool:
    return any(c["name"] == "joined_at" for c in sa.inspect(bind).get_columns(TABLE))


def upgrade():
    bind = op.get_bind()
    if _has_column(bind):
        return
    # NULL first, so the rows that already exist are not stamped with today.
    op.execute(f"ALTER TABLE {TABLE} ADD COLUMN joined_at DATETIME NULL DEFAULT NULL")
    if sa.inspect(bind).has_table("group_activity"):
        op.execute(f"""
            UPDATE {TABLE} a
            JOIN (SELECT group_id, player_id, MAX(created_at) AS joined
                  FROM group_activity WHERE type = 'joined' GROUP BY group_id, player_id) x
              ON x.group_id = a.group_id AND x.player_id = a.player_id
            SET a.joined_at = x.joined
            WHERE a.joined_at IS NULL
        """)
    op.execute(f"ALTER TABLE {TABLE} MODIFY COLUMN joined_at DATETIME NULL DEFAULT CURRENT_TIMESTAMP")


def downgrade():
    bind = op.get_bind()
    if _has_column(bind):
        op.drop_column(TABLE, "joined_at")
