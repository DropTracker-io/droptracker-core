"""Loot Rush: event settings, an incremental per-drop ledger, and its registry row.

The ledger is fed incrementally (one row per drop the event has seen, marked
``dirty`` until the sweep resolves it), so the per-tick cost follows the number
of NEW or CHANGED drops, never the size of the event. ``tallies`` on the parent
row holds the running per-competitor totals the standings are read from.

Registers ``loot_rush`` in ``web_event_types`` enabled but staff-only: site
staff and allowlisted test groups can create one; nobody else sees it as
creatable until the owner opens it up from /admin/event-types.

Only CREATEs new tables and inserts one registry row, so it is safe to apply
ahead of the code that uses them.
"""

import sqlalchemy as sa

from alembic import op

revision = "web176a_loot_rush"
down_revision = "web175a_stat_snapshots_taken_at_index"
branch_labels = None
depends_on = None

DESCRIPTION = (
    "Race for loot. Rank players or teams by total GP looted, or by their "
    "single biggest drop, across every source or chosen bosses."
)


def _has_registry(bind):
    # Offline (--sql) runs have no connection to inspect; prod has the table.
    return op.get_context().as_sql or sa.inspect(bind).has_table("web_event_types")


def upgrade():
    op.create_table(
        "web_event_loot_rush",
        sa.Column("event_id", sa.Integer(), nullable=False),
        sa.Column("config", sa.JSON(), nullable=False),
        sa.Column("updated_by", sa.Integer(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("roster", sa.JSON(), nullable=True),
        sa.Column("tallies", sa.JSON(), nullable=True),
        sa.Column("live_standings", sa.JSON(), nullable=True),
        sa.Column("final_standings", sa.JSON(), nullable=True),
        sa.Column("finalized_at", sa.DateTime(), nullable=True),
        sa.Column("scanned_at", sa.DateTime(), nullable=True),
        sa.Column("reconciled_at", sa.DateTime(), nullable=True),
        sa.Column("pruned_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["event_id"], ["web_events.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("event_id"),
    )
    op.create_table(
        "web_event_loot_rush_drops",
        sa.Column("event_id", sa.Integer(), nullable=False),
        sa.Column("drop_id", sa.BigInteger(), nullable=False),
        sa.Column("revision", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("received_at", sa.DateTime(), nullable=False),
        sa.Column("outcome", sa.String(length=16), nullable=False, server_default="new"),
        sa.Column("dirty", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("fingerprint", sa.String(64), nullable=True),
        sa.Column("review", sa.String(16), nullable=True),
        sa.Column("reason", sa.String(length=255), nullable=True),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint(
            "outcome IN ('new','credited','pending','excluded')", name="ck_lr_outcome"
        ),
        sa.CheckConstraint("revision >= 0", name="ck_lr_revision"),
        sa.ForeignKeyConstraint(["event_id"], ["web_event_loot_rush.event_id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("event_id", "drop_id"),
    )
    # Change hooks (moderation, hide/unhide) find a drop's ledger rows by drop.
    op.create_index("ix_lr_drop_event", "web_event_loot_rush_drops", ["drop_id", "event_id"])
    # The sweep's work queue: an event's dirty rows, oldest first.
    op.create_index(
        "ix_lr_event_dirty", "web_event_loot_rush_drops", ["event_id", "dirty", "updated_at"]
    )
    op.create_index("ix_lr_event_outcome", "web_event_loot_rush_drops", ["event_id", "outcome"])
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
    op.create_index("ix_lr_event_player", "web_event_loot_rush_credits", ["event_id", "player_id"])
    op.create_index(
        "ix_lr_event_team_drop", "web_event_loot_rush_credits", ["event_id", "team_id", "drop_id"]
    )

    if _has_registry(op.get_bind()):
        # Staff-only pilot: enabled, but only site staff and allowlisted test
        # groups may create one. Idempotent if the row already exists.
        op.execute(
            "INSERT INTO web_event_types (`key`, label, description, enabled, admin_only, sort) "
            f"SELECT 'loot_rush', 'Loot Rush', '{DESCRIPTION}', 1, 1, 9 FROM DUAL "
            "WHERE NOT EXISTS (SELECT 1 FROM web_event_types WHERE `key` = 'loot_rush')"
        )


def downgrade():
    if _has_registry(op.get_bind()):
        op.execute("DELETE FROM web_event_type_test_groups WHERE type_key = 'loot_rush'")
        op.execute("DELETE FROM web_event_types WHERE `key` = 'loot_rush'")
    op.drop_table("web_event_loot_rush_credits")
    op.drop_table("web_event_loot_rush_drops")
    op.drop_table("web_event_loot_rush")
