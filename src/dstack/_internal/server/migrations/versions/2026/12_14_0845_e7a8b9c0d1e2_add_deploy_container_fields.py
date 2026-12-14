"""Add managed-container fields to direct_origin_deployments

Revision ID: e7a8b9c0d1e2
Revises: d1e2f3a4b5c6
Create Date: 2026-12-14 08:45:00.000000+00:00

"""

import sqlalchemy as sa
from alembic import op

revision = "e7a8b9c0d1e2"
down_revision = "d1e2f3a4b5c6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "direct_origin_deployments",
        sa.Column("container_id", sa.String(length=128), nullable=True),
    )
    op.add_column(
        "direct_origin_deployments",
        sa.Column("host_port", sa.Integer(), nullable=True),
    )
    op.add_column(
        "direct_origin_deployments",
        sa.Column("private_target", sa.String(length=255), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("direct_origin_deployments", "private_target")
    op.drop_column("direct_origin_deployments", "host_port")
    op.drop_column("direct_origin_deployments", "container_id")
