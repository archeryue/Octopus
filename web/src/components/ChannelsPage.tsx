import { useEffect, useState, type ReactNode } from "react";
import { IconPencil, IconPlugConnected, IconTrash } from "@tabler/icons-react";
import type { ChannelConnectionInfo, ChannelInfo, ChannelKindInfo, ChannelPairing } from "../api";
import {
  connectTool,
  deleteChannel,
  disconnectTool,
  newPairing,
  saveChannel,
} from "../api/channels";
import { formatWhen } from "../lib/formatWhen";
import { refreshChannels } from "../lib/refreshChannels";
import { useSessionStore } from "../stores/sessionStore";
import { ChannelAgentPicker, ChannelAgentRow } from "./ChannelAgents";
import { CopyField } from "./CopyField";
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

type Open =
  | { what: "channel"; channel: ChannelInfo | null }
  | { what: "connect"; channel: ChannelInfo; tool: ChannelKindInfo }
  | { what: "pair"; display: string; pairing: ChannelPairing; wasPaired: boolean }
  | { what: "remove"; title: string; words: string; button: string; act: () => Promise<void> };

const STATES: Record<ChannelConnectionInfo["state"], { words: string; pill: string }> = {
  active: { words: "connected", pill: "pill-success" },
  unpaired: { words: "not paired yet", pill: "pill-warn" },
  signed_out: { words: "signed out", pill: "pill-neutral" },
  error: { words: "not working", pill: "pill-danger" },
};

/** The Channels manage page (channels.md §10): what reaches the Agents from
 * outside Octopus. Everything about a tool — its name, what its setup asks for,
 * the steps in the tool itself — comes from the server, so nothing here knows
 * which tools exist. */
export function ChannelsPage({ onToggleSidebar }: { onToggleSidebar: () => void }) {
  const token = useSessionStore((s) => s.token);
  const channels = useSessionStore((s) => s.channels);
  const kinds = useSessionStore((s) => s.channelKinds);
  const [open, setOpen] = useState<Open | null>(null);
  const [error, setError] = useState<string | null>(null);

  // Agents are renamed, archived and told what they share elsewhere.
  useEffect(() => {
    void refreshChannels();
  }, []);

  const pair = async (connection: ChannelConnectionInfo, display: string) => {
    setError(null);
    try {
      const pairing = await newPairing(token, connection.id);
      setOpen({ what: "pair", display, pairing, wasPaired: connection.state !== "unpaired" });
    } catch (e) {
      setError((e as Error).message);
    }
  };

  const connections = channels.reduce((n, c) => n + c.connections.length, 0);
  const add = () => setOpen({ what: "channel", channel: null });

  return (
    <div className="channels-page flex min-h-0 flex-1 flex-col">
      <PageHeader
        crumbs={["Channels"]}
        meta={`${channels.length} · ${connections} connection${connections === 1 ? "" : "s"}`}
        onToggleSidebar={onToggleSidebar}
        actions={
          <Button className="btn-channel-add" size="sm" onClick={add}>
            + New Channel
          </Button>
        }
      />

      <div className="page-body">
        {error && (
          <p role="alert" className="mb-4 text-sm text-destructive">
            {error}
          </p>
        )}
        {kinds
          .filter((k) => k.address)
          .map((k) => (
            <HowToConnect
              key={k.kind}
              tool={k}
              connected={channels.some((c) => c.connections.some((x) => x.kind === k.kind))}
            />
          ))}
        {channels.length === 0 ? (
          <div className="channels-empty card px-6 py-12 text-center">
            <IconPlugConnected size={22} className="mx-auto mb-3 text-gray-600" />
            <p className="text-sm text-gray-900">Nothing outside Octopus reaches your Agents yet.</p>
            <p className="mx-auto mt-1.5 max-w-md text-[13px] text-gray-700">
              A Channel lets you talk to the Agents you choose from another app. Make one here, or
              when an app asks you to choose.
            </p>
            <Button className="btn-channel-add-first mt-5" size="sm" onClick={add}>
              New Channel
            </Button>
          </div>
        ) : (
          <div className="channels-list flex flex-col gap-4">
            {channels.map((channel) => (
              <ChannelCard
                key={channel.id}
                channel={channel}
                kinds={kinds}
                onEdit={() => setOpen({ what: "channel", channel })}
                onConnect={(tool) => setOpen({ what: "connect", channel, tool })}
                onPair={pair}
                onRemove={(what) => setOpen({ what: "remove", ...what })}
                token={token}
              />
            ))}
          </div>
        )}
      </div>

      <Dialog open={open !== null} onOpenChange={(v) => !v && setOpen(null)}>
        {open && (
          <DialogContent className="channel-dialog">
            {open.what === "channel" && (
              <ChannelForm channel={open.channel} onDone={() => setOpen(null)} />
            )}
            {open.what === "connect" && (
              <ConnectTool
                channel={open.channel}
                tool={open.tool}
                onPairing={(pairing) =>
                  setOpen({
                    what: "pair",
                    display: open.tool.display,
                    pairing,
                    wasPaired: false,
                  })
                }
              />
            )}
            {open.what === "pair" && <Pairing {...open} onDone={() => setOpen(null)} />}
            {open.what === "remove" && <Remove {...open} onDone={() => setOpen(null)} />}
          </DialogContent>
        )}
      </Dialog>
    </div>
  );
}

/** How an app that signs in from its own side is connected. Said once and in the
 * open: the address is the same for every Channel, because the Channel is chosen
 * at sign-in. The steps fold away once an app is connected, when what is
 * connected matters more than how; the address stays. */
function HowToConnect({ tool, connected }: { tool: ChannelKindInfo; connected: boolean }) {
  const [chosen, setChosen] = useState<boolean | null>(null);
  const open = chosen ?? !connected;
  const guides = tool.guides ?? [];
  const steps = tool.steps ?? [];
  return (
    <section
      className="channel-how card mb-4 grid gap-4 px-5 py-4"
      data-kind={tool.kind}
      aria-label={`Connect ${tool.display}`}
    >
      <div className="grid gap-2">
        <h2 className="text-[15px] font-semibold text-gray-950">Connect {tool.display}</h2>
        <p className="text-[13px] text-gray-800">Give the app this address:</p>
        <CopyField value={tool.address ?? ""} label="Address" />
        {connected && (
          <button
            type="button"
            className="btn-how justify-self-start text-[13px] font-medium text-primary underline-offset-2 hover:underline"
            aria-expanded={open}
            onClick={() => setChosen(!open)}
          >
            {open ? "Hide the steps" : "How to connect"}
          </button>
        )}
      </div>
      {open && guides.length > 0 && (
        <div className="channel-guides grid gap-x-8 gap-y-4 md:grid-cols-3">
          {guides.map((g) => (
            <div key={g.app}>
              <h3 className="text-[13px] font-medium text-gray-950">{g.app}</h3>
              <Steps steps={g.steps} />
            </div>
          ))}
        </div>
      )}
      {open && steps.length > 0 && (
        <div>
          {guides.length > 0 && <h3 className="text-[13px] font-medium text-gray-950">Then</h3>}
          <Steps steps={steps} />
        </div>
      )}
    </section>
  );
}

function Steps({ steps }: { steps: string[] }) {
  return (
    <ol className="connect-steps mt-1 list-decimal space-y-1 pl-5 text-[13px] leading-relaxed text-gray-900">
      {steps.map((step) => (
        <li key={step}>{step}</li>
      ))}
    </ol>
  );
}

type Removal = { title: string; words: string; button: string; act: () => Promise<void> };

function ChannelCard({
  channel,
  kinds,
  onEdit,
  onConnect,
  onPair,
  onRemove,
  token,
}: {
  channel: ChannelInfo;
  kinds: ChannelKindInfo[];
  onEdit: () => void;
  onConnect: (tool: ChannelKindInfo) => void;
  onPair: (connection: ChannelConnectionInfo, display: string) => void;
  onRemove: (removal: Removal) => void;
  token: string;
}) {
  return (
    <section className="channel-item card" aria-label={channel.name}>
      <div className="flex items-start gap-3 px-5 py-4">
        <div className="min-w-0 flex-1">
          <h2 className="channel-name text-[15px] font-semibold text-gray-950">{channel.name}</h2>
          <ul className="channel-agents mt-2 grid gap-3">
            {channel.agents.map((a) => (
              <ChannelAgentRow key={a.id} agent={a} />
            ))}
            {channel.agents.length === 0 && (
              <li className="text-[13px] text-warn-foreground">It reaches no Agent. Edit it to choose one.</li>
            )}
          </ul>
        </div>
        <IconButton label={`Edit ${channel.name}`} className="btn-channel-edit" onClick={onEdit}>
          <IconPencil size={15} />
        </IconButton>
        <IconButton
          label={`Delete ${channel.name}`}
          className="btn-channel-delete"
          danger
          onClick={() =>
            onRemove({
              title: `Delete ${channel.name}?`,
              words:
                channel.connections.length > 0
                  ? "Everything connected to it stops reaching your Agents at once. Conversations stay in Octopus."
                  : "Conversations begun through it stay in Octopus.",
              button: "Delete",
              act: () => deleteChannel(token, channel.id),
            })
          }
        >
          <IconTrash size={15} />
        </IconButton>
      </div>

      {channel.connections.length > 0 && (
        <ul className="channel-connections divide-y divide-gray-300 border-t border-gray-300">
          {channel.connections.map((c) => {
            const tool = kinds.find((k) => k.kind === c.kind);
            const display = tool?.display ?? c.label;
            const state = STATES[c.state];
            return (
              <li
                key={c.id}
                className="channel-connection flex flex-wrap items-center gap-x-3 gap-y-2 px-5 py-3"
                data-state={c.state}
              >
                <div className="min-w-0 flex-1 basis-40">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="connection-label truncate text-[13.5px] font-medium text-gray-950">
                      {c.label}
                    </span>
                    <span className={`pill ${state.pill} text-[10.5px]`}>{state.words}</span>
                  </div>
                  <p className="mt-0.5 text-[12.5px] text-gray-700">
                    {c.last_message_at
                      ? `Last message ${formatWhen(c.last_message_at)}`
                      : "No messages yet"}
                  </p>
                  {c.state === "signed_out" && (
                    <p className="mt-0.5 text-[12.5px] text-gray-700">
                      Sign in again from the app to use it.
                    </p>
                  )}
                  {c.error && (
                    <p className="connection-error mt-0.5 text-[12.5px] text-destructive">{c.error}</p>
                  )}
                  {c.strangers > 0 && (
                    <p className="connection-strangers mt-0.5 text-[12.5px] text-gray-700">
                      {c.strangers === 1
                        ? "1 message from somebody it does not know got no answer."
                        : `${c.strangers} messages from people it does not know got no answer.`}
                    </p>
                  )}
                </div>
                {tool?.sign_in === "pairing" && (
                  <Button
                    size="sm"
                    variant={c.state === "unpaired" ? "default" : "ghost"}
                    className="btn-connection-pair"
                    onClick={() => onPair(c, display)}
                  >
                    {c.state === "unpaired" ? "Pair" : "Pair again"}
                  </Button>
                )}
                <Button
                  size="sm"
                  variant="ghost"
                  className="btn-connection-disconnect text-gray-800 hover:text-destructive"
                  aria-label={`Disconnect ${c.label}`}
                  onClick={() =>
                    onRemove({
                      title: `Disconnect ${c.label}?`,
                      words:
                        "It stops reaching your Agents at once. Conversations stay in Octopus.",
                      button: "Disconnect",
                      act: () => disconnectTool(token, c.id),
                    })
                  }
                >
                  Disconnect
                </Button>
              </li>
            );
          })}
        </ul>
      )}

      {kinds.some((k) => k.sign_in === "pairing") && (
        <div className="channel-connect flex flex-wrap items-center gap-2 border-t border-gray-300 px-5 py-3">
          <span className="text-[13px] text-gray-700">Connect</span>
          {kinds.filter((k) => k.sign_in === "pairing").map((k) => (
            <Button
              key={k.kind}
              size="sm"
              variant="outline"
              className="btn-channel-connect h-auto min-h-9 whitespace-normal text-left"
              data-kind={k.kind}
              onClick={() => onConnect(k)}
            >
              {k.display}
            </Button>
          ))}
        </div>
      )}
    </section>
  );
}

function IconButton({
  label,
  className,
  danger = false,
  onClick,
  children,
}: {
  label: string;
  className: string;
  danger?: boolean;
  onClick: () => void;
  children: ReactNode;
}) {
  return (
    <button
      type="button"
      title={label}
      aria-label={label}
      className={`${className} inline-flex size-8 shrink-0 items-center justify-center rounded-lg text-gray-700 transition-colors ${
        danger ? "hover:bg-danger-bg hover:text-destructive" : "hover:bg-gray-100 hover:text-gray-950"
      }`}
      onClick={onClick}
    >
      {children}
    </button>
  );
}

function ChannelForm({ channel, onDone }: { channel: ChannelInfo | null; onDone: () => void }) {
  const token = useSessionStore((s) => s.token);
  const agents = useSessionStore((s) => s.agents);
  const [name, setName] = useState(channel?.name ?? "");
  const [chosen, setChosen] = useState(channel?.agents.map((a) => a.id) ?? []);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const ready = name.trim() !== "" && chosen.length > 0;

  const save = async () => {
    setBusy(true);
    setError(null);
    try {
      await saveChannel(token, channel?.id ?? null, { name: name.trim(), agents: chosen });
      await refreshChannels();
      onDone();
    } catch (e) {
      setError((e as Error).message);
      setBusy(false);
    }
  };

  return (
    <form
      className="channel-form grid gap-4"
      onSubmit={(e) => {
        e.preventDefault();
        if (ready && !busy) void save();
      }}
    >
      <DialogHeader>
        <DialogTitle>{channel ? `Edit ${channel.name}` : "New Channel"}</DialogTitle>
        <DialogDescription>
          What you connect to it can message these Agents and no others.
        </DialogDescription>
      </DialogHeader>
      <div className="space-y-1.5">
        <Label htmlFor="channel-name">Name</Label>
        <Input
          id="channel-name"
          value={name}
          maxLength={100}
          autoFocus
          placeholder="Personal"
          onChange={(e) => setName(e.target.value)}
        />
      </div>
      <div className="space-y-1.5">
        <Label>Agents it reaches</Label>
        <ChannelAgentPicker agents={agents} chosen={chosen} onChange={setChosen} />
        <p className="text-[12px] text-gray-700">
          Whether past work can be read is set on each Agent's own page.
        </p>
      </div>
      {error && (
        <p role="alert" className="text-sm text-destructive">
          {error}
        </p>
      )}
      <Button type="submit" className="btn-channel-save justify-self-end" disabled={!ready || busy}>
        {busy ? "Saving…" : channel ? "Save" : "Create"}
      </Button>
    </form>
  );
}

function ConnectTool({
  channel,
  tool,
  onPairing,
}: {
  channel: ChannelInfo;
  tool: ChannelKindInfo;
  onPairing: (pairing: ChannelPairing) => void;
}) {
  const token = useSessionStore((s) => s.token);
  const [values, setValues] = useState<Record<string, string>>({});
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const fields = tool.fields ?? [];
  const ready = fields.every((f) => (values[f.name] ?? "").trim() !== "");

  const connect = async () => {
    setBusy(true);
    setError(null);
    try {
      const trimmed = Object.fromEntries(Object.entries(values).map(([k, v]) => [k, v.trim()]));
      const pairing = await connectTool(token, channel.id, tool.kind, trimmed);
      await refreshChannels();
      onPairing(pairing);
    } catch (e) {
      setError((e as Error).message);
      setBusy(false);
    }
  };

  return (
    <form
      className="connect-tool grid gap-4"
      onSubmit={(e) => {
        e.preventDefault();
        if (ready && !busy) void connect();
      }}
    >
      <DialogHeader>
        <DialogTitle>Connect {tool.display}</DialogTitle>
        <DialogDescription>
          To {channel.name}. Anything secret is stored encrypted and never shown again.
        </DialogDescription>
      </DialogHeader>
      {(tool.steps ?? []).length > 0 && <Steps steps={tool.steps ?? []} />}
      {fields.map((f) => (
        <div key={f.name} className="space-y-1.5">
          <Label htmlFor={`channel-field-${f.name}`}>{f.label}</Label>
          <Input
            id={`channel-field-${f.name}`}
            type={f.secret ? "password" : "text"}
            autoComplete={f.secret ? "new-password" : "off"}
            value={values[f.name] ?? ""}
            onChange={(e) => setValues((v) => ({ ...v, [f.name]: e.target.value }))}
          />
          {f.help && <p className="text-[12px] text-gray-700">{f.help}</p>}
        </div>
      ))}
      {error && (
        <p role="alert" className="text-sm text-destructive">
          {error}
        </p>
      )}
      <Button type="submit" className="btn-connect-save justify-self-end" disabled={!ready || busy}>
        {busy ? "Connecting…" : "Connect"}
      </Button>
    </form>
  );
}

/** The one-time code that proves which person in the tool is this one. The
 * server says when it has been used, and the dialog turns into that news. */
function Pairing({
  display,
  pairing,
  wasPaired,
  onDone,
}: {
  display: string;
  pairing: ChannelPairing;
  wasPaired: boolean;
  onDone: () => void;
}) {
  const state = useSessionStore(
    (s) =>
      s.channels.flatMap((c) => c.connections).find((c) => c.id === pairing.connection_id)?.state
  );
  if (!wasPaired && state === "active") {
    return (
      <div className="pairing-done grid gap-4">
        <DialogHeader>
          <DialogTitle>Connected</DialogTitle>
          <DialogDescription>You can message your Agents from {display} now.</DialogDescription>
        </DialogHeader>
        <Button className="justify-self-end" onClick={onDone}>
          Done
        </Button>
      </div>
    );
  }
  return (
    <div className="pairing grid gap-4">
      <DialogHeader>
        <DialogTitle>Pair {display}</DialogTitle>
        <DialogDescription>
          Send this code from your own account in {display}. Whoever sends it is who your Agents
          answer, so do not share it. It works once, until {formatWhen(pairing.expires_at)}.
        </DialogDescription>
      </DialogHeader>
      <CopyField value={pairing.code} label="Pairing code" />
      {pairing.link && (
        <Button asChild>
          <a
            className="btn-pairing-link"
            href={pairing.link}
            target="_blank"
            rel="noopener noreferrer"
          >
            Open {display} with the code
          </a>
        </Button>
      )}
    </div>
  );
}

function Remove({ title, words, button, act, onDone }: Removal & { onDone: () => void }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const remove = async () => {
    setBusy(true);
    setError(null);
    try {
      await act();
      await refreshChannels();
      onDone();
    } catch (e) {
      setError((e as Error).message);
      setBusy(false);
    }
  };
  return (
    <div className="channel-remove grid gap-4">
      <DialogHeader>
        <DialogTitle>{title}</DialogTitle>
        <DialogDescription>{words}</DialogDescription>
      </DialogHeader>
      {error && (
        <p role="alert" className="text-sm text-destructive">
          {error}
        </p>
      )}
      <div className="flex justify-end gap-2">
        <Button variant="secondary" onClick={onDone}>
          Cancel
        </Button>
        <Button variant="destructive" className="btn-remove-confirm" disabled={busy} onClick={remove}>
          {button}
        </Button>
      </div>
    </div>
  );
}
