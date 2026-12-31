"use client";

import { createContext, Fragment, type FormEvent, type ReactNode, useCallback, useEffect, useRef, useState } from "react";
import "./auth-gate.css";

type AuthRole = "admin" | "editor" | "viewer";
type AuthUser = { id: string; username: string; display_name: string; role: AuthRole };
type AuthStatus = { enabled: boolean; setup_required: boolean; local_setup_allowed: boolean; user: AuthUser | null; access_url?: string };
type ManagedUser = AuthUser & { disabled: boolean; created_at: string; last_login_at: string | null };
type Invitation = { token: string; expires_at: string };
const ROLE_LABELS: Record<AuthRole, string> = { admin: "Administrator", editor: "Editor", viewer: "Viewer" };

export const WorkspaceAccount = createContext<{
  user: AuthUser; role: string; controls: ReactNode; team: ReactNode; closeTeam: () => void;
} | null>(null);

class AuthRequestError extends Error {
  constructor(readonly status: number, message: string) { super(message); this.name = "AuthRequestError"; }
}

function apiError(payload: unknown, fallback: string): string {
  if (!payload || typeof payload !== "object") return fallback;
  const detail = (payload as { detail?: unknown }).detail;
  if (typeof detail === "string") return detail.slice(0, 350);
  if (detail && typeof detail === "object" && "message" in detail && typeof detail.message === "string") return detail.message.slice(0, 350);
  if (Array.isArray(detail)) return detail.slice(0, 3).map((value: unknown) => {
    if (!value || typeof value !== "object") return "Please check your input";
    const issue = value as { loc?: unknown; msg?: unknown };
    const field = Array.isArray(issue.loc) ? issue.loc.filter((part) => typeof part === "string" && part !== "body").join(".") : "";
    // Deliberately never include validation `input` or context: it may contain a password.
    return `${field ? `${field}: ` : ""}${typeof issue.msg === "string" ? issue.msg.slice(0, 160) : "Please check your input"}`;
  }).join("; ");
  return fallback;
}

async function authRequest<T>(path: string, options: RequestInit = {}): Promise<T> {
  const response = await fetch(`/api/v1/auth${path}`, { credentials: "same-origin", cache: "no-store", ...options });
  const payload: unknown = await response.json().catch(() => null);
  if (!response.ok) throw new AuthRequestError(response.status, apiError(payload, `Request failed (${response.status}). Please try again.`));
  if (!payload || typeof payload !== "object") throw new Error("Invalid authentication response. Please try again. Procurement data remains locked.");
  return payload as T;
}

function postAuth<T>(path: string, data: unknown): Promise<T> {
  return authRequest(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(data) });
}

function parseStatus(data: AuthStatus): AuthStatus {
  const validUser = data.user === null || (data.user && typeof data.user.id === "string" && typeof data.user.username === "string" && typeof data.user.display_name === "string" && ["admin", "editor", "viewer"].includes(data.user.role));
  if (typeof data.enabled !== "boolean" || typeof data.setup_required !== "boolean" || typeof data.local_setup_allowed !== "boolean" || !validUser) throw new Error("Invalid authentication status. Access could not be verified. Please try again.");
  return data;
}

function errorText(error: unknown): string { return error instanceof Error ? error.message : "The request did not complete. Please try again."; }

function inviteTokenFromHash(): string | null {
  if (typeof window === "undefined") return null;
  const part = window.location.hash.slice(1).split("&").find((value) => value.startsWith("join="));
  if (!part) return null;
  try { return decodeURIComponent(part.slice(5)).slice(0, 4096); } catch { return ""; }
}

function clearInviteHash(expectedToken: string | null) {
  if (expectedToken === null || inviteTokenFromHash() !== expectedToken) return;
  const remaining = window.location.hash.slice(1).split("&").filter((part) => !part.startsWith("join="));
  const hash = remaining.length && remaining.join("&") ? `#${remaining.join("&")}` : "";
  // Remove only our invitation fragment; tracking deep links/query/history state survive.
  window.history.replaceState(window.history.state, "", `${window.location.pathname}${window.location.search}${hash}`);
}

function inviteLink(status: AuthStatus, token: string): string {
  let origin = window.location.origin;
  if (status.access_url) {
    const configured = new URL(status.access_url);
    if (!["https:", "http:"].includes(configured.protocol) || configured.username || configured.password) throw new Error("The local network access URL is invalid. Please contact your administrator.");
    origin = configured.origin;
  }
  return `${origin}/#join=${encodeURIComponent(token)}`;
}

function userDisabled(user: ManagedUser) { return user.disabled; }

export function AuthGate({ children }: { children: ReactNode }) {
  const [status, setStatus] = useState<AuthStatus | null>(null);
  const [statusLoading, setStatusLoading] = useState(true);
  const [statusError, setStatusError] = useState("");
  const [sessionNotice, setSessionNotice] = useState("");
  const [joinToken, setJoinToken] = useState<string | null>(() => inviteTokenFromHash());
  const [username, setUsername] = useState("");
  const [displayName, setDisplayName] = useState("");
  const [password, setPassword] = useState("");
  const [confirmation, setConfirmation] = useState("");
  const [authBusy, setAuthBusy] = useState(false);
  const [formError, setFormError] = useState("");
  const [managerOpen, setManagerOpen] = useState(false);
  const [users, setUsers] = useState<ManagedUser[]>([]);
  const [usersLoading, setUsersLoading] = useState(false);
  const [managementError, setManagementError] = useState("");
  const [managementNotice, setManagementNotice] = useState("");
  const [inviteDraft, setInviteDraft] = useState({ username: "", displayName: "", role: "editor" as "editor" | "viewer" });
  const [inviteBusy, setInviteBusy] = useState(false);
  const [invitation, setInvitation] = useState<{ url: string; expiresAt: string; username: string } | null>(null);
  const [disabling, setDisabling] = useState<string | null>(null);
  const activeStatus = useRef<AuthStatus | null>(null);
  const mounted = useRef(true);
  const statusController = useRef<AbortController | null>(null);
  const statusGeneration = useRef(0);
  const authLock = useRef(false);
  const managementLock = useRef(false);
  const usersGeneration = useRef(0);
  const inviteInput = useRef<HTMLTextAreaElement | null>(null);

  const refreshStatus = useCallback(async (silent = false): Promise<AuthStatus | null> => {
    if (silent && (statusController.current || authLock.current)) return activeStatus.current;
    statusController.current?.abort();
    const controller = new AbortController();
    const generation = ++statusGeneration.current;
    statusController.current = controller;
    if (!silent) setStatusLoading(true);
    try {
      const next = parseStatus(await authRequest<AuthStatus>("/status", { signal: controller.signal }));
      if (controller.signal.aborted || !mounted.current || statusGeneration.current !== generation) return null;
      const previous = activeStatus.current;
      if (previous?.enabled && previous.user && next.enabled && !next.user) setSessionNotice("Your session has expired or your account has been disabled. The workspace is locked. Unsaved drafts were not submitted; please review your work after signing in again.");
      if (previous?.user?.id !== next.user?.id || previous?.user?.role !== next.user?.role) {
        ++usersGeneration.current;
        setUsers([]); setInvitation(null); setManagerOpen(false); setManagementError(""); setManagementNotice("");
      }
      activeStatus.current = next;
      setStatus(next); setStatusError("");
      return next;
    } catch (error) {
      if (!controller.signal.aborted && mounted.current && statusGeneration.current === generation) {
        setStatusError(errorText(error));
        if (error instanceof AuthRequestError && (error.status === 401 || error.status === 403)) {
          const previous = activeStatus.current;
          if (previous) { const locked = { ...previous, enabled: true, user: null }; activeStatus.current = locked; setStatus(locked); }
          setSessionNotice("Your session is no longer valid and the workspace is locked. Unsaved drafts were not submitted. Please sign in again.");
          setInvitation(null); setUsers([]); setManagerOpen(false);
        }
      }
      if (!silent && !controller.signal.aborted) throw error;
      return null;
    } finally {
      if (statusController.current === controller) statusController.current = null;
      if (mounted.current && statusGeneration.current === generation) setStatusLoading(false);
    }
  }, []);

  useEffect(() => {
    mounted.current = true;
    const first = setTimeout(() => void refreshStatus().catch(() => undefined), 0);
    let interval: ReturnType<typeof setInterval> | undefined;
    const check = () => { if (document.visibilityState === "visible") void refreshStatus(true); };
    const visibility = () => {
      if (interval) clearInterval(interval);
      interval = undefined;
      if (document.visibilityState === "visible") { check(); interval = setInterval(check, 15_000); }
    };
    const onHash = () => { setJoinToken(inviteTokenFromHash()); setFormError(""); setPassword(""); setConfirmation(""); };
    const startTimer = setTimeout(visibility, 0);
    document.addEventListener("visibilitychange", visibility);
    window.addEventListener("focus", check);
    window.addEventListener("hashchange", onHash);
    return () => { mounted.current = false; clearTimeout(first); clearTimeout(startTimer); if (interval) clearInterval(interval); statusController.current?.abort(); document.removeEventListener("visibilitychange", visibility); window.removeEventListener("focus", check); window.removeEventListener("hashchange", onHash); };
  }, [refreshStatus]);

  async function loadUsers() {
    if (activeStatus.current?.user?.role !== "admin") return;
    const id = activeStatus.current.user.id;
    const generation = ++usersGeneration.current;
    setUsersLoading(true); setManagementError("");
    try {
      const result = await authRequest<{ users: ManagedUser[] }>("/users");
      if (mounted.current && generation === usersGeneration.current && activeStatus.current?.user?.id === id && activeStatus.current.user.role === "admin") setUsers(result.users);
    } catch (error) { if (mounted.current && generation === usersGeneration.current) setManagementError(errorText(error)); }
    finally { if (mounted.current && generation === usersGeneration.current) setUsersLoading(false); }
  }

  async function submitCredentials(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (authLock.current || !status) return;
    const accepting = joinToken !== null;
    const settingUp = !accepting && status.setup_required;
    if (settingUp && !status.local_setup_allowed) { setFormError("An administrator must complete initial setup on the Mac running this service."); return; }
    if (accepting && !/^[A-Za-z0-9_-]{43}$/.test(joinToken ?? "")) { setFormError("This invitation link is invalid. Ask your administrator for a new invitation."); return; }
    if ((accepting || settingUp) && (password.length < 12 || password.length > 128)) { setFormError("Your password must contain 12–128 characters."); return; }
    if ((accepting || settingUp) && password !== confirmation) { setFormError("The passwords do not match."); return; }
    authLock.current = true; setAuthBusy(true); setFormError("");
    try {
      await postAuth(accepting ? "/accept-invite" : settingUp ? "/setup" : "/login", accepting ? { token: joinToken, password } : settingUp ? { username: username.trim(), displayName: displayName.trim(), password } : { username: username.trim(), password });
      if (!mounted.current) return;
      setPassword(""); setConfirmation("");
      const confirmed = await refreshStatus();
      if (!confirmed?.user) throw new Error("Sign-in could not be confirmed. Please check your session before entering the workspace.");
      if (accepting) { clearInviteHash(joinToken); setJoinToken(null); }
      setSessionNotice("");
    } catch (error) { if (mounted.current) setFormError(errorText(error)); }
    finally { authLock.current = false; if (mounted.current) setAuthBusy(false); }
  }

  async function logout() {
    if (authLock.current || !window.confirm("Sign out? Unsaved drafts on this page will be lost. Saved procurement data will not be deleted.")) return;
    authLock.current = true; setAuthBusy(true); setStatusError("");
    try {
      await postAuth("/logout", {});
      if (!mounted.current) return;
      // The server has confirmed logout: unmount business immediately even if
      // the subsequent status read has a network failure.
      const current = activeStatus.current;
      if (current) { const locked = { ...current, user: null }; activeStatus.current = locked; setStatus(locked); }
      setInvitation(null); setUsers([]); setManagerOpen(false); setSessionNotice("You have signed out.");
      await refreshStatus();
    } catch (error) { if (mounted.current) setStatusError(errorText(error)); }
    finally { authLock.current = false; if (mounted.current) setAuthBusy(false); }
  }

  async function createInvite(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const current = activeStatus.current;
    if (managementLock.current || !current?.user || current.user.role !== "admin") return;
    const administratorId = current.user.id;
    managementLock.current = true; setInviteBusy(true); setManagementError(""); setManagementNotice("");
    try {
      const result = await postAuth<Invitation>("/invites", { username: inviteDraft.username.trim(), displayName: inviteDraft.displayName.trim(), role: inviteDraft.role });
      if (!result.token || !result.expires_at) throw new Error("Invalid invitation response. Check the account list before trying again.");
      if (!mounted.current || activeStatus.current?.user?.id !== administratorId || activeStatus.current.user.role !== "admin") return;
      setInvitation({ url: inviteLink(current, result.token), expiresAt: result.expires_at, username: inviteDraft.username.trim() });
      setManagementNotice("Invitation created. Share the one-time link directly with the intended team member. No email was sent.");
      void loadUsers();
    } catch (error) { if (mounted.current && activeStatus.current?.user?.id === administratorId) setManagementError(errorText(error)); }
    finally { managementLock.current = false; if (mounted.current) setInviteBusy(false); }
  }

  async function disableUser(user: ManagedUser) {
    const administrator = activeStatus.current?.user;
    if (managementLock.current || administrator?.role !== "admin" || administrator.id === user.id) return;
    if (!window.confirm(`Disable ${user.display_name || user.username} (${user.username})? This team member will lose access. Existing procurement data will be preserved.`)) return;
    managementLock.current = true; setDisabling(user.id); setManagementError(""); setManagementNotice("");
    try {
      await postAuth(`/users/${encodeURIComponent(user.id)}/disable`, {});
      if (mounted.current && activeStatus.current?.user?.id === administrator.id) { setManagementNotice(`Account disabled: ${user.username}.`); await loadUsers(); }
    } catch (error) { if (mounted.current && activeStatus.current?.user?.id === administrator.id) setManagementError(errorText(error)); }
    finally { managementLock.current = false; if (mounted.current) setDisabling(null); }
  }

  async function copyInvitation() {
    if (!invitation) return;
    try {
      if (!navigator.clipboard?.writeText) throw new Error("Clipboard unavailable");
      await navigator.clipboard.writeText(invitation.url);
      setManagementNotice("Invitation link copied. Share it only with the intended team member.");
    } catch {
      inviteInput.current?.focus(); inviteInput.current?.select();
      setManagementNotice("The browser blocked automatic copying. The link is selected; please copy it manually.");
    }
  }

  function dismissInvite() { clearInviteHash(joinToken); setJoinToken(null); setPassword(""); setConfirmation(""); setFormError(""); }

  // No Home mounting (and therefore no procurement requests) before a valid
  // status response explicitly disables auth or confirms an authenticated user.
  if (status?.enabled === false) return <>{children}</>;

  if (!status?.user || joinToken !== null) {
    const accepting = joinToken !== null;
    const settingUp = Boolean(status?.setup_required && !accepting);
    const setupAllowed = Boolean(settingUp && status?.local_setup_allowed);
    const canSubmit = Boolean(status && (accepting || !settingUp || setupAllowed));
    return <main className="auth-shell"><section className="auth-card" aria-labelledby="auth-title">
      <h1 id="auth-title">{!status ? "Verifying access" : accepting ? "Accept your invitation" : settingUp ? "Set up your administrator account" : "Sign in to your workspace"}</h1>
      {sessionNotice && <p className="auth-notice" role="status">{sessionNotice}</p>}
      {statusError && <div className="auth-error" role="alert"><p>{statusError}</p><button type="button" className="secondary-button" disabled={statusLoading || authBusy} onClick={() => void refreshStatus().catch(() => undefined)}>Check connection again</button></div>}
      {!status && statusLoading && <p className="auth-loading" role="status">Connecting to the authentication service…</p>}
      {settingUp && !setupAllowed && <div className="auth-setup-local"><strong>Complete initial setup on the server Mac</strong><p>The first administrator cannot be created from another device. On the Mac running this service, open <a href="http://127.0.0.1:8080">http://127.0.0.1:8080</a>. The administrator must set their password, then create invitations for the team.</p><button type="button" className="secondary-button" disabled={statusLoading} onClick={() => void refreshStatus().catch(() => undefined)}>Check again after setup</button></div>}
      {canSubmit && <form className="auth-credentials" onSubmit={submitCredentials} aria-busy={authBusy}>
        {status?.user && accepting && <p className="auth-notice">You are currently signed in as {status.user.display_name}. Accepting this invitation will switch to the invited account.</p>}
        {!accepting && <label className="field"><span>Username</span><input required minLength={3} maxLength={80} autoComplete="username" autoCapitalize="none" spellCheck={false} value={username} disabled={authBusy} onChange={(event) => setUsername(event.target.value)} /></label>}
        {settingUp && <label className="field"><span>Display name</span><input required maxLength={120} autoComplete="name" value={displayName} disabled={authBusy} onChange={(event) => setDisplayName(event.target.value)} /></label>}
        <label className="field"><span>{accepting || settingUp ? "Set password · 12–128 characters" : "Password"}</span><input required type="password" minLength={accepting || settingUp ? 12 : undefined} maxLength={128} autoComplete={accepting || settingUp ? "new-password" : "current-password"} value={password} disabled={authBusy} onChange={(event) => setPassword(event.target.value)} /></label>
        {(accepting || settingUp) && <label className="field"><span>Confirm password</span><input required type="password" minLength={12} maxLength={128} autoComplete="new-password" value={confirmation} disabled={authBusy} onChange={(event) => setConfirmation(event.target.value)} /></label>}
        {formError && <p className="auth-error" role="alert">{formError}</p>}
        <button className="primary-button" disabled={authBusy || statusLoading}>{authBusy ? "Verifying…" : accepting ? "Set password and accept invitation" : settingUp ? "Create administrator and continue" : "Sign in"}</button>
        {accepting && <button type="button" className="text-button" disabled={authBusy} onClick={dismissInvite}>{status?.user ? "Keep current account and decline invitation" : "Sign in with an existing account"}</button>}
      </form>}
    </section></main>;
  }

  const user = status.user;
  const controls = <>
    {user.role === "admin" && <button type="button" className="secondary-button" onClick={() => {
      setManagerOpen(!managerOpen);
      if (!managerOpen) void loadUsers();
    }} aria-expanded={managerOpen} aria-controls="auth-team-panel">Manage team</button>}
    <button type="button" className="secondary-button" disabled={authBusy} onClick={() => void logout()}>
      {authBusy ? "Signing out…" : "Sign out"}
    </button>
  </>;
  return <div className="auth-workspace">
    {statusError && <div className="auth-inline-warning" role="alert">Session check failed: {statusError} <button type="button" className="text-button" disabled={statusLoading} onClick={() => void refreshStatus().catch(() => undefined)}>Verify again</button></div>}
    <WorkspaceAccount.Provider value={{ user, role: ROLE_LABELS[user.role], controls,
      closeTeam: () => setManagerOpen(false),
      team: user.role === "admin" && managerOpen && <section id="auth-team-panel" className="auth-team-panel" aria-labelledby="auth-team-heading">
      <div className="auth-team-title"><div><h2 id="auth-team-heading">Team accounts and invitations</h2></div><button type="button" className="secondary-button" onClick={() => setManagerOpen(false)}>Close</button></div>
      {managementError && <p className="auth-error" role="alert">{managementError}</p>}
      {managementNotice && <p className="auth-notice" role="status">{managementNotice}</p>}
      <div className="auth-team-grid"><div><div className="auth-users-title"><h3>Existing accounts</h3><button type="button" className="text-button" disabled={usersLoading} onClick={() => void loadUsers()}>Refresh</button></div>{usersLoading && <p className="auth-loading" role="status">Loading accounts…</p>}<ul className="auth-user-list">{users.map((account) => <li key={account.id}><div><strong>{account.display_name || account.username}</strong><small>{account.username} · {ROLE_LABELS[account.role]}{userDisabled(account) ? " · Disabled" : ""}{account.id === user.id ? " · Current account" : ""}</small></div><button type="button" className="secondary-button" disabled={account.id === user.id || userDisabled(account) || disabling !== null || inviteBusy} onClick={() => void disableUser(account)}>{disabling === account.id ? "Disabling…" : userDisabled(account) ? "Disabled" : "Disable"}</button></li>)}</ul>{!usersLoading && !users.length && <p className="auth-loading">No accounts to display. Refresh to check again.</p>}</div>
      <form className="auth-invite-form" onSubmit={createInvite} aria-busy={inviteBusy}><h3>Invite a team member</h3><label className="field"><span>Username · 3–80 characters</span><input required minLength={3} maxLength={80} autoComplete="off" autoCapitalize="none" spellCheck={false} value={inviteDraft.username} disabled={inviteBusy} onChange={(event) => setInviteDraft({ ...inviteDraft, username: event.target.value })} /></label><label className="field"><span>Team member name</span><input required maxLength={120} autoComplete="off" value={inviteDraft.displayName} disabled={inviteBusy} onChange={(event) => setInviteDraft({ ...inviteDraft, displayName: event.target.value })} /></label><label className="field"><span>Permissions</span><select value={inviteDraft.role} disabled={inviteBusy} onChange={(event) => setInviteDraft({ ...inviteDraft, role: event.target.value as "editor" | "viewer" })}><option value="editor">Editor · Record procurement and tracking results</option><option value="viewer">Viewer · Read-only access</option></select></label><button className="primary-button" disabled={inviteBusy || disabling !== null}>{inviteBusy ? "Creating invitation…" : "Generate one-time invitation link"}</button></form></div>
      {invitation && <div className="auth-invitation-result"><label className="field"><span>One-time invitation for {invitation.username}</span><textarea ref={inviteInput} readOnly value={invitation.url} rows={2} aria-label="One-time team invitation link" /></label><div><small>Expires: {new Date(invitation.expiresAt).toLocaleString("en-US")}. This link is only retained on the current page. Copy it now.</small><button type="button" className="secondary-button" onClick={() => void copyInvitation()}>Copy invitation link</button></div></div>}
    </section> }}>
    <Fragment key={`${user.id}:${user.role}`}>{children}</Fragment>
    </WorkspaceAccount.Provider>
  </div>;
}
