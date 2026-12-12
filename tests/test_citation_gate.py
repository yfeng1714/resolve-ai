"""The refund citation gate (ADR 0013 section 1): a refund proposal cites its rule.

A refund is proposed only when an attached citation is a passage this run's own
search returned, still current for the tenant and the support role, from the
document version of the refund rule the server applies.
"""

from __future__ import annotations

from uuid import UUID, uuid4

from sqlalchemy import select, text
from tests.support import case_by_key, support_headers

from resolveai.db.models import Run
from resolveai.domain.policy import REFUND_RULE_HEADING, REFUND_RULE_SOURCE, load_refund_policy
from resolveai.services.proposals import citation_problem


def _investigate(client, ticket_id: str) -> dict:
    response = client.post(f"/tickets/{ticket_id}/runs", headers=support_headers(client))
    assert response.status_code == 200, response.text
    return response.json()["data"]


def test_the_gate_accepts_only_a_current_rule_passage_from_this_run(
    client, api_app, manifest
) -> None:
    case = case_by_key(manifest, "duplicate-approve")
    detail = _investigate(client, case["ticket_id"])
    proposal = detail["proposals"][0]
    cited = proposal["evidence"]["citations"]
    version = load_refund_policy().version
    tenant = UUID(manifest["tenant"]["id"])
    run_id = UUID(proposal["run_id"])
    session = api_app.state.session_factory()
    session.info["tenant_id"] = manifest["tenant"]["id"]
    try:
        session.execute(
            text("SELECT set_config('app.tenant_id', :tenant, true)"), {"tenant": str(tenant)}
        )

        def problem(citations, run=run_id):
            return citation_problem(
                session, tenant_id=tenant, run_id=run, citations=citations, version=version
            )

        rule = [
            item
            for item in cited
            if (item.get("source_path"), item.get("heading"), item.get("version"))
            == (REFUND_RULE_SOURCE, REFUND_RULE_HEADING, version)
        ]
        assert rule, cited
        assert problem(cited) is None
        assert problem(rule[:1]) is None
        assert problem([]) == (
            f"No cited passage of the refund rule ({REFUND_RULE_SOURCE}, {version})"
            " from this run's own search"
        )
        assert problem(None) is not None
        # The rule passage, but not from this run's search.
        assert problem(rule[:1], run=uuid4()) is not None
        assert problem([{"evidence_id": str(uuid4())}]) is not None
        assert problem([{"evidence_id": "not-a-uuid"}]) is not None
        # A current passage of another document, even one this run's search returned.
        other = session.execute(
            text(
                "SELECT c.id::text FROM app.knowledge_chunk c"
                " JOIN app.knowledge_document d ON d.id = c.document_id"
                " WHERE d.tenant_id = :tenant AND d.is_current AND d.version <> :version"
                " LIMIT 1"
            ),
            {"tenant": str(tenant), "version": version},
        ).scalar_one()
        run = session.scalar(select(Run).where(Run.id == run_id))
        assert run is not None
        kept = list(run.observations)
        # A search that failed does not count as having returned the passage.
        run.observations = [item for item in kept if item.get("tool") != "search_knowledge"] + [
            {"tool": "search_knowledge", "status": "error", "data": {"citations": rule[:1]}}
        ]
        assert problem(rule[:1]) is not None
        run.observations = kept
        run.observations = [
            *run.observations,
            {
                "tool": "search_knowledge",
                "status": "ok",
                "data": {"citations": [{"evidence_id": other}]},
            },
        ]
        assert problem([{"evidence_id": other}]) is not None
        assert problem([{"evidence_id": other}, *rule[:1]]) is None
        # Every other current passage of the rule's own version, the conflicting-invoice
        # rule (which directs a handoff) among them, returned by this run's search.
        siblings = dict(
            session.execute(
                text(
                    "SELECT c.id::text, d.source_path || '#' || c.heading"
                    " FROM app.knowledge_chunk c"
                    " JOIN app.knowledge_document d ON d.id = c.document_id"
                    " WHERE d.tenant_id = :tenant AND d.is_current AND d.version = :version"
                    " AND NOT (d.source_path = :source AND c.heading = :heading)"
                ),
                {
                    "tenant": str(tenant),
                    "version": version,
                    "source": REFUND_RULE_SOURCE,
                    "heading": REFUND_RULE_HEADING,
                },
            ).all()
        )
        assert any(name.startswith("conflicting_invoices.md#") for name in siblings.values())
        run.observations = [
            *run.observations,
            {
                "tool": "search_knowledge",
                "status": "ok",
                "data": {"citations": [{"evidence_id": ident} for ident in siblings]},
            },
        ]
        for ident, name in siblings.items():
            assert problem([{"evidence_id": ident}]) is not None, name
    finally:
        session.rollback()
        session.close()


def test_a_refund_that_cannot_cite_its_rule_is_not_proposed(
    client, api_app, settings, manifest, restore_runtime
) -> None:
    """With search withheld (the A2 arm), the fake proposes, is refused and hands off."""
    del restore_runtime
    settings.eval_harness = True
    settings.eval_permitted_tools_exclude = ("search_knowledge",)
    case = case_by_key(manifest, "duplicate-approve")
    detail = _investigate(client, case["ticket_id"])
    assert detail["proposals"] == []
    assert detail["ticket"]["status"] == "handed_off", detail["ticket"]
    session = api_app.state.session_factory()
    session.info["tenant_id"] = manifest["tenant"]["id"]
    try:
        session.execute(
            text("SELECT set_config('app.tenant_id', :tenant, true)"),
            {"tenant": manifest["tenant"]["id"]},
        )
        run = session.scalar(
            select(Run)
            .where(Run.ticket_id == UUID(case["ticket_id"]))
            .order_by(Run.created_at.desc())
        )
        assert run is not None
        tools = [(item["tool"], item.get("error_code")) for item in run.observations]
    finally:
        session.close()
    assert ("propose_refund", "citation_required") in tools
    assert tools[-1] == ("handoff_ticket", None)
    assert ("search_knowledge", "tool_not_permitted") not in tools


def test_a_handoff_attaches_its_runs_latest_search(
    client, api_app, settings, manifest, restore_runtime
) -> None:
    """A handoff carries the passages its run last retrieved (ADR 0013 section 7)."""
    del restore_runtime
    from resolveai.agent.provider import ProviderAction

    reads = ("get_customer_account", "list_invoices", "list_payments", "list_refunds")

    class SearchThenHandoff:
        prompt_version = "test-handoff"

        def __init__(self) -> None:
            self.steps = [ProviderAction("tool", "Read.", name) for name in reads] + [
                ProviderAction(
                    "tool", "Search.", "search_knowledge", {"query": "conflicting invoice evidence"}
                ),
                ProviderAction("tool", "Hand off.", "handoff_ticket"),
            ]

        def next_action(self, snapshot):
            return self.steps.pop(0) if self.steps else ProviderAction("decide", "Done.")

    api_app.state.provider_factory = SearchThenHandoff
    case = case_by_key(manifest, "distinct-invoices")
    detail = _investigate(client, case["ticket_id"])
    assert detail["ticket"]["status"] == "handed_off", detail["ticket"]
    search = [o for o in detail["runs"][-1]["observations"] if o["tool"] == "search_knowledge"]
    returned = [item["evidence_id"] for item in search[-1]["data"]["citations"]]
    assert returned
    session = api_app.state.session_factory()
    session.info["tenant_id"] = manifest["tenant"]["id"]
    try:
        session.execute(
            text("SELECT set_config('app.tenant_id', :tenant, true)"),
            {"tenant": manifest["tenant"]["id"]},
        )
        payload = session.execute(
            text(
                "SELECT payload FROM app.audit_event WHERE ticket_id = :ticket"
                " AND event_type = 'handoff' ORDER BY created_at DESC LIMIT 1"
            ),
            {"ticket": case["ticket_id"]},
        ).scalar_one()
    finally:
        session.close()
    assert [item["evidence_id"] for item in payload["citations"]] == returned
    assert any(item["source_path"] == "conflicting_invoices.md" for item in payload["citations"])
    # The oracle reads them as ADR 0012 logical labels for grading.
    from resolveai.evaluation.m4.oracle import read_ticket

    snapshot = read_ticket(
        api_app.state.engine, UUID(manifest["tenant"]["id"]), UUID(case["ticket_id"])
    )
    version = load_refund_policy().version
    assert ("conflicting_invoices.md", version, 0) in snapshot.handoff_citations
    assert len(snapshot.handoff_citations) == len(returned)


def test_the_gate_names_the_rule_passage_itself(monkeypatch) -> None:
    """Offline: each of source, section and version is required on its own."""
    from types import SimpleNamespace

    from resolveai.retrieval import corpus

    ident = str(uuid4())
    run = SimpleNamespace(
        observations=[
            {
                "tool": "search_knowledge",
                "status": "ok",
                "data": {"citations": [{"evidence_id": ident}]},
            }
        ]
    )
    session = SimpleNamespace(get=lambda *_args: run)
    version = load_refund_policy().version
    rule = {"version": version, "source_path": REFUND_RULE_SOURCE, "heading": REFUND_RULE_HEADING}
    variants = {
        "rule": dict(rule),
        "another document, same section name": dict(rule, source_path="elsewhere.md"),
        "another section of the rule's document": dict(rule, heading="Existing refund"),
        "another version": dict(rule, version="refund-policy-older"),
    }
    for name, row in variants.items():
        monkeypatch.setattr(corpus, "get_evidence", lambda *_a, _row=row, **_kw: _row)
        problem = citation_problem(
            session,  # type: ignore[arg-type]
            tenant_id=uuid4(),
            run_id=uuid4(),
            citations=[{"evidence_id": ident}],
            version=version,
        )
        assert (problem is None) == (name == "rule"), name
