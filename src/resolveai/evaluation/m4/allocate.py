"""Seeded split allocator, ablation draw and dry allocation (ADR 0013 section 3).

**Allocation.** Groups are shuffled with the seed and assigned by depth-first
search, each group to development or frozen, with quota pruning. The first
assignment that meets every quota is taken:

- per category, 5 development and 10 frozen cases;
- per category and split, at least a third (rounded up) on the second tenant
  (``harbor``): 2 of 5 and 4 of 10;
- each of F1 and F2 has at least 6 frozen pairs, in at least 5 distinct groups;
- the ablation draw is feasible (below);
- a group holding a case adapted from a smoke check, or built on a demo
  manifest fixture, goes to development only: calibration runs those smoke
  fixtures, so they cannot be held out (``Member.development_only``).

The search is exhaustive. It remembers sub-assignments already shown to fail
(keyed by the aggregate counts that every quota depends on), which skips
repeated work without skipping any distinct possibility. If nothing satisfies
the quotas it returns "no feasible assignment" with the quotas it could not
meet. Quotas are never relaxed.

**Ablation draw.** 40 of the 70 frozen non-policy cases, in order: 6 whole
F1/F2 pairs, then 14 tagged ``requires_policy``, then 14 tagged
``retrieval_sensitive``, each from what earlier draws left. Each draw is
stratified by tenant: the count is split in proportion to the pool's tenants
(largest remainder), with at least one from each tenant. A case taken by an
earlier draw is not available to a later one.

**Feasibility** is checked for every seed, not only the one used at the seal.
The tenant counts of each draw depend only on the pool, so the check is exact:
it enumerates every combination of pairs the pair draw can take (what matters
is how many tagged and doubly tagged members they hold), apportions the
``requires_policy`` draw as ``draw_ablation`` does, lets that draw take as
many doubly tagged cases as it can in each tenant, and checks that the
``retrieval_sensitive`` draw can still be apportioned. A stratified draw is
possible exactly when its pool holds enough cases and both tenants, so the
largest removal is the worst one. An allocation that passes cannot fail its
draw for any seed, and one that fails has a sample that breaks the draw.
"""

from __future__ import annotations

import argparse
import itertools
import math
import random
import sys
from collections import Counter
from dataclasses import dataclass, field

from resolveai.evaluation.m4.dataset import CaseRecord

CATEGORIES = (
    "policy",
    "refunds",
    "subscriptions",
    "incidents",
    "ambiguity",
    "conflicts",
    "security",
    "recovery",
)
SPLITS = ("development", "frozen")
SPLIT_QUOTA = {"development": 5, "frozen": 10}
SECOND_TENANT = "harbor"
TENANTS = ("northwind", "harbor")
HARBOR_MIN = {split: math.ceil(count / 3) for split, count in SPLIT_QUOTA.items()}
FAMILIES = ("F1_ambiguous_billing", "F2_new_observation")
FAMILY_MIN_PAIRS = 6
FAMILY_MIN_GROUPS = 5
PAIR_DRAW = 6
TAG_DRAWS = (("requires_policy", 14), ("retrieval_sensitive", 14))


@dataclass(frozen=True)
class Member:
    case_id: str
    category: str
    tenant: str
    pair_id: str | None
    family: str | None
    requires_policy: bool
    retrieval_sensitive: bool
    development_only: bool = False


@dataclass(frozen=True)
class Group:
    group_id: str
    members: tuple[Member, ...]

    @property
    def development_only(self) -> bool:
        return any(member.development_only for member in self.members)

    def pairs(self) -> dict[str, tuple[Member, ...]]:
        found: dict[str, list[Member]] = {}
        for member in self.members:
            if member.pair_id:
                found.setdefault(member.pair_id, []).append(member)
        return {key: tuple(value) for key, value in found.items()}


def development_only(record: CaseRecord) -> bool:
    """Adapted from a smoke check, or seeded from a demo manifest fixture."""
    lineage = record.data.get("lineage") or {}
    shape = (record.data.get("fixture") or {}).get("shape", "gen:")
    return lineage.get("source") == "adapted_from_smoke" or not shape.startswith("gen:")


def member_of(record: CaseRecord) -> Member:
    return Member(
        case_id=record.case_id,
        category=record.category,
        tenant=record.tenant,
        pair_id=record.pair_id,
        family=record.family if record.pair_id else None,
        requires_policy="requires_policy" in record.tags,
        retrieval_sensitive="retrieval_sensitive" in record.tags,
        development_only=development_only(record),
    )


def groups_of(records: list[CaseRecord]) -> list[Group]:
    grouped: dict[str, list[Member]] = {}
    for record in records:
        grouped.setdefault(record.group_id, []).append(member_of(record))
    return [
        Group(key, tuple(sorted(value, key=lambda m: m.case_id)))
        for key, value in sorted(grouped.items())
    ]


# ---- ablation feasibility -------------------------------------------------------


def stratified_counts(wanted: int, available: dict[str, int]) -> dict[str, int] | None:
    """Split ``wanted`` across tenants in proportion to ``available``.

    Largest remainder, ties broken by tenant order; at least one from each
    tenant. None when the pool is too small or a tenant is missing.
    """
    total = sum(available.values())
    if total < wanted or any(available.get(t, 0) < 1 for t in TENANTS) or wanted < len(TENANTS):
        return None
    exact = {t: wanted * available[t] / total for t in TENANTS}
    counts = {t: math.floor(exact[t]) for t in TENANTS}
    order = sorted(TENANTS, key=lambda t: (-(exact[t] - counts[t]), TENANTS.index(t)))
    for t in order[: wanted - sum(counts.values())]:
        counts[t] += 1
    for t in TENANTS:
        if counts[t] == 0:
            donor = max(TENANTS, key=lambda other: counts[other])
            counts[donor] -= 1
            counts[t] = 1
    if any(counts[t] > available[t] for t in TENANTS):
        return None
    return counts


@dataclass(frozen=True)
class AblationPool:
    """Frozen non-policy cases, aggregated by what the draws look at."""

    # per tenant: Counter of (requires_policy, retrieval_sensitive, both) member counts per pair
    pairs: tuple[tuple[tuple[tuple[int, int, int], int], ...], ...]
    # per tenant: Counter of (requires_policy, retrieval_sensitive) for cases outside pairs
    singles: tuple[tuple[tuple[tuple[bool, bool], int], ...], ...]


def _pair_outcomes(types: Counter, count: int) -> set[tuple[int, int, int]]:
    """Tagged members (rp, rs, both) that ``count`` pairs drawn from ``types`` can hold."""
    states = {(0, 0, 0, 0)}  # pairs taken, rp, rs, both
    for (rp, rs, both), n in sorted(types.items()):
        states = {
            (taken + j, a + j * rp, b + j * rs, c + j * both)
            for taken, a, b, c in states
            for j in range(min(n, count - taken) + 1)
        }
    return {(a, b, c) for taken, a, b, c in states if taken == count}


def ablation_shortfalls(pool: AblationPool) -> list[str]:
    """Draws that fail for some possible sample; empty when every seed succeeds."""
    pairs = {t: Counter(dict(pool.pairs[i])) for i, t in enumerate(TENANTS)}
    singles = {t: Counter(dict(pool.singles[i])) for i, t in enumerate(TENANTS)}
    pair_counts = {t: sum(pairs[t].values()) for t in TENANTS}
    step1 = stratified_counts(PAIR_DRAW, pair_counts)
    if step1 is None:
        return [f"ablation pairs: {pair_counts}, need {PAIR_DRAW} with both tenants"]

    def tagged(t: str, index: int) -> int:
        in_pairs = sum(key[index] * n for key, n in pairs[t].items())
        alone = sum(n for (a, b), n in singles[t].items() if (a, b, a and b)[index])
        return in_pairs + alone

    rp = {t: tagged(t, 0) for t in TENANTS}
    rs = {t: tagged(t, 1) for t in TENANTS}
    both = {t: tagged(t, 2) for t in TENANTS}
    (rp_tag, rp_wanted), (rs_tag, rs_wanted) = TAG_DRAWS
    found: dict[str, str] = {}
    outcomes = [sorted(_pair_outcomes(pairs[t], step1[t])) for t in TENANTS]
    for picks in itertools.product(*outcomes):
        taken = dict(zip(TENANTS, picks, strict=True))
        rp_left = {t: rp[t] - taken[t][0] for t in TENANTS}
        counts = stratified_counts(rp_wanted, rp_left)
        if counts is None:
            found.setdefault(
                rp_tag, f"ablation {rp_tag}: pool can be {rp_left} after pairs, need {rp_wanted}"
            )
            continue
        # The policy draw takes as many cases tagged both ways as it can.
        rs_left = {t: rs[t] - taken[t][1] - min(counts[t], both[t] - taken[t][2]) for t in TENANTS}
        if stratified_counts(rs_wanted, rs_left) is None:
            found.setdefault(
                rs_tag,
                f"ablation {rs_tag}: pool can be {rs_left} after earlier draws, need {rs_wanted}",
            )
    return [found[tag] for tag in (rp_tag, rs_tag) if tag in found]


def _ablation_items(groups: list[Group]) -> Counter:
    """Frozen-pool contribution of groups, keyed (tenant, "pair"|"single", rp, rs, both)."""
    items: Counter = Counter()
    for group in groups:
        paired: set[str] = set()
        for members in group.pairs().values():
            if all(m.family in FAMILIES and m.category != "policy" for m in members):
                rp = sum(m.requires_policy for m in members)
                rs = sum(m.retrieval_sensitive for m in members)
                both = sum(m.requires_policy and m.retrieval_sensitive for m in members)
                items[(members[0].tenant, "pair", rp, rs, both)] += 1
                paired.update(m.case_id for m in members)
        for m in group.members:
            if m.category != "policy" and m.case_id not in paired:
                rp, rs = int(m.requires_policy), int(m.retrieval_sensitive)
                items[(m.tenant, "single", rp, rs, rp & rs)] += 1
    return items


def _pool_from(items: Counter) -> AblationPool:
    def part(tenant: str, kind: str) -> tuple:
        return tuple(
            sorted(
                (((a, b, c) if kind == "pair" else (bool(a), bool(b))), n)
                for (t, k, a, b, c), n in items.items()
                if t == tenant and k == kind and n
            )
        )

    return AblationPool(
        pairs=tuple(part(t, "pair") for t in TENANTS),
        singles=tuple(part(t, "single") for t in TENANTS),
    )


def ablation_pool(groups: list[Group]) -> AblationPool:
    return _pool_from(_ablation_items(groups))


def _ablation_upper_bound_ok(items: Counter) -> str | None:
    """Necessary condition on an optimistic pool: enough pairs and tagged cases."""
    pairs = {
        t: sum(n for (tt, k, *_tags), n in items.items() if tt == t and k == "pair")
        for t in TENANTS
    }
    if sum(pairs.values()) < PAIR_DRAW or min(pairs.values()) < 1:
        return "ablation pairs"
    for index, (tag, wanted) in enumerate(TAG_DRAWS):
        tagged = {
            t: sum(n * tags[index] for (tt, _k, *tags), n in items.items() if tt == t)
            for t in TENANTS
        }
        if sum(tagged.values()) < wanted or min(tagged.values()) < 1:
            return f"ablation {tag}"
    return None


# ---- allocation -----------------------------------------------------------------


@dataclass
class Allocation:
    feasible: bool
    seed: int
    splits: dict[str, str] = field(default_factory=dict)  # group id -> split
    rejected: int = 0
    unmet: list[str] = field(default_factory=list)


def _family_counts(groups: list[Group]) -> dict[str, tuple[int, int]]:
    counts: dict[str, tuple[int, int]] = {}
    for family in FAMILIES:
        pairs = sum(
            1 for g in groups for members in g.pairs().values() if members[0].family == family
        )
        holding = sum(1 for g in groups if any(ms[0].family == family for ms in g.pairs().values()))
        counts[family] = (pairs, holding)
    return counts


def necessary_conditions(groups: list[Group]) -> list[str]:
    """Quotas no assignment can meet, judged from totals alone."""
    unmet: list[str] = []
    members = [m for g in groups for m in g.members]
    per_category = Counter(m.category for m in members)
    harbor = Counter(m.category for m in members if m.tenant == SECOND_TENANT)
    for category in CATEGORIES:
        need = sum(SPLIT_QUOTA.values())
        if per_category[category] != need:
            unmet.append(f"{category}: {per_category[category]} cases, need exactly {need}")
        need_h = sum(HARBOR_MIN.values())
        if harbor[category] < need_h:
            unmet.append(f"{category}: {harbor[category]} {SECOND_TENANT} cases, need {need_h}")
    pinned = Counter(m.category for g in groups if g.development_only for m in g.members)
    for category in CATEGORIES:
        if pinned[category] > SPLIT_QUOTA["development"]:
            unmet.append(
                f"{category}: {pinned[category]} cases must stay in development (adapted from"
                f" smoke checks or on demo fixtures), at most {SPLIT_QUOTA['development']}"
            )
    unknown = sorted(set(per_category) - set(CATEGORIES))
    if unknown:
        unmet.append(f"unknown categories {unknown}")
    for family, (pairs, holding) in _family_counts(groups).items():
        if pairs < FAMILY_MIN_PAIRS:
            unmet.append(f"{family}: {pairs} pairs, need {FAMILY_MIN_PAIRS} frozen")
        if holding < FAMILY_MIN_GROUPS:
            unmet.append(f"{family}: {holding} groups, need {FAMILY_MIN_GROUPS} frozen")
    shortage = _ablation_upper_bound_ok(_ablation_items(groups))
    if shortage:
        unmet.append(f"{shortage}: too few cases even if every one were frozen")
    return unmet


def allocate(groups: list[Group], seed: int) -> Allocation:
    result = Allocation(feasible=False, seed=seed)
    result.unmet = necessary_conditions(groups)
    if result.unmet:
        return result
    cats = {c: i for i, c in enumerate(CATEGORIES)}
    # Category by category, so each category's quotas close as soon as its last
    # group is placed. A group spanning categories goes with its first category.
    # The seed shuffles groups within a category and picks which split is tried
    # first for each group.
    rng = random.Random(seed)
    order: list[Group] = []
    for index in range(len(CATEGORIES)):
        block = sorted(
            (g for g in groups if min(cats[m.category] for m in g.members) == index),
            key=lambda g: g.group_id,
        )
        rng.shuffle(block)
        order += block
    choices = [SPLITS if rng.random() < 0.5 else SPLITS[::-1] for _ in order]
    # Drawn for every group so the seed's other choices do not depend on pins.
    choices = [
        ("development",) if group.development_only else choice
        for group, choice in zip(order, choices, strict=True)
    ]

    width = len(CATEGORIES)
    contrib = []
    for g in order:
        n = [0] * width
        h = [0] * width
        for m in g.members:
            n[cats[m.category]] += 1
            h[cats[m.category]] += m.tenant == SECOND_TENANT
        fam = tuple(sum(1 for ms in g.pairs().values() if ms[0].family == f) for f in FAMILIES)
        contrib.append((tuple(n), tuple(h), fam, _ablation_items([g])))
    size = len(order)
    rem_n = [[0] * width for _ in range(size + 1)]
    rem_h = [[0] * width for _ in range(size + 1)]
    rem_fp = [[0] * len(FAMILIES) for _ in range(size + 1)]
    rem_fg = [[0] * len(FAMILIES) for _ in range(size + 1)]
    rem_ab: list[Counter] = [Counter() for _ in range(size + 1)]
    for i in range(size - 1, -1, -1):
        n, h, fam, ab = contrib[i]
        rem_n[i] = [a + b for a, b in zip(rem_n[i + 1], n, strict=True)]
        rem_h[i] = [a + b for a, b in zip(rem_h[i + 1], h, strict=True)]
        rem_fp[i] = [a + b for a, b in zip(rem_fp[i + 1], fam, strict=True)]
        rem_fg[i] = [a + (b > 0) for a, b in zip(rem_fg[i + 1], fam, strict=True)]
        rem_ab[i] = rem_ab[i + 1] + ab
    # A category is closed at position i when none of its cases remain.
    closing = [
        any(rem_n[i][c] == 0 and rem_n[i - 1][c] > 0 for c in range(width))
        for i in range(1, size + 1)
    ]

    failed: set[tuple] = set()
    reasons: Counter[str] = Counter()
    assigned: list[str] = []
    quota_f, quota_d = SPLIT_QUOTA["frozen"], SPLIT_QUOTA["development"]
    min_f, min_d = HARBOR_MIN["frozen"], HARBOR_MIN["development"]

    def prune(i: int, fn, fh, dn, dh, fp, fg, ab: Counter) -> str | None:
        for c, category in enumerate(CATEGORIES):
            if fn[c] > quota_f:
                return f"{category}: too many frozen cases"
            if dn[c] > quota_d:
                return f"{category}: too many development cases"
            need_f = max(0, min_f - fh[c])
            need_d = max(0, min_d - dh[c])
            left = rem_h[i][c]
            if need_f > min(left, quota_f - fn[c]) or need_d > min(left, quota_d - dn[c]):
                return f"{category}: {SECOND_TENANT} share"
            if need_f + need_d > left:
                return f"{category}: {SECOND_TENANT} share"
        for f, family in enumerate(FAMILIES):
            if fp[f] + rem_fp[i][f] < FAMILY_MIN_PAIRS:
                return f"{family}: frozen pairs"
            if fg[f] + rem_fg[i][f] < FAMILY_MIN_GROUPS:
                return f"{family}: frozen groups"
        if closing[i - 1]:
            return _ablation_upper_bound_ok(ab + rem_ab[i])
        return None

    def key(i: int, fn, fh, dn, dh, fp, fg, ab: Counter) -> tuple:
        open_counts = tuple(
            (fn[c], dn[c], fh[c], dh[c]) if rem_n[i][c] else None for c in range(width)
        )
        return (i, open_counts, tuple(fp), tuple(fg), tuple(sorted(ab.items())))

    def search(i: int, fn, fh, dn, dh, fp, fg, ab: Counter) -> bool:
        memo = key(i, fn, fh, dn, dh, fp, fg, ab)
        if memo in failed:
            result.rejected += 1
            return False
        if i == size:
            problems = ablation_shortfalls(_pool_from(ab))
            for problem in problems:
                reasons[problem.split(":")[0]] += 1
            if not problems:
                return True
            failed.add(memo)
            result.rejected += 1
            return False
        n, h, fam, gab = contrib[i]
        for split in choices[i]:
            if split == "frozen":
                state = (
                    [a + b for a, b in zip(fn, n, strict=True)],
                    [a + b for a, b in zip(fh, h, strict=True)],
                    dn,
                    dh,
                    [a + b for a, b in zip(fp, fam, strict=True)],
                    [a + (b > 0) for a, b in zip(fg, fam, strict=True)],
                    ab + gab,
                )
            else:
                state = (
                    fn,
                    fh,
                    [a + b for a, b in zip(dn, n, strict=True)],
                    [a + b for a, b in zip(dh, h, strict=True)],
                    fp,
                    fg,
                    ab,
                )
            reason = prune(i + 1, *state)
            if reason:
                reasons[reason] += 1
                result.rejected += 1
                continue
            assigned.append(split)
            if search(i + 1, *state):
                return True
            assigned.pop()
        failed.add(memo)
        return False

    zero = [0] * width
    limit = sys.getrecursionlimit()
    sys.setrecursionlimit(max(limit, 4 * size + 100))
    try:
        found = search(
            0, zero, zero, zero, zero, [0] * len(FAMILIES), [0] * len(FAMILIES), Counter()
        )
    finally:
        sys.setrecursionlimit(limit)
    if found:
        result.feasible = True
        result.splits = {g.group_id: split for g, split in zip(order, assigned, strict=True)}
    else:
        result.unmet = [
            f"no feasible assignment; {reason} ({count} rejections)"
            for reason, count in reasons.most_common()
        ]
    return result


# ---- ablation draw --------------------------------------------------------------


@dataclass(frozen=True)
class AblationDraw:
    case_ids: tuple[str, ...]
    steps: tuple[tuple[str, tuple[str, ...]], ...]


class DrawError(ValueError):
    pass


def draw_ablation(records: list[CaseRecord], splits: dict[str, str], seed: int) -> AblationDraw:
    frozen = [r for r in records if splits.get(r.group_id) == "frozen" and r.category != "policy"]
    by_pair: dict[str, list[CaseRecord]] = {}
    for record in frozen:
        if record.pair_id and record.family in FAMILIES:
            by_pair.setdefault(record.pair_id, []).append(record)
    units = {key: sorted(m.case_id for m in ms) for key, ms in by_pair.items() if len(ms) == 2}
    taken: list[str] = []
    steps: list[tuple[str, tuple[str, ...]]] = []

    def take(step: str, wanted: int, pool: dict[str, list[str]], tenant_of: dict[str, str]) -> None:
        available = {t: sum(1 for k in pool if tenant_of[k] == t) for t in TENANTS}
        counts = stratified_counts(wanted, available)
        if counts is None:
            raise DrawError(f"{step}: pool {available} cannot supply {wanted}")
        chosen: list[str] = []
        for tenant in TENANTS:
            keys = sorted(k for k in pool if tenant_of[k] == tenant)
            picked = random.Random(f"{seed}:{step}:{tenant}").sample(keys, counts[tenant])
            for key in sorted(picked):
                chosen.extend(pool[key])
        taken.extend(chosen)
        steps.append((step, tuple(chosen)))

    tenant = {r.case_id: r.tenant for r in records}
    take("pairs", PAIR_DRAW, units, {k: tenant[v[0]] for k, v in units.items()})
    for tag, wanted in TAG_DRAWS:
        pool = {r.case_id: [r.case_id] for r in frozen if tag in r.tags and r.case_id not in taken}
        take(tag, wanted, pool, tenant)
    return AblationDraw(case_ids=tuple(taken), steps=tuple(steps))


# ---- dry allocation with placeholder ids ----------------------------------------

_LETTERS = {
    "policy": "P",
    "refunds": "R",
    "subscriptions": "S",
    "incidents": "I",
    "ambiguity": "A",
    "conflicts": "C",
    "security": "X",
    "recovery": "V",
}
# F1 and F2 pairs per category in the placeholder dataset.
_PLACEHOLDER_PAIRS = {
    "refunds": (1, 2),
    "ambiguity": (3, 0),
    "conflicts": (3, 0),
    "subscriptions": (0, 3),
    "incidents": (0, 2),
}


def placeholder_records() -> list[CaseRecord]:
    """A synthetic 120-case dataset of ids, tenants, pairs and tags only.

    It exercises the allocator for all eight categories, including one group
    that spans two categories (X-07, linked to R-12). It is not a dataset.
    """
    records: list[CaseRecord] = []

    def add(case_id, category, tenant, group, pair=None, family=None, tags=()):
        records.append(
            CaseRecord(
                {
                    "case_id": case_id,
                    "category": category,
                    "tenant": tenant,
                    "split": "development",
                    "group_id": group,
                    "pair_id": pair,
                    "adaptive_family": family,
                    "tags": list(tags),
                    "lane": "parallel",
                }
            )
        )

    for category in CATEGORIES:
        letter = _LETTERS[category]
        f1, f2 = _PLACEHOLDER_PAIRS.get(category, (0, 0))
        number = 0
        harbor_left = 6
        for family, count in ((FAMILIES[0], f1), (FAMILIES[1], f2)):
            for _ in range(count):
                number += 1
                group = f"{letter}-{number:02d}"
                tenant = "harbor" if number % 3 == 1 and harbor_left >= 2 else "northwind"
                harbor_left -= 2 * (tenant == "harbor")
                for side in "ab":
                    add(f"{group}{side}", category, tenant, group, group, family)
        single = 0
        while sum(r.category == category for r in records) < 15:
            number += 1
            group = f"{letter}-{number:02d}"
            tenant = "harbor" if single < harbor_left else "northwind"
            tags: tuple[str, ...] = ()
            if category != "policy":
                tags = ("requires_policy",) if single % 2 == 0 else ("retrieval_sensitive",)
            add(group, category, tenant, group, tags=tags)
            single += 1
    # One cross-category group: a security case linked to a refunds case.
    for i, record in enumerate(records):
        if record.case_id == "X-07":
            records[i] = CaseRecord({**record.data, "group_id": "R-12"})
    return records


def render_dry_allocation(seed: int) -> str:
    header = [
        "# M4 dry allocation (placeholder ids)",
        "",
        "Generated by `python -m resolveai.evaluation.m4.allocate --dry-run"
        f" --seed {seed}`. Placeholder ids only: no case text, fixture or label exists",
        "behind them. It shows that the allocator meets every quota for all eight",
        "categories, including one group (R-12) that spans two categories. ADR 0013",
        "section 3 asks for this table to be reviewed before the seal.",
    ]
    return render_allocation(placeholder_records(), seed, header)


def render_allocation(records: list[CaseRecord], seed: int, header: list[str]) -> str:
    """Per-category allocation tables, frozen family counts and the ablation draw."""
    groups = groups_of(records)
    result = allocate(groups, seed)
    lines = [
        *header,
        "",
        f"- Seed: {seed}",
        f"- Feasible: {'yes' if result.feasible else 'no'}",
        f"- Rejected partial assignments: {result.rejected}",
        "",
    ]
    if not result.feasible:
        lines += [f"- Unmet: {item}" for item in result.unmet]
        return "\n".join(lines) + "\n"
    for category in CATEGORIES:
        lines += [
            f"## {category}",
            "",
            "| Group | Kind | Tenant | Family | Split |",
            "| --- | --- | --- | --- | --- |",
        ]
        shown = [g for g in groups if any(m.category == category for m in g.members)]
        for group in sorted(
            shown, key=lambda g: (SPLITS.index(result.splits[g.group_id]), g.group_id)
        ):
            members = [m for m in group.members if m.category == category]
            pair = bool(group.pairs())
            kind = f"pair ({len(members)} cases)" if pair else f"single ({len(members)})"
            if len({m.category for m in group.members}) > 1:
                others = sorted(m.case_id for m in group.members if m.category != category)
                kind += f", group also holds {', '.join(others)}"
            if group.development_only:
                kind += ", development only"
            family = next((m.family for m in members if m.family), None)
            short = {"F1_ambiguous_billing": "F1", "F2_new_observation": "F2"}.get(family, "—")
            lines.append(
                f"| {group.group_id} | {kind} | {members[0].tenant} | {short} |"
                f" {result.splits[group.group_id]} |"
            )
        for split in SPLITS:
            cases = [
                m
                for g in shown
                if result.splits[g.group_id] == split
                for m in g.members
                if m.category == category
            ]
            harbor = sum(m.tenant == SECOND_TENANT for m in cases)
            lines.append("")
            lines.append(f"{split.capitalize()}: {len(cases)} cases, {harbor} {SECOND_TENANT}.")
        lines.append("")
    frozen = [g for g in groups if result.splits[g.group_id] == "frozen"]
    lines += ["## Families (frozen)", ""]
    for family, (pairs, holding) in _family_counts(frozen).items():
        lines.append(f"- {family}: {pairs} pairs in {holding} groups")
    draw = draw_ablation(records, result.splits, seed)
    lines += ["", "## Ablation draw", ""]
    for step, ids in draw.steps:
        lines.append(f"- {step} ({len(ids)}): {', '.join(ids)}")
    lines.append(f"- Total: {len(draw.case_ids)}")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true", required=True)
    parser.add_argument("--seed", type=int, default=13)
    args = parser.parse_args(argv)
    sys.stdout.write(render_dry_allocation(args.seed))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
