"""Event banners (suggestion #312): the uploaded picture, and which one each
Discord scheduled event already shows. Apply before upgrading the bot and API."""
import sqlalchemy as sa
from alembic import op

revision = "web196a_event_banner"
down_revision = "web195a_luck_ladder"
branch_labels = depends_on = None


def upgrade():
    op.add_column("web_events", sa.Column("banner_url", sa.String(255), nullable=True))
    op.add_column("web_event_guilds", sa.Column("cover_url", sa.String(255), nullable=True))


def downgrade():
    op.drop_column("web_event_guilds", "cover_url")
    op.drop_column("web_events", "banner_url")
