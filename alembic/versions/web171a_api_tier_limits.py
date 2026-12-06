"""API key tiers: 1.5x Wise Old Man's limits at the base, the upper tiers doubled (web171a).

Owner's decision, 2026-12-06, for offering the WOM-shaped API
(data_api/routes/wom.py) as a swap-out: Wise Old Man allows a keyed client
100 requests a minute and 20,000 a day, and our floor was below that.

Data only: three rows of ``api_key_tiers``. No key carries its own overrides,
so every key moves with its tier.

Revision ID: web171a_api_tier_limits
Revises: web170a_stat_derived
"""
from alembic import op
import sqlalchemy as sa

revision = "web171a_api_tier_limits"
down_revision = "web170a_stat_derived"
branch_labels = None
depends_on = None

# (tier, requests_per_min, cost_units_per_min, requests_per_day, max_concurrency)
_NEW = [
    ("standard", 150, 500_000, 30_000, 4),          # 1.5x WOM's 100 / 20,000
    ("elevated", 600, 1_600_000, 200_000, 8),       # doubled
    ("partner", 2_400, 6_000_000, 2_000_000, 16),   # doubled
]
_OLD = [
    ("standard", 60, 200_000, 10_000, 4),
    ("elevated", 300, 800_000, 100_000, 8),
    ("partner", 1_200, 3_000_000, 1_000_000, 16),
]


def _apply(rows) -> None:
    for tier, per_min, cost, per_day, concurrency in rows:
        op.execute(
            sa.text(
                "UPDATE api_key_tiers SET requests_per_min = :per_min, "
                "cost_units_per_min = :cost, requests_per_day = :per_day, "
                "max_concurrency = :concurrency WHERE tier_key = :tier"
            ).bindparams(per_min=per_min, cost=cost, per_day=per_day, concurrency=concurrency, tier=tier)
        )


def upgrade() -> None:
    _apply(_NEW)


def downgrade() -> None:
    _apply(_OLD)
