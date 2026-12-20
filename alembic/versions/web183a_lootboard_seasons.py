"""Seasonal lootboard schedule (lootboard_seasons).

Moves the season list out of code (utils/seasonal_boards.SEASONS) into a
table edited at /admin/seasonal-boards. Seeds the two holiday boards, six
days either side of the holiday:

  Christmas  25 Dec  style 81 (lootboard/themes/seasonal/christmas.png)
  Halloween  31 Oct  style 6  (lootboard/halloween.png)

Seeds look the styles up by local_url and skip any that are missing.
"""

import sqlalchemy as sa
from alembic import op

revision = "web183a_lootboard_seasons"
down_revision = "web182a_christmas_lootboard"
branch_labels = None
depends_on = None

SEEDS = (
    ("Christmas", "/store/droptracker/disc/lootboard/themes/seasonal/christmas.png", 12, 25),
    ("Halloween", "/store/droptracker/disc/lootboard/halloween.png", 10, 31),
)


def upgrade():
    op.create_table(
        "lootboard_seasons",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("name", sa.String(64), nullable=False),
        sa.Column("style_id", sa.Integer(), sa.ForeignKey("lootboards.id"), nullable=False),
        sa.Column("month", sa.SmallInteger(), nullable=False),
        sa.Column("day", sa.SmallInteger(), nullable=False),
        sa.Column("days_before", sa.SmallInteger(), nullable=False, server_default="6"),
        sa.Column("days_after", sa.SmallInteger(), nullable=False, server_default="6"),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_by", sa.Integer(), nullable=True),
    )
    conn = op.get_bind()
    for name, local_url, month, day in SEEDS:
        row = conn.execute(
            sa.text("SELECT id FROM lootboards WHERE local_url = :u ORDER BY id LIMIT 1"),
            {"u": local_url},
        ).first()
        if row is None:
            continue
        conn.execute(
            sa.text(
                "INSERT INTO lootboard_seasons (name, style_id, month, day, days_before, days_after, enabled) "
                "VALUES (:n, :s, :m, :d, 6, 6, 1)"
            ),
            {"n": name, "s": int(row[0]), "m": month, "d": day},
        )


def downgrade():
    op.drop_table("lootboard_seasons")
