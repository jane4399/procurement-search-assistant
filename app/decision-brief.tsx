import "./decision-brief.css";

type Candidate = {
  vendorId: string; vendorName: string; delivery: "green" | "yellow" | "red" | "unknown";
  arrival: string | null; total: number | null; currency: string | null; rationale: string; evidence: string[];
};
type Risk = {
  code: string; vendorId: string; title: string; detail: string;
  severity: "critical" | "warning" | "info"; evidenceIds: string[];
};
type Contact = { vendorId: string; vendorName: string; result: string };
type Hit = { caseId: string; product: string; date: string; reason: string; contacts: Contact[] };
type Brief = {
  next: Candidate | null; deadlineLabel: string; tradeoff: string; checked: number;
  guidance: string; risks: Risk[]; cases: Hit[];
};

function record(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}
function strings(value: unknown): value is string[] {
  return Array.isArray(value) && value.every(s => typeof s === "string");
}
function validBrief(b: unknown): b is Brief {
  if (!record(b) || !Number.isSafeInteger(b.checked) ||
      !strings([b.deadlineLabel, b.tradeoff, b.guidance])) return false;
  const n = b.next;
  return (n === null || (record(n) && strings([n.vendorId, n.vendorName, n.rationale]) && strings(n.evidence)
    && (n.delivery === "unknown" ? n.arrival === null :
      (n.delivery === "green" || n.delivery === "yellow" || n.delivery === "red") && typeof n.arrival === "string")
    && (n.total === null || Number.isFinite(n.total)) && (n.currency === null || typeof n.currency === "string")))
    && Array.isArray(b.risks) && b.risks.every((r: unknown) => record(r) && strings([r.code, r.vendorId, r.title, r.detail])
      && (r.severity === "critical" || r.severity === "warning" || r.severity === "info") && strings(r.evidenceIds))
    && Array.isArray(b.cases) && b.cases.every((c: unknown) => record(c) && strings([c.caseId, c.product, c.date, c.reason])
      && Array.isArray(c.contacts) && c.contacts.every((v: unknown) => record(v) && strings([v.vendorId, v.vendorName, v.result])));
}

const delivery = { green: "Early", yellow: "On cutoff", red: "Late", unknown: "Delivery unknown" };
const price = new Intl.NumberFormat("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
type Props = { schedulePending?: boolean; data: unknown; onVendor: (id: string) => void; tracked?: boolean; view?: "summary" | "history" | "plan" };

export function DecisionBrief({ data, onVendor, tracked, schedulePending, view = "summary" }: Props) {
  if (data === undefined || data === null) return null;
  if (!validBrief(data)) return <p role="alert">Unable to verify the recommendation. Refresh to retry.</p>;
  const { next, risks, cases, checked } = data;
  const historyOnly = view === "history";
  if ((!tracked && !checked) || (historyOnly && !cases.length)) return null;
  const leadRisk = risks.at(0);
  const badge = next ? (next.delivery === "red" ? "Ask about expedited delivery" : "Check first") : "Find alternatives";
  return <section className="buyer-brief" aria-label={historyOnly ? "Case evidence" : "Contact recommendation"}>
    {!historyOnly && <>
      <div className="buyer-meta"><b>{badge} · {checked} {tracked ? "untried" : checked === 1 ? "candidate" : "candidates"}</b>
        {data.deadlineLabel && !data.deadlineLabel.endsWith("· Not set") && <span>{data.deadlineLabel}</span>}</div>
      {next && <div className="buyer-top">
        <button type="button" onClick={() => onVendor(next.vendorId)}>{next.vendorName} ↗</button>
        <strong>{next.total === null ? "Price unknown" : (next.currency || "Unknown currency") + " " + price.format(next.total)}</strong>
        {schedulePending ? <span className="buyer-date buyer-unknown">Cutoff pending</span> :
          <span className={"buyer-date buyer-" + next.delivery}>{delivery[next.delivery]}{next.arrival && " · Est. " + next.arrival}</span>}
      </div>}
      {leadRisk && <p className={"buyer-alert buyer-" + leadRisk.severity}>{data.tradeoff || leadRisk.detail}</p>}
    </>}
    {(next || risks.length > 0 || cases.length > 0) && <details open={view !== "summary"}>
      <summary>{historyOnly ? "Sources" : "Evidence"}
        {!historyOnly && !!risks.length && " · " + risks.length + (risks.length === 1 ? " alert" : " alerts")}
        {!!cases.length && " · " + cases.length + (cases.length === 1 ? " past case" : " past cases")}</summary>
      {!historyOnly && next && <div className="buyer-reasons">
        {view === "summary" && <p>{data.guidance}</p>}
        <p>{next.rationale}</p>
        {next.evidence.map(line => <small key={line}>{line}</small>)}
        {next.total !== null && <small>Freight and tax unverified.</small>}
      </div>}
      {!historyOnly && risks.map(risk => <div key={risk.code + risk.vendorId} className="buyer-source">
        <button type="button" onClick={() => onVendor(risk.vendorId)}>{risk.title} ↗</button>
        <p>{risk.detail}</p>{!!risk.evidenceIds.length && <small>Records · {risk.evidenceIds.join(" · ")}</small>}
      </div>)}
      {cases.length > 0 && <p className="buyer-caution">Past cases · Current stock and terms unconfirmed</p>}
      {cases.map(hit => <div key={hit.caseId} className="buyer-source">
        <strong>{hit.product} · {hit.date}</strong>
        <small>{hit.reason} · Case {hit.caseId}</small>
        {hit.contacts.map(c => <div key={c.vendorId}>
          <button type="button" onClick={() => onVendor(c.vendorId)}>{c.vendorName} ↗</button> · {c.result}
        </div>)}
      </div>)}
    </details>}
  </section>;
}
