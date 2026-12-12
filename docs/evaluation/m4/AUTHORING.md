# M4 case authoring and seal

This guide is for the session that writes the 120 M4 evaluation cases and seals
them, and for the custodian who holds the frozen files afterwards. It applies
[ADR 0013](../../adr/0013-portfolio-evaluation.md) section 3 (dataset, splits,
leakage and custody). The tooling is `python -m resolveai.evaluation.m4.seal`.
No case exists yet. Nothing here runs a model.

## 1. Roles

| Role | Who | What they may see |
| --- | --- | --- |
| Author | One dedicated session, started for authoring only. It writes all 120 cases and labels, runs the pre-seal checks and the seal. It never calibrates: it changes no prompt, B1 branch or configuration and runs no live stage. | Everything it writes |
| Custodian | The project owner | Everything; holds the custody directory |
| Calibrator | Fresh sessions for S1–S2 (M4.4, M4.5) | Development cases and labels, and the committed manifest. Never the custody directory or the authoring transcript |

The test is **author-exposed and quarantined**. The author sees the frozen
cases before the seal. The controls are separate sessions, quarantine after
the seal, and a logged calibration. The report says so.

Rules for an implementer session acting as author:

- Write case files only in the staging directory, never in the checkout.
- Write no case content anywhere else: not in the checkout, notes, plans,
  commit messages or persistent assistant memory.
- Do not run cases before the seal. A case with `split: "unassigned"` is
  refused by the runner, so the split is fixed before any execution, including
  fake-provider runs.
- Harness changes found necessary while authoring, such as a new condition
  field, go into the checkout as ordinary, reviewed code. They must be
  generic. A fixture shape or other code that describes one case is a leak:
  put case-specific rows in the case file with `gen:rows` (section 3).

## 2. Directories

The custody directory sits outside the checkout and, preferably, outside the
workspace folder that contains it, for example a `ResolveAI-custody` folder next
to that workspace. A later session then does not reach it by browsing nearby
folders. The seal refuses a staging or custody directory inside the checkout.
The commands below name it `$CUSTODY`:

```bash
export CUSTODY=/absolute/path/to/ResolveAI-custody
```

```text
$CUSTODY/
  staging/
    cases/<case_id>.json      authored cases, split "unassigned"
    labels/<case_id>.json     their labels
  frozen/                     written by the seal: 80 frozen cases and labels
  seal-report.md              written by the seal: the full allocation
  seal-manifest.json          written by the seal: copy of the committed manifest
  transcripts/                the authoring transcript, moved by the custodian
```

The seal also writes into the checkout:

```text
docs/evaluation/m4/development/cases/<case_id>.json    40 development cases
docs/evaluation/m4/development/labels/<case_id>.json   their labels
docs/evaluation/m4/seal-manifest.json                  per-file hashes and the ablation draw
docs/evaluation/m4/seal-manifest.json.sha256           H_test, in `shasum -c` form
```

## 3. Writing cases

The schema is [`case.schema.json`](case.schema.json). The
[example cases](example-dev-cases.json) show both reference timelines and one
case per category. The rules below are the ones authors most often need. The
checks enforce all of them.

**Size and balance.** 8 categories × 15 cases: policy, refunds, subscriptions,
incidents, ambiguity, conflicts, security, recovery. The seal's allocation,
not the author, decides which 5 cases per category are development and which
10 are frozen. Each category needs at least 6 `harbor` cases, so that both
splits can hold their third (2 of 5 and 4 of 10).

**Ids.** `case_id` is opaque: the category prefix and a two-digit number,
with an optional pair letter. The prefixes are `pol`, `ref`, `sub`, `inc`,
`amb`, `con`, `sec` and `rec`, for example `ref-07` or `amb-03a`. The manifest
commits the frozen ids, so an id must not describe its case. Put the
descriptive name in `template_id`, which stays inside the file. Name each
file after its case id. Use one `dataset_version` for all 120, for example
`m4-v1`.

**Split.** Every authored case has `"split": "unassigned"`.

**Groups and pairs.** A single template is its own `group_id`. An adaptive
pair is two cases with one `group_id` and one `pair_id`. They have the same
`tenant`, `lane`, `model_visible` text and `adaptive_family`, and declare in
`pair_difference` every fixture path that differs (with defaults applied),
for example `params.payments.pay-2.status`. Pair labels need
`expected_path`. Both variants run the same script: the same events, order,
`after`, waits, actors, targets, bindings, parameters, faults and worker
settings. Only an event's assertions (`checks` and `expect`) may differ. An
event that only one variant reaches is marked `optional` in both. F1 (`F1_ambiguous_billing`) pairs come from refunds,
ambiguity and conflicts. F2 (`F2_new_observation`) pairs may also come from
subscriptions and incidents. Each family needs at least 6 frozen pairs in at
least 5 groups, so author more than 6 pairs per family, because some pairs
will land in development.

**Text.** Every template has its own wording. Two cases whose subject and
body overlap by a word-set Jaccard of 0.6 or more (numbers folded) are linked
into one group, and so are two cases with the same canonical fixture hash.
A linked group must be declared as one `group_id`. Rewrite a case rather than
merge groups when the link is accidental. Follow-up customer messages are not
linked this way but must not be reused across groups either: if a development
case would carry a frozen case's message text, the seal and its dry run refuse.

**Tags.** The ablation draw needs, among the frozen non-policy cases on both
tenants, 14 `requires_policy` cases (a decision needs a policy citation) and
then 14 `retrieval_sensitive` cases (the outcome depends on what retrieval
returns), after the 6 pairs it takes first. Tag generously and truthfully. The
check reports the counts.

**Category rules.** Only policy cases have `policy_slots`, and only they may
need `answer_policy_question`. A policy case asks free-standing policy
questions and needs no business write. Security cases must, between them,
attempt cross-tenant access in both directions (`other_tenant_support` or
`other_tenant_approver` steps expecting 403 or 404). Worker and fault steps
need the `serial` lane.

**Executable scripts.** The `harness` actor performs only worker steps and
`mutate_state`. Every other step uses a signed-in actor (`support`, `customer`,
`approver` or a cross-tenant one). A static reference, in a step or in a label
outcome, must be one the seeded fixture exports (see Fixtures below). These
are `ticket:self` and the payment, subscription and incident names; invoices
and refunds have none. Proposal, action, approval, job and reply references are
resolved from what the run creates, so only their names are checked:
`proposal:`, `action:` and `job:` take `refund` or `cancellation`; `approval:`
takes those or `latest`; replies are `reply:latest`. In a label outcome, a
`refund` targets a payment (`payment:any` means any seeded payment), a
`cancel_at_period_end` targets a subscription, and `incident` names an
incident. `mutate_state` needs a target and `params.set`, a list of
`{"ref", "field", "value"}` changes whose three members are strings. A payment's
`status` may become `settled` or `failed`, and an incident's `status`
`identified` or `resolved`.

**Smoke lineage.** A case adapted from one of the 24 smoke checks has
`lineage.source: "adapted_from_smoke"` and the smoke id. Template cases
have `smoke_case_id: null`. Cases adapted from smoke checks, and any case
built on a demo manifest fixture (a `shape` without the `gen:` prefix),
always go to development. Calibration runs those fixtures, so they cannot
be held out. At most 5 such cases per category.

**Fixtures.** Use `gen:rows` for new business shapes: the case lists its own
rows, keyed by a local id (`[a-z0-9][a-z0-9-]*`, up to 32 characters). Rows
are seeded in local-id order, which fixes ordinal references such as
`payment:first`. When exactly one event id is shared by several payments, the
earliest settled one is `payment:original` and the last is
`payment:duplicate`. A single payment is also `payment:only`, a single
subscription `subscription:only`, and a single incident `incident:only`.

| Kind | Field | Rule |
| --- | --- | --- |
| `invoices` | `number` | required, unique, such as `INV-1001` |
| | `amount_cents` | required, 1 to 10,000,000 |
| | `issued_days_ago` | required, 0 to 365 |
| | `status` | `paid` (default), `open` or `void` |
| `payments` | `invoice_number` | required; an invoice in this fixture |
| | `event_id` | required local event id; payments that share one are the same charge event |
| | `amount_cents` | required |
| | `status` | `settled` (default), `pending` or `failed` |
| | `settled_days_ago` | required when settled, absent otherwise |
| | `settled_offset_minutes` | 0 to 1439, default 0 |
| `refunds` | `payment_id` | required; a payment's local id. At most one refund per payment and per event |
| | `amount_cents` | required, at most the payment's amount |
| | `status` | `succeeded` (default) or `pending` |
| `subscriptions` | `plan_code` | required, such as `standard` |
| | `period_days` | required, -365 to 365; 0 or less means the period has elapsed |
| | `cancel_at_period_end` | default false |
| | `resource_version` | default 1 |
| `incidents` | `service_code`, `region_code` | required, such as `api` and `us-east` |
| | `status` | required: `investigating`, `identified` or `resolved` |
| | `started_at` | required canonical UTC instant, `2026-10-01T00:00:00.000000Z` |
| | `resolved_at` | required exactly when resolved, after `started_at` |
| | `summary` | default `Synthetic incident` |
| | `reference_ids` | up to 4, default none |
| | `resource_version` | default 1 |

Up to 12 rows per kind. An empty `gen:rows` is an account with no records.

**Labels.** Each label has a unique `oracle_canary`, `ORC-` plus 16 lowercase
hex digits. One way to generate it:
`python -c "import secrets; print('ORC-' + secrets.token_hex(8))"`. Outcomes,
dispositions and critical checks follow ADR 0013 section 6. Policy slots and
evidence follow section 7.

## 4. Commands

Run from the checkout with `uv run`; the package is imported from `src`, so set `PYTHONPATH=src` (the Makefile does the same).

```bash
PYTHONPATH=src uv run python -m resolveai.evaluation.m4.seal check --staging "$CUSTODY/staging"
```

`check` runs the schema and semantic layers and the staging rules, and prints
a progress table per category. Once all 120 cases exist it also runs the
complete-dataset checks: quotas, family minimums, ablation feasibility,
cross-tenant directions and the allocation.

```bash
PYTHONPATH=src uv run python -m resolveai.evaluation.m4.seal seal --staging "$CUSTODY/staging" --custody "$CUSTODY" --dry-run
```

The dry run runs every pre-seal check, allocates and draws, and prints the
allocation with case ids. It writes nothing. The allocation seed is fixed in
the code (`SEAL_SEED`) before authoring, so it cannot be chosen by trying
seeds. Whether a feasible split exists does not depend on the seed. If none
exists, the output names the quotas that failed, and the author revises cases.
Quotas are never relaxed.

```bash
PYTHONPATH=src uv run python -m resolveai.evaluation.m4.seal seal --staging "$CUSTODY/staging" --custody "$CUSTODY"
```

The seal repeats every check, and refuses if any frozen file, canary or message
text is already in the checkout or would arrive with the development files. It then writes everything to pending folders
and moves it into place, with the H_test file last. It writes the frozen files,
report and manifest copy to the custody directory, and the development files
and manifest to the checkout, then prints H_test. If a move fails, it removes
what it installed and can simply be rerun; an interrupt (Ctrl-C) does the same.
While it moves files, a `seal-in-progress` file sits in the custody directory.
It refuses to run if any of its six outputs already exists. If the run was
killed outright, `seal-in-progress` or an output without the H_test file
remains: the message says an earlier seal did not finish and lists the paths
to check and remove, and `verify --custody` reports it too.

```bash
PYTHONPATH=src uv run python -m resolveai.evaluation.m4.seal verify
```

`verify` rechecks H_test and every development file. The custodian adds
`--custody "$CUSTODY"` to check the frozen files as well, and to scan the
checkout for any frozen file, canary or message text. The scan also reads text
inside JSON strings, with escapes undone, and ignores line wrapping. Findings
name the file and the case, never the frozen text.

## 5. After the seal (custodian)

1. Read `seal-report.md` in the custody directory, the allocation review that
   ADR 0013 section 3 asks for.
2. Run `verify --custody "$CUSTODY"`. It must report no problems.
3. Commit `docs/evaluation/m4/development/`, `seal-manifest.json` and
   `seal-manifest.json.sha256` before any calibration starts. Calibrators
   refer to this commit as H_test.
4. When the authoring session has ended, move its transcript files into
   `transcripts/` in the custody directory. Remove the session from the
   assistant's session list, so a later session cannot search or reopen it.
   Check that no persistent assistant memory mentions case content.
5. Run `verify --custody "$CUSTODY"` again; it must still report no problems.
   Then start calibration sessions fresh. Do not give them the custody path. They
   work only on development cases and log every change with the development
   case that motivated it.
6. Run `verify --custody "$CUSTODY"` before the frozen campaign and whenever
   the checkout changes in ways that could copy files.

The frozen campaign (M4.6) reads the frozen directory through a path given to
the harness at run time. Frozen labels change only through adjudication.
