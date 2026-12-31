# Shared tracking: operating rules

A tracked line is a USO + item number. Purchase order numbers can change without
creating new work. Two separate questions need two independent versions:

- **Who is calling this vendor?** A temporary hold on one vendor on one line,
  using the contact version. It is not a purchase, an inquiry or a stock signal.
- **Is this still the right date?** A durable link between a line and a
  buyer-confirmed vessel call, using the link version and schedule snapshot.
  Changing it must not overwrite a teammate's contact result.

## Before picking up the phone

Use **Claim contact** on a Not tried card. Wait for the server to confirm it.
The first buyer has 15 minutes. Other buyers can work on other vendors and on
the same vendor for other items. A hold does not change sourcing scores.
Use **Release** if handing off. Saving a contact result ends the hold. Losing
connectivity or closing a tab does not release it early. Expiry does not set
Tried. If time runs out, refresh and check ownership before calling.

Holds coordinate buyers using the same backend, not phone calls outside this
app. Accounts identify people; when accounts are disabled a browser is not an
identity shared between devices.

## Before trusting a delivery date

Select a dated vessel in Search before tracking, or explicitly link an existing
line. DATE / DELIVERY DATE is a planned delivery day, not a confirmed ETA.
The earlier of an explicit buyer deadline and the selected date controls.
A free-text vessel name is not proof of a specific call.

The schedule check uses only a local, successfully synced snapshot. A different
date, port, missing row, ambiguous vessel or unavailable snapshot needs review.
Compare the original and proposed calls, including port and sheet row. A known
delivery estimate before the cutoff is **Early**; the same day is **On cutoff**;
afterwards is **Late**. Missing evidence stays **Unknown**. Changing ports
invalidates delivery assumptions for the previous destination.

Confirmation changes only this line in this app. The source spreadsheet,
mailbox, vendor history and other orders are never changed. If another buyer
confirms first or the schedule changes again, reload and review the new data.

## How the check runs

**Schedule review** filters linked lines across all pages of the active search.
USO-CHANGE / 001 in the demo shows Bay Fasteners moving from Early to On cutoff
and Port Supply from Early to Late. No lead evidence means no invented impact.
The comparison runs from SQLite on each list or detail read. There is no
separate queue, LLM call or email. Each line has at most one pending review.
Counts include stale and ambiguous links. This is not an alert history.

While the page is visible the existing schedule refresh runs every five
minutes if allowed. Tracking reloads every 15 seconds and on focus. A closed
browser does not run a background sync. A failed, running or hour-old sync
blocks confirmation. Supplier timing, the assistant and resumed search show
Unknown while a linked date needs review. Independent search has no order scope.
Refresh a search before relying on its results; changes are checked per request.

## Today's follow-ups

One reminder per tracked USO line, in this order:

1. Overdue or due by tomorrow, using a confirmed or manual cutoff.
2. Linked vessel changed, stale or ambiguous. Until reviewed, the saved cutoff
   is not used for deadline alerts. Open the line to see the impact on vendors.
3. No candidates or every vendor tried with no offer. A claim isn't a trial.
4. A dated restock is due. Match a reviewed stockout to an eligible, unclaimed
   vendor and compatible exact product. A newer observation or contact can
   invalidate that evidence. Recheck stock; never mark it available automatically.
5. Pending or unanswered contact last updated at least 24 hours ago.

A Bought result **on the tracked line** closes its reminder. Sourcing-case history
doesn't complete a different USO. GET /api/v1/follow-ups computes the list in
one SQLite snapshot. While visible, the page refreshes every 30 seconds and on
return. It does not send mail, run a daily job or write to the workbook.

Schema 7 adds tracking_followups for team snoozes only. Editors and admins PUT
/api/v1/follow-ups/{item_id} with the returned revision and snooze (boolean).
BEGIN IMMEDIATE rechecks the current UTC instant, procurement calendar day,
line evidence and snooze version. Stale writes return 409. Snoozes expire at the
next midnight in PROCUREMENT_TIMEZONE (default America/Chicago), or earlier on
a changed reminder basis. Restore is the same guarded operation with snooze=false.

## API and deployment

- Schema 6 adds two tables to the same SQLite database. Existing lines remain
  unlinked; linking one retains its previous due date as a manual cap.
  Back up before upgrading a shared service. Deploy client and server together.
- PUT /api/v1/tracking/{item_id}/vendors/{vendor_id}/claim takes claim (boolean)
  and expectedVersion from the contact. The account or, in account-free mode,
  an HttpOnly device cookie determines ownership. Server time controls expiry.
  Previously tried contacts are ineligible. Taking a hold is optional.
- POST /api/v1/tracking accepts vesselId and snapshotId as a pair. dueDate is
  the optional manual cap. PUT /api/v1/tracking/{item_id}/vessel takes vesselId,
  snapshotId and the watch's expectedVersion (zero for a new link). A write
  transaction verifies the current row and snapshot. Both PUTs require a
  version (428 if missing); conflicts return 409. Viewers cannot save changes.
- GET /api/v1/tracking?reviewOnly=true filters before pagination. The ordinary
  list also returns review_count. Detail includes watch, impacts when applicable,
  and per-contact claim metadata. A sheet row move with a unique match and
  unchanged date, port and source kind does not require approval again.
