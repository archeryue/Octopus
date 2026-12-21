import { useCallback, useEffect, useMemo, useState } from "react";
import {
  IconCheck,
  IconCopy,
  IconPlus,
  IconRefresh,
  IconX,
} from "@tabler/icons-react";
import {
  useSessionStore,
  type CredentialInfo,
} from "../stores/sessionStore";
import { backendLabel } from "../lib/backends";
import { HarnessCliStatus } from "./HarnessCliStatus";
import { PageHeader } from "./PageHeader";
import { Button } from "./ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "./ui/dialog";
import { Input } from "./ui/input";
import { Label } from "./ui/label";

const API = `${window.location.origin}/api/credentials`;

/** Parse a non-OK fetch Response into a short message safe to show the user.
 *
 * If the body is JSON (FastAPI's standard `{detail: ...}` shape), pull
 * `detail`. If it's HTML (Cloudflare 502, nginx error page, etc.), don't
 * dump it into the UI — show the status code with a short hint instead. */
async function friendlyErrorMessage(
  res: Response,
  action: string
): Promise<string> {
  const contentType = res.headers.get("content-type") || "";
  if (contentType.includes("application/json")) {
    try {
      const body = await res.json();
      const detail = body?.detail;
      if (typeof detail === "string" && detail.trim()) return detail;
      if (Array.isArray(detail) && detail.length) {
        return detail
          .map((d: unknown) => String((d as { msg?: string })?.msg ?? d))
          .join("; ");
      }
    } catch {
      // fall through to status-only message
    }
  }
  if (res.status === 502 || res.status === 504) {
    return (
      `Could not ${action} — the Octopus backend didn't respond in time ` +
      `(${res.status} from gateway). Check the server logs for details.`
    );
  }
  if (res.status === 503) {
    return `Could not ${action} — server unavailable (503). Check the server logs.`;
  }
  return `Could not ${action} — HTTP ${res.status}`;
}

// The credential dialog is a small state machine over the two ways a backend
// signs in (`GET /api/backends` → `login.method`):
//   choose → (redirect: starting → awaiting_code → submitting)
//          | (device: label → starting → device, polling)
// The redirect flow is Claude's and Antigravity's; it names its backend.
type FlowState =
  | { kind: "idle" }
  | { kind: "choose" }
  | { kind: "redirect_starting"; backend: string }
  | { kind: "redirect_awaiting_code"; backend: string; loginId: string; deviceUrl: string }
  | { kind: "redirect_submitting"; backend: string }
  | { kind: "device_label"; backend: string }
  | { kind: "device_starting"; backend: string }
  | { kind: "device_code"; backend: string; loginId: string; url: string; code: string }
  | { kind: "error"; message: string };

/** A year-long sign-in's end, as a date its person reads; nothing for one
 *  that refreshes itself or never ends (durable-sign-ins.md §2). */
export function lastsUntil(c: { long_lived?: boolean; token_expires_at?: string | null }): string | null {
  if (!c.long_lived || !c.token_expires_at) return null;
  const d = new Date(c.token_expires_at);
  if (Number.isNaN(d.getTime())) return null;
  return d.toLocaleDateString([], { year: "numeric", month: "short", day: "numeric" });
}

/** Within the 14 days its person is told about before a year-long sign-in
 *  ends (`tell_expiring_sign_ins`): offer to renew it here. */
export function endingSoon(
  c: { long_lived?: boolean; token_expires_at?: string | null },
  now: number = Date.now()
): boolean {
  if (!c.long_lived || !c.token_expires_at) return false;
  const ends = new Date(c.token_expires_at).getTime();
  return Number.isFinite(ends) && ends - now < 14 * 24 * 3600 * 1000;
}

export function HarnessPage({
  onToggleSidebar,
}: {
  onToggleSidebar: () => void;
}) {
  const token = useSessionStore((s) => s.token);
  const credentials = useSessionStore((s) => s.credentials);
  const setCredentials = useSessionStore((s) => s.setCredentials);
  // Which agents a credential is bound to — the design puts "in use by Agent"
  // on every card, because that's what makes an expired token urgent.
  const agents = useSessionStore((s) => s.agents);
  const registeredBackends = useSessionStore((s) => s.registeredBackends);
  const backendDisplay = useSessionStore((s) => s.backendDisplay);
  const backendSignIn = useSessionStore((s) => s.backendSignIn);
  const label_ = (kind: string) => backendLabel(backendDisplay, kind);
  // The backends that can be signed in to from here, in the server's order.
  const signInBackends = registeredBackends.filter((b) => backendSignIn[b]);

  const [open, setOpen] = useState(false);
  const [flow, setFlow] = useState<FlowState>({ kind: "idle" });
  const [label, setLabel] = useState("");
  const [code, setCode] = useState("");
  const [copiedCode, setCopiedCode] = useState(false);
  // Set while re-authorizing an existing credential (harness-credential-reauth.md
  // §5): threads the target id through the login flow so the backend updates
  // that row in place + clears its needs_reconnect flag, instead of minting a
  // new credential and stranding every binding on the dead one.
  const [reauthId, setReauthId] = useState<string | null>(null);

  // Memoized for a stable reference — see the same note in BrowserSettings:
  // rebuilt per render it could not be a declared dependency without the
  // effect below re-firing every render.
  const headers = useMemo(
    () => ({
      "Content-Type": "application/json",
      Authorization: `Bearer ${token}`,
    }),
    [token]
  );

  const fetchCredentials = useCallback(async () => {
    try {
      const res = await fetch(API, { headers });
      if (res.ok) {
        const items: CredentialInfo[] = await res.json();
        setCredentials(items);
      }
    } catch {
      // ignore
    }
  }, [headers, setCredentials]);

  useEffect(() => {
    fetchCredentials();
  }, [fetchCredentials]);

  // Replace an existing credential (re-auth) or append a new one, off the
  // freshest store state — works for both fresh sign-in and in-place re-auth.
  const upsertCredential = (c: CredentialInfo) => {
    const cur = useSessionStore.getState().credentials;
    const idx = cur.findIndex((x) => x.id === c.id);
    setCredentials(
      idx >= 0 ? cur.map((x) => (x.id === c.id ? c : x)) : [...cur, c]
    );
  };

  // ----------------------------------------------------------- open / close

  const openChooser = () => {
    setLabel("");
    setCode("");
    setFlow({ kind: "choose" });
    setOpen(true);
  };

  const closeAndReset = () => {
    setOpen(false);
    setLabel("");
    setCode("");
    setCopiedCode(false);
    setReauthId(null);
    setFlow({ kind: "idle" });
  };

  // Re-authorize an existing (expired) credential: jump straight into its
  // backend's login flow with the target id remembered, skipping the chooser.
  const reauthCredential = (c: CredentialInfo) => {
    setReauthId(c.id);
    setLabel(c.label);
    setCode("");
    setCopiedCode(false);
    setOpen(true);
    if (backendSignIn[c.backend]?.method === "device_code") {
      void startDeviceLogin(c.backend, c.id, c.label);
    } else {
      void startRedirectLogin(c.backend, c.id);
    }
  };

  const choose = (backend: string) => {
    if (backendSignIn[backend]?.method === "device_code") {
      setFlow({ kind: "device_label", backend });
    } else {
      void startRedirectLogin(backend);
    }
  };

  // --------------------------------------------------------------- redirect

  const startRedirectLogin = async (backend: string, reauthCredentialId?: string) => {
    setFlow({ kind: "redirect_starting", backend });
    try {
      const res = await fetch(`${API}/oauth/start`, {
        method: "POST",
        headers,
        // A directory-backed sign-in (Antigravity) is redone in the
        // credential's own home, so its target is named before it starts.
        body: JSON.stringify({
          backend,
          reauth_credential_id: reauthCredentialId ?? null,
        }),
      });
      if (!res.ok) {
        setFlow({
          kind: "error",
          message: await friendlyErrorMessage(res, "start login"),
        });
        return;
      }
      const body: { login_id: string; device_url: string } = await res.json();
      setFlow({
        kind: "redirect_awaiting_code",
        backend,
        loginId: body.login_id,
        deviceUrl: body.device_url,
      });
    } catch (e) {
      setFlow({ kind: "error", message: String(e) });
    }
  };

  const submitCode = async () => {
    if (flow.kind !== "redirect_awaiting_code") return;
    if (!label.trim() || !code.trim()) {
      setFlow({ kind: "error", message: "Label and code are both required" });
      return;
    }
    const loginId = flow.loginId;
    setFlow({ kind: "redirect_submitting", backend: flow.backend });
    try {
      const res = await fetch(`${API}/oauth/complete`, {
        method: "POST",
        headers,
        body: JSON.stringify({
          login_id: loginId,
          code: code.trim(),
          label: label.trim(),
          // Re-auth in place when set; the backend updates this row + clears
          // its needs_reconnect flag instead of minting a new credential.
          credential_id: reauthId,
        }),
      });
      if (!res.ok) {
        setFlow({
          kind: "error",
          message: await friendlyErrorMessage(res, "complete login"),
        });
        return;
      }
      const created: CredentialInfo = await res.json();
      upsertCredential(created);
      closeAndReset();
    } catch (e) {
      setFlow({ kind: "error", message: String(e) });
    }
  };

  // --------------------------------------------------------------- device code
  //
  // The one device-code sign-in is Codex's, served at `/codex/*`; a second
  // backend signing in this way would get routes of its own there.

  const startDeviceLogin = async (
    backend: string,
    reauthCredentialId?: string,
    labelOverride?: string
  ) => {
    const effectiveLabel = (labelOverride ?? label).trim();
    if (!effectiveLabel) {
      setFlow({ kind: "error", message: "A label is required" });
      return;
    }
    setFlow({ kind: "device_starting", backend });
    try {
      const res = await fetch(`${API}/codex/start`, {
        method: "POST",
        headers,
        body: JSON.stringify({
          label: effectiveLabel,
          reauth_credential_id: reauthCredentialId ?? null,
        }),
      });
      if (!res.ok) {
        setFlow({
          kind: "error",
          message: await friendlyErrorMessage(res, `start ${label_(backend)} sign-in`),
        });
        return;
      }
      // `start` returns immediately; the URL + code arrive via status polling.
      const body: { login_id: string } = await res.json();
      setFlow({ kind: "device_code", backend, loginId: body.login_id, url: "", code: "" });
    } catch (e) {
      setFlow({ kind: "error", message: String(e) });
    }
  };

  // While the device step is showing, poll the login status until the CLI
  // reports the browser authorization completed (or failed).
  const flowKind = flow.kind;
  const deviceLoginId = flow.kind === "device_code" ? flow.loginId : null;
  const deviceBackend = flow.kind === "device_code" ? flow.backend : "";
  useEffect(() => {
    if (flowKind !== "device_code" || !deviceLoginId) return;
    let cancelled = false;
    let timer: ReturnType<typeof setTimeout>;
    const poll = async () => {
      try {
        const res = await fetch(`${API}/codex/${deviceLoginId}/status`, {
          headers,
        });
        if (cancelled) return;
        if (res.ok) {
          const body: {
            state: string;
            verification_url?: string | null;
            user_code?: string | null;
            message?: string | null;
            credential?: CredentialInfo | null;
          } = await res.json();
          if (body.state === "success" && body.credential) {
            upsertCredential(body.credential);
            closeAndReset();
            return;
          }
          if (body.state === "error" || body.state === "cancelled") {
            setFlow({
              kind: "error",
              message: body.message || `${label_(deviceBackend)} sign-in did not complete.`,
            });
            return;
          }
          // Still pending — surface the URL + code as soon as the CLI emits them.
          if (body.verification_url && body.user_code) {
            setFlow({
              kind: "device_code",
              backend: deviceBackend,
              loginId: deviceLoginId,
              url: body.verification_url,
              code: body.user_code,
            });
          }
        }
      } catch {
        // transient — keep polling
      }
      if (!cancelled) timer = setTimeout(poll, 2000);
    };
    // Poll quickly at first so the code appears promptly, then settle to 2s.
    timer = setTimeout(poll, 600);
    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [flowKind, deviceLoginId]);

  // Closing the dialog ends the sign-in it was showing. A redirect login is
  // a process on the server too (Antigravity's `agy acp --login`, Claude's
  // PKCE exchange), so it is cancelled as surely as a device-code one.
  const cancelInflightLogin = async () => {
    const route =
      flow.kind === "device_code"
        ? `${API}/codex/cancel`
        : flow.kind === "redirect_awaiting_code"
        ? `${API}/oauth/cancel`
        : null;
    if (route && "loginId" in flow) {
      try {
        await fetch(route, {
          method: "POST",
          headers,
          body: JSON.stringify({ login_id: flow.loginId }),
        });
      } catch {
        // best-effort
      }
    }
  };

  const handleOpenChange = (next: boolean) => {
    if (!next) {
      void cancelInflightLogin();
      closeAndReset();
    } else {
      setOpen(true);
    }
  };

  // --------------------------------------------------------------- Delete

  const remove = async (id: string) => {
    try {
      const res = await fetch(`${API}/${id}`, { method: "DELETE", headers });
      if (res.ok) {
        setCredentials(credentials.filter((c) => c.id !== id));
      }
    } catch {
      // ignore
    }
  };

  // --------------------------------------------------------------- Render

  // The backend the dialog is signing in to, once one is chosen.
  const flowBackend =
    flow.kind === "idle" || flow.kind === "choose" || flow.kind === "error"
      ? null
      : flow.backend;
  const flowSignIn = flowBackend ? backendSignIn[flowBackend] ?? null : null;

  const brokenCount = credentials.filter(
    (c) => c.needs_reconnect
  ).length;
  const agentsUsing = (credentialId: string) =>
    agents.filter((a) => a.credential_id === credentialId).map((a) => a.name);

  return (
    <div className="harness-page flex min-h-0 flex-1 flex-col">
      <PageHeader
        crumbs={["Engines"]}
        meta={
          <>
            {credentials.length} engine credential
            {credentials.length === 1 ? "" : "s"}
            {brokenCount > 0 && ` · ${brokenCount} needs reconnect`}
          </>
        }
        onToggleSidebar={onToggleSidebar}
        actions={
          <Button className="btn-credential-add" size="sm" onClick={openChooser}>
            + Connect engine
          </Button>
        }
      />

      <div className="page-body">
        <div className="credential-list flex flex-col gap-3.5">
          {credentials.map((c) => {
            const broken = c.needs_reconnect;
            const users = agentsUsing(c.id);
            return (
              <div
                key={c.id}
                className={`credential-item group card px-5 py-4 ${
                  broken ? "border-warn-border bg-warn-bg/40" : ""
                }`}
              >
                {/* Wraps on a phone: the status goes under the name rather than
                    squeezing it to a letter a line (interaction-review.md §1.5). */}
                <div className="credential-head flex flex-wrap items-start gap-3.5">
                  <span
                    className={`tile tile-lg credential-badge backend-${c.backend} tile-blue`}
                    aria-hidden="true"
                  >
                    {label_(c.backend).charAt(0)}
                  </span>
                  <div className="min-w-[10rem] flex-1">
                    <div className="credential-label truncate text-[15px] font-semibold text-gray-950">
                      {c.label}
                    </div>
                    <div className="mt-1 font-mono text-[11.5px] text-gray-700">
                      {label_(c.backend)} ·{" "}
                      {c.auth_type === "oauth" ? "OAuth" : "API key"}
                      {lastsUntil(c) && <span className="credential-until"> · valid until {lastsUntil(c)}</span>}
                    </div>
                  </div>
                  <div className="ml-auto flex shrink-0 items-center gap-2.5">
                    {broken ? (
                      <>
                        <span
                          className="pill pill-warn credential-badge auth-expired"
                          title={
                            c.last_refresh_error_code
                              ? `Sign-in invalid (${c.last_refresh_error_code})`
                              : "Sign-in invalid"
                          }
                        >
                          token expired
                        </span>
                        <button
                          className="btn-credential-reauth pill bg-warn text-white"
                          onClick={() => reauthCredential(c)}
                          title="Re-authorize this credential"
                        >
                          Re-authorize →
                        </button>
                      </>
                    ) : endingSoon(c) ? (
                      <>
                        <span className="pill pill-warn credential-badge ending-soon">ends soon</span>
                        <button
                          className="btn-credential-reauth pill bg-warn text-white"
                          onClick={() => reauthCredential(c)}
                          title="Sign in again for another year"
                        >
                          Renew →
                        </button>
                      </>
                    ) : (
                      <span className="pill pill-success">
                        <span className="dot" />
                        Connected
                      </span>
                    )}
                    <button
                      className="btn-delete inline-flex size-8 items-center justify-center rounded-lg text-gray-600 opacity-0 transition-opacity hover:bg-danger-bg hover:text-destructive group-hover:opacity-100"
                      onClick={() => remove(c.id)}
                      title="Delete credential"
                      aria-label={`Delete ${c.label}`}
                    >
                      <IconX size={15} />
                    </button>
                  </div>
                </div>

                <div className="mt-4 flex flex-wrap items-baseline gap-x-10 gap-y-2 border-t border-gray-300 pt-3.5">
                  <div>
                    <div className="font-mono text-[11px] text-gray-700">
                      in use by Agent
                    </div>
                    <div className="mt-1 text-[13px] text-gray-900">
                      {users.length ? users.join(" · ") : "—"}
                    </div>
                  </div>
                  {broken && users.length > 0 && (
                    <div className="ml-auto text-[12.5px] text-warn-foreground">
                      ⚠ {users.length} agent{users.length === 1 ? "" : "s"} can't
                      start new sessions
                    </div>
                  )}
                </div>
              </div>
            );
          })}

          {credentials.length === 0 && (
            <button
              type="button"
              className="btn-credential-add-card flex min-h-[120px] flex-col items-center justify-center gap-2.5 rounded-xl border border-dashed border-gray-400 text-gray-700 transition-colors hover:border-primary-200 hover:text-primary"
              onClick={openChooser}
            >
              <span className="inline-flex size-8 items-center justify-center rounded-lg bg-gray-100">
                <IconPlus size={16} />
              </span>
              <span className="text-[13px]">
                Sign in to {signInBackends.map(label_).join(", ") || "an engine"}
              </span>
            </button>
          )}
        </div>

        <HarnessCliStatus />

        <div className="mt-5 flex items-start gap-3 rounded-xl border border-primary-100 bg-primary-50/60 px-5 py-4">
          <span className="tile tile-lg bg-primary text-white">
            <IconRefresh size={15} />
          </span>
          <p className="text-[13px] leading-relaxed text-gray-900">
            <span className="font-semibold text-primary">
              Engines are decoupled from agents.
            </span>{" "}
            Memory, sessions and history live on the agent — move an agent to
            another engine without losing any of it.
          </p>
        </div>
      </div>

      <Dialog open={open} onOpenChange={handleOpenChange}>
        <DialogContent className="credential-dialog">
          <DialogHeader>
            <DialogTitle>
              {flowBackend ? `Sign in with ${label_(flowBackend)}` : "Add a credential"}
            </DialogTitle>
            <DialogDescription>
              {!flowBackend || !flowSignIn
                ? "Connect an AI backend so its sessions can authenticate."
                : flowSignIn.method === "device_code"
                ? `Authorize Octopus with your ${flowSignIn.with} account on any device.`
                : flowSignIn.keeps === "directory"
                ? `Sign in with your ${flowSignIn.with} account. The sign-in stays in a directory of its own on the server; Octopus never holds the token.`
                : "Octopus stores the resulting long-lived API key encrypted at rest."}
            </DialogDescription>
          </DialogHeader>

          {/* Step 0 — choose backend */}
          {flow.kind === "choose" && (
            <div
              className={`credential-choose grid gap-3 ${
                signInBackends.length > 2 ? "grid-cols-3" : "grid-cols-2"
              }`}
            >
              {signInBackends.map((b) => {
                const how = backendSignIn[b]!;
                return (
                  <button
                    key={b}
                    type="button"
                    className={`btn-choose-${b} flex flex-col items-start gap-1 rounded-lg border border-border p-4 text-left hover:border-primary/60 hover:bg-accent/40 transition-colors`}
                    onClick={() => choose(b)}
                  >
                    <span className="text-sm font-semibold text-foreground">
                      {label_(b)}
                    </span>
                    <span className="text-xs text-muted-foreground">
                      Sign in with {how.with} (
                      {how.method === "device_code" ? "device code" : "OAuth"}).
                    </span>
                  </button>
                );
              })}
            </div>
          )}

          {(flow.kind === "redirect_starting" || flow.kind === "device_starting") && (
            <div className="text-sm text-muted-foreground">
              {flow.kind === "device_starting"
                ? `Asking ${label_(flow.backend)} for a device code…`
                : "Preparing OAuth login…"}
            </div>
          )}

          {/* Device code — collect a label before starting (needed at sign-in time) */}
          {flow.kind === "device_label" && (
            <div className="space-y-3">
              <div className="space-y-1.5">
                <Label htmlFor="device-label">Label</Label>
                <Input
                  id="device-label"
                  placeholder={`e.g. ${backendSignIn[flow.backend]?.with ?? ""} account`}
                  value={label}
                  onChange={(e) => setLabel(e.target.value)}
                  autoFocus
                />
              </div>
            </div>
          )}

          {/* Device code — waiting on the CLI to fetch it */}
          {flow.kind === "device_code" && !flow.url && (
            <div className="flex items-center gap-2 text-sm text-muted-foreground">
              <span className="inline-block size-2 rounded-full bg-primary animate-pulse" />
              Asking {label_(flow.backend)} for a device code…
            </div>
          )}

          {/* Device code — displayed; polling for authorization */}
          {flow.kind === "device_code" && flow.url && (
            <div className="space-y-4">
              <div>
                <div className="text-sm text-foreground mb-2">
                  <span className="font-semibold">Step 1.</span> Open this link
                  and sign in to {backendSignIn[flow.backend]?.with}:
                </div>
                <a
                  className="device-url block break-all rounded-md border border-dashed border-border bg-muted/40 px-3 py-2 text-xs font-mono text-primary hover:underline"
                  href={flow.url}
                  target="_blank"
                  rel="noopener noreferrer"
                >
                  {flow.url}
                </a>
              </div>
              <div>
                <div className="text-sm text-foreground mb-2">
                  <span className="font-semibold">Step 2.</span> Enter this
                  one-time code:
                </div>
                <div className="flex items-center gap-2">
                  <code className="device-user-code flex-1 rounded-md border border-border bg-input px-3 py-2 text-center text-lg font-mono font-semibold tracking-widest text-foreground">
                    {flow.code}
                  </code>
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    className="btn-copy-code"
                    onClick={() => {
                      navigator.clipboard?.writeText(flow.code).catch(() => {});
                      setCopiedCode(true);
                      setTimeout(() => setCopiedCode(false), 1500);
                    }}
                  >
                    {copiedCode ? <IconCheck size={16} /> : <IconCopy size={16} />}
                  </Button>
                </div>
              </div>
              <div className="flex items-center gap-2 text-sm text-muted-foreground">
                <span className="inline-block size-2 rounded-full bg-primary animate-pulse" />
                Waiting for you to authorize in the browser…
              </div>
            </div>
          )}

          {/* Redirect — paste the code from the callback page */}
          {flow.kind === "redirect_awaiting_code" && (
            <div className="space-y-4">
              <div>
                <div className="text-sm text-foreground mb-2">
                  <span className="font-semibold">Step 1.</span>{" "}
                  Open this URL, sign in, then copy the code shown.
                </div>
                <a
                  className="credential-device-url block break-all rounded-md border border-dashed border-border bg-muted/40 px-3 py-2 text-xs font-mono text-primary hover:underline"
                  href={flow.deviceUrl}
                  target="_blank"
                  rel="noopener noreferrer"
                >
                  {flow.deviceUrl}
                </a>
              </div>

              <div>
                <div className="text-sm text-foreground mb-2">
                  <span className="font-semibold">Step 2.</span>{" "}
                  Name this account and paste the code:
                </div>
                <div className="space-y-3">
                  <div className="space-y-1.5">
                    <Label htmlFor="cred-label">Label</Label>
                    <Input
                      id="cred-label"
                      placeholder="e.g. Personal"
                      value={label}
                      onChange={(e) => setLabel(e.target.value)}
                    />
                  </div>
                  <div className="space-y-1.5">
                    <Label htmlFor="cred-code">Code from browser</Label>
                    <Input
                      id="cred-code"
                      placeholder="paste here"
                      value={code}
                      onChange={(e) => setCode(e.target.value)}
                    />
                  </div>
                </div>
              </div>
            </div>
          )}

          {flow.kind === "redirect_submitting" && (
            <div className="text-sm text-muted-foreground">
              {backendSignIn[flow.backend]?.keeps === "directory"
                ? `${label_(flow.backend)} is finishing the sign-in…`
                : "Exchanging code for token…"}
            </div>
          )}

          {flow.kind === "error" && (
            <div className="rounded-md border border-destructive/40 bg-destructive/10 px-3 py-2 text-sm text-destructive">
              {flow.message}
            </div>
          )}

          <DialogFooter>
            {flow.kind === "error" ? (
              <Button variant="outline" onClick={() => setFlow({ kind: "choose" })}>
                Back
              </Button>
            ) : (
              <Button variant="ghost" onClick={() => handleOpenChange(false)}>
                Cancel
              </Button>
            )}
            {flow.kind === "device_label" && (
              <Button
                className="btn-device-start"
                onClick={() => startDeviceLogin(flow.backend)}
                disabled={!label.trim()}
              >
                Continue
              </Button>
            )}
            {flow.kind === "redirect_awaiting_code" && (
              <Button
                className="btn-cred-submit"
                onClick={submitCode}
                disabled={!label.trim() || !code.trim()}
              >
                Finish sign-in
              </Button>
            )}
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}
