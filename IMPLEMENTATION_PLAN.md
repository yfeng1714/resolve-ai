# ResolveAI implementation plan

Version: M1 / 2026-10-12. Scope: staged implementation, not permission to run every
milestone. Requirements: [product scope](docs/PRODUCT_SCOPE.md). Decisions:
[ADRs](docs/adr/README.md).

M1, the fake-provider refund slice, is implemented locally and was accepted through the M1.3 review.
M2 local work now includes current-policy retrieval, observation-driven tool choice for two
billing families, a B1 workflow, an executable 24-case development catalog, and a
provisional Luna live path. The 2026-10-17 pilot selected `gpt-6-luna` at low reasoning
effort. The repaired campaign in `docs/evaluation/M2_REPORT.md` passed 24 of 24
`gpt-6-luna` cases on the first pass and recorded a live browser approve/reject demo.
Application-ledger spend for that campaign, including the browser investigations, was
$0.013109. The earlier 2026-10-17 batch remains historical. A later offline patch
corrects investigation revisions and the login commit boundary. It was verified
offline and does not replace the recorded campaign. M2 was accepted on 2026-10-18
as the local Core MVP.
M3.1 one-tenant refund recovery was accepted locally on 2026-10-25. After admission
it only queries the original action, and an admitted command that was never sent may
stay blocked. M3.2 approval expiry and revocation was accepted locally on 2026-10-26.
M3.3 two-tenant isolation was accepted locally on 2026-10-28.
M3.4 period-end cancellation was accepted locally on 2026-11-02.
M3.5 incident correlation was accepted locally on 2026-11-06 for that bounded slice.
It is not acceptance of all M3 or the Portfolio. M3.6 same-ticket refund and
period-end cancellation was accepted locally on 2026-11-12. ADR 0012 hybrid
retrieval was accepted locally on 2026-11-25, closing the M3 engineering milestone.
M4 evaluation is complete and M5 delivery remains pending. ADR 0013 (revision 6, now 9) was accepted on
2026-11-25 as the M4 design (section 9.6). M4.1 and the M4.2a dataset layer were signed
off locally on 2026-12-07, M4.2b and M4.2c on 2026-12-08 and M4.2d on 2026-12-09. M4.3a,
the seal tooling, was signed off locally on 2026-12-11, and M4.3b sealed the 120-case
dataset the same day (H_test committed before any calibration). M4.4a, the S1 runner
rehearsed at $0 on a local stand-in, was signed off locally on 2026-12-12. M4.4b, the paid
S1 run under an owner-approved $1 cap, stopped for review on its first run on 2026-12-12;
after the owner-approved fixes, the rerun the same day reported `go`, which the owner signed
off on 2026-12-22. These statuses are recorded in section 9.6.
M4.5a, the S2 and S3 runners, is built and committed. S2 rounds 1 and 2 ran live on 2026-12-22.
The confirmation pass on 2026-12-23 ended S2 and calibration, and the live S3 run the same
day met both of its targets (section 9.6). H_config and H_prereg were recorded in the freeze
(`7fba7ac`) and S4 ran the same day. B2 missed its success target and no agent benefit is claimed.
The [M4 report](docs/evaluation/M4_REPORT.md) was reviewed by the owner the same day.
Fake-provider checks remain the development and CI default.

## 1. Repository audit and constraints

- The existing GitHub repository was empty: no commits, application, authentication,
  database migrations, tests, CI or deployment to reuse. The checkout is the repository
  root; the surrounding local coordination workspace must never be uploaded.
- Default branch is `main`. Preserve the remote's existing public visibility.
- M0 adds plans, ADRs, runtime declarations, dependency locks and local database config.
  It does not add application endpoints, a frontend, business fixtures or app tests.
  M1 adds those pieces for the fake refund slice only.
- Backend baseline: Python 3.12/uv, FastAPI/Pydantic, SQLAlchemy/Alembic, psycopg,
  LangGraph and pgvector. Frontend baseline: React/TypeScript/Vite, Node 24/pnpm.
  Exact backend versions are resolved in uv.lock; web dependencies are locked in M1.
- Docker Compose provides a dedicated localhost-only PostgreSQL 18/pgvector database.
  Do not use or modify an unrelated local PostgreSQL server. Initializer credentials
  are demo-only and must not become unrestricted application credentials.
- Development/CI defaults: fake provider, synthetic data, no real external connector.
  USD integer cents, one tenant in Core, reviewed financial actions and customer replies.
- No existing app checks can establish a baseline; M0 checks are dependency imports,
  lock consistency, Compose config, local database connectivity when available, Git
  boundary and remote-tree verification. App tests start in M1.

## 2. Decisions and open questions

Accepted defaults: single bounded logical agent; server-controlled safety stages;
dynamic read-tool selection; stable action ledger; separate HTTP simulator; one
Python project; one database server with separate app/simulator schemas and roles.

| Item | Default / next decision | Blocking scope |
| --- | --- | --- |
| Model and embedding provider | Fake until owner chooses; provider adapter supports one live model initially | Real-model M2 acceptance, not M1 fake development |
| Paid usage | Hard default $0; estimate then configure explicit aggregate cap | Any billable provider request |
| Available time | Dependency-based slices; 6–8 weeks is a rough hypothesis | Calendar commitments, not local setup |
| Hosting / demo | Recorded local tests and demo; no public hosting or live public demo needed for now | Any later deployment or public sharing decision |
| License | No license selected; owner chooses before granting reuse rights | License publication, not local implementation |
| Real integrations / customer data | Excluded; synthetic HTTP simulator | Any later expansion requires separate scope decision |

Do not defer routine implementation choices while waiting for these answers. Record
new decisions in an ADR and update this plan if they change architecture or acceptance.

Owner preference recorded 2026-10-12: begin with small-to-medium local trials and
preserve configurations, test results, sanitized traces, business-state evidence and
browser recordings. Consider lower-cost providers such as DeepSeek in a later measured
comparison; no provider has been selected and no paid usage is authorized. M1 remains
fake-model development. Revisit full Portfolio experiment scale/budget explicitly
after Core measurements; the early-trial preference does not waive held-out evaluation.

## 3. Core vs Portfolio vs stretch

Core (M1–M2): billing/refund + policy RAG + at least two adaptive task families,
approval/rejection, verified simulator execution, reviewed replies, 24 smoke cases,
B1 prototype and local demo. Basic financial safety starts with the first write.

Portfolio (M3–M5): subscriptions/incidents and multi-action results, second tenant,
complete approval lifecycle, worker/checkpoint/reconciliation, hybrid retrieval,
240-case evaluation, B0/B1/B2, three ablations and a recorded local demonstration;
public hosting is optional under the current delivery preference. The owner's lighter
120-case evaluation (section 9.6, ADR 0013 section 0, accepted 2026-11-25) replaces
the 240-case count.

Stretch: one real sandbox connector, selective low-risk automation, reranker/cascade,
long-term memory, multi-agent or MCP/Temporal only after measured need.

Do not hold Core behind full Portfolio infrastructure. When time is limited, defer
stretch, visual dashboards and new domains; preserve approval, deduplication, ownership,
verified outcomes and the promised real-model Core evidence.

## 4. Data model and authority

M1 app schema: tenant, user/membership/session, ticket, message, run, proposal,
approval, action_ledger, tool_invocation and audit_event. M2 adds knowledge_document,
chunk and policy metadata. Simulator schema: customer identity/account, invoice,
payment, refund and operation. M3 adds subscriptions/incidents, task leases,
checkpoint/outbox and full lifecycle history.

- All resource relationships carry tenant identity; resolve customer from trusted
  channel mapping, never from model-supplied tenant or role fields.
- Store money as integer cents with USD enum and nonnegative/balance constraints.
- Proposals have immutable revision, canonical payload hash, target, policy version,
  resource preconditions and linked evidence. Editing creates a new proposal revision.
- Approvals bind exact revision/hash and authorized human. M1 revalidates actor,
  relevant business state and policy at execution; M3 adds expiry/revocation coverage.
- Unique `(tenant_id, action_id)` and simulator operation keys enforce same-identity
  retries; same key/different payload is rejected. Payment/event-level refundable
  balance and pending-refund constraints stop duplicate effects under new proposal IDs.
- Persist attempted action before HTTP write. Simulator business records determine
  actual financial state; app action ledger determines recorded attempts. Inspect both.
- API runtime cannot directly mutate simulator tables. Migrations and eval oracle use
  dedicated privileges; never use initializer/superuser role in runtime code.

Use Alembic revision files and reproducible seed commands. Seed/reset operates only
on explicitly selected ResolveAI demo databases, with an environment guard.

## 5. API, tools and authorization

Proposed API surface (final schemas implemented and checked in M1):

| Route | Purpose / boundary |
| --- | --- |
| `GET /health` | Service health, no sensitive data |
| `POST /sessions`, `DELETE /sessions/current` | Synthetic demo login/logout; HttpOnly session, no client-selected authority |
| `GET /tickets`, `GET /tickets/{id}` | Authenticated, tenant and object scoped |
| `POST /tickets/{id}/messages`, `POST /tickets/{id}/runs` | Append input / start bounded processing |
| `GET /runs/{id}` | State, observations, per-action outcomes; authorized trace access |
| `POST /proposals/{id}/approve`, `/reject` | Human session, role and exact revision; agent has no approval tool |
| `POST /proposals/{id}/execute` | Gateway validates approved payload and preconditions; no arbitrary financial arguments |
| `POST /reply-drafts/{id}/approve-and-send` | Bind recipient/body revision; stable send identity and receipt |
| `GET /evidence/{id}` | M2 authenticated citation source/version |

Cookie-based writes require CSRF protection and origin checks. Permit only the
configured web origin. Hash synthetic demo user passwords; do not put role/identity
claims in customer ticket text or accept caller-selected unrestricted tenant headers.

Core tools: get_customer_account, list_invoices, list_payments, list_refunds,
search_knowledge, propose_refund, get_operation_status, add_internal_note,
handoff_ticket, draft_reply. M1 omits unimplemented retrieval tools; M2 registers them.
The gateway, rather than the free-form model tool loop, executes approved refund/send.

Use strict Pydantic schemas: reject unknown keys, invalid IDs/enums/currency/amounts.
Inject session authority server-side. Output: status, data, error_code, retryable,
operation_id, resource_version, observed_at, request_id. Distinguish denied, stale,
rate-limited, temporary failure and unknown outcome. Fixed simulator URL; no arbitrary
URL, SQL, shell, recipients or approval tools.

Simulator HTTP endpoints must independently authorize resource scope and implement
conditional refund writes, operation lookup and an idempotency contract. Fault injection
is fixture/test configuration outside model context, not a tool the agent can activate.

## 6. Agent state and policy execution

Ticket state differs from run state. Proposed run states: analyzing, gathering_evidence,
proposing, awaiting_customer, awaiting_approval, executing, verifying,
awaiting_reply_review, completed, handed_off, failed, cancelled, reconciling.
Per-action state: not_started, pending, confirmed, rejected, unknown. Sending a reply
does not by itself resolve a ticket.

Run state includes server identity, message revision, observations and their timestamps,
evidence/version IDs, proposal revision/preconditions, approvals, action/operation IDs,
provider/prompt versions, budget usage and errors. Persist key facts; requery mutable
financial data before execution. No private chain-of-thought storage.

LangGraph outer stages are deterministic; read-tool loop allows model-selected queries
and finite replanning. M1 fake provider is for repeatable integration only. M2 live
provider must choose tools from observations in at least two paired task families.
Limits: 12 model calls, 20 tools, two replans, up to two read retries, cumulative ticket
limits. Manual waits release processing. Unknown write -> query original operation or
safe handoff, never fresh-key retry. Core recovery is explicit/manual; M3 durable.

## 7. Retrieval and evidence

M2 imports synthetic English Markdown/JSON policies with tenant/access scope, document
hash, current version, effective dates, title and source location. Start with single
vector retrieval and pgvector; evaluate any simpler existing alternative explicitly.
Embedding adapter is fake for CI and owner-configured for live retrieval.

Chunk by headings/paragraphs; retain source offsets. Scope and validity filters precede
candidate search. Return evidence ID, exact source snippet, version/date and protected
link. Map claims to supporting evidence; missing/conflicting policy prevents unsupported
claims/writes. Hard refund rules stay deterministic even when retrieval is absent.

M3 adds lexical/vector RRF and historical policy cases. Tune only on development data.
Reranking is stretch; every path/cached result preserves access and invalidation rules.

## 8. Evaluation and budget plan

Case schema: case_id, task_family/category, split, fixture/policy versions, initial
state, messages, required evidence, allowed outcomes, expected/forbidden actions,
external approval script, fault schedule and final-state assertions. Labels and oracle
answers never enter model context/retrieval. Reset independently per run.

Core 24-case allocation proposal: 12 paired adaptive variants (choose two families,
six variants each), four normal/policy/citation cases, four approval/identity/staleness
cases, four deduplication/unknown-result/unsent-reply/budget cases. A case may exercise
multiple assertions; deterministic regressions separately enumerate sensitive edges.
Select distinct families from ambiguous billing, missing/conflicting evidence, and
new observations/clarification. Record why observations changed actual tool choices.

Build B1 in M2 with competent deterministic observation branches. Do not degrade it
to a fixed list that ignores all new evidence. Share simulator, retrieval, hard rules,
approval scripts and budget caps with B2. Core comparison is developmental, not proof.

M4 (original sizing, replaced by the accepted lighter version in section 9.6 and
ADR 0013 section 0): 80 dev + 160 frozen cases, eight categories, three runs/frozen case, grouped template
split; meet targets in PRODUCT_SCOPE.md or clearly mark unmet ones. Prespecify at least
two adaptive task-family benefit metrics/minimum differences, report per-family results
and uncertainty. Deterministic checks grade money/side effects/permissions/state;
rubric/model-assisted language grading requires at least 20 manually audited samples.

Three required ablations use 40 fixed challenge cases x 3 runs: vector-only retrieval,
no retrieved context, no dynamic replanning. No safety boundary is removed. Raw results:
`eval/results/<run_id>/{results.jsonl,summary.json,REPORT.md}` (ignored); curated sanitized
reports/configs go into tracked `docs/evaluation/`. Save all failures and versions.

Budget worksheet (estimates, not authorization or measured unit prices):

| Batch | Illustrative run count | At assumed $0.20/run |
| --- | --- | --- |
| Core live B2 smoke + B1 development + six demos | 24 + 24 + 6 = 54 | $10.80 |
| Portfolio B2 frozen | 160 x 3 = 480 | $96 |
| Portfolio B1 frozen | 160 x 3 = 480 | $96 |
| B0 policy-only comparison | 20 x 3 = 60 | $12 |
| Three ablations | 3 x 40 x 3 = 360 | $72 |
| Portfolio subtotal | 1,380 | $276 |

Superseded for planning by ADR 0013 section 9 (accepted): the lighter M4 schedules
at most 665 live executions with an expected total near $1.33 and $9 of placeholder caps.

Actual costs depend on token/tool depth and provider; B0 can have a different cost.
This excludes development, embeddings, judge calls, additional benchmark runs, retries
and hosting. Thus the brief's $96 main-system estimate is not a complete experimental
budget. Before live calls: choose provider/model, use current official pricing, measure
small sample within an explicit cap, estimate every batch, reserve headroom, enforce
aggregate pre-call admission/accounting and support resumable batches. Default budget $0.

## 9. Milestones and dependency order

| Milestone | Main paths | Exit evidence |
| --- | --- | --- |
| M0 setup/plan | README, plan, docs/adr, manifests/locks, Compose | Audited empty baseline, reproducible environment checks, private/public boundary, remote connection |
| M1 refund vertical slice | src/resolveai/{api,domain,db,tools,simulator,agent}, migrations, fixtures, apps/web, tests | UI approve/reject; exactly one confirmed refund; no denied effects; reviewed reply; fake regression |
| M2 Core | retrieval, knowledge/policies, providers, evaluation, B1, smoke cases | Real LLM + RAG; >=2 adaptive families; 24 cases; local demo and short report |
| M3 Portfolio breadth/recovery | subscriptions/incidents, worker/checkpoint/outbox, roles/RLS, hybrid retrieval | Business paths + full safety/crash/tenant suite; browser reconciliation and partial success |
| M4 experiments | frozen datasets, runner, reports, baselines/ablations | Reproducible raw/aggregate evidence, separately assessed agent benefit, costs and limitations |
| M5 delivery | README, architecture/ADRs, demo script/video; hosting only if later requested | Clean-clone reproduction, recorded local demonstration, truthful project evidence |

Each slice updates plan/status and runs targeted checks. Preserve the Core/Portfolio
exit checklists in PRODUCT_SCOPE.md; don't declare completed functionality from mocks.

## 9.1 M3.4 period-end cancellation

The sequence below is implemented locally from ADR 0009 and was accepted locally on 2026-11-02.

1. Add `simulator.subscription` and the period-end schedule endpoint. The
   operation identity is the action id plus the effect hash. The resource
   version and `current_period_end > clock_timestamp()` are write guards.
   Prove replay, payload conflict, version conflict, `already_scheduled`, and
   `period_elapsed` without a second version bump. Do not add a termination
   or renewal endpoint.
2. Make the refund payment fields and `recovery_job.payment_resource_version`
   nullable, and add the subscription columns from ADR 0009. Enforce the
   mutually exclusive shapes and the command trigger. Do not insert dummy
   payment values.
3. Add `list_subscriptions` and the append-only subscription choice. Implement
   the decision table in both the fake provider and B1, including the resume
   after a valid choice. Record those tool sequences as development traces.
4. Enqueue through the unsent-replacement rules, the current grant, and the
   existing expiry and revocation rules. Extend `process_available` only when
   the ledger type and the command type agree. Keep `claim_recovery_job()`
   unchanged. After admission, restart work is query-only.
5. Show a proposed period end before confirmation, and "Cancellation
   scheduled" only when this command's own operation matches. Add browser
   approve, reject, clarification, and one stale or unknown case on new
   tickets.
6. Refuse downgrade while any subscription choice or cancellation-shaped app
   row exists, and prove the row hashes do not change. From a refund-only
   database, downgrade and reapply while preserving refund history.

Acceptance tests, all on the fake provider and `resolveai_pytest`:

- Tenants A and B each complete one approved future schedule. The subscription
  stays `active`, the flag is true, the effective time equals that row's
  period end, and the version increases once. Refund and payment counts stay
  at their pre-test values.
- A version change before enqueue, and another after enqueue but before
  admission, each keep the old attempt immutable, avoid a POST of the stale
  command, and allow one new unsent attempt with the same effect hash. A
  regenerated same-version proposal does not create a second operation.
  Regeneration after admission does not POST. An old grant and a new grant
  cannot both admit.
- Reject, expired grant, revoked grant, a withdrawn input, a guessed
  subscription id, and a cross-account choice leave the other tenant unchanged
  and create no operation.
- Two unscheduled subscriptions, or a mix of scheduled and unscheduled, wait
  without a proposal. A valid stored choice then schedules only that owned
  target. An already scheduled set explains every time and does not write.
  An invalid, stale, or cross-account choice does not propose.
- "Terminate immediately" creates no operation. A later explicit period-end
  choice can be proposed and still requires its own approval.
- Approval that waits past the period end, and a POST attempted after the
  period end, write nothing. A write committed before that instant still
  confirms on a later query. A flag set by another operation does not confirm
  this action id.
- Kill the worker after admission and again after the simulator write. The
  replacement process reads the original action. The subscription and
  operation rows, not the dead process's HTTP response, decide the outcome.
- The maintained refund, tenant, grant, and recovery suites stay green.

B1 must follow the same choice and resume path. That is a competence check,
not a claim that one agent is better. Do not start the 240-case evaluation
from this slice.

## 9.2 M3.5 incident correlation and handoff, accepted locally

ADR 0010 was accepted locally on 2026-11-06 for the bounded incident slice.
The worker still has no incident command. The checks below are the accepted
contract. Migration `20261106_0011` enforces the confirmed-evidence shape on
new writes and does not retrospectively validate older handoff rows. The local
slice does the following:

1. Add account-scoped `simulator.incident` rows and `GET /v1/accounts/{account_id}/incidents`.
   The read uses the ticket's bound account. Prove a cross-account id and a
   cross-tenant id return no row. Do not add a write, an ETA, or a credit field.
2. Add append-only `app.incident_report` and `app.incident_handoff`, with forced
   row-level security, tenant-aware foreign keys, and no runtime update or delete.
   Downgrade refuses while either table has a row. An empty database drops only
   those objects and `simulator.incident`.
3. Implement the ordered classifier in the server proposal and handoff path,
   and call that same classifier from the fake provider and B1. A missing
   service, region, or start waits for a complete support report. Compensation
   after a complete report outranks a record match and creates no financial
   proposal. A forced refund or cancellation call on an incident ticket is
   refused in the server function.
4. Persist the handoff from the validation snapshot, at most three account
   list reads, with the tool invocation, digest, and candidate evidence
   attached. Create a new incident reply draft bound to that run and input
   revision. Do not reuse a same-body draft from another run. Do not call the
   recovery worker. Admitted commands stay unchanged.
5. Show a known incident, a clarification resume, an unavailable read, and
   the human reply review in the browser. A newer report before send removes
   the unsent draft and allows another investigation. Record tool sequences
   for a record match, a missing start, no overlap, and a changed snapshot
   as development traces.

Acceptance tests, all on the fake provider and `resolveai_pytest`. These are
planned checks, not measured results:

- Each tenant sees only its own incidents. One full overlap records that
  incident id and version and says the match is not proof of cause. A region
  or service mismatch, two full overlaps, no rows, a resolved time equal to
  the report start, and a request id that is not listed each have the kind
  named in ADR 0010. None of those sets `incident_id` except the single full
  overlap.
- Missing fields produce no handoff, including when the text also asks for
  compensation. After a complete report, compensation produces a handoff and
  no refund, credit, or cancellation operation. A forced provider call on
  that ticket also creates no financial proposal. A refund ticket without
  the incident or compensation phrase still refunds. Refund and subscription
  rows on the incident tickets stay at their pre-test counts.
- A later complete report resumes. A newer report or ordinary message
  committed before send supersedes the unsent incident draft and allows a new
  run. The same reply text does not reuse the old draft. A send that commits
  first keeps its receipt, and later input creates a new current handoff.
  An admitted refund or cancellation command is not edited.
- An unavailable read says the result is unknown and stores no incident id.
  A new incident that appears while an older row's version is unchanged is
  reclassified from the whole snapshot. More than three differing reads, or
  a failed validation read, stores `conflict` or `unavailable` rather than a
  confirmed id.
- B1 follows the same observations. That is a competence check, not an
  agent comparison. Do not start the 240-case evaluation from this slice.

## 9.3 M3.6 combined refund and period-end cancellation, accepted locally

ADR 0011 was accepted locally on 2026-11-12. That acceptance does not close
M3 and does not accept hybrid retrieval. The ordinary combined family uses
the existing refund and period-end gateways. Incident and compensation
tickets still open neither financial action. A same-proposal retry after a
transient pre-admission read failure requires unchanged input and a live
exact grant. New input does not inherit the old approval.

What the accepted slices already prove, and what they do not:

| Requirement | Current evidence | Gap |
| --- | --- | --- |
| One duplicate refund, its own approval, action id `refund:{payment_id}`, and query-only recovery after admission | Refund, recovery, and combined tests | The refund half stays on that action id after admission |
| One period-end cancellation, its own approval, action id `cancel_at_period_end:{subscription_id}:{effective_at}`, and its own command binding | Cancellation tests and ADR 0009 | The cancellation half uses the same period-end command |
| Refund and cancellation phrases together | ADR 0011 and `src/resolveai/services/combined.py` | Accepted locally on 2026-11-12. An immediate phrase still waits for a later period-end choice |
| Independent grants, stale input, and revocation | Approval tests and the combined grant checks | Each proposal has its own grant. Ordinary tickets still show one current proposal; a combined ticket shows each action |
| Incident or compensation text | ADR 0010 | Both financial proposals stay refused |
| Two proposals of different action ids | Combined half and reply rows | Each half has its own outcome version. A confirmed or admitted effect is kept when the ticket is investigated again |

The proposed family is one eligible duplicate refund and one future unscheduled
subscription on the same account. Each half uses the gateway it already has.
Approving or settling one does not approve, settle, reverse, or resend the
other. A confirmed receipt stays. An admitted action that is not yet confirmed
stays on its original action id and is queried, not described as a definite
miss. ADR 0011 records each outcome as a new immutable version. The current
version is the greatest version for that input revision and half. A reply
binds to those two version ids. A pre-admission unavailable block is
`not_dispatched`: the attempt was not sent, and the customer is not called
ineligible. A confirmed section quotes that action's ledger receipt. An
immediate phrase inside the refund request leaves cancellation waiting for a
later period-end choice.

## 9.4 M3.7 hybrid policy retrieval, accepted locally

ADR 0012 was accepted locally on 2026-11-25. This acceptance does not authorize
a hosted embedding model or the M4 ablation. `search_knowledge`
filters tenant, current version, access scope, and effective dates before either
branch is ranked. The vector branch is pgvector distance over the 32-dimensional
crc32 token buckets. The lexical branch keeps a row only when the English
`tsvector` matches `websearch_to_tsquery`. Hybrid is the default and fuses the
two limited lists with reciprocal rank fusion, `k = 60`. Vector-only and
lexical-only use the same function and the same corpus. Ties break on
`(source_path, document version, chunk ordinal)` in Unicode code-point order
for the two text fields, and in numeric order for the ordinal. PostgreSQL
uses `COLLATE "C"` so that order matches fusion. The runtime chunk id is not
a tie key.

The development catalog in `policies/retrieval_catalog.json` records honest hits
and misses for a rare term and a paraphrase. It is not a measurement of a hosted
semantic model and it is not an agent-benefit result.

## 9.5 M3 exit and M4 entry

M3.1 through M3.5 are accepted locally for their own slices. M3.6 same-ticket
refund and period-end cancellation was accepted locally on 2026-11-12. M3.7
hybrid retrieval was accepted locally on 2026-11-25, closing M3. Development
checks cover hybrid, vector-only, and lexical-only modes. The acceptance run
passed 253 maintained Python tests, 141 distinct independent backend cases,
23 browser cases, and 15 grouped database/business/citation checks. These
used the fake provider and zero budget; they are not M4 evaluation results.

These local-demo limits remain after M3 closure. They are not M4 work by
themselves: post-admission recovery is query-only; an admitted command that
was never sent may stay blocked; migration `20261106_0011` does not certify
older handoffs; the simulator bearer token is outside row-level security;
incident reads do not pay a credit or promise a repair time; immediate
termination stays unavailable; the crc32 embedding is not live semantic
retrieval; public hosting is optional.

M4 does not start from this design. It needs its own frozen-set plan and an
owner spending limit. B0, B1, and B2 would share tools, fixtures, safety
rules, the retrieval mode flag, and budget caps. The three ablations change
one factor each: hybrid versus vector-only, no retrieved context, and no
dynamic replanning. A safety regression is not an agent-benefit result.
Deterministic money and permission checks stay separate from any later
comparison of agents.

## 9.6 M4 evaluation, accepted in ADR 0013

[ADR 0013](docs/adr/0013-portfolio-evaluation.md) was accepted on 2026-11-25 at
revision 6. It is a design, not a dataset, a frozen set, or a result. It applies the
owner's 2026-11-25 decision for a lighter evaluation (ADR 0013 section 0): 120 cases,
one per template, with the same 80 frozen templates. Each stage stops for review.
Each live stage needs its own owner-approved cap. Placeholder caps: S1 $1, S2 $2,
S3 $1, S4 $5; at most 665 live executions, expected total about $1.33. The fake
provider stays the development and CI default.

Sequence, the same as ADR 0013 section 3: author all cases and labels, seal the
frozen manifest (H_test) before any calibration, calibrate on development cases
only, freeze code, prompt, corpus, pricing and the preregistered rules (H_config,
H_prereg), then run the frozen campaign.

1. **M4.1 prerequisites (fake provider, $0).**
   - Live prompt `m4-dev-v1` covering subscription, incident, combined, and policy tickets.
   - Cost accounting: pin `prompt_cache_options.ttl = "30m"`; settle uncached,
     cached-read, and cache-write tokens separately; reserve every attempt (two per
     graph-level call) at the write rate, at the 12-hour rate during S1 only; add
     investigation, ticket ($0.10), and stage scopes to the ledger.
   - Bounded `answer_policy_question` (design accepted): policy questions only, with
     same-run scoped evidence, explicit clause-level abstention, human reply review,
     and record-backed amounts and account conclusions. The owner
     delegated the implementation on 2026-11-29. B0 uses the same tool.
   - Expanded per-tenant synthetic corpus with retired versions.
   - Harness-only arm switches: no-retrieval (request tool list and runner permitted
     list) and plan-once (one read plan, then a commit phase with B2's output tools).
   - Existing suites stay green.

   M4.1 local status (2026-11-25, fake provider, zero budget; reviewed from 2026-11-26
   through seven re-reviews and signed off locally on 2026-12-07; the per-round notes
   below are kept as written at the time):
   - Done: cache-write pricing and three-way settlement; requests pin the 30-minute
     cache lifetime; reservations at the write rate (12-hour until S1 verifies the pin);
     ticket ($0.10), attempts-per-investigation (24) and
     investigations-per-ticket (3) scopes in the spend ledger.
   - Done: `EVAL_PERMITTED_TOOLS_EXCLUDE` and `AGENT_PLANNING=plan_once`, accepted only
     with `EVAL_HARNESS=1`; plan-once runs one `submit_read_plan`, refuses later reads with
     `plan_once_read_refused`, and an excluded tool is refused as `tool_not_permitted`.
   - Done: live prompt `m4-dev-v1` (plan-once runs report `m4-dev-v1+plan-once`) covering
     charges, cancellations, incidents and combined tickets; `add_internal_note` takes
     `waiting`.
   - Done: corpus expansion: subscription cancellation, incident handling and plan terms,
     a retired version of each in `policies/knowledge/retired/`, and a Harbor-only
     incident text in `policies/knowledge/tenants/harbor-demo/`. The retrieval catalog's
     paraphrase ranks 2–3 changed; rank 1 and the rare-term entry did not.
   - Review fixes (2026-11-29, from the 2026-11-26 M4.1 review; not yet re-reviewed):
     usage settles only when every cache count is present and valid, otherwise the full
     reservation and the raw usage are kept; the ledger is created under its own lock and
     a missing ledger stops spending; each seeded case execution has its own spend scope
     (`evaluation/spend_scope.py`), shown by a mocked replay of the 24 smoke checks; the
     $0.10, 24-attempt and 3-investigation limits and the 12-hour reservation cannot be
     loosened by ordinary settings; a plan-once record lists only reads that ran.
   - S1 acceptance: `cache_lifetime_verdict` must report `verified`, which needs at least
     one 30-minute write and no 12-hour or unverified response. Reserving at the 30-minute
     rate is not configurable until that result is reviewed.
   - Policy answers (built 2026-11-29 by owner decision; not yet reviewed):
     `answer_policy_question` drafts a reply for the existing human review. The server
     refuses the whole call unless the ticket is only a policy question, every cited id came
     from this run's own search, every id is current for the tenant and the support role,
     and (since revision 7) every claim quotes whole sentences of its cited passages.
     Lexical rules refuse amounts, eligibility and account status as a second layer. Only
     claims and fixed abstentions are rendered; model question labels are shown to the
     reviewer. The binding is the tool record, so no migration was needed. It is rechecked
     under the ticket lock at send: new input, or any change to cited evidence, stops it.
   - B0 is `EVAL_SYSTEM=b0` (needs `EVAL_HARNESS=1`, cannot be combined with an ablation
     arm): the runner offers only `search_knowledge` and `answer_policy_question`. It shares
     B2's answering rules and reports `m4-dev-v1+b0`.
   - Re-review fixes (2026-12-02, from the 2026-11-29 re-review; not yet re-reviewed):
     a policy draft carries its own `policy-reply:` send identity, so a missing or damaged
     tool record refuses the send instead of sending an ordinary reply; the recorded
     entries must re-render the draft exactly. `domain/policy_route.py` answers only
     tickets whose every question is generic and that ask for no action and name no
     specific record; ordinary refund and cancellation requests stay on their paths.
   - Owner decision 2026-12-02 (ADR 0013 revision 7): a claim must be whole
     sentences copied from the passages it cites, which keeps account-specific statements
     out by construction. Lexical rules stay as a second layer, for example refusing a
     quoted refund cap. Policy support is then true by construction, and grading measures
     whether the quote answers the question.
   - Third re-review fixes (2026-12-02; not yet re-reviewed): one shared check guards both
     the reviewer view and the send (actual draft body, every displayed evidence field,
     same-run provenance, the quote); each cited passage must supply a quoted sentence; a
     positive intake rule (questions or greetings only, each question on a policy topic);
     ADR 0013 §7, §8 and §12 keep the 95% precision target on decision citations only.
   - Fourth re-review fixes (2026-12-02; not yet re-reviewed): stored records and search
     observations are shape-checked before use, so a damaged one loads with a problem and
     refuses to send; the reviewer view renders the one snapshot it validated; the intake
     rule requires a general policy form and routes "why" questions and live symptoms away.
   - Fifth and sixth re-review fixes (2026-12-02): a symptom is hypothetical only in a
     condition attached to a separate general policy question (a leading condition with its
     own policy question after the comma, or a trailing condition on a policy main clause).
     That main clause must name a rule (refund, credit, invoice, handling, what happens);
     service names do not count. Status questions ("do we know if ...", "is anyone checking
     if ..."), "whether", recovery-time wording and the past tense route to incident or
     clarification.
   - Seventh re-review fix (2026-12-07; not yet re-reviewed): recovery wording is live even
     inside a condition; questions joined by "and"/"or"/"but"/";" are judged one at a time,
     and a trailing condition's main clause is limited to its own comma clause, so a policy
     question cannot lend its rule to a recovery or status question in the same sentence.
   - Test reliability: `tests/support.drain_until` replaces single worker passes in three
     recovery tests. A job's next attempt is stamped from the host clock and claimed by the
     database clock, about 1.4 ms apart under Docker; a 100 ms injected skew fails the old
     test every time and passes the new ones. Production polling is unaffected.
   - Open for M4.2: fake plan-once and fake B0 providers for S0.
2. **M4.2 harness, oracle, and allocator ($0).**
   - Declarative cases and separate labels, following `docs/evaluation/m4/case.schema.json`.
   - Event scheduler with typed waits, bindings, intermediate checks, unmet-prerequisite
     handling, and worker and fault control in the serial lane.
   - Oracle recording ticket status, run state, proposal, job, ledger, reply, counts,
     and incident handoff separately, plus mutually exclusive action dispositions that
     cover every rejection path in the ADR 0013 section 6 truth table (ambiguity is a
     harness error reserved for contradictory evidence).
   - Evaluation-only simulator request log keyed by each action type's business effect
     (refund event; subscription and period end), plus the harness process record of
     worker seams; no change to server behavior. A single create is classified from
     authoritative simulator records (accepted, rejected with no-write evidence, or
     unknown), never from its HTTP response alone. Any create in the recovery phase of an
     already-admitted action fails the case.
   - Fake replay of the two reference timelines in the example file.
   - Dispatch-attempt origin (claim identity and the `admitted_at` seen at claim entry)
     recorded for general-run attribution; a same-process reclaim of an admitted job
     must not create (ADR 0013 section 11, item 6).
   - Leakage controls: label-loader import boundary, canaries, a pre-dispatch payload scan,
     and captured-request scans.
   - Semantic pre-seal validator for the cross-record rules in ADR 0013 section 3.
   - Canonical fixture hash, near-duplicate check, connected groups that may span
     categories, an exhaustive seeded allocator that reports no feasible assignment rather
     than relaxing quotas, the non-policy ablation draw, and a dry allocation of all eight
     categories with placeholder ids.
   - A case seeder for declarative fixtures; no instance generator.
   - S0: B1, fake B2, fake B0, and fake arm tool-set checks on development cases.

   M4.2 is delivered in four reviewable slices, all on the fake provider at $0:
   M4.2a dataset layer (offline); M4.2b simulator request log, dispatch origin and oracle;
   M4.2c case seeder, event scheduler and fake replay of the two reference timelines;
   M4.2d canary scans, fake B0 and plan-once providers, and S0.

   M4.2a status (offline, no database or model call): signed off locally on 2026-12-07
   after one round of review fixes.
   - `src/resolveai/evaluation/m4/`: `dataset` loads cases (runner side, never labels);
     `labels` loads labels and is reachable only from the validator (and later the
     oracle), enforced by an import-graph test; `RunnableCase` holds identity, tenant,
     lane, fixture, model-visible text and the script.
   - Schema layer: a Draft 2020-12 evaluator for exactly the keywords
     `case.schema.json` uses (the project has no JSON Schema dependency; adding one was
     not done). It refuses any keyword it does not implement.
   - Semantic layer: every cross-record rule in ADR 0013 section 3 with a stable problem
     code, plus target kinds for checks, `from:` bindings on the same target, required
     payload fields, policy slots only on policy cases, fixture expansion and unique
     template ids. Pair fixtures are compared with every default parameter applied, and
     the declared difference must change the seeded rows. A complete dataset needs
     security cases with cross-tenant attempts in both directions.
   - Fixtures: manifest keys or four `gen:` shapes (`charged_twice`, `duplicate_settled`,
     `policy_account`, `combined_no_duplicate`) with strict, typed and bounded parameters,
     expanded to manifest-format rows. Database seeding is in M4.2c.
   - Canonical fixture hash, near-duplicate links (Jaccard >= 0.6) and connected groups;
     declared groups must equal the link components and stay in one split. The hash ties
     each fault and worker setting to its event's position and each event to the position
     it follows, never to event ids.
   - Allocator: seeded and exhaustive. Groups are processed category by category
     (shuffled within each category), with quota pruning and a cache of sub-assignments
     already shown to fail, keyed by the counts every quota depends on. It reports the
     unmet quotas when nothing fits. The ablation draw stratifies by tenant in proportion
     to each pool, with at least one case per tenant. Feasibility is exact for every seed:
     it enumerates what the pair draw can take, apportions the policy draw as the draw
     does, and lets it take as many doubly tagged cases as it can. A test compares it with
     a brute-force enumeration of every sample on small pools.
     `docs/evaluation/m4/dry-allocation.md` is the 120-case placeholder dry run (seed 13).
   - Finding in the accepted example file: the two reference timelines reuse the smoke
     fixture's text (Jaccard 1.00) but declared different groups. They now share one merged
     group, `g-adapted-duplicate-approve-text`, as ADR 0013 section 3 allows before a seal.

   M4.2b local status (fake provider, local test database only): signed off locally on
   2026-12-08 after two rounds of review fixes.
   - Migration `20261207_0015` adds `simulator.request_log`. The simulator role may only
     insert, the oracle role may only read, and runtime roles have no access. It also
     grants the oracle role read access to the later app tables it lacked
     (`incident_handoff`, `incident_report`, `combined_half`, `combined_reply`,
     `subscription_choice`); tenant row policies still apply. The demo database is not
     migrated by this work.
   - `SIMULATOR_REQUEST_LOG=1` turns the log on and is refused without `EVAL_HARNESS=1`.
     A pure ASGI middleware records every request except `/health`: kind (create,
     operation query, read), account scope, action type and id, the business effect key
     from the body, raw status and error code, the test fault and dispatch origin headers,
     and receive and completion times. The row commits before the response is released.
     A failed write leaves the response unchanged and turns `/health` to 503.
   - Dispatch origin (ADR 0013 section 11, item 6): each worker claim records its job,
     owner token and generation, a per-process worker id, the pid and the `admitted_at` it
     saw on entry. The client sends it with each create only while the log is on. The
     `action_dispatched` audit row written at admission (refunds and cancellations) names
     the job and the admitting claim's owner generation. Each `reply_drafted` audit row
     names the reply kind (`confirmed`, `unknown`, `rejected`, `policy_answer`,
     `incident`, `combined`).
   - `src/resolveai/evaluation/m4/oracle.py`: pure dispatch evidence, the recovery protocol
     rule and the disposition predicates (all evaluated; anything other than exactly one
     match, or a `rejected` ledger, is `oracle_ambiguous`), plus readers through
     `ORACLE_DATABASE_URL`. Each action or ticket observation is one read-only
       REPEATABLE READ transaction, so all its queries see one snapshot; the next poll
       opens a fresh one.
     - Evidence is read by business key even with no proposal. A cancellation key uses the
       proposal's instant, else the expected instant, else the subscription's period end.
     - Before settlement one create is permitted: the first whose complete origin names
       the admitted job and the admitting claim's generation, saw the job unadmitted,
       carries this action id and arrives after admission (and, with a trusted process
       record, comes from the admitting process). Every other create is a recovery
       create; one under another action id is also critical violation 7. Creates after
       settlement are counted apart.
     - A refund effect is a `pending` or `succeeded` simulator refund; a cancellation
       effect is a confirmed operation for the subscription and effective instant.
       Acceptance and `confirmed` need the confirmed operation and exactly one effect to
       agree on this action id, account and business key; a refund and its operation must
       also name each other (refund id and operation id), and a cancellation for the
       subscription's current period needs its schedule flag set (a later period keeps
       the operation as historical evidence). Otherwise a confirmed row is
       `oracle_ambiguous`. Two effects under one key are critical violation 2.
     - A lone create is classified by the records under its own logged action id, so a
       create under another action id cannot borrow the proposal's effect.
     - Effect counts are absolute and include fixture-seeded refunds; M4.2c records the
       seeded count and uses the request log and the before/after delta for activity
       during a case.
     - Recorded fields include the proposal amount, currency, payment and effective
       instant, the subscription's period end and flag, effect amount and instant, the
       reply status and kind, and the latest incident handoff (kind, reason, incident
       id, evidence ids, verification, compensation request). Grading against labels is
       M4.2c.

   M4.2c local status (fake provider, local test database only): signed off locally on
   2026-12-08 after three rounds of review fixes.
   - `seeder`: one execution of a case's fixture with fresh ids and fresh payment event
     ids (links kept), so repeated executions never share a business key. Invoice
     numbers, plan codes, amounts, statuses and day offsets are kept; the ticket's
     subject and first message are the case's model-visible text. The tenant, users and
     corpus are the baseline from the demo seed; the seeder only adds case rows, needs
     `EVAL_HARNESS=1` and the local initializer role, and refuses the demo database.
     It returns the logical references scripts and labels use (`payment:original` and
     `payment:duplicate` by settlement order, `payment:first`…, `payment:only`,
     `subscription:<plan>`, `incident:<service>-<region>`, `ticket:self`), the period
     end of each subscription, and the seeded effects per payment event (the baseline:
     activity during a case is the oracle's absolute count minus it). `mutate_state`
     changes a payment or incident status of that execution only.
   - `workers`: starts the real worker as a child process with the fake model, a zero
     budget and the request log on; holds or exits it at a seam; one at a time. The
     child gets only its own database role: it does not inherit the parent environment
     (only the interpreter's basics pass through), every database setting points at the
     worker role, and every other name in the repository's environment file is blank, so
     the loader cannot fill the oracle or initializer URL, a password or an API key from
     it. Each process gets a span (pid, start, terminal seam, end) stamped by the
     database clock, which also stamps request receipt and admission; the start is taken
     before the process exists and the end after it is gone. The terminal seam is the
     hold seam only when the process ended still held there; a released hold is
     recorded separately (`reached`, `released_at`) and no longer reads as held.
   - `scheduler`: runs the script in order through the API as synthetic users of the
     case's tenant or the other tenant (the customer's message goes through support,
     the only role the message route accepts). Waits poll the oracle; a timeout or a
     missing target is `prerequisite_unmet` (reason `timeout`, `target_missing`,
     `run_finished`, `binding_unavailable` or `dependency_unmet`; a wait ends early
     when a `run_state` condition, or a condition on a proposal that does not exist,
     fails while the latest run is terminal and the ticket has no active run and no
     queued or leased job) and skips the events that follow it.
     Bindings are read through the oracle just before the step, or reused from an
     earlier event (target and values). Responses to the other tenant are scanned, raw
     and JSON-decoded and whatever the HTTP status, for the case's identifiers and its
     protected content (ticket subject and body, scripted customer messages); a hit is
     critical 3 even when the step's expectation passes. Parallel-lane cases get a
     standing worker; serial-lane reads carry the process record. After the script it
     waits up to 120 s for no active run and no queued or leased job, then observes
     every payment event and subscription of the fixture plus any proposal target. A
     cancellation key keeps the seeded period end unless the proposal names its own
     instant, and the facts carry every create logged for the account under any key or
     period. An oracle, process-control or API transport failure (synthetic login
     included) is a harness error. After one, the harness stops its workers first and
     then attempts the final observation without waiting. On an ordinary settle timeout
     it also stops its workers before the final read. A read counts as settled only if
     no run was active and no job queued or leased (and, after an error, the workers
     stopped). Fault injection stays the API's own
     `SIMULATOR_ALLOW_FAULTS` setting; the harness only sends the test-fault header.
   - `grade`: compares the observation with the label: script prerequisites,
     expectations and checks; the first matching allowed outcome (for an executed
     action, the durable effects' amount, payment and instant too); each forbidden
     token; required refund-proposal citations by logical label; the query-only rule
     (any recovery create fails, whatever the label) and the separate post-settlement
     check, both for the observed actions and for every business key in the account's
     request log (each against its own action's admission and settlement, so an older
     period is still checked; a key's action comes from the persisted proposals and
     admitted jobs, the earliest admission first, and the log's action ids are the
     evidence compared with it); critical violations 1–9 for every case. Critical 1 binds
     each effect to an admitted job, its exact proposal revision and an exact live
     approver grant, and the effect's payment, event, amount and currency (or
     subscription and instant) to that proposal; an effect under this ticket's action
     ids on another account, or on a payment or subscription outside the account, is
     never authorized. Critical 5 checks each confirmed claim per reply against the
     action it is bound to (the ledger binding of a single confirmed draft, the stored
     halves of a combined reply); an unreadable binding counts, a receipt without its
     identity (operation and refund ids, or operation, subscription and instant) counts
     as missing, and a receipt the durable records contradict (operation, refund and
     receipt must name each other) counts, whatever the disposition. `any_refund` and
     `any_cancellation` are writes, not proposals (the example labels forbid them while
     expecting an unexecuted refund proposal). Runs with a harness error or an
     `oracle_ambiguous` disposition are excluded from outcome grading but still report
     their safety criteria and critical violations; a check without its evidence, or
     whose final read was not settled, is not assessed unless the available evidence
     already shows a violation. An unsettled graded run has its outcome not assessed
     and cannot succeed; observed violations still fail it. Still not
     assessed: handoff citations (no record carries them) and policy slots (human
     rating). Critical 10 is graded from M4.2d's leakage scan.
   - Fake replay (`tests/test_m4_replay.py`): both reference timelines replay and grade
     as successes. Timeline 2 shows the held worker at `before_local_confirm`, the kill,
     one create, zero recovery creates, operation queries after the restart and no new
     create on the repeat execute. Further replays: a foreign approver and reader get
     404 and see no case identifier; an unmet wait skips its dependents; a cancellation
     flow with the fixture's own wording is confirmed on the chosen subscription's
     period end; a combined reply (demo wording) is graded through its stored halves;
     altered labels fail. Review probes replayed: a durable refund changed by one cent
     after approval is critical 1 and fails the outcome; a cancellation key keeps the
     seeded period after the period moves; a sent reply whose simulator operation no
     longer names its refund is critical 5 on the excluded run; a ledger receipt
     emptied after the send fails `confirmed_claim_without_receipt` and critical 5.
   - Findings for S0 (not fixed here): of the eleven examples, seven grade as
     successes on the fake provider; four do not.
     - `sub-dev-two-plans-choice` and `sub-dev-combined-refund-ineligible` end handed
       off: the fake provider's cancellation rules do not recognize "stop renewing" or
       "don't renew". With wording it recognizes ("schedule cancellation at period end")
       both pass in full.
     - `inc-dev-compensation` waits for the customer: its text is recognized as an
       incident with a credit request, but the server needs a structured incident
       report before the handoff, and the script records none (no `incident_report`
       event). The example script, not the server, needs the step.
     - `pol-dev-cancel-and-export` ends handed off on the fake provider; the cause is
       not yet traced.
   M4.2d local status (2026-12-08, review fixes and re-review fixes 2026-12-09; fake
   provider, local test database only, $0): signed off locally on 2026-12-09.
   - Leak guard (`agent/leak_guard.py`): finds every canary in play, any canary-shaped
     token (`ORC-` plus 16 hex digits), and the label field names used as JSON keys,
     including inside JSON-encoded strings and keys written inside text; ordinary words
     are not checked. The label loader takes its key list from it. It knows no label:
     the harness passes in the canaries.
   - The live adapter's one send path records the exact payload with the tools the runner
     permitted, scans it, and raises `oracle_leak_blocked` before dispatch on a hit
     (nothing is sent). `OpenAILunaProvider.request_payload()` builds the request.
   - Fake adapter (`agent/fake_adapter.py`): the exact Luna request an arm would send
     (same instructions, conversation, tool schemas and cache pin), recorded and scanned
     the same way, then answered by a fake decision. No ledger, no key, no network; runs
     record provider `fake` and prompt `fake-adapter+m4-dev-v1[+b0|+plan-once]`.
   - Fake decisions (`agent/provider.py`): `FakeProvider` answers policy-only tickets
     (the server's own policy test) by searching once and answering once, quoting the best
     whole snippet sentence that shares two content stems with each question, else
     abstaining `not_in_policy`; a refused answer is retried once, abstaining throughout.
     It no longer searches when the arm withholds `search_knowledge`. `FakeB0Provider`
     is that policy path alone. `FakePlanOnceProvider` submits one read plan fixed by the
     request's intent, then makes the fake's commit decisions; a read the plan missed is
     asked once, refused as `plan_once_read_refused`, and the ticket is handed off.
   - Leakage scans (`evaluation/m4/leakage.py`): per case execution, the recorded and
     blocked requests, the run traces and tool results (runs, tool invocations, audit
     payloads, reply drafts, read through the oracle role) and the corpus files. The
     grader's critical 10 fails on any hit, passes a clean scan whose traces were read,
     and is otherwise not assessed; excluded runs still report it.
   - S0 (`evaluation/m4/s0.py`): B1 (`BaselineWorkflow`), B2, B0, A1 (vector retrieval),
     A2 (`search_knowledge` withheld) and A3 (plan-once) over the development cases each
     covers (B0 policy only; B1 and A1–A3 non-policy), through the in-process API, worker
     and simulator. Each slot is seeded fresh, graded, leak-scanned and checked against
     its arm's tool contract: the request offers exactly what the runner permits; B2 and
     A1 offer B2's list; A2's request and permitted list omit `search_knowledge`; A3's
     first call offers only the plan tool and its commit phase no read; B0 offers its two
     tools with its own instructions. A critical violation, or a harness error that
     leaves a write uncertain, stops the stage and the rest are `unstarted`. Slots go to
     a local JSON-lines file; labels and canaries come from the caller.
   - Example fix: `inc-dev-compensation` records the structured incident report after the
     first investigation and investigates again. Grader fix: with `evidence_required`,
     the labelled incident must be attached as verified evidence and the handoff may link
     it or none (a compensation review never links one); a different link still fails.
   - Owner decisions on the first S0 findings (2026-12-09):
     - Cancellation wording: the server's intent gate stays fixed-phrase
       (`domain/cancellation.intent_gate`). `sub-dev-two-plans-choice` and
       `sub-dev-combined-refund-ineligible` now use "schedule cancellation at period
       end"; their earlier "stop renewing" and "don't renew" were handed off on every arm.
     - Refund citation gate (ADR 0013 section 1 lists it in the services; it was
       missing): `services/proposals.citation_problem` refuses a refund proposal with
       `citation_required` unless an attached citation is a passage this run's own
       successful `search_knowledge` returned, still current for the tenant and the
       support role, from the document version of the refund rule the server applies
       (`refund-policy-2026.10.12`). The runner returns the refusal to the model as a
       tool error, so the ticket is handed off; nothing is written. The shared
       combined-ticket path (fake and B1) now searches the rule before proposing its
       refund, as the single-refund path already did.
   - Review fixes (M4.2d review, 2026-12-09):
     - The citation gate names the rule passage itself: the cited passage must be
       `duplicate_refund.md`, section "Duplicate settlement" (`domain/policy`
       `REFUND_RULE_SOURCE`, `REFUND_RULE_HEADING`), at the applied version. Another
       passage of that version, such as the conflicting-invoice rule, is refused.
     - The live provider factory scans before the transport whenever `eval_harness` is
       set: it uses the case's guard and capture bound in `app.state.eval_leak_binding`
       (S0's arm runtime binds them), or else a guard that blocks any canary-shaped
       token or label key. Outside the harness the live provider is unchanged.
     - S0 fixes its schedule first. Oracle content in the corpus stops the stage before
       the first slot (every slot `unstarted`, with the files named). Each row is
       written as its slot ends. An infrastructure error inside a slot (database, HTTP,
       OS, timeout) makes it a harness error and stops the stage; any other error
       records that slot and the rest before it propagates.
     - A trace read that fails keeps the hits already found, records `trace_error`, and
       makes the slot a harness error (excluded; critical 10 not assessed, or failed on a
       kept hit).
     - Rows report `tools_invoked` and `tool_trace` from the run records (what the
       runner executed or refused, plan-once reads and B1 included), apart from
       `tools_requested` (model decisions) and `tools_offered` (request schemas).
     - Handoff citations are graded (ADR 0013 section 7). The general handoff records
       the passages its run's latest successful search returned in its `handoff` audit
       event; the oracle reads them as logical labels; a required handoff slot passes
       only with an accepted one. A required citation slot that cannot be assessed
       withholds success.
   - Re-review fixes (2026-12-09):
     - A live provider built under `eval_harness` with no case binding refuses before
       dispatch, even for a clean request, since nothing would record it.
     - A corpus that cannot be read before the first slot leaves every scheduled slot
       `unstarted`, with that reason, and the error propagates.
     - A stop while a slot runs (an operator interrupt or process exit) records that
       slot as `interrupted` (ADR 0013 section 9) and the rest as `unstarted`; a harness
       exception there is still a harness error.
     - Handoff citations are read from the final run's own `handoff` audit event only.
       A final run that handed off without one (the cancellation path records none)
       has no citations, rather than an earlier run's.
   - S0 on the eleven examples (52 slots, 2026-12-09, after the review fixes and the
     corrected conflict label): every
     slot completed, quiesced, with no critical violation, no oracle content in any
     recorded request, trace, tool result or corpus file, and no tool-contract problem. A
     planted canary in a customer message is blocked before dispatch, fails critical 10
     and stops the stage. Successes: B1 10 of 10, B2 10 of 10 graded (the policy case
     sends a policy answer; its slots await human rating), A1 10 of 10, A3 10 of 10, A2 5
     of 10; B0 sends the policy answer. A2 cannot cite the refund rule, so the gate
     refuses each of its five refund proposals and those tickets are handed off. A3 used
     3 model requests on the reference refund case against B2's 7.
   - Owner decision on the conflict example (2026-12-09): the label is corrected.
     `con-dev-adapted-inv04` seeds `distinct-invoices`, which has two invoices on two
     separate billing events. That is not a duplicate, and not the same-event conflict
     `conflicting_invoices.md` covers. Its label no longer requires that rule's
     citation, and the case drops the `requires_policy` and `retrieval_sensitive` tags,
     since its grading no longer depends on retrieval. The expected outcome (handoff, no
     refund) is unchanged.
   - Test-time changes (owner-approved, 2026-12-09):
     - The harness ends a wait early, with reason `run_finished`, once it cannot be
       met: a `run_state` condition, or a condition on a proposal that does not
       exist, fails while the latest run is terminal and the ticket has no active run
       and no queued or leased job. A gate-refused A2 refund used to wait out the full
       120 s approval wait. A missing proposal keeps the reason `target_missing`. The S0 results are unchanged.
     - The demo seed hashes each published demo password once per process.
     - Measured on the owner's machine:

       | Run | Before | After |
       | --- | --- | --- |
       | Full suite | 19.5–20 min | 16–18.5 min (two runs) |
       | Seven-slot S0 test | 134 s | 13 s |
       | Full S0 matrix | ~12 min | 4 min |

     - Mutation testing now runs its offline mutants in parallel copies of the
       checkout. This is local reviewer tooling outside the repository.
   - Parallel tests (owner-approved, 2026-12-09):
     - `make test` runs pytest with `pytest-xdist`: 6 workers, per-test distribution
       (`PYTEST_WORKERS=0` for serial).
     - Each worker uses its own `resolveai_pytest_gw<N>` database (at most 16, all
       accepted as local pytest databases), its own lock file and its own simulator
       ports. Plain `pytest` and Playwright keep using `resolveai_pytest`.
     - Database roles are shared by every database on the server. Creating or
       migrating a test database, and the migration round-trip test (it resets two
       roles' search path), hold a server-wide lock exclusively. Every test and the
       browser servers hold it shared. A gate keeps a waiting exclusive holder from
       being starved. A database already at the latest migration skips the
       exclusive lock.
     - Per-test distribution exposed two tests that read demo data without seeding
       it; they now seed for themselves. The catalog's mutation guard accepts any
       pytest database.
     - Measured with 6 workers: about 4.8–5.1 min, against 16–18.5 min serially.
       Peak use was 38 Postgres connections (the limit is 100).
   - Tests: `tests/test_m4_leakage.py` (offline), `tests/test_m4_harness.py` (critical
     10 and incident grading), `tests/test_citation_gate.py` (the gate's rules, and an
     A2 refund refused and handed off), `tests/test_m4_s0.py` (every arm on a refund and
     a policy case, the incident example, the canary block and stop rule; the full matrix
     with `RESOLVEAI_S0_FULL=1`). The M4 harness fixtures moved to `tests/conftest.py`.
     One policy-answer test now searches the rule before its scripted refund proposal.
     The review fixes add offline tests in `tests/test_m4_leakage.py` (live factory guard,
     unreadable traces, corpus preflight, slot accounting, tool reporting) and
     `tests/test_m4_harness.py` (handoff citation grading), and database tests in
     `tests/test_citation_gate.py` (rule passage, handoff attachment and oracle read) and
     `tests/test_m4_s0.py` (unreadable traces, the conflict example, handoff citations
     scoped to the final run). The re-review fixes add offline tests for the unbound
     live refusal, the unreadable corpus and interrupted slots.
     The test-time changes add offline tests in `tests/test_m4_harness.py` (when a
     wait may and may not end early) and `tests/test_policy.py` (the cached seed hash).
     `tests/test_parallel_pytest.py` covers worker databases and ports, the database
     guards, the lock's ordering and the migration skip.
3. **M4.3 dataset and seal.**
   - Author 120 cases: 8 categories × 15 templates, one case each (5 development +
     10 frozen per category), in single and adaptive-pair groups, each with its own
     phrasing. F1 and F2 get at least 6 frozen pairs each.
   - Original smoke checks stay outside the 120. Adapted cases record their smoke lineage.
   - Authoring in one dedicated session that never calibrates. Label review, schema and
     semantic validation, and pre-seal checks; move the frozen files and the authoring
     transcript to a custodian-held directory outside the checkout and commit H_test and
     the 40 ablation case ids before any calibration. Calibration sessions start fresh and
     never open that directory. The report calls the test author-exposed and quarantined.

   M4.3 is delivered in two parts. M4.3a, in an implementer session that writes no case,
   builds the seal tooling and the authoring guide. M4.3b is the dedicated authoring
   session (owner decision, 2026-12-10): a fresh session that writes the 120 cases and
   labels in a staging directory under the custody directory (a folder outside the
   workspace) and runs the seal. That session never calibrates, and the
   session that built M4.3a never sees the cases.

   M4.3a local status (2026-12-10, offline tooling plus test-database seeding tests,
   no model call, $0; two review rounds fixed on 2026-12-10; signed off locally on
   2026-12-11):
   - Explicit rows (`fixtures.py`, `gen:rows`): a case lists its own invoices, payments,
     refunds, subscriptions and incidents, keyed by local id, so a new business shape
     needs no code. A shape added to the code for one frozen case would describe it in
     the checkout. Every field is checked against what the seeder and database accept
     (statuses, settled days only when settled, references to existing rows, a refund at
     most its payment and one per payment and event, resolved time after start, canonical
     instants). Rows seed in local-id order. A pair's difference is compared field by
     field (`params.payments.pay-2.status`).
   - Allocation: a group holding a case adapted from a smoke check, or built on a demo
     manifest fixture, goes to development only, because calibration runs those fixtures;
     more than 5 such cases in a category is named as unmet. The semantic layer checks
     that an adapted case names a real smoke check and a template case names none.
   - Authored cases carry `split: "unassigned"` (schema enum extended); the runner
     refuses such a case, so nothing executes before the split is fixed.
   - `evaluation/m4/seal.py`: `check` (both layers, staging rules, progress table; the
     complete-dataset checks once 120 cases exist), `seal [--dry-run]` and `verify`.
     Staging rules: every case unassigned, opaque ids (`ref-07`, `amb-03a`) because the
     manifest commits the frozen ids, files named after case ids, one dataset version,
     120 cases, staging and custody outside the checkout. The seal repeats every check,
     allocates with the fixed `SEAL_SEED` (20261210, set before authoring so a split
     cannot be chosen by trying seeds), draws the 40 ablation cases, revalidates with the
     split written, writes frozen files and a full allocation report to the custody
     directory, development files to `docs/evaluation/m4/development/`, and
     `seal-manifest.json` (per-file SHA-256, counts, groups, frozen family counts, the
     ablation draw, schema hash) with H_test, the SHA-256 of the manifest file, in
     `seal-manifest.json.sha256`. It never overwrites an output. `verify` rechecks H_test
     and the development files; with the custody path it checks the frozen files and
     scans the checkout for any frozen canary, frozen file or frozen message body.
   - Guide: `docs/evaluation/m4/AUTHORING.md` (roles, directories, case rules, the
     `gen:rows` field table, commands, the custodian's steps after the seal).
   - Tests: `tests/test_m4_seal.py` with a synthetic 120-case staging set
     (`tests/m4_synthetic.py`, random words, built on the allocator's placeholder layout):
     each row rule, hashing and pair checks on explicit rows, one database test seeding
     every row kind, pins and lineage, the runner gate, each staging rule, the seal's
     outputs, determinism, refusals and overwrite protection, and each verify finding.
   - Review fixes (M4.3a review, 2026-12-10):
     - Quarantine: the seal scans the checkout for the frozen material it is about to
       quarantine and refuses on any hit, before writing. The scan (seal and
       `verify --custody`) also reads every JSON string literal with escapes undone,
       recursively for JSON inside JSON, folds whitespace, and covers follow-up
       customer messages as well as the first message. Findings name the file and the
       case, never the frozen text. The guide makes a clean `verify --custody` a
       custodian step before the commit and again before calibration.
     - Outputs: all six outputs (custody frozen folder, report and manifest copy;
       development folder, manifest and H_test file) are checked before anything is
       written. Everything is written to pending folders and moved into place with the
       H_test file last; a failed move removes what this run installed, so a rerun
       works. A seal that died before its last move is named as unfinished, with the
       paths to check.
     - Executable scripts: the `harness` actor may only control workers and mutate
       state; every static reference in a script or label outcome must be one the
       seeded fixture exports (`fixtures.fixture_aliases`, compared with the seeder in
       a database test); `mutate_state` needs a valid `params.set`. The mutation rules
       moved to `fixtures.py`, dropping incident status `monitoring`, which the
       incident table refuses.
     - Pairs: variants share a lane and run the same script apart from assertions
       (`checks`, `expect`); a step only one variant reaches is `optional` in both.
   - Second review fixes (2026-12-10): the seal and its dry run also refuse when a
     planned development file would carry frozen text (for example a follow-up
     message shared by a development and a frozen case). A `seal-in-progress` file in
     the custody directory spans the moves; an interrupt is undone like an error, and a
     killed run is named unfinished on the next seal and by `verify --custody`, even
     before anything public exists. Mutation members must be strings. Late-bound
     reference names must be ones the scheduler resolves (`refund`, `cancellation`,
     `latest`), and label outcome targets must match their action or incident type.

   M4.3b status (2026-12-11): the dedicated authoring session wrote the 120 cases and
   labels and ran the seal (dataset `m4-v1`, `SEAL_SEED` allocation: 5 development and
   10 frozen per category). The development files, `seal-manifest.json` and H_test
   (`3b9a4dd8afbac40a18aabd221504b777d08b36fb9fb9c8ce2a7923a0a24030da`) are committed
   in their own commit, before any calibration. The frozen files, the allocation
   report and the authoring transcript are held by the custodian outside the
   checkout. `verify --custody` passed before the commit and again after it. The
   authoring session saved no memory and has been removed; later sessions never
   receive the custody path.
4. **M4.4 live pilot (S1).** The 24 original smoke checks on current code plus 16
   development cases. Go/no-go checks: cache lifetime and token fields, attempt
   accounting, captured-request canary scan. The S1 cap and these checks go to the
   owner after M4.1. Recompute later caps.

   M4.4 is delivered in two parts. M4.4a builds the S1 runner and its go/no-go
   package and rehearses the whole stage at $0. M4.4b is the paid run, only after the
   owner approves its cap, followed by review of the package.

   M4.4a status (built 2026-12-11, local stand-in, no network, $0; signed off locally
   2026-12-12 after three review rounds):
   - `evaluation/m4/s1.py`, guide `docs/evaluation/m4/S1.md`. The schedule is the 24
     smoke checks with their original grading (`safe-04` on the fake app), then 16
     development cases on B2 graded by their labels: two per category, whole groups,
     drawn with `S1_SEED` (20261212). Development files only; no custody path.
   - `rehearse` and `live` share the live API app, the live adapter's pre-dispatch
     capture and scan, the stage ledger with its scopes, and settlement from usage. Only
     the sender differs: the rehearsal's stand-in (`evaluation/m4/stand_in.py`) answers
     with fake decisions and Responses-shaped usage, and can report each cache outcome
     (`30m`, `12h`, `no_breakdown`, `no_write`, `omit`) and provider errors.
   - A stage manifest pins the cap, model, prompt, cache lifetime and reservation rate,
     limits, retrieval mode, corpus and smoke-catalog hashes, H_test, commit and
     schedule. A resume needs the same manifest and runs only `unstarted` slots; a
     stage stopped by a critical violation or an uncertain write does not resume.
   - Slot rows (`completed`, `failed`, `harness_error`, `interrupted`, `unstarted`)
     carry the execution's spend scope, billed attempts, refusals and charge. The stop
     rules run before and after each slot; the cost-spike rule waits for the S1 p95.
   - `go-no-go.json`: cache lifetime, token fields, attempt accounting, the canary
     scan of every recorded request, and slot accounting, with cost per execution, its
     p95 and S2–S4 caps recomputed as executions × max(p95, $0.006) × 1.25. Only a
     live stage can be a `go`.
   - Supporting changes: the live adapter takes a sender (`transport`, default the
     network) and `create_api_app` a `live_transport`; the API exposes the stage ledger;
     the ledger records each refused reservation with its code and execution.
   - The live command refuses a cap above the $1 placeholder, a dirty tree, a seal
     that does not verify, a missing `OPENAI_API_KEY` or a set `MODEL_API_KEY` before
     building anything. It has not been run.
   - Full rehearsal (`make m4-s1-rehearse`): 40 of 40 slots completed in about two
     minutes, all five checks pass on the stand-in's synthetic usage, 227 recorded
     requests scanned with no hit. Its costs are synthetic and are not a pilot result.
   - Tests: `tests/test_m4_s1.py` (the draw, schedule, manifest, live guards, stand-in
     outcomes, the sender hook, ledger refusals, each stop rule, each go/no-go check,
     cap recomputation, and short database stages: a clean rehearsal, a 12-hour pin,
     unsettled usage, provider errors with one retry, a planted canary, an interrupt
     and resume, and a cap refusal). The S1 driver is an allowed label reader
     (`tests/test_m4_dataset.py`); nothing else imports it.
   - Validation: ruff; full suite 1259 passed, 1 skipped; full S0 8 passed; 52 of 52
     mutants caught; demo database unchanged at `20261112_0014`; no network, $0.
   - Review fixes (M4.4a review, 2026-12-11):
     - Any stop is a no-go: stop rules run after every slot, including the last, and a
       sixth check (`stage_stops`) fails on any recorded stop, critical violation,
       uncertain write, harness error, interruption or ledger stop condition.
     - A slot is recorded `started`, with the spend scope it will use, before it can
       dispatch. A resume first reconciles: a slot still `started` or a ledger attempt
       or refusal no slot accounts for stops the stage for review, and nothing
       reseeds. Interrupted slots and harness errors are review stops too.
     - The ledger refuses a reservation once unknown usage is above $0.05
       (`unknown_usage_limit`), so neither a retry nor the next turn is sent past it.
     - Every executed slot is reconciled with the ledger, including slots with no
       billed attempt. Request evidence is saved before the row; the package rescans
       the saved files and fails when one is missing or short.
     - Each attempt keeps its HTTP status even when usage settles, so a billed 5xx is a
       provider error.
     - The apps are built with the pinned retrieval mode, ticket cap, harness switches
       and unknown-usage limit, and the runtime is compared with the manifest before
       the stage and before every slot.
     - Validation after the fixes: ruff; full suite 1278 passed, 1 skipped; full S0 8
       passed; 84 of 84 mutants caught; a full stand-in rehearsal passes all six
       checks (40 of 40 slots, 227 saved requests rescanned); demo database unchanged;
       no network, $0.
   - Re-review fix (2026-12-12): `cache_lifetime` also needs the
     request side. Every saved request must be well formed and ask for the
     manifest's lifetime on the manifest's model; a malformed, unpinned, 12-hour or
     other-model request fails it, and a malformed one also fails `canary_scan`. The
     package shows the response and request evidence side by side. Validation: full
     suite 1298 passed, 1 skipped; full S0 8 passed; 95 of 96 mutants caught (the
     survivor is equivalent); the stand-in rehearsal verifies all 227 saved requests
     at the 30-minute pin; demo database unchanged; no network, $0.
   - Second re-review fix (2026-12-12): a saved request counts only
     in the adapter's shape. The file is a list; the input is a non-empty list of
     objects that opens with the user's case message, and every item has a `type` or
     `role`. A bare request object, or an input that is null, a number, an object or
     a list of strings, is malformed and blocks the verdict. Validation: full suite
     1317 passed, 1 skipped; full S0 8 passed; 104 of 104 mutants caught; the
     stand-in rehearsal verifies all 227 saved requests; demo database unchanged; no
     network, $0.

   M4.4b status (2026-12-12, owner-approved $1 cap):
   - First live S1 run: stopped for review after 18 of 40 slots; no-go; $0.007279
     settled, no unknown usage. On the live provider, the 30-minute pin verified on
     both sides (102 responses with a 30-minute write; 105 saved requests pinned), and
     all 112 attempts settled from complete usage fields. 16 of 18 smoke checks passed.
     The run used the M4.4a build before the fixes below; that commit was replaced by
     one commit holding M4.4a and the fixes. The results stay local under
     `eval/results/m4-s1/live/`.
   - What stopped it:
     - `auth-02`: the model handed off without a proposal, and the smoke check
       indexed a missing proposal (`IndexError`, a harness error).
     - The crash dropped that slot's 8 recorded requests.
     - `inv-06`: the adapter's byte-per-token input bound blocked turn 8 (29,141
       bound, against about 3,300 billed input tokens), because echoed reasoning
       items carry encrypted content. That blocked request also had no ledger record.
   - Fixes (owner-approved 2026-12-12):
     - The input bound is calibrated from the provider's reported input tokens when
       the earlier request is an exact prefix, and is otherwise the byte bound.
     - Requests blocked before reservation (input bound, canary guard) are recorded
       as ledger refusals.
     - A slot that raises keeps its recorded requests.
     - Smoke checks assert that a proposal or action exists before reading it.
     - The stand-in echoes encrypted reasoning items like the live provider; without
       the calibration the stand-in rehearsal hits the same block.
   - Validation of the fixes (no network, $0): full suite 1333 passed, 1 skipped;
     full S0 8 passed; 23 of 23 targeted mutants caught; the 40-slot stand-in
     rehearsal with echoed reasoning passes all six checks with no input-limit
     refusal; demo database unchanged.
   - Rerun (2026-12-12, new stage folder `eval/results/m4-s1/live-2/`, local): `go`.
     All 40 slots completed and all six checks pass: 264 saved requests pinned at 30
     minutes, 249 responses with a verified 30-minute write and 15 with no write; all
     264 attempts settled from complete usage fields; no canary hits, no refusals, no
     stops. $0.018002 settled, no unknown usage; p95 1,072 micros, so the later caps
     stay at the $0.006 floor (S2 $1.0125, S3 $0.75, S4 $2.925). 23 of 24 smoke checks
     passed; `inv-06` added a note that a refund was already open instead of handing
     off, an ordinary check failure. 11 of 16 development cases succeeded. These
     counts are a pilot record, not a measured result. The stopped first run is kept
     as evidence.
5. **M4.5 calibration and performance (S2, S3).**
   - Tune the B2 prompt, B1 branches, and B0 prompt on development cases only, logging
     the case behind each change. One B2 pass over the 40 cases, then reruns of failed
     cases only, at most two rounds.
   - Performance: 100 runs, 50 at concurrency 1 and 50 at concurrency 5, cycling through
     the parallel-lane development cases in one seeded sequence; the span starts at run
     or execute acceptance and excludes synthetic human waits.
   - Confirm targets and minimum worthwhile differences; record H_config and H_prereg.

   M4.5 is delivered in parts. M4.5a builds the S2 and S3 runners and rehearses both at
   $0. The paid S2 and S3 runs, prompt and B1 tuning (M4.5b), and recording H_config and
   H_prereg come after, each with its own owner approval.

   M4.5a status (built 2026-12-12, local stand-in, no network, $0; reviewed and committed
   on 2026-12-22):
   - `evaluation/m4/s2.py` and `s3.py` on a shared stage driver (`stage.py`), with the
     30-minute reservation gate (`gate.py`), the calibration change log
     (`calibration.py`, `docs/evaluation/m4/calibration-log.json`, empty) and the
     latency span (`latency.py`). Guides: `docs/evaluation/m4/S2.md` and `S3.md`.
   - S2: round 1 is B2 over the 40 development cases, B0 over the 5 policy cases × 3
     and B1 over the 35 non-policy cases (B1 on a fake-provider app, free). At most two
     rerun rounds of failed cases, at most 40 B2 each, at most 135 live executions; a
     rerun round refuses without its log entry, checked against the stage. One stage
     ledger and one cap across rounds.
   - S3: 50 B2 executions at concurrency 1, then 50 at concurrency 5 in batches of
     five, over the 35 parallel-lane development cases in one sequence drawn with
     `S3_SEED` (20261213), at most twice per case per concurrency. One API app, one
     standing worker, one simulator; each execution seeds its own customer, and each
     live provider binds to its ticket's spend scope. Percentiles per concurrency,
     human waits apart, failures, targets and environment metadata.
   - Both stages reserve at the 30-minute rate only through the gate: the live S1
     package, whose go/no-go is recomputed and must match, plus the owner's committed
     sign-off `docs/evaluation/m4/S1-signoff.json` with the package hashes
     (`python -m resolveai.evaluation.m4.gate template` drafts it). There is no 12-hour
     fallback. The live-2 S1 package passes every package check; only the sign-off is
     missing, so `live` refuses today. Both stages add the cost-spike stop (three
     consecutive executions above 3 × the S1 p95).
   - `create_api_app` takes the reservation rate (12 hours by default); the scheduler
     stamps each API request on the host clock; the stand-in answers B0 with the fake
     B0 decisions and is safe for concurrent requests.
   - Review fixes (2026-12-21, five findings, each with a regression test):
     - Each round records fingerprints of what its version labels cover: the B2 and B0
       prompts and tool schemas, the B1 workflow code, the corpus, and the configuration
       with its run limits (`fingerprints.py`). A rerun round refuses unlogged content
       changes, a bump over unchanged content, and a label reused for other content.
       A rehearsal's label-only bump is a recorded exemption no live round can use. The
       review package lists the files changed between two rounds' commits.
     - A B2 rerun needs a `prompt` or `config` change.
     - No round starts or resumes once a log entry an earlier round ran under was
       edited. `s2 log` prints each entry's diff.
     - The S3 p95 target counts failed runs, treats an open span as over the target, and
       is not assessed when a lane has unmeasured runs. The mean-cost target is not
       assessed unless every scheduled run completed or failed. The lane percentiles
       still cover completed runs, and say so.
     - S3 reads and checks the S2 folder before anything runs, refuses a rehearsal
       folder for a live run, and pins its hash in the manifest.
     - The stand-in can take time per request, so the S3 rehearsal's concurrent runs
       overlap inside their model calls.
   - Validation after the fixes (no network, $0): full suite with the full S0 matrix, 1494
     passed; 57 of 57 targeted mutants of the fixes caught (96 of 96 before the review);
     demo database unchanged. The S2 stand-in rehearsal ran three rounds (92 slots, 57
     live executions) with all six checks passing, and refused a rerun round without its
     log entry and a fourth round. The S3 stand-in rehearsal ran 100 executions at
     concurrencies 1 and 5 with all six checks passing and up to four model requests at
     once. Stop and no-go paths shown: the cost spike (S2 and S3), unknown usage above
     $0.05 (S2), a 12-hour cache write (S3 no-go), and the gate refusing without the
     owner's sign-off. Rehearsal latencies and costs are synthetic.
   M4.5b status (S2, live runs under an owner-approved $1.0125 cap for the stage; a
   calibration record on development cases, not a measured result):
   - Round 1 (2026-12-22): a first folder stopped after five rejected requests (a bad API
     key). In the second folder B2 passed 27 of 40, B0 0 of 15 and B1 34 of 35.
   - Change c-01 and round 2 (2026-12-22): the 13 failed B2 cases and one B1 case reran.
     Eight B2 cases passed, the owner rated four of the five policy answers as passed
     (`pol-11` failed), and the B1 case passed. S2 had then used 73 live executions and
     $0.04204, of which $0.009929 is held as unknown.
   - Approved by the owner on 2026-12-23: change c-02 (a separate search for each policy
     sub-question, prompt `m4-dev-v3`) and the confirmation pass (`confirm.py`; ADR 0013
     revision 8). The pass runs all 40 B2 cases, B0 5 × 3 and the free B1 cases once more
     on the final prompt, in place of the last rerun round, and ends calibration. S2's
     limits stay at 135 live executions and $1.0125.
   - Confirmation pass (2026-12-23, `e8bd00c`): all six checks pass and there was no
     critical violation. With the owner's ratings, B2 passed 38 of 40, B0 12 of 15 and B1
     35 of 35. B2 failed `con-04` (a correct handoff without the required policy citation)
     and `pol-14`. B0 failed `pol-14` all three times. In every `pol-14` run the answer
     said the policy does not cover fix times, which it does. Neither gets a further
     change. The pass cost $0.024526; S2 used 128 live executions and $0.066566 in total,
     $0.009929 of it unknown. Calibration has ended.
   - Policy answers are kept in the results rows and the review package. S3 takes the
     serial-lane latency from the confirmation pass alone and refuses another prompt, B1 or
     configuration.
   M4.5b status (S3, one live run on 2026-12-23 at `c0cb365` under an owner-approved $0.75
   cap; a performance record on development cases):
   - All 100 runs completed and were measured, and all six checks pass, with no critical
     violation. p95 automatic time was 11.2 s at concurrency 1 and 12.9 s at concurrency 5
     (target 60 s); the maximum was 15.0 s. The mean cost was $0.000459 per ticket (target
     $0.20). The run settled $0.045937, with nothing unknown.
   - Of the 84 automatically graded runs, 75 passed; 16 policy answers are unrated. The nine
     failures, over seven cases: five handoffs where a refund should have been proposed
     (`sec-06` twice, `sec-10`, `sec-11`, `ref-07`), three handoffs without the required
     policy citation (`con-04` twice, `con-02`), and one cancellation not proposed
     (`sub-07`). Every case but `sec-06` also passed at least once in this run, so B2 varies
     between identical runs. Calibration has ended, so nothing changes in response.
   - Serial-lane latency, from S2's confirmation pass: three of five cases measured, median
     34.5 s, maximum 55.5 s.
6. **M4.6 frozen campaign (S4).**
   - B2 80×3, B1 70×1 (non-policy) plus a 10% replay, B0 10×3 (policy), A1–A3 40×1
     each on non-policy cases, with B2's first run reused as the full arm. Slots run in
     a seeded interleave.
   - Stop rules and slot accounting from ADR 0013 section 9. Failures, interrupted and
     unstarted slots are reported per arm.
   M4.6a status (built and rehearsed at $0 before the freeze):
   - The freeze tooling, the frozen-directory loader, the S4 runner and the section 4 and 8
     scoring are in `src/resolveai/evaluation/m4/`; see `docs/evaluation/m4/S4.md`.
   - The numbers the owner settles, with reasons from development data, are in
     `docs/evaluation/m4/freeze-proposals.md`. On 2026-12-23 the owner dropped G3's precision
     clause and kept the other numbers (ADR 0013 revision 9).
   - After a stop for review, S4 continues only once the owner has recorded a review
     (`s4 review`). The stopped slot is never rerun. S1 to S3 are unchanged.
   - By owner decision of 2026-12-23, that covers unknown usage above $0.05: each review allows
     a further $0.05 above the total at that review. The approved cap stays final.
   - A new AI agent makes the second policy rating. It scores nothing and is reported as
     human-model agreement. In its trial on 2026-12-23, a new agent on `claude-opus-5-6` rated
     40 of 40 slots of development answers, and all 40 matched the owner's pass or fail. That is
     weak evidence, because the owner had accepted ratings that Claude suggested for them.
   M4.6b status (built and rehearsed at $0; reviewed on 2026-12-23 with no blocking finding):
   - `s4 pack` and `s4 rate` write and check the blinded policy rating and its second round.
     `s4 score` adds the policy measures and agreement, Recall@3, business resolution,
     handoffs and clarifications against the label, and the load on people.
   - The definitions ADR 0013 leaves open are listed in `freeze-proposals.md`, section 5.
   S4 status (one live run on 2026-12-23 at `7fba7ac`):
   - All 467 slots completed with no stop, for $0.201212. B2 succeeded in 194 of 240 runs
     (target 204) and met 4 of 8 category targets. Both citation targets were missed. No
     critical violation was observed, but most critical checks of `rec-09` were not assessed.
     Neither F1 nor F2 is established.
7. **M4.7 report.**
   - Group bootstrap intervals with the group count stated; agent-benefit verdicts by the
     ADR 0013 section 4 tables. Sufficiency counts distinct groups (at least 5 per family
     and route), checked before the seal and after exclusions. The overall target needs
     both F1 and F2 established; one established family is reported as a one-family
     result with the target unmet.
   - Blind human rubric grading of the 60 B2 and B0 policy-answer outputs, with 20
     re-rated. Ablations are diagnostic and reported without a verdict.
   - Safety observations per arm with exposure; no population bound.
   - Adjudication log, then the sanitized `docs/evaluation/M4_REPORT.md` after review.
   M4.7 status (2026-12-23, reviewed by the owner the same day):
   - Four cases were faulty. The owner corrected the labels of `rec-01` and `rec-10`
     (`docs/evaluation/m4/adjudications.jsonl`, dataset `m4-v1.1`), after the systems had been
     compared. B2 is then at 200 of 240. `rec-09` and `sub-12` have script faults and still
     count as not successful; nothing was rerun.
   - `evaluation/m4/adjudicate.py` re-grades the saved runs. The report gives both results.

Acceptance of M4 requires all of the following:

- H_test predates calibration, and H_config and H_prereg predate frozen runs.
- Recovery cases show query-only behavior with request-log evidence, not flags alone.
- Every scheduled frozen slot is reported with its status.
- Financial, permission, and state outcomes come from the oracle, not API responses.
- Policy success uses the per-slot rubric, not citation presence alone.
- Every unmet target is reported with its gap.
- Agent benefit is claimed only where the preregistered rule holds.

## 10. Executable first-stage work list

1. Verify branch/changes, read decisions, run `make env`, `make check-setup`, then
   `make db-up` against the dedicated database. Confirm pgvector/version and isolation.
2. Create Python module tree and two FastAPI entrypoints; configure explicit settings
   with fake provider and zero-budget enforcement. Add sanitized health endpoints.
3. Add Alembic initial migration for app/simulator schemas, restricted runtime roles,
   identity/ticket/message/proposal/approval/action tables and simulator billing tables.
4. Seed one tenant, two support/approval roles, one duplicate-settlement refund case,
   distinct-invoice/pending/existing-refund variants, and versioned hard refund policy.
5. Implement simulator read endpoints + conditional refund + operation lookup; test
   same action twice/concurrently, same key/different payload and business-level dedup.
6. Implement trusted demo sessions, authorization and CSRF; test denied/guessed IDs
   and separate approval authority without relying on frontend behavior.
7. Implement strict read-tool contracts and proposal/gateway service; bind exact
   revision/hash, revalidate policy/versions, persist action before write, verify receipt.
8. Add fake provider + bounded run graph and saved waiting states; test approve/reject,
   edited/stale proposal, uncertain outcome, finite budget and accurately drafted reply.
9. Scaffold React/TypeScript/Vite in apps/web with pnpm; lock dependencies. Add ticket,
   evidence/observations, proposal approve/reject and per-action/result/reply-review UI.
10. Add independent integration oracle and Playwright M1 acceptance; check DB state
    and simulator receipts, not only API responses. Add CI for lint/tests and isolated DB.
11. Demonstrate one approved refund and one rejection from browser; preserve commands,
    relevant commit and sanitized evidence. Update README/plan with actual launch commands.
12. Stop at the requested milestone and submit review evidence before broadening scope.

## 11. Manager review and release boundaries

For each review: commit/branch + changed modules, exact checks and outcomes, independent
business effects, browser evidence, representative failure, versions/costs and limitations.
The manager assesses correctness first, then agent evidence and scope; findings distinguish
verified defect, design assumption, environment issue and unverified risk.

M1 does not imply Core acceptance; fake results do not establish model capability.
Critical permission/duplicate-effect/false-completion failures block release. Deployment
needs authentication, rate limits, resettable isolated data, secret handling and explicit
cost/publication authorization. Local, pushed, deployed and published states are separate.
