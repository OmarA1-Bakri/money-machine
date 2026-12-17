"""Schema declaration checks that need no database.

The live-database assertions are in ``tests/integration/test_migrations.py``. These run
everywhere, so a schema regression is caught even when PostgreSQL is unavailable.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError
from sqlalchemy import CheckConstraint, ForeignKeyConstraint, Integer, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID as PgUUID

from money_machine.persistence.tables import (
    ADDENDUM_ENTITIES,
    EXPECTED_TABLES,
    WORKBOOK_ENTITIES,
    A07RunExecutionContext,
    Base,
)

MIGRATIONS = Path(__file__).parents[2] / "migrations/versions"


def test_the_declared_table_set_is_exact() -> None:
    """Metadata equals the manifest in both directions: no extras, no omissions."""
    assert tuple(sorted(Base.metadata.tables)) == EXPECTED_TABLES
    assert len(EXPECTED_TABLES) == len(WORKBOOK_ENTITIES) + len(ADDENDUM_ENTITIES)


def test_the_workbook_entity_list_is_reproduced_exactly() -> None:
    """All 33 logical entities from the workbook, spelled the same way."""
    expected = [
        "shops",
        "integration_accounts",
        "workflow_runs",
        "jobs",
        "job_dependencies",
        "scheduled_triggers",
        "events",
        "idempotency_records",
        "agent_definitions",
        "agent_runs",
        "prompt_versions",
        "research_runs",
        "market_listing_observations",
        "market_shop_observations",
        "product_candidates",
        "competitor_purchases",
        "teardown_reports",
        "product_specs",
        "products",
        "product_variants",
        "notion_builds",
        "product_facts",
        "assets",
        "asset_links",
        "etsy_listings",
        "listing_versions",
        "metrics_snapshots",
        "experiments",
        "decisions",
        "incidents",
        "customer_issues",
        "artifacts",
        "receipts",
    ]

    assert list(WORKBOOK_ENTITIES) == expected
    assert set(expected) <= set(Base.metadata.tables)


def test_the_addendum_tables_carry_the_session_01_contract_fields() -> None:
    """The lineage the corrective addendum required is actually persisted."""
    columns = {name: set(table.c.keys()) for name, table in Base.metadata.tables.items()}

    assert {"prompt_reference", "prompt_sha256", "agent_definition_version"} <= columns[
        "agent_runs"
    ]
    assert {
        "idempotency_key",
        "effect_state",
        "provider_object_id",
        "reconciliation_attempt",
    } <= columns["effect_attempts"]
    assert "artifact_id" in columns["qa_result_artifacts"]
    assert "listing_package_sha256" in columns["preflight_results"]
    assert "rule_version" in columns["dedupe_results"]
    assert "compared_spec_id" in columns["dedupe_comparisons"]
    assert {"owner_type", "owner_id", "source_reference", "safe_summary"} <= columns[
        "evidence_references"
    ]
    assert {"producing_job_id", "producing_agent_run_id"} <= columns["product_specs"]
    assert {"producing_job_id", "qa_result_id"} <= columns["listing_versions"]
    assert {"artifact_id", "role", "ordinal"} <= columns["listing_version_artifacts"]
    assert {"sensitivity", "retention_class"} <= columns["artifacts"]
    assert "parent_artifact_id" in columns["artifact_lineage"]
    assert {"retry_class", "success_contract"} <= columns["jobs"]
    assert "batch_id" in columns["workflow_runs"]


@pytest.mark.parametrize("table_name", EXPECTED_TABLES)
def test_every_table_has_a_uuid_primary_key(table_name: str) -> None:
    """Identity is a UUID everywhere, with a generated default on both paths."""
    table = Base.metadata.tables[table_name]

    key = list(table.primary_key.columns)
    assert len(key) == 1, table_name
    assert isinstance(key[0].type, PgUUID)
    assert key[0].default is not None
    assert key[0].server_default is not None


@pytest.mark.parametrize("table_name", EXPECTED_TABLES)
def test_no_table_declares_a_naive_timestamp(table_name: str) -> None:
    """Every timestamp is timezone aware, so UTC is a schema guarantee."""
    table = Base.metadata.tables[table_name]

    for column in table.c:
        if column.type.__class__.__name__ == "DateTime":
            assert getattr(column.type, "timezone", False) is True, f"{table_name}.{column.name}"


def test_versioned_tables_expose_an_optimistic_version() -> None:
    """Rows with concurrent editors carry an integer version."""
    for name in ("jobs", "workflow_runs"):
        column = Base.metadata.tables[name].c["version"]
        assert isinstance(column.type, Integer)
        assert not column.nullable


def test_lineage_edges_are_foreign_keys_not_loose_identifiers() -> None:
    """A lineage claim is enforced by a foreign key wherever the target is a real table."""
    tables = Base.metadata.tables

    assert any(
        isinstance(constraint, ForeignKeyConstraint)
        and constraint.referred_table.name == "prompt_versions"
        for constraint in tables["agent_runs"].constraints
    )
    assert any(
        isinstance(constraint, ForeignKeyConstraint) and constraint.referred_table.name == "jobs"
        for constraint in tables["artifacts"].constraints
    )
    assert any(
        isinstance(constraint, ForeignKeyConstraint)
        and constraint.referred_table.name == "agent_runs"
        for constraint in tables["artifacts"].constraints
    )


def test_notion_build_run_link_is_nullable_and_matches_the_build_job() -> None:
    table = Base.metadata.tables["notion_builds"]
    column = table.c.agent_run_id
    assert column.nullable and column.default is None and column.server_default is None
    constraint = next(
        key for key in table.foreign_key_constraints if key.referred_table.name == "agent_runs"
    )
    assert tuple(constraint.column_keys) == ("agent_run_id", "job_id")
    assert tuple(edge.target_fullname for edge in constraint.elements) == (
        "agent_runs.id",
        "agent_runs.job_id",
    )


def test_idempotency_and_hash_uniqueness_are_declared() -> None:
    """Each at-most-once claim has a uniqueness constraint behind it."""
    expected = {
        "jobs": {"idempotency_key"},
        "events": {"dedupe_key"},
        "idempotency_records": {"idempotency_key"},
        "listing_versions": {"package_sha256"},
        "prompt_versions": {"sha256"},
        "competitor_purchases": {"idempotency_key"},
    }

    for table_name, columns in expected.items():
        unique_sets = [
            {column.name for column in constraint.columns}
            for constraint in Base.metadata.tables[table_name].constraints
            if isinstance(constraint, UniqueConstraint)
        ]
        assert columns in unique_sets, f"{table_name} is missing a unique constraint on {columns}"


def test_taxonomy_constraints_are_table_level_so_migrations_carry_them() -> None:
    """A column-level CHECK would be silently dropped by Alembic's autogenerate."""
    for table in Base.metadata.tables.values():
        for column in table.c:
            assert not [
                constraint
                for constraint in column.constraints
                if isinstance(constraint, CheckConstraint)
            ], f"{table.name}.{column.name} holds a column-level CHECK"

    checks = {
        constraint.name
        for table in Base.metadata.tables.values()
        for constraint in table.constraints
        if isinstance(constraint, CheckConstraint)
    }
    assert "ck_jobs_status_taxonomy" in checks
    assert len(checks) > 60


def test_migrations_follow_the_reviewed_single_root_chain() -> None:
    """The addenda extend the canonical root without a second schema."""
    revisions = sorted(path for path in MIGRATIONS.glob("*.py"))

    assert len(revisions) == 7

    # Canonical (root) migration
    canonical = next(r for r in revisions if "9f46f3152a68" in r.name)
    body = canonical.read_text(encoding="utf-8")
    assert "down_revision: str | None = None" in body
    # Canonical creates all workbook tables plus pre-observability addendum tables
    assert body.count("op.create_table") == len(EXPECTED_TABLES) - 2
    assert body.count("op.drop_table") == len(EXPECTED_TABLES) - 2
    assert "CREATE EXTENSION IF NOT EXISTS pgcrypto" in body

    # Jev addendum migration
    jev_migration = next(r for r in revisions if "a1b2c3d4e5f6" in r.name)
    jev_body = jev_migration.read_text(encoding="utf-8")
    assert 'down_revision = "9f46f3152a68"' in jev_body
    assert "jev_evaluations" in jev_body
    assert "op.create_table" in jev_body
    assert 'op.drop_table("jev_evaluations")' in jev_body

    # Agent-run observability addendum migration
    obs_migration = next(r for r in revisions if "b2c3d4e5f6a7" in r.name)
    obs_body = obs_migration.read_text(encoding="utf-8")
    assert 'down_revision = "a1b2c3d4e5f6"' in obs_body
    assert "agent_tool_calls" in obs_body
    assert 'op.add_column("agent_runs", sa.Column("run_number"' in obs_body

    lifecycle = next(r for r in revisions if "c3d4e5f6a7b8" in r.name)
    lifecycle_body = lifecycle.read_text(encoding="utf-8")
    assert 'down_revision = "b2c3d4e5f6a7"' in lifecycle_body
    assert "op.create_table" not in lifecycle_body
    assert "op.drop_table" not in lifecycle_body

    execution = next(r for r in revisions if "d4e5f6a7b8c9" in r.name)
    execution_body = execution.read_text(encoding="utf-8")
    assert 'down_revision = "c3d4e5f6a7b8"' in execution_body
    assert 'op.drop_column("agent_runs", "execution_context")' in execution_body
    column = Base.metadata.tables["agent_runs"].c.execution_context
    assert column.nullable and column.default is None and column.server_default is None
    # Start evidence, start time and identity are write-once; terminal fields stay mutable.
    assert "CREATE OR REPLACE FUNCTION money_machine_protect_agent_run_start" in execution_body
    assert 'START_WRITE_ONCE_TRIGGER = "agent_runs_start_is_write_once"' in execution_body
    assert "CREATE TRIGGER {START_WRITE_ONCE_TRIGGER}" in execution_body
    assert "BEFORE UPDATE ON agent_runs" in execution_body
    assert "IS DISTINCT FROM" in execution_body
    for protected in (
        "NEW.execution_context",
        "NEW.started_at",
        "NEW.job_id",
        "NEW.agent_definition_id",
        "NEW.prompt_sha256",
        "NEW.lease_owner",
    ):
        assert protected in execution_body
    for terminal in ("NEW.status", "NEW.output", "NEW.error", "NEW.completed_at"):
        assert terminal not in execution_body
    assert "execution_context IS NOT NULL" in execution_body
    assert "cannot downgrade while agent runs retain start evidence" in execution_body

    build_spec = next(r for r in revisions if "e5f6a7b8c9d0" in r.name)
    build_spec_body = build_spec.read_text(encoding="utf-8")
    assert 'down_revision = "d4e5f6a7b8c9"' in build_spec_body
    assert "op.create_table" not in build_spec_body
    assert "op.drop_table" not in build_spec_body
    payload = Base.metadata.tables["product_specs"].c.build_spec
    assert payload.nullable and payload.default is None and payload.server_default is None

    build_run = next(r for r in revisions if "f6a7b8c9d0e1" in r.name)
    build_run_body = build_run.read_text(encoding="utf-8")
    assert 'down_revision = "e5f6a7b8c9d0"' in build_run_body
    assert "op.create_table" not in build_run_body
    assert "op.drop_table" not in build_run_body


@pytest.mark.parametrize(
    ("database_state", "database_digest", "agreement"),
    [("DESIGNED", None, False), ("SUSPENDED", None, True), ("DESIGNED", "a" * 64, True)],
)
def test_execution_context_rejects_inconsistent_agreement(
    database_state, database_digest, agreement
):
    with pytest.raises(ValidationError, match="commissioning agreement must match"):
        A07RunExecutionContext.model_validate(
            {
                "version": 1,
                "registry_commissioning_state": "DESIGNED",
                "database_commissioning_state": database_state,
                "registry_commissioning_evidence_sha256": None,
                "database_commissioning_evidence_sha256": database_digest,
                "commissioning_agrees": agreement,
                "commissioning_checks_applied": False,
                "allowed_mode_ceiling": "simulation",
            }
        )


def test_contract_taxonomies_are_subsets_of_their_table_taxonomies() -> None:
    """A valid contract instance must be persistable: no vocabulary may disagree."""
    from money_machine.domain.enums import (
        AgentRunStatus,
        AutonomyMode,
        JobStatus,
        ProductLifecycleState,
        RetryClass,
        SideEffectClass,
    )
    from money_machine.persistence.tables import (
        DEDUPE_OUTCOMES,
        EFFECT_STATES,
        INCIDENT_STATES,
        QA_OUTCOMES,
    )

    incident_status_values = {"OPEN", "BLOCKED", "RESOLVED", "UNCERTAIN_EXTERNAL_EFFECT"}
    assert incident_status_values <= set(INCIDENT_STATES)
    assert set(DEDUPE_OUTCOMES) == {"PASS", "TOO_CLOSE"}
    assert set(QA_OUTCOMES) == {"PASS", "FAIL"}
    assert set(EFFECT_STATES) == {"CONFIRMED", "ABSENT", "UNKNOWN"}

    for enum_type, table, column in (
        (JobStatus, "jobs", "status"),
        (SideEffectClass, "jobs", "side_effect_class"),
        (RetryClass, "jobs", "retry_class"),
        (AutonomyMode, "jobs", "allowed_mode"),
        (ProductLifecycleState, "workflow_runs", "product_state"),
        (AgentRunStatus, "agent_runs", "status"),
    ):
        constraint = next(
            item
            for item in Base.metadata.tables[table].constraints
            if isinstance(item, CheckConstraint) and item.name == f"ck_{table}_{column}_taxonomy"
        )
        rendered = str(constraint.sqltext)
        for member in enum_type:
            assert f"'{member.value}'" in rendered, f"{table}.{column} rejects {member.value}"


def test_optimistic_locking_is_configured_on_versioned_tables() -> None:
    """An in-memory comparison is not a guard; the mapper must add the version predicate."""
    from money_machine.persistence.tables import Job, WorkflowRun

    for model in (Job, WorkflowRun):
        column = model.__mapper__.version_id_col
        assert column is not None, model.__tablename__
        assert column.name == "version"


def test_append_only_tables_are_declared_with_their_ddl() -> None:
    """The trigger SQL is declared once and used by both the migration and the tests."""
    from money_machine.persistence.tables import (
        APPEND_ONLY_FUNCTION_SQL,
        APPEND_ONLY_TABLES,
        append_only_trigger_sql,
    )

    assert set(APPEND_ONLY_TABLES) == {"events", "receipts"}
    assert "RAISE EXCEPTION" in APPEND_ONLY_FUNCTION_SQL
    for table in APPEND_ONLY_TABLES:
        sql = append_only_trigger_sql(table)
        assert "BEFORE UPDATE OR DELETE" in sql
        assert table in sql


def test_the_migration_installs_the_triggers_and_leaves_pgcrypto_on_downgrade() -> None:
    """Alembic does not autogenerate triggers, so the revision must install them."""
    # Check the canonical migration (not the jev addendum)
    canonical = next(p for p in MIGRATIONS.glob("*.py") if "9f46f3152a68" in p.name)
    revision = canonical.read_text(encoding="utf-8")
    upgrade_body, downgrade_body = revision.split("def downgrade() -> None:")

    assert "install_append_only_triggers(op.execute)" in upgrade_body
    assert "drop_append_only_triggers(op.execute)" in downgrade_body
    assert revision.count("CREATE EXTENSION IF NOT EXISTS pgcrypto") == 1
