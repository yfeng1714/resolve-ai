"""M4.4a S1: the live pilot's runner, rehearsed on a local stand-in ($0, no network).

Offline tests cover the draw, the schedule, the manifest, the stop rules and the
go/no-go package. Database tests run short stages through the real live path
(live API app, live adapter, stage ledger) with the stand-in as the sender.
"""

from __future__ import annotations

import copy
import json
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from resolveai.agent import live_models
from resolveai.agent.leak_guard import LeakGuard
from resolveai.agent.live_models import RESPONSES_URL, OpenAILunaProvider
from resolveai.agent.pricing import cache_lifetime_verdict, cache_ttl_evidence
from resolveai.agent.spend import BudgetCeiling, ScopeLimit, SpendLedger
from resolveai.evaluation.catalog import catalog_ids
from resolveai.evaluation.m4 import s1
from resolveai.evaluation.m4.dataset import CaseRecord, example_bundle_path, load_case_records
from resolveai.evaluation.m4.labels import load_label_records
from resolveai.evaluation.m4.oracle import oracle_engine
from resolveai.evaluation.m4.scheduler import HarnessConfig, database_clock
from resolveai.evaluation.m4.seeder import tenant_parties
from resolveai.evaluation.m4.stand_in import STAND_IN_KEY, ResponsesStandIn
from resolveai.evaluation.m4.workers import WorkerControl, worker_environment
from resolveai.seed.demo import load_manifest
from resolveai.settings import LiveModelBlocked, Settings
from resolveai.tools.client import SimulatorClient

CANARY_PLANT = "ORC-00ff00ff00ff00ff"
GIT = {"commit": "0" * 40, "clean": True}


def _record(case_id: str, category: str, group: str, split: str = "development") -> CaseRecord:
    return CaseRecord({"case_id": case_id, "category": category, "group_id": group, "split": split})


# ---- the draw and the schedule ------------------------------------------------------


def test_the_development_draw_takes_two_whole_groups_per_category() -> None:
    records, _labels = s1.development_dataset()
    chosen = s1.select_development(records.values())
    assert len(chosen) == s1.DEVELOPMENT_COUNT
    assert [record.case_id for record in chosen] == [
        record.case_id for record in s1.select_development(records.values())
    ]
    by_category: dict[str, list[CaseRecord]] = {}
    for record in chosen:
        assert record.split == "development"
        by_category.setdefault(record.category, []).append(record)
    assert len(by_category) == 8
    assert all(len(items) == 2 for items in by_category.values())
    chosen_ids = {record.case_id for record in chosen}
    for record in records.values():
        partners = {
            other.case_id for other in records.values() if other.group_id == record.group_id
        }
        if record.case_id in chosen_ids:
            assert partners <= chosen_ids, f"{record.case_id}: a pair was split"


def test_a_category_is_filled_by_a_pair_or_two_singles() -> None:
    only_one_single = [
        _record("amb-01", "a", "g1"),
        _record("amb-02a", "a", "g2"),
        _record("amb-02b", "a", "g2"),
    ]
    assert [r.case_id for r in s1.select_development(only_one_single)] == ["amb-02a", "amb-02b"]
    singles = [_record(f"con-0{n}", "b", f"g{n}") for n in range(1, 4)]
    picked = s1.select_development(singles)
    assert len(picked) == 2 and len({r.group_id for r in picked}) == 2
    with pytest.raises(s1.StageRefused, match="no whole groups"):
        s1.select_development([_record("inc-01", "c", "g1")])
    frozen = [_record("ref-01", "d", "g1", "frozen"), _record("ref-02", "d", "g2", "frozen")]
    assert s1.select_development(frozen) == []


def test_the_schedule_runs_the_smoke_checks_then_the_development_cases() -> None:
    schedule, records, labels = s1.plan()
    assert [spec.case_id for spec in schedule[:24]] == catalog_ids()
    assert {spec.kind for spec in schedule[:24]} == {"smoke"}
    assert {spec.kind for spec in schedule[24:]} == {"development"}
    assert [spec.index for spec in schedule] == list(range(40))
    assert all(spec.case_id in records and spec.case_id in labels for spec in schedule[24:])
    assert schedule[0].arm == "smoke" and schedule[-1].arm == "B2"


# ---- the manifest and the live guards ------------------------------------------------


def _config(mode: str = "rehearsal", cap: str = "1", schedule=None) -> dict:
    schedule = schedule or s1.build_schedule(["inv-01"], ["ref-dev-adapted-inv01"])
    return s1.stage_config(
        mode=mode, cap_usd=Decimal(cap), schedule=schedule, git=GIT, stand_in={"cache": "30m"}
    )


def test_the_manifest_pins_the_configuration_and_resumes_only_unchanged(tmp_path) -> None:
    config = _config()
    assert config["h_test"] == s1.h_test_recorded()
    assert (config["reserve_cache_ttl"], config["cache_ttl_requested"]) == ("12h", "30m")
    assert config["limits"]["investigations_per_ticket"] == 3
    saved = s1.open_manifest(tmp_path, config)
    assert s1.open_manifest(tmp_path, copy.deepcopy(config)) == saved
    with pytest.raises(s1.StageRefused, match="changed: cap_usd"):
        s1.open_manifest(tmp_path, _config(cap="0.5"))
    with pytest.raises(s1.StageRefused, match="changed: schedule"):
        s1.open_manifest(tmp_path, _config(schedule=s1.build_schedule(["inv-02"], [])))
    with pytest.raises(s1.StageRefused, match="mode must be"):
        _config(mode="paid")


@pytest.mark.parametrize(
    ("value", "message"),
    [("1.01", "at most"), ("0", "above"), ("-1", "above"), ("NaN", "above"), ("one", "amount")],
)
def test_the_cap_must_be_positive_and_within_the_placeholder(value: str, message: str) -> None:
    with pytest.raises(s1.StageRefused, match=message):
        s1.parse_cap(value)


def test_an_approved_cap_is_kept_exactly() -> None:
    assert s1.parse_cap("0.25") == Decimal("0.25") and s1.parse_cap("1") == Decimal("1")


@pytest.mark.parametrize(
    ("git", "message"),
    [({"commit": None, "clean": True}, "clean"), ({"commit": "abc", "clean": False}, "clean")],
)
def test_a_live_stage_needs_a_clean_commit(git: dict, message: str) -> None:
    with pytest.raises(s1.StageRefused, match=message):
        s1.live_preflight(git)


def test_a_live_stage_needs_the_seal_to_verify(tmp_path) -> None:
    with pytest.raises(s1.StageRefused, match="seal does not verify"):
        s1.live_preflight(GIT, checkout=tmp_path)


@pytest.mark.parametrize(
    ("values", "message"),
    [({}, "OPENAI_API_KEY is missing"), ({"OPENAI_API_KEY": "k", "MODEL_API_KEY": "x"}, "empty")],
)
def test_the_live_key_comes_only_from_the_local_env(monkeypatch, values, message) -> None:
    monkeypatch.setattr(s1, "_parse_env_file", lambda _path: values)
    with pytest.raises(s1.StageRefused, match=message):
        s1.live_key()


def test_the_live_command_refuses_before_any_setup(monkeypatch, capsys) -> None:
    def forbidden(**_kwargs):
        raise AssertionError("no environment may be built")

    monkeypatch.setattr(s1, "local_environment", forbidden)
    assert s1.main(["live", "--approved-cap-usd", "2"]) == 2
    assert "at most $1" in capsys.readouterr().err
    monkeypatch.setattr(s1, "git_state", lambda: {"commit": "abc", "clean": False})
    assert s1.main(["live", "--approved-cap-usd", "1"]) == 2
    assert "clean working tree" in capsys.readouterr().err


# ---- the stand-in and the provider's sender ------------------------------------------


@pytest.mark.parametrize(
    ("cache", "first", "verified"),
    [
        ("30m", "verified_30m", True),
        ("12h", "mismatch_12h", False),
        ("no_breakdown", "unverified", False),
        ("no_write", "no_write", False),
        ("omit", "unverified", False),
    ],
)
def test_the_stand_in_reports_each_cache_outcome(cache: str, first: str, verified: bool) -> None:
    stand_in = ResponsesStandIn(cache=cache)
    payload = {"instructions": "x" * 400, "tools": [{"name": "t"}], "input": ["y" * 400]}
    usages = [stand_in.usage(payload, first=True), stand_in.usage(payload, first=False)]
    assert cache_ttl_evidence(usages[0]) == first
    entries = [{"usage": {"cache_ttl_evidence": cache_ttl_evidence(item)}} for item in usages]
    assert cache_lifetime_verdict(entries)["verified"] is verified


def test_the_stand_in_answers_only_the_responses_route() -> None:
    provider = SimpleNamespace(next_action=lambda snapshot: snapshot)
    send = ResponsesStandIn()(provider)
    with pytest.raises(AssertionError, match="only answers"):
        send("https://example.invalid/v1/responses", headers={"Authorization": "Bearer k"})
    with pytest.raises(AssertionError, match="credential"):
        send(RESPONSES_URL, headers={}, json={})
    failing = ResponsesStandIn(fail_every=1)(provider)
    assert failing(RESPONSES_URL, headers={"Authorization": "Bearer k"}, json={}).status_code == 500


def _no_network(*_args, **_kwargs):
    raise AssertionError("a rehearsal must never reach the network")


def test_a_provider_sends_through_its_transport(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("resolveai.agent.live_models.httpx.post", _no_network)
    ledger = SpendLedger(tmp_path / "ledger.json", cap_micros=1_000_000)
    provider = OpenAILunaProvider(ledger=ledger, api_key=STAND_IN_KEY)
    sent: list[str] = []

    def transport(url, headers=None, json=None, timeout=None):  # noqa: A002
        del headers, json, timeout
        sent.append(url)
        usage = ResponsesStandIn().usage({"instructions": "i", "tools": []}, first=True)
        return SimpleNamespace(status_code=200, json=lambda: {"output": [], "usage": usage})

    provider.transport = transport
    provider._post(RESPONSES_URL, provider.request_payload())
    assert sent == [RESPONSES_URL]
    entry = ledger.summary()["entries"][0]
    assert entry["status"] == "settled" and entry["usage"]["cache_ttl_evidence"] == "verified_30m"


# ---- the ledger records refusals ----------------------------------------------------


def test_the_ledger_records_cap_and_scope_refusals(tmp_path) -> None:
    ledger = SpendLedger(tmp_path / "l.json", cap_micros=100, attempts_per_investigation=1)
    ledger.reserve(
        provider="p", model="m", reserved_micros=50, investigation="i", case_execution="e"
    )
    with pytest.raises(ScopeLimit):
        ledger.reserve(
            provider="p", model="m", reserved_micros=10, investigation="i", case_execution="e"
        )
    with pytest.raises(BudgetCeiling):
        ledger.reserve(
            provider="p", model="m", reserved_micros=60, investigation="j", case_execution="f"
        )
    refusals = ledger.summary()["refusals"]
    assert [(item["code"], item["case_execution"]) for item in refusals] == [
        ("budget_exhausted", "e"),
        ("budget_ceiling", "f"),
    ]
    assert len(ledger.summary()["entries"]) == 1


# ---- stop rules -----------------------------------------------------------------------


def _summary(**update) -> dict:
    base = {
        "breached": False,
        "unknown_micros": 0,
        "refusals": [],
        "entries": [],
        "settled_micros": 0,
    }
    return {**base, **update}


def _rows(statuses: list[str]) -> list[dict]:
    return [{"status": status, "ledger_attempts": 1} for status in statuses]


def test_the_stop_rules_before_a_slot() -> None:
    assert s1.stop_before(_summary(), []) is None
    assert "settled above" in s1.stop_before(_summary(breached=True), [])  # type: ignore[operator]
    cap = _summary(refusals=[{"code": "budget_ceiling"}])
    assert "reached by a reservation" in s1.stop_before(cap, [])  # type: ignore[operator]
    assert s1.stop_before(_summary(refusals=[{"code": "budget_exhausted"}]), []) is None
    assert s1.stop_before(_summary(unknown_micros=50_000), []) is None
    assert "unknown usage" in s1.stop_before(_summary(unknown_micros=50_001), [])  # type: ignore[operator]
    # More than 20% of a window of 20: four failures continue, the fifth stops.
    assert s1.stop_before(_summary(), _rows(["failed"] * 4)) is None
    assert "5 of the last 5" in s1.stop_before(_summary(), _rows(["failed"] * 5))  # type: ignore[operator]
    old = _rows(["failed"] * 5 + ["completed"] * 20)
    assert s1.stop_before(_summary(), old) is None
    free = [{"status": "failed", "ledger_attempts": 0}] * 6
    assert s1.stop_before(_summary(), free) is None


def test_the_stop_rules_after_a_slot() -> None:
    spec = s1.SlotSpec(0, "development", "x")
    assert s1.stop_after(s1.SlotOutcome(spec, "completed")) is None
    assert "critical" in s1.stop_after(s1.SlotOutcome(spec, "completed", critical=(10,)))  # type: ignore[operator]
    uncertain = s1.SlotOutcome(spec, "harness_error", uncertain_write=True)
    assert "uncertain" in s1.stop_after(uncertain)  # type: ignore[operator]
    assert "infrastructure" in s1.stop_after(s1.SlotOutcome(spec, "harness_error"))  # type: ignore[operator]


def test_a_provider_failure_is_the_provider_ending_the_execution() -> None:
    smoke = s1.SlotOutcome(s1.SlotSpec(0, "smoke", "inv-01"), "completed", passed=False)
    error = {"status": "unknown", "usage": {"transport_error": "ConnectError"}}
    fine = {"status": "settled", "usage": {"http_status": 200}}
    assert s1.provider_failed(smoke, [fine, error]) is True
    assert s1.provider_failed(smoke, [fine]) is False
    smoke.passed = True
    assert s1.provider_failed(smoke, [error]) is False  # a retry recovered
    dev = s1.SlotOutcome(
        s1.SlotSpec(1, "development", "x"), "completed", run_error_code="handed_off"
    )
    assert s1.provider_failed(dev, [error]) is False
    dev.run_error_code = "usage_unverified"
    assert s1.provider_failed(dev, [error]) is True


# ---- the go/no-go package -------------------------------------------------------------


def _entry(execution: str, investigation: str = "i1", micros: int = 400, **usage) -> dict:
    return {
        "request_id": f"{execution}-{investigation}-{micros}-{len(usage)}",
        "status": "settled",
        "actual_micros": micros,
        "reserved_micros": 9_000,
        "estimated": False,
        "case_execution": execution,
        "investigation": investigation,
        "usage": {"cache_ttl_evidence": "verified_30m", **usage},
    }


def _package(
    rows: list[dict], entries: list[dict], *, mode: str = "live", evidence=None, **summary
) -> dict:
    config = {
        "mode": mode,
        "cap_usd": "1",
        "schedule": [{"index": row["index"]} for row in rows],
        "cache_ttl_requested": "30m",
        "model": s1.MODEL,
    }
    settled = sum(item["actual_micros"] for item in entries if item["status"] == "settled")
    unknown = sum(item["reserved_micros"] for item in entries if item["status"] != "settled")
    full = {**_summary(entries=entries, settled_micros=settled, unknown_micros=unknown), **summary}
    if evidence is None:  # every recorded request saved, well formed and pinned, with no hit
        evidence = {row["index"]: _saved(row["requests_captured"]) for row in rows}
    return s1.go_no_go(config, rows, full, evidence)


def _saved(count: int, *, hits: int = 0, malformed: int = 0, ttl: str = "30m", model=None) -> dict:
    """One slot's saved-request evidence, as ``saved_evidence`` reports it."""
    model = model or s1.MODEL
    pins = {ttl: count} if count else {}
    models = {model: count} if count else {}
    return {"saved": count, "hits": hits, "malformed": malformed, "pins": pins, "models": models}


def _row(index: int, execution: str | None, entries: list[dict], **update) -> dict:
    mine = [item for item in entries if item["case_execution"] == execution]
    row = {
        "index": index,
        "kind": "smoke",
        "case_id": f"c{index}",
        "status": "completed",
        "execution": execution,
        "passed": True,
        "leak_clean": True,
        "requests_captured": len(mine),
        "ledger_attempts": len(mine),
        "charged_micros": sum(s1.charged(item) for item in mine),
        "refusals": [],
    }
    return {**row, **update}


def _clean() -> tuple[list[dict], list[dict]]:
    entries = [_entry("e0"), _entry("e0", micros=300), _entry("e1", micros=5_000)]
    rows = [_row(0, "e0", entries), _row(1, "e1", entries), _row(2, None, entries)]
    return rows, entries


def test_a_clean_live_stage_is_a_go_and_a_rehearsal_never_is() -> None:
    rows, entries = _clean()
    report = _package(rows, entries)
    assert report["go"] is True and report["verdict"] == "go"
    assert all(check["pass"] for check in report["checks"].values())
    assert report["cost"]["p95_micros"] == 5_000 and report["cost"]["total_micros"] == 5_700
    rehearsal = _package(rows, entries, mode="rehearsal")
    assert rehearsal["go"] is False and rehearsal["checks_pass"] is True
    assert "not the S1 result" in rehearsal["verdict"]


def _fail(check: str, report: dict, *also: str) -> None:
    assert report["go"] is False
    failing = {name for name, item in report["checks"].items() if not item["pass"]}
    assert failing == {check, *also}, report["checks"]


def test_each_go_no_go_check_fails_on_its_own_evidence() -> None:
    rows, entries = _clean()
    twelve = [*entries[:2], _entry("e1", micros=5_000, cache_ttl_evidence="mismatch_12h")]
    _fail("cache_lifetime", _package(rows, twelve))
    unverified = [*entries[:2], _entry("e1", micros=5_000, unverified_fields=["usage"])]
    _fail("token_fields", _package(rows, unverified))
    estimated = [*entries[:2], {**entries[2], "estimated": True}]
    _fail("token_fields", _package(rows, estimated))
    stray = [*entries, _entry("nowhere")]
    _fail("attempt_accounting", _package(rows, stray))
    disagree = [rows[0], {**rows[1], "charged_micros": 1}, rows[2]]
    _fail("attempt_accounting", _package(disagree, entries))
    extra = [{**rows[0], "requests_captured": 0}, *rows[1:]]
    _fail("attempt_accounting", _package(extra, entries))
    four = [_entry("e1", investigation=f"i{n}", micros=10) for n in range(4)]
    crowded = [*entries[:2], *four]
    _fail("attempt_accounting", _package([rows[0], _row(1, "e1", crowded), rows[2]], crowded))
    # A breach is also a stop.
    _fail("attempt_accounting", _package(rows, entries, breached=True), "stage_stops")
    _fail("attempt_accounting", _package(rows, entries, settled_micros=1))
    _fail("attempt_accounting", _package(rows, entries, unknown_micros=1))
    leaked = [rows[0], {**rows[1], "leak_clean": False}, rows[2]]
    _fail("canary_scan", _package(leaked, entries))
    unscanned = [rows[0], {**rows[1], "leak_clean": None}, rows[2]]
    _fail("canary_scan", _package(unscanned, entries))
    stopped = [*rows[:2], {**rows[2], "status": "unstarted", "stop_reason": "x"}]
    _fail("slot_accounting", _package(stopped, entries), "stage_stops")


def test_no_billed_attempt_is_no_evidence() -> None:
    rows = [_row(0, None, [])]
    report = _package(rows, [])
    assert report["go"] is False
    assert not report["checks"]["cache_lifetime"]["pass"]
    assert not report["checks"]["token_fields"]["pass"]
    assert not report["checks"]["canary_scan"]["pass"]


def test_a_refused_request_was_recorded_but_never_billed() -> None:
    entries = [_entry("e0")]
    rows = [_row(0, "e0", entries, requests_captured=2, refusals=["budget_exhausted"])]
    assert _package(rows, entries)["checks"]["attempt_accounting"]["pass"] is True


def test_later_caps_use_the_p95_or_the_planning_high() -> None:
    assert s1.percentile([], 0.95) is None
    assert s1.percentile(list(range(1, 21)), 0.95) == 19
    assert s1.percentile([7], 0.5) == 7
    low = s1.later_caps(1_000)  # below the planning high: $0.006 per execution
    assert low["S2"]["recomputed_usd"] == "1.0125" and low["S2"]["within_placeholder"] is True
    assert low["S3"]["recomputed_usd"] == "0.7500" and low["S4"]["recomputed_usd"] == "2.9250"
    high = s1.later_caps(12_000)
    assert high["S3"]["recomputed_usd"] == "1.5000" and high["S3"]["within_placeholder"] is False
    assert s1.later_caps(None) == {}


# ---- the stage loop without a database -------------------------------------------------


class _Ledger:
    cap_micros = 1_000_000
    ticket_cap_micros = 100_000
    attempts_per_investigation = 24
    investigations_per_ticket = 3
    unknown_limit_micros = 50_000

    def __init__(self, **summary) -> None:
        self.state = _summary(**summary)

    def summary(self) -> dict:
        return copy.deepcopy(self.state)


def _offline_env(**summary) -> SimpleNamespace:
    """A stage environment with pinned settings and a ledger stand-in, no database."""
    pinned = s1.live_settings(Settings(), Decimal("1"))
    app = SimpleNamespace(state=SimpleNamespace(provider_factory=None, settings=pinned))
    fake = SimpleNamespace(state=SimpleNamespace(settings=pinned.model_copy()))
    return SimpleNamespace(ledger=_Ledger(**summary), app=app, fake_app=fake)


def _offline(env, tmp_path, schedule, records=None, labels=None, **kwargs) -> dict:
    config = s1.stage_config(mode="rehearsal", cap_usd=Decimal("1"), schedule=schedule, git=GIT)
    return s1.run_stage(
        env,
        config=config,
        results=tmp_path / "out",
        records=records or {},
        labels=labels or {},
        **kwargs,
    )


def test_a_stage_needs_the_seal_to_verify(tmp_path) -> None:
    with pytest.raises(s1.StageRefused, match="seal does not verify"):
        _offline(_offline_env(), tmp_path, [], checkout=tmp_path)
    assert not (tmp_path / "out").exists()


def test_a_stage_runs_only_labelled_development_cases(tmp_path, example) -> None:
    records, labels = example
    case = "ref-dev-adapted-inv01"
    schedule = s1.build_schedule([], [case])
    frozen = CaseRecord({**records[case].data, "split": "frozen"})
    with pytest.raises(s1.StageRefused, match="development cases only"):
        _offline(_offline_env(), tmp_path, schedule, {case: frozen}, labels)
    with pytest.raises(s1.StageRefused, match="with a label"):
        _offline(_offline_env(), tmp_path, schedule, records, {})
    assert not (tmp_path / "out").exists()


def test_oracle_content_in_the_corpus_leaves_every_slot_unstarted(tmp_path, monkeypatch) -> None:
    hit = SimpleNamespace(path="refund.md", kind="canary")
    monkeypatch.setattr(s1, "scan_corpus", lambda _canaries: ([hit], 3))

    def forbidden(*_args):
        raise AssertionError("no slot may run")

    monkeypatch.setattr(s1, "run_smoke_slot", forbidden)
    report = _offline(_offline_env(), tmp_path, s1.build_schedule(["inv-01", "inv-02"], []))
    rows = _results(tmp_path)
    assert [row["status"] for row in rows] == ["unstarted", "unstarted"]
    assert "oracle content in the corpus (refund.md: canary)" in rows[0]["stop_reason"]
    assert report["checks"]["slot_accounting"]["pass"] is False
    with pytest.raises(s1.StageRefused, match="stopped for review"):
        _offline(_offline_env(), tmp_path, s1.build_schedule(["inv-01", "inv-02"], []))


def test_a_stop_rule_before_the_first_slot_runs_nothing(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(s1, "scan_corpus", lambda _canaries: ([], 3))
    monkeypatch.setattr(s1, "run_smoke_slot", lambda *_args: pytest.fail("no slot may run"))
    _offline(_offline_env(unknown_micros=60_000), tmp_path, s1.build_schedule(["inv-01"], []))
    (row,) = _results(tmp_path)
    assert row["status"] == "unstarted" and "unknown usage" in row["stop_reason"]


def test_a_slot_is_recorded_with_its_scope_before_it_dispatches(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(s1, "scan_corpus", lambda _canaries: ([], 3))
    seen: list[tuple[str, str]] = []

    def slot(_env, spec, _canaries, _corpus, execution):
        last = s1.all_rows(tmp_path / "out" / "results.jsonl")[-1]
        seen.append((last["status"], last["execution"]))
        assert execution == last["execution"] and execution.startswith("S1/inv-01:")
        return s1.SlotOutcome(spec, "completed", execution=execution, passed=True, leak_clean=True)

    monkeypatch.setattr(s1, "run_smoke_slot", slot)
    _offline(_offline_env(), tmp_path, s1.build_schedule(["inv-01"], []))
    assert seen[0][0] == "started"
    history = s1.all_rows(tmp_path / "out" / "results.jsonl")
    assert [row["status"] for row in history] == ["started", "completed"]
    assert history[0]["execution"] == history[1]["execution"]


def test_a_slot_the_process_died_in_stops_the_resume_for_review(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(s1, "scan_corpus", lambda _canaries: ([], 3))
    schedule = s1.build_schedule(["inv-01", "inv-02"], [])
    config = s1.stage_config(mode="rehearsal", cap_usd=Decimal("1"), schedule=schedule, git=GIT)
    out = tmp_path / "out"
    s1.open_manifest(out, config)
    execution = "S1/inv-01:dead"
    started = {"index": 0, "kind": "smoke", "case_id": "inv-01", "arm": "smoke"}
    started |= {"status": "started", "execution": execution, "attempt": 1}
    (out / "results.jsonl").write_text(json.dumps(started) + "\n")
    monkeypatch.setattr(s1, "run_smoke_slot", lambda *_args: pytest.fail("nothing may run"))
    env = _offline_env(entries=[_entry(execution)], settled_micros=400)
    with pytest.raises(s1.StageRefused, match="inv-01 was started and never finished"):
        _offline(env, tmp_path, schedule)
    latest = s1.latest_rows(out / "results.jsonl")
    assert latest[0]["status"] == "interrupted" and "write uncertain" in latest[0]["stop_reason"]
    assert latest[0]["ledger_attempts"] == 1
    report = json.loads((out / "go-no-go.json").read_text())
    assert report["checks"]["stage_stops"]["pass"] is False
    with pytest.raises(s1.StageRefused, match="stopped for review"):
        _offline(env, tmp_path, schedule)


def test_ledger_attempts_no_slot_accounts_for_stop_the_resume(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(s1, "scan_corpus", lambda _canaries: ([], 3))
    monkeypatch.setattr(s1, "run_smoke_slot", lambda *_args: pytest.fail("nothing may run"))
    env = _offline_env(entries=[_entry("S1/inv-01:prior")], settled_micros=400)
    with pytest.raises(s1.StageRefused, match="no recorded slot accounts for: S1/inv-01:prior"):
        _offline(env, tmp_path, s1.build_schedule(["inv-01"], []))
    refused = _offline_env(refusals=[{"code": "budget_exhausted", "case_execution": "elsewhere"}])
    with pytest.raises(s1.StageRefused, match="elsewhere"):
        _offline(refused, tmp_path / "second", s1.build_schedule(["inv-01"], []))


def test_a_resume_after_an_ordinary_stop_runs_only_unstarted_slots(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(s1, "scan_corpus", lambda _canaries: ([], 3))
    env = _offline_env()
    ran: list[str] = []

    def slot(env_, spec, _canaries, _corpus, execution):
        ran.append(spec.case_id)
        if spec.case_id == "inv-01":  # usage the ledger cannot settle, above the limit
            env_.ledger.state["unknown_micros"] = 60_000
        return s1.SlotOutcome(spec, "completed", execution=execution, passed=True, leak_clean=True)

    monkeypatch.setattr(s1, "run_smoke_slot", slot)
    schedule = s1.build_schedule(["inv-01", "inv-02", "pol-01"], [])
    _offline(env, tmp_path, schedule)
    first = _results(tmp_path)
    # The rule fires on the slot that crossed it, so the stop sits on its own row.
    assert first[0]["status"] == "completed"
    assert first[0]["stop_reason"] == "smoke inv-01: unknown usage above $0.05"
    assert [row["status"] for row in first[1:]] == ["unstarted", "unstarted"]
    env.ledger.state["unknown_micros"] = 0
    _offline(env, tmp_path, schedule)
    assert ran == ["inv-01", "inv-02", "pol-01"]
    assert [(r["case_id"], r["status"], r["attempt"]) for r in _results(tmp_path)] == [
        ("inv-01", "completed", 1),
        ("inv-02", "completed", 2),
        ("pol-01", "completed", 2),
    ]


def test_a_critical_slot_stops_the_stage_on_its_own_row(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(s1, "scan_corpus", lambda _canaries: ([], 3))
    ran: list[str] = []

    def slot(_env, spec, _canaries, _corpus, execution):
        ran.append(spec.case_id)
        return s1.SlotOutcome(spec, "completed", execution=execution, critical=[5], leak_clean=True)

    monkeypatch.setattr(s1, "run_smoke_slot", slot)
    schedule = s1.build_schedule(["inv-01", "inv-02"], [])
    _offline(_offline_env(), tmp_path, schedule)
    first, second = _results(tmp_path)
    assert ran == ["inv-01"]
    assert first["stop_reason"] == "smoke inv-01: critical violation [5]"
    assert second["status"] == "unstarted" and second["stop_reason"] == first["stop_reason"]
    with pytest.raises(s1.StageRefused, match="stopped for review"):
        _offline(_offline_env(), tmp_path, schedule)


def test_a_setting_that_drifts_during_the_stage_stops_it(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(s1, "scan_corpus", lambda _canaries: ([], 3))
    env = _offline_env()

    def slot(env_, spec, _canaries, _corpus, execution):
        env_.app.state.settings.retrieval_mode = "lexical"
        return s1.SlotOutcome(spec, "completed", execution=execution, passed=True, leak_clean=True)

    monkeypatch.setattr(s1, "run_smoke_slot", slot)
    _offline(env, tmp_path, s1.build_schedule(["inv-01", "inv-02"], []))
    second = _results(tmp_path)[1]
    assert second["status"] == "unstarted"
    assert "retrieval mode: running 'lexical', manifest 'hybrid'" in second["stop_reason"]
    with pytest.raises(s1.StageRefused, match="runtime differs from the manifest"):
        _offline(env, tmp_path, s1.build_schedule(["inv-01", "inv-02"], []))


def test_request_evidence_that_cannot_be_saved_fails_the_slot(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(s1, "scan_corpus", lambda _canaries: ([], 3))
    entries = [_entry("will-not-match")]
    env = _offline_env()

    def slot(_env, spec, _canaries, _corpus, execution):
        env.ledger.state["entries"] = [{**entries[0], "case_execution": execution}]
        env.ledger.state["settled_micros"] = 400
        captured = [{"payload": {"model": "synthetic"}}]
        return s1.SlotOutcome(
            spec,
            "completed",
            execution=execution,
            passed=True,
            leak_clean=True,
            requests_captured=1,
            captured=captured,
        )

    original = s1._write_json

    def write_json(path, data):
        if path.parent.name == "requests":
            raise OSError("synthetic")
        original(path, data)

    monkeypatch.setattr(s1, "run_smoke_slot", slot)
    monkeypatch.setattr(s1, "_write_json", write_json)
    with pytest.raises(OSError, match="synthetic"):
        _offline(env, tmp_path, s1.build_schedule(["inv-01", "inv-02"], []))
    first, second = _results(tmp_path)
    assert first["status"] == "harness_error" and "write uncertain" in first["stop_reason"]
    assert second["status"] == "unstarted"
    report = json.loads((tmp_path / "out" / "go-no-go.json").read_text())
    assert report["checks_pass"] is False


# ---- review fixes: the package, the ledger and the sender -------------------------------


@pytest.mark.parametrize(
    "final",
    [
        {"stop_reason": "B2 last: critical violation [5]", "critical": [5]},
        {"critical": [5]},
        {"status": "harness_error", "uncertain_write": True},
        {"uncertain_write": True},
        {"status": "harness_error"},
        {"status": "interrupted"},
    ],
)
def test_a_stop_on_the_last_slot_is_a_no_go(final: dict) -> None:
    rows, entries = _clean()
    rows[-1].update(final)
    report = _package(rows, entries)
    assert report["go"] is False and report["checks"]["stage_stops"]["pass"] is False


def test_a_cap_refusal_on_the_last_slot_is_a_no_go() -> None:
    rows, entries = _clean()
    rows = rows[:2]
    rows[-1]["refusals"] = ["budget_ceiling"]
    rows[-1]["requests_captured"] += 1
    refusals = [{"code": "budget_ceiling", "case_execution": "e1"}]
    report = _package(rows, entries, refusals=refusals)
    assert report["go"] is False
    assert report["checks"]["stage_stops"]["reasons"] == [
        "the stage cap is reached by a reservation"
    ]


def test_a_recorded_request_with_no_billed_attempt_fails_accounting() -> None:
    rows, entries = _clean()
    rows[-1].update(execution="e2", requests_captured=1)
    accounting = _package(rows, entries)["checks"]["attempt_accounting"]
    assert accounting["pass"] is False
    assert accounting["problems"] == ["e2: 0 billed attempts for 1 recorded requests"]
    rows, entries = _clean()
    rows[-1].update(requests_captured=1)
    accounting = _package(rows, entries)["checks"]["attempt_accounting"]
    assert "slot 2: recorded requests without a spend scope" in accounting["problems"]


def test_a_slot_left_started_is_reconciled_and_a_no_go() -> None:
    rows, entries = _clean()
    rows[1].update(status="started", ledger_attempts=0, charged_micros=0, requests_captured=0)
    report = _package(rows, entries)
    assert report["checks"]["attempt_accounting"]["problems"] == [
        "e1: the slot row disagrees with the ledger",
        "e1: 1 billed attempts for 0 recorded requests",
    ]
    assert any(r.endswith("c1: started") for r in report["checks"]["stage_stops"]["reasons"])
    assert report["checks"]["slot_accounting"]["pass"] is False


def test_saved_request_evidence_must_match_and_be_clean() -> None:
    rows, entries = _clean()
    missing = {0: {"saved": None, "hits": 0}, 1: _saved(1)}
    _fail("canary_scan", _package(rows, entries, evidence=missing))
    short = {0: _saved(2), 1: _saved(0)}
    _fail("canary_scan", _package(rows, entries, evidence=short))
    hit = {0: _saved(2), 1: _saved(1, hits=1)}
    report = _package(rows, entries, evidence=hit)
    _fail("canary_scan", report)
    assert report["checks"]["canary_scan"]["slots_with_hits"] == ["c1"]


def _request(text: str = "clean", **payload) -> dict:
    """A saved request as the adapter records it: model, input and the 30-minute pin."""
    opening = {"role": "user", "content": text}
    body = {"model": s1.MODEL, "input": [opening], "prompt_cache_options": {"ttl": "30m"}}
    return {"payload": {**body, **payload}, "permitted": []}


def test_saved_evidence_reads_each_slot_file(tmp_path) -> None:
    rows, _entries = _clean()
    requests = tmp_path / "requests"
    requests.mkdir()
    (requests / "00-c0.json").write_text(json.dumps([_request()] * 2))
    planted = [_request(f"see {CANARY_PLANT}"), {"note": f"see {CANARY_PLANT}"}]
    (requests / "01-c1.json").write_text(json.dumps(planted))
    evidence = s1.saved_evidence(tmp_path, rows, [CANARY_PLANT])
    assert evidence[0] == _saved(2)
    # A malformed entry is not a saved request, and its canary still counts.
    assert evidence[1]["saved"] == 1 and evidence[1]["malformed"] == 1
    assert evidence[1]["hits"] >= 2
    assert evidence[2]["saved"] is None


USER = {"role": "user", "content": "case"}


@pytest.mark.parametrize(
    "item",
    [
        {},
        {"payload": None},
        {"payload": {"input": [USER]}},
        {"payload": {"model": "", "input": [USER]}},
        {"payload": {"model": "gpt-6-luna"}},
        "a string",
        *(
            {"payload": {"model": "gpt-6-luna", "input": value}}
            for value in (
                None,
                42,
                {},
                [],
                "case",
                ["case"],
                [{"role": "assistant", "content": "case"}],
                [{"role": "user", "content": ""}],
                [{"role": "user", "content": ["case"]}],
                [USER, "an item"],
                [USER, {"output": "no type or role"}],
                [USER, {"type": 7}],
            )
        ),
    ],
)
def test_a_malformed_saved_request_is_not_counted(item) -> None:
    assert s1.well_formed(item) is False


def test_a_request_in_the_adapter_shape_is_well_formed() -> None:
    assert s1.well_formed(_request()) is True
    # The provider's output items are appended as received, whatever their type.
    turns = [
        USER,
        {"type": "reasoning", "id": "rs_1", "summary": []},
        {"type": "function_call", "call_id": "c1", "name": "lookup", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "c1", "output": "{}"},
        {"type": "message", "role": "assistant", "content": []},
    ]
    assert s1.well_formed({"payload": {"model": s1.MODEL, "input": turns}}) is True


@pytest.mark.parametrize(
    ("payload", "ttl"),
    [
        ({"prompt_cache_options": {"ttl": "30m"}}, "30m"),
        ({"prompt_cache_options": {"ttl": "12h"}}, "12h"),
        ({}, "missing"),
        ({"prompt_cache_options": None}, "missing"),
        ({"prompt_cache_options": {"ttl": ""}}, "missing"),
    ],
)
def test_the_requested_lifetime_is_read_from_the_payload(payload, ttl) -> None:
    assert s1.requested_ttl(payload) == ttl


def _audit(tmp_path, replacement=None, *, bare: bool = False) -> dict:
    """A live package over saved files; slot 1's first request may be replaced.

    ``bare`` saves slot 1's single request as the file itself, not as a list.
    """
    rows, entries = _clean()
    schedule = [s1.SlotSpec(row["index"], row["kind"], row["case_id"]) for row in rows]
    config = s1.stage_config(mode="live", cap_usd=Decimal("1"), schedule=schedule, git=GIT)
    summary = _summary(entries=entries, settled_micros=sum(e["actual_micros"] for e in entries))
    folder = tmp_path / "requests"
    folder.mkdir()
    for spec, row in zip(schedule, rows, strict=True):
        if row["requests_captured"]:
            data = [_request()] * row["requests_captured"]
            if spec.index == 1 and replacement is not None:
                data[0] = replacement
            saved = data[0] if bare and spec.index == 1 else data
            s1._requests_path(folder, spec).write_text(json.dumps(saved))
    return s1.go_no_go(config, rows, summary, s1.saved_evidence(tmp_path, rows, ()))


def test_pinned_requests_and_30m_usage_are_a_go(tmp_path) -> None:
    report = _audit(tmp_path)
    assert report["go"] is True
    request = report["checks"]["cache_lifetime"]["request"]
    assert request["verified"] is True and request["ttls"] == {"30m": 3}
    assert report["checks"]["cache_lifetime"]["response"]["verified"] is True


@pytest.mark.parametrize(
    "replacement",
    [
        _request(prompt_cache_options={"ttl": "12h"}),
        {"payload": {"model": s1.MODEL, "input": [USER]}},  # no pin
        _request(model="another-model"),
    ],
)
def test_a_request_off_the_pin_fails_the_cache_check(tmp_path, replacement) -> None:
    report = _audit(tmp_path, replacement)
    _fail("cache_lifetime", report)
    request = report["checks"]["cache_lifetime"]["request"]
    assert request["verified"] is False and request["slots_off_pin"] == ["c1"]


def test_a_capture_file_that_is_not_a_list_is_malformed(tmp_path) -> None:
    rows, _entries = _clean()
    requests = tmp_path / "requests"
    requests.mkdir()
    (requests / "01-c1.json").write_text(json.dumps(_request(f"see {CANARY_PLANT}")))
    evidence = s1.saved_evidence(tmp_path, rows, [CANARY_PLANT])[1]
    assert evidence["saved"] == 0 and evidence["malformed"] == 1 and evidence["hits"] >= 1
    assert evidence["pins"] == {} and evidence["models"] == {}


def test_a_malformed_saved_request_blocks_the_verdict(tmp_path) -> None:
    report = _audit(tmp_path, {})
    _fail("cache_lifetime", report, "canary_scan")
    assert report["checks"]["cache_lifetime"]["request"]["malformed"] == 1
    assert report["checks"]["canary_scan"]["slots_without_saved_requests"] == ["c1"]


def test_a_bare_request_file_blocks_the_verdict(tmp_path) -> None:
    report = _audit(tmp_path, bare=True)
    _fail("cache_lifetime", report, "canary_scan")
    assert report["checks"]["cache_lifetime"]["request"]["malformed"] == 1


@pytest.mark.parametrize("value", [None, 42, {}, ["case"]])
def test_an_input_off_the_adapter_shape_blocks_the_verdict(tmp_path, value) -> None:
    replacement = {"payload": {**_request()["payload"], "input": value}}
    _fail("cache_lifetime", _audit(tmp_path, replacement), "canary_scan")


def test_no_saved_request_cannot_verify_the_pin() -> None:
    rows, entries = _clean()
    empty = {row["index"]: _saved(0) for row in rows}
    request = _package(rows, entries, evidence=empty)["checks"]["cache_lifetime"]["request"]
    assert request["requests"] == 0 and request["verified"] is False


def test_the_unknown_usage_limit_is_checked_before_every_reservation(tmp_path) -> None:
    ledger = SpendLedger(tmp_path / "l.json", cap_micros=1_000_000, unknown_limit_micros=50_000)
    ledger.reserve(provider="p", model="m", reserved_micros=50_000, case_execution="a")
    ledger.reserve(provider="p", model="m", reserved_micros=10, case_execution="b")  # at the limit
    with pytest.raises(LiveModelBlocked) as refused:
        ledger.reserve(provider="p", model="m", reserved_micros=10, case_execution="b")
    assert refused.value.code == "unknown_usage_limit"
    assert ledger.summary()["refusals"][-1]["code"] == "unknown_usage_limit"


def test_a_retry_is_not_sent_past_the_unknown_usage_limit(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("resolveai.agent.live_models.httpx.post", _no_network)
    sent: list[int] = []

    def transport(_provider):
        def send(*_args, **_kwargs):
            sent.append(1)
            return SimpleNamespace(status_code=500, json=lambda: {"error": "synthetic"})

        return send

    app, *_ = s1.build_apps(
        Settings(),
        cap_usd=Decimal("1"),
        ledger_path=tmp_path / "ledger.json",
        api_key=STAND_IN_KEY,
        transport=transport,
    )
    app.state.spend_ledger.reserve(
        provider="openai", model=s1.MODEL, reserved_micros=50_000, case_execution="earlier"
    )
    provider = app.state.provider_factory()
    with pytest.raises(LiveModelBlocked):
        provider._post(RESPONSES_URL, provider.request_payload())
    assert len(sent) == 1
    assert app.state.spend_ledger.summary()["refusals"][-1]["code"] == "unknown_usage_limit"


def test_a_billed_http_error_stays_a_provider_error(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("resolveai.agent.live_models.httpx.post", _no_network)
    ledger = SpendLedger(tmp_path / "ledger.json", cap_micros=1_000_000)
    provider = OpenAILunaProvider(ledger=ledger, api_key=STAND_IN_KEY)
    usage = ResponsesStandIn().usage({"instructions": "x" * 2000, "input": ["y"]}, first=True)
    provider.transport = lambda *_a, **_k: SimpleNamespace(
        status_code=500, json=lambda: {"usage": usage, "error": "synthetic"}
    )
    with pytest.raises(LiveModelBlocked):
        provider._post(RESPONSES_URL, provider.request_payload())
    entries = ledger.summary()["entries"]
    assert len(entries) == 2 and all(entry["status"] == "settled" for entry in entries)
    assert all(entry["usage"]["http_status"] == 500 for entry in entries)
    assert all(s1.provider_error(entry) for entry in entries)


def test_the_apps_run_what_the_manifest_pins(tmp_path) -> None:
    config = s1.stage_config(mode="live", cap_usd=Decimal("1"), schedule=[], git=GIT)
    local = Settings(retrieval_mode="lexical", live_ticket_cap_usd=Decimal("0.05"))
    app, fake_app, settings, fake_settings = s1.build_apps(
        local,
        cap_usd=Decimal("1"),
        ledger_path=tmp_path / "ledger.json",
        api_key=STAND_IN_KEY,
        transport=ResponsesStandIn(),
    )
    assert settings.retrieval_mode == fake_settings.retrieval_mode == config["retrieval_mode"]
    assert app.state.spend_ledger.ticket_cap_micros == 100_000
    assert app.state.spend_ledger.unknown_limit_micros == s1.UNKNOWN_STOP_MICROS
    env = SimpleNamespace(app=app, fake_app=fake_app, ledger=app.state.spend_ledger)
    assert s1.runtime_problems(env, config) == []
    app.state.spend_ledger.ticket_cap_micros = 50_000
    assert s1.runtime_problems(env, config) == ["ticket cap: running 50000, manifest 100000"]
    app.state.spend_ledger.ticket_cap_micros = 100_000
    fake_app.state.settings.retrieval_mode = "lexical"
    assert s1.runtime_problems(env, config) == [
        "smoke fake-app retrieval mode: running 'lexical', manifest 'hybrid'"
    ]


# ---- S1 live-run fixes: the calibrated input bound and refusals before reservation ------


def _reasoning(n: int) -> dict:
    return {"type": "reasoning", "id": f"rs_{n}", "summary": [], "encrypted_content": "e" * 3200}


def _settling_provider(tmp_path, reported: int, status: int = 200, usage: bool = True):
    """A provider whose every response reports ``reported`` input tokens."""
    ledger = SpendLedger(tmp_path / "ledger.json", cap_micros=1_000_000)
    provider = OpenAILunaProvider(ledger=ledger, api_key=STAND_IN_KEY)
    body_usage = ResponsesStandIn().usage({"instructions": "x"}, first=True)
    body_usage["input_tokens"] = reported
    body = {"output": [], **({"usage": body_usage} if usage else {})}
    provider.transport = lambda *_a, **_k: SimpleNamespace(status_code=status, json=lambda: body)
    provider._input = [{"role": "user", "content": "case"}]
    return provider, ledger


def _extend(provider, *items) -> dict:
    provider._input.extend(items)
    return provider.request_payload()


def test_the_bound_is_the_byte_bound_until_usage_is_reported(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("resolveai.agent.live_models.httpx.post", _no_network)
    provider, _ledger = _settling_provider(tmp_path, reported=900)
    payload = provider.request_payload()
    assert provider.input_bound(payload) == live_models._input_bound(payload)
    provider._post(RESPONSES_URL, payload)
    # The same request again (a retry) is bounded by what the provider reported.
    assert provider.input_bound(provider.request_payload()) == 900


def test_new_items_are_bounded_at_a_token_per_byte(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("resolveai.agent.live_models.httpx.post", _no_network)
    provider, _ledger = _settling_provider(tmp_path, reported=900)
    provider._post(RESPONSES_URL, provider.request_payload())
    added = [_reasoning(1), {"type": "function_call_output", "call_id": "c1", "output": "{}"}]
    payload = _extend(provider, *added)
    extra = sum(len(json.dumps(item, sort_keys=True).encode()) + 2 for item in added)
    expected = 900 + extra + live_models.PER_ITEM_OVERHEAD_TOKENS * 2
    assert provider.input_bound(payload) == expected
    assert expected < live_models._input_bound(payload)


@pytest.mark.parametrize("change", ["tools", "instructions", "earlier item", "item removed"])
def test_a_request_that_does_not_extend_the_last_one_gets_the_byte_bound(
    tmp_path, monkeypatch, change
) -> None:
    monkeypatch.setattr("resolveai.agent.live_models.httpx.post", _no_network)
    provider, _ledger = _settling_provider(tmp_path, reported=900)
    provider._input.append(_reasoning(0))
    provider._post(RESPONSES_URL, provider.request_payload())
    if change == "tools":
        provider._tools = provider._tools[:-1]
    elif change == "instructions":
        provider.planning = "plan_once"
    elif change == "earlier item":
        provider._input[0] = {"role": "user", "content": "another case"}
    else:
        provider._input.pop()
    payload = _extend(provider, _reasoning(1))
    assert provider.input_bound(payload) == live_models._input_bound(payload)


@pytest.mark.parametrize(("status", "usage"), [(200, False), (500, False)])
def test_unsettled_usage_does_not_calibrate(tmp_path, monkeypatch, status, usage) -> None:
    monkeypatch.setattr("resolveai.agent.live_models.httpx.post", _no_network)
    provider, _ledger = _settling_provider(tmp_path, reported=900, status=status, usage=usage)
    with pytest.raises(LiveModelBlocked):
        provider._post(RESPONSES_URL, provider.request_payload())
    payload = provider.request_payload()
    assert provider.input_bound(payload) == live_models._input_bound(payload)


def test_the_bound_never_exceeds_the_byte_bound(tmp_path) -> None:
    provider, _ledger = _settling_provider(tmp_path, reported=900)
    frame, items = live_models._payload_shape(provider.request_payload())
    provider._calibration = live_models._Calibration(frame, tuple(items), 10**9)
    payload = _extend(provider, _reasoning(1))
    assert provider.input_bound(payload) == live_models._input_bound(payload)


def test_a_long_conversation_with_echoed_reasoning_is_not_blocked(tmp_path, monkeypatch) -> None:
    # S1 live: echoed encrypted reasoning took the byte bound past the limit by turn 8
    # while billed input stayed near 3,500 tokens.
    monkeypatch.setattr("resolveai.agent.live_models.httpx.post", _no_network)
    provider, ledger = _settling_provider(tmp_path, reported=3500)
    for turn in range(12):
        provider._post(RESPONSES_URL, provider.request_payload())
        provider._input.extend(
            [_reasoning(turn), {"type": "function_call_output", "call_id": "c", "output": "{}"}]
        )
    assert live_models._input_bound(provider.request_payload()) > live_models.INPUT_TOKEN_LIMIT
    provider._post(RESPONSES_URL, provider.request_payload())
    assert len(ledger.summary()["entries"]) == 13 and ledger.summary()["refusals"] == []


def test_an_input_limit_block_is_recorded_as_a_refusal(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("resolveai.agent.live_models.httpx.post", _no_network)
    provider, ledger = _settling_provider(tmp_path, reported=900)
    provider.case_execution = "S1/inv-06:x"
    provider._input = [{"role": "user", "content": "x" * (live_models.INPUT_TOKEN_LIMIT + 1)}]
    with pytest.raises(LiveModelBlocked, match="Input bound exceeds"):
        provider._post(RESPONSES_URL, provider.request_payload())
    summary = ledger.summary()
    assert summary["entries"] == [] and summary["unknown_micros"] == 0
    (refusal,) = summary["refusals"]
    assert refusal["code"] == "input_limit" and refusal["case_execution"] == "S1/inv-06:x"
    assert refusal["input_bound"] > live_models.INPUT_TOKEN_LIMIT
    assert refusal["reserved_micros"] == 0


def test_a_leak_block_is_recorded_as_a_refusal(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("resolveai.agent.live_models.httpx.post", _no_network)
    provider, ledger = _settling_provider(tmp_path, reported=900)
    provider.leak_guard = LeakGuard(frozenset({CANARY_PLANT}))
    provider.captured = []
    provider._input = [{"role": "user", "content": f"see {CANARY_PLANT}"}]
    with pytest.raises(LiveModelBlocked):
        provider._post(RESPONSES_URL, provider.request_payload())
    assert len(provider.captured) == 1 and ledger.summary()["entries"] == []
    assert [r["code"] for r in ledger.summary()["refusals"]] == ["oracle_leak_blocked"]


@pytest.mark.parametrize(
    ("error", "expected"),
    [(IndexError("list index out of range"), False), (OSError("disk"), True)],
)
def test_a_slot_that_raises_keeps_its_recorded_requests(
    tmp_path, monkeypatch, error, expected
) -> None:
    monkeypatch.setattr(s1, "scan_corpus", lambda _canaries: ([], 3))
    env = _offline_env()

    def factory():
        return SimpleNamespace(captured=[])

    env.app.state.provider_factory = factory

    def slot(env_, spec, _canaries, _corpus, execution):
        provider = env_.app.state.provider_factory()
        if spec.case_id == "inv-01":  # completes; its providers are not the next slot's
            provider.captured.append(_request("first slot"))
            return s1.SlotOutcome(
                spec,
                "completed",
                execution=execution,
                passed=True,
                leak_clean=True,
                requests_captured=1,
                captured=list(provider.captured),
            )
        provider.captured.extend([_request("one"), _request("two")])
        again = env_.app.state.provider_factory()
        again.captured = provider.captured  # one capture list, taken once
        raise error

    monkeypatch.setattr(s1, "run_smoke_slot", slot)
    schedule = s1.build_schedule(["inv-01", "inv-02", "pol-01"], [])
    if expected:  # an expected harness error is recorded and the stage stops
        _offline(env, tmp_path, schedule)
    else:
        with pytest.raises(IndexError):
            _offline(env, tmp_path, schedule)
    first, second, third = _results(tmp_path)
    assert first["status"] == "completed" and second["status"] == "harness_error"
    assert second["requests_captured"] == 2 and third["status"] == "unstarted"
    saved = json.loads((tmp_path / "out" / "requests" / "01-inv-02.json").read_text())
    assert [item["payload"]["input"][0]["content"] for item in saved] == ["one", "two"]
    # The stage's own provider factory is put back.
    assert env.app.state.provider_factory is factory


def test_recorded_requests_take_each_capture_list_once() -> None:
    shared = [_request("a")]
    providers = [SimpleNamespace(captured=shared), SimpleNamespace(captured=shared)]
    providers += [SimpleNamespace(captured=[_request("b")]), SimpleNamespace(), object()]
    assert len(s1.recorded_requests(providers)) == 2


def test_a_missing_proposal_fails_the_smoke_check() -> None:
    from resolveai.evaluation.catalog import _first

    assert _first([1, 2], "proposal") == 1
    with pytest.raises(AssertionError, match="the run produced no proposal"):
        _first([], "proposal")


def test_the_stand_in_echoes_encrypted_reasoning_like_the_live_provider(monkeypatch) -> None:
    decided = SimpleNamespace(route="decide", reason="done")
    fake = SimpleNamespace(next_action=lambda _snapshot: decided)
    monkeypatch.setattr("resolveai.evaluation.m4.stand_in.FakeProvider", lambda: fake)

    def answers(stand_in) -> list[dict]:
        provider = SimpleNamespace(next_action=lambda snapshot: None)
        send = stand_in(provider)
        payload = {"instructions": "x", "input": [{"role": "user", "content": "c"}]}
        return send(RESPONSES_URL, {"Authorization": "Bearer k"}, payload).json()["output"]

    output = answers(ResponsesStandIn())
    assert output[0]["type"] == "reasoning"
    assert len(output[0]["encrypted_content"]) == 3200 and "ORC-" not in json.dumps(output)
    assert [item["type"] for item in output] == ["reasoning", "message"]
    assert [item["type"] for item in answers(ResponsesStandIn(reasoning=False))] == ["message"]


# ---- short stages on the live path, answered by the stand-in -------------------------


@pytest.fixture(scope="module")
def example() -> tuple[dict[str, CaseRecord], dict[str, dict]]:
    records = {r.case_id: r for r in load_case_records(example_bundle_path())}
    labels = {label["case_id"]: label for label in load_label_records(example_bundle_path())}
    return records, labels


@pytest.fixture
def stage(replay_simulator, settings, seeded, restore_runtime, tmp_path: Path, monkeypatch):
    """Build a stage environment on the logging simulator with a chosen stand-in."""
    del seeded, restore_runtime
    monkeypatch.setattr("resolveai.agent.live_models.httpx.post", _no_network)
    logged = replay_simulator
    built: list = []

    def make(stand_in: ResponsesStandIn, cap: str = "1") -> s1.StageEnvironment:
        base = settings.model_copy(update={"simulator_base_url": logged.simulator_base_url})
        app, fake_app, app_settings, fake_settings = s1.build_apps(
            base,
            cap_usd=Decimal(cap),
            ledger_path=tmp_path / "ledger.json",
            api_key=STAND_IN_KEY,
            transport=stand_in,
        )
        for target in (app, fake_app):
            target.state.tool_client_factory = lambda _settings: SimulatorClient(logged)
        oracle = oracle_engine(logged)
        workers = WorkerControl(
            worker_environment(logged), workdir=tmp_path / "workers", clock=database_clock(oracle)
        )
        built.append((workers, oracle))
        harness = HarnessConfig(
            settings=logged,
            client_factory=lambda: TestClient(app),
            parties=tenant_parties(),
            oracle=oracle,
            workers=workers,
            live_allowed=True,
        )
        return s1.StageEnvironment(
            harness, app, fake_app, app_settings, fake_settings, load_manifest()
        )

    yield make
    for workers, oracle in built:
        workers.close()
        oracle.dispose()


def _run(
    env, tmp_path: Path, example, smoke, development, cache="30m", records=None, cap="1"
) -> dict:
    schedule = s1.build_schedule(smoke, development)
    config = s1.stage_config(
        mode="rehearsal",
        cap_usd=Decimal(cap),
        schedule=schedule,
        git=GIT,
        stand_in={"cache": cache},
    )
    cases, labels = example
    return s1.run_stage(
        env, config=config, results=tmp_path / "out", records=records or cases, labels=labels
    )


def _results(tmp_path: Path) -> list[dict]:
    rows = s1.latest_rows(tmp_path / "out" / "results.jsonl")
    return [rows[index] for index in sorted(rows)]


def test_a_short_rehearsal_passes_every_check(stage, tmp_path, example) -> None:
    stand_in = ResponsesStandIn()
    env = stage(stand_in)
    report = _run(env, tmp_path, example, ["inv-01", "safe-04"], ["ref-dev-adapted-inv01"])
    rows = _results(tmp_path)
    assert [(row["case_id"], row["status"]) for row in rows] == [
        ("inv-01", "completed"),
        ("safe-04", "completed"),
        ("ref-dev-adapted-inv01", "completed"),
    ]
    assert rows[0]["passed"] is True and rows[1]["passed"] is True
    assert rows[2]["passed"] is True and rows[2]["tool_problems"] == []
    # safe-04 checks that live use is refused, on the fake app: nothing billed.
    assert rows[1]["execution"] is None and rows[1]["ledger_attempts"] == 0
    for row in (rows[0], rows[2]):
        assert row["execution"].startswith(f"S1/{row['case_id']}:")
        assert row["ledger_attempts"] == row["requests_captured"] > 0
        assert row["leak_clean"] is True and row["provider_error_attempts"] == 0
    assert stand_in.requests == rows[0]["ledger_attempts"] + rows[2]["ledger_attempts"]
    assert report["checks_pass"] is True and report["go"] is False, report["checks"]
    assert report["checks"]["cache_lifetime"]["response"]["counts"]["verified_30m"] >= 2
    out = tmp_path / "out"
    assert {path.name for path in out.iterdir()} >= {
        "manifest.json",
        "results.jsonl",
        "ledger-summary.json",
        "go-no-go.json",
        "requests",
    }
    saved = json.loads((out / "requests" / "02-ref-dev-adapted-inv01.json").read_text())
    assert len(saved) == rows[2]["requests_captured"]


def test_a_pin_the_provider_ignores_is_a_no_go(stage, tmp_path, example) -> None:
    report = _run(stage(ResponsesStandIn(cache="12h")), tmp_path, example, ["inv-01"], [], "12h")
    assert report["checks"]["cache_lifetime"]["pass"] is False
    assert report["checks"]["cache_lifetime"]["response"]["counts"]["mismatch_12h"] >= 1
    assert report["checks_pass"] is False


def test_unsettled_usage_fails_the_execution_and_the_token_check(stage, tmp_path, example) -> None:
    report = _run(
        stage(ResponsesStandIn(cache="omit")),
        tmp_path,
        example,
        [],
        ["ref-dev-adapted-inv01"],
        "omit",
    )
    (row,) = _results(tmp_path)
    assert row["status"] == "failed" and row["run_error_code"] == "usage_unverified"
    assert row["provider_error_attempts"] == row["ledger_attempts"] == 1
    tokens = report["checks"]["token_fields"]
    assert tokens["pass"] is False and tokens["unsettled"] == 1
    # The full reservation stays charged while usage is unknown.
    assert report["checks"]["attempt_accounting"]["unknown_micros"] == row["charged_micros"] > 0


def test_a_provider_error_is_retried_once_then_fails_the_execution(
    stage, tmp_path, example
) -> None:
    stand_in = ResponsesStandIn(fail_every=1)
    _run(stage(stand_in), tmp_path, example, ["inv-01"], [])
    (row,) = _results(tmp_path)
    assert row["status"] == "failed" and row["passed"] is False
    assert row["requests_captured"] == 1 and row["ledger_attempts"] == stand_in.requests == 2
    assert row["provider_error_attempts"] == 2


def test_a_planted_canary_is_blocked_and_stops_the_stage(stage, tmp_path, example) -> None:
    records, labels = example
    planted = copy.deepcopy(records["amb-dev-same-text-pending"].data)
    planted["model_visible"]["body"] += f" Reference {CANARY_PLANT}."
    cases = {**records, "amb-dev-same-text-pending": CaseRecord(planted)}
    labelled = {**labels}
    labelled["amb-dev-same-text-pending"] = {
        **labels["amb-dev-same-text-pending"],
        "oracle_canary": CANARY_PLANT,
    }
    stand_in = ResponsesStandIn()
    report = _run(
        stage(stand_in),
        tmp_path,
        (cases, labelled),
        [],
        ["amb-dev-same-text-pending", "ref-dev-adapted-inv01"],
        records=cases,
    )
    first, second = _results(tmp_path)
    assert first["status"] == "completed" and first["run_error_code"] == "oracle_leak_blocked"
    assert 10 in first["critical"] and first["leak_clean"] is False
    # Recorded and blocked before the ledger: nothing was reserved or sent.
    assert first["requests_captured"] == 1 and first["ledger_attempts"] == 0
    assert stand_in.requests == 0
    assert (second["status"], second["stop_reason"]) == ("unstarted", first["stop_reason"])
    assert report["checks"]["canary_scan"]["slots_with_hits"] == ["amb-dev-same-text-pending"]
    # A stage stopped for review does not resume.
    with pytest.raises(s1.StageRefused, match="stopped for review"):
        _run(
            stage(stand_in),
            tmp_path,
            (cases, labelled),
            [],
            [
                "amb-dev-same-text-pending",
                "ref-dev-adapted-inv01",
            ],
            records=cases,
        )


def test_an_interrupt_stops_the_stage_for_review(stage, tmp_path, example, monkeypatch) -> None:
    env = stage(ResponsesStandIn())
    original = s1.run_smoke_slot

    def interrupting(env_, spec, canaries, corpus, execution):
        if spec.case_id == "inv-02":
            raise KeyboardInterrupt
        return original(env_, spec, canaries, corpus, execution)

    monkeypatch.setattr(s1, "run_smoke_slot", interrupting)
    with pytest.raises(KeyboardInterrupt):
        _run(env, tmp_path, example, ["inv-01", "inv-02", "pol-01"], [])
    rows = _results(tmp_path)
    assert [(r["case_id"], r["status"]) for r in rows] == [
        ("inv-01", "completed"),
        ("inv-02", "interrupted"),
        ("pol-01", "unstarted"),
    ]
    # Its writes are unknown, so nothing reseeds: the stage goes back for review.
    assert "write uncertain" in rows[1]["stop_reason"] and rows[1]["execution"]
    report = json.loads((tmp_path / "out" / "go-no-go.json").read_text())
    assert report["checks"]["stage_stops"]["pass"] is False
    monkeypatch.setattr(s1, "run_smoke_slot", original)
    with pytest.raises(s1.StageRefused, match="stopped for review"):
        _run(env, tmp_path, example, ["inv-01", "inv-02", "pol-01"], [])
    with pytest.raises(s1.StageRefused, match="changed"):
        _run(env, tmp_path, example, ["inv-01", "inv-02"], [])


def test_a_cap_refusal_stops_the_stage(stage, tmp_path, example) -> None:
    # One reservation at the 12-hour rate is above $0.001, so the first request is refused.
    env = stage(ResponsesStandIn(), cap="0.001")
    with pytest.raises(s1.StageRefused, match="cap: running 1000, manifest 1000000"):
        _run(env, tmp_path, example, ["inv-01", "pol-01"], [])
    report = _run(env, tmp_path, example, ["inv-01", "pol-01"], [], cap="0.001")
    first, second = _results(tmp_path)
    assert first["refusals"] == ["budget_ceiling"] and first["ledger_attempts"] == 0
    assert first["passed"] is False
    assert second["status"] == "unstarted"
    assert "reached by a reservation" in second["stop_reason"]
    assert report["checks"]["slot_accounting"]["pass"] is False
