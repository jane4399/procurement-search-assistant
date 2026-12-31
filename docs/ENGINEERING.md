# Engineering decisions

## Application boundaries

The React/TypeScript client sends requests to a single FastAPI application.
The server owns search results, quote matching, delivery estimates and contact
revisions. Keeping those features together lets the app read related records
from one SQLite snapshot and enforce invariants in one transaction. The modules
are organized around these responsibilities.

| Area | Responsibility |
|---|---|
| [Normalization](../backend/app/normalization.py) and [matching](../backend/app/matching.py) | Convert input into comparable text and measure lexical relevance. |
| [Search](../backend/app/search.py) and [assistant](ASSISTANT.md) | Load one snapshot and compute a shared effective deadline. Classify questions locally or with an optional validated provider. |
| [Decision brief](../backend/app/decisions.py) | Apply delivery priority and first-contact eligibility to scored rows. Link relevant historical cases and compute explainable risks from the same read. |
| [Sourcing](../backend/app/sourcing.py) | Idempotent cases and feedback, versioned notes and compatibility endpoints. |
| [Ranking](../backend/app/ranking.py) | Compute supplier scores, evidence, quote totals and arrival estimates from the supplied records and time. |
| [Tracking](../backend/app/tracking.py) and [tracking storage](../backend/app/tracking_store.py) | Coordinate checklist requests and transactions, with SQLite queries isolated in the store. |
| [Database](../backend/app/database.py) | Own schema versions, seed imports, shared data reads and transaction management. |
| [Schedule](../backend/app/schedule.py) and [mail ingestion](EMAIL_SYNC.md) | Validate external inputs before publishing snapshots or pending evidence. |

The modular monolith suits one team sharing one host. SQLite permits a single
writer at a time, so ranking runs outside tracking write transactions. Revisit
the storage choice if write contention becomes sustained or several hosts need
to write concurrently. The [optional .NET worker](DOTNET_WORKER.md) isolates
file processing and retries while keeping business rules in Python.

## Contact recommendation versus the list

The score and the buyer's sort order are independent of the contact suggestion.
Inactive suppliers, unresolved exact non-carry and exact stockouts within 14
days do not win the suggestion. A newer positive exact signal can supersede a
failure. Among eligible contacts the priority is early, on deadline, unknown,
late, then score, relevance and stable ID. Unknown explicitly requests verification.
A single vendor's current pack price and delivery may come from separate events.
The brief cites them separately. See [design notes](REDESIGN.md).

## Matching and ranking

| Concern | Implementation |
|---|---|
| Fuzzy search | Unicode optimal string alignment (OSA) distance via RapidFuzz, trigram Dice similarity and query-token coverage. |
| Normalization | Python NFKC + casefold, punctuation/whitespace cleanup, bounded bilingual/unit aliases. Preserve numeric specs, signs, model numbers and material grades. IMPA becomes exactly six digits; leading zeroes matter. |
| Availability | Explainable contact-priority score, not a calibrated probability. Relevance, category/source coverage, Bought/Quoted/Can-source evidence, non-carry, OOS, registration and expansion intent contribute separately. |
| Price | Weight zero in default score. Price sort compares enough whole packs in matching base units and USD; no FX, tax or freight assumptions. |
| Missing price | Null/Unknown, after comparable prices. Expired/different-product quotes cannot become current terms. Real zero remains distinct from missing. A more recent exact-product stock failure blocks both earlier prices and earlier delivery estimates. |
| Shipping lead | Separate arrival assessment, a score-tie criterion and fastest-arrival sort. Requires delivered scope, day basis, destination and fresh exact-product evidence. |
| Human feedback | Append-only observations, not manual score overrides. Latest applicable commercial observation wins. Idempotency keys prevent retry duplicates. |
| Aging | Capability half-life 180 days; OOS 14 days. Quote/lead validity at most 30 days or sooner explicit expiry. Ship snapshot freshness one hour, with latest failure invalidating confirmation. |
| Ties | Score → delivery feasibility → relevance → observation recency → stable vendor ID/name. Price/lead modes prepend their own comparison. |

Category detection prioritizes product nouns over material modifiers, with bounded
plural aliases. Those classification aliases do not broaden commercial equality.
Candidate recall is fuzzy; quotes require exact normalized product/specification
or matching IMPA without conflicting specs. No-response is not inability to supply.
Negative IMPA history does not receive a success bonus.

Score contributions: base 8; relevance up to 22; category 16; verified profile 4;
registered 4 / external -2; general PO history up to 4; positive evidence up to 32;
non-carry down to -35; temporary OOS down to -20; successful exact IMPA up to 12;
expansion adjustment; inactive -18. Bought/Quoted/Can-source weights are 8/5/3,
then decayed. Category-related observations get 0.45 of exact-product weight.
Category coverage admits candidates but does not floor lexical relevance; its
separate 16-point contribution cannot conceal specific product-match differences.
Every response includes this breakdown. PO totals are not category success counts.

The Python matcher calls RapidFuzz for OSA distance, which counts an adjacent
transposition as one edit. It scores each nonnumeric token pair with 65% edit
similarity and 35% trigram Dice. Each query token takes the best unused candidate
token if its similarity reaches 0.45. Numeric tokens require exact matches.
Overall lexical relevance uses 70% query-token coverage, 20% whole-text trigram
Dice and 10% whole-text edit similarity. Complete coverage has a 0.94 floor.
A missing numeric token caps relevance at 0.55. Long descriptions are scored in
bounded chunks. The cache stores text comparisons, so changes in supplier
evidence and observation age still affect the next ranking.

This keeps the original scoring policy while removing the custom C ABI and
platform-specific library build from the web app. The
[regression tests](../backend/tests/test_search_parity.py) compare synthetic
inputs with scores and order captured from the previous implementation.
For an optional live comparison with the C++17 reference, install the backend
dependencies, make a C++17 compiler available, and run both commands from the
repository root.

```sh
backend/.venv/bin/python backend/native/build.py
backend/.venv/bin/python -m unittest discover -s backend/native -v
```

These checks measure compatibility on their fixtures. Relevance quality still
requires evaluation against independently labeled sourcing cases. No model has
been trained from the mailbox.

For 250 EA at 24 EA/CS, buy 11 CS, receive 264 EA, excess 14. At USD 48/CS this is
USD 2/EA and USD 528 before taxes/freight. Unknown package/density conversions
are not invented.

## Read-only source pipeline

HTTPS GET → restricted redirect/cookie handling → XLSX limits/validation →
monthly vessel-sheet projection → atomic SQLite replacement.

Only vessel/destination/date/delivery-time data and sheet/row lineage are ingested.
PTO, driver, gate-list and unrelated sheets are excluded. The URL is server-only.
Cookies are ephemeral; browser credentials are never read. No source write,
workbook-save, permission-grant or sharing-change API exists.

openpyxl uses read_only=True, data_only=True, keep_links=False. It does not run
formulas/macros. Missing caches, ambiguous dates and dates outside 2000–2100 stay
Unknown. Size and row limits fail explicitly. Validated snapshots commit atomically;
download/parse/SQL failures retain the previous snapshot and record the failure.

Versioned fingerprints make unchanged sync idempotent. Vessel identity includes
name/date/destination; a changed row invalidates selection instead of silently
becoming another vessel. The user approved DATE / DELIVERY DATE as the benchmark.
An earlier manual deadline wins. America/Chicago defines day boundaries. Business
days exclude weekends, not holidays. Delivery-time strings remain verbatim; yellow
does not promise an hour-level cutoff.

## API/storage/security

### Optional USO / item tracking

Tracking is independent of both PO numbers and generic sourcing cases. A unique
normalized USO + Item Number identifies one requirement, preserving item leading
zeroes. Repeated creation opens the original record without overwriting its
description or contact history. Candidate vendors are persisted; subsequent
candidate additions are additive and cannot reset attempted/result state.

Each item/vendor pair has one current attempted flag and an optional explicit
availability result. Choosing a result also marks it attempted. Reverting to
unattempted clears that local result after confirmation. Searching alone never
marks a vendor attempted. These contact-state edits do not generate global
purchase/quote evidence, PO records, AX writes or source-workbook changes.

The tracking detail URL uses a persistent item ID so refresh restores the same
record. Loading and update failures remain visible, rather than treating an
unsaved action as persisted.

Tracking detail reads recompute recommendation scores from the item's saved
product/specification and current global evidence using the same ranking engine
as default product search. Attempted and unattempted groups each preserve its
descending-score order and deterministic tie-breaks. Cards show scores out of
100 and expandable reasons/contributions, not a stock probability. Refreshing
scores does not write contact state or replace the persisted candidate set.
Manually added candidates below normal search recall remain visible and receive
the same scoring formula with a limited-match warning. Local contact results
stay separate from global scoring evidence. Tracking uses default ranking, not
temporary price/lead sorting or Expand Search settings from a later search.

### Tracking transaction boundaries

When candidates are selected automatically, the route reads profiles and
outcomes in one snapshot, closes the transaction and ranks in memory. It then
starts a short `BEGIN IMMEDIATE` transaction and checks the USO/item key again.
If a colleague created that line during scoring, the request returns the existing
item. Otherwise the item and its candidates commit together. The database unique
constraint guards the same key. Candidate suggestions reflect the earlier
snapshot, and subsequent detail reads recalculate the scores.

Detail reads load outcomes only for the saved candidates. A contact edit
fetches evidence for one vendor and calculates its recommendation before
attempting the write. Scoring failures therefore leave the contact unchanged.
The write transaction checks the current contact revision independently of
the earlier recommendation. New global evidence can change the displayed
score on refresh without changing the contact revision.

### Concurrent editors

SQLite WAL/transactions serialize database writes, but alone do not prevent a
browser from overwriting a change made after its last read. Schema version 3 adds
monotonic versions to each tracking item/vendor pair and each vendor's note.
PUTs carry the version of the record the user actually edited (`expectedVersion`).
The server checks it and conditionally updates that version in one write
transaction; a changed record increments the version. Unchanged, current-version
requests are no-ops. A stale version is always HTTP 409, including ABA changes
where the visible value has returned to its original text. Missing/null versions
are HTTP 428. The legacy Python `/api/state` saveNote path uses the same checks.

Conflict responses include the current record. The UI preserves the user's
intended result or note draft and requires an explicit choice to accept the
server state or retry against the reviewed version. It never fetches a newer
version merely to make a stale write succeed. No user identity is inferred from
the shared API key; this is conflict protection, not an attributed audit log.

Version granularity is a single supplier within a tracked item: two people may
update different suppliers on the same item without false conflicts. Candidate
adds remain transactional set unions, and USO/item uniqueness prevents duplicate
creation. Global procurement outcomes remain append-only with idempotency keys;
they are not overwritten as a vendor profile blob. Master vendor profiles are
currently read-only through the public API; notes are the editable profile text.

Visible tracking and note views poll every 15 seconds and refresh on focus.
Draft note text keeps its original base version until the user resolves a
conflict. Aborted/stale GETs cannot replace a confirmed write or another item's
detail. Polling improves freshness; mandatory server-side CAS provides safety
even when polling is delayed, offline, or the client is old. This is not a
WebSocket presence or collaborative text-editing service.

All editors must use the same FastAPI deployment and local database volume.
Independent laptop databases do not synchronize. Cross-process writers sharing
that database use SQL coordination, not process-local mutexes. This does not
authorize exposing localhost publicly; remote access still needs TLS, proper
authentication and deployment review. Legacy Cloudflare/D1 code and deployments
are separate and do not acquire these guarantees automatically.

### Service boundaries

FastAPI publishes /docs and /openapi.json. Resources include vendors, outcomes,
cases, vendor notes, search, vessels and schedule/sync. The sync POST writes only
the app's projection; upstream is GET only. Vendor/email data comes from the
protected API and is no longer embedded in the static frontend bundle.

SQLite tables include vendor profiles, transactional evidence, cases, notes,
vessels, sync runs, seed fingerprints and idempotency keys. SQL uses bound values,
constraints, foreign keys, indexes and WAL. Feedback plus its idempotency response
are one transaction; changed input under a reused key yields HTTP 409.

SQLite `OperationalError` responses are classified by `sqlite_errorcode`, not
exception text. Only primary codes `SQLITE_BUSY` and `SQLITE_LOCKED` produce HTTP
503 with `Retry-After: 1`. Extended codes use the low eight bits, following
[SQLite's result-code definition](https://www.sqlite.org/rescode.html#primary_result_codes_versus_extended_result_codes).
All other operational errors, including missing tables, malformed SQL, storage
failures, and errors without a result code, produce a generic HTTP 500 with no
retry hint. Unexpected errors are logged with their full exception traceback,
SQLite code/name, and the same request ID returned in `X-Request-ID`; database
details are never returned to the browser. Both route queries and authentication
middleware queries use this policy. Startup WAL coordination reuses the same
classifier and keeps its bounded retries; this does not add automatic retries
of business writes or relax optimistic-concurrency checks.

Pydantic rejects unknown fields, invalid enums and numeric inputs. Bodies are
capped at 128 KiB. Request logs contain IDs/routes/status/latency, not bodies,
source links or cookies. Local mode rejects non-loopback peers/unexpected Hosts.
Docker Nginx injects keys server-side, with only a localhost port published.
Public deployment still requires TLS and SSO; API keys are not user-level RBAC.

### Request correlation on failure paths

`guard_request` creates a fresh server-generated UUID before any security checks.
Authentication, role, Origin, content-type, and body-size checks live in the inner
`guard_and_dispatch` function. Its early returns flow back through one outer
boundary that applies `X-Request-ID`, security headers, API `Cache-Control:
no-store`, and the request completion log. Client-supplied request IDs are never
trusted or echoed. Concurrent requests use their own `request.state`, not shared
mutable ID state.

Unhandled application/middleware exceptions before a response starts become a
generic HTTP 500 at this same boundary, with the original server-side traceback
and matching request ID. This does not swallow process cancellation or change
handled HTTP/validation/database status codes. A failure after response headers
have already been sent cannot be converted into a new HTTP status.

Nginx preserves the application's ID when proxying and generates its own ID for
responses it produces directly (for example, body-limit 413, Host rejection 403,
or unavailable-upstream 502). It emits one `X-Request-ID` header even on errors.
Proxy access logs include that ID, method, path, status, and duration, but exclude
query strings, bodies, cookies, and authorization headers. Network/TLS failures
that never produce an HTTP response cannot provide a response header.

## Remaining limits

- Six fictional vendors, four simulated mail observations; preview totals are not
  training samples. Broader evidence extraction remains separate work.
- Ranking is uncalibrated. A labeled holdout evaluation is needed before claiming
  relevance accuracy or probability quality.
- Current quote/lead coverage is sparse; add verified product, destination and
  delivered lead observations. Do not turn supplier-ready days into shipping days.
- Single-instance, single-tenant SQLite. Distributed sync locking and proper
  identity/RBAC are needed before scaling to multiple instances/tenants.
- Source-link expiry is a visible failure, never bypassed by changing permissions.
- The legacy D1 schema is reference-only; local and Docker stores are separate.
