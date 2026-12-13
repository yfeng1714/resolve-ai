"""One spend scope per independently seeded case execution (ADR 0013 section 9).

Reseeding gives different cases the same fixture ticket id. Without a scope of
its own, a later case would inherit the spend and investigations of an earlier
one. Every investigation and retry inside one execution shares its scope, and
the stage cap still covers all executions.

The scope is process-wide state on one API app, so it is for cases run one at a
time. Concurrent cases must use disjoint generated ticket ids instead.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from uuid import uuid4


@contextmanager
def case_execution(app: Any, case_id: str, execution: str | None = None) -> Iterator[str]:
    """``execution`` names the scope when the caller recorded it before dispatch."""
    if getattr(app.state, "case_execution", None) is not None:
        raise RuntimeError("A case execution is already open on this app")
    execution = execution or f"{case_id}:{uuid4().hex}"
    app.state.case_execution = execution
    try:
        yield execution
    finally:
        app.state.case_execution = None
