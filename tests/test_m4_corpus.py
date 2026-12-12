"""M4.1 corpus expansion: per-tenant documents and retired versions (ADR 0013 section 2)."""

from __future__ import annotations

from uuid import UUID

import pytest
from sqlalchemy import text
from tests.support import HARBOR_TENANT_ID, NORTHWIND_TENANT_ID

from resolveai.db.session import make_engine, make_session_factory
from resolveai.retrieval.corpus import import_knowledge, search_knowledge

NORTHWIND = UUID(NORTHWIND_TENANT_ID)
HARBOR = UUID(HARBOR_TENANT_ID)
FAMILIES = ("subscription_cancellation.md", "incident_handling.md", "plan_terms.md")


def _documents(session, tenant: UUID) -> list[dict]:
    rows = session.execute(
        text(
            """
            SELECT source_path, version, is_current, effective_to
            FROM app.knowledge_document
            WHERE tenant_id = :tenant
            ORDER BY source_path, is_current, version
            """
        ),
        {"tenant": tenant},
    ).mappings()
    return [dict(row) for row in rows]


def test_each_family_has_a_current_and_a_retired_version(settings, seeded) -> None:
    del seeded
    engine = make_engine(settings.database_url)
    with make_session_factory(engine)() as session:
        for tenant in (NORTHWIND, HARBOR):
            documents = _documents(session, tenant)
            for source in FAMILIES:
                versions = [row for row in documents if row["source_path"] == source]
                current = [row for row in versions if row["is_current"]]
                retired = [row for row in versions if not row["is_current"]]
                assert len(current) == 1, (tenant, source)
                assert len(retired) == 1, (tenant, source)
                assert current[0]["effective_to"] is None
                assert retired[0]["effective_to"] is not None
                assert retired[0]["version"] != current[0]["version"]
    engine.dispose()


def test_the_two_tenants_differ_in_one_rule_text(settings, seeded) -> None:
    del seeded
    engine = make_engine(settings.database_url)
    with make_session_factory(engine)() as session:
        north = {
            row["source_path"]: row["version"]
            for row in _documents(session, NORTHWIND)
            if row["is_current"]
        }
        harbor = {
            row["source_path"]: row["version"]
            for row in _documents(session, HARBOR)
            if row["is_current"]
        }
    engine.dispose()
    assert set(north) == set(harbor)
    assert north["incident_handling.md"] != harbor["incident_handling.md"]
    assert harbor["incident_handling.md"] == "incident-policy-harbor-2026.11.25"
    differing = [path for path in north if north[path] != harbor[path]]
    assert differing == ["incident_handling.md"]


@pytest.mark.parametrize("mode", ["hybrid", "vector", "lexical"])
def test_search_never_returns_a_retired_version(settings, seeded, mode) -> None:
    del seeded
    engine = make_engine(settings.database_url)
    retired_versions = {
        "subscription-policy-2026.09.01",
        "incident-policy-2026.09.01",
        "plan-terms-2026.09.01",
    }
    with make_session_factory(engine)() as session:
        for query in (
            "thirty days written notice before renewal",
            "quote the estimated fix time from the status page",
            "data kept for ninety days",
        ):
            for tenant in (NORTHWIND, HARBOR):
                hits = search_knowledge(
                    session, tenant_id=tenant, role="support", query=query, mode=mode, limit=20
                )
                assert not {item["version"] for item in hits} & retired_versions
    engine.dispose()


def test_period_end_clause_is_retrievable_for_a_policy_question(settings, seeded) -> None:
    del seeded
    engine = make_engine(settings.database_url)
    with make_session_factory(engine)() as session:
        hits = search_knowledge(
            session,
            tenant_id=NORTHWIND,
            role="support",
            query="cancellation period end access continues",
            mode="hybrid",
        )
    engine.dispose()
    labels = [(item["source_path"], item["version"], item["ordinal"]) for item in hits]
    assert ("subscription_cancellation.md", "subscription-policy-2026.11.25", "0") in labels


def test_a_retired_file_must_name_what_it_replaced(settings, seeded, tmp_path) -> None:
    del seeded
    (tmp_path / "retired").mkdir()
    (tmp_path / "current.md").write_text(
        "---\ntitle: Current\nversion: v2\n---\n\n## Rule\n\nCurrent text.\n", encoding="utf-8"
    )
    (tmp_path / "retired" / "old.md").write_text(
        "---\ntitle: Old\nversion: v1\nstatus: retired\n---\n\n## Rule\n\nOld text.\n",
        encoding="utf-8",
    )
    engine = make_engine(settings.database_url)
    with make_session_factory(engine)() as session:
        session.execute(
            text("SELECT set_config('app.tenant_id', :tenant, true)"),
            {"tenant": str(NORTHWIND)},
        )
        with pytest.raises(ValueError, match="source_path"):
            import_knowledge(session, NORTHWIND, tmp_path)
        session.rollback()
    engine.dispose()
