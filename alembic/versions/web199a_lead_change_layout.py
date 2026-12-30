"""Bring the stored default "New leader" post up to date (suggestion #312).

The template row dates from before ``{lead_via_line}``, the line that says how
the lead was taken ("387 points, 96 ahead of Iron Fang", or the drop in a Loot
Sweep), so the line never showed. Only a row that still holds the old default is
changed: an edited one, and every group's own layout, is left alone."""
import json

import sqlalchemy as sa
from alembic import op

revision = "web199a_lead_change_layout"
down_revision = "web198a_event_banner"
branch_labels = depends_on = None

VIA = {"type": "text", "content": "{lead_via_line}"}
OLD = [
    {"type": "text", "content": "## \U0001F451 New leader: {team_name}"},
    {"type": "text", "content": "-# after **{task_label}**"},
    {"type": "separator"},
    {"type": "standings", "limit": 3, "title": "**Standings**"},
]
NEW = OLD[:2] + [VIA] + OLD[2:]

WHERE = "WHERE group_id = 1 AND event_id = 0 AND message_type = 'event_lead_change'"


def swap(bind, old, new):
    row = bind.execute(sa.text(
        f"SELECT layout FROM web_event_message_layouts {WHERE}")).fetchone()
    try:
        blocks = json.loads(row[0])["blocks"] if row else None
    except (KeyError, TypeError, ValueError):
        return
    if blocks == old:
        bind.execute(sa.text(f"UPDATE web_event_message_layouts SET layout = :l {WHERE}"),
                     {"l": json.dumps({"blocks": new})})


def upgrade():
    swap(op.get_bind(), OLD, NEW)


def downgrade():
    swap(op.get_bind(), NEW, OLD)
