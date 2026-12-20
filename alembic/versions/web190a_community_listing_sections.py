"""community_listing_sections: staff-managed sections on the /tools page (web190a).

The four sections were hard-coded in both repos, so staff could not rename,
reorder, add or remove them. They move to a table, edited from the page.

Seeds the original sections with the same titles and order, except "Running
an event" when no listing uses it: the owner asked for it to go (we have our
own event system). If a listing does sit in it, it is seeded too so nothing
loses its place, and staff can move the listing and then delete the section.

New table only, so it is safe to apply live. Guarded, so a re-run is harmless.

Revision ID: web190a_community_listing_sections
Revises: web189a_clog_items_item_index
"""
from alembic import op
import sqlalchemy as sa

revision = "web190a_community_listing_sections"
down_revision = "web189a_clog_items_item_index"
branch_labels = None
depends_on = None

# Same titles, blurbs and order the web's lib/tools-directory.ts carried.
SEED = [
    {"slug": "events", "title": "Running an event",
     "blurb": "Tools for planning and running clan events.", "sort_order": 10},
    {"slug": "progress", "title": "Tracking progress",
     "blurb": "See how you and your clan are doing over time.", "sort_order": 20},
    {"slug": "clans", "title": "Finding a clan",
     "blurb": "Places to find a clan, meet other players, or get involved.", "sort_order": 30},
    {"slug": "foundations", "title": "What we build on",
     "blurb": "Projects The DropTracker relies on every day.", "sort_order": 40},
]
# Dropped from the seed unless a listing still uses it.
DROP_IF_EMPTY = {"events"}


def upgrade():
    bind = op.get_bind()
    if sa.inspect(bind).has_table("community_listing_sections"):
        return
    sections = op.create_table(
        "community_listing_sections",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("slug", sa.String(24), nullable=False),
        sa.Column("title", sa.String(60), nullable=False),
        sa.Column("blurb", sa.String(200), nullable=True),
        sa.Column("sort_order", sa.Integer(), nullable=False, server_default="100"),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("slug", name="uq_community_listing_sections_slug"),
    )
    used = {
        row[0]
        for row in bind.execute(sa.text("SELECT DISTINCT section FROM community_listings"))
    }
    op.bulk_insert(
        sections,
        [row for row in SEED if row["slug"] not in DROP_IF_EMPTY or row["slug"] in used],
    )


def downgrade():
    op.drop_table("community_listing_sections")
