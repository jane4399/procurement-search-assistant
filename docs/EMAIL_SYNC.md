# Read-only mailbox evidence ingestion

## Current state

This copy ships with fictional addresses. No mailbox, flow, tenant or staging
directory is connected. For an isolated preview, use **Email evidence**. Real
collection requires separate authorization and deployment.

## Data path

An optional C#/.NET bridge can now deliver normalized export batches through the
same Python import boundary. It supplies a durable local queue and process
supervision, not a second mailbox reader. See [worker setup and guarantees](DOTNET_WORKER.md).
The Graph path below remains available; do not enable overlapping collectors
without checking coverage, deduplication and company authorization.

1. Read only explicitly configured mailbox folders with Microsoft Graph GETs.
2. Fetch metadata first; skip unread messages and drafts. Read eligible message
   bodies and supported attachments without changing any mailbox state.
3. Extract item-level **claims**, retaining source text, Internet Message ID,
   mailbox, sender, received time, attachment digest, worksheet and row.
4. In one `BEGIN IMMEDIATE` transaction, insert deduplicated source/observation
   records and advance the version-checked mailbox checkpoint. A failed page
   cannot advance its checkpoint; concurrent workers cannot overwrite it.
5. Show claims in **Email evidence → Pending review**. An editor/admin explicitly
   confirms the vendor and result or rejects the claim. Approval and append-only
   `vendor_outcomes` creation are one transaction. Stale reviews return HTTP 409;
   missing versions return 428. Viewers cannot review.

All extracted claims start pending, including high-confidence rule matches. This
first release prioritizes avoiding false stock/price facts. Daily collection
requires deployment and end-to-end verification before activation; publishing to
ranking is deliberately human-reviewed.
No external LLM service receives message contents. The extractor is conservative
rules, not a general natural-language understanding model.

## Product and commercial meaning

- Six-digit IMPA is a valid identity even without a product name. Preserve leading
  zeroes. Generic item/SKU or UPO numbers are not silently treated as IMPA.
- UPO/PO-only information without an identifiable product or valid IMPA is skipped.
  No AX lookup is attempted. Multiple ambiguous IMPA codes are not assigned to the
  first code automatically.
- `Out of stock` / backorder means temporary unavailability. `Don't stock` /
  `Doesn't carry` means noncarry. Conflicting or negated wording needs review.
- A quote, invoice or price alone is **not** evidence of current stock or a
  completed purchase. The reviewer must supply an explicit procurement result.
- Currency, unit, packaging and date are never filled with guessed defaults.
  Prices lacking currency/UOM remain visible in staging but are not used as
  comparable prices. An explicit per-UOM price uses one quoted UOM, never an
  invented EA-per-case conversion or minimum order quantity.
- Restock dates stay separate from delivered lead time. Dates without a year or
  ambiguous numeric formats remain unknown with original wording preserved.
  No restock fact makes an arrival indicator green automatically.
- Ranking uses the source received date, not import date, so importing an old
  email does not make its price or stock claim new.
- Vendor matching uses unique exact contact email addresses. Names/domains alone
  do not auto-match a vendor. A reviewer can choose the correct existing vendor.

## Attachments and extraction limits

Supported: `.xlsx`, UTF-8 `.csv` and `.tsv`, with explicit product description or
IMPA columns and recognizable headers for stock, unit price, currency, UOM,
quantity and restocking date. Source sheet and row are retained. Original files
are never modified. XLSX formulas/macros/external links are never executed.

Not yet supported: legacy `.xls`, `.xlsm`, PDF/image OCR, encrypted files and
arbitrary vendor-specific layouts. These are reported under **Source extraction
issues**, not silently treated as parsed. Unlabelled free-form prose can be
skipped. Body reply history is stripped conservatively to avoid turning old
quoted stock claims into current evidence. Pilot with representative real vendor
attachments before claiming broad extraction coverage.

Archive expansion, compressed size, sheets, rows, cells, message/attachment sizes
and page counts are bounded. Unsupported attachments retain metadata/issues;
transient fetch failures retain the previous checkpoint. The database retains
item-level source excerpts/digests and attachment metadata, not complete email
bodies or original attachment bytes. Re-reading a changed source creates new
evidence; approval does not modify the original extraction.

## Cloud and incremental behavior

Choose the tenant's cloud explicitly. `backend/mail-reader.example.json` is a
non-secret template, **not** a working credential/configuration.

- Global Graph: per-folder delta checkpoints.
- China / 21Vianet: resumable full **metadata** scan plus per-message version
  deduplication. Changed eligible bodies/attachments are downloaded. Microsoft
  currently lists message delta as unsupported in this cloud.

Both approaches detect an old unread message after it is later marked read.
There is no `receivedDateTime > yesterday` shortcut that would lose such mail.
Scans are bounded and resumable; `complete: false` / `partial` means the selected
folder cycle is not finished. A large initial backfill can require several runs;
daily scheduling does not guarantee daily complete coverage if the configured
page budget is too small. Folder moves/concurrent mail changes are recovered by
subsequent cycles. A completed cycle is not a transactionally frozen mailbox.
New vendor subfolders are rediscovered. Expired delta checkpoints fail visibly;
reset/reseed the checkpoint only after operator review, keeping existing evidence.

Default roots: Inbox, PURCHACE ORDERS, Purchase Orders, Invoice(s), Quotation(s),
Conflicts, including descendants. These are explicit folder-name matches, not a
claim that every folder in both mailboxes is covered. Confirm actual folder paths
when connecting; add authorized roots to the configuration when needed. Hidden
folder metadata is enumerated so an explicitly selected Conflicts can be found;
unselected folder message contents are not read.

Official API references:
[message delta availability](https://learn.microsoft.com/en-us/graph/api/message-delta?view=graph-rest-1.0),
[national clouds](https://learn.microsoft.com/en-us/graph/deployments),
[mail folder reads](https://learn.microsoft.com/en-us/graph/api/mailfolder-get?view=graph-rest-1.0),
[immutable Outlook IDs](https://learn.microsoft.com/en-us/graph/outlook-immutable-id).

## Authorization and activation checklist

1. Confirm the existing Docker service and `procure-data` volume. Do not start a
   new SQLite copy or remove/replace the volume. The home LAN identity gate must
   still validate; do not loosen it to deploy on a different network.
2. For the optional direct Graph reader, have the company's Microsoft 365
   administrator authorize the correct tenant,
   exact two mailboxes and read-only mail permissions. Use an approved OAuth
   credential provider with token renewal. Prefer scoped access, not unrestricted
   tenant-wide mail permissions. There is no Mail.ReadWrite/Mail.Send requirement.
3. Supply a fresh `MAIL_GRAPH_ACCESS_TOKEN` to the worker's process environment
   through that provider. The transport consumes it but **does not refresh or
   provision tokens**. A manually copied, expiring token is not unattended setup.
   Never place credentials in config JSON, commands/history, repository or logs.
4. Configure explicit cloud, tenant UUID, mailbox list and folder roots. Set
   `PROCUREMENT_MAIL_CONFIG` to a private local JSON path, or use
   `MAIL_GRAPH_CLOUD`, `MAIL_GRAPH_TENANT_ID`, `MAIL_GRAPH_MAILBOXES` and optional
   `MAIL_GRAPH_FOLDER_ROOTS` (`|`-separated). No wildcard mailbox selection.
5. Build/deploy using the **existing reviewed deployment overlay**, take a SQLite
   online backup, run one bounded live import, and verify real source-to-row accuracy
   before enabling the paused daily task. Do not claim authentication from config
   presence alone; verify an actual completed read.

The command must run with the original shared database path. In the existing
service container, the module entry point is:

```sh
python -m app.email_cli --database /var/lib/procure/procure.db status
python -m app.email_cli --database /var/lib/procure/procure.db sync --max-pages 20
```

One iteration processes one page and atomically commits its checkpoint.
`--max-pages` is a per-mailbox run budget. Output contains only counters and safe
error codes; it does not print mail bodies, credentials or attachment bytes.
`status` refuses an unrelated/old-schema database and never migrates or seeds it.
The worker never guesses the database from its working directory.

For a separately verified, authorized connector/export bridge, `import` accepts
one normalized JSON object on stdin, with `mailbox`, `messages` and optional
`source_kind` (`connector`, `graph`, or `offline_import`). Each read message must
have exact message ID, Internet Message ID, timezone-qualified received timestamp,
sender address, body, content type and read flag. Attachments require id/name and
`content_base64`, or metadata with a visible skip reason. This is a local trusted
CLI input, not a public upload endpoint and not proof of connector attestation.

## Verification

Tests use synthetic messages, in-memory attachment fixtures, HTTP mock transports
and temporary databases. They cover stock semantics, IMPA zeroes, UPO-only skips,
unsafe workbooks, incremental/unread races, auth failures, hostile pagination,
deduplication, atomic checkpoint/review rollback, wrong-database preflight,
permissions, source escaping and concurrent reviews.

```sh
PYTHONPATH=backend backend/.venv/bin/python -m pytest backend/tests -q
backend/.venv/bin/python -m pytest deploy -q
pnpm test
pnpm build
```
## Read-only reply preview

`POST /api/v1/email-sync/preview` accepts only `{"text":"…"}`, at most 16,000
characters of plain text. It uses the same parser as ingestion. It requires
the usual session, origin and request-size checks. Viewer access is allowed
because it neither stages nor reviews a message. The preview never connects
to Outlook. Prefer redacted excerpts. Closing the panel clears its state.

An unresolved claim can get a **Review hint** in the preview or pending list.
A local character-trigram classifier compares a short clause with labeled
phrases, abstains on weak or competing matches and shows the matching wording.
This is a display-time suggestion only. It does not change the result, message
hash, observation identity, approval controls or ranking. Corrections like
“was USD 9.50/EA, now USD 11/EA” use explicit time labels; conflicting or
tentative terms require review. A restock date is never a delivery estimate.
