"""add web_price_checks

Revision ID: f6b8d0e2a4c5
Revises: e5a7c9d1f3b4
Create Date: 2026-12-18
"""

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

revision: str = "f6b8d0e2a4c5"
down_revision: Union[str, None] = "e5a7c9d1f3b4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "web_price_checks",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("product_id", sa.String(length=36), sa.ForeignKey("products.id"), nullable=False),
        sa.Column("query", sa.String(length=200), nullable=False),
        sa.Column("cheapest_price", sa.Numeric(14, 2), nullable=True),
        sa.Column("matches", sa.Integer(), nullable=False),
        sa.Column("checked_at", sa.DateTime(), nullable=False),
    )
    op.create_index(
        "ix_web_price_checks_product_id", "web_price_checks", ["product_id"], unique=True
    )


def downgrade() -> None:
    op.drop_index("ix_web_price_checks_product_id", "web_price_checks")
    op.drop_table("web_price_checks")
