"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import "./vendor-notes.css";

type NoteRecord = { vendor_id: string; note: string; version: number; updated_at: string | null };
type NotePayload = { note?: NoteRecord; detail?: string | { code?: string; message?: string; current?: NoteRecord } };

function validNote(value: NoteRecord | undefined, vendorId: string): value is NoteRecord {
  return !!value && value.vendor_id === vendorId && typeof value.note === "string" && Number.isSafeInteger(value.version) && value.version >= 0;
}

function responseMessage(data: NotePayload, fallback: string): string {
  return typeof data.detail === "string" ? data.detail : data.detail?.message || fallback;
}

export function VendorNotesEditor({ vendorId, initialNote, onSaved, readOnly = false }: {
  vendorId: string; initialNote: string; onSaved: () => void | Promise<void>; readOnly?: boolean;
}) {
  const [base, setBase] = useState<NoteRecord | null>(null);
  const [draft, setDraft] = useState(initialNote);
  const [remote, setRemote] = useState<NoteRecord | null>(null);
  const [saving, setSaving] = useState(false);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [lastSynced, setLastSynced] = useState("");
  const baseRef = useRef<NoteRecord | null>(null);
  const draftRef = useRef(initialNote);
  const mounted = useRef(false);
  const savingLock = useRef(false);
  const readRevision = useRef(0);
  const readController = useRef<AbortController | null>(null);
  const endpoint = `/api/v1/vendors/${encodeURIComponent(vendorId)}/note`;

  const acceptBase = useCallback((note: NoteRecord, replaceDraft: boolean) => {
    baseRef.current = note;
    setBase(note);
    if (replaceDraft) { draftRef.current = note.note; setDraft(note.note); }
    setRemote(null);
  }, []);

  const refresh = useCallback(async () => {
    if (savingLock.current) return;
    readController.current?.abort();
    const controller = new AbortController();
    readController.current = controller;
    const revision = ++readRevision.current;
    try {
      const response = await fetch(endpoint, { cache: "no-store", credentials: "same-origin", signal: controller.signal });
      const data: NotePayload = await response.json();
      if (!response.ok) throw new Error(responseMessage(data, "Could not sync notes. Try again."));
      if (!validNote(data.note, vendorId)) throw new Error("Cannot verify the latest notes. Sync again.");
      if (!mounted.current || controller.signal.aborted || revision !== readRevision.current || savingLock.current) return;
      const previous = baseRef.current;
      if (previous && data.note.version < previous.version) throw new Error("Outdated notes. Reopen this profile.");
      if (!previous || (data.note.version > previous.version && draftRef.current === previous.note)) {
        acceptBase(data.note, true);
      } else if (data.note.version > previous.version) {
        // Keep both the draft and the version it was based on. Never silently
        // rebase an unsaved edit onto somebody else's update.
        setRemote(data.note);
      }
      setLastSynced(new Date().toLocaleTimeString("en-US", { hour: "2-digit", minute: "2-digit", second: "2-digit" }));
      setError("");
    } catch (failure) {
      if (mounted.current && !controller.signal.aborted && revision === readRevision.current) {
        setError(failure instanceof Error ? failure.message : "Sync failed. Draft kept.");
      }
    } finally {
      if (mounted.current && !controller.signal.aborted && revision === readRevision.current) setLoading(false);
    }
  }, [acceptBase, endpoint, vendorId]);

  useEffect(() => {
    mounted.current = true;
    const initial = window.setTimeout(() => { void refresh(); }, 0);
    let timer: ReturnType<typeof setInterval> | undefined;
    const visibleRefresh = () => { if (!document.hidden) void refresh(); };
    const visibilityChanged = () => {
      if (timer) clearInterval(timer);
      timer = undefined;
      if (!document.hidden) { void refresh(); timer = setInterval(visibleRefresh, 15000); }
      else { readController.current?.abort(); readRevision.current += 1; }
    };
    if (!document.hidden) timer = setInterval(visibleRefresh, 15000);
    window.addEventListener("focus", visibleRefresh);
    document.addEventListener("visibilitychange", visibilityChanged);
    return () => {
      mounted.current = false;
      clearTimeout(initial);
      if (timer) clearInterval(timer);
      readController.current?.abort();
      readRevision.current += 1;
      window.removeEventListener("focus", visibleRefresh);
      document.removeEventListener("visibilitychange", visibilityChanged);
    };
  }, [refresh]);

  async function saveNote() {
    const expected = baseRef.current;
    if (readOnly || !expected || savingLock.current || remote) return;
    const submitted = draftRef.current;
    savingLock.current = true;
    readController.current?.abort();
    readRevision.current += 1;
    setSaving(true); setError(""); setNotice("");
    try {
      const response = await fetch(endpoint, { method: "PUT", credentials: "same-origin", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ note: submitted, expectedVersion: expected.version }) });
      const data: NotePayload = await response.json();
      if (!mounted.current) return;
      if (response.status === 409 && typeof data.detail === "object" && data.detail.code === "version_conflict" && validNote(data.detail.current, vendorId)) {
        setRemote(data.detail.current);
        return;
      }
      if (!response.ok) throw new Error(responseMessage(data, "Could not save. Draft kept."));
      if (!validNote(data.note, vendorId)) throw new Error("Save unconfirmed. Sync to check. Draft kept.");
      acceptBase(data.note, true);
      setNotice("Notes saved.");
      setLastSynced(new Date().toLocaleTimeString("en-US", { hour: "2-digit", minute: "2-digit", second: "2-digit" }));
      // Refreshing the surrounding profile is not part of the successful note
      // transaction; a failure there must not report the note as unsaved.
      void Promise.resolve().then(onSaved).catch(() => {});
    } catch (failure) {
      if (mounted.current) setError(failure instanceof Error ? failure.message : "Save unconfirmed. Sync to check. Draft kept.");
    } finally {
      savingLock.current = false;
      if (mounted.current) { setSaving(false); setLoading(false); }
    }
  }

  if (readOnly) return <div className="vendor-notes-editor" aria-busy={loading}>
    <p style={{ whiteSpace: "pre-wrap", overflowWrap: "anywhere" }}>
      {(remote?.note ?? base?.note ?? initialNote) || (loading ? "Loading notes…" : "No notes")}
    </p>
    {error && <p className="vendor-notes-error" role="alert">{error}</p>}
    <div className="vendor-notes-actions">
      <button type="button" className="text-button" disabled={loading} onClick={() => void refresh()}>Sync notes</button>
    </div>
  </div>;

  return <div className="vendor-notes-editor">
    <div className="vendor-notes-sync">
      <span>{loading ? "Loading…" : !base ? "Saving unavailable" : draft !== base.note ? "Unsaved changes" : `Last synced ${lastSynced}`}</span>
      <button type="button" className="text-button" disabled={saving} onClick={() => void refresh()}>Sync notes</button>
    </div>
    <textarea aria-label="My notes draft" className="note-area" maxLength={2000} value={draft} disabled={saving || !base}
      onChange={(event) => { draftRef.current = event.target.value; setDraft(event.target.value); setNotice(""); }} />
    {remote && <div className="vendor-notes-conflict" role="alert">
      <strong>Not saved. Someone else updated these notes:</strong>
      <pre aria-label="Latest server notes">{remote.note || "(No notes)"}</pre>
      <div><button type="button" className="secondary-button" disabled={saving} onClick={() => { acceptBase(remote, true); setNotice("Draft discarded. Latest notes loaded."); }}>Discard draft and use latest</button>
        <button type="button" className="secondary-button" disabled={saving} onClick={() => { acceptBase(remote, false); setNotice("Draft kept. Saving will replace the latest notes."); }}>Keep my draft</button></div>
    </div>}
    {error && <p className="vendor-notes-error" role="alert">{error}</p>}
    {notice && <p className="vendor-notes-notice" role="status">{notice}</p>}
    <div className="vendor-notes-actions"><button type="button" className="secondary-button" disabled={saving || !base || !!remote || draft === base.note} onClick={() => void saveNote()}>{saving ? "Saving…" : "Save note"}</button></div>
  </div>;
}
