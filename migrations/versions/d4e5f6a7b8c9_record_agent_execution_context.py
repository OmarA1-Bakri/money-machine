"""Record A07 authorization context at durable agent run start.

The execution context is start evidence. It is written once with the active run and can
never be changed afterwards: the trigger below refuses any UPDATE that would alter it,
including retrofitting a value onto a historical ``NULL`` row, and also refuses changes to
the stamped start time and the run's identity. Terminal updates (status, output, error,
completion, usage and validation fields) remain permitted, which is what finalizing an
interrupted run needs. A downgrade refuses to drop start evidence that is still present.

Revision ID: d4e5f6a7b8c9
Revises: c3d4e5f6a7b8
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "d4e5f6a7b8c9"
down_revision = "c3d4e5f6a7b8"
branch_labels = None
depends_on = None

PROTECT_START_FUNCTION = "money_machine_protect_agent_run_start"
START_WRITE_ONCE_TRIGGER = "agent_runs_start_is_write_once"
"""Names asserted by the schema-manifest and live-migration tests."""

PROTECT_START_FUNCTION_SQL = """
CREATE OR REPLACE FUNCTION money_machine_protect_agent_run_start() RETURNS trigger AS $$
BEGIN
    IF (
        NEW.id,
        NEW.job_id,
        NEW.agent_definition_id,
        NEW.agent_id,
        NEW.agent_definition_version,
        NEW.prompt_version_id,
        NEW.prompt_reference,
        NEW.prompt_sha256,
        NEW.run_number,
        NEW.job_attempt,
        NEW.lease_owner,
        NEW.model,
        NEW.input_hash,
        NEW.started_at,
        NEW.execution_context
    ) IS DISTINCT FROM (
        OLD.id,
        OLD.job_id,
        OLD.agent_definition_id,
        OLD.agent_id,
        OLD.agent_definition_version,
        OLD.prompt_version_id,
        OLD.prompt_reference,
        OLD.prompt_sha256,
        OLD.run_number,
        OLD.job_attempt,
        OLD.lease_owner,
        OLD.model,
        OLD.input_hash,
        OLD.started_at,
        OLD.execution_context
    ) THEN
        RAISE EXCEPTION
            'agent_runs start evidence, start time, and identity are write-once; % is refused',
            TG_OP
            USING ERRCODE = 'restrict_violation';
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
"""
"""Refuses any update of the start record while leaving terminal columns mutable."""

START_WRITE_ONCE_TRIGGER_SQL = f"""
CREATE TRIGGER {START_WRITE_ONCE_TRIGGER}
BEFORE UPDATE ON agent_runs
FOR EACH ROW EXECUTE FUNCTION {PROTECT_START_FUNCTION}();
"""


def upgrade() -> None:
    op.add_column(
        "agent_runs",
        sa.Column("execution_context", postgresql.JSONB(none_as_null=True), nullable=True),
    )
    op.execute(PROTECT_START_FUNCTION_SQL)
    op.execute(START_WRITE_ONCE_TRIGGER_SQL)


def downgrade() -> None:
    """Refuse to discard stamped start evidence, then remove the guard with the column.

    The table lock is taken before the evidence query and held until this migration
    transaction ends, so a concurrent start cannot commit evidence between the check
    and the column drop.
    """
    bind = op.get_bind()
    bind.execute(sa.text("LOCK TABLE agent_runs IN ACCESS EXCLUSIVE MODE"))
    if bind.scalar(
        sa.text("SELECT EXISTS (SELECT 1 FROM agent_runs WHERE execution_context IS NOT NULL)")
    ):
        raise RuntimeError("cannot downgrade while agent runs retain start evidence")
    op.execute(f"DROP TRIGGER IF EXISTS {START_WRITE_ONCE_TRIGGER} ON agent_runs")
    op.execute(f"DROP FUNCTION IF EXISTS {PROTECT_START_FUNCTION}()")
    op.drop_column("agent_runs", "execution_context")
