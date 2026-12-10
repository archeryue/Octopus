/** Typed fetch wrappers for /api/channels and the page that lets an outside
 * app in (channels.md §5, §10). */

import type {
  ChannelInfo,
  ChannelPairing,
  ChannelsResponse,
  SignInDecided,
  SignInRequest,
} from ".";

const API = window.location.origin;

/** A refusal in the server's own words, with its status: the sign-in page
 * treats one that has expired differently from one that did not get through. */
export class ChannelRequestError extends Error {
  readonly status: number;

  constructor(message: string, status: number) {
    super(message);
    this.status = status;
  }
}

async function call<T>(token: string, path: string, method = "GET", body?: unknown): Promise<T> {
  let res: Response;
  try {
    res = await fetch(`${API}${path}`, {
      method,
      headers: { "Content-Type": "application/json", Authorization: `Bearer ${token}` },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  } catch {
    throw new ChannelRequestError("Could not reach Octopus. Try again.", 0);
  }
  if (!res.ok) {
    const detail = (await res.json().catch(() => null))?.detail;
    throw new ChannelRequestError(
      typeof detail === "string" && detail ? detail : `That did not work (HTTP ${res.status}).`,
      res.status
    );
  }
  return (res.status === 204 ? undefined : await res.json()) as T;
}

const at = (id: string) => encodeURIComponent(id);

export const fetchChannels = (token: string) => call<ChannelsResponse>(token, "/api/channels");

export const saveChannel = (
  token: string,
  id: string | null,
  values: { name: string; agents: string[] }
) =>
  call<ChannelInfo>(
    token,
    id ? `/api/channels/${at(id)}` : "/api/channels",
    id ? "PUT" : "POST",
    values
  );

export const deleteChannel = (token: string, id: string) =>
  call<void>(token, `/api/channels/${at(id)}`, "DELETE");

export const connectTool = (
  token: string,
  channelId: string,
  kind: string,
  fields: Record<string, string>
) => call<ChannelPairing>(token, `/api/channels/${at(channelId)}/connections`, "POST", { kind, fields });

export const newPairing = (token: string, connectionId: string) =>
  call<ChannelPairing>(token, `/api/channels/connections/${at(connectionId)}/pairing`, "POST");

export const disconnectTool = (token: string, connectionId: string) =>
  call<void>(token, `/api/channels/connections/${at(connectionId)}`, "DELETE");

export const fetchSignInRequest = (token: string, id: string) =>
  call<SignInRequest>(token, `/api/oauth/requests/${at(id)}`);

export const allowSignIn = (token: string, id: string, channelId: string) =>
  call<SignInDecided>(token, `/api/oauth/requests/${at(id)}/allow`, "POST", { channel_id: channelId });

export const denySignIn = (token: string, id: string) =>
  call<SignInDecided>(token, `/api/oauth/requests/${at(id)}/deny`, "POST");
