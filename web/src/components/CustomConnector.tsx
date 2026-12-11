import { useEffect, useRef, useState } from "react";
import { IconArrowLeft, IconExternalLink, IconRefresh } from "@tabler/icons-react";
import type { ConnectorInstallationInfo, McpToolInfo } from "../api";
import {
  addMcpConnector,
  awaitConnectorOAuth,
  cancelConnectorOAuth,
  checkMcpTools,
  fetchAgentConnectors,
  fetchMcpTools,
  setMcpToolsOff,
  signInMcpConnector,
  toggleAgentConnector,
  updateInstallation,
} from "../api/connectors";
import { useSessionStore } from "../stores/sessionStore";
import { Button } from "./ui/button";
import { DialogDescription, DialogHeader, DialogTitle } from "./ui/dialog";
import { Input } from "./ui/input";
import { Label } from "./ui/label";

/** What to register with a service, for a sign-in to come back to. */
export function RedirectAddress({ uri }: { uri: string }) {
  return (
    <div className="space-y-1">
      <Label>Redirect URI (register this with the provider)</Label>
      <div className="flex items-center gap-2">
        <code className="flex-1 break-all rounded-md border-[0.7px] border-border bg-muted/40 px-2 py-1.5 text-xs font-mono text-foreground">
          {uri}
        </code>
        <Button
          type="button"
          variant="secondary"
          size="sm"
          className="btn-copy-redirect shrink-0"
          onClick={() => navigator.clipboard?.writeText(uri).catch(() => {})}
        >
          Copy
        </Button>
      </div>
    </div>
  );
}

/** Add a custom Connector: an address, and its own sign-in (plugins.md §2).
 *
 * The server decides what is asked. Most need nothing more than the address;
 * the fields for a key, and for a client made by hand, appear for one that
 * says it wants them. With `again` it signs that Connector in anew instead. */
export function AddCustomConnector({
  again,
  onBack,
  onConnected,
}: {
  again: ConnectorInstallationInfo | null;
  onBack: (() => void) | null;
  onConnected: (id: string) => void | Promise<void>;
}) {
  const token = useSessionStore((s) => s.token);
  const [url, setUrl] = useState("");
  const [name, setName] = useState("");
  const [withKey, setWithKey] = useState(again?.server?.auth === "key");
  const [key, setKey] = useState("");
  // Where a client made by hand has to send people back to; set once it is needed.
  const [redirect, setRedirect] = useState<string | null>(null);
  const [clientId, setClientId] = useState("");
  const [clientSecret, setClientSecret] = useState("");
  const [busy, setBusy] = useState(false);
  const [signIn, setSignIn] = useState<{ loginId: string; url: string } | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const waitingFor = useRef<string | null>(null);

  useEffect(
    () => () => {
      // Closed while the person was away signing in: nobody is waiting.
      if (waitingFor.current) void cancelConnectorOAuth(token, waitingFor.current);
      waitingFor.current = null;
    },
    [token]
  );

  const connect = async () => {
    setBusy(true);
    setError(null);
    setNotice(null);
    const given = {
      key: withKey ? key.trim() : null,
      client_id: redirect ? clientId.trim() : null,
      client_secret: redirect ? clientSecret.trim() : null,
    };
    try {
      const answer = again
        ? await signInMcpConnector(token, again.id, given)
        : await addMcpConnector(token, { url: url.trim(), label: name.trim() || null, ...given });
      if (answer.installation) return void (await onConnected(answer.installation.id));
      if (answer.needs === "key") {
        setWithKey(true);
        setNotice("This server wants a key. Its own site or settings will have one.");
        return;
      }
      if (answer.needs === "client") {
        setRedirect(answer.redirect_uri ?? "");
        setNotice(
          "This service has to be told about Octopus first. Register an app there with " +
            "the address below, then fill in what it gives you."
        );
        return;
      }
      const loginId = answer.login_id ?? "";
      const page = answer.authorize_url ?? "";
      waitingFor.current = loginId;
      setSignIn({ loginId, url: page });
      window.open(page, "_blank", "noopener,noreferrer");
      const done = await awaitConnectorOAuth(token, loginId, () => waitingFor.current === loginId);
      if (done === null) return;
      waitingFor.current = null;
      await onConnected(done);
    } catch (e) {
      waitingFor.current = null;
      setSignIn(null);
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  };

  const ready =
    (again !== null || url.trim() !== "") &&
    (!withKey || key.trim() !== "") &&
    (redirect === null || clientId.trim() !== "");

  return (
    <form
      className="custom-connector-form grid gap-4"
      onSubmit={(e) => {
        e.preventDefault();
        if (ready && !busy) void connect();
      }}
    >
      <DialogHeader>
        <DialogTitle>{again ? `Reconnect ${again.label}` : "Add custom Connector"}</DialogTitle>
        <DialogDescription>
          {again
            ? "Its tools, its Agents and what you switched off stay as they are."
            : "Give the address of an MCP server. If it has a sign-in, Octopus takes you there."}
        </DialogDescription>
      </DialogHeader>

      {signIn ? (
        <div className="custom-connector-waiting space-y-2 text-sm text-gray-900">
          <p>Waiting for you to sign in, in the other tab.</p>
          <a
            href={signIn.url}
            target="_blank"
            rel="noopener noreferrer"
            className="inline-flex items-center gap-1 text-primary hover:underline"
          >
            Open the sign-in page <IconExternalLink size={14} />
          </a>
        </div>
      ) : (
        <div className="space-y-3">
          {!again && (
            <>
              <div className="space-y-1.5">
                <Label htmlFor="custom-url">Address</Label>
                <Input
                  id="custom-url"
                  type="url"
                  inputMode="url"
                  autoFocus
                  autoComplete="off"
                  placeholder="https://api.example.com/mcp"
                  value={url}
                  onChange={(e) => setUrl(e.target.value)}
                />
              </div>
              <div className="space-y-1.5">
                <Label htmlFor="custom-name">Name (optional)</Label>
                <Input
                  id="custom-name"
                  autoComplete="off"
                  placeholder="The server's own name"
                  value={name}
                  onChange={(e) => setName(e.target.value)}
                />
              </div>
            </>
          )}
          {notice && (
            <p className="custom-connector-notice text-sm text-gray-900" role="status">
              {notice}
            </p>
          )}
          {withKey && (
            <div className="space-y-1.5">
              <Label htmlFor="custom-key">Key</Label>
              <Input
                id="custom-key"
                type="password"
                autoComplete="new-password"
                value={key}
                onChange={(e) => setKey(e.target.value)}
              />
            </div>
          )}
          {redirect !== null && !withKey && (
            <>
              <RedirectAddress uri={redirect} />
              <div className="space-y-1.5">
                <Label htmlFor="custom-client-id">Client ID</Label>
                <Input
                  id="custom-client-id"
                  autoComplete="off"
                  value={clientId}
                  onChange={(e) => setClientId(e.target.value)}
                />
              </div>
              <div className="space-y-1.5">
                <Label htmlFor="custom-client-secret">Client secret (if it gives one)</Label>
                <Input
                  id="custom-client-secret"
                  type="password"
                  autoComplete="new-password"
                  value={clientSecret}
                  onChange={(e) => setClientSecret(e.target.value)}
                />
              </div>
            </>
          )}
          <button
            type="button"
            className="btn-custom-key text-[13px] text-primary hover:underline"
            onClick={() => {
              setWithKey(!withKey);
              setNotice(null);
              setError(null);
            }}
          >
            {withKey ? "Sign in instead" : "Use a key instead of signing in"}
          </button>
        </div>
      )}
      {error && (
        <p className="custom-connector-error text-sm text-destructive" role="alert">
          {error}
        </p>
      )}

      <div className="flex items-center justify-between gap-2">
        {onBack && !signIn ? (
          <Button type="button" variant="ghost" size="sm" onClick={onBack}>
            <IconArrowLeft size={14} /> Back
          </Button>
        ) : (
          <span />
        )}
        {!signIn && (
          <Button type="submit" size="sm" className="btn-custom-connect" disabled={busy || !ready}>
            {busy ? "Connecting…" : "Connect"}
          </Button>
        )}
      </div>
    </form>
  );
}

const BOX = "size-4 shrink-0 accent-[hsl(var(--primary-600))]";

/** What a custom Connector brings, and who has it: its name, its Agents, and
 * its tools, each of which can be switched off. Every change is kept at once. */
export function ManageConnector({
  installation,
  onDone,
}: {
  installation: ConnectorInstallationInfo;
  onDone: () => void;
}) {
  const token = useSessionStore((s) => s.token);
  const agents = useSessionStore((s) => s.agents).filter((a) => !a.archived);
  const id = installation.id;
  // As it is now: renaming it here changes it in the store.
  const label =
    useSessionStore((s) => s.connectorInstallations.find((i) => i.id === id)?.label) ??
    installation.label;
  const [name, setName] = useState(label);
  const [tools, setTools] = useState<McpToolInfo[] | null>(null);
  const [has, setHas] = useState<string[] | null>(null);
  const [checking, setChecking] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const ids = agents.map((a) => a.id).join(" ");

  const attempt = async (work: () => Promise<void>) => {
    setError(null);
    try {
      await work();
    } catch (e) {
      setError((e as Error).message);
    }
  };

  useEffect(() => {
    let live = true;
    void attempt(async () => {
      const got = await fetchMcpTools(token, id);
      if (live) setTools(got.tools);
    });
    return () => {
      live = false;
    };
  }, [token, id]);

  useEffect(() => {
    let live = true;
    void attempt(async () => {
      const all = ids ? ids.split(" ") : [];
      const enabled = await Promise.all(
        all.map(async (a) => (await fetchAgentConnectors(token, a)).includes(id))
      );
      if (live) setHas(all.filter((_, i) => enabled[i]));
    });
    return () => {
      live = false;
    };
  }, [token, id, ids]);

  const rename = () =>
    attempt(async () => {
      const next = name.trim();
      if (!next) return setName(label);
      if (next === label) return;
      useSessionStore.getState().upsertConnectorInstallation(
        await updateInstallation(token, id, { label: next })
      );
    });

  const give = (agentId: string, on: boolean) =>
    attempt(async () => {
      const set = (to: boolean) =>
        setHas((now) => [...(now ?? []).filter((a) => a !== agentId), ...(to ? [agentId] : [])]);
      set(on);
      try {
        await toggleAgentConnector(token, agentId, id, on);
      } catch (e) {
        set(!on);
        throw e;
      }
    });

  const keepTools = (next: McpToolInfo[]) =>
    attempt(async () => {
      const before = tools;
      setTools(next);
      try {
        useSessionStore.getState().upsertConnectorInstallation(
          await setMcpToolsOff(token, id, next.filter((t) => !t.on).map((t) => t.name))
        );
      } catch (e) {
        setTools(before);
        throw e;
      }
    });

  const check = () =>
    attempt(async () => {
      setChecking(true);
      try {
        setTools((await checkMcpTools(token, id)).tools);
      } finally {
        setChecking(false);
      }
    });

  const on = tools?.filter((t) => t.on).length ?? 0;

  return (
    <div className="manage-connector grid min-w-0 gap-5">
      <DialogHeader>
        <DialogTitle>{label}</DialogTitle>
        <DialogDescription className="break-all">{installation.server?.url}</DialogDescription>
      </DialogHeader>

      <div className="space-y-1.5">
        <Label htmlFor="manage-name">Name</Label>
        <Input
          id="manage-name"
          value={name}
          maxLength={60}
          onChange={(e) => setName(e.target.value)}
          onBlur={() => void rename()}
          onKeyDown={(e) => {
            if (e.key === "Enter") e.currentTarget.blur();
          }}
        />
      </div>

      <section className="space-y-1.5">
        <h3 className="text-sm font-medium text-gray-950">Agents that can use it</h3>
        <div className="manage-agents max-h-[min(11rem,20dvh)] divide-y divide-gray-300 overflow-y-auto rounded-xl border border-gray-400">
          {agents.map((a) => (
            <label key={a.id} className="flex cursor-pointer items-center gap-3 px-4 py-2">
              <input
                type="checkbox"
                className={BOX}
                disabled={has === null}
                checked={has?.includes(a.id) ?? false}
                onChange={(e) => void give(a.id, e.target.checked)}
              />
              <span aria-hidden>{a.avatar || "🐙"}</span>
              <span className="min-w-0 truncate text-[13.5px] text-gray-900">{a.name}</span>
            </label>
          ))}
        </div>
      </section>

      <section className="min-w-0 space-y-1.5">
        <div className="flex items-center gap-2">
          <h3 className="text-sm font-medium text-gray-950">Tools</h3>
          {tools && (
            <span className="text-[12.5px] text-gray-700">
              {on} of {tools.length} on
            </span>
          )}
          <button
            type="button"
            className="btn-check-tools ml-auto inline-flex items-center gap-1 text-[13px] text-primary hover:underline disabled:opacity-60"
            disabled={checking || tools === null}
            onClick={() => void check()}
          >
            <IconRefresh size={13} /> {checking ? "Checking…" : "Check for new tools"}
          </button>
        </div>
        <div className="manage-tools max-h-[min(18rem,30dvh)] divide-y divide-gray-300 overflow-y-auto rounded-xl border border-gray-400">
          {tools === null && !error && (
            <p className="px-4 py-3 text-[13px] text-gray-700">Loading…</p>
          )}
          {tools?.length === 0 && (
            <p className="px-4 py-3 text-[13px] text-gray-700">This server has no tools.</p>
          )}
          {tools?.map((t) => (
            <label key={t.name} className="flex cursor-pointer items-start gap-3 px-4 py-2.5">
              <input
                type="checkbox"
                className={`${BOX} mt-0.5`}
                checked={t.on}
                onChange={(e) =>
                  void keepTools(
                    tools.map((x) => (x.name === t.name ? { ...x, on: e.target.checked } : x))
                  )
                }
              />
              <span className="min-w-0 flex-1">
                <span className="flex flex-wrap items-baseline gap-x-2">
                  <span className="break-all font-mono text-[12.5px] text-gray-950">{t.name}</span>
                  {t.reads && <span className="text-[12px] text-gray-700">only reads</span>}
                </span>
                {t.description && (
                  <span className="line-clamp-2 text-[12.5px] leading-snug text-gray-800">
                    {t.description}
                  </span>
                )}
              </span>
            </label>
          ))}
        </div>
      </section>

      {error && (
        <p className="manage-error text-sm text-destructive" role="alert">
          {error}
        </p>
      )}
      <div className="flex justify-end">
        <Button type="button" size="sm" className="btn-manage-done" onClick={onDone}>
          Done
        </Button>
      </div>
    </div>
  );
}
