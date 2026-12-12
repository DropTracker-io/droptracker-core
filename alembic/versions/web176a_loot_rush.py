"""Loot Rush draft settings and per-drop credits. No event activation."""

import sqlalchemy as sa

from alembic import op

revision = "web176a_loot_rush"
down_revision = "web175a_stat_snapshots_taken_at_index"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "web_event_loot_rush",
        sa.Column("event_id", sa.Integer(), nullable=False),
        sa.Column("config", sa.JSON(), nullable=False),
        sa.Column("updated_by", sa.Integer(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("roster", sa.JSON(), nullable=True),
        sa.Column("live_standings", sa.JSON(), nullable=True),
        sa.Column("final_standings", sa.JSON(), nullable=True),
        sa.Column("finalized_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["event_id"], ["web_events.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("event_id"),
    )
    op.create_table(
        "web_event_loot_rush_drops",
        sa.Column("event_id", sa.Integer(), nullable=False),
        sa.Column("drop_id", sa.BigInteger(), nullable=False),
        sa.Column("revision", sa.BigInteger(), nullable=False),
        sa.Column("received_at", sa.DateTime(), nullable=False),
        sa.Column("outcome", sa.String(length=16), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=True),
        sa.Column("review", sa.String(16), nullable=True),
        sa.Column("evidence_player_id", sa.Integer(), nullable=True),
        sa.Column("reason", sa.String(length=255), nullable=True),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint(
            "outcome IN ('solo','split','pending','excluded')", name="ck_lr_outcome"
        ),
        sa.CheckConstraint("revision >= 0", name="ck_lr_revision"),
        sa.ForeignKeyConstraint(["event_id"], ["web_event_loot_rush.event_id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("event_id", "drop_id"),
    )
    op.create_index(
        "ix_lr_drop_event", "web_event_loot_rush_drops", ["drop_id", "event_id"], unique=False
    )
    op.create_index(
        "ix_lr_event_outcome", "web_event_loot_rush_drops", ["event_id", "outcome"], unique=False
    )
    op.create_table(
        "web_event_loot_rush_credits",
        sa.Column("event_id", sa.Integer(), nullable=False),
        sa.Column("drop_id", sa.BigInteger(), nullable=False),
        sa.Column("player_id", sa.Integer(), nullable=False),
        sa.Column("team_id", sa.Integer(), nullable=True),
        sa.Column("gp", sa.BigInteger(), nullable=False),
        sa.CheckConstraint("gp >= 0", name="ck_lr_gp"),
        sa.ForeignKeyConstraint(
            ["event_id", "drop_id"],
            ["web_event_loot_rush_drops.event_id", "web_event_loot_rush_drops.drop_id"],
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("event_id", "drop_id", "player_id"),
    )
    op.create_index(
        "ix_lr_event_player", "web_event_loot_rush_credits", ["event_id", "player_id"], unique=False
    )
    op.create_index(
        "ix_lr_event_team_drop",
        "web_event_loot_rush_credits",
        ["event_id", "team_id", "drop_id"],
        unique=False,
    )


def downgrade():
    op.drop_table("web_event_loot_rush_credits")
    op.drop_table("web_event_loot_rush_drops")
    op.drop_table("web_event_loot_rush")
