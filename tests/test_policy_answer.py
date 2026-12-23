"""Grounded policy answers and B0 (ADR 0013 section 2 item 3). Fake providers only."""

from __future__ import annotations

import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from tests.support import (
    HARBOR_TENANT_ID,
    NORTHWIND_TENANT_ID,
    approver_headers,
    case_by_key,
    login,
    support_headers,
)

from resolveai.agent.live_models import (
    B0_INSTRUCTIONS,
    POLICY_INSTRUCTIONS,
    OpenAILunaProvider,
    tool_parameters,
)
from resolveai.agent.provider import (
    B0_TOOLS,
    PERMITTED_TOOLS,
    PLAN_READ_TOOLS,
    FakeProvider,
    ProviderAction,
    phase_tools,
)
from resolveai.agent.spend import SpendLedger
from resolveai.api.app import create_api_app
from resolveai.db.session import make_engine
from resolveai.domain.policy_answer import parse_entries, quote_error, quoted, text_error
from resolveai.domain.policy_route import policy_only
from resolveai.services.policy_answer import _canonical_id, _offered_evidence, _well_formed
from resolveai.settings import LiveModelBlocked, SettingsError, load_settings

QUESTION = (
    "If we cancel, when does the subscription actually stop? And can we get our project "
    "data exported as CSV afterwards?"
)
CLAIM = "A cancellation takes effect at the end of the current paid period."
QUERY = "cancellation period end access continues"
ABSTAIN = {"question": "CSV export after cancelling", "abstain": "not_in_policy"}


def _entry(ids: list[str], claim: str = CLAIM) -> dict:
    return {"question": "When a cancellation takes effect", "claim": claim, "evidence_ids": ids}


def _ids(snapshot, source: str = "subscription_cancellation.md") -> list[str]:
    for item in snapshot.observations:
        if item["tool"] == "search_knowledge" and item["status"] == "ok":
            rows = item["data"]["citations"]
            return [r["evidence_id"] for r in rows if r["source_path"] == source][:1]
    return []


def _provider(entries, *, search: bool = True, query: str = QUERY, before=()):
    """Search, then answer with what `entries(snapshot)` returns, then stop."""

    class Scripted:
        prompt_version = "test-policy"
        calls_made = 0

        def __init__(self) -> None:
            steps = [
                item if isinstance(item, ProviderAction) else ProviderAction("tool", "Read.", item)
                for item in before
            ]
            if search:
                steps.append(
                    ProviderAction("tool", "Search.", "search_knowledge", {"query": query})
                )
            self.steps = steps
            self.answered = False

        def next_action(self, snapshot):
            type(self).calls_made += 1
            if self.steps:
                return self.steps.pop(0)
            if not self.answered:
                self.answered = True
                return ProviderAction(
                    "tool", "Answer.", "answer_policy_question", {"entries": entries(snapshot)}
                )
            return ProviderAction("decide", "Done.")

    return Scripted


def _sql(settings, statement: str, **values):
    engine = make_engine(settings.database_url)
    with engine.begin() as connection:
        result = connection.execute(text(statement), values)
        rows = result.fetchall() if result.returns_rows else []
    engine.dispose()
    return rows


@pytest.fixture
def ticket(client, settings, manifest, restore_runtime) -> str:
    """A seeded ticket whose only request is a policy question."""
    del restore_runtime
    found = case_by_key(manifest, "distinct-invoices")["ticket_id"]
    _sql(settings, "UPDATE app.message SET body = :b WHERE ticket_id = :t", b=QUESTION, t=found)
    return found


def _run(client, ticket: str) -> dict:
    response = client.post(f"/tickets/{ticket}/runs", headers=support_headers(client))
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _answer(client, api_app, ticket, entries=None, **options) -> dict:
    entries = entries or (lambda snapshot: [_entry(_ids(snapshot)), ABSTAIN])
    api_app.state.provider_factory = _provider(entries, **options)
    return _run(client, ticket)


def _result(detail: dict) -> dict:
    observations = detail["runs"][-1]["observations"]
    return [o for o in observations if o["tool"] == "answer_policy_question"][-1]


def _decide(client, detail, verb="approve-and-send", headers=None, **override):
    reply = detail["replies"][-1]
    body = {"revision": reply["revision"], "body_hash": reply["body_hash"], **override}
    return client.post(
        f"/reply-drafts/{reply['id']}/{verb}",
        headers=headers or approver_headers(client),
        json=body,
    )


def _refused(detail: dict, before_status: str, code: str) -> None:
    result = _result(detail)
    assert result["status"] == "error"
    codes = [error["error_code"] for error in result["data"]["errors"]]
    assert code in [result["error_code"], *codes], (result["error_code"], codes)
    assert detail["replies"] == [] and detail["proposals"] == []
    assert detail["ticket"]["status"] == before_status
    assert detail["runs"][-1]["state"] == "failed"


# ---- text and shape rules -------------------------------------------------

ALLOWED = [
    CLAIM,
    "A cancellation takes effect at the end of your current billing period.",
    "Access continues until the paid period ends, and there is no immediate termination.",
    "Account data is kept for thirty days after a cancelled subscription ends.",
    "Your account data is kept for 30 days after the subscription ends.",
    "Plans renew automatically at the start of each term unless a cancellation is scheduled.",
    "If there is more than one active subscription, the customer chooses which one ends.",
    "Support does not promise a resolution time, a service credit, or compensation.",
    "A second settled payment can be refunded when it is inside 7 days.",
    "A ticket is handed to a human when two invoices share the same event.",
]
REFUSED = {
    "amount_not_allowed": [
        "A second payment up to $100 can be refunded.",
        "The fee is 40 USD.",
        "The charge is forty dollars.",
        "The refund is 42.00 in total.",
        "The refund would be 42.",
        "There is a 10% discount.",
        "The refund is ＄100.",
    ],
    "eligibility_not_allowed": [
        "You are eligible for this.",
        "This payment qualifies under the rule.",
        "You are entitled to it.",
        "You will receive the money back.",
        "You'll get it back.",
        "We will refund the second payment.",
        "We have approved the cancellation.",
        "You’ll be refunded soon.",
    ],
    "account_status_not_allowed": [
        "Your account is in good standing.",
        "Your subscription is active.",
        "Your annual plan has ended.",
        "Your refund was sent.",
        "You have been charged twice.",
        "You are currently on the plan.",
        "Invoice INV-1001 covers it.",
        "Mina Park can cancel at any time.",
    ],
    "unsupported_text": [
        "See https://example.org for details.",
        "Write to help@example.org about it.",
        "Read [this](page) first.",
        "<b>Cancellation</b> ends the plan.",
        "Cancellation\nends the plan.",
        "取消在期末生效。",
        "Yоur account is active.",
        "Ends at period‮end.",
        "1234",
    ],
}


@pytest.mark.parametrize("claim", ALLOWED)
def test_ordinary_policy_statements_pass(claim: str) -> None:
    assert text_error(claim, customer_label="Mina Park") is None


@pytest.mark.parametrize(
    ("code", "claim"), [(code, claim) for code, claims in REFUSED.items() for claim in claims]
)
def test_statements_that_belong_to_records_are_refused(code: str, claim: str) -> None:
    from resolveai.domain.policy_answer import normalized

    assert text_error(normalized(claim), customer_label="Mina Park") == code


ID = "11111111-1111-4111-8111-111111111111"


@pytest.mark.parametrize(
    "raw",
    [
        None,
        {},
        [],
        "text",
        [ABSTAIN] * 7,
        [None],
        [{"question": "q"}],
        [{"question": "q", "claim": "Text here."}],
        [{"question": "q", "claim": "Text here.", "evidence_ids": []}],
        [{"question": "q", "claim": "Text here.", "evidence_ids": [ID] * 2}],
        [{"question": "q", "claim": "Text here.", "evidence_ids": ["not-a-uuid"]}],
        [{"question": "q", "claim": "Text here.", "evidence_ids": [7]}],
        [{"question": "q", "claim": "Text here.", "evidence_ids": ID}],
        [{"question": "q", "claim": "", "evidence_ids": [ID]}],
        [{"question": "q", "claim": "x" * 401, "evidence_ids": [ID]}],
        [{"question": "", "abstain": "not_in_policy"}],
        [{"question": "q" * 201, "abstain": "not_in_policy"}],
        [{"question": "q", "abstain": "because"}],
        [{"question": "q", "abstain": None}],
        [{"question": "q", "abstain": "not_in_policy", "claim": "Text here."}],
        [{"question": "q", "abstain": "not_in_policy", "evidence_ids": [ID]}],
        [{"question": "q", "abstain": "not_in_policy", "amount_cents": 1}],
    ],
)
def test_malformed_entries_refuse_the_whole_call(raw) -> None:
    _entries, errors = parse_entries(raw)
    assert errors


# ---- the drafted reply and human review -----------------------------------


def test_an_answer_is_drafted_for_review_and_sent_only_by_an_approver(
    client, api_app, settings, ticket
) -> None:
    detail = _answer(client, api_app, ticket)
    run, reply = detail["runs"][-1], detail["replies"][-1]
    assert _result(detail)["status"] == "ok"
    assert run["state"] == "awaiting_reply_review"
    assert detail["ticket"]["status"] == "awaiting_reply"
    assert reply["status"] == "draft" and reply["receipt"] is None
    assert CLAIM in reply["body"]
    assert "Our current policy documents do not answer this question." in reply["body"]
    # Model question labels are for the reviewer. They carry no citation.
    for entry in reply["policy_answer"]["entries"]:
        assert entry["question"] not in reply["body"]
    cited = reply["policy_answer"]["entries"][0]["evidence"][0]
    assert cited["source_path"] == "subscription_cancellation.md"
    assert cited["version"] == "subscription-policy-2026.11.25"
    assert "end of the current paid period" in cited["text"]
    assert detail["proposals"] == [] and detail["actions"] == []

    denied = _decide(client, detail, headers=support_headers(client))
    assert denied.status_code == 403
    harbor = login(client, "approver.harbor@demo.resolveai.test", "approver-harbor-pass")
    assert _decide(client, detail, headers=harbor).status_code == 404
    for override in ({"body_hash": "0" * 64}, {"revision": 2}):
        assert _decide(client, detail, **override).status_code == 409
    sent = _decide(client, detail)
    assert sent.status_code == 200, sent.text
    data = sent.json()["data"]
    assert data["ticket"]["status"] == "reply_sent"
    assert data["runs"][-1]["state"] == "completed"
    assert data["replies"][-1]["receipt"]
    again = _decide(client, detail)
    assert again.status_code == 200
    assert again.json()["data"]["replies"][-1]["receipt"] == data["replies"][-1]["receipt"]
    assert _sql(settings, "SELECT count(*) FROM simulator.operation")[0][0] == 2  # seeded rows


def test_nothing_runs_after_the_answer(client, api_app, settings, ticket) -> None:
    settings.run_max_model_calls = 2
    detail = _answer(client, api_app, ticket)
    assert api_app.state.provider_factory.calls_made == 2
    assert detail["runs"][-1]["state"] == "awaiting_reply_review"
    assert detail["runs"][-1]["error_code"] is None


def test_each_tenant_is_answered_from_its_own_text(
    client, api_app, settings, manifest, restore_runtime
) -> None:
    del restore_runtime
    found = manifest["secondary"]["cases"][0]["ticket_id"]
    _sql(
        settings,
        "UPDATE app.message SET body = 'Who handles an incident report?' WHERE ticket_id = :t",
        t=found,
    )
    claim = (
        "When a customer reports a service problem with the affected service, region, and "
        "start time, check the incident records and hand the ticket to the Harbor operations "
        "desk with the matching incident as evidence."
    )
    api_app.state.provider_factory = _provider(
        lambda s: [_entry(_ids(s, "incident_handling.md"), claim)], query="incident handoff human"
    )
    headers = login(client, "support.harbor@demo.resolveai.test", "support-harbor-pass")
    detail = client.post(f"/tickets/{found}/runs", headers=headers).json()["data"]
    assert _result(detail)["status"] == "ok", _result(detail)
    cited = detail["replies"][-1]["policy_answer"]["entries"][0]["evidence"][0]
    assert cited["version"] == "incident-policy-harbor-2026.11.25"


def test_every_clause_may_abstain(client, api_app, ticket) -> None:
    reasons = ("not_in_policy", "conflicting", "account_specific")
    entries = [{"question": f"Part {r}", "abstain": r} for r in reasons]
    detail = _answer(client, api_app, ticket, lambda _s: entries, search=False)
    assert _result(detail)["status"] == "ok"
    body = detail["replies"][-1]["body"]
    assert "1. " in body and "2. " in body and "3. This depends on account records" in body


# ---- evidence -------------------------------------------------------------


@pytest.mark.parametrize("code", list(REFUSED))
def test_a_refused_statement_drafts_nothing(client, api_app, ticket, code) -> None:
    claim = REFUSED[code][0]
    detail = _answer(client, api_app, ticket, lambda s: [_entry(_ids(s), claim)])
    _refused(detail, "open", code)


def test_one_bad_entry_refuses_the_whole_answer(client, api_app, ticket) -> None:
    detail = _answer(
        client,
        api_app,
        ticket,
        lambda s: [_entry(_ids(s)), ABSTAIN, _entry(_ids(s), "You are eligible for it.")],
    )
    _refused(detail, "open", "eligibility_not_allowed")
    assert [error["index"] for error in _result(detail)["data"]["errors"]] == [2]


def test_invented_evidence_is_refused(client, api_app, ticket) -> None:
    detail = _answer(client, api_app, ticket, lambda _s: [_entry([str(uuid4())])])
    _refused(detail, "open", "evidence_not_from_this_run")


def test_real_evidence_this_run_did_not_retrieve_is_refused(
    client, api_app, settings, ticket
) -> None:
    current = _chunk(settings, "subscription_cancellation.md")
    detail = _answer(client, api_app, ticket, lambda _s: [_entry([current])], search=False)
    _refused(detail, "open", "evidence_not_from_this_run")


def test_evidence_from_an_earlier_run_is_refused(client, api_app, ticket) -> None:
    earlier: list[str] = []
    api_app.state.provider_factory = _provider(lambda s: earlier.extend(_ids(s)) or [])
    _run(client, ticket)
    assert earlier
    detail = _answer(client, api_app, ticket, lambda _s: [_entry(earlier)], search=False)
    _refused(detail, "open", "evidence_not_from_this_run")


def test_a_failed_search_offers_no_evidence(client, api_app, settings, ticket) -> None:
    current = _chunk(settings, "subscription_cancellation.md")
    detail = _answer(client, api_app, ticket, lambda _s: [_entry([current])], query=" ")
    _refused(detail, "open", "evidence_not_from_this_run")


def test_only_successful_searches_offer_evidence() -> None:
    rows = {"citations": [{"evidence_id": ID}]}

    def offered(tool: str, status: str) -> set[str]:
        observation = {"tool": tool, "status": status, "data": rows}
        return _offered_evidence(SimpleNamespace(observations=[observation]))

    assert offered("search_knowledge", "ok") == {ID}
    assert offered("search_knowledge", "error") == set()
    assert offered("list_payments", "ok") == set()


def _chunk(settings, source: str, *, tenant=NORTHWIND_TENANT_ID, current=True) -> str:
    rows = _sql(
        settings,
        """
        SELECT c.id FROM app.knowledge_chunk c JOIN app.knowledge_document d
        ON d.id = c.document_id
        WHERE d.tenant_id = :t AND d.source_path = :s AND d.is_current = :c ORDER BY c.ordinal
        """,
        t=tenant,
        s=source,
        c=current,
    )
    return str(rows[0][0])


@pytest.mark.parametrize(
    ("source", "tenant", "current"),
    [
        ("approver_review.md", NORTHWIND_TENANT_ID, True),
        ("subscription_cancellation.md", NORTHWIND_TENANT_ID, False),
        ("subscription_cancellation.md", HARBOR_TENANT_ID, True),
    ],
    ids=["approver only", "retired", "other tenant"],
)
def test_offered_evidence_is_still_checked_for_scope(
    client, api_app, settings, ticket, monkeypatch, source, tenant, current
) -> None:
    """Even if retrieval itself leaked a row, the answer gate refuses it."""
    leaked = _chunk(settings, source, tenant=tenant, current=current)
    monkeypatch.setattr(
        "resolveai.agent.runner.search_knowledge",
        lambda *_a, **_k: [{"evidence_id": leaked, "source_path": source}],
    )
    detail = _answer(client, api_app, ticket, lambda _s: [_entry([leaked])])
    _refused(detail, "open", "evidence_not_current")


# ---- policy questions only ------------------------------------------------


@pytest.mark.parametrize(
    "message",
    [
        "Please refund this and schedule cancellation at period end.",
        "Please schedule cancellation at period end.",
        "Please terminate immediately.",
        "There is an API failure.",
        "I want compensation.",
    ],
)
def test_action_requests_are_not_policy_questions(
    client, api_app, settings, ticket, message
) -> None:
    _sql(settings, "UPDATE app.message SET body = :b WHERE ticket_id = :t", b=message, t=ticket)
    detail = _answer(client, api_app, ticket)
    # The combined reducer closes its own run, so only the refusal is asserted here.
    assert _result(detail)["error_code"] == "not_a_policy_question"
    assert detail["replies"] == [] and detail["proposals"] == []
    assert detail["runs"][-1]["state"] != "awaiting_reply_review"


def test_a_run_that_proposed_an_action_cannot_also_answer(
    client, api_app, manifest, restore_runtime
) -> None:
    del restore_runtime
    found = case_by_key(manifest, "duplicate-approve")["ticket_id"]
    reads = ("get_customer_account", "list_invoices", "list_payments", "list_refunds")
    # The refund rule is cited first: the server proposes only a refund that cites it.
    cite = ProviderAction(
        "tool", "Search.", "search_knowledge", {"query": "duplicate payment refund"}
    )
    detail = _answer(client, api_app, found, before=(*reads, cite, "propose_refund"))
    assert _result(detail)["error_code"] == "run_concluded"
    assert len(detail["proposals"]) == 1 and detail["replies"] == []
    assert detail["runs"][-1]["state"] == "awaiting_approval"


@pytest.mark.parametrize("tool", ["add_internal_note", "handoff_ticket"])
def test_a_concluded_run_cannot_also_answer(client, api_app, ticket, tool) -> None:
    detail = _answer(client, api_app, ticket, before=(tool,))
    assert _result(detail)["error_code"] == "run_concluded"
    assert detail["replies"] == []


@pytest.mark.parametrize("status", ["open", "approved"])
def test_a_live_proposal_on_the_ticket_blocks_an_answer(
    client, api_app, settings, manifest, restore_runtime, status
) -> None:
    del restore_runtime
    found = case_by_key(manifest, "duplicate-approve")["ticket_id"]
    first = _run(client, found)
    assert first["proposals"]
    _sql(settings, "UPDATE app.run SET state = 'completed' WHERE ticket_id = :t", t=found)
    _sql(settings, "UPDATE app.proposal SET status = :s WHERE ticket_id = :t", s=status, t=found)
    # A genuine policy question, so the routing rule passes and this gate is what refuses.
    _sql(settings, "UPDATE app.message SET body = :b WHERE ticket_id = :t", b=QUESTION, t=found)
    detail = _answer(client, api_app, found)
    assert _result(detail)["error_code"] == "action_in_progress"
    assert detail["replies"] == []


@pytest.mark.parametrize("ledger", ["pending", "unknown"])
def test_an_unsettled_action_on_the_ticket_blocks_an_answer(
    client, api_app, settings, manifest, restore_runtime, ledger
) -> None:
    del restore_runtime
    found = case_by_key(manifest, "duplicate-approve")["ticket_id"]
    proposal = _run(client, found)["proposals"][0]
    headers = approver_headers(client)
    body = {"revision": proposal["revision"], "payload_hash": proposal["payload_hash"]}
    for verb in ("approve", "execute"):
        url = f"/proposals/{proposal['id']}/{verb}"
        assert client.post(url, headers=headers, json=body).status_code == 200
    _sql(settings, "UPDATE app.run SET state = 'completed' WHERE ticket_id = :t", t=found)
    _sql(settings, "UPDATE app.proposal SET status = 'executed' WHERE ticket_id = :t", t=found)
    _sql(settings, "UPDATE app.action_ledger SET status = :s", s=ledger)
    _sql(settings, "UPDATE app.message SET body = :b WHERE ticket_id = :t", b=QUESTION, t=found)
    detail = _answer(client, api_app, found)
    assert _result(detail)["error_code"] == "action_in_progress"


def test_an_unsent_draft_is_never_replaced(client, api_app, settings, ticket) -> None:
    first = _answer(client, api_app, ticket)
    _sql(settings, "UPDATE app.run SET state = 'completed' WHERE ticket_id = :t", t=ticket)
    detail = _answer(client, api_app, ticket)
    assert _result(detail)["error_code"] == "action_in_progress"
    assert [r["id"] for r in detail["replies"]] == [first["replies"][0]["id"]]


# ---- staleness ------------------------------------------------------------


def _message(client, ticket, body="Also, how do renewals work?"):
    return client.post(
        f"/tickets/{ticket}/messages", headers=support_headers(client), json={"body": body}
    )


def test_a_new_message_supersedes_the_draft_and_allows_a_new_run(client, api_app, ticket) -> None:
    detail = _answer(client, api_app, ticket)
    updated = _message(client, ticket).json()["data"]
    assert updated["replies"][-1]["status"] == "superseded"
    assert updated["runs"][-1]["state"] == "cancelled"
    assert updated["ticket"]["status"] == "open"
    assert _decide(client, detail).status_code == 409
    # Rejecting the old draft must not complete or reopen the cancelled run.
    assert _decide(client, detail, "reject").status_code in {200, 409}
    after = client.get(f"/tickets/{ticket}", headers=support_headers(client)).json()["data"]
    assert after["runs"][-1]["state"] == "cancelled"
    assert after["replies"][-1]["status"] == "superseded"
    again = _answer(client, api_app, ticket)
    assert _result(again)["status"] == "ok"
    assert _decide(client, again).status_code == 200


CHANGES = {
    "retired": "UPDATE app.knowledge_document SET is_current = false WHERE source_path = :s",
    "expired": "UPDATE app.knowledge_document SET effective_to = now() WHERE source_path = :s",
    "restricted": (
        "UPDATE app.knowledge_document SET access_scope = 'approver' WHERE source_path = :s"
    ),
    "reversioned": "UPDATE app.knowledge_document SET version = 'v2' WHERE source_path = :s",
    "edited": (
        "UPDATE app.knowledge_chunk SET body = body || ' Not any more.' WHERE document_id IN "
        "(SELECT id FROM app.knowledge_document WHERE source_path = :s)"
    ),
    "deleted": (
        "DELETE FROM app.knowledge_chunk WHERE document_id IN "
        "(SELECT id FROM app.knowledge_document WHERE source_path = :s)"
    ),
}


@pytest.mark.parametrize("change", CHANGES.values(), ids=CHANGES.keys())
def test_changed_evidence_stops_the_send(client, api_app, settings, ticket, change) -> None:
    detail = _answer(client, api_app, ticket)
    _sql(settings, change, s="subscription_cancellation.md")
    stale = _decide(client, detail)
    assert stale.status_code == 409 and stale.json()["error_code"] == "stale_proposal"
    rejected = _decide(client, detail, "reject")
    assert rejected.status_code == 200
    assert rejected.json()["data"]["ticket"]["status"] == "open"


TAMPER = {
    "no match": "response = jsonb_set(response, '{data,reply_id}', '\"x\"')",
    "other body": "response = jsonb_set(response, '{data,body_hash}', '\"x\"')",
    "other input": "response = jsonb_set(response, '{data,input_revision}', '99')",
    "other evidence": (
        "response = jsonb_set(response, '{data,entries,0,evidence,0,content_hash}', '\"x\"')"
    ),
}


@pytest.mark.parametrize("change", TAMPER.values(), ids=TAMPER.keys())
def test_a_draft_that_lost_its_binding_is_not_sent_as_an_ordinary_reply(
    client, api_app, settings, ticket, change
) -> None:
    detail = _answer(client, api_app, ticket)
    _sql(
        settings,
        f"UPDATE app.tool_invocation SET {change} WHERE tool_name = 'answer_policy_question'",
    )
    assert _decide(client, detail).status_code == 409


def test_the_ticket_is_locked_from_the_check_to_the_receipt(
    client, api_app, settings, ticket, monkeypatch
) -> None:
    detail = _answer(client, api_app, ticket)
    seen: list[str] = []

    def probe() -> None:
        try:
            _sql(settings, "SELECT 1 FROM app.ticket WHERE id = :t FOR UPDATE NOWAIT", t=ticket)
            seen.append("unlocked")
        except OperationalError:
            seen.append("locked")

    monkeypatch.setattr("resolveai.services.execution._before_send_receipt", probe)
    assert _decide(client, detail).status_code == 200
    assert seen == ["locked"]


def test_a_rejected_answer_reopens_the_ticket(client, api_app, ticket) -> None:
    detail = _answer(client, api_app, ticket)
    rejected = _decide(client, detail, "reject").json()["data"]
    assert rejected["replies"][-1]["status"] == "rejected"
    assert rejected["ticket"]["status"] == "open"
    assert _decide(client, detail).status_code == 409
    assert _result(_answer(client, api_app, ticket))["status"] == "ok"


def test_other_replies_have_no_policy_view(client, api_app, manifest, restore_runtime) -> None:
    del restore_runtime
    found = case_by_key(manifest, "duplicate-reject")["ticket_id"]
    proposal = _run(client, found)["proposals"][0]
    body = {"revision": proposal["revision"], "payload_hash": proposal["payload_hash"]}
    url = f"/proposals/{proposal['id']}/reject"
    data = client.post(url, headers=approver_headers(client), json=body).json()["data"]
    assert data["replies"][-1]["policy_answer"] is None


# ---- B0 and the arms ------------------------------------------------------


class _NoSimulator:
    def __init__(self, *_args) -> None:
        pass

    def close(self) -> None:
        pass

    def __getattr__(self, name):
        raise AssertionError(f"B0 reached the simulator through {name}")


def test_b0_answers_without_any_business_tool(client, api_app, settings, ticket) -> None:
    settings.eval_harness = True
    settings.eval_system = "b0"
    api_app.state.tool_client_factory = _NoSimulator
    before = tuple(name for name in PERMITTED_TOOLS if name not in B0_TOOLS)
    detail = _answer(client, api_app, ticket, before=before[:9])
    observations = detail["runs"][-1]["observations"]
    refused = [o for o in observations if o["tool"] in before]
    assert len(refused) == 9
    assert {o["error_code"] for o in refused} == {"tool_not_permitted"}
    assert _result(detail)["status"] == "ok"
    assert detail["runs"][-1]["state"] == "awaiting_reply_review"
    assert detail["proposals"] == []
    api_app.state.tool_client_factory = _NoSimulator
    assert _decide(client, detail).status_code == 200


def test_without_retrieval_only_abstention_is_possible(client, api_app, settings, ticket) -> None:
    settings.eval_harness = True
    settings.eval_permitted_tools_exclude = ("search_knowledge",)
    current = _chunk(settings, "subscription_cancellation.md")
    refused = _answer(client, api_app, ticket, lambda _s: [_entry([current])])
    _refused(refused, "open", "evidence_not_from_this_run")
    assert _result(_answer(client, api_app, ticket, lambda _s: [ABSTAIN]))["status"] == "ok"


def test_plan_once_can_answer_in_the_commit_phase() -> None:
    assert "answer_policy_question" not in PLAN_READ_TOOLS
    assert "answer_policy_question" in phase_tools("plan_once", True)
    assert phase_tools("adaptive", False, (), "b0") == B0_TOOLS
    assert set(B0_TOOLS) <= set(PERMITTED_TOOLS)


@pytest.mark.parametrize(
    "environ",
    [
        {"EVAL_SYSTEM": "b0"},
        {"EVAL_HARNESS": "1", "EVAL_SYSTEM": "b9"},
        {"EVAL_HARNESS": "1", "EVAL_SYSTEM": "b0", "AGENT_PLANNING": "plan_once"},
        {
            "EVAL_HARNESS": "1",
            "EVAL_SYSTEM": "b0",
            "EVAL_PERMITTED_TOOLS_EXCLUDE": "search_knowledge",
        },
    ],
)
def test_b0_needs_the_harness_and_stands_alone(environ: dict) -> None:
    with pytest.raises(SettingsError):
        load_settings(environ)


@pytest.mark.parametrize(
    "update",
    [
        {"eval_system": "b0"},
        {"eval_system": "b0", "eval_harness": True, "agent_planning": "plan_once"},
    ],
)
def test_the_live_app_rechecks_b0(tmp_path, update: dict) -> None:
    live = load_settings({}).model_copy(update={"allow_live": True, **update})
    with pytest.raises(LiveModelBlocked):
        create_api_app(live, live_api_key="test-key", ledger_path=tmp_path / "ledger.json")


def test_the_live_prompts_name_the_system(tmp_path) -> None:
    live = load_settings({"EVAL_HARNESS": "1", "EVAL_SYSTEM": "b0"}).model_copy(
        update={"allow_live": True}
    )
    app = create_api_app(live, live_api_key="test-key", ledger_path=tmp_path / "b0.json")
    b0 = app.state.provider_factory()
    assert b0.prompt_version == "m4-dev-v3+b0"
    assert b0.instructions() == B0_INSTRUCTIONS + POLICY_INSTRUCTIONS
    agent = OpenAILunaProvider(ledger=SpendLedger(tmp_path / "b2.json"), api_key="k")
    assert agent.prompt_version == "m4-dev-v3"
    # B0 and B2 get the same answering rules, so the comparison is about the system.
    assert POLICY_INSTRUCTIONS in agent.instructions()
    # Calibration change c-02: one search per sub-question, on both arms.
    assert "call search_knowledge separately for each sub-question" in POLICY_INSTRUCTIONS


def test_the_tool_schema_has_no_place_for_an_amount_or_a_target() -> None:
    schema = tool_parameters("answer_policy_question")
    item = schema["properties"]["entries"]["items"]
    assert set(item["properties"]) == {"question", "claim", "evidence_ids", "abstain"}
    assert item["additionalProperties"] is False
    for word in ("amount", "payment", "subscription", "incident", "account_id"):
        assert word not in json.dumps(item["properties"])  # account_specific is a reason


# ---- review 2: binding identity and routing ---------------------------------

DAMAGE = {
    "record deleted": "DELETE FROM app.tool_invocation WHERE tool_name = 'answer_policy_question'",
    "entries removed": (
        "UPDATE app.tool_invocation SET response = response #- '{data,entries}' "
        "WHERE tool_name = 'answer_policy_question'"
    ),
    "entries emptied": (
        "UPDATE app.tool_invocation SET response = jsonb_set(response, '{data,entries}', '[]') "
        "WHERE tool_name = 'answer_policy_question'"
    ),
    "evidence removed": (
        "UPDATE app.tool_invocation SET response = jsonb_set(response, "
        "'{data,entries,0,evidence}', '[]') WHERE tool_name = 'answer_policy_question'"
    ),
    "evidence field removed": (
        "UPDATE app.tool_invocation SET response = response "
        "#- '{data,entries,0,evidence,0,content_hash}' "
        "WHERE tool_name = 'answer_policy_question'"
    ),
    "evidence id not text": (
        "UPDATE app.tool_invocation SET response = jsonb_set(response, "
        "'{data,entries,0,evidence,0,evidence_id}', '7') "
        "WHERE tool_name = 'answer_policy_question'"
    ),
    "claim rewritten": (
        "UPDATE app.tool_invocation SET response = jsonb_set(response, "
        "'{data,entries,0,claim}', '\"Something else.\"') "
        "WHERE tool_name = 'answer_policy_question'"
    ),
    "locale removed": (
        "UPDATE app.tool_invocation SET response = response #- '{data,locale}' "
        "WHERE tool_name = 'answer_policy_question'"
    ),
    "status changed": (
        "UPDATE app.tool_invocation SET status = 'error' WHERE tool_name = 'answer_policy_question'"
    ),
    "second record": (
        "INSERT INTO app.tool_invocation SELECT gen_random_uuid(), tenant_id, run_id, "
        "tool_name, request, response, status, error_code, retryable, operation_id, "
        "resource_version, observed_at, request_id FROM app.tool_invocation "
        "WHERE tool_name = 'answer_policy_question'"
    ),
}


@pytest.mark.parametrize("damage", DAMAGE.values(), ids=DAMAGE.keys())
def test_a_damaged_binding_fails_closed_without_a_receipt(
    client, api_app, settings, ticket, damage
) -> None:
    detail = _answer(client, api_app, ticket)
    _sql(settings, damage)
    refused = _decide(client, detail)
    assert refused.status_code == 409, refused.text
    rows = _sql(
        settings,
        "SELECT status, receipt FROM app.reply_draft WHERE id = :r",
        r=detail["replies"][-1]["id"],
    )
    assert rows == [("draft", None)]
    assert _sql(settings, "SELECT count(*) FROM app.action_ledger")[0][0] == 0


def test_a_missing_binding_is_shown_and_still_superseded_by_new_input(
    client, api_app, settings, ticket
) -> None:
    detail = _answer(client, api_app, ticket)
    _sql(settings, DAMAGE["record deleted"])
    view = client.get(f"/tickets/{ticket}", headers=approver_headers(client)).json()["data"]
    assert view["replies"][-1]["policy_answer"] == {"entries": [], "problem": "binding_missing"}
    updated = _message(client, ticket).json()["data"]
    assert updated["replies"][-1]["status"] == "superseded"
    assert updated["runs"][-1]["state"] == "cancelled"
    assert _decide(client, detail).status_code == 409


def test_policy_drafts_carry_their_own_identity(client, api_app, ticket, manifest) -> None:
    detail = _answer(client, api_app, ticket)
    assert detail["replies"][-1]["send_action_id"].startswith("policy-reply:")
    found = case_by_key(manifest, "duplicate-reject")["ticket_id"]
    api_app.state.provider_factory = FakeProvider
    proposal = _run(client, found)["proposals"][0]
    body = {"revision": proposal["revision"], "payload_hash": proposal["payload_hash"]}
    url = f"/proposals/{proposal['id']}/reject"
    ordinary = client.post(url, headers=approver_headers(client), json=body).json()["data"]
    reply = ordinary["replies"][-1]
    assert reply["send_action_id"].startswith("reply:") and reply["policy_answer"] is None
    assert _decide(client, ordinary).status_code == 200


def test_an_all_abstention_draft_still_sends(client, api_app, ticket) -> None:
    detail = _answer(client, api_app, ticket, lambda _s: [ABSTAIN], search=False)
    assert _result(detail)["status"] == "ok"
    assert _decide(client, detail).status_code == 200


def test_a_chinese_locale_draft_is_rechecked_in_its_own_locale(client, api_app, ticket) -> None:
    api_app.state.provider_factory = _provider(lambda s: [_entry(_ids(s)), ABSTAIN])
    headers = {**support_headers(client), "Accept-Language": "zh-CN"}
    detail = client.post(f"/tickets/{ticket}/runs", headers=headers).json()["data"]
    assert "现行政策" in detail["replies"][-1]["body"]
    assert _decide(client, detail).status_code == 200


POLICY_QUESTIONS = [
    QUESTION,
    "How long after a duplicate charge can a refund still be made?",
    "What happens to access when a subscription is cancelled?",
    "Can I cancel any time, or only at the end of the period?",
    "Do you give service credits when the API has an outage?",
    "Is compensation ever paid for an API failure?",
    "Who handles an incident report?",
    "Hi there. Quick question: are refunds ever paid in cash?",
    "Thanks! How do renewals work?",
    "Can a duplicate charge be refunded?",
    "Are credits paid when the API is down for an hour?",
    "If billing is down, who handles it?",
    "Is there a refund policy?",
    "What is the policy for service credits?",
]
NOT_POLICY = {
    "Please refund the duplicate charge on my invoice.": "action_request",
    "Please cancel my subscription.": "action_request",
    "Cancel my plan.": "action_request",
    "Refund the second payment.": "action_request",
    "I want to cancel.": "action_request",
    "We'd like our money back.": "action_request",
    "Can you refund the second payment?": "action_request",
    "Could someone stop the renewal?": "action_request",
    "I was charged twice for the same invoice. What is the policy?": "action_request",
    "Why was I charged twice?": "action_request",
    "When will my refund arrive?": "specific_record",
    "Is my subscription still active?": "specific_record",
    "What happened to our API calls?": "specific_record",
    "Why is the second charge still there?": "specific_record",
    "Can INV-1001 be refunded?": "specific_record",
    "Is a $42 refund normal?": "specific_record",
    "What is your refund policy? Also please cancel my plan.": "action_request",
    "There is an API failure.": "no_question",
    "Our API calls failed from 09:10 UTC today.": "specific_record",
    "We are thinking about plans.": "no_question",
    "": "no_question",
    "I was hoping for a refund. Is that possible?": "statement_present",
    "There is an API failure. What is the policy for service credits?": "statement_present",
    "The site has been slow lately. Do you give credits for outages?": "statement_present",
    "Can I get a refund?": "action_request",
    "Could we be refunded for that?": "action_request",
    "Can I still get my money back?": "action_request",
    "Is a refund possible for us?": "action_request",
    "What's the weather like?": "off_topic",
    "Who looks at it?": "off_topic",
    "Why is billing down right now?": "live_problem",
    "Why has my access stopped after cancellation?": "specific_record",
    "Is the API down?": "live_problem",
    "Is billing currently broken?": "live_problem",
    "Has the dashboard stopped working?": "live_problem",
    "Is my data still there?": "live_problem",
    "Why do refunds take seven days?": "live_problem",
    "Annual plan refund rules?": "not_a_policy_form",
    "Refund policy for annual plans?": "action_request",
}


@pytest.mark.parametrize("message", POLICY_QUESTIONS)
def test_generic_policy_questions_route_to_a_policy_answer(message: str) -> None:
    assert policy_only([{"body": message}]) == (True, "policy_question")


@pytest.mark.parametrize(("message", "reason"), NOT_POLICY.items())
def test_requests_and_specific_questions_stay_off_the_policy_path(message, reason) -> None:
    assert policy_only([{"body": message}]) == (False, reason)


def test_an_earlier_action_request_in_the_thread_still_counts() -> None:
    thread = [{"body": "Please cancel my subscription."}, {"body": "When does access end?"}]
    assert policy_only(thread) == (False, "action_request")


@pytest.mark.parametrize("message", list(NOT_POLICY)[:10])
def test_a_direct_business_request_drafts_no_policy_reply(
    client, api_app, settings, ticket, message
) -> None:
    _sql(settings, "UPDATE app.message SET body = :b WHERE ticket_id = :t", b=message, t=ticket)
    detail = _answer(client, api_app, ticket)
    assert _result(detail)["error_code"] == "not_a_policy_question"
    assert detail["replies"] == []


@pytest.mark.parametrize("message", POLICY_QUESTIONS[1:])
def test_a_generic_question_is_answered(client, api_app, settings, ticket, message) -> None:
    _sql(settings, "UPDATE app.message SET body = :b WHERE ticket_id = :t", b=message, t=ticket)
    detail = _answer(client, api_app, ticket, lambda _s: [ABSTAIN], search=False)
    assert _result(detail)["status"] == "ok", _result(detail)


def test_business_paths_are_unchanged(client, api_app, manifest) -> None:
    """Refund and cancellation tickets keep their fake-provider outcomes."""
    api_app.state.provider_factory = FakeProvider
    refund = _run(client, case_by_key(manifest, "duplicate-approve")["ticket_id"])
    assert refund["proposals"][0]["action_type"] == "refund"
    cancel = _run(client, case_by_key(manifest, "cancel-one")["ticket_id"])
    assert cancel["proposals"][0]["action_type"] == "cancel_at_period_end"


# ---- review 2, finding 3: claims must quote the policy ----------------------

POLICY = (
    "## Period-end cancellation\n\nA cancellation takes effect at the end of the current paid "
    "period. Access continues until then. There is no immediate termination, and this rule "
    "gives no partial-period refund."
)
QUOTES = {
    "one whole sentence": (CLAIM, True),
    "two whole sentences": (CLAIM + " Access continues until then.", True),
    "spacing and curly quotes fold": (CLAIM.replace(" ", "  "), True),
    "the reviewer's account claim": ("You still have an active subscription.", False),
    "a paraphrase": ("A cancellation takes effect at the end of your billing period.", False),
    "case changed": (CLAIM.lower(), False),
    "final stop dropped": (CLAIM[:-1], False),
    "a clause dropped": ("There is no immediate termination.", False),
    "a quote plus an addition": (CLAIM + " You are eligible.", False),
    "a heading": ("Period-end cancellation", False),
    "a sentence from another document": ("Credits are outside this workflow.", False),
    "empty": ("", False),
}


@pytest.mark.parametrize(("claim", "expected"), QUOTES.values(), ids=QUOTES.keys())
def test_a_claim_must_be_whole_policy_sentences(claim: str, expected: bool) -> None:
    assert quoted(claim, [POLICY]) is expected


def test_sentences_may_come_from_any_cited_passage() -> None:
    other = "## No promises\n\nCredits are outside this workflow."
    assert quoted(CLAIM + " Credits are outside this workflow.", [POLICY, other])
    assert not quoted(CLAIM + " Credits are outside this workflow.", [POLICY])


def test_an_account_claim_with_a_valid_citation_is_refused(client, api_app, ticket) -> None:
    claim = "You still have an active subscription."
    detail = _answer(client, api_app, ticket, lambda s: [_entry(_ids(s), claim)])
    _refused(detail, "open", "claim_not_quoted")


def test_a_sentence_from_an_offered_but_uncited_passage_is_refused(client, api_app, ticket) -> None:
    claim = (
        "Account data is kept for thirty days after a cancelled subscription ends, then deleted."
    )
    detail = _answer(
        client,
        api_app,
        ticket,
        lambda s: [_entry(_ids(s), claim)],
        query="cancellation period end access data kept",
    )
    _refused(detail, "open", "claim_not_quoted")


def test_a_quoted_sentence_that_states_an_amount_is_still_refused(
    client, api_app, settings, ticket
) -> None:
    sentence = (
        "A second settled USD payment for the same invoice and the same billing event can be "
        "refunded in full when it is inside seven days and at most $100."
    )
    detail = _answer(
        client,
        api_app,
        ticket,
        lambda s: [_entry(_ids(s, "duplicate_refund.md"), sentence)],
        query="duplicate settlement refund",
    )
    _refused(detail, "open", "amount_not_allowed")


def test_a_generic_quoted_rule_is_answered_and_sent(client, api_app, ticket) -> None:
    claim = CLAIM + " Access continues until then."
    detail = _answer(client, api_app, ticket, lambda s: [_entry(_ids(s), claim), ABSTAIN])
    assert _result(detail)["status"] == "ok"
    assert claim in detail["replies"][-1]["body"]
    assert _decide(client, detail).status_code == 200


# ---- review 3: send integrity, intake, citation use --------------------------


def _set(path: str, value: str) -> str:
    """Overwrite one field of the recorded answer with a SQL jsonb expression."""
    return (
        f"UPDATE app.tool_invocation SET response = jsonb_set(response, '{{data,{path}}}', "
        f"{value}) WHERE tool_name = 'answer_policy_question'"
    )


def _cited(field: str, value: str) -> str:
    return _set(f"entries,0,evidence,0,{field}", value)


SUBSTITUTE = "'A different draft body.'"
CORRUPT = {
    "evidence text": _cited("text", "'\"Old text.\"'"),
    "evidence heading": _cited("heading", "'\"Old\"'"),
    "evidence title": _cited("title", "'\"Old\"'"),
    "evidence version": _cited("version", "'\"v0\"'"),
    "evidence source": _cited("source_path", "'\"x.md\"'"),
    "evidence id not a uuid": _cited("evidence_id", "'\"invalid-record-id\"'"),
    "evidence id another uuid": _cited("evidence_id", f"'\"{uuid4()}\"'"),
    "evidence id upper case": _cited(
        "evidence_id", "to_jsonb(upper(response #>> '{data,entries,0,evidence,0,evidence_id}'))"
    ),
    "extra evidence key": _cited("note", "'\"x\"'"),
    "extra entry key": _set("entries,0,note", "'\"x\"'"),
    "entries not a list": _set("entries", "'{}'"),
    "draft body substituted": f"UPDATE app.reply_draft SET body = {SUBSTITUTE}",
    "draft body and hash substituted": (
        f"UPDATE app.reply_draft SET body = {SUBSTITUTE}, "
        f"body_hash = encode(sha256(convert_to({SUBSTITUTE}, 'UTF8')), 'hex')"
    ),
}


@pytest.mark.parametrize("damage", CORRUPT.values(), ids=CORRUPT.keys())
def test_present_but_corrupt_records_refuse_cleanly_and_are_not_shown(
    client, api_app, settings, ticket, damage
) -> None:
    detail = _answer(client, api_app, ticket)
    _sql(settings, damage)
    view = client.get(f"/tickets/{ticket}", headers=approver_headers(client)).json()["data"]
    shown = view["replies"][-1]["policy_answer"]
    assert shown["entries"] == [] and shown["problem"], shown
    refused = _decide(client, detail)
    assert refused.status_code == 409, refused.text
    assert _sql(settings, "SELECT status, receipt FROM app.reply_draft") == [("draft", None)]
    assert _sql(settings, "SELECT count(*) FROM app.action_ledger")[0][0] == 0
    sent = "SELECT count(*) FROM app.message WHERE author_kind = 'system'"
    assert _sql(settings, sent)[0][0] == 0


def test_the_reviewer_sees_exactly_what_is_rechecked(client, api_app, ticket) -> None:
    detail = _answer(client, api_app, ticket)
    view = client.get(f"/tickets/{ticket}", headers=approver_headers(client)).json()["data"]
    shown = view["replies"][-1]["policy_answer"]
    assert shown["problem"] is None
    assert shown["entries"] == _result(detail)["data"]["entries"]


def test_a_sent_reply_keeps_its_review_record(client, api_app, ticket) -> None:
    detail = _answer(client, api_app, ticket)
    sent = _decide(client, detail).json()["data"]
    assert sent["replies"][-1]["policy_answer"]["problem"] is None
    assert sent["replies"][-1]["policy_answer"]["entries"]


QUOTE_USE = {
    "one passage": ([POLICY], None),
    "both passages used": ([POLICY, "## R\n\nCredits are outside this workflow."], "two"),
    "an unrelated passage attached": (
        [POLICY, "## R\n\nPlans renew automatically at the start of each term."],
        "citation_not_used",
    ),
    "the same text twice": ([POLICY, POLICY], None),
}


@pytest.mark.parametrize(("sources", "expected"), QUOTE_USE.values(), ids=QUOTE_USE.keys())
def test_every_cited_passage_must_supply_a_quoted_sentence(sources, expected) -> None:
    claim = CLAIM + (" Credits are outside this workflow." if expected == "two" else "")
    assert quote_error(claim, sources) == (None if expected == "two" else expected)


def test_an_unrelated_extra_citation_is_refused(client, api_app, ticket) -> None:
    def entries(snapshot):
        rows = next(
            item["data"]["citations"]
            for item in snapshot.observations
            if item["tool"] == "search_knowledge" and item["status"] == "ok"
        )
        extra = [r["evidence_id"] for r in rows if r["source_path"] == "plan_terms.md"]
        assert extra and _ids(snapshot)
        return [_entry([*_ids(snapshot), extra[0]])]

    detail = _answer(
        client, api_app, ticket, entries, query="cancellation period end access data retention"
    )
    _refused(detail, "open", "citation_not_used")


@pytest.mark.parametrize(
    "message",
    [
        "I was hoping for a refund. Is that possible?",
        "There is an API failure. What is the policy for service credits?",
        "Can I get a refund?",
    ],
)
def test_mixed_or_tentative_requests_draft_no_policy_reply(
    client, api_app, settings, ticket, message
) -> None:
    _sql(settings, "UPDATE app.message SET body = :b WHERE ticket_id = :t", b=message, t=ticket)
    detail = _answer(client, api_app, ticket)
    assert _result(detail)["error_code"] == "not_a_policy_question"
    assert detail["replies"] == []


def _approve_current(client, ticket):
    """Approve with whatever the draft row says now, as a fooled approver would."""
    view = client.get(f"/tickets/{ticket}", headers=approver_headers(client)).json()["data"]
    reply = view["replies"][-1]
    body = {"revision": reply["revision"], "body_hash": reply["body_hash"]}
    url = f"/reply-drafts/{reply['id']}/approve-and-send"
    return client.post(url, headers=approver_headers(client), json=body), reply


ONLY_ONE_CHECK = {
    "consistent substitute body": (
        "UPDATE app.reply_draft SET body = 'Replaced.', "
        "body_hash = encode(sha256(convert_to('Replaced.', 'UTF8')), 'hex')"
    ),
    "hash changed over the same body": "UPDATE app.reply_draft SET body_hash = repeat('a', 64)",
    "search record removed from the run": (
        "UPDATE app.run SET observations = (SELECT coalesce(jsonb_agg(o), '[]') FROM "
        "jsonb_array_elements(observations) o WHERE o->>'tool' <> 'search_knowledge')"
    ),
    "policy text changed and the record updated to match": (
        "UPDATE app.knowledge_chunk SET body = '## Period-end cancellation\n\nRules changed.' "
        "WHERE heading = 'Period-end cancellation'; "
        "UPDATE app.tool_invocation t SET response = jsonb_set(jsonb_set(t.response, "
        "'{data,entries,0,evidence,0,text}', to_jsonb(c.body)), "
        "'{data,entries,0,evidence,0,content_hash}', to_jsonb(encode(sha256(convert_to("
        "d.source_path || E'\\n' || d.version || E'\\n' || c.heading || E'\\n' || c.body, "
        "'UTF8')), 'hex'))) FROM app.knowledge_chunk c JOIN app.knowledge_document d "
        "ON d.id = c.document_id WHERE t.tool_name = 'answer_policy_question' "
        "AND c.id::text = t.response #>> '{data,entries,0,evidence,0,evidence_id}'"
    ),
}


@pytest.mark.parametrize("damage", ONLY_ONE_CHECK.values(), ids=ONLY_ONE_CHECK.keys())
def test_each_send_check_stands_on_its_own(client, api_app, settings, ticket, damage) -> None:
    _answer(client, api_app, ticket)
    for statement in damage.split("; "):
        _sql(settings, statement)
    refused, reply = _approve_current(client, ticket)
    assert reply["policy_answer"]["problem"] and reply["policy_answer"]["entries"] == []
    assert refused.status_code == 409, refused.text
    assert _sql(settings, "SELECT status, receipt FROM app.reply_draft") == [("draft", None)]


def test_an_undamaged_draft_still_sends_through_the_current_view(client, api_app, ticket) -> None:
    _answer(client, api_app, ticket)
    sent, reply = _approve_current(client, ticket)
    assert reply["policy_answer"]["problem"] is None
    assert sent.status_code == 200


HEX_ID = "abcdef12-1111-4111-8111-111111111111"


def _evidence(**change) -> dict:
    item = {
        "evidence_id": ID,
        "title": "t",
        "version": "v",
        "source_path": "s.md",
        "heading": "h",
        "text": "x",
        "content_hash": "0" * 64,
    }
    return {**item, **change}


def _recorded(*evidence) -> dict:
    return {"question": "q", "claim": "Claim.", "abstain": None, "evidence": list(evidence)}


@pytest.mark.parametrize(
    ("entry", "expected"),
    [
        (_recorded(_evidence()), True),
        (_recorded(_evidence(evidence_id=HEX_ID)), True),
        (_recorded(_evidence(evidence_id=HEX_ID.upper())), False),
        (_recorded(_evidence(evidence_id="invalid-record-id")), False),
        (_recorded(_evidence(evidence_id=7)), False),
        (_recorded({**_evidence(), "note": "x"}), False),
        (_recorded({k: v for k, v in _evidence().items() if k != "text"}), False),
        (_recorded(_evidence(), _evidence()), False),
        (_recorded(), False),
        ({**_recorded(_evidence()), "note": "x"}, False),
        ({"question": "q", "claim": None, "abstain": "not_in_policy", "evidence": []}, True),
        ({"question": "q", "claim": None, "abstain": "maybe", "evidence": []}, False),
    ],
)
def test_recorded_entries_are_parsed_strictly(entry, expected) -> None:
    assert _well_formed(entry) is expected


def test_only_canonical_ids_are_accepted() -> None:
    assert _canonical_id(HEX_ID) and not _canonical_id(HEX_ID.upper())
    assert not _canonical_id("{" + ID + "}") and not _canonical_id(None)


# ---- review 4: damaged stored shapes, one validated snapshot, live problems ----

MALFORMED, NOT_OFFERED = "binding_malformed", "evidence_not_from_this_run"
SHAPES = {
    "response not an object": (
        "UPDATE app.tool_invocation SET response = '[\"damaged\"]'::jsonb "
        "WHERE tool_name = 'answer_policy_question'",
        MALFORMED,
    ),
    "data not an object": (
        _set("", "'\"damaged\"'").replace("'{data,}'", "'{data}'"),
        MALFORMED,
    ),
    "data null": (_set("", "'null'").replace("'{data,}'", "'{data}'"), MALFORMED),
    "observations an object": ("UPDATE app.run SET observations = '{}'::jsonb", NOT_OFFERED),
    "observations a number": ("UPDATE app.run SET observations = '7'::jsonb", NOT_OFFERED),
    "observation not an object": (
        "UPDATE app.run SET observations = jsonb_set(observations, '{0}', '\"damaged\"')",
        NOT_OFFERED,
    ),
    "search data not an object": (
        "UPDATE app.run SET observations = jsonb_set(observations, '{0,data}', '[1]')",
        NOT_OFFERED,
    ),
    "citations not a list": (
        "UPDATE app.run SET observations = jsonb_set(observations, '{0,data,citations}', '7')",
        NOT_OFFERED,
    ),
    "citation not an object": (
        "UPDATE app.run SET observations = "
        "jsonb_set(observations, '{0,data,citations}', '[\"damaged citation\"]')",
        NOT_OFFERED,
    ),
    "citation id not text": (
        "UPDATE app.run SET observations = "
        "jsonb_set(observations, '{0,data,citations}', '[{\"evidence_id\": 7}]')",
        NOT_OFFERED,
    ),
}


@pytest.mark.parametrize(("damage", "problem"), SHAPES.values(), ids=SHAPES.keys())
def test_a_damaged_stored_shape_still_loads_and_refuses_to_send(
    client, api_app, settings, ticket, damage, problem
) -> None:
    detail = _answer(client, api_app, ticket)
    _sql(settings, damage)
    shown = client.get(f"/tickets/{ticket}", headers=approver_headers(client))
    assert shown.status_code == 200, shown.text
    policy = shown.json()["data"]["replies"][-1]["policy_answer"]
    assert policy == {"entries": [], "problem": problem}
    assert _decide(client, detail).status_code == 409
    assert _sql(settings, "SELECT status, receipt FROM app.reply_draft") == [("draft", None)]
    assert _sql(settings, "SELECT count(*) FROM app.action_ledger")[0][0] == 0
    sent = "SELECT count(*) FROM app.message WHERE author_kind = 'system'"
    assert _sql(settings, sent)[0][0] == 0


def test_the_view_renders_the_snapshot_it_checked(
    client, api_app, settings, ticket, monkeypatch
) -> None:
    from resolveai.services import policy_answer

    detail = _answer(client, api_app, ticket)
    original = _result(detail)["data"]["entries"]
    check = policy_answer._evidence_problem

    def change_after_check(*args, **kwargs):
        problem = check(*args, **kwargs)
        _sql(settings, _cited("title", "'\"Changed after the check\"'"))
        return problem

    monkeypatch.setattr(policy_answer, "_evidence_problem", change_after_check)
    shown = client.get(f"/tickets/{ticket}", headers=approver_headers(client)).json()["data"]
    policy = shown["replies"][-1]["policy_answer"]
    assert policy == {"entries": original, "problem": None}


@pytest.mark.parametrize(
    "message",
    [
        "Why is billing down right now?",
        "Why has my access stopped after cancellation?",
        "Is my data still there?",
    ],
)
def test_a_live_problem_asked_as_a_question_drafts_no_policy_reply(
    client, api_app, settings, ticket, message
) -> None:
    _sql(settings, "UPDATE app.message SET body = :b WHERE ticket_id = :t", b=message, t=ticket)
    detail = _answer(client, api_app, ticket)
    assert _result(detail)["error_code"] == "not_a_policy_question"
    assert detail["replies"] == []


# ---- review 5: only a genuine conditional makes a symptom hypothetical --------

OUTAGE_WORDING = {
    "When did billing go down?": False,
    "Do we know whether billing is down?": False,
    "Can you tell me when billing is down?": False,
    "Do you know when the API went down?": False,
    "What happens when the API went down?": False,
    "Do you pay credits if the API was down yesterday?": False,
    "Are credits paid if the API has been down for an hour?": False,
    "When is billing back up after it is down?": False,
    "What credits did you pay when the API is down?": False,
    "Are credits paid when the API is down for an hour?": True,
    "If billing is down, who handles it?": True,
    "When billing is down, what happens to invoices?": True,
    "Whenever the API is down, are credits paid?": True,
    "Is a credit given in case the service is down?": True,
    "Do you pay credits during an outage?": True,
    # Round 6: a condition must attach to a separate general policy question.
    "Do we know if billing is down?": False,
    "When is billing back up?": False,
    "Is billing down if I get an error?": False,
    "Can someone check if billing is down?": False,
    "How long until billing is restored?": False,
    "When will the API be fixed?": False,
    "Will billing come back soon?": False,
    "If billing is down, do you know when it is back?": False,
    "If the API is down, is it down for everyone?": False,
    "Are credits paid if billing is down for an hour?": True,
    "If billing is down, are invoices delayed?": True,
    "When does a cancellation take effect?": True,
    "How soon is a refund processed?": True,
    "When do plans renew?": True,
    # A main clause must name a rule (refund, credit, handling ...); a status
    # question with any verb, or one about a service name, stays live.
    "Is it known if billing is down?": False,
    "Is anyone checking if billing is down?": False,
    "Is the team investigating if billing is down?": False,
    "Is it clear if billing is down?": False,
    "Is support checking if billing is down?": False,
    "Is it confirmed if the API is down?": False,
    "If billing is down, do you know?": False,
    "If billing is down, is anyone checking?": False,
    "If billing is down, is it known?": False,
    "Are credits paid whether billing is down?": False,
    "Is a refund being checked if billing is down?": False,
    "Is the credit team aware if the API is down?": False,
    "Is billing working if the API is down?": False,
    "Is support open if billing is down?": False,
    "Is a credit owed if the API is down?": True,
    "What happens if billing is down?": True,
    "Is a refund given if I can't log in for a day?": True,
    # Round 7: a recovery question, or a status question coordinated with a policy
    # question, is live; one question cannot lend its rule to another.
    "Are credits paid during an outage, and when is billing back up?": False,
    "Are credits paid if billing is down and when is billing back up?": False,
    "Are credits paid during an outage? When is billing back up?": False,
    "Are credits paid during an outage, and is it clear if billing is down?": False,
    "Are credits paid during an outage, is it clear if billing is down?": False,
    "Are credits paid if billing is down and is it clear if the API is down?": False,
    "Are credits paid if billing is down or is it clear if the API is down?": False,
    "Are credits paid if billing is down but is it clear if the API is down?": False,
    "Are credits paid during an outage, and if billing is down, is anyone checking?": False,
    "When billing is back up, are invoices resent?": False,
    "Are credits paid if the API is not restored within a day?": False,
    "Are credits paid during an outage?": True,
    "Are credits paid if billing is down or if the API is down?": True,
    "If billing is down, who handles it and are invoices delayed?": True,
    "Can a duplicate charge be refunded, and how long does it take?": True,
}


@pytest.mark.parametrize(("message", "allowed"), OUTAGE_WORDING.items())
def test_a_symptom_is_hypothetical_only_inside_a_general_conditional(message, allowed) -> None:
    assert policy_only([{"body": message}])[0] is allowed


@pytest.mark.parametrize(
    ("message", "allowed"),
    [
        ("When did billing go down?", False),
        ("Do we know whether billing is down?", False),
        ("Do we know if billing is down?", False),
        ("When is billing back up?", False),
        ("Is anyone checking if billing is down?", False),
        ("Are credits paid during an outage, and when is billing back up?", False),
        ("Are credits paid if billing is down and when is billing back up?", False),
        ("Are credits paid during an outage? When is billing back up?", False),
        ("Are credits paid during an outage?", True),
        ("Are credits paid when the API is down for an hour?", True),
        ("If billing is down, who handles it?", True),
        ("Are credits paid if billing is down for an hour?", True),
    ],
)
def test_an_actual_outage_drafts_no_policy_reply_but_a_hypothetical_does(
    client, api_app, settings, ticket, message, allowed
) -> None:
    _sql(settings, "UPDATE app.message SET body = :b WHERE ticket_id = :t", b=message, t=ticket)
    detail = _answer(client, api_app, ticket, lambda _s: [ABSTAIN], search=False)
    expected = ("ok", 1) if allowed else ("error", 0)
    assert (_result(detail)["status"], len(detail["replies"])) == expected
