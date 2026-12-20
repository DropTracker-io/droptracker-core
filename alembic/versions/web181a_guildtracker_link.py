"""GuildTracker link + main accounts (dev-tracker #47).

Additive: eight new tables, nothing existing changes. Nothing writes to them
until the `guildtracker_link` flag is on for a clan and the key is set.

user_id columns are NOT auto-increment: user_id 0 is a real account and MySQL
would turn an inserted 0 into a fresh id on an AUTO_INCREMENT column.
"""

import sqlalchemy as sa
from alembic import op

revision = "web181a_guildtracker_link"
down_revision = "web180a_analytics_events"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "guildtracker_links",
        sa.Column("group_id", sa.Integer(), sa.ForeignKey("groups.group_id", ondelete="CASCADE"),
                  primary_key=True, autoincrement=False),
        sa.Column("guild_id", sa.String(32), nullable=False),
        sa.Column("connected", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("scopes", sa.String(255), nullable=False, server_default=""),
        sa.Column("connected_at", sa.DateTime(), nullable=True),
        sa.Column("disconnected_at", sa.DateTime(), nullable=True),
        sa.Column("bot_present", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("last_seen_at", sa.DateTime(), nullable=True),
        sa.Column("last_error", sa.String(300), nullable=True),
        sa.Column("names_source", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("names_off_at", sa.DateTime(), nullable=True),
        sa.Column("last_full_sync_at", sa.DateTime(), nullable=True),
        sa.Column("resync_requested_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_gt_links_guild", "guildtracker_links", ["guild_id"])

    op.create_table(
        "guildtracker_state",
        sa.Column("key", sa.String(64), primary_key=True),
        sa.Column("value", sa.String(255), nullable=False, server_default=""),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )

    op.create_table(
        "guildtracker_name_issues",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("group_id", sa.Integer(), sa.ForeignKey("groups.group_id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("discord_user_id", sa.String(32), nullable=False),
        sa.Column("kind", sa.String(24), nullable=False),
        sa.Column("detail", sa.String(255), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("group_id", "discord_user_id", "kind", name="uq_gt_issue"),
    )
    op.create_index("ix_gt_issue_group", "guildtracker_name_issues", ["group_id", "kind"])

    op.create_table(
        "guildtracker_name_state",
        sa.Column("group_id", sa.Integer(), sa.ForeignKey("groups.group_id", ondelete="CASCADE"),
                  primary_key=True, autoincrement=False),
        sa.Column("discord_user_id", sa.String(32), primary_key=True),
        sa.Column("ign", sa.String(64), nullable=False),
        sa.Column("alts", sa.Text(), nullable=True),
        sa.Column("pushed_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )

    op.create_table(
        "voice_point_carry",
        sa.Column("group_id", sa.Integer(), sa.ForeignKey("groups.group_id", ondelete="CASCADE"),
                  primary_key=True, autoincrement=False),
        sa.Column("discord_user_id", sa.String(32), primary_key=True),
        sa.Column("carry_seconds", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("day", sa.Date(), nullable=True),
        sa.Column("points_today", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("seconds_today", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("ledger_row_id", sa.Integer(), nullable=True),
        sa.Column("ledger_player_id", sa.Integer(), nullable=True),
        sa.Column("month", sa.String(6), nullable=True),
        sa.Column("month_seconds", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("month_points", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )

    op.create_table(
        "voice_point_pieces",
        sa.Column("group_id", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("piece_id", sa.BigInteger(), primary_key=True, autoincrement=False),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_vpp_created", "voice_point_pieces", ["created_at"])

    op.create_table(
        "user_main_choices",
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.user_id", ondelete="CASCADE"),
                  primary_key=True, autoincrement=False),
        sa.Column("player_id", sa.Integer(), sa.ForeignKey("players.player_id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )

    op.create_table(
        "user_group_mains",
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.user_id", ondelete="CASCADE"),
                  primary_key=True, autoincrement=False),
        sa.Column("group_id", sa.Integer(), sa.ForeignKey("groups.group_id", ondelete="CASCADE"),
                  primary_key=True, autoincrement=False),
        sa.Column("player_id", sa.Integer(), sa.ForeignKey("players.player_id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("computed_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_ugm_group", "user_group_mains", ["group_id"])


def downgrade():
    for table in ("user_group_mains", "user_main_choices", "voice_point_pieces",
                  "voice_point_carry", "guildtracker_name_state", "guildtracker_name_issues",
                  "guildtracker_state", "guildtracker_links"):
        op.drop_table(table)
