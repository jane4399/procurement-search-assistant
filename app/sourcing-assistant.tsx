"use client";

import { useEffect, useId, useRef, useState, type FormEvent } from "react";
import type { RankedVendor, SearchRequest } from "./use-vendor-search";
import { DecisionBrief } from "./decision-brief";
import "./sourcing-assistant.css";

const shortcuts = [
  ["plan", "Plan & draft"], ["history", "Past cases"], ["compare", "Compare top 3"], ["price", "Lowest total"],
  ["delivery", "Check delivery"], ["alternatives", "Find backups"], ["rfq", "Draft RFQ"],
] as const;
type Shortcut = typeof shortcuts[number][0];
type Context = { search: SearchRequest; trackingId?: never } | { trackingId: string; search?: never };
type Props = Context & { onVendor: (id: string) => void };
type Evidence = Pick<RankedVendor, "id" | "name" | "registered" | "score" | "reasons" | "delivery"> & {
  quote: { packs: number; received: number; packUnit: string; packSize: number; unit: string;
    extra: number; unitPrice: number; currency: string; total: number } | null;
  priceDate: string | null;
};
type Reply = {
  answer: string; mode: "ai" | "local" | "shortcut" | "fallback" | "case_model" | "case_fallback"; intent: Shortcut | "recommend" | "clarify";
  vendors: Evidence[]; draft: string | null; brief?: unknown;
};
type Turn = Reply & { question: string; id: number };

const modes = { case_model: "Local model", case_fallback: "No model selection · Closest match", ai: "Cloud intent · Local evidence", local: "", shortcut: "", fallback: "Cloud unavailable · Local match" };
const deliveryLabels = { green: "Early", yellow: "On deadline", red: "Late", unknown: "Unknown" };
const number = new Intl.NumberFormat("en-US", { maximumFractionDigits: 6 });

function VendorEvidence({ vendor, onVendor }: { vendor: Evidence; onVendor: Props["onVendor"] }) {
  const { quote, delivery, reasons } = vendor;
  return <article className="sa-vendor">
    <div className="sa-vendor-heading">
      <button type="button" onClick={() => onVendor(vendor.id)}>{vendor.name} ↗</button>
      <strong title="Sourcing score out of 100">{vendor.score.toFixed(2)} / 100</strong>
    </div>
    <small>{vendor.registered ? "Registered" : "External"} · {reasons[0] || "Availability unconfirmed"}</small>
    <div className="sa-metrics">
      <span>Pack total <b>{quote?.total != null ? quote.currency + " " + quote.total.toFixed(2) : "Unknown"}</b></span>
      <span>Delivery <b data-arrival={delivery.status}>{deliveryLabels[delivery.status]} {delivery.arrival_date}</b></span>
    </div>
    {quote?.total != null && <small>{number.format(quote.packs)} × {number.format(quote.packSize)} {quote.packUnit}
      {" = "}{number.format(quote.received)} {quote.unit.toUpperCase()} · {number.format(quote.extra)} extra · {quote.currency} {number.format(quote.unitPrice)}/{quote.unit.toUpperCase()}
      {vendor.priceDate && " · Observed " + vendor.priceDate}</small>}
    <details><summary>Evidence &amp; delivery</summary>
      <ul>{reasons.slice(1).map(reason => <li key={reason}>{reason}</li>)}<li>{delivery.reason}</li></ul>
    </details>
  </article>;
}

function RfqDraft({ text }: { text: string }) {
  const [status, setStatus] = useState("");
  const draft = useRef<HTMLTextAreaElement>(null);
  async function copy() {
    try {
      await navigator.clipboard.writeText(text);
      setStatus("Copied");
    } catch {
      draft.current?.select();
      setStatus("Text selected. Copy it manually.");
    }
  }
  return <div className="sa-draft">
    <textarea ref={draft} value={text} rows={7} aria-label="RFQ draft" readOnly />
    <button type="button" className="secondary-button" onClick={copy}>Copy draft</button>
    <span role="status">{status}</span>
  </div>;
}

function Conversation({ search, trackingId, onVendor }: Props) {
  const [question, setQuestion] = useState("");
  const [cloud, setCloud] = useState("");
  const [consent, setConsent] = useState(false);
  const [turns, setTurns] = useState<Turn[]>([]);
  const [caseModel, setCaseModel] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const sequence = useRef(0);
  const active = useRef<AbortController | null>(null);
  const list = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const controller = new AbortController();
    fetch("/api/v1/assistant/status", { signal: controller.signal })
      .then(async response => response.ok ? await response.json() as { provider?: string; localCaseModel?: boolean } : null)
      .then(status => {
        if (controller.signal.aborted) return;
        setCaseModel(status?.localCaseModel === true);
        if (status?.provider === "azure") setCloud("Azure OpenAI");
        if (status?.provider === "openai") setCloud("OpenAI");
      }).catch(() => { /* Status is optional. The safe default is local. */ });
    return () => { controller.abort(); active.current?.abort(); };
  }, []);
  useEffect(() => {
    const history = list.current;
    const latest = history?.lastElementChild;
    if (history && latest) history.scrollTop += latest.getBoundingClientRect().top - history.getBoundingClientRect().top;
  }, [turns]);

  async function ask(text: string, shortcut?: Shortcut, useLocalCases = false) {
    if (!text.trim() || active.current) return;
    const controller = new AbortController();
    active.current = controller;
    setBusy(true);
    setError("");
    const useAi = !!cloud && consent && !shortcut && !useLocalCases;
    setConsent(false);
    try {
      const response = await fetch("/api/v1/assistant/ask", {
        method: "POST", signal: controller.signal, headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ question: text.trim(), shortcut, search, trackingId, useAi, useLocalCases }),
      });
      const result = await response.json() as Reply & { detail?: unknown };
      if (controller.signal.aborted) return;
      if (!response.ok || typeof result?.answer !== "string" || !Array.isArray(result.vendors)) {
        setError(typeof result?.detail === "string" ? result.detail : "No answer available. Refresh the item and try again.");
        return;
      }
      const turn: Turn = { ...result, id: ++sequence.current, question: text.trim() };
      setTurns(old => [...old.slice(-4), turn]);
      if (!shortcut) setQuestion("");
    } catch {
      if (!controller.signal.aborted) setError("Assistant unavailable. Check your connection and try again.");
    } finally {
      active.current = null;
      if (!controller.signal.aborted) setBusy(false);
    }
  }

  function submit(event: FormEvent) {
    event.preventDefault();
    void ask(question);
  }
  return <div className="sa-panel">
    <div className="sa-about">
      <span>{trackingId || search?.excludeTriedFor ? "Scope: untried candidates" : "Current search"}{!cloud && " · Local mode"}</span>
      {!!turns.length && <button type="button" className="text-button" disabled={busy} onClick={() => setTurns([])}>Clear chat</button>}
    </div>
    {!!turns.length && <div className="sa-history" role="log" aria-label="Sourcing answers" ref={list}>
      {turns.map(turn => <div className="sa-turn" key={turn.id}>
        <div className="sa-question">{turn.question}</div>
        <div className="sa-answer">{modes[turn.mode] && <small>{modes[turn.mode]}</small>}<p>{turn.answer}</p></div>
        {turn.brief != null && <DecisionBrief data={turn.brief} onVendor={onVendor} tracked={!!trackingId || !!search?.excludeTriedFor}
          view={turn.intent === "history" ? "history" : "plan"} />}
        {!!turn.vendors.length && <div className="sa-evidence">{turn.vendors.map(vendor =>
          <VendorEvidence vendor={vendor} key={vendor.id} onVendor={onVendor} />)}</div>}
        {turn.draft && <RfqDraft text={turn.draft} />}
      </div>)}
    </div>}
    <div className="sa-actions">{shortcuts.map(([id, label]) =>
      <button type="button" key={id} disabled={busy} onClick={() => void ask(label, id)}>{label}</button>)}</div>
    <form onSubmit={submit}>
      <div className="sa-entry">
        <input value={question} maxLength={500} autoComplete="off" aria-label="Question about this item"
          placeholder="Question about this item" disabled={busy} onChange={event => { setQuestion(event.target.value); setConsent(false); }} />
        <button type="submit" disabled={!question.trim() || busy}>{busy ? "Checking…" : "Ask"}</button>
      </div>
      {caseModel && <div className="sa-actions">
        <button type="button" disabled={busy || !question.trim()} onClick={() => void ask(question, undefined, true)}>Ask local model about past cases</button>
        <span>Local only: question, product descriptions, dates and outcomes.</span>
      </div>}
      {cloud && <label className="sa-consent"><input type="checkbox" checked={consent} disabled={busy || !question.trim()}
        onChange={event => setConsent(event.target.checked)} />
        Send this question only to {cloud} to identify intent. Omit confidential details. Quick actions stay local.
      </label>}
    </form>
    {error && <p className="sa-error" role="alert">{error}</p>}
  </div>;
}

export function SourcingAssistant(props: Props) {
  const [open, setOpen] = useState(false);
  const panel = useId();
  return <section className="sa-shell" aria-label="Sourcing assistant">
    <button className="sa-toggle" type="button" aria-controls={panel} aria-expanded={open} onClick={() => setOpen(!open)}>
      <svg width="21" height="21" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinejoin="round" aria-hidden="true">
        <path d="M3 5a2 2 0 012-2h14a2 2 0 012 2v11a2 2 0 01-2 2H9l-5 4v-4a2 2 0 01-1-2z" />
        <path d="M7 9h10M7 13h6" />
      </svg>
      <span>Sourcing assistant</span>
      <b aria-hidden="true">{open ? "−" : "+"}</b>
    </button>
    <div id={panel} hidden={!open}>{open && <Conversation {...props} />}</div>
  </section>;
}
