"""Add Direct-Origin deploy profiles/deployments tables

Revision ID: d1e2f3a4b5c6
Revises: c9e2a1b4d5f6
Create Date: 2026-12-12 16:45:00.000000+00:00

"""

import sqlalchemy as sa
from alembic import op

revision = "d1e2f3a4b5c6"
down_revision = "c9e2a1b4d5f6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "direct_origin_machines",
        sa.Column("linked_instance_id", sa.Uuid(), nullable=True),
    )
    op.add_column(
        "direct_origin_machines",
        sa.Column("linked_fleet_name", sa.String(length=255), nullable=True),
    )
    op.create_index(
        "ix_direct_origin_machines_linked_instance_id",
        "direct_origin_machines",
        ["linked_instance_id"],
    )

    op.create_table(
        "direct_origin_deploy_profiles",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("image", sa.String(length=512), nullable=False),
        sa.Column("port", sa.Integer(), nullable=False),
        sa.Column("configuration_json", sa.Text(), nullable=False),
        sa.Column("preflight_script_path", sa.String(length=1024), nullable=True),
        sa.Column("preflight_sha256", sa.String(length=64), nullable=True),
        sa.Column("preflight_timeout_seconds", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["project_id"], ["projects.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "project_id", "name", name="uq_direct_origin_deploy_profiles_project_name"
        ),
    )
    op.create_index(
        "ix_direct_origin_deploy_profiles_project_id",
        "direct_origin_deploy_profiles",
        ["project_id"],
    )

    op.create_table(
        "direct_origin_deployments",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("profile_id", sa.Uuid(), nullable=False),
        sa.Column("machine_id", sa.String(length=255), nullable=False),
        sa.Column("run_name", sa.String(length=255), nullable=True),
        sa.Column("run_id", sa.Uuid(), nullable=True),
        sa.Column("endpoint_id", sa.Uuid(), nullable=True),
        sa.Column("public_url", sa.String(length=512), nullable=True),
        sa.Column("hostname", sa.String(length=255), nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("preflight_exit_code", sa.Integer(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(
            ["machine_id"], ["direct_origin_machines.machine_id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["profile_id"], ["direct_origin_deploy_profiles.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(["project_id"], ["projects.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_direct_origin_deployments_project_id",
        "direct_origin_deployments",
        ["project_id"],
    )
    op.create_index(
        "ix_direct_origin_deployments_profile_id",
        "direct_origin_deployments",
        ["profile_id"],
    )
    op.create_index(
        "ix_direct_origin_deployments_machine_id",
        "direct_origin_deployments",
        ["machine_id"],
    )

    op.create_table(
        "direct_origin_deployment_logs",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("deployment_id", sa.Uuid(), nullable=False),
        sa.Column("phase", sa.String(length=32), nullable=False),
        sa.Column("chunk_index", sa.Integer(), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["deployment_id"], ["direct_origin_deployments.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_direct_origin_deployment_logs_deployment_id",
        "direct_origin_deployment_logs",
        ["deployment_id"],
    )
    op.create_index(
        "ix_direct_origin_deployment_logs_deployment_phase",
        "direct_origin_deployment_logs",
        ["deployment_id", "phase", "chunk_index"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_direct_origin_deployment_logs_deployment_phase",
        table_name="direct_origin_deployment_logs",
    )
    op.drop_index(
        "ix_direct_origin_deployment_logs_deployment_id",
        table_name="direct_origin_deployment_logs",
    )
    op.drop_table("direct_origin_deployment_logs")
    op.drop_index(
        "ix_direct_origin_deployments_machine_id", table_name="direct_origin_deployments"
    )
    op.drop_index(
        "ix_direct_origin_deployments_profile_id", table_name="direct_origin_deployments"
    )
    op.drop_index(
        "ix_direct_origin_deployments_project_id", table_name="direct_origin_deployments"
    )
    op.drop_table("direct_origin_deployments")
    op.drop_index(
        "ix_direct_origin_deploy_profiles_project_id",
        table_name="direct_origin_deploy_profiles",
    )
    op.drop_table("direct_origin_deploy_profiles")
    op.drop_index(
        "ix_direct_origin_machines_linked_instance_id",
        table_name="direct_origin_machines",
    )
    op.drop_column("direct_origin_machines", "linked_fleet_name")
    op.drop_column("direct_origin_machines", "linked_instance_id")
