"""add characteristics_attempts

Revision ID: e5a7c9d1f3b4
Revises: d4f6b8c0e2a3
Create Date: 2026-12-02

Production got this table by hand (CREATE TABLE) on 2026-12-02.
"""

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

revision: str = "e5a7c9d1f3b4"
down_revision: Union[str, None] = "d4f6b8c0e2a3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "characteristics_attempts",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("external_id", sa.String(length=64), nullable=False),
        sa.Column("missing_key", sa.String(length=2000), nullable=False),
        sa.Column("filled", sa.Integer(), nullable=False),
        sa.Column("attempted_at", sa.DateTime(), nullable=False),
    )
    op.create_index(
        "ix_characteristics_attempts_external_id",
        "characteristics_attempts",
        ["external_id"],
        unique=True,
    )


def downgrade() -> None:
    op.drop_index("ix_characteristics_attempts_external_id", "characteristics_attempts")
    op.drop_table("characteristics_attempts")
