"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import "./email-sync.css";

type ReviewStatus = "pending" | "approved" | "rejected";
type EvidenceResult = "Bought" | "Has it / Quoted" | "Can source" | "Out of stock" | "Doesn’t carry" | "No response";
type VendorOption = { id: string; name: string };
type SyncRun = {
  id: string; mailbox?: string; status: string; started_at: string; completed_at: string | null;
  messages: number; observations: number; skipped: number; error_code: string | null;
};
type SyncStatus = {
  runs: SyncRun[]; counts: Record<ReviewStatus, number>; configured: boolean;
  connection_status: string; read_only: boolean; read_messages_only: boolean;
  source_issues?: { mailbox: string; subject: string; received_at: string; issues: string[] }[];
};
export type EmailObservation = {
  id: string; version: number; mailbox: string; sender: string; subject: string; received_at: string;
  vendor_id: string | null; vendor_name: string | null; product_description: string;
  impa_code: string; result: EvidenceResult | null; actual_price: number | null; currency: string;
  unit: string; quantity: number | null; restock_date: string | null; restock_text: string;
  source_locator: unknown; evidence_text: string; issues: string[]; status: ReviewStatus; confidence: string | number;
};
type ReviewDraft = { vendorId: string; result: EvidenceResult | ""; version: number };
type AuthStatus = { enabled: boolean; user?: { role?: string } | null };
const PAGE_SIZE = 25;
const RESULTS: EvidenceResult[] = ["Bought", "Has it / Quoted", "Can source", "Out of stock", "Doesn’t carry", "No response"];
const STATUS_LABELS: Record<ReviewStatus, string> = { pending: "Pending review", approved: "Approved", rejected: "Rejected" };

function canReview(status: AuthStatus | null): boolean {
  return status?.enabled === false || (status?.enabled === true && ["admin", "editor"].includes(status.user?.role ?? ""));
}

function displayDate(value: string | null | undefined): string {
  if (!value) return "Unknown";
  // Calendar dates must not shift to the previous day in a US timezone.
  if (/^\d{4}-\d{2}-\d{2}$/.test(value)) return value;
  const parsed = new Date(value);
  return Number.isNaN(parsed.getTime()) ? "Unknown" : parsed.toLocaleString("en-US", { month: "short", day: "numeric", year: "numeric", hour: "2-digit", minute: "2-digit" });
}

function displayPrice(row: EmailObservation): string {
  if (row.actual_price === null || !Number.isFinite(row.actual_price)) return "Unknown";
  // Currency/unit are source facts, not assumptions. A missing currency stays unknown.
  return `${row.actual_price.toLocaleString("en-US", { maximumFractionDigits: 4 })} ${row.currency || "(currency unknown)"}${row.unit ? ` / ${row.unit}` : " / unit unknown"}`;
}

function sourceLabel(value: unknown): string {
  if (typeof value === "string") return value.slice(0, 600) || "Email body";
  if (!value || typeof value !== "object") return "Email body";
  const source = value as Record<string, unknown>;
  const text = (key: string) => typeof source[key] === "string" || typeof source[key] === "number" ? String(source[key]).slice(0, 220) : "";
  return [text("attachment_name") || text("filename") || text("attachment"), text("sheet") || text("sheet_name"), text("row") ? `Row ${text("row")}` : "", text("page") ? `Page ${text("page")}` : "", text("folder")].filter(Boolean).join(" · ") || "Email body";
}

function messageFrom(error: unknown): string { return error instanceof Error ? error.message : "The request did not complete. Please try again."; }

class EmailHttpError extends Error {
  constructor(readonly status: number, message: string) { super(message); this.name = "EmailHttpError"; }
}

async function emailRequest<T>(path: string, options: RequestInit = {}): Promise<T> {
  const response = await fetch(path, { credentials: "same-origin", cache: "no-store", ...options });
  const payload: unknown = await response.json().catch(() => null);
  if (!response.ok) {
    const detail = payload && typeof payload === "object" ? (payload as { detail?: unknown }).detail : null;
    const message = typeof detail === "string" ? detail : detail && typeof detail === "object" && "message" in detail && typeof detail.message === "string" ? detail.message : `Request failed (${response.status}). Please try again.`;
    throw new EmailHttpError(response.status, message.slice(0, 350));
  }
  if (!payload || typeof payload !== "object") throw new Error("Unexpected server response. Refresh and try again.");
  return payload as T;
}

export function EmailSync({ vendors, onApproved }: { vendors: VendorOption[]; onApproved?: () => void }) {
  const [sync, setSync] = useState<SyncStatus | null>(null);
  const [auth, setAuth] = useState<AuthStatus | null>(null);
  const [rows, setRows] = useState<EmailObservation[]>([]);
  const [total, setTotal] = useState(0);
  const [filter, setFilter] = useState<ReviewStatus>("pending");
  const [page, setPage] = useState(0);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [drafts, setDrafts] = useState<Record<string, ReviewDraft>>({});
  const [busy, setBusy] = useState(false);
  const [conflict, setConflict] = useState(false);
  const mounted = useRef(false);
  const lock = useRef(false);
  const controller = useRef<AbortController | null>(null);
  const generation = useRef(0);

  const refresh = useCallback(async () => {
    if (lock.current) return;
    controller.current?.abort();
    const request = new AbortController();
    controller.current = request;
    const revision = ++generation.current;
    setLoading(true);
    try {
      const [state, observations, session] = await Promise.all([
        emailRequest<SyncStatus>("/api/v1/email-sync/status", { signal: request.signal }),
        emailRequest<{ items: EmailObservation[]; total: number }>(`/api/v1/email-sync/observations?status=${filter}&limit=${PAGE_SIZE}&offset=${page * PAGE_SIZE}`, { signal: request.signal }),
        emailRequest<AuthStatus>("/api/v1/auth/status", { signal: request.signal }),
      ]);
      if (!mounted.current || request.signal.aborted || generation.current !== revision) return;
      setSync(state); setRows(observations.items); setTotal(observations.total); setAuth(session);
      setDrafts({}); setConflict(false); setError("");
      if (page > 0 && observations.items.length === 0 && observations.total <= page * PAGE_SIZE) setPage(Math.max(0, Math.ceil(observations.total / PAGE_SIZE) - 1));
    } catch (failure) {
      if (!mounted.current || request.signal.aborted || generation.current !== revision) return;
      setError(messageFrom(failure)); setAuth(null);
    } finally {
      if (controller.current === request) controller.current = null;
      if (mounted.current && generation.current === revision) setLoading(false);
    }
  }, [filter, page]);

  useEffect(() => {
    mounted.current = true;
    const start = window.setTimeout(() => void refresh(), 0);
    return () => { window.clearTimeout(start); mounted.current = false; controller.current?.abort(); };
  }, [refresh]);

  // No background refresh of editable rows: a review is based on its displayed
  // version. The server is authoritative and rejects concurrent reviews with 409.
  const allowed = canReview(auth);
  const controlsDisabled = busy || loading || conflict || !allowed;
  const knownVendors = new Set(vendors.map((vendor) => vendor.id));

  function changeDraft(row: EmailObservation, change: Partial<ReviewDraft>) {
    setDrafts(previous => {
      const base = previous[row.id] ?? { vendorId: row.vendor_id ?? "", result: "" as const, version: row.version };
      return { ...previous, [row.id]: { ...base, ...change } };
    });
    setNotice("");
  }

  async function review(row: EmailObservation, decision: "approve" | "reject") {
    if (lock.current || controlsDisabled || row.status !== "pending") return;
    const draft = drafts[row.id];
    if (decision === "approve" && (!draft || !knownVendors.has(draft.vendorId) || !RESULTS.includes(draft.result as EvidenceResult))) return;
    if (!Number.isInteger(row.version) || row.version < 1) { setError("This observation has no valid version. Refresh before reviewing it."); return; }
    lock.current = true; setBusy(true); setError(""); setNotice("");
    controller.current?.abort(); ++generation.current;
    let succeeded = false;
    try {
      await emailRequest(`/api/v1/email-sync/observations/${encodeURIComponent(row.id)}/review`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ expectedVersion: draft?.version ?? row.version, decision, ...(decision === "approve" ? { vendor_id: draft!.vendorId, result: draft!.result } : {}) }),
      });
      if (!mounted.current) return;
      succeeded = true;
      setNotice(decision === "approve" ? "Evidence approved. Vendor records updated." : "Evidence rejected.");
      if (decision === "approve") onApproved?.();
    } catch (failure) {
      if (!mounted.current) return;
      if (failure instanceof EmailHttpError && failure.status === 409) {
        setConflict(true);
        setError("Another user already changed this record. Review not saved. No automatic retry. Refresh to review.");
      } else {
        setError(messageFrom(failure));
        if (failure instanceof EmailHttpError && [401, 403].includes(failure.status)) setAuth(null);
      }
    } finally {
      lock.current = false;
      if (mounted.current) { setBusy(false); if (succeeded) void refresh(); }
    }
  }

  const successful = sync?.runs.find(run => ["success", "completed", "succeeded"].includes(run.status));

  const hasPrice = rows.some(row => row.actual_price !== null);
  const hasRestock = rows.some(row => row.restock_date || row.restock_text);
  const reviewing = filter === "pending" && rows.length > 0 && allowed;
  return <section className="panel-section email-sync" aria-label="Email evidence">
    <div className="email-sync-toolbar">
      <span>Mailbox: <strong>{!sync ? "Unknown" : sync.configured ? "Configured" : "Not configured"}</strong></span>
      {sync?.configured && sync.read_only && <span>Read-only</span>}
      {(successful || sync?.configured) && <span>Last successful read: <strong>{successful ? displayDate(successful.completed_at) : "Not recorded"}</strong> {successful?.mailbox}</span>}
      <button type="button" className="secondary-button" disabled={busy || loading} onClick={() => void refresh()}>{loading ? "Loading…" : "Refresh evidence"}</button>
    </div>
    {error && <div className="email-error" role="alert">{error}</div>}
    {notice && <div className="email-notice" role="status">{notice}</div>}
    <EmailPreview />
    <div className="email-status-tabs" role="group" aria-label="Evidence status">
      {(["pending", "approved", "rejected"] as const).map(status =>
        <button type="button" key={status} aria-pressed={filter === status} disabled={busy}
          onClick={() => { if (!lock.current) { setFilter(status); setPage(0); setNotice(""); } }}>
          {STATUS_LABELS[status]} <span>{sync?.counts[status] ?? "—"}</span>
        </button>)}
    </div>
    {!allowed && !loading && <p className="email-permission-note">Read-only view. Only editors and administrators can review evidence.</p>}
    {!loading && (reviewing || hasPrice || hasRestock) && <div className="email-review-notes">
      {reviewing && <span>Approvals affect recommendations.</span>}
      {hasPrice && <span>Price alone does not confirm stock.</span>}
      {hasRestock && <span>Restock is not delivery.</span>}
    </div>}
    <div className="email-evidence-list" aria-busy={loading || busy}>
      {loading && <p role="status" className="email-empty">Loading evidence…</p>}
      {!loading && !rows.length && !error && <div className="email-empty">{filter === "pending" ? "No evidence awaiting review." : `No ${filter} evidence.`}</div>}
      {rows.map(row => {
        const draft = drafts[row.id];
        const vendorId = draft?.vendorId ?? row.vendor_id ?? "";
        const approvable = !!draft && knownVendors.has(draft.vendorId) && RESULTS.includes(draft.result as EvidenceResult);
        return <article className="email-observation" key={`${row.id}:${row.version}`}>
          <header>
            <div>
              <h3>{row.product_description || (row.impa_code ? `IMPA ${row.impa_code}` : "Unidentified product")}</h3>
              <span>{row.vendor_name || "Unmatched vendor"}</span>
              {row.product_description && row.impa_code && <span className="email-impa">IMPA {row.impa_code}</span>}
            </div>
            <span className={`email-state ${row.status}`}>{STATUS_LABELS[row.status]}</span>
          </header>
          <dl className="email-facts">
            <div><dt>Reported result</dt><dd>{row.result || "Unknown"}</dd></div>
            <div><dt>Price</dt><dd>{displayPrice(row)}</dd></div>
            <div><dt>Quantity</dt><dd>{row.quantity ?? "Unknown"}{row.quantity !== null && row.unit ? ` ${row.unit}` : ""}</dd></div>
            <div><dt>Restock date</dt><dd>{displayDate(row.restock_date)}</dd>{row.restock_text && <small>{row.restock_text}</small>}</div>
          </dl>
          <div className="email-source"><strong>{sourceLabel(row.source_locator)}</strong><span>{row.mailbox} · {displayDate(row.received_at)}</span><span>From: {row.sender || "Unknown"}</span><span>Subject: {row.subject || "No subject"}</span>{row.evidence_text && <blockquote>{row.evidence_text.slice(0, 1000)}</blockquote>}</div>
          {!!row.issues?.length && <ul className="email-issues" aria-label="Extraction issues">{row.issues.map((issue, index) => <li key={index}>{issue.replaceAll("_", " ")}</li>)}</ul>}
          {row.status === "pending" && <div className="email-review-form">
            <label className="field"><span>Confirm vendor</span>
              <select aria-label={`Vendor for ${row.product_description || row.impa_code}`} disabled={controlsDisabled}
                value={knownVendors.has(vendorId) ? vendorId : ""} onChange={event => changeDraft(row, { vendorId: event.target.value })}>
                <option value="">Select vendor</option>
                {vendors.map(vendor => <option key={vendor.id} value={vendor.id}>{vendor.name}</option>)}
              </select>
            </label>
            <label className="field"><span>Confirm result</span>
              <select aria-label={`Result for ${row.product_description || row.impa_code}`} disabled={controlsDisabled}
                value={draft?.result ?? ""} onChange={event => changeDraft(row, { result: event.target.value as EvidenceResult | "" })}>
                <option value="">Select supported result</option>
                {RESULTS.map(result => <option key={result} value={result}>{result === "Out of stock" ? "Out of stock (temporary)" : result}</option>)}
              </select>
            </label>
            <div className="email-review-actions"><button type="button" className="secondary-button" disabled={controlsDisabled} onClick={() => void review(row, "reject")}>Reject evidence</button><button type="button" className="primary-button" disabled={controlsDisabled || !approvable} onClick={() => void review(row, "approve")}>{busy ? "Saving…" : "Approve evidence"}</button></div>
          </div>}
        </article>;
      })}
    </div>
    {(total > PAGE_SIZE || page > 0) && <div className="pagination">
      <button type="button" className="secondary-button" disabled={busy || loading || page === 0} onClick={() => setPage(value => Math.max(0, value - 1))}>Previous</button>
      <span>Page {page + 1} of {Math.max(1, Math.ceil(total / PAGE_SIZE))}</span>
      <button type="button" className="secondary-button" disabled={busy || loading || (page + 1) * PAGE_SIZE >= total} onClick={() => setPage(value => value + 1)}>Next</button>
    </div>}
    <details className="email-run-history">
      <summary>Mailbox history</summary>
      {sync?.connection_status && <p>{sync.read_only && "Read-only mailbox · "}{sync.connection_status.replaceAll("_", " ")}</p>}
      <p>Excluded: {sync?.read_messages_only && "unread messages, "}UPO-only references without a product or IMPA code.</p>
      {sync?.runs.length ? <div className="email-run-scroll"><table>
        <thead><tr><th>Started</th><th>Mailbox</th><th>Status</th><th>Messages</th><th>Observations</th><th>Skipped</th></tr></thead>
        <tbody>{sync.runs.map(run => <tr key={run.id}>
          <td>{displayDate(run.started_at)}</td><td>{run.mailbox || "—"}</td><td>{run.status}{run.error_code ? ` · ${run.error_code}` : ""}</td>
          <td>{run.messages}</td><td>{run.observations}</td><td>{run.skipped}</td>
        </tr>)}</tbody>
      </table></div> : <p>No runs recorded.</p>}
    </details>
    {!!sync?.source_issues?.length && <details className="email-run-history email-source-issues">
      <summary>Source issues ({sync.source_issues.length})</summary>
      <p>Unsupported or ambiguous attachments are not used as inventory evidence.</p>
      {sync.source_issues.map((source, index) => <article key={`${source.mailbox}:${source.received_at}:${index}`}>
        <strong>{source.subject || "No subject"}</strong><span>{source.mailbox} · {displayDate(source.received_at)}</span>
        <ul>{source.issues.filter(issue => typeof issue === "string").map((issue, issueIndex) => <li key={issueIndex}>{issue.slice(0, 1000)}</li>)}</ul>
      </article>)}
    </details>}
  </section>;
}
const SAMPLE = `Product: Deck gloves; IMPA 190101; temporarily out of stock; expected restock: 2027-03-15
Product: Safety goggles; IMPA 190102; in stock; was USD 9.50/EA, now USD 11.00/EA
Product: Cotton rope; we no longer carry this item
PO 765432 is out of stock`;

type Extract = {
  product_description: string | null; impa_code: string | null; result: string | null;
  actual_price: number | null; currency: string | null; unit: string | null;
  restock_date: string | null; restock_text: string | null;
  evidence_text: string; source_locator: string; issues: string[];
};
type Preview = { observations: Extract[]; issues: string[] };
function isPreview(data: unknown): data is Preview {
  const messages = (items: unknown) => Array.isArray(items) && items.every(v => typeof v === "string");
  return !!data && typeof data === "object" && "issues" in data && messages(data.issues)
    && "observations" in data && Array.isArray(data.observations) && data.observations.every(row =>
      row && typeof row === "object" && typeof row.source_locator === "string" && typeof row.evidence_text === "string"
      && messages(row.issues) && (row.actual_price === null || Number.isFinite(row.actual_price))
      && [row.product_description, row.impa_code, row.result, row.currency, row.unit, row.restock_date, row.restock_text]
        .every(field => field === null || typeof field === "string"));
}
type PreviewState = { kind: "empty" | "loading" } | { kind: "error"; message: string } | { kind: "ready"; data: Preview };
function EmailPreview() {
  const [text, setText] = useState("");
  const [state, setState] = useState<PreviewState>({ kind: "empty" });
  const request = useRef<AbortController | null>(null);
  useEffect(() => () => request.current?.abort(), []);

  function change(value: string) {
    request.current?.abort();
    setText(value);
    setState({ kind: "empty" });
  }
  async function preview() {
    request.current?.abort();
    const active = new AbortController();
    request.current = active;
    setState({ kind: "loading" });
    try {
      const data = await emailRequest<unknown>("/api/v1/email-sync/preview", {
        method: "POST", signal: active.signal, headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text }),
      });
      if (!isPreview(data)) throw new Error("Incomplete preview. Check the source text.");
      if (!active.signal.aborted) setState({ kind: "ready", data });
    } catch (e) {
      if (!active.signal.aborted) setState({ kind: "error", message: messageFrom(e) });
    }
  }

  return <details className="mail-preview" onToggle={e => { if (!e.currentTarget.open) change(""); }}>
    <summary>Preview vendor reply</summary>
    <p>Local preview only. No storage, import or AI sharing.</p>
    <textarea rows={5} maxLength={16000} autoComplete="off" spellCheck={false} aria-label="Vendor reply for preview"
      placeholder="Redacted reply, one product per line" value={text} onChange={e => change(e.target.value)} />
    <div className="toolbar-actions">
      <button type="button" disabled={!text.trim() || state.kind === "loading"} className="secondary-button"
        onClick={() => void preview()}>{state.kind === "loading" ? "Checking…" : "Check reply"}</button>
      <button type="button" className="text-button" disabled={!!text} onClick={() => change(SAMPLE)}>Load sample</button>
      <button type="button" className="text-button" disabled={!text} onClick={() => change("")}>Clear</button>
    </div>
    {state.kind === "error" && <p role="alert">{state.message}</p>}
    {state.kind === "ready" && <div role="status">
      <p><b>{state.data.observations.length} {state.data.observations.length === 1 ? "line" : "lines"} for review</b>
        {state.data.observations.some(row => row.restock_date || row.restock_text) && " · Restock is not delivery."}</p>
      {state.data.issues.map((issue, i) => <p key={i}>{issue}</p>)}
      {state.data.observations.map(row => <article key={row.source_locator}>
        <strong>{row.product_description} {row.impa_code && " · IMPA " + row.impa_code}</strong>
        <p>{row.result || "Stock unknown"} · {row.actual_price === null ? "Price unknown" :
          (row.currency || "Currency unknown") + " " + row.actual_price + "/" + (row.unit || "unit unknown")}
          {(row.restock_date || row.restock_text) && " · Restock: " + (row.restock_date || row.restock_text)}</p>
        {row.issues.map((issue, i) => <p className="mail-review-flag" key={i}>{issue}</p>)}
        <details><summary>Source · {row.source_locator}</summary><blockquote>{row.evidence_text}</blockquote></details>
      </article>)}
    </div>}
  </details>;
}
