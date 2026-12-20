"""Christmas lootboard style.

Data only: one ``lootboards`` row for the Christmas background
(lootboard/themes/seasonal/christmas.png). Groups with ``seasonal_boards``
on are switched to it automatically from 19 to 31 December
(utils/seasonal_boards.py); anyone can also pick it like Halloween.

Idempotent on ``local_url``. The picker only lists a style once its preview
exists at static/assets/img/lootboards/{id}.png (not tracked in git).
"""

import sqlalchemy as sa
from alembic import op

revision = "web182a_christmas_lootboard"
down_revision = "web181a_guildtracker_link"
branch_labels = None
depends_on = None

LOCAL_URL = "/store/droptracker/disc/lootboard/themes/seasonal/christmas.png"


def upgrade():
    conn = op.get_bind()
    exists = conn.execute(
        sa.text("SELECT id FROM lootboards WHERE local_url = :u"), {"u": LOCAL_URL}
    ).first()
    if exists is None:
        conn.execute(
            sa.text(
                "INSERT INTO lootboards (name, category, description, local_url, date_added, date_updated) "
                "VALUES (:n, :c, :d, :u, NOW(), NOW())"
            ),
            {
                "n": "Christmas",
                "c": "default",
                "d": "A holiday-themed board for the festive season!",
                "u": LOCAL_URL,
            },
        )


def downgrade():
    op.get_bind().execute(
        sa.text("DELETE FROM lootboards WHERE local_url = :u"), {"u": LOCAL_URL}
    )
