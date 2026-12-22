"""M4.5a: the 30-minute reservation gate (ADR 0013 section 9). Offline, $0.

A stage after S1 reserves at the 30-minute rate only with a reviewed live S1 go:
the package's verdict, recomputed from its own evidence, and the owner's sign-off
hashing that package. Every other case refuses; there is no 12-hour fallback.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from resolveai.evaluation.m4 import gate, s1

CANARIES = ("ORC-0123456789abcdef",)


def _entry(execution: str, micros: int, evidence: str = "verified_30m") -> dict:
    return {
        "request_id": f"{execution}-{micros}",
        "status": "settled",
        "actual_micros": micros,
        "reserved_micros": 9_000,
        "estimated": False,
        "case_execution": execution,
        "investigation": f"{execution}-i",
        "usage": {"cache_ttl_evidence": evidence},
    }


def _request(ttl: str = "30m") -> dict:
    return {
        "payload": {
            "model": s1.MODEL,
            "input": [{"role": "user", "content": "A synthetic ticket."}],
            "prompt_cache_options": {"ttl": ttl},
        }
    }


def _package(
    tmp_path: Path,
    *,
    mode: str = "live",
    evidence: str = "verified_30m",
    ttl: str = "30m",
    second: str = "verified_30m",
    **config_change,
) -> Path:
    """A two-slot S1 stage folder whose go-no-go is computed from its own files."""
    out = tmp_path / "s1"
    entries = [_entry("e0", 400, evidence), _entry("e1", 1_000, second)]
    rows = []
    for index, (execution, micros) in enumerate((("e0", 400), ("e1", 1_000))):
        rows.append(
            {
                "index": index,
                "kind": "smoke",
                "case_id": f"c{index}",
                "status": "completed",
                "execution": execution,
                "passed": True,
                "leak_clean": True,
                "requests_captured": 1,
                "ledger_attempts": 1,
                "charged_micros": micros,
                "refusals": [],
            }
        )
        s1._write_json(out / "requests" / f"{index:02d}-c{index}.json", [_request(ttl)])
    config = {
        "stage": "S1",
        "mode": mode,
        "cap_usd": "1",
        "model": s1.MODEL,
        "cache_ttl_requested": "30m",
        "commit": "a" * 40,
        "tree_clean": True,
        "schedule": [{"index": row["index"]} for row in rows],
        **config_change,
    }
    summary = {
        "settled_micros": 1_400,
        "unknown_micros": 0,
        "breached": False,
        "entries": entries,
        "refusals": [],
    }
    s1._write_json(out / "manifest.json", {"config": config})
    s1._write_json(out / "ledger-summary.json", summary)
    (out / "results.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows))
    report = s1.go_no_go(config, rows, summary, s1.saved_evidence(out, rows, CANARIES))
    s1._write_json(out / "go-no-go.json", report)
    return out


def _signoff(tmp_path: Path, package: Path, **change) -> Path:
    record = gate.template(package, CANARIES)
    record.update({"reviewed_on": "2026-12-13", **change})
    path = tmp_path / "S1-signoff.json"
    s1._write_json(path, record)
    return path


def _refused(package: Path | None, signoff: Path, *messages: str) -> None:
    with pytest.raises(gate.GateRefused) as caught:
        gate.check(package, CANARIES, signoff=signoff)
    for message in messages:
        assert message in str(caught.value), str(caught.value)


def test_a_reviewed_live_go_with_the_owners_signoff_opens_the_30m_rate(tmp_path) -> None:
    package = _package(tmp_path)
    evidence = gate.check(package, CANARIES, signoff=_signoff(tmp_path, package))
    assert evidence.reserve_cache_ttl == "30m"
    assert evidence.s1_p95_micros == 1_000
    assert evidence.s1_commit == "a" * 40 and evidence.reviewed_on == "2026-12-13"
    recorded = evidence.as_dict()
    assert recorded["basis"].startswith("reviewed live S1 go")
    assert set(recorded["package_sha256"]) == set(gate.PACKAGE_FILES)


def test_without_a_package_there_is_no_30m_rate(tmp_path) -> None:
    _refused(None, tmp_path / "none.json", "needs the reviewed live S1 package")
    _refused(tmp_path / "missing", tmp_path / "none.json", "is not a directory")


def test_a_package_missing_a_file_is_refused(tmp_path) -> None:
    package = _package(tmp_path)
    signoff = _signoff(tmp_path, package)
    (package / "ledger-summary.json").unlink()
    _refused(package, signoff, "lacks ledger-summary.json")


def test_a_rehearsal_package_is_never_a_go(tmp_path) -> None:
    package = _package(tmp_path, mode="rehearsal")
    with pytest.raises(gate.GateRefused, match="no sign-off can be drafted"):
        gate.template(package, CANARIES)
    _refused(package, tmp_path / "none.json", "not a live S1 stage", "not a live go")


@pytest.mark.parametrize(
    ("evidence", "ttl", "message"),
    [
        ("mismatch_12h", "30m", "did not verify a 30-minute write"),
        ("unverified", "30m", "did not verify a 30-minute write"),
        ("verified_30m", "12h", "every saved request pinned at 30 minutes"),
    ],
)
def test_an_unverified_lifetime_is_refused(tmp_path, evidence, ttl, message) -> None:
    package = _package(tmp_path, evidence=evidence, ttl=ttl)
    _refused(package, tmp_path / "none.json", message, "checks not passing: cache_lifetime")


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"model": "gpt-other"}, "S1 ran 'gpt-other'"),
        ({"cache_ttl_requested": "12h"}, "did not request the 30m lifetime"),
        ({"tree_clean": False}, "did not run from a clean commit"),
        ({"commit": None}, "did not run from a clean commit"),
    ],
)
def test_an_s1_stage_off_its_pins_is_refused(tmp_path, change, message) -> None:
    _refused(_package(tmp_path, **change), tmp_path / "none.json", message)


def test_a_package_without_any_30m_write_is_refused(tmp_path) -> None:
    package = _package(tmp_path, evidence="no_write", second="no_write")
    _refused(package, tmp_path / "none.json", "did not verify a 30-minute write")


def _with_p95(monkeypatch, p95) -> None:
    """S1's verdict with a chosen p95, for the saved and the recomputed package alike."""
    original = s1.go_no_go

    def go_no_go(*args, **kwargs):
        report = original(*args, **kwargs)
        report["cost"]["p95_micros"] = p95
        return report

    monkeypatch.setattr(s1, "go_no_go", go_no_go)


def test_a_package_without_a_p95_is_refused(tmp_path, monkeypatch) -> None:
    _with_p95(monkeypatch, None)
    _refused(_package(tmp_path), tmp_path / "none.json", "recorded no p95")


def test_a_boolean_p95_never_matches_a_p95_of_one(tmp_path, monkeypatch) -> None:
    _with_p95(monkeypatch, 1)
    package = _package(tmp_path)
    assert gate.check(package, CANARIES, signoff=_signoff(tmp_path, package)).s1_p95_micros == 1
    _refused(package, _signoff(tmp_path, package, s1_p95_micros=True), "S1 p95 differs")


def test_a_saved_verdict_that_disagrees_with_the_evidence_is_refused(tmp_path) -> None:
    package = _package(tmp_path, evidence="mismatch_12h")
    saved = json.loads((package / "go-no-go.json").read_text())
    saved["go"] = True
    saved["checks"]["cache_lifetime"]["pass"] = True
    s1._write_json(package / "go-no-go.json", saved)
    _refused(package, tmp_path / "none.json", "differs from the package evidence: go")


def test_a_canary_in_a_saved_request_is_found_on_the_rescan(tmp_path) -> None:
    package = _package(tmp_path)
    signoff = _signoff(tmp_path, package)
    planted = _request()
    planted["payload"]["input"][0]["content"] += " " + CANARIES[0]
    s1._write_json(package / "requests" / "00-c0.json", [planted])
    _refused(package, signoff, "differs from the package evidence", "canary_scan")


def test_no_signoff_no_30m_rate(tmp_path) -> None:
    package = _package(tmp_path)
    _refused(package, tmp_path / "absent.json", "no owner sign-off is recorded")


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"decision": "no-go"}, "decision"),
        ({"reviewed_by": "calibrator"}, "reviewed_by"),
        ({"reserve_cache_ttl": "12h"}, "reserve_cache_ttl"),
        ({"stage": "S2"}, "stage"),
        ({"reviewed_on": "YYYY-MM-DD"}, "no review date"),
        ({"s1_p95_micros": 999}, "S1 p95 differs"),
        ({"s1_p95_micros": True}, "S1 p95 differs"),
        ({"package_sha256": {"go-no-go.json": "0"}}, "must hash"),
    ],
)
def test_a_signoff_that_does_not_cover_the_package_is_refused(tmp_path, change, message) -> None:
    package = _package(tmp_path)
    _refused(package, _signoff(tmp_path, package, **change), message)


def test_a_signoff_that_is_not_an_object_is_refused(tmp_path) -> None:
    package = _package(tmp_path)
    path = tmp_path / "S1-signoff.json"
    path.write_text("[]")
    _refused(package, path, "not a JSON object")


def test_a_package_changed_after_the_signoff_is_refused(tmp_path) -> None:
    package = _package(tmp_path)
    signoff = _signoff(tmp_path, package)
    manifest = json.loads((package / "manifest.json").read_text())
    manifest["note"] = "edited"
    s1._write_json(package / "manifest.json", manifest)
    _refused(package, signoff, "changed after the sign-off: manifest.json")


def test_the_template_hashes_the_package_and_signs_nothing(tmp_path) -> None:
    package = _package(tmp_path)
    record = gate.template(package, CANARIES)
    assert record["reviewed_on"] == "YYYY-MM-DD" and record["decision"] == "go"
    assert record["s1_p95_micros"] == 1_000
    assert set(record["package_sha256"]) == set(gate.PACKAGE_FILES)
    assert not gate.signoff_path(tmp_path).exists()


def test_the_signoff_path_is_the_committed_one() -> None:
    assert gate.signoff_path().as_posix().endswith("docs/evaluation/m4/S1-signoff.json")


def test_a_rehearsal_records_that_it_was_not_gated() -> None:
    record = gate.rehearsal_gate(6_000)
    assert record["reserve_cache_ttl"] == "30m" and "not gated" in record["basis"]
