"""Event sites: an event's own address on SITES_DOMAIN (web186a).

group_sites rows can now belong to one event (event_id), and a group may hold
one clan address plus event addresses, so the unique key on group_id becomes a
plain index (the clan-address rule is enforced by the claim route). Adds the
event-site lifecycle columns.

Also gives every active paid group tier ``event_sites_max_live = 5`` where the
tier has no value of its own (free tiers keep the registry default of 1).
Existing values are never overwritten.

Revision ID: web186a_event_sites
Revises: web185a_event_server_staff_role
"""
import json

import sqlalchemy as sa
from alembic import op

revision = "web186a_event_sites"
down_revision = "web185a_event_server_staff_role"
branch_labels = None
depends_on = None

PAID_TIER_LIVE_SITES = 5


def upgrade():
    op.add_column("group_sites", sa.Column("event_id", sa.Integer(), nullable=True))
    op.add_column("group_sites", sa.Column("expires_at", sa.DateTime(), nullable=True))
    op.add_column("group_sites", sa.Column("archived_at", sa.DateTime(), nullable=True))
    op.add_column("group_sites", sa.Column("released_at", sa.DateTime(), nullable=True))
    op.create_foreign_key(
        "fk_group_sites_event", "group_sites", "web_events", ["event_id"], ["id"]
    )
    op.create_unique_constraint("uq_group_sites_event", "group_sites", ["event_id"])
    # The group_id foreign key needs an index: create the plain one before
    # dropping the unique key that served it until now.
    op.create_index("ix_group_sites_group", "group_sites", ["group_id"])
    op.drop_constraint("uq_group_sites_group", "group_sites", type_="unique")

    conn = op.get_bind()
    rows = conn.execute(
        sa.text(
            "SELECT `key`, entitlements FROM subscription_tiers "
            "WHERE scope = 'group' AND price_cents > 0"
        )
    ).fetchall()
    for key, raw in rows:
        try:
            ents = json.loads(raw) if raw else {}
        except (TypeError, ValueError):
            continue
        if not isinstance(ents, dict) or "event_sites_max_live" in ents:
            continue
        ents["event_sites_max_live"] = PAID_TIER_LIVE_SITES
        conn.execute(
            sa.text("UPDATE subscription_tiers SET entitlements = :e WHERE `key` = :k"),
            {"e": json.dumps(ents), "k": key},
        )


def downgrade():
    # Fails while any group holds both a clan and an event address; release
    # the event sites first.
    op.execute("DELETE FROM group_sites WHERE event_id IS NOT NULL")
    op.create_unique_constraint("uq_group_sites_group", "group_sites", ["group_id"])
    op.drop_index("ix_group_sites_group", table_name="group_sites")
    op.drop_constraint("uq_group_sites_event", "group_sites", type_="unique")
    op.drop_constraint("fk_group_sites_event", "group_sites", type_="foreignkey")
    op.drop_column("group_sites", "released_at")
    op.drop_column("group_sites", "archived_at")
    op.drop_column("group_sites", "expires_at")
    op.drop_column("group_sites", "event_id")
