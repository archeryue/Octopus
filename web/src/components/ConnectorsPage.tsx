import { useEffect, useRef, useState } from "react";
import { IconAdjustments, IconArrowLeft, IconKey, IconPlugConnected, IconPlus, IconX } from "@tabler/icons-react";
import {
  awaitConnectorOAuth,
  cancelConnectorOAuth,
  deleteInstallation,
  fetchCatalog,
  fetchConnectorFields,
  fetchInstallations,
  getOAuthClient,
  installFieldsConnector,
  setOAuthClient,
  startConnectorOAuth,
  updateConnectorFields,
} from "../api/connectors";
import type { ConnectorInstallationInfo } from "../api";
import { useSessionStore } from "../stores/sessionStore";
import { AddCustomConnector, ManageConnector, RedirectAddress } from "./CustomConnector";
import { PageHeader } from "./PageHeader";
import { Button } from "./ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "./ui/dialog";
import { Input } from "./ui/input";
import { Label } from "./ui/label";

type Flow =
  | { kind: "idle" }
  | { kind: "starting" }
  | { kind: "waiting"; loginId: string }
  | { kind: "error"; message: string };

type View = "catalog" | "setup" | "custom" | "manage" | "fields";

const REDIRECT_PATH = "/api/connectors/oauth/callback";

/** The Connectors manage page (connectors.md), rendered in the main area.
 *
 * One card per installed connector — kind, account, health dot and its scope
 * tags — with a dashed "add" card closing the grid. Everything stays
 * browser-only: install (OAuth popup), configure a built-in connector's OAuth
 * client, and add a custom Connector by its server's address
 * (CustomConnector.tsx), all through the dialog kept below. The page is the design; the flows are the ones that already
 * work. */
export function ConnectorsPage({
  onToggleSidebar,
}: {
  onToggleSidebar: () => void;
}) {
  const token = useSessionStore((s) => s.token);
  const catalog = useSessionStore((s) => s.connectorCatalog);
  const setCatalog = useSessionStore((s) => s.setConnectorCatalog);
  const installations = useSessionStore((s) => s.connectorInstallations);
  const setInstallations = useSessionStore((s) => s.setConnectorInstallations);
  const removeInstallation = useSessionStore((s) => s.removeConnectorInstallation);
  const upsertInstallation = useSessionStore((s) => s.upsertConnectorInstallation);

  const [open, setOpen] = useState(false);
  const [view, setView] = useState<View>("catalog");
  const [flow, setFlow] = useState<Flow>({ kind: "idle" });
  const polling = useRef(false);

  // Setup-a-built-in form.
  const [setupKind, setSetupKind] = useState("");
  const [setupRedirect, setSetupRedirect] = useState("");
  const [clientId, setClientId] = useState("");
  const [clientSecret, setClientSecret] = useState("");
  const [busy, setBusy] = useState(false);
  const [formError, setFormError] = useState<string | null>(null);
  // Shown when a disconnect could not withdraw the grant at the provider.
  const [revokeNotice, setRevokeNotice] = useState<string | null>(null);
  const [disconnectError, setDisconnectError] = useState<string | null>(null);

  // Typed-credentials form (endlexapi-connector.md §3): a new installation of
  // `fieldsKind`, or — with `fieldsFor` — replacing an installation's values.
  const [fieldsKind, setFieldsKind] = useState("");
  const [fieldsFor, setFieldsFor] = useState<ConnectorInstallationInfo | null>(null);
  const [fieldValues, setFieldValues] = useState<Record<string, string>>({});
  const [fieldsLabel, setFieldsLabel] = useState("");
  const fieldsEntry = catalog.find((c) => c.kind === fieldsKind);

  // The custom Connector the dialog is about: one being signed in again, or
  // one whose tools and Agents are shown.
  const [customFor, setCustomFor] = useState<ConnectorInstallationInfo | null>(null);

  // The redirect URI to register with a provider — what the browser is hitting.
  const browserRedirect = `${window.location.origin}${REDIRECT_PATH}`;
  const setupEntry = catalog.find((c) => c.kind === setupKind);

  const refreshCatalog = () => fetchCatalog(token).then(setCatalog).catch(() => {});

  useEffect(() => {
    if (!token) return;
    refreshCatalog();
    fetchInstallations(token).then(setInstallations).catch(() => {});
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [token]);

  useEffect(() => {
    if (!open) polling.current = false;
  }, [open]);

  const resetDialog = () => {
    setView("catalog");
    setFlow({ kind: "idle" });
    setFormError(null);
    setClientId("");
    setClientSecret("");
    setCustomFor(null);
    setFieldsFor(null);
    setFieldValues({});
    setFieldsLabel("");
  };

  // --- typed credentials (a service token, an API key) --------------------

  const openFields = (kind: string) => {
    const entry = catalog.find((c) => c.kind === kind);
    const defaults: Record<string, string> = {};
    for (const f of entry?.credential_fields ?? []) {
      defaults[f.name] = f.secret ? "" : (f.default ?? "");
    }
    setFieldsKind(kind);
    setFieldsFor(null);
    setFieldValues(defaults);
    setFieldsLabel("");
    setFormError(null);
    setView("fields");
  };

  const openReplace = async (inst: ConnectorInstallationInfo) => {
    resetDialog();
    setFieldsKind(inst.kind);
    setFieldsFor(inst);
    setView("fields");
    setOpen(true);
    try {
      setFieldValues(await fetchConnectorFields(token, inst.id));
    } catch (e) {
      setFormError((e as Error).message);
    }
  };

  const fieldsComplete = (fieldsEntry?.credential_fields ?? []).every(
    (f) =>
      // Replacing: an empty secret keeps the stored one.
      (fieldsFor !== null && f.secret) || (fieldValues[f.name] ?? "").trim() !== ""
  );

  const saveFields = async () => {
    setBusy(true);
    setFormError(null);
    const values = Object.fromEntries(
      Object.entries(fieldValues).map(([k, v]) => [k, v.trim()])
    );
    try {
      if (fieldsFor) {
        upsertInstallation(await updateConnectorFields(token, fieldsFor.id, values));
      } else {
        await installFieldsConnector(token, fieldsKind, values, fieldsLabel.trim());
        setInstallations(await fetchInstallations(token));
      }
      resetDialog();
      setOpen(false);
    } catch (e) {
      setFormError((e as Error).message);
    } finally {
      setBusy(false);
    }
  };

  // --- OAuth install (popup + poll) ---------------------------------------

  const connect = async (kind: string) => {
    setFlow({ kind: "starting" });
    try {
      const { login_id, authorize_url } = await startConnectorOAuth(token, kind);
      window.open(authorize_url, "_blank", "noopener,noreferrer");
      setFlow({ kind: "waiting", loginId: login_id });
      polling.current = true;
      const done = await awaitConnectorOAuth(token, login_id, () => polling.current);
      if (done === null) return;
      polling.current = false;
      setInstallations(await fetchInstallations(token));
      setFlow({ kind: "idle" });
      setOpen(false);
    } catch (e) {
      setFlow({ kind: "error", message: (e as Error).message });
    }
  };

  // --- configure a built-in connector's OAuth client ----------------------

  const openSetup = async (kind: string) => {
    setSetupKind(kind);
    setClientId("");
    setClientSecret("");
    setFormError(null);
    setSetupRedirect(browserRedirect);
    setView("setup");
    try {
      const cfg = await getOAuthClient(token, kind);
      setSetupRedirect(cfg.redirect_uri || browserRedirect);
      if (cfg.client_id) setClientId(cfg.client_id);
    } catch {
      // keep the browser-derived redirect
    }
  };

  const saveSetup = async () => {
    setBusy(true);
    setFormError(null);
    try {
      await setOAuthClient(token, setupKind, clientId.trim(), clientSecret.trim());
      await refreshCatalog();
      resetDialog();
    } catch (e) {
      setFormError((e as Error).message);
    } finally {
      setBusy(false);
    }
  };

  const handleOpenChange = (v: boolean) => {
    if (!v && flow.kind === "waiting") cancelConnectorOAuth(token, flow.loginId);
    if (!v) resetDialog();
    setOpen(v);
  };

  const disconnect = async (id: string) => {
    const inst = installations.find((i) => i.id === id);
    const name = inst?.label ?? "this Connector";
    // Undone only by signing in again, and every Agent using it loses its
    // tools at once: asked, never one stray tap (interaction-review.md §1.2).
    if (
      !window.confirm(
        `Disconnect ${name}? Its Agents lose its tools, and it has to be signed in to again.`
      )
    )
      return;
    setDisconnectError(null);
    try {
      const revoked = await deleteInstallation(token, id);
      removeInstallation(id);
      setRevokeNotice(
        revoked === false
          ? `${inst?.label ?? "The connector"} is disconnected here, but its provider ` +
              "did not confirm the access was withdrawn. Remove Octopus's access in " +
              "your account's security settings with the provider too."
          : null
      );
    } catch (e) {
      // The row stays, because it is still connected; say why.
      setDisconnectError(
        `${name} could not be disconnected: ${e instanceof Error ? e.message : "the request failed"}.`
      );
    }
  };

  // --- custom Connectors ----------------------------------------------------

  const openCustom = (view: "custom" | "manage", inst: ConnectorInstallationInfo) => {
    resetDialog();
    setCustomFor(inst);
    setView(view);
    setOpen(true);
  };

  const connected = async (id: string) => {
    const now = await fetchInstallations(token);
    setInstallations(now);
    const inst = now.find((i) => i.id === id);
    if (inst) openCustom("manage", inst);
    else setOpen(false);
  };

  const errorCount = installations.filter((i) => i.needs_reconnect).length;

  return (
    <div className="connectors-page flex min-h-0 flex-1 flex-col">
      <PageHeader
        crumbs={["Connectors"]}
        meta={
          <>
            {installations.length} · {installations.length - errorCount} healthy
            {errorCount > 0 && ` · ${errorCount} error`}
          </>
        }
        onToggleSidebar={onToggleSidebar}
        actions={
          <Button
            className="btn-connector-add"
            size="sm"
            onClick={() => {
              resetDialog();
              setOpen(true);
            }}
          >
            + New Connector
          </Button>
        }
      />

      <div className="page-body">
        {revokeNotice && (
          <p
            className="connector-revoke-notice mb-4 rounded-md border border-warn-border bg-warn-bg/40 px-4 py-3 text-sm text-gray-900"
            role="status"
          >
            {revokeNotice}
          </p>
        )}
        {disconnectError && (
          <p
            className="connector-disconnect-error mb-4 rounded-md border border-danger-border bg-danger-bg px-4 py-3 text-sm text-destructive"
            role="alert"
          >
            {disconnectError}
          </p>
        )}
        <div className="connector-list grid gap-4 md:grid-cols-2 xl:grid-cols-3">
          {installations.map((inst) => (
            <div
              key={inst.id}
              className={`connector-item group card px-5 py-4 transition-colors ${
                inst.needs_reconnect ? "border-warn-border bg-warn-bg/40" : ""
              }`}
            >
              <div className="flex items-center gap-2.5">
                <span className="tile tile-lg tile-blue font-mono text-[10px] uppercase">
                  {(inst.server ? inst.label : inst.kind).slice(0, 2)}
                </span>
                <span className="connector-label truncate text-[15px] font-semibold text-gray-950">
                  {inst.label}
                </span>
                <span
                  className={`ml-auto inline-block size-2 shrink-0 rounded-full ${
                    inst.needs_reconnect ? "bg-warn" : "bg-success"
                  }`}
                  aria-label={inst.needs_reconnect ? "needs reconnect" : "healthy"}
                />
              </div>

              <div className="connector-kind break-anywhere mt-3 font-mono text-[11.5px] text-gray-700">
                {inst.server ? (
                  <>
                    <span className="text-primary-300">{hostOf(inst.server.url)}</span>
                    {` · ${toolCount(inst.server.tools, inst.server.off)}`}
                  </>
                ) : (
                  <>
                    <span className="text-primary-300">{inst.kind}</span>
                    {inst.external_account_id && ` · ${inst.external_account_id}`}
                  </>
                )}
              </div>

              <div className="mt-3 flex flex-wrap items-center gap-2">
                {inst.needs_reconnect ? (
                  <>
                    <span className="pill pill-warn text-[10.5px]">
                      needs reconnect
                    </span>
                    <button
                      className="btn-connector-reconnect pill bg-warn text-[10.5px] text-white"
                      onClick={() => {
                        if (inst.auth_type === "api_key") {
                          openReplace(inst);
                          return;
                        }
                        if (inst.server) {
                          openCustom("custom", inst);
                          return;
                        }
                        resetDialog();
                        setOpen(true);
                        connect(inst.kind);
                      }}
                    >
                      Reconnect →
                    </button>
                  </>
                ) : (
                  <span className="pill pill-success text-[10.5px]">
                    <span className="dot" />
                    connected
                  </span>
                )}
                {inst.server && (
                  <button
                    className="btn-connector-manage ml-auto inline-flex size-7 items-center justify-center rounded-md text-gray-600 transition-colors hover:bg-gray-100 hover:text-gray-950"
                    onClick={() => openCustom("manage", inst)}
                    title="Tools and Agents"
                    aria-label={`The tools and Agents of ${inst.label}`}
                  >
                    <IconAdjustments size={15} />
                  </button>
                )}
                {inst.auth_type === "api_key" && (
                  <button
                    className="btn-connector-credentials btn-delete ml-auto inline-flex size-7 items-center justify-center rounded-md text-gray-600 opacity-0 transition-opacity hover:bg-gray-100 hover:text-gray-950 group-hover:opacity-100 focus-visible:opacity-100"
                    onClick={() => openReplace(inst)}
                    title="Replace credentials"
                    aria-label={`Replace the credentials of ${inst.label}`}
                  >
                    <IconKey size={15} />
                  </button>
                )}
                <button
                  className={`btn-connector-delete ${inst.auth_type === "api_key" || inst.server ? "" : "ml-auto "} btn-delete inline-flex size-7 items-center justify-center rounded-md text-gray-600 opacity-0 transition-opacity hover:bg-danger-bg hover:text-destructive group-hover:opacity-100 focus-visible:opacity-100`}
                  onClick={() => disconnect(inst.id)}
                  title="Disconnect"
                  aria-label={`Disconnect ${inst.label}`}
                >
                  <IconX size={15} />
                </button>
              </div>
            </div>
          ))}

          <button
            type="button"
            className="btn-connector-add-card flex min-h-[132px] flex-col items-center justify-center gap-2.5 rounded-xl border border-dashed border-gray-400 text-gray-700 transition-colors hover:border-primary-200 hover:text-primary"
            onClick={() => {
              resetDialog();
              setOpen(true);
            }}
          >
            <span className="inline-flex size-8 items-center justify-center rounded-lg bg-gray-100">
              <IconPlus size={16} />
            </span>
            <span className="text-[13px]">Connect a service</span>
          </button>
        </div>

        <div className="mt-5 flex items-start gap-3 rounded-xl border border-primary-100 bg-primary-50/60 px-5 py-4">
          <span className="tile tile-lg bg-primary text-white">
            <IconPlugConnected size={15} />
          </span>
          <p className="text-[13px] leading-relaxed text-gray-900">
            Sign-ins are kept encrypted on this server. An Agent is given a
            Connector's tools, never its secret. Choose which Agents use a
            Connector in each Agent's settings.
          </p>
        </div>
      </div>

      <Dialog open={open} onOpenChange={handleOpenChange}>
        <DialogContent className="connector-catalog">
          {view === "catalog" && (
            <>
              <DialogHeader>
                <DialogTitle>Connectors</DialogTitle>
                <DialogDescription>
                  Connect a third-party account once, then enable it per agent
                  in Agent settings. Tokens are stored encrypted at rest.
                </DialogDescription>
              </DialogHeader>

              {flow.kind === "waiting" && (
                <p className="text-sm text-muted-foreground">
                  Waiting for sign-in in the opened tab…
                </p>
              )}
              {flow.kind === "starting" && (
                <p className="text-sm text-muted-foreground">Starting sign-in…</p>
              )}
              {flow.kind === "error" && (
                <p className="text-sm text-destructive">{flow.message}</p>
              )}

              <div className="flex flex-col gap-2">
                {catalog.map((c) => (
                  <div
                    key={c.kind}
                    className="connector-catalog-item flex items-center gap-3 rounded-lg border-[0.7px] border-border px-3 py-2"
                  >
                    <div className="flex-1 min-w-0">
                      <div className="text-sm font-medium text-foreground">
                        {c.display_name}
                      </div>
                      {!c.available && (
                        <div className="text-xs text-muted-foreground">
                          Needs a one-time setup: an app registered with {c.display_name}.
                        </div>
                      )}
                    </div>
                    {c.available ? (
                      <Button
                        size="sm"
                        className="btn-connector-connect"
                        disabled={flow.kind === "waiting" || flow.kind === "starting"}
                        onClick={() =>
                          c.auth === "fields" ? openFields(c.kind) : connect(c.kind)
                        }
                      >
                        Connect
                      </Button>
                    ) : (
                      <Button
                        size="sm"
                        variant="secondary"
                        className="btn-connector-setup"
                        onClick={() => openSetup(c.kind)}
                      >
                        Set up
                      </Button>
                    )}
                  </div>
                ))}
              </div>

              <button
                type="button"
                className="btn-connector-add-custom flex items-center gap-3 rounded-lg border-[0.7px] border-dashed border-gray-400 px-3 py-2.5 text-left transition-colors hover:border-primary-200 hover:text-primary"
                onClick={() => {
                  setFormError(null);
                  setView("custom");
                }}
              >
                <IconPlus size={16} className="shrink-0 text-gray-700" />
                <span className="min-w-0">
                  <span className="block text-sm font-medium">Add custom Connector</span>
                  <span className="block text-xs text-muted-foreground">
                    Any MCP server, by its address
                  </span>
                </span>
              </button>
            </>
          )}

          {view === "setup" && (
            <>
              <DialogHeader>
                <DialogTitle>Set up {setupEntry?.display_name ?? setupKind}</DialogTitle>
                <DialogDescription>
                  Register an OAuth app with the provider, set its callback to
                  the redirect URI below, then paste the client id and secret.
                </DialogDescription>
              </DialogHeader>
              <div className="space-y-3">
                {setupEntry?.setup_steps && setupEntry.setup_steps.length > 0 && (
                  <ol className="list-decimal space-y-1 pl-5 text-xs text-muted-foreground">
                    {setupEntry.setup_steps.map((s, i) => (
                      <li key={i}>{s}</li>
                    ))}
                  </ol>
                )}
                {setupEntry?.setup_url && (
                  <a
                    href={setupEntry.setup_url}
                    target="_blank"
                    rel="noopener noreferrer"
                    className="connector-setup-link inline-block text-sm text-primary hover:underline"
                  >
                    Open {setupEntry.display_name} developer settings ↗
                  </a>
                )}
                <RedirectAddress uri={setupRedirect} />
                <div className="space-y-1.5">
                  <Label htmlFor="setup-client-id">Client ID</Label>
                  <Input
                    id="setup-client-id"
                    value={clientId}
                    onChange={(e) => setClientId(e.target.value)}
                  />
                </div>
                <div className="space-y-1.5">
                  <Label htmlFor="setup-client-secret">Client secret</Label>
                  <Input
                    id="setup-client-secret"
                    type="password"
                    value={clientSecret}
                    onChange={(e) => setClientSecret(e.target.value)}
                  />
                </div>
                {formError && <p className="text-sm text-destructive">{formError}</p>}
              </div>
              <div className="flex items-center justify-between gap-2">
                <Button variant="ghost" size="sm" onClick={() => setView("catalog")}>
                  <IconArrowLeft size={14} /> Back
                </Button>
                <Button
                  size="sm"
                  className="btn-connector-save-client"
                  disabled={busy || !clientId.trim() || !clientSecret.trim()}
                  onClick={saveSetup}
                >
                  {busy ? "Saving…" : "Save"}
                </Button>
              </div>
            </>
          )}

          {view === "fields" && (
            <>
              <DialogHeader>
                <DialogTitle>
                  {fieldsFor
                    ? `Replace the credentials of ${fieldsFor.label}`
                    : `Connect ${fieldsEntry?.display_name ?? fieldsKind}`}
                </DialogTitle>
                <DialogDescription>
                  Checked against the service before they are saved, then stored
                  encrypted. A secret is never shown again
                  {fieldsFor ? " — leave it empty to keep the stored one." : "."}
                </DialogDescription>
              </DialogHeader>
              <div className="connector-fields-form space-y-3">
                {!fieldsFor &&
                  fieldsEntry?.setup_steps &&
                  fieldsEntry.setup_steps.length > 0 && (
                    <ol className="list-decimal space-y-1 pl-5 text-xs text-muted-foreground">
                      {fieldsEntry.setup_steps.map((step, i) => (
                        <li key={i}>{step}</li>
                      ))}
                    </ol>
                  )}
                {(fieldsEntry?.credential_fields ?? []).map((f) => (
                  <div key={f.name} className="space-y-1.5">
                    <Label htmlFor={`cf-${f.name}`}>{f.label}</Label>
                    <Input
                      id={`cf-${f.name}`}
                      name={f.name}
                      type={f.secret ? "password" : f.url ? "url" : "text"}
                      autoComplete={f.secret ? "new-password" : "off"}
                      placeholder={
                        f.secret && fieldsFor ? "Leave empty to keep the stored one" : (f.default ?? "")
                      }
                      value={fieldValues[f.name] ?? ""}
                      onChange={(e) =>
                        setFieldValues((v) => ({ ...v, [f.name]: e.target.value }))
                      }
                    />
                    {f.help && <p className="text-xs text-muted-foreground">{f.help}</p>}
                  </div>
                ))}
                {!fieldsFor && (
                  <div className="space-y-1.5">
                    <Label htmlFor="cf-label">Name (optional)</Label>
                    <Input
                      id="cf-label"
                      placeholder="Defaults to the service's host"
                      value={fieldsLabel}
                      onChange={(e) => setFieldsLabel(e.target.value)}
                    />
                  </div>
                )}
                {formError && (
                  <p className="connector-fields-error text-sm text-destructive">{formError}</p>
                )}
              </div>
              <div className="flex items-center justify-between gap-2">
                {fieldsFor ? (
                  <span />
                ) : (
                  <Button variant="ghost" size="sm" onClick={() => setView("catalog")}>
                    <IconArrowLeft size={14} /> Back
                  </Button>
                )}
                <Button
                  size="sm"
                  className="btn-connector-save-fields"
                  disabled={busy || !fieldsComplete}
                  onClick={saveFields}
                >
                  {busy ? "Checking…" : fieldsFor ? "Save" : "Connect"}
                </Button>
              </div>
            </>
          )}

          {view === "custom" && (
            <AddCustomConnector
              again={customFor}
              onBack={customFor ? null : () => setView("catalog")}
              onConnected={connected}
            />
          )}

          {view === "manage" && customFor && (
            <ManageConnector installation={customFor} onDone={() => handleOpenChange(false)} />
          )}
        </DialogContent>
      </Dialog>
    </div>
  );
}

function hostOf(url: string): string {
  try {
    return new URL(url).host;
  } catch {
    return url;
  }
}

function toolCount(on: number, off: number): string {
  const tools = `${on} ${on === 1 ? "tool" : "tools"}`;
  return off > 0 ? `${tools}, ${off} off` : tools;
}
