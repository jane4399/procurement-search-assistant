"use client";

import { useCallback, useContext, useEffect, useRef, useState } from "react";
import { WorkspaceAccount } from "./auth-gate";
import { Icon } from "./workspace";
import "./follow-ups.css";

type Reminder = {
  id: string; uso_number: string; item_number: string; query: string; vessel_name: string;
  reason: "deadline" | "schedule" | "exhausted" | "restock" | "reply";
  title: string; detail: string; due_date: string | null;
  revision: string; snoozed_until: string | null;
};
type Queue = {today: string; items: Reminder[]};
type Open = {onOpen: (id: string) => void};
type ListProps = Open & {
  queue: Queue; snoozed: boolean; saving: boolean; onChange: (item: Reminder) => void;
};

const endpoint = "/api/v1/follow-ups";
function dateLabel(date: string, today: string, full = false) {
  // These are procurement calendar days, not midnight UTC instants.
  return new Date(date + "T12:00:00Z").toLocaleDateString("en-US", {
    timeZone: "UTC", month: "short", day: "numeric", weekday: full ? "long" : undefined,
    year: full || today.slice(0, 4) !== date.slice(0, 4) ? "numeric" : undefined,
  });
}

export function FollowUpList({queue, snoozed, saving, onOpen, onChange}: ListProps) {
  const viewer = useContext(WorkspaceAccount)?.user.role === "viewer";
  const visible = queue.items.filter(item => !!item.snoozed_until === snoozed);
  if (!visible.length) return <p className="follow-empty">{snoozed ? "No snoozed items" : "No follow-ups due"}</p>;

  return <ol className="follow-list">
    {visible.map(item => {
      const identity = item.uso_number + " · Item " + item.item_number;
      return <li key={item.id} data-reason={item.reason}>
        <button type="button" className="follow-open" onClick={() => onOpen(item.id)}
          aria-label={`Open ${identity} · ${item.query} · ${item.title}`}>
          <span className="follow-task">
            <strong>{item.title}</strong>
            {item.detail && <span>{item.detail}</span>}
          </span>
          <span className="follow-line">
            <strong>{item.query}</strong>
            <span>{identity}{item.vessel_name && " · " + item.vessel_name}</span>
          </span>
          <span className="follow-date">
            {item.due_date && <time dateTime={item.due_date}>Due {dateLabel(item.due_date, queue.today)}</time>}
            {item.snoozed_until && <time dateTime={item.snoozed_until}>Back {dateLabel(item.snoozed_until, queue.today)}</time>}
          </span>
          <Icon name="right" />
        </button>
        {!viewer && <button type="button" className="follow-action" disabled={saving}
          aria-label={`${snoozed ? "Restore" : "Snooze"} ${identity} for the team`}
          onClick={() => onChange(item)}>
          <Icon name={snoozed ? "restore" : "clock"} />{snoozed ? "Restore" : "Snooze"}
        </button>}
      </li>;
    })}
  </ol>;
}

export function FollowUps({onOpen}: Open) {
  const [queue, setQueue] = useState<Queue>();
  const [snoozed, setSnoozed] = useState(false);
  const [saving, setSaving] = useState(false);
  const [notice, setNotice] = useState("");
  const [error, setError] = useState("");
  const [choice, setChoice] = useState<Reminder>();
  const dialog = useRef<HTMLDialogElement>(null);
  const active = useRef<AbortController | null>(null);

  const sync = useCallback(async (item?: Reminder) => {
    if (active.current && !item) return;
    active.current?.abort();
    const request = new AbortController();
    active.current = request;
    const {signal} = request;
    if (item) { setSaving(true); setNotice(""); }
    try {
      const result = item ? await fetch(endpoint + "/" + encodeURIComponent(item.id), {
        signal, method:"PUT", headers:{"Content-Type":"application/json"},
        body: JSON.stringify({revision:item.revision, snooze:!item.snoozed_until}),
      }) : await fetch(endpoint, {cache:"no-store", signal});
      const stale = item && [409, 404].includes(result.status);
      const response = stale ? await fetch(endpoint, {cache:"no-store", signal}) : result;
      if (!response.ok) {
        if (response.status === 404) throw new Error("Follow-ups unavailable. Restart the updated server.");
        if (response.status === 403) throw new Error("You don’t have permission to update team follow-ups.");
        throw new Error(item ? "Could not confirm the update. Refresh to check." : "Could not refresh follow-ups.");
      }
      const latest = await response.json() as Queue;
      if (!Array.isArray(latest.items) || !latest.today) throw new Error("Follow-ups unavailable. Check your server version.");
      if (signal.aborted) return;
      setQueue(latest);
      setError("");
      if (stale) setNotice("Item changed. Review the latest queue before trying again.");
      else if (item) setNotice(item.uso_number + " · Item " + item.item_number +
        (item.snoozed_until ? " restored." : " snoozed for the team until tomorrow."));
    } catch (err) {
      if (!signal.aborted) setError(err instanceof Error ? err.message : "Could not refresh follow-ups.");
    } finally {
      if (active.current === request) {active.current = null; setSaving(false);}
    }
  }, []);

  useEffect(() => {
    const refresh = () => {if (document.visibilityState === "visible") void sync();};
    const initial = window.setTimeout(() => void sync(), 0);
    const timer = window.setInterval(refresh, 30_000);
    document.addEventListener("visibilitychange", refresh);
    return () => {
      window.clearTimeout(initial);
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", refresh);
      active.current?.abort();
      active.current = null;
    };
  }, [sync]);

  useEffect(() => { if (choice) dialog.current?.showModal(); }, [choice]);

  const count = queue?.items.filter(item => !item.snoozed_until).length ?? 0;
  return <section className="follow" aria-label="Team follow-ups">
    <div className="follow-bar">
      <div className="follow-switch">
        {[false,true].map(later => <button key={String(later)} type="button" aria-pressed={snoozed === later}
          onClick={() => { setSnoozed(later); setNotice(""); }}>
          {later ? "Snoozed" : "Due now"}
          {queue && <span>{later ? queue.items.length-count : count}</span>}
        </button>)}
      </div>
      {queue && <time dateTime={queue.today}>{dateLabel(queue.today, queue.today, true)}</time>}
      <button className="shell-icon" type="button" aria-label="Refresh follow-ups" title="Refresh follow-ups"
        disabled={saving} onClick={() => {setNotice(""); void sync();}}><Icon name="refresh" /></button>
    </div>
    {error && <div className="notice warning-notice" role="alert">{error}</div>}
    {notice && <div className="follow-notice" role="status">{notice}
      <button className="shell-icon" aria-label="Dismiss" onClick={() => setNotice("")}><Icon name="close" /></button>
    </div>}
    {!error && !queue && <p role="status" className="follow-empty">Loading follow-ups…</p>}
    {queue && <FollowUpList queue={queue} snoozed={snoozed} onOpen={onOpen} saving={saving || !!error}
      onChange={item => item.snoozed_until ? void sync(item) : setChoice(item)} />}
    <dialog ref={dialog} className="follow-confirm" aria-labelledby="follow-question" onClose={() => setChoice(undefined)}>
      <h2 id="follow-question">Snooze for everyone until tomorrow?</h2>
      {choice && <p>{choice.uso_number} · Item {choice.item_number} · {choice.query}</p>}
      <form method="dialog">
        <button type="submit" className="secondary-button">Cancel</button>
        <button type="submit" className="primary-button" onClick={() => {if (choice) void sync(choice);}}>Snooze for team</button>
      </form>
    </dialog>
  </section>;
}
