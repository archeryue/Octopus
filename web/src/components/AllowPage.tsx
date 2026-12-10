import { useCallback, useEffect, useState } from "react";
import type { SignInRequest } from "../api";
import {
  allowSignIn,
  ChannelRequestError,
  denySignIn,
  fetchSignInRequest,
  saveChannel,
} from "../api/channels";
import { loadIdentity } from "../lib/loadIdentity";
import { refreshChannels } from "../lib/refreshChannels";
import { useSessionStore, type Agent } from "../stores/sessionStore";
import { ChannelAgentPicker } from "./ChannelAgents";
import { Button } from "./ui/button";
import { Input } from "./ui/input";
import { Label } from "./ui/label";

const NEW = "new";

/** "Let this app in?" — where an outside app's sign-in lands (channels.md §5).
 *
 * The app names itself, so the page also says where the answer is sent, which
 * the app cannot make up. What it will reach is the Channel chosen here: the
 * list is the whole of it, and each Agent says whether its past work is open.
 */
export function AllowPage({
  requestId,
  /** Leaves this page. A prop so a test can see where it went. */
  leaveTo = (url: string) => window.location.assign(url),
}: {
  requestId: string;
  leaveTo?: (url: string) => void;
}) {
  const token = useSessionStore((s) => s.token);
  const identity = useSessionStore((s) => s.identity);
  const channels = useSessionStore((s) => s.channels);
  const agents = useSessionStore((s) => s.agents);
  const setAgents = useSessionStore((s) => s.setAgents);
  const setToken = useSessionStore((s) => s.setToken);

  const [asking, setAsking] = useState<SignInRequest | null>(null);
  const [gone, setGone] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [choice, setChoice] = useState<string | null>(null);
  const [name, setName] = useState("Personal");
  const [chosen, setChosen] = useState<string[]>([]);
  const [busy, setBusy] = useState(false);
  const [left, setLeft] = useState(false);

  const failed = useCallback(
    (e: unknown) => {
      const status = e instanceof ChannelRequestError ? e.status : 0;
      // The bearer lapsed: sign in again, and come back to this same request.
      if (status === 401) setToken("");
      else if (status === 404 || status === 410) setGone((e as Error).message);
      else setError((e as Error).message);
    },
    [setToken]
  );

  const load = useCallback(async () => {
    setError(null);
    try {
      const request = await fetchSignInRequest(token, requestId);
      const [res] = await Promise.all([
        fetch(`${window.location.origin}/api/agents`, {
          headers: { Authorization: `Bearer ${token}` },
        }),
        refreshChannels(),
        loadIdentity(),
      ]);
      if (!res.ok) throw new Error(`Could not read your Agents (HTTP ${res.status}).`);
      setAgents((await res.json()) as Agent[]);
      const all = useSessionStore.getState().channels;
      setChoice(all.length === 0 ? NEW : all.length === 1 ? all[0].id : null);
      setAsking(request);
    } catch (e) {
      failed(e);
    }
  }, [token, requestId, setAgents, failed]);

  useEffect(() => {
    void load();
  }, [load]);

  const decide = async (act: () => Promise<{ redirect: string }>) => {
    setBusy(true);
    setError(null);
    try {
      const { redirect } = await act();
      setLeft(true);
      leaveTo(redirect);
    } catch (e) {
      failed(e);
    } finally {
      setBusy(false);
    }
  };

  const allow = () =>
    decide(async () => {
      let channel = choice as string;
      if (channel === NEW) {
        const made = await saveChannel(token, null, { name: name.trim(), agents: chosen });
        channel = made.id;
        // Kept if letting the app in then fails, so trying again reuses it.
        await refreshChannels();
        setChoice(made.id);
      }
      return allowSignIn(token, requestId, channel);
    });

  const ready = choice === NEW ? name.trim() !== "" && chosen.length > 0 : choice !== null;

  return (
    <div className="allow-page flex min-h-dvh items-start justify-center overflow-y-auto bg-gray-50 p-4 sm:items-center sm:p-6">
      <main className="w-full max-w-md rounded-2xl border border-gray-300 bg-card p-6 sm:p-8">
        {gone ? (
          <div className="allow-gone">
            <h1 className="text-xl font-bold text-gray-950">This request is over</h1>
            <p className="mt-2 text-sm leading-relaxed text-gray-800">{gone}</p>
            <Button
              className="btn-allow-home mt-5"
              variant="secondary"
              onClick={() => leaveTo(`${window.location.origin}/`)}
            >
              Open Octopus
            </Button>
          </div>
        ) : left ? (
          <div className="allow-done" role="status">
            <h1 className="text-xl font-bold text-gray-950">Going back to {asking?.returns_to}…</h1>
            <p className="mt-2 text-sm leading-relaxed text-gray-800">
              If nothing happens, return to the app yourself.
            </p>
          </div>
        ) : !asking ? (
          error ? (
            <>
              <p role="alert" className="text-sm text-destructive">
                {error}
              </p>
              <Button className="btn-allow-retry mt-4" variant="secondary" onClick={load}>
                Try again
              </Button>
            </>
          ) : (
            <p className="text-sm text-gray-800">Loading…</p>
          )
        ) : (
          <form
            className="grid gap-5"
            onSubmit={(e) => {
              e.preventDefault();
              if (ready && !busy) void allow();
            }}
          >
            <div>
              <h1 className="text-xl font-bold leading-snug text-gray-950">
                Let <span className="allow-app break-words">{asking.app}</span> reach your Agents?
              </h1>
              <p className="mt-2 text-sm leading-relaxed text-gray-800">
                The answer goes to{" "}
                <strong className="allow-returns-to break-all font-semibold text-gray-950">
                  {asking.returns_to}
                </strong>
                . If you did not just start this there, choose Deny.
              </p>
              {identity?.label && (
                <p className="allow-identity mt-1 text-[12.5px] text-gray-700">
                  Signed in as {identity.label}
                </p>
              )}
            </div>

            <fieldset className="grid gap-2">
              <legend className="mb-2 text-sm font-medium text-gray-950">
                {channels.length === 0 ? "The Channel it connects to" : "Choose its Channel"}
              </legend>
              {channels.map((c) => (
                <Choice
                  key={c.id}
                  value={c.id}
                  checked={choice === c.id}
                  onChoose={setChoice}
                  title={c.name}
                >
                  {c.agents.length === 0
                    ? "It reaches no Agent yet."
                    : c.agents.map((a) => (
                        <span key={a.id} className="block">
                          {a.name}
                          {a.may_read ? " · past work can be read" : " · past work is private"}
                        </span>
                      ))}
                </Choice>
              ))}
              {channels.length > 0 && (
                <Choice
                  value={NEW}
                  checked={choice === NEW}
                  onChoose={setChoice}
                  title="A new Channel"
                >
                  Choose the Agents it reaches.
                </Choice>
              )}
              {choice === NEW && (
                <div className="allow-new-channel mt-1 grid gap-3">
                  <div className="space-y-1.5">
                    <Label htmlFor="allow-channel-name">Name</Label>
                    <Input
                      id="allow-channel-name"
                      value={name}
                      maxLength={100}
                      onChange={(e) => setName(e.target.value)}
                    />
                  </div>
                  <div className="space-y-1.5">
                    <Label>Agents it reaches</Label>
                    <ChannelAgentPicker agents={agents} chosen={chosen} onChange={setChosen} />
                  </div>
                </div>
              )}
            </fieldset>

            <p className="text-[13px] leading-relaxed text-gray-800">
              It can message these Agents and send them files, as you. You can disconnect it on the
              Channels page at any time.
            </p>

            {error && (
              <p role="alert" className="text-sm text-destructive">
                {error}
              </p>
            )}
            <div className="grid grid-cols-2 gap-3">
              <Button
                type="button"
                variant="outline"
                className="btn-deny h-11"
                disabled={busy}
                onClick={() => decide(() => denySignIn(token, requestId))}
              >
                Deny
              </Button>
              <Button type="submit" className="btn-allow h-11" disabled={!ready || busy}>
                Allow
              </Button>
            </div>
          </form>
        )}
      </main>
    </div>
  );
}

function Choice({
  value,
  checked,
  onChoose,
  title,
  children,
}: {
  value: string;
  checked: boolean;
  onChoose: (value: string) => void;
  title: string;
  children: React.ReactNode;
}) {
  return (
    <label
      className={`allow-channel flex cursor-pointer items-start gap-3 rounded-xl border px-4 py-3 ${
        checked ? "border-primary bg-primary-50" : "border-gray-400"
      }`}
    >
      <input
        type="radio"
        name="channel"
        value={value}
        checked={checked}
        onChange={() => onChoose(value)}
        className="mt-0.5 size-4 shrink-0 accent-[hsl(var(--primary-600))]"
      />
      <span className="min-w-0">
        <span className="block text-[14px] font-medium text-gray-950">{title}</span>
        <span className="mt-0.5 block text-[12.5px] leading-relaxed text-gray-800">{children}</span>
      </span>
    </label>
  );
}
