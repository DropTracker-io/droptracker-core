"""Points API (ticket #591): keys that may adjust a group's clan points.

``can_adjust_points`` lets a group key call
``POST /v2/groups/{id}/points/adjustments``, so a clan's own bot can award or
remove clan points (event attendance and the like) after its staff approve
them. Off for every existing key, so no read-only key gains write access by
this migration. Like ``can_submit``, it is granted only when a key is minted.

Revision ID: web178a_points_api_keys
Revises: web177a_event_reveal
"""
import sqlalchemy as sa
from alembic import op

revision = "web178a_points_api_keys"
down_revision = "web177a_event_reveal"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("api_keys", sa.Column(
        "can_adjust_points", sa.Boolean(), nullable=False, server_default="0"))


def downgrade() -> None:
    op.drop_column("api_keys", "can_adjust_points")
