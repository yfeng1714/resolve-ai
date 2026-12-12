"""Near-duplicate text and connected groups (ADR 0013 section 3).

Groups are the connected components of three links: pair membership, equal
canonical fixture hashes, and text near-duplicates (subject plus body,
lowercased, numbers replaced by ``<num>``, word-unigram Jaccard >= 0.6). A
component can span categories and must be one declared group before the seal.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from resolveai.evaluation.m4.dataset import CaseRecord
from resolveai.evaluation.m4.fixture_hash import fixture_hash

NEAR_DUPLICATE_JACCARD = 0.6
_NUMBER = re.compile(r"\d+(?:[.,]\d+)*")
_TOKEN = re.compile(r"<num>|\w+")


def text_tokens(subject: str, body: str) -> frozenset[str]:
    text = _NUMBER.sub("<num>", f"{subject} {body}".lower())
    return frozenset(_TOKEN.findall(text))


def jaccard(left: frozenset[str], right: frozenset[str]) -> float:
    if not left and not right:
        return 1.0
    return len(left & right) / len(left | right)


@dataclass(frozen=True)
class Link:
    kind: str  # "pair", "fixture_hash" or "near_duplicate"
    left: str
    right: str
    detail: str = ""


def links(records: list[CaseRecord]) -> list[Link]:
    found: list[Link] = []
    tokens = {
        r.case_id: text_tokens(r.data["model_visible"]["subject"], r.data["model_visible"]["body"])
        for r in records
    }
    hashes = {r.case_id: fixture_hash(r) for r in records}
    for i, left in enumerate(records):
        for right in records[i + 1 :]:
            a, b = left.case_id, right.case_id
            if left.pair_id and left.pair_id == right.pair_id:
                found.append(Link("pair", a, b, left.pair_id))
            if hashes[a] == hashes[b]:
                found.append(Link("fixture_hash", a, b, hashes[a][:12]))
            similarity = jaccard(tokens[a], tokens[b])
            if similarity >= NEAR_DUPLICATE_JACCARD:
                found.append(Link("near_duplicate", a, b, f"{similarity:.2f}"))
    return found


def components(records: list[CaseRecord], found: list[Link] | None = None) -> list[list[str]]:
    """Connected components of the links, each sorted, in sorted order."""
    parent = {r.case_id: r.case_id for r in records}

    def root(item: str) -> str:
        while parent[item] != item:
            parent[item] = parent[parent[item]]
            item = parent[item]
        return item

    for link in links(records) if found is None else found:
        parent[root(link.left)] = root(link.right)
    grouped: dict[str, list[str]] = {}
    for case_id in parent:
        grouped.setdefault(root(case_id), []).append(case_id)
    return sorted(sorted(members) for members in grouped.values())
