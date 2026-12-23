# ResolveAI — Agentic Customer Operations Platform

**English** · [简体中文](README.zh-CN.md)

A local workbench for synthetic SaaS billing tickets. It investigates a ticket,
retrieves policy evidence, proposes a refund, and waits for a separate approver
before executing against a business simulator and drafting a reply.

Customers, invoices, payments, and refunds are synthetic. This is not a production
payment or customer messaging service. The default process uses a fake model and a
zero budget. A live model is a separate process and stays off unless the owner
turns it on.

The current build covers duplicate-payment refunds for two synthetic tenants
and can schedule a subscription cancellation at the current period end.
That cancellation path was accepted locally on 2026-11-02.
Incident correlation was accepted locally on 2026-11-06.
A refund and a period-end cancellation on the same ticket were accepted locally
on 2026-11-12. Hybrid policy retrieval was accepted locally on 2026-11-25,
closing M3. The M4 evaluation design (ADR 0013, 120 cases) was accepted on
2026-11-25; its fake-provider prerequisites (M4.1) and the harness dataset layer
(M4.2a) were signed off locally on 2026-12-07, and the rest of the harness (M4.2b–M4.2d)
by 2026-12-09. The case seal tooling (M4.3a, [authoring guide](docs/evaluation/m4/AUTHORING.md))
was signed off on 2026-12-11, and the 120 cases were sealed the same day: the 40
development cases and the seal manifest are committed, and the 80 frozen cases are held
outside the repository. The live pilot (S1), calibration (S2) and the performance run (S3)
have run on development cases; those are calibration figures, not evaluation results. The
frozen evaluation (S4) ran on 2026-12-23: the agent missed its success target, and no benefit over
the fixed workflow is claimed ([M4 report](docs/evaluation/M4_REPORT.md)). For the current stage, see
the [implementation plan](IMPLEMENTATION_PLAN.md). Final delivery (M5) remains pending.
The worker executes an approved refund and, after a restart, queries that same
action. A command that was admitted but never sent can remain blocked. The
simulator's shared bearer token is a local-demo limit and is not the tenant
boundary. An approver can revoke a refund grant, and a grant expires on a
development timer.

See [product scope](docs/PRODUCT_SCOPE.md), [architecture](docs/ARCHITECTURE.md),
and [decisions](docs/adr/README.md).

## Development setup

Use Python 3.12, uv, Node 24 and pnpm 11.25.0. Python dependencies are pinned in
`uv.lock` and the workbench in `pnpm-lock.yaml`. Dependency resolution is not an
application test.

```sh
make env
make check-setup
make db-up
make migrate
make seed
```

Start the local processes in separate terminals:

```sh
make simulator
make api
make worker
make web
```

Open http://127.0.0.1:5173. The sign-in screen lists the synthetic support and approver
accounts. After sign-in, the header has a language menu for English and Simplified
Chinese. New investigation notes and reply drafts use the language selected when they
are created. Customer ticket text stays in the language of the fixture. The API is
http://127.0.0.1:8000 and the simulator is http://127.0.0.1:8001. Both bind to
localhost. The workbench proxies `/api` to the API.

The database is dedicated to ResolveAI and bound to localhost port 55432. Development
credentials in compose.yaml and `.env.example` are synthetic placeholders. Migrations
create the `app` and `simulator` schemas, the vector extension, and restricted runtime
roles. The initializer role is used for migrations and seeding only.

Docker Engine must be running for `make db-up`. `make check-setup` validates
configuration and imports without starting containers. If using a different host,
inspect tool versions first; no existing PostgreSQL instance should be reset.

Copy `.env.example` to `.env` to override the documented defaults. Provider defaults
are fake and the live-model budget is zero. A non-fake provider, a model name, an API
key, or a non-zero budget prevents the default startup. Do not insert real API keys
into tracked files. `OPENAI_API_KEY` may live only in the untracked `.env`. The
default API ignores it.

```sh
make test
corepack pnpm install --frozen-lockfile
corepack pnpm --dir apps/web test:e2e
```

`make test` runs Ruff and pytest with six parallel workers (`PYTEST_WORKERS=0 make test`
runs serially). Each worker creates and uses its own `resolveai_pytest_gw<N>` database and
its own simulator ports; plain `pytest` runs serially on `resolveai_pytest`. Tests that
change the database roles, which every database on the server shares, run while no other
test runs. Playwright drives one approved refund and one rejected proposal, and creates
`resolveai_pytest` itself when that database is missing. Serial pytest and Playwright both
use that local database. Playwright serves the API on port 18080, the simulator on port
18081, and the workbench on port 15173. Run one suite at a time. The recovery-state
browser check is `corepack pnpm --dir apps/web exec playwright test -c playwright.recovery.config.ts`.
Revoke-before-admission and expired-grant renewal are
`corepack pnpm --dir apps/web exec playwright test -c playwright.lifecycle.config.ts`.
The two-tenant queue check is
`corepack pnpm --dir apps/web exec playwright test -c playwright.tenants.config.ts`.
`make seed` loads `resolveai_demo`. Run `make migrate` before seeding so the policy tables exist.

A refund amount comes from the policy and the payment record. Customer text does not
set it, and support cannot approve their own proposal. If a refund response is lost,
the original action id is queried rather than submitted again. Replies are simulated
receipts. Sending one does not close the ticket.

Licensing has not been selected. Public visibility alone does not grant an open-source
license.
