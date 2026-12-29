"""Luck Ladder for eligible clan organizers. Apply before upgrading the workers and API."""
import sqlalchemy as sa
from alembic import op

revision = "web195a_luck_ladder"
down_revision = "web194a_cards_lightning"
branch_labels = depends_on = None


def upgrade():
    op.create_table(
        "web_event_luck_ladder",
        sa.Column("event_id", sa.Integer, sa.ForeignKey("web_events.id", ondelete="CASCADE"),
                  primary_key=True),
        sa.Column("revision", sa.Integer, nullable=False),
        sa.Column("config", sa.JSON, nullable=False),
        sa.Column("roster", sa.JSON),
        sa.Column("decisions", sa.JSON),
        sa.Column("board", sa.JSON),
        sa.Column("queue", sa.JSON),
        sa.Column("frozen", sa.JSON),
        sa.Column("finalized_at", sa.DateTime),
    )
    op.execute(
        "INSERT INTO web_event_types (`key`, label, description, enabled, admin_only, sort) "
        "VALUES ('luck_ladder','Luck Ladder','Race for the most or least GP within fixed "
        "kill limits at each boss. Play solo or in teams.',1,0,10)"
    )


def downgrade():
    op.execute("DELETE FROM web_event_type_test_groups WHERE type_key = 'luck_ladder'")
    op.execute("DELETE FROM web_event_types WHERE `key` = 'luck_ladder'")
    op.drop_table("web_event_luck_ladder")
