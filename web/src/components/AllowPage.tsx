import { useCallback, useEffect, useState } from "react";
import type { SignInRequest } from "../api";
import {
  allowSignIn,
  ChannelRequestError,
  denySignIn,
  fetchSignInRequest,
} from "../api/channels";
import { loadIdentity } from "../lib/loadIdentity";
import { useSessionStore, type Agent } from "../stores/sessionStore";
import { ChannelAgentPicker } from "./ChannelAgents";
import { StandalonePage } from "./StandalonePage";
import { Button } from "./ui/button";

/** "Let this app in?" — where an outside app's sign-in lands (channels.md §5).
 *
 * The app names itself, so the page also says where the answer is sent, which
 * the app cannot make up. Allow makes its Channel, which reaches the Agents
 * ticked here and no others; an app that had one finds its Agents ticked.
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
  const agents = useSessionStore((s) => s.agents);
  const setAgents = useSessionStore((s) => s.setAgents);
  const setToken = useSessionStore((s) => s.setToken);

  const [asking, setAsking] = useState<SignInRequest | null>(null);
  const [gone, setGone] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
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
        loadIdentity(),
      ]);
      if (!res.ok) throw new Error(`Could not read your Agents (HTTP ${res.status}).`);
      const mine = (await res.json()) as Agent[];
      setAgents(mine);
      setChosen(request.agents.filter((id) => mine.some((a) => a.id === id)));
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

  const ready = chosen.length > 0;

  return (
    <StandalonePage className="allow-page" card="main" cardClassName="max-w-md p-6 sm:p-8">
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
              if (ready && !busy) void decide(() => allowSignIn(token, requestId, chosen));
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

            <fieldset className="grid">
              <legend className="mb-2 text-sm font-medium text-gray-950">
                Agents it may reach
              </legend>
              <ChannelAgentPicker agents={agents} chosen={chosen} onChange={setChosen} />
              {asking.channel && (
                <p className="allow-again mt-2 text-[12.5px] text-gray-700">
                  It has been here before, as {asking.channel}. Allowing it goes on with the same
                  Channel.
                </p>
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
    </StandalonePage>
  );
}
