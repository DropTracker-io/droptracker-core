"""Event servers: the staff role (event_servers.staff_role_id).

Members with this role may approve or decline a clan's request to join an
event from Discord (services/event_registration.py).
"""

import sqlalchemy as sa
from alembic import op

revision = "web185a_event_server_staff_role"
down_revision = "web184a_event_servers"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("event_servers", sa.Column("staff_role_id", sa.String(32), nullable=True))


def downgrade():
    op.drop_column("event_servers", "staff_role_id")
