"""add dispatch_alerts, listing_pauses and orders.quantity

Revision ID: d4f6b8c0e2a3
Revises: c3e5a7b9d1f2
Create Date: 2026-12-02

Production gets the two tables from init_db's create_all; the
orders.quantity column was added there by hand (ALTER TABLE) on
2026-12-02, since create_all never adds columns to an existing table.
"""

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

revision: str = "d4f6b8c0e2a3"
down_revision: Union[str, None] = "c3e5a7b9d1f2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "dispatch_alerts",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("order_id", sa.String(length=36), sa.ForeignKey("orders.id"), nullable=False),
        sa.Column("message_ts", sa.Text(), nullable=False),
        sa.Column("last_sent_at", sa.DateTime(), nullable=True),
        sa.Column("acknowledged_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_dispatch_alerts_order_id", "dispatch_alerts", ["order_id"], unique=True)
    op.create_table(
        "listing_pauses",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column(
            "marketplace_product_id",
            sa.String(length=36),
            sa.ForeignKey("marketplace_products.id"),
            nullable=False,
        ),
        sa.Column("reason", sa.String(length=300), nullable=False),
        sa.Column("for_competitor", sa.Boolean(), nullable=False),
        sa.Column("paused_at", sa.DateTime(), nullable=False),
    )
    op.create_index(
        "ix_listing_pauses_marketplace_product_id",
        "listing_pauses",
        ["marketplace_product_id"],
        unique=True,
    )
    op.add_column(
        "orders", sa.Column("quantity", sa.Integer(), nullable=False, server_default="1")
    )


def downgrade() -> None:
    op.drop_column("orders", "quantity")
    op.drop_index("ix_listing_pauses_marketplace_product_id", table_name="listing_pauses")
    op.drop_table("listing_pauses")
    op.drop_index("ix_dispatch_alerts_order_id", table_name="dispatch_alerts")
    op.drop_table("dispatch_alerts")
