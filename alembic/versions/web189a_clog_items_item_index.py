"""Index player_clog_items by item (web189a).

The table's primary key is (player_id, item_id), so "who has the most of this
item in their collection log" was a 2.5M-row scan (~1.2s). Item pages rank
zero-value items (pets, untradeables) by that count, so add
(item_id, quantity). Built online: no lock on the table while it builds.

Revision ID: web189a_clog_items_item_index
Revises: web188a_event_task_set_aside
"""
from alembic import op

revision = "web189a_clog_items_item_index"
down_revision = "web188a_event_task_set_aside"
branch_labels = None
depends_on = None


def upgrade():
    op.execute(
        "ALTER TABLE player_clog_items "
        "ADD INDEX ix_player_clog_items_item_qty (item_id, quantity), "
        "ALGORITHM=INPLACE, LOCK=NONE"
    )


def downgrade():
    op.drop_index("ix_player_clog_items_item_qty", table_name="player_clog_items")
