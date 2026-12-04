"""web_events.partial_points_display (web169a, suggestion #261).

How a running event's standings show the partial points its teams would be
paid if it ended now (services/event_partial_points.projected_partial):
'folded' adds them to the score, 'separate' shows them beside it. Only
matters when partial_points is on; folded for every existing event.

Revision ID: web169a_event_partial_points_display
Revises: web168a_player_npc_kc_announced
"""
from alembic import op
import sqlalchemy as sa

revision = "web169a_event_partial_points_display"
down_revision = "web168a_player_npc_kc_announced"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "web_events",
        sa.Column("partial_points_display", sa.String(16), nullable=False,
                  server_default="folded"),
    )


def downgrade() -> None:
    op.drop_column("web_events", "partial_points_display")
