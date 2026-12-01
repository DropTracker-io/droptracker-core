"""dev_inbox_items: community reports tracked next to the dev tracker (web167a).

One row per support ticket or suggestion/bug thread that still needs something
from the owner: a reply, a decision, a fix, or the "it's fixed" follow-up after
a fix shipped. Rows carry the signals (who spoke last, when a fix landed, which
dev task covers it) and a derived ``state``; see services/dev_inbox.py.

Purely additive: a new table, nothing existing changes.

Revision ID: web167a_dev_inbox
Revises: web166a_ticket_scheduled_close
"""
from alembic import op
import sqlalchemy as sa

revision = "web167a_dev_inbox"
down_revision = "web166a_ticket_scheduled_close"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "dev_inbox_items",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("source", sa.String(12), nullable=False),
        sa.Column("ref_id", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(12), nullable=False),
        sa.Column("title", sa.String(300), nullable=False),
        sa.Column("reporter", sa.String(100), nullable=True),
        sa.Column("state", sa.String(24), nullable=False, server_default="awaiting_reply"),
        sa.Column("resolution", sa.String(16), nullable=True),
        sa.Column("resolution_note", sa.String(500), nullable=True),
        sa.Column("resolved_at", sa.DateTime(), nullable=True),
        sa.Column(
            "task_id",
            sa.Integer(),
            sa.ForeignKey("dev_tasks.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("fix_ref", sa.String(200), nullable=True),
        sa.Column("fixed_at", sa.DateTime(), nullable=True),
        sa.Column("acked_at", sa.DateTime(), nullable=True),
        sa.Column("opened_at", sa.DateTime(), nullable=True),
        sa.Column("last_reporter_at", sa.DateTime(), nullable=True),
        sa.Column("last_staff_at", sa.DateTime(), nullable=True),
        sa.Column("source_open", sa.Boolean(), nullable=False, server_default="1"),
        sa.Column("message_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("synced_at", sa.DateTime(), nullable=True),
        sa.UniqueConstraint("source", "ref_id", name="uix_dev_inbox_source_ref"),
    )
    op.create_index("idx_dev_inbox_state", "dev_inbox_items", ["state"])
    op.create_index("idx_dev_inbox_task", "dev_inbox_items", ["task_id"])


def downgrade() -> None:
    op.drop_index("idx_dev_inbox_task", table_name="dev_inbox_items")
    op.drop_index("idx_dev_inbox_state", table_name="dev_inbox_items")
    op.drop_table("dev_inbox_items")
