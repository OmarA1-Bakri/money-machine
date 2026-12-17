"""Seeding must be idempotent by content and must not fork configuration authority."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Final

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from money_machine.agents.prompt_store import PromptStore
from money_machine.persistence.seed import SEEDED_CONFIG_FILES, seed
from money_machine.persistence.tables import AgentDefinition, ConfigReference, PromptVersion, Shop

A05_RUNTIME_PROMPT: Final = (
    "prompts/agents/A05/v1.md",
    "agent://A05/system/v1",
    1,
    "2f1b8b3b2b74eeeea76716598f3bfd0303767810241b2c26eb4f1e235bd9495f",
)
"""The A05 v1 prompt identity and content hash the staged tree must seed."""

A08_RUNTIME_PROMPT: Final = (
    "prompts/agents/A08/v1.md",
    "agent://A08/system/v1",
    1,
    "cfccdb33269a8a2a21a88d2f80de2df64771edbb4c90446d00cad971bb2fff00",
)
"""The A08 v1 prompt identity and content hash the staged tree must seed."""

A09_RUNTIME_PROMPT: Final = (
    "prompts/agents/A09/v1.md",
    "agent://A09/system/v1",
    1,
    "7e94be292b3337c86e5267c7dc95e4b8d692703271511625cab3ed0c3a0bb750",
)
"""The A09 v1 prompt identity and content hash the staged tree must seed."""

CANONICAL_PROMPT_INVENTORY: Final = (
    (
        "prompts/agents/A01/v1.md",
        "agent://A01/system/v1",
        1,
        "a0ba73bbc1917a998e883f0e99e6083605f9207f12056875b413f0414504a20a",
    ),
    (
        "prompts/agents/A02/v1.md",
        "agent://A02/system/v1",
        1,
        "eb6f318264a5cddda1c6cddde143d9e6accba4c732d0b725226d0e5f36f4fa2b",
    ),
    A05_RUNTIME_PROMPT,
    (
        "prompts/agents/A06/v1.md",
        "agent://A06/system/v1",
        1,
        "68e28a0f388e225451fb0b829916683b8e01f7956272adceef3abbce3ee3574c",
    ),
    (
        "prompts/agents/A07/v1.md",
        "agent://A07/system/v1",
        1,
        "7e29f988ebba034fa1e488d280c969a2a1105dcca2737767233951d47e37c0a0",
    ),
    A08_RUNTIME_PROMPT,
    A09_RUNTIME_PROMPT,
    (
        "prompts/implementation/03_SESSION_00_DISCOVERY_AND_REPO_BOOTSTRAP.md",
        "prompt://03_SESSION_00_DISCOVERY_AND_REPO_BOOTSTRAP",
        1,
        "207a79ffdaa903da128c678628eb4736f9977fe5c0a8d434d2b3bc4410e944ba",
    ),
    (
        "prompts/implementation/04_SESSION_01_PLAYBOOK_MAPPING_AND_ARCHITECTURE.md",
        "prompt://04_SESSION_01_PLAYBOOK_MAPPING_AND_ARCHITECTURE",
        1,
        "104b890e45f84d96be48a77f6247bfb616a807ac775771f6ac6dcf1299db5ada",
    ),
    (
        "prompts/implementation/05_SESSION_02_ENGINEERING_FOUNDATION_AND_DATABASE.md",
        "prompt://05_SESSION_02_ENGINEERING_FOUNDATION_AND_DATABASE",
        1,
        "dd64137dfa21792e7956d3fe4a24b449aa59625872af05c567e294eee2aad0ab",
    ),
    (
        "prompts/implementation/06_SESSION_03_DURABLE_ORCHESTRATOR.md",
        "prompt://06_SESSION_03_DURABLE_ORCHESTRATOR",
        1,
        "3adc85b2d98f9dca22062bd13391d55633862110d3ed1fe2afa56882f1d3f232",
    ),
    (
        "prompts/implementation/07_SESSION_04_AGENT_RUNTIME_AND_ROSTER.md",
        "prompt://07_SESSION_04_AGENT_RUNTIME_AND_ROSTER",
        1,
        "beb748811662b90c06098e51ab14a691f634f56900daf05c57e0fbdec0f826a3",
    ),
    (
        "prompts/implementation/08_SESSION_05_MARKET_RESEARCH_TO_PRODUCT_SPEC.md",
        "prompt://08_SESSION_05_MARKET_RESEARCH_TO_PRODUCT_SPEC",
        1,
        "e7df623562b0cc4a79e1440c19a11258115c05fcfccea10d9e8b5f348e723db5",
    ),
    (
        "prompts/implementation/09_SESSION_06_NOTION_INTEGRATION_FOUNDATION.md",
        "prompt://09_SESSION_06_NOTION_INTEGRATION_FOUNDATION",
        1,
        "7ef25c4fb6bd00bcd85a1996e4b8ce5de4442b369cca4066dca3dbb38b1c3df9",
    ),
    (
        "prompts/implementation/10_SESSION_07_PRODUCT_BUILD_VARIANTS_AND_QA.md",
        "prompt://10_SESSION_07_PRODUCT_BUILD_VARIANTS_AND_QA",
        1,
        "d52011a6f0b725b16427629dc664cfc9f3432c4b5f71d26ce032d4b6c8ecb39d",
    ),
    (
        "prompts/implementation/11_SESSION_08_MERCHANDISING_AND_ASSET_FACTORY.md",
        "prompt://11_SESSION_08_MERCHANDISING_AND_ASSET_FACTORY",
        1,
        "a7a406cecd9c93efdec1045f394b911e614cd79366840e33d5c53d9968f7cd33",
    ),
    (
        "prompts/implementation/12_SESSION_09_ETSY_DRAFT_PUBLISH_AND_PREFLIGHT.md",
        "prompt://12_SESSION_09_ETSY_DRAFT_PUBLISH_AND_PREFLIGHT",
        1,
        "eab1e4a5ae05008e06607526a1bf45b0fb35850a5bbf82e4002bd94954f58936",
    ),
    (
        "prompts/implementation/13_SESSION_10_ANALYTICS_CULL_MULTIPLY_CLOSED_LOOP.md",
        "prompt://13_SESSION_10_ANALYTICS_CULL_MULTIPLY_CLOSED_LOOP",
        1,
        "250a666a2e0e81790066b96caaf0f017fde59027cc2921b1417ea71c99677e7a",
    ),
    (
        "prompts/implementation/14_SESSION_11_CUSTOMER_SUPPORT_AND_REPAIR.md",
        "prompt://14_SESSION_11_CUSTOMER_SUPPORT_AND_REPAIR",
        1,
        "f5e5c5a000285286bbc3389ae4dd564b3accd9cc820f01b506b8b1cb536a1428",
    ),
    (
        "prompts/implementation/15_SESSION_12_OPERATOR_CONSOLE_AND_POSTHOG.md",
        "prompt://15_SESSION_12_OPERATOR_CONSOLE_AND_POSTHOG",
        1,
        "c84a6c59948264f654efc1c11448e3a01bbc0c0f07960b1792d7681e96e48677",
    ),
    (
        "prompts/implementation/16_SESSION_13_E2E_HARDENING_AND_FAILURE_RECOVERY.md",
        "prompt://16_SESSION_13_E2E_HARDENING_AND_FAILURE_RECOVERY",
        1,
        "d277afd72c2c90c29e0a8d2e4b607bb342b32d84fd485151de7ad6a1b32e21f2",
    ),
    (
        "prompts/implementation/17_SESSION_14_DEPLOYMENT.md",
        "prompt://17_SESSION_14_DEPLOYMENT",
        1,
        "92d8c9a1b99e523ea227b2a4dc339fd0e32c6d007a9d05a4735b7a163cf7b624",
    ),
    (
        "prompts/implementation/18_SESSION_15_LIVE_COMMISSIONING_AND_HANDOVER.md",
        "prompt://18_SESSION_15_LIVE_COMMISSIONING_AND_HANDOVER",
        1,
        "b09859086ad510862f493227c1da075cc0a29d76ebd07ca4cd6f80710c8ce712",
    ),
)
"""Every prompt row ``seed()`` must create, pinned independently of directory discovery.

The literal list is deliberate. Deriving it by globbing ``prompts/`` would let a dropped,
renamed or extra prompt disappear from the database and from the expectation together, which
is exactly the regression these assertions exist to catch.
"""


async def count(session: AsyncSession, table: type[object]) -> int:
    """Count rows in one table."""
    return int((await session.execute(select(func.count()).select_from(table))).scalar_one())


async def prompt_inventory(session: AsyncSession) -> list[tuple[str, str, int, str]]:
    """Return the persisted prompt identities, ordered by source path."""
    rows = (
        (await session.execute(select(PromptVersion).order_by(PromptVersion.source_path)))
        .scalars()
        .all()
    )
    return [(row.source_path, row.prompt_reference, row.version, row.sha256) for row in rows]


def assert_canonical_prompt_inventory(observed: list[tuple[str, str, int, str]]) -> None:
    """Assert exactly the canonical prompt rows, once each, with no derived expectation."""
    assert len(CANONICAL_PROMPT_INVENTORY) == 23
    assert len(observed) == 23
    assert len({source_path for source_path, _, _, _ in observed}) == 23
    assert len({reference for _, reference, _, _ in observed}) == 23
    assert len({digest for _, _, _, digest in observed}) == 23
    assert set(observed) == set(CANONICAL_PROMPT_INVENTORY)
    assert A08_RUNTIME_PROMPT in observed
    assert A09_RUNTIME_PROMPT in observed


async def test_seed_inserts_the_canonical_configuration(
    session: AsyncSession,
    repository_root: Path,
) -> None:
    """One shop, sixteen agents at their real state, every prompt, every config file."""
    report = await seed(session, repository_root=repository_root)

    assert report.shops_created == 1
    assert report.agents_created == 16
    assert report.prompt_versions_created == 23
    assert report.config_references_created == len(SEEDED_CONFIG_FILES)
    assert report.changed
    assert_canonical_prompt_inventory(await prompt_inventory(session))

    shop = (await session.execute(select(Shop))).scalars().one()
    assert shop.connection_state == "UNCONNECTED"
    assert shop.timezone == "UTC"

    agents = (await session.execute(select(AgentDefinition))).scalars().all()
    assert {row.agent_id for row in agents} == {f"A{number:02d}" for number in range(1, 17)}
    # L2: A01/A02 are TESTED, A03-A16 are DESIGNED
    assert {row.commissioning_state for row in agents} == {"DESIGNED", "TESTED"}
    tested_agents = {row.agent_id for row in agents if row.commissioning_state == "TESTED"}
    assert tested_agents == {"A01", "A02"}
    assert all(row.commissioning_evidence == [] for row in agents)


async def test_seed_is_idempotent(session: AsyncSession, repository_root: Path) -> None:
    """A second and third run insert nothing and mutate nothing."""
    await seed(session, repository_root=repository_root)
    await session.commit()
    before = {
        "shops": await count(session, Shop),
        "agents": await count(session, AgentDefinition),
        "prompts": await count(session, PromptVersion),
        "configs": await count(session, ConfigReference),
    }
    fingerprint = {
        row.id: (row.agent_id, row.commissioning_state, row.contract_version)
        for row in (await session.execute(select(AgentDefinition))).scalars().all()
    }
    prompts_before = await prompt_inventory(session)
    assert_canonical_prompt_inventory(prompts_before)

    second = await seed(session, repository_root=repository_root)
    third = await seed(session, repository_root=repository_root)
    await session.commit()

    assert second.total_created == 0
    assert third.total_created == 0
    assert not second.changed
    assert {
        "shops": await count(session, Shop),
        "agents": await count(session, AgentDefinition),
        "prompts": await count(session, PromptVersion),
        "configs": await count(session, ConfigReference),
    } == before
    assert {
        row.id: (row.agent_id, row.commissioning_state, row.contract_version)
        for row in (await session.execute(select(AgentDefinition))).scalars().all()
    } == fingerprint
    assert await prompt_inventory(session) == prompts_before


async def test_seed_records_real_prompt_hashes(
    session: AsyncSession,
    repository_root: Path,
) -> None:
    """Prompt versions carry the file's actual hash, so lineage is checkable."""
    await seed(session, repository_root=repository_root)
    rows = (await session.execute(select(PromptVersion))).scalars().all()

    by_path = {row.source_path: row.sha256 for row in rows}
    for path, digest in by_path.items():
        actual = hashlib.sha256((repository_root / path).read_bytes()).hexdigest()
        assert digest == actual, path
    assert len(by_path) == len(rows)


async def test_seed_records_the_a09_runtime_prompt_identity(
    session: AsyncSession,
    repository_root: Path,
) -> None:
    """A09 v1 is one row at its exact reference, version and content hash."""
    await seed(session, repository_root=repository_root)

    rows = (
        (
            await session.execute(
                select(PromptVersion).where(PromptVersion.source_path == A09_RUNTIME_PROMPT[0])
            )
        )
        .scalars()
        .all()
    )

    assert len(rows) == 1
    row = rows[0]
    assert (row.source_path, row.prompt_reference, row.version, row.sha256) == A09_RUNTIME_PROMPT
    actual = hashlib.sha256((repository_root / row.source_path).read_bytes()).hexdigest()
    assert row.sha256 == actual


@pytest.mark.parametrize(
    ("agent_id", "expected"),
    [("A05", A05_RUNTIME_PROMPT), ("A08", A08_RUNTIME_PROMPT)],
    ids=["A05", "A08"],
)
async def test_seed_records_loadable_runtime_prompt_identity(
    session: AsyncSession,
    repository_root: Path,
    agent_id: str,
    expected: tuple[str, str, int, str],
) -> None:
    """Each v1 asset seeds one row and loads at its exact reference, version and hash."""
    await seed(session, repository_root=repository_root)

    rows = (
        (
            await session.execute(
                select(PromptVersion).where(PromptVersion.source_path == expected[0])
            )
        )
        .scalars()
        .all()
    )

    assert len(rows) == 1
    row = rows[0]
    assert (row.source_path, row.prompt_reference, row.version, row.sha256) == expected
    payload = (repository_root / row.source_path).read_bytes()
    assert row.sha256 == hashlib.sha256(payload).hexdigest()
    assert PromptStore(repository_root).load(agent_id, "v1", row.sha256) == payload.decode("utf-8")


async def test_seed_never_writes_autonomy_or_rule_values(
    session: AsyncSession,
    repository_root: Path,
) -> None:
    """YAML stays the only runtime authority (D-0019, addendum 3)."""
    await seed(session, repository_root=repository_root)

    references = (await session.execute(select(ConfigReference))).scalars().all()

    assert {row.config_name for row in references} == set(SEEDED_CONFIG_FILES)
    assert "autonomy.yaml" not in {row.config_name for row in references}
    assert "autonomy.example.yaml" not in {row.config_name for row in references}
    assert all(row.advisory_only for row in references)
    assert not (repository_root / "config/autonomy.yaml").exists()
    columns = set(ConfigReference.__table__.c.keys())
    assert columns == {
        "id",
        "config_name",
        "source_path",
        "sha256",
        "advisory_only",
        "loaded_at",
    }


async def test_seed_never_marks_an_agent_commissioned(
    session: AsyncSession,
    repository_root: Path,
) -> None:
    """No seeded agent may claim commissioning, per the prompt and the addendum."""
    await seed(session, repository_root=repository_root)

    commissioned = (
        (
            await session.execute(
                select(AgentDefinition).where(AgentDefinition.commissioning_state == "COMMISSIONED")
            )
        )
        .scalars()
        .all()
    )

    assert commissioned == []
