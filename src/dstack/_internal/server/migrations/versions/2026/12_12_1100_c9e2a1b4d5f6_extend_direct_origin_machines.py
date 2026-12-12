"""Extend direct_origin_machines for SSH onboarding

Revision ID: c9e2a1b4d5f6
Revises: b8d4f0a2c6e1
Create Date: 2026-12-12 11:00:00.000000+00:00

"""

import sqlalchemy as sa
from alembic import op

import dstack._internal.server.models

revision = "c9e2a1b4d5f6"
down_revision = "b8d4f0a2c6e1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "direct_origin_machines",
        sa.Column("project_id", sa.Uuid(), nullable=True),
    )
    op.create_foreign_key(
        "fk_direct_origin_machines_project_id",
        "direct_origin_machines",
        "projects",
        ["project_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.create_index(
        "ix_direct_origin_machines_project_id",
        "direct_origin_machines",
        ["project_id"],
    )
    op.add_column(
        "direct_origin_machines",
        sa.Column("status", sa.String(length=32), nullable=False, server_default="saved"),
    )
    op.add_column(
        "direct_origin_machines",
        sa.Column("ssh_user", sa.String(length=128), nullable=True),
    )
    op.add_column(
        "direct_origin_machines",
        sa.Column("ssh_port", sa.Integer(), nullable=False, server_default="22"),
    )
    op.add_column(
        "direct_origin_machines",
        sa.Column(
            "ssh_private_key_encrypted",
            dstack._internal.server.models.EncryptedString(length=20000),
            nullable=True,
        ),
    )
    op.add_column(
        "direct_origin_machines",
        sa.Column("ssh_fingerprint", sa.String(length=255), nullable=True),
    )
    op.add_column(
        "direct_origin_machines",
        sa.Column("ssh_last_ok_at", sa.DateTime(), nullable=True),
    )
    op.add_column(
        "direct_origin_machines",
        sa.Column("ssh_last_error", sa.Text(), nullable=True),
    )
    op.add_column(
        "direct_origin_machines",
        sa.Column("prepare_status", sa.String(length=32), nullable=True),
    )
    op.add_column(
        "direct_origin_machines",
        sa.Column("prepare_error", sa.Text(), nullable=True),
    )
    op.add_column(
        "direct_origin_machines",
        sa.Column("prepared_at", sa.DateTime(), nullable=True),
    )
    op.add_column(
        "direct_origin_machines",
        sa.Column(
            "agent_token_encrypted",
            dstack._internal.server.models.EncryptedString(length=512),
            nullable=True,
        ),
    )
    op.add_column(
        "direct_origin_machines",
        sa.Column("agent_local_port", sa.Integer(), nullable=True),
    )
    op.add_column(
        "direct_origin_machines",
        sa.Column("agent_base_url", sa.String(length=255), nullable=True),
    )
    op.add_column(
        "direct_origin_machines",
        sa.Column(
            "control_tunnel_status",
            sa.String(length=32),
            nullable=False,
            server_default="down",
        ),
    )
    op.add_column(
        "direct_origin_machines",
        sa.Column("origin_ca_cert_id", sa.String(length=128), nullable=True),
    )
    op.add_column(
        "direct_origin_machines",
        sa.Column("origin_ca_expires_on", sa.DateTime(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("direct_origin_machines", "origin_ca_expires_on")
    op.drop_column("direct_origin_machines", "origin_ca_cert_id")
    op.drop_column("direct_origin_machines", "control_tunnel_status")
    op.drop_column("direct_origin_machines", "agent_base_url")
    op.drop_column("direct_origin_machines", "agent_local_port")
    op.drop_column("direct_origin_machines", "agent_token_encrypted")
    op.drop_column("direct_origin_machines", "prepared_at")
    op.drop_column("direct_origin_machines", "prepare_error")
    op.drop_column("direct_origin_machines", "prepare_status")
    op.drop_column("direct_origin_machines", "ssh_last_error")
    op.drop_column("direct_origin_machines", "ssh_last_ok_at")
    op.drop_column("direct_origin_machines", "ssh_fingerprint")
    op.drop_column("direct_origin_machines", "ssh_private_key_encrypted")
    op.drop_column("direct_origin_machines", "ssh_port")
    op.drop_column("direct_origin_machines", "ssh_user")
    op.drop_column("direct_origin_machines", "status")
    op.drop_index("ix_direct_origin_machines_project_id", table_name="direct_origin_machines")
    op.drop_constraint(
        "fk_direct_origin_machines_project_id",
        "direct_origin_machines",
        type_="foreignkey",
    )
    op.drop_column("direct_origin_machines", "project_id")
