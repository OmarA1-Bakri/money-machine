"""Bind a Notion build to the exact run that produced it.

Revision ID: f6a7b8c9d0e1
Revises: e5f6a7b8c9d0
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "f6a7b8c9d0e1"
down_revision = "e5f6a7b8c9d0"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("notion_builds", sa.Column("agent_run_id", postgresql.UUID(), nullable=True))
    op.create_unique_constraint(op.f("uq_agent_runs_id_job_id"), "agent_runs", ["id", "job_id"])
    op.create_foreign_key(
        op.f("fk_notion_builds_agent_run_id_agent_runs"),
        "notion_builds",
        "agent_runs",
        ["agent_run_id", "job_id"],
        ["id", "job_id"],
        ondelete="RESTRICT",
    )
    op.execute("""
        CREATE FUNCTION money_machine_protect_notion_build_run() RETURNS trigger AS $$
        BEGIN
            IF NEW.agent_run_id IS DISTINCT FROM OLD.agent_run_id THEN
                RAISE EXCEPTION 'build run linkage is write-once'
                    USING ERRCODE = 'restrict_violation';
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql;
    """)
    op.execute("""
        CREATE TRIGGER notion_builds_agent_run_is_write_once
        BEFORE UPDATE ON notion_builds
        FOR EACH ROW EXECUTE FUNCTION money_machine_protect_notion_build_run();
    """)


def downgrade() -> None:
    """Lock out new links before checking whether reversal would discard evidence."""
    op.execute("LOCK TABLE notion_builds IN ACCESS EXCLUSIVE MODE")
    if op.get_bind().scalar(
        sa.text("SELECT EXISTS (SELECT 1 FROM notion_builds WHERE agent_run_id IS NOT NULL)")
    ):
        raise RuntimeError("cannot downgrade while Notion builds retain run links")
    op.execute("DROP TRIGGER notion_builds_agent_run_is_write_once ON notion_builds")
    op.execute("DROP FUNCTION money_machine_protect_notion_build_run()")
    op.drop_constraint(
        op.f("fk_notion_builds_agent_run_id_agent_runs"), "notion_builds", type_="foreignkey"
    )
    op.drop_column("notion_builds", "agent_run_id")
    op.drop_constraint(op.f("uq_agent_runs_id_job_id"), "agent_runs", type_="unique")
