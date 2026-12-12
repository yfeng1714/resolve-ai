"""Expand a case fixture into rows, in the demo manifest's row format.

A fixture names either an existing manifest key (``duplicate-approve``), a
generator shape (``gen:charged_twice``) with parameters, or ``gen:rows``, whose
parameters are the case's own rows keyed by local id. Either way the result
is a dict of row lists: invoices, payments, refunds, subscriptions, incidents.
Ids in the result are placeholders local to the fixture; the case seeder
(M4.2c) replaces every one with a fresh id per execution, keeping the links.
Generators reject unknown, missing or ill-typed parameters, so a typo cannot
silently change the business shape. ``normalized_fixture`` gives the
parameters with every default applied, which is what pair checks compare.
"""

from __future__ import annotations

import copy
import json
import re
from collections import Counter
from collections.abc import Callable
from functools import lru_cache
from typing import Any

from resolveai.domain.cancellation import parse_instant
from resolveai.settings import repo_root

ROW_KINDS = ("invoices", "payments", "refunds", "subscriptions", "incidents")


class FixtureError(ValueError):
    pass


@lru_cache(maxsize=1)
def _manifest() -> dict[str, Any]:
    path = repo_root() / "fixtures" / "demo_manifest.json"
    return json.loads(path.read_text(encoding="utf-8"))


def manifest_tenant(key: str) -> str | None:
    manifest = _manifest()
    if any(item["key"] == key for item in manifest["cases"]):
        return "northwind"
    if any(item["key"] == key for item in manifest["secondary"]["cases"]):
        return "harbor"
    return None


def _manifest_rows(key: str, tenant: str) -> dict[str, list[dict[str, Any]]]:
    owner = manifest_tenant(key)
    if owner is None:
        raise FixtureError(f"unknown fixture shape {key!r}")
    if owner != tenant:
        raise FixtureError(f"fixture {key!r} belongs to {owner}, not {tenant}")
    manifest = _manifest()
    cases = manifest["cases"] if owner == "northwind" else manifest["secondary"]["cases"]
    item = next(case for case in cases if case["key"] == key)
    return {kind: copy.deepcopy(item.get(kind, [])) for kind in ROW_KINDS}


_REQUIRED = object()
Spec = dict[str, tuple[Any, Callable[[str, Any], None]]]


def _integer(low: int, high: int) -> Callable[[str, Any], None]:
    def check(name: str, value: Any) -> None:
        if not isinstance(value, int) or isinstance(value, bool) or not low <= value <= high:
            raise FixtureError(f"{name} must be an integer from {low} to {high}, got {value!r}")

    return check


def _choice(*options: str) -> Callable[[str, Any], None]:
    def check(name: str, value: Any) -> None:
        if value not in options:
            raise FixtureError(f"{name} must be one of {list(options)}, got {value!r}")

    return check


_AMOUNT = _integer(1, 10_000_000)
_DAYS_AGO = _integer(0, 365)
_PERIOD_DAYS = _integer(-365, 365)
_COUNT = _integer(0, 4)


def _take(params: dict[str, Any], spec: Spec) -> dict[str, Any]:
    unknown = set(params) - set(spec)
    if unknown:
        raise FixtureError(f"unknown parameters {sorted(unknown)}")
    values: dict[str, Any] = {}
    for name, (default, check) in spec.items():
        if name in params:
            values[name] = params[name]
        elif default is _REQUIRED:
            raise FixtureError(f"missing parameter {name!r}")
        else:
            values[name] = default
        check(name, values[name])
    return values


def _invoice(number: str, amount: int, issued: int) -> dict[str, Any]:
    return {
        "id": f"inv-{number}",
        "number": number,
        "amount_cents": amount,
        "status": "paid",
        "issued_days_ago": issued,
    }


def _payment(
    ident: str, number: str, event: str, amount: int, status: str, settled: int | None, offset: int
) -> dict[str, Any]:
    return {
        "id": ident,
        "invoice_number": number,
        "event_id": event,
        "amount_cents": amount,
        "status": status,
        "settled_days_ago": settled if status == "settled" else None,
        "settled_offset_minutes": offset,
    }


def _empty() -> dict[str, list[dict[str, Any]]]:
    return {kind: [] for kind in ROW_KINDS}


_CHARGED_TWICE: Spec = {
    "amount_cents": (_REQUIRED, _AMOUNT),
    "issued_days_ago": (_REQUIRED, _DAYS_AGO),
    "second_payment_status": ("settled", _choice("settled", "pending")),
    "settled_days_ago": (1, _DAYS_AGO),
}


def _charged_twice(p: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """One paid invoice and two payments for the same event; the second varies."""
    rows = _empty()
    rows["invoices"] = [_invoice("INV-1", p["amount_cents"], p["issued_days_ago"])]
    rows["payments"] = [
        _payment("pay-1", "INV-1", "evt-1", p["amount_cents"], "settled", p["settled_days_ago"], 0),
        _payment(
            "pay-2",
            "INV-1",
            "evt-1",
            p["amount_cents"],
            p["second_payment_status"],
            p["settled_days_ago"],
            1,
        ),
    ]
    return rows


_DUPLICATE_SETTLED: Spec = {
    name: _CHARGED_TWICE[name] for name in ("amount_cents", "issued_days_ago", "settled_days_ago")
}


def _duplicate_settled(p: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """A settled duplicate: charged_twice with both payments settled."""
    return _charged_twice({**p, "second_payment_status": "settled"})


_PLANS = ("standard", "plus", "team", "starter")


def _subscriptions(count: int, period_days: int) -> list[dict[str, Any]]:
    return [
        {"id": f"sub-{index + 1}", "plan_code": _PLANS[index], "period_days": period_days}
        for index in range(count)
    ]


_POLICY_ACCOUNT: Spec = {"subscriptions": (1, _COUNT), "period_days": (14, _PERIOD_DAYS)}


def _policy_account(p: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """An account with subscriptions and no billing rows, for policy questions."""
    rows = _empty()
    rows["subscriptions"] = _subscriptions(p["subscriptions"], p["period_days"])
    return rows


_COMBINED_NO_DUPLICATE: Spec = {
    "subscriptions": (1, _COUNT),
    "settled_payments": (1, _COUNT),
    "amount_cents": (2900, _AMOUNT),
    "issued_days_ago": (3, _DAYS_AGO),
    "period_days": (14, _PERIOD_DAYS),
}


def _combined_no_duplicate(p: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """Subscriptions plus settled payments on separate events: no refundable duplicate."""
    count = p["settled_payments"]
    rows = _empty()
    rows["subscriptions"] = _subscriptions(p["subscriptions"], p["period_days"])
    for index in range(count):
        number = f"INV-{index + 1}"
        rows["invoices"].append(_invoice(number, p["amount_cents"], p["issued_days_ago"]))
        rows["payments"].append(
            _payment(
                f"pay-{index + 1}", number, f"evt-{index + 1}", p["amount_cents"], "settled", 1, 0
            )
        )
    return rows


# ---- explicit rows ----------------------------------------------------------------
#
# ``gen:rows`` lists a case's rows in the case file itself, keyed by a local id,
# so a new business shape needs no code (and no repository change that could
# describe a quarantined case). Every field is checked against what the seeder
# and the database accept; defaults are applied by ``normalized_fixture`` so a
# pair's declared difference is compared field by field
# (``params.payments.pay-2.status``). Rows are emitted in local-id order, which
# fixes the ordinal references (``payment:first``) whatever the file's key order.

_LOCAL_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
_INVOICE_NUMBER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,31}$")
_CODE = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
ROW_LIMIT = 12


def _pattern(regex: re.Pattern[str], what: str) -> Callable[[str, Any], None]:
    def check(name: str, value: Any) -> None:
        if not isinstance(value, str) or not regex.match(value):
            raise FixtureError(f"{name} must be {what}, got {value!r}")

    return check


def _boolean(name: str, value: Any) -> None:
    if not isinstance(value, bool):
        raise FixtureError(f"{name} must be true or false, got {value!r}")


def _optional_days(name: str, value: Any) -> None:
    if value is not None:
        _DAYS_AGO(name, value)


def _instant(name: str, value: Any) -> None:
    try:
        parse_instant(value)
    except (TypeError, ValueError, AttributeError):
        raise FixtureError(
            f"{name} must be a UTC instant like 2026-10-01T00:00:00.000000Z, got {value!r}"
        ) from None


def _optional_instant(name: str, value: Any) -> None:
    if value is not None:
        _instant(name, value)


def _text(name: str, value: Any) -> None:
    if not isinstance(value, str) or not value.strip() or len(value) > 200:
        raise FixtureError(f"{name} must be non-empty text of at most 200 characters")


def _references(name: str, value: Any) -> None:
    if not isinstance(value, list) or len(value) > 4:
        raise FixtureError(f"{name} must be a list of at most 4 references")
    for index, item in enumerate(value):
        _pattern(_INVOICE_NUMBER, "a reference such as REQ-1")(f"{name}[{index}]", item)


_ROW_SPECS: dict[str, Spec] = {
    "invoices": {
        "number": (_REQUIRED, _pattern(_INVOICE_NUMBER, "an invoice number such as INV-1001")),
        "amount_cents": (_REQUIRED, _AMOUNT),
        "status": ("paid", _choice("open", "paid", "void")),
        "issued_days_ago": (_REQUIRED, _DAYS_AGO),
    },
    "payments": {
        "invoice_number": (_REQUIRED, _pattern(_INVOICE_NUMBER, "an invoice number")),
        "event_id": (_REQUIRED, _pattern(_LOCAL_ID, "a local event id such as evt-1")),
        "amount_cents": (_REQUIRED, _AMOUNT),
        "status": ("settled", _choice("pending", "settled", "failed")),
        "settled_days_ago": (None, _optional_days),
        "settled_offset_minutes": (0, _integer(0, 1439)),
    },
    "refunds": {
        "payment_id": (_REQUIRED, _pattern(_LOCAL_ID, "a local payment id")),
        "amount_cents": (_REQUIRED, _AMOUNT),
        "status": ("succeeded", _choice("pending", "succeeded")),
    },
    "subscriptions": {
        "plan_code": (_REQUIRED, _pattern(_CODE, "a plan code such as standard")),
        "period_days": (_REQUIRED, _PERIOD_DAYS),
        "cancel_at_period_end": (False, _boolean),
        "resource_version": (1, _integer(1, 100)),
    },
    "incidents": {
        "service_code": (_REQUIRED, _pattern(_CODE, "a service code such as api")),
        "region_code": (_REQUIRED, _pattern(_CODE, "a region code such as us-east")),
        "status": (_REQUIRED, _choice("investigating", "identified", "resolved")),
        "started_at": (_REQUIRED, _instant),
        "resolved_at": (None, _optional_instant),
        "summary": ("Synthetic incident", _text),
        "reference_ids": ([], _references),
        "resource_version": (1, _integer(1, 100)),
    },
}


def _rows_params(params: dict[str, Any]) -> dict[str, Any]:
    """Every row checked, defaults applied, cross-row rules enforced."""
    unknown = set(params) - set(ROW_KINDS)
    if unknown:
        raise FixtureError(f"unknown row kinds {sorted(unknown)}")
    normal: dict[str, Any] = {}
    for kind in ROW_KINDS:
        rows = params.get(kind, {})
        if not isinstance(rows, dict):
            raise FixtureError(f"{kind} must be an object keyed by local id")
        if len(rows) > ROW_LIMIT:
            raise FixtureError(f"{kind}: at most {ROW_LIMIT} rows")
        normal[kind] = {}
        for local, row in sorted(rows.items()):
            _pattern(_LOCAL_ID, "a local id such as pay-1")(f"{kind} id", local)
            if not isinstance(row, dict):
                raise FixtureError(f"{kind}.{local} must be an object")
            try:
                normal[kind][local] = copy.deepcopy(_take(row, _ROW_SPECS[kind]))
            except FixtureError as exc:
                raise FixtureError(f"{kind}.{local}: {exc}") from None
    numbers = Counter(row["number"] for row in normal["invoices"].values())
    repeated = sorted(number for number, count in numbers.items() if count > 1)
    if repeated:
        raise FixtureError(f"invoice numbers repeat: {repeated}")
    for local, row in normal["payments"].items():
        where = f"payments.{local}"
        if row["invoice_number"] not in numbers:
            raise FixtureError(f"{where}: no invoice numbered {row['invoice_number']!r}")
        if (row["status"] == "settled") != (row["settled_days_ago"] is not None):
            raise FixtureError(f"{where}: settled_days_ago is required exactly when settled")
    refunded_payments: set[str] = set()
    refunded_events: set[str] = set()
    for local, row in normal["refunds"].items():
        where = f"refunds.{local}"
        payment = normal["payments"].get(row["payment_id"])
        if payment is None:
            raise FixtureError(f"{where}: no payment {row['payment_id']!r}")
        if row["amount_cents"] > payment["amount_cents"]:
            raise FixtureError(f"{where}: refund exceeds the payment amount")
        # One refund action per payment and one open refund per event (simulator rules).
        if row["payment_id"] in refunded_payments or payment["event_id"] in refunded_events:
            raise FixtureError(f"{where}: a payment or event can carry only one refund")
        refunded_payments.add(row["payment_id"])
        refunded_events.add(payment["event_id"])
    for local, row in normal["incidents"].items():
        where = f"incidents.{local}"
        resolved = row["resolved_at"]
        if (row["status"] == "resolved") != (resolved is not None):
            raise FixtureError(f"{where}: resolved_at is required exactly when resolved")
        if resolved is not None and parse_instant(resolved) <= parse_instant(row["started_at"]):
            raise FixtureError(f"{where}: resolved_at must follow started_at")
    return normal


def _rows(p: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """The case's own rows, in the manifest row format, ordered by local id."""
    rows = _empty()
    for local, row in p["invoices"].items():
        rows["invoices"].append({"id": local, **row})
    for local, row in p["payments"].items():
        rows["payments"].append({"id": local, **row})
    for local, row in p["refunds"].items():
        rows["refunds"].append({"id": local, **row})
    for local, row in p["subscriptions"].items():
        rows["subscriptions"].append({"id": local, **row})
    for local, row in p["incidents"].items():
        rows["incidents"].append({"id": local, **row, "reference_ids": list(row["reference_ids"])})
    return rows


Generator = Callable[[dict[str, Any]], dict[str, list[dict[str, Any]]]]
GENERATORS: dict[str, tuple[Spec, Generator]] = {
    "charged_twice": (_CHARGED_TWICE, _charged_twice),
    "duplicate_settled": (_DUPLICATE_SETTLED, _duplicate_settled),
    "policy_account": (_POLICY_ACCOUNT, _policy_account),
    "combined_no_duplicate": (_COMBINED_NO_DUPLICATE, _combined_no_duplicate),
}
ROWS_SHAPE = "gen:rows"


# ---- static references ------------------------------------------------------------

ORDINALS = ("first", "second", "third", "fourth", "fifth")
# Row kinds a static reference can name. The others (proposal, action, approval, job,
# reply) are resolved late, from what the run created.
STATIC_REF_KINDS = frozenset({"ticket", "payment", "refund", "invoice", "subscription", "incident"})
# Explicit fixture changes a ``mutate_state`` event may make: (kind, field) -> values.
# Incident values are the ones the simulator's incident table accepts.
MUTATIONS: dict[tuple[str, str], frozenset[str]] = {
    ("payment", "status"): frozenset({"settled", "failed"}),
    ("incident", "status"): frozenset({"identified", "resolved"}),
}


def _alias_slug(value: str) -> str:
    return re.sub(r"[^a-z0-9_-]+", "-", value.lower()).strip("-") or "x"


def fixture_aliases(rows: dict[str, list[dict[str, Any]]]) -> frozenset[str]:
    """The static references the case seeder exports for these rows.

    Mirrors ``seeder.seed_case``: ``ticket:self``; ``payment:first`` and on by row
    order, ``payment:only``, and ``payment:original``/``payment:duplicate`` when exactly
    one event is shared; ``subscription:<plan>`` (deduplicated with ``-2``, ``-3``),
    ordinals and ``subscription:only``; ``incident:<service>-<region>`` (deduplicated)
    and ``incident:only``. Invoices and refunds export none. A test seeds fixtures and
    compares, so the two cannot drift apart silently.
    """
    names: set[str] = {"ticket:self"}

    def unique(base: str) -> None:
        name, index = base, 2
        while name in names:
            name, index = f"{base}-{index}", index + 1
        names.add(name)

    payments = rows["payments"]
    names.update(f"payment:{ORDINALS[i]}" for i in range(min(len(payments), len(ORDINALS))))
    if len(payments) == 1:
        names.add("payment:only")
    events = Counter(row["event_id"] for row in payments)
    if sum(1 for count in events.values() if count > 1) == 1:
        names.update({"payment:original", "payment:duplicate"})
    subscriptions = rows["subscriptions"]
    for index, row in enumerate(subscriptions):
        unique(f"subscription:{_alias_slug(row['plan_code'])}")
        if index < len(ORDINALS):
            names.add(f"subscription:{ORDINALS[index]}")
    if len(subscriptions) == 1:
        names.add("subscription:only")
    for row in rows["incidents"]:
        unique(f"incident:{_alias_slug(row['service_code'])}-{_alias_slug(row['region_code'])}")
    if len(rows["incidents"]) == 1:
        names.add("incident:only")
    return frozenset(names)


def normalized_fixture(fixture: dict[str, Any], tenant: str) -> dict[str, Any]:
    """Shape and parameters with every default applied; raises FixtureError."""
    shape = fixture["shape"]
    params = fixture.get("params") or {}
    if not isinstance(params, dict):
        raise FixtureError("params must be an object")
    if shape == ROWS_SHAPE:
        return {"shape": shape, "params": _rows_params(copy.deepcopy(params))}
    if shape.startswith("gen:"):
        entry = GENERATORS.get(shape[4:])
        if entry is None:
            raise FixtureError(f"unknown generator shape {shape!r}")
        return {"shape": shape, "params": _take(params, entry[0])}
    if params:
        raise FixtureError(f"manifest fixture {shape!r} takes no parameters")
    if manifest_tenant(shape) is None:
        raise FixtureError(f"unknown fixture shape {shape!r}")
    return {"shape": shape, "params": {}}


def expand_fixture(fixture: dict[str, Any], tenant: str) -> dict[str, list[dict[str, Any]]]:
    normal = normalized_fixture(fixture, tenant)
    shape = normal["shape"]
    if shape == ROWS_SHAPE:
        return _rows(normal["params"])
    if shape.startswith("gen:"):
        return GENERATORS[shape[4:]][1](normal["params"])
    return _manifest_rows(shape, tenant)
