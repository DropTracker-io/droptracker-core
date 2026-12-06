"""Group roles + role members (suggestion #275, phase 1).

Groups get named roles holding permission flags (db/models/web.GroupRole) and a
member table (GroupRoleMember). Phase 1 only writes these beside the existing
grants (group_admins admin rows, group_event_managers, authed_users); nothing
reads them for access yet. Rows are created lazily and by
scripts/group_roles_sync.py, so this migration only creates the tables.

group_role_members has no FK onto groups on purpose: it hangs off group_roles
(ON DELETE CASCADE), so scripts/purge_group.py and the group export find it
once, as a grandchild.

Revision ID: web172a_group_roles
Revises: web171a_api_tier_limits
"""
from alembic import op
import sqlalchemy as sa

revision = "web172a_group_roles"
down_revision = "web171a_api_tier_limits"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "group_roles",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("group_id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(64), nullable=False),
        sa.Column("color", sa.String(7), nullable=True),
        sa.Column("position", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("system_key", sa.String(32), nullable=True),
        sa.Column("permissions", sa.Text(), nullable=True),
        sa.Column("created_by", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["group_id"], ["groups.group_id"]),
        sa.ForeignKeyConstraint(["created_by"], ["users.user_id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("group_id", "system_key", name="uix_group_role_system"),
        sa.UniqueConstraint("group_id", "name", name="uix_group_role_name"),
    )
    op.create_table(
        "group_role_members",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("role_id", sa.Integer(), nullable=False),
        sa.Column("group_id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=True),
        sa.Column("discord_id", sa.String(32), nullable=True),
        sa.Column("granted_by", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["role_id"], ["group_roles.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["users.user_id"]),
        sa.ForeignKeyConstraint(["granted_by"], ["users.user_id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("role_id", "user_id", name="uix_group_role_member_user"),
        sa.UniqueConstraint("role_id", "discord_id", name="uix_group_role_member_discord"),
    )
    op.create_index("idx_group_role_member_group_user", "group_role_members",
                    ["group_id", "user_id"])
    op.create_index("idx_group_role_member_group_discord", "group_role_members",
                    ["group_id", "discord_id"])
    op.create_index("idx_group_role_member_user", "group_role_members", ["user_id"])


def downgrade() -> None:
    op.drop_index("idx_group_role_member_user", table_name="group_role_members")
    op.drop_index("idx_group_role_member_group_discord", table_name="group_role_members")
    op.drop_index("idx_group_role_member_group_user", table_name="group_role_members")
    op.drop_table("group_role_members")
    op.drop_table("group_roles")
