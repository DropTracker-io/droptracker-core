"""A switch per sort of safe death (web202a, suggestion #313).

``notify_deaths_safe`` used to cover raids, the Gauntlet, minigames and the
rest. Each now has its own group_configurations key (registry-validated, so no
schema change) and the old one keeps only what is left (db/death_filter.py).

Every group that has the old switch on gets the new ones on too, so its feed
does not change until a leader decides otherwise. Run this BEFORE the services
load the new rule, or those groups lose their raid deaths in between; to the
old code the rows mean nothing.

Data only. Inserts a row only where the group has none, so a re-run is
harmless and a leader's later choice is never overwritten.

Revision ID: web202a_death_kind_switches
Revises: web201a_clip_posters
"""
from alembic import op
import sqlalchemy as sa

revision = "web202a_death_kind_switches"
down_revision = "web201a_clip_posters"
branch_labels = None
depends_on = None

_PREFIXES = ("", "seasonal_", "hardcore_")
_NEW_KEYS = (
    "notify_deaths_raids",
    "notify_deaths_raids_entry",
    "notify_deaths_gauntlet",
    "notify_deaths_minigames",
)


def upgrade() -> None:
    conn = op.get_bind()
    for prefix in _PREFIXES:
        for key in _NEW_KEYS:
            # Truthy exactly as utils.group_config.is_truthy reads it.
            conn.execute(
                sa.text(
                    """
                    INSERT INTO group_configurations (group_id, config_key, config_value, updated_at)
                    SELECT DISTINCT gc.group_id, :new_key, '1', NOW()
                    FROM group_configurations gc
                    WHERE gc.config_key = :old_key
                      AND LOWER(TRIM(gc.config_value)) IN ('true', '1')
                      AND NOT EXISTS (
                          SELECT 1 FROM group_configurations existing
                          WHERE existing.group_id = gc.group_id
                            AND existing.config_key = :new_key
                      )
                    """
                ),
                {"old_key": f"{prefix}notify_deaths_safe", "new_key": f"{prefix}{key}"},
            )


def downgrade() -> None:
    conn = op.get_bind()
    for prefix in _PREFIXES:
        for key in _NEW_KEYS:
            conn.execute(
                sa.text("DELETE FROM group_configurations WHERE config_key = :key"),
                {"key": f"{prefix}{key}"},
            )
