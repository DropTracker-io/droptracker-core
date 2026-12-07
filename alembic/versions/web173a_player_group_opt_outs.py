"""Players can opt out of a group's membership (ticket #571, web173a).

One row in ``player_group_opt_outs`` stops every membership path (WOM roster
sync, RSN claims) from putting that player back in that group. See
db/models/group_opt_out.py and db/group_opt_outs.py.

Revision ID: web173a_player_group_opt_outs
Revises: web172a_group_roles
"""
from alembic import op
import sqlalchemy as sa

revision = "web173a_player_group_opt_outs"
down_revision = "web172a_group_roles"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "player_group_opt_outs",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("player_id", sa.Integer(), nullable=False),
        sa.Column("group_id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["player_id"], ["players.player_id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["group_id"], ["groups.group_id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["users.user_id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("player_id", "group_id", name="uq_player_group_opt_out"),
    )
    # player_id lookups use the unique key above (player_id leads it).
    op.create_index("ix_player_group_opt_outs_group_id", "player_group_opt_outs", ["group_id"])


def downgrade() -> None:
    op.drop_index("ix_player_group_opt_outs_group_id", table_name="player_group_opt_outs")
    op.drop_table("player_group_opt_outs")
