"""Add privacy-minimized daily campaign attribution aggregates."""
from alembic import op
import sqlalchemy as sa

revision = "0010_campaign_attribution"
down_revision = "0009_privacy_audit_purge"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "campaign_attribution",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("shop_id", sa.Integer(), sa.ForeignKey("shops.id", ondelete="CASCADE"), nullable=False),
        sa.Column("attribution_date", sa.Date(), nullable=False),
        sa.Column("campaign", sa.String(120), nullable=False),
        sa.Column("source", sa.String(80), nullable=False),
        sa.Column("medium", sa.String(80), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("attributed_orders", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("attributed_order_value", sa.Numeric(14, 2), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint(
            "shop_id", "attribution_date", "campaign", "source", "medium", "currency",
            name="uq_campaign_attribution_daily_key",
        ),
    )
    op.create_index("ix_campaign_attribution_shop_date", "campaign_attribution", ["shop_id", "attribution_date"])
    op.execute("ALTER TABLE campaign_attribution ENABLE ROW LEVEL SECURITY")
    op.execute("""
        CREATE POLICY mia_campaign_attribution_isolation ON campaign_attribution
        USING (shop_id = NULLIF(current_setting('app.shop_id', true), '')::bigint)
        WITH CHECK (shop_id = NULLIF(current_setting('app.shop_id', true), '')::bigint)
    """)


def downgrade() -> None:
    op.execute("DROP POLICY IF EXISTS mia_campaign_attribution_isolation ON campaign_attribution")
    op.execute("ALTER TABLE campaign_attribution DISABLE ROW LEVEL SECURITY")
    op.drop_index("ix_campaign_attribution_shop_date", table_name="campaign_attribution")
    op.drop_table("campaign_attribution")
