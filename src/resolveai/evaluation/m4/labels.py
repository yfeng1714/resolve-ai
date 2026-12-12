"""Label loading. Oracle, pre-seal validator and seal tooling only.

Labels hold the expected outcomes, evidence, policy key points and canaries.
No runner, agent, adapter, API, service, tool, worker or simulator module may
import this module, directly or transitively; ``tests/test_m4_dataset.py``
checks the import graph (ADR 0013 section 3, serialization boundary).
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

from resolveai.agent.leak_guard import LABEL_FIELD_NAMES

# Keys that exist only in labels. Their presence anywhere in a case, or as a
# JSON key in a captured request, is a leak. The scanner owns the list, so the
# runner side can check for them without reaching this module.
LABEL_ONLY_KEYS = LABEL_FIELD_NAMES


def load_label_records(path: Path) -> list[dict[str, Any]]:
    """Labels from a dataset directory, a JSON list, or the example bundle."""
    if path.is_dir():
        files = sorted((path / "labels").glob("*.json"))
        raw = [json.loads(item.read_text(encoding="utf-8")) for item in files]
    else:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        raw = loaded["labels"] if isinstance(loaded, dict) else loaded
    if not isinstance(raw, list) or not all(isinstance(item, dict) for item in raw):
        raise ValueError(f"{path}: expected a list of label objects")
    return copy.deepcopy(raw)
