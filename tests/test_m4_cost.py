"""M4.1 cost accounting: cache-write pricing, attempt reservations and spend scopes.

Local checks only. No network call is made.
"""

from __future__ import annotations

import httpx
import pytest

from resolveai.agent.live_models import OpenAILunaProvider
from resolveai.agent.pricing import (
    LUNA_CACHE_WRITE_12H,
    LUNA_CACHE_WRITE_30M,
    LUNA_OUTPUT,
    MAX_OUTPUT_TOKENS,
    luna_actual,
    luna_reservation,
    tokens_cost,
)
from resolveai.agent.provider import RunSnapshot
from resolveai.agent.spend import ScopeLimit, SpendLedger
from resolveai.settings import LiveModelBlocked


class _Response:
    def __init__(self, status_code: int, payload: dict) -> None:
        self.status_code = status_code
        self._payload = payload

    def json(self) -> dict:
        return self._payload


def _snapshot(ticket: str = "ticket-1") -> RunSnapshot:
    return RunSnapshot(
        observations=[],
        messages=[{"revision": 1, "author_kind": "customer", "body": "I was charged twice."}],
        tenant_id="tenant",
        account_id="account",
        ticket_id=ticket,
    )


def _usage(
    input_tokens: int, output_tokens: int, *, cached: int = 0, w30: int = 0, w12: int = 0
) -> dict:
    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "input_tokens_details": {
            "cached_tokens": cached,
            "cache_write_tokens": w30 + w12,
            "cache_write_tokens_details": {"ttl_30m_tokens": w30, "ttl_12h_tokens": w12},
        },
        "output_tokens_details": {"reasoning_tokens": 0},
    }


def test_reservation_prices_all_input_at_the_write_rate() -> None:
    assert luna_reservation(24_000) == tokens_cost(24_000, LUNA_CACHE_WRITE_30M) + tokens_cost(
        MAX_OUTPUT_TOKENS, LUNA_OUTPUT
    )
    assert luna_reservation(24_000) == 4_024
    assert luna_reservation(24_000, cache_ttl="12h") == 7_024


def test_settlement_splits_uncached_cached_and_written_tokens() -> None:
    priced = luna_actual(_usage(10_000, 500, cached=4_000, w30=3_000))
    assert priced is not None
    assert priced.detail["uncached_input_tokens"] == 3_000
    assert priced.detail["cached_input_tokens"] == 4_000
    assert priced.detail["cache_write_30m_tokens"] == 3_000
    assert priced.detail["cache_write_12h_tokens"] == 0
    expected = (
        tokens_cost(3_000, 100_000)
        + tokens_cost(4_000, 10_000)
        + tokens_cost(3_000, LUNA_CACHE_WRITE_30M)
        + tokens_cost(500, LUNA_OUTPUT)
    )
    assert priced.micros == expected
    assert priced.estimated is False


def test_twelve_hour_writes_are_priced_and_reported() -> None:
    priced = luna_actual(_usage(10_000, 0, w12=2_000))
    assert priced is not None
    assert priced.detail["cache_write_12h_tokens"] == 2_000
    assert priced.micros == tokens_cost(8_000, 100_000) + tokens_cost(2_000, LUNA_CACHE_WRITE_12H)


def test_writes_without_a_ttl_breakdown_are_priced_at_the_higher_rate() -> None:
    usage = _usage(10_000, 0, w30=2_000)
    del usage["input_tokens_details"]["cache_write_tokens_details"]
    priced = luna_actual(usage)
    assert priced is not None
    assert priced.estimated is True
    assert priced.micros == tokens_cost(8_000, 100_000) + tokens_cost(2_000, LUNA_CACHE_WRITE_12H)


@pytest.mark.parametrize(
    "details",
    [
        {"cached_tokens": 6_000, "cache_write_tokens": 6_000},
        {
            "cache_write_tokens": 100,
            "cache_write_tokens_details": {"ttl_30m_tokens": 60, "ttl_12h_tokens": 60},
        },
        {"cache_write_tokens": -1},
    ],
)
def test_inconsistent_cache_usage_is_unverified(details: dict) -> None:
    usage = {"input_tokens": 10_000, "output_tokens": 10, "input_tokens_details": details}
    assert luna_actual(usage) is None


def test_request_pins_the_thirty_minute_cache_lifetime(monkeypatch, tmp_path) -> None:
    sent: list[dict] = []

    def fake_post(url, headers, json, timeout):  # noqa: A002 - httpx keyword
        del url, headers, timeout
        sent.append(json)
        return _Response(200, {"output": [], "usage": _usage(500, 20)})

    monkeypatch.setattr(httpx, "post", fake_post)
    provider = OpenAILunaProvider(ledger=SpendLedger(tmp_path / "ledger.json"), api_key="test-key")
    provider.next_action(_snapshot())
    assert sent[0]["prompt_cache_options"] == {"ttl": "30m"}


def test_ticket_scope_refuses_before_dispatch(monkeypatch, tmp_path) -> None:
    calls: list[int] = []

    def fake_post(url, headers, json, timeout):  # noqa: A002
        del url, headers, json, timeout
        calls.append(1)
        return _Response(200, {"output": [], "usage": _usage(20_000, 20)})

    monkeypatch.setattr(httpx, "post", fake_post)
    monkeypatch.setattr(OpenAILunaProvider, "_reserve_amount", lambda self, tokens: 3_000)
    ledger = SpendLedger(tmp_path / "ledger.json", cap_micros=1_000_000, ticket_cap_micros=5_000)
    OpenAILunaProvider(ledger=ledger, api_key="test-key").next_action(_snapshot("ticket-a"))
    assert len(calls) == 1
    settled = ledger.summary()["settled_micros"]
    assert settled + 3_000 > 5_000
    with pytest.raises(ScopeLimit) as caught:
        OpenAILunaProvider(ledger=ledger, api_key="test-key").next_action(_snapshot("ticket-a"))
    assert caught.value.code == "budget_exhausted"
    assert len(calls) == 1
    OpenAILunaProvider(ledger=ledger, api_key="test-key").next_action(_snapshot("ticket-b"))
    assert len(calls) == 2


def test_investigation_attempt_limit_counts_retries(monkeypatch, tmp_path) -> None:
    calls: list[int] = []

    def fake_post(url, headers, json, timeout):  # noqa: A002
        del url, headers, json, timeout
        calls.append(1)
        return _Response(503, {"usage": _usage(100, 0)})

    monkeypatch.setattr(httpx, "post", fake_post)
    ledger = SpendLedger(
        tmp_path / "ledger.json", cap_micros=1_000_000, attempts_per_investigation=3
    )
    provider = OpenAILunaProvider(ledger=ledger, api_key="test-key")
    with pytest.raises(LiveModelBlocked):
        provider.next_action(_snapshot())
    assert len(calls) == 2
    provider._awaiting_tool = None
    with pytest.raises(ScopeLimit):
        provider.request_next()
    assert len(calls) == 3


def test_a_ticket_allows_at_most_three_model_calling_investigations(monkeypatch, tmp_path) -> None:
    def fake_post(url, headers, json, timeout):  # noqa: A002
        del url, headers, json, timeout
        return _Response(200, {"output": [], "usage": _usage(100, 5)})

    monkeypatch.setattr(httpx, "post", fake_post)
    ledger = SpendLedger(
        tmp_path / "ledger.json",
        cap_micros=1_000_000,
        ticket_cap_micros=100_000,
        investigations_per_ticket=3,
    )
    for _ in range(3):
        OpenAILunaProvider(ledger=ledger, api_key="test-key").next_action(_snapshot("ticket-c"))
    with pytest.raises(ScopeLimit):
        OpenAILunaProvider(ledger=ledger, api_key="test-key").next_action(_snapshot("ticket-c"))


def test_unknown_usage_counts_toward_the_ticket_scope(monkeypatch, tmp_path) -> None:
    def fake_post(url, headers, json, timeout):  # noqa: A002
        del url, headers, json, timeout
        return _Response(200, {"output": []})

    monkeypatch.setattr(httpx, "post", fake_post)
    monkeypatch.setattr(OpenAILunaProvider, "_reserve_amount", lambda self, tokens: 5_000)
    ledger = SpendLedger(tmp_path / "ledger.json", cap_micros=1_000_000, ticket_cap_micros=8_000)
    with pytest.raises(LiveModelBlocked):
        OpenAILunaProvider(ledger=ledger, api_key="test-key").next_action(_snapshot("ticket-d"))
    summary = ledger.summary()
    assert summary["unknown_micros"] > 0
    with pytest.raises(ScopeLimit):
        OpenAILunaProvider(ledger=ledger, api_key="test-key").next_action(_snapshot("ticket-d"))
