# C# / .NET email ingestion worker

## Scope and current state

`services/MailIngestion.Worker` is a real .NET 10 Worker Service, using Generic
Host, dependency injection, `BackgroundService`, `async/await`, cancellation,
structured JSON logs and `Microsoft.Data.Sqlite`. It is an **opt-in local import
bridge**, not an ASP.NET rewrite of the existing FastAPI website.

Implemented: completed-file discovery, normalized batch validation, durable
SQLite jobs, SHA-256 deduplication, leased concurrent processing, bounded retries,
safe Python subprocess supervision, queue status and synthetic integration tests.

No live collector, transport or mailbox is connected to this sample.

## Responsibility boundaries

```text
Power Automate                                   [optional external source]
  │ production exporter not yet built
  │ approved company transport; normalized immutable JSON files
  ▼
Read-only staging directory
  │ snapshot + validate + SHA-256
  ▼
C# .NET Worker ──► private queue.db (jobs, leases, receipts)
  │ fixed local subprocess, JSON on stdin, bounded acknowledgment
  ▼
Python app.email_cli import ──► original procurement SQLite database
  │ Python owns extraction, vendor matching and business transactions
  ▼
FastAPI → Email evidence → human review → vendor ranking
```

The worker has **no HTTP listener** and no mailbox credential. It cannot send,
mark read, move or delete mail. It never edits or removes staging files. C# does
not duplicate the Python stock/price/IMPA rules or write business tables directly.
The web app owns ranking, the React UI, authentication and optimistic concurrency.
Search and tracking share the [Python matcher and ranking rules](ENGINEERING.md#matching-and-ranking).
Adding .NET does not synchronize separate website databases.

This intentionally avoids two backends competing to own the same schema. The
queue is an operational database, not a second procurement database. EF Core,
SQL Server, Azure and Power Automate Premium are not required for this component.

## Delivery and concurrency guarantees

- Content-addressed jobs hash the **exact imported bytes**. The queue stores that
  immutable snapshot; changing a source file cannot change an in-flight retry.
- `BEGIN IMMEDIATE` serializes receipt insertion, quota checks and job claims.
  Each claim has a random lease token and expiry. Completion/failure must match
  both the current token and an unexpired lease. Two workers cannot acknowledge
  each other's claims.
- A crashed worker's lease can be reclaimed. Claims count as attempts even if the
  process never reports failure; crash loops cannot bypass the attempt limit.
- Import timeout must be at least 30 seconds shorter than the lease. Timeout and
  shutdown kill and reap the Python child. A stale worker can still commit after
  an OS pause or lease loss; Python's transactional evidence deduplication remains
  essential. This is **at-least-once processing with idempotent evidence writes**,
  not exactly-once execution. Replays can create another sync-run record but must
  not duplicate messages/observations or publish outcomes.
- Only `DATABASE_BUSY` and supervised import timeouts retry automatically, with
  capped exponential backoff plus jitter. Defaults: 5 attempts, 5-second initial
  backoff, cap 900 seconds plus up to 4 seconds of jitter. Other configuration,
  protocol or parser errors become failed jobs. Queue BUSY/LOCKED waits for the
  next poll; arbitrary database/programming errors stop the worker visibly.
- Success requires exit code 0 **and** a valid JSON acknowledgment with completed
  state and nonnegative counters. Exit code alone, malformed/duplicate JSON keys,
  output floods and raw stderr cannot mark a job successful.

## Confidentiality and resource limits

Only `purchase@procure.example` and `invoice@procure.example` are accepted.
Every staged message must explicitly have `is_read: true`. A mixed batch with
unread mail is rejected, not cached and then filtered. The producer must skip
unread messages before fetching/exporting their bodies. Scope strings in JSON
are validation, **not proof of mailbox authorization**.

Defaults: 100 messages/batch, 48 MiB encoded batch, 10 MiB/attachment, 32 MiB total
decoded body/attachment content; 100 directory entries/scan, 20 jobs/cycle, 1,000
payload-bearing jobs, 256 MiB retained payload bytes and 10,000 total receipts.
Failed jobs count against storage quotas. Capacity never silently evicts receipts
or evidence: discovery defers and reports counters. These are logical data limits,
not an exact disk allocation cap; SQLite pages/WAL and indexes add overhead.

The private local state directory must be mode 0700 on macOS/Linux; newly created
queue files are 0600. Pending and failed jobs contain full exported message and
attachment bytes. Successful jobs release the logical payload but retain their
digest receipt. **SQL deletion is not secure erasure** of WAL/free pages/backups;
use company-approved disk encryption, access controls and retention. Never sync
the queue directory to SharePoint, put it in source control or serve it from the
website. Windows ACL policy requires separate deployment review.

Logs contain counts, truncated digest IDs, attempts and stable error codes, not
email bodies, attachments, raw stderr or credentials. Source/configuration paths
are operator-controlled. Symlinked data paths and overlapping source/state paths
are rejected; a marked queue schema is verified before mutating an existing DB,
including hardlink aliases to unrelated databases. This is not a sandbox against
a malicious local administrator or hostile simultaneous filesystem replacement.

## Export contract for a future Power Automate flow

Use a **company-approved** staging library and retention policy. Export exactly
the authorized folders (including vendor subfolders and selected conflicts,
invoice and quotation folders), not a personal inbox. A new-mail trigger alone
does not recover old unread messages that later become read or folder moves:
periodic reconciliation/pagination and source IDs are still required.

Publish an immutable, complete `.json` file only after its upload is finished;
use a non-JSON temporary suffix and an atomic final publication where supported.
The worker waits at least 5 seconds after modification and checks size/timestamps
before and after reading. This is an additional stability check, not proof that
a cloud sync provider has finished. Validate the actual approved transport before
enabling unattended operation. Only top-level `.json` files are read.

Minimal synthetic payload (never substitute guessed metadata for real provenance):

```json
{
  "mailbox": "purchase@procure.example",
  "source_kind": "connector",
  "messages": [{
    "mailbox": "purchase@procure.example",
    "message_id": "synthetic-message-1",
    "internet_message_id": "<synthetic-message-1@example.org>",
    "received_at": "2026-10-05T10:00:00Z",
    "sender": "vendor@example.org",
    "subject": "Synthetic stock update",
    "body": "IMPA 001234: out of stock; restock 2026-10-20",
    "content_type": "text",
    "is_read": true,
    "folder_path": "Purchase Orders/Synthetic vendor",
    "attachments": []
  }]
}
```

Attachments use `id`, `name`, `content_base64`, or explicit `skipped_reason`
metadata. Source kinds remain `connector`, `graph`, `offline_import`; a connector
label does not attest to Power Automate. Python still skips UPO-only messages
without item/IMPA, distinguishes temporary stockouts from noncarry, and separates
restock dates from delivered lead time. All observations remain pending review.
See [email extraction limits](EMAIL_SYNC.md), including unsupported attachment types.

Power Automate cloud cannot reach this Mac's `127.0.0.1`. A verified company file
transport is required; do not expose an HTTP endpoint/tunnel to make this work.
No live export or hosted automation is included.

## Build and run (operator-controlled activation)

Install .NET SDK 10.0.401 (pinned in `services/global.json`) and the existing Python
backend dependencies. This Mac also has a project-local, ignored SDK at
`.tools/dotnet/dotnet`; use it explicitly if the system `dotnet` is older. No system
SDK was replaced. In CI the SDK is provisioned with `actions/setup-dotnet`.

```sh
dotnet restore services/MailIngestion.Worker.Tests/MailIngestion.Worker.Tests.csproj --locked-mode
dotnet build services/MailIngestion.Worker/MailIngestion.Worker.csproj -c Release --no-restore
```

Copy `services/mail-worker.example.json` to ignored `services/mail-worker.local.json`
and fill in real **absolute, canonical paths**, with the original shared database
explicitly selected. On macOS a `/var/...` alias may need `/private/var/...`.
Do not put secrets in this file. `StateDirectory` is outside the source directory
and on local disk. Before its first queue initialization, the worker invokes the
existing Python **read-only `status`** command and refuses missing, unrelated or
old-schema business databases. Apply website migrations separately, not via this
worker setup. Startup does not create a procurement database.

```sh
dotnet services/MailIngestion.Worker/bin/Release/net10.0/MailIngestion.Worker.dll --config /absolute/path/mail-worker.local.json --once
dotnet services/MailIngestion.Worker/bin/Release/net10.0/MailIngestion.Worker.dll --config /absolute/path/mail-worker.local.json --status
dotnet services/MailIngestion.Worker/bin/Release/net10.0/MailIngestion.Worker.dll --config /absolute/path/mail-worker.local.json
```

`--once` is for a **small, supervised pilot**, not daily scheduling over a growing
archive. It runs one bounded discovery/import cycle, not an entire arbitrary backlog.
Nonzero exit means a partial scan, remaining/failed jobs, rejection, deferral,
failed attempt or fatal error. Scan logs include `complete=false` when bounded.
The file-enumeration cursor is in memory: restarting `--once` repeatedly can keep
revisiting the first 100 entries. Use continuous mode for unattended collection;
it retains the cursor across polls and eventually starts another directory pass.
After a process restart that cursor restarts, but the durable job receipts remain.
`--status` reads queue counters and failed-job error-code counts without importing,
initializing or migrating. No mode flag runs until shutdown, polling every 60
seconds by default. The .NET host handles lifecycle; it is **not automatically
registered with launchd**. The Mac must be awake and the process running.

For the current Docker website, `/var/lib/procure/procure.db` is **inside its
existing `procure-data` volume**, not a host path. Do not export a host DB copy and
call it shared. A reviewed worker image/volume integration is still needed to run
this optional worker against that container deployment; none has been activated.
Keep the existing home/office network gates, authentication and volume unchanged.

## Operations and recovery

Check `--status` for `pending`, `running`, `succeeded`, `failed`, `total`,
`retained_bytes` and failed error counts. Old pending/running work, repeated
deferred/rejected scans, capacity and failed jobs require operator attention.
Scan counters are logged per cycle; there is no alert delivery/UI for this queue
yet. Fix source/export or environment errors before retrying failed work.
An identical content hash stays terminal after its attempt limit: it is not
silently requeued at every scan. This version does not provide automatic receipt
purging or a failed-job replay command. Plan retention/replay with an operator
after source verification and backup; never clear the queue or edit job rows in
production merely to hide an error. Synthetic tests deliberately manipulate
their own disposable queue to model crash recovery.

## Verification

```sh
MAIL_WORKER_TEST_PYTHON=/absolute/python dotnet test services/MailIngestion.Worker.Tests/MailIngestion.Worker.Tests.csproj -c Release
PYTHONPATH=backend backend/.venv/bin/python -m pytest services/tests -q
```

The C# tests cover contention, fenced leases, crash attempt exhaustion, quotas,
input validation, source immutability, process timeout/cancellation, output bounds
and safe acknowledgments. Python integration tests run the built .NET executable
against a copied backend module tree and exclusively synthetic SQLite fixtures;
no production DB or company mailbox is needed. CI configuration is supplied;
local verification is not a claim that remote CI or production deployment ran.

Official references: [.NET Worker Services](https://learn.microsoft.com/en-us/dotnet/core/extensions/workers),
[SQLite transactions](https://learn.microsoft.com/en-us/dotnet/standard/data/sqlite/transactions),
[.NET support policy](https://dotnet.microsoft.com/en-us/platform/support/policy),
[.NET licensing](https://dotnet.microsoft.com/en-us/platform/free).
