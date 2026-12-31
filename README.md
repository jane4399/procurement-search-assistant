# Procure — vessel-aware supplier sourcing

Lightweight procurement decision support, not an ERP. No inventory, PO,
accounting, email writes, or source-workbook changes.

**This repository contains synthetic data only.** Try a vessel reschedule, compare
suppliers by pack price and delivery date, then track outreach across a team.
No live accounts, files, mail, credentials, database or network settings are included.

## Quick demo

Use Python 3.12, Node.js 24 and pnpm 10 on macOS or Linux.

```sh
python3 -m venv backend/.venv
backend/.venv/bin/pip install -r backend/requirements.txt
pnpm install --frozen-lockfile
pnpm demo
```

Open [localhost:8187](http://127.0.0.1:8187/). Search for **stainless steel hex bolts**
on **Ocean Demo**, then open **Tracking → USO-CHANGE / 001** to review the impact
of an earlier cutoff. **Today's Follow-ups** lists outstanding actions. Restarting
the demo resets its temporary database. No login, model key or external data is required.
[Full walkthrough](docs/ASSISTANT.md).

## Architecture

React / TypeScript / Vite → same-origin REST → Python FastAPI / Pydantic 2 → SQLite.

The web app is a **modular monolith**. One FastAPI service owns supplier search,
tracking, feedback, vessel schedules and employee accounts. This keeps transactions
local to one database and lets a small team deploy one version of the business rules.
SQLite uses WAL, foreign keys, indexed outcomes and a versioned schema. Docker runs
the service behind a non-root Nginx reverse proxy. OpenAPI is available at `/docs`.

Search and tracking use the same server-side scoring functions. Python handles
product normalization, specification checks and supplier ranking. RapidFuzz supplies
optimal string alignment distance. See [matching and ranking](docs/ENGINEERING.md#matching-and-ranking)
for the weights, tie-breaks and migration checks. See the [assistant guide](docs/ASSISTANT.md)
for question handling and optional provider configuration.

The shared [decision brief](backend/app/decisions.py) distinguishes likely supply
from deadline fit. Open **Why this choice?** for pack math, alerts and cited cases.
**Plan & draft** never sends an email. **Email evidence → Preview a vendor reply**
works without a mailbox. See the [design review and roadmap](docs/REDESIGN.md).

An optional [C# / .NET 10 worker](docs/DOTNET_WORKER.md) imports completed mail
exports. It owns a separate SQLite job queue with SHA-256 receipts, transactional
leases and bounded retries. It calls the Python importer for extraction and business
writes. The web app can run independently of the worker.

## Development and deployment

The complete local Docker app runs at http://127.0.0.1:8080.
See [Docker instructions](deploy/README.md) for build, startup and persistence.
Docker requires individual employee login; the first administrator is created
on this Mac's loopback address. Office-only HTTPS sharing is prepared separately:
see [office deployment](docs/OFFICE_DEPLOYMENT.md) and `start-office.command`.
For an optional private network gate, see [home deployment](docs/HOME_DEPLOYMENT.md)
and `start-home.command`; it adds a Mac-side source-subnet/network-identity gate,
keeps Docker loopback-only, and reuses the same database and employee accounts.

Standalone development uses Python 3.12+, Node 24 and pnpm 10. Run these commands
from the repository root.

```sh
python3 -m venv backend/.venv
backend/.venv/bin/pip install -r backend/requirements.txt
pnpm install --frozen-lockfile
pnpm dev
```

`pnpm dev` runs [scripts/dev.mjs](scripts/dev.mjs) to start both Vite at
http://127.0.0.1:5173 and FastAPI at http://127.0.0.1:8000. Open the Vite URL.
It proxies API requests to FastAPI. Use `pnpm dev:client` if the API is already running.
To preview the built app, stop the dev servers, run `pnpm build` (an alias for
`pnpm build:client`), then `pnpm start`. FastAPI serves `client-dist` and the API
on port 8000.

Double-click `start.command` on macOS to start the already-built Docker version.
Standalone development uses a separate database from Docker's persistent volume.
Changes stay in the database used by each service. The legacy D1 schema and route are included for reference only.

Server-only configuration lives in ignored backend/.env.local. The authorized
read link is PLANNING_SOURCE_URL. Never place sharing links or credentials in JS,
commit them, or expose the database publicly.

## Workflow and guardrails

Select a vessel, search by description or IMPA, inspect recommendation evidence,
and record the real result. Expand Search favors alternatives and special-source
suppliers. All records are retained in SQL.

Optional **采购追踪 / USO-item tracking** follows one sales-order line across
supplier changes without relying on PO numbers. Create it in the tracking page
or opt in during search, then explicitly save the search candidates. The same
USO + Item Number opens the existing record; item leading zeroes are preserved.
Track attempted/unattempted suppliers and item-specific availability feedback,
add additional candidates, or resume searching from the detail page. Tracking
checkboxes do not create purchases or global supplier evidence. No AX writes.
Tracking detail shows live recommendation scores and expandable scoring reasons;
both contact groups are sorted by descending score. Refresh scores without
resetting contact status; manually added suppliers remain in the candidate set.

[Shared tracking](docs/TRACKING-COLLABORATION.md) adds **Claim contact** for
15-minute buyer coordination and **Schedule review** for changed vessel dates.
In the isolated demo, select USO-CHANGE / 001 for a before/after preview.

**Today’s follow-ups** (`#follow-ups`) is a shared view over open tracked lines,
not a separate task manager. Open any row to work on the same USO + item. Editors
can defer a reminder for the team until tomorrow or restore it from Snoozed.
New contact activity or changes in the underlying signal can bring it back sooner.
See [eligibility and concurrency](docs/TRACKING-COLLABORATION.md#todays-follow-ups).

Use the upper-left avatar for profile, navigation preferences and account actions.
Avatar colors and sidebar visibility are browser-local, not shared team settings.
Category coverage separates successful sourcing outcomes (including quotes)
from actual purchases. Unknown data is not a zero.

Multiple editors on the same backend can safely update contact states and Vendor
Notes: per-record versions reject stale writes (409) and missing versions (428),
including the Python compatibility endpoint. Conflicts retain the user's draft
for explicit resolution. Visible views synchronize every 15 seconds/on focus;
different suppliers in one tracked item have independent versions. This does not
sync separate databases or add public access. Employee accounts are now supported
with admin/editor/viewer roles, revocable sessions and single-use invitations. See
[concurrency design](docs/ENGINEERING.md#concurrent-editors) for scope and limits.

The planned DATE / DELIVERY DATE can be selected as the arrival benchmark. Those
labels remain visible; they are not falsely renamed into source-provided ETA.
Green means before that day, yellow the same day, red later, and gray Unknown.
A color requires current product-matched delivered lead time, day basis, matching
destination and a fresh vessel snapshot. Holidays and time-of-day delivery
cutoffs still need manual checking.

The app only downloads PLANNING.xlsx with GET, reads monthly vessel sheets, then
atomically updates its own SQL projection. Source cells, formatting and sharing
permissions are untouched. Missing/ambiguous dates stay Unknown. Failure keeps the
last good snapshot and disables delivery confirmation. Visible pages refresh
every five minutes; this is not a background sync service when the page is closed.

Read-only email ingestion now has a bounded Python reader, XLSX/CSV/TSV extraction,
IMPA-aware SQL staging, transactional checkpoints and an **Email evidence** review
page. Unreviewed mail claims never change vendor rankings. No live transport or
scheduled collection is configured. The workbook host in `backend/app/schedule.py`
and mailbox allowlists in `backend/app/{email_sync,mail_reader}.py` and
`services/MailIngestion.Worker/BatchValidator.cs` use placeholder domains.
For any authorized integration, review these allowlists and tests first.
See [email ingestion](docs/EMAIL_SYNC.md).

## Tests

```sh
PYTHONPATH=backend backend/.venv/bin/python -m pytest backend/tests -q
pnpm exec tsc --noEmit
pnpm exec eslint app/page.tsx app/decision-brief.tsx app/email-sync.tsx app/use-vendor-search.ts app/sourcing-assistant.tsx app/vessel-schedule.tsx app/item-tracking.tsx client/main.tsx vite.client.config.ts scripts/dev.mjs
pnpm test
pnpm build:client
backend/.venv/bin/python -m unittest discover -s deploy -p 'test_*.py'
```

The optional mail worker has separate .NET and integration tests.

```sh
dotnet test services/MailIngestion.Worker.Tests/MailIngestion.Worker.Tests.csproj -c Release
PYTHONPATH=backend backend/.venv/bin/python -m pytest services/tests -q
```

Tests use synthetic in-memory workbooks, never the company source. They cover
Unicode/spec preservation, matching regression cases, ranking, stale evidence, unit/pack math,
date boundaries, API validation, idempotency, auth, GET-only source access,
projection identity and rollback. CI configuration is included; remote CI is not
claimed to have run. The [optional C++ reference comparison](docs/ENGINEERING.md#matching-and-ranking)
requires a C++17 compiler. Normal application builds and tests skip that step.

## Deployment/data boundaries

The persistent sample starts with six fictional vendors and four simulated messages.
The score is an explainable contact priority, not a calibrated probability.
Never commit actual source files, mail, database snapshots, local configuration,
certificates or secrets. Docker uses a separate `procurement-sample` project;
do not reuse an existing application's volume or occupied ports.
Default Docker exposes only
127.0.0.1. The office overlay binds HTTPS to one explicit LAN address, not all
interfaces. Internet exposure is not configured and needs a separate security
review. Standalone development defaults to auth off and must remain loopback-only.

See [engineering notes](docs/ENGINEERING.md) for algorithms and limitations.
