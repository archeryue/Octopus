import { useEffect, useState } from "react";
import { IconBolt, IconPencil } from "@tabler/icons-react";
import type { ChannelInfo, ChannelKindInfo, ChannelPairing } from "../api";
import { connectTool, disconnect, newPairing, saveChannel } from "../api/channels";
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
  | { what: "edit"; channel: ChannelInfo }
  | { what: "connect"; tool: ChannelKindInfo }
  | { what: "pair"; display: string; pairing: ChannelPairing; wasPaired: boolean }
  | { what: "disconnect"; channel: ChannelInfo };

const STATES: Record<ChannelInfo["state"], { words: string; pill: string }> = {
  active: { words: "connected", pill: "pill-success" },
  unpaired: { words: "not paired yet", pill: "pill-warn" },
  signed_out: { words: "signed out", pill: "pill-neutral" },
  error: { words: "not working", pill: "pill-danger" },
};

/** The Channels manage page (channels.md §10): the apps that reach the Agents
 * from outside Octopus, one Channel each. Everything about a tool — its name, what its setup asks for,
 * the steps in the tool itself — comes from the server, so nothing here knows
 * which tools exist. */
export function ChannelsPage({ onToggleSidebar }: { onToggleSidebar: () => void }) {
  const token = useSessionStore((s) => s.token);
  const channels = useSessionStore((s) => s.channels);
  const kinds = useSessionStore((s) => s.channelKinds);
  const needsAccount = useSessionStore((s) => s.channelsNeedAccount);
  const openManage = useSessionStore((s) => s.openManage);
  const [open, setOpen] = useState<Open | null>(null);
  const [error, setError] = useState<string | null>(null);

  // Agents are renamed, archived and told what they share elsewhere.
  useEffect(() => {
    void refreshChannels();
  }, []);

  const pair = async (channel: ChannelInfo, display: string) => {
    setError(null);
    try {
      const pairing = await newPairing(token, channel.id);
      setOpen({ what: "pair", display, pairing, wasPaired: channel.state !== "unpaired" });
    } catch (e) {
      setError((e as Error).message);
    }
  };

  const paired = kinds.filter((k) => k.sign_in === "pairing");

  return (
    <div className="channels-page flex min-h-0 flex-1 flex-col">
      <PageHeader
        crumbs={["Channels"]}
        meta={String(channels.length)}
        onToggleSidebar={onToggleSidebar}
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
              connected={channels.some((c) => c.kind === k.kind)}
            />
          ))}
        {paired.length > 0 && (
          <div className="channel-connect mb-4 flex flex-wrap gap-2">
            {paired.map((k) => (
              <Button
                key={k.kind}
                size="sm"
                variant="outline"
                className="btn-channel-connect h-auto min-h-9 whitespace-normal text-left"
                data-kind={k.kind}
                onClick={() => setOpen({ what: "connect", tool: k })}
              >
                Connect {k.display}
              </Button>
            ))}
          </div>
        )}
        {channels.length === 0 ? (
          <div className="channels-empty card px-6 py-12 text-center">
            <IconBolt size={22} className="mx-auto mb-3 text-gray-600" />
            <p className="text-sm text-gray-900">Nothing outside Octopus reaches your Agents yet.</p>
            {needsAccount ? (
              <>
                {/* Nothing above to tap, and why (interaction-review.md §2.10). */}
                <p className="channels-needs-account mx-auto mt-1.5 max-w-md text-[13px] text-gray-700">
                  An app connects by signing in to your account, and this install has no
                  accounts yet. Create the first one, and apps can connect here.
                </p>
                <Button className="btn-channels-account mt-4" onClick={() => openManage("account")}>
                  Create an account
                </Button>
              </>
            ) : kinds.length === 0 ? (
              <p className="channels-none mx-auto mt-1.5 max-w-md text-[13px] text-gray-700">
                This server offers no way for an app to connect.
              </p>
            ) : (
              <p className="mx-auto mt-1.5 max-w-md text-[13px] text-gray-700">
                Connect an app above and it appears here, with the Agents you let it reach.
              </p>
            )}
          </div>
        ) : (
          <div className="channels-list flex flex-col gap-4">
            {channels.map((channel) => (
              <ChannelCard
                key={channel.id}
                channel={channel}
                tool={kinds.find((k) => k.kind === channel.kind)}
                onEdit={() => setOpen({ what: "edit", channel })}
                onPair={pair}
                onDisconnect={() => setOpen({ what: "disconnect", channel })}
              />
            ))}
          </div>
        )}
      </div>

      <Dialog open={open !== null} onOpenChange={(v) => !v && setOpen(null)}>
        {open && (
          <DialogContent className="channel-dialog">
            {open.what === "edit" && (
              <ChannelForm channel={open.channel} onDone={() => setOpen(null)} />
            )}
            {open.what === "connect" && (
              <ConnectTool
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
            {open.what === "disconnect" && (
              <Disconnect channel={open.channel} onDone={() => setOpen(null)} />
            )}
          </DialogContent>
        )}
      </Dialog>
    </div>
  );
}

/** How an app that signs in from its own side is connected. Said once and in the
 * open: the address is the same for every app. The steps fold away once one is
 * connected, when what is connected matters more than how; the address stays. */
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

function ChannelCard({
  channel,
  tool,
  onEdit,
  onPair,
  onDisconnect,
}: {
  channel: ChannelInfo;
  tool: ChannelKindInfo | undefined;
  onEdit: () => void;
  onPair: (channel: ChannelInfo, display: string) => void;
  onDisconnect: () => void;
}) {
  const state = STATES[channel.state];
  const display = tool?.display ?? channel.app;
  return (
    <section
      className="channel-item card px-5 py-4"
      aria-label={channel.name}
      data-state={channel.state}
    >
      <div className="flex flex-wrap items-start gap-x-3 gap-y-2">
        <div className="min-w-0 flex-1 basis-28">
          <div className="flex flex-wrap items-center gap-2">
            <h2 className="channel-name min-w-0 break-words text-[15px] font-semibold text-gray-950">
              {channel.name}
            </h2>
            <span className={`channel-state pill ${state.pill} text-[10.5px]`}>{state.words}</span>
          </div>
          <p className="mt-0.5 text-[12.5px] text-gray-700">
            {channel.app !== channel.name && (
              <span className="channel-app">{channel.app} · </span>
            )}
            {channel.last_message_at
              ? `Last message ${formatWhen(channel.last_message_at)}`
              : "No messages yet"}
          </p>
          {channel.state === "signed_out" && (
            <p className="mt-0.5 text-[12.5px] text-gray-700">
              Sign in again from the app to use it.
            </p>
          )}
          {channel.error && (
            <p className="channel-error mt-0.5 text-[12.5px] text-destructive">{channel.error}</p>
          )}
          {channel.strangers > 0 && (
            <p className="channel-strangers mt-0.5 text-[12.5px] text-gray-700">
              {channel.strangers === 1
                ? "1 message from somebody it does not know got no answer."
                : `${channel.strangers} messages from people it does not know got no answer.`}
            </p>
          )}
        </div>
        <div className="channel-actions -mr-2 ml-auto flex shrink-0 items-center">
          {tool?.sign_in === "pairing" && (
            <Button
              size="sm"
              variant={channel.state === "unpaired" ? "default" : "ghost"}
              className="btn-channel-pair"
              onClick={() => onPair(channel, display)}
            >
              {channel.state === "unpaired" ? "Pair" : "Pair again"}
            </Button>
          )}
          <button
            type="button"
            title={`Edit ${channel.name}`}
            aria-label={`Edit ${channel.name}`}
            className="btn-channel-edit inline-flex size-9 shrink-0 items-center justify-center rounded-lg text-gray-700 transition-colors hover:bg-gray-100 hover:text-gray-950"
            onClick={onEdit}
          >
            <IconPencil size={15} />
          </button>
          <Button
            size="sm"
            variant="ghost"
            className="btn-channel-disconnect text-gray-800 hover:text-destructive"
            aria-label={`Disconnect ${channel.name}`}
            onClick={onDisconnect}
          >
            Disconnect
          </Button>
        </div>
      </div>
      <ul className="channel-agents mt-3 grid gap-3 border-t border-gray-300 pt-3">
        {channel.agents.map((a) => (
          <ChannelAgentRow key={a.id} agent={a} />
        ))}
        {channel.agents.length === 0 && (
          <li className="text-[13px] text-warn-foreground">
            It reaches no Agent. Edit it to choose one.
          </li>
        )}
      </ul>
    </section>
  );
}

function ChannelForm({ channel, onDone }: { channel: ChannelInfo; onDone: () => void }) {
  const token = useSessionStore((s) => s.token);
  const agents = useSessionStore((s) => s.agents);
  const [name, setName] = useState(channel.name);
  const [chosen, setChosen] = useState(channel.agents.map((a) => a.id));
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const ready = name.trim() !== "" && chosen.length > 0;

  const save = async () => {
    setBusy(true);
    setError(null);
    try {
      await saveChannel(token, channel.id, { name: name.trim(), agents: chosen });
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
        <DialogTitle>Edit {channel.name}</DialogTitle>
        <DialogDescription>
          {channel.app} can message these Agents and no others.
        </DialogDescription>
      </DialogHeader>
      <div className="space-y-1.5">
        <Label htmlFor="channel-name">Name</Label>
        <Input
          id="channel-name"
          value={name}
          maxLength={100}
          autoFocus
          placeholder={channel.app}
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
        {busy ? "Saving…" : "Save"}
      </Button>
    </form>
  );
}

function ConnectTool({
  tool,
  onPairing,
}: {
  tool: ChannelKindInfo;
  onPairing: (pairing: ChannelPairing) => void;
}) {
  const token = useSessionStore((s) => s.token);
  const agents = useSessionStore((s) => s.agents);
  const [values, setValues] = useState<Record<string, string>>({});
  const [chosen, setChosen] = useState<string[]>([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const fields = tool.fields ?? [];
  const ready =
    chosen.length > 0 && fields.every((f) => (values[f.name] ?? "").trim() !== "");

  const connect = async () => {
    setBusy(true);
    setError(null);
    try {
      const trimmed = Object.fromEntries(Object.entries(values).map(([k, v]) => [k, v.trim()]));
      const pairing = await connectTool(token, tool.kind, chosen, trimmed);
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
          Anything secret is stored encrypted and never shown again.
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
      <div className="space-y-1.5">
        <Label>Agents it reaches</Label>
        <ChannelAgentPicker agents={agents} chosen={chosen} onChange={setChosen} />
      </div>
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
    (s) => s.channels.find((c) => c.id === pairing.channel_id)?.state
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

function Disconnect({ channel, onDone }: { channel: ChannelInfo; onDone: () => void }) {
  const token = useSessionStore((s) => s.token);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const act = async () => {
    setBusy(true);
    setError(null);
    try {
      await disconnect(token, channel.id);
      await refreshChannels();
      onDone();
    } catch (e) {
      setError((e as Error).message);
      setBusy(false);
    }
  };
  return (
    <div className="channel-disconnect grid gap-4">
      <DialogHeader>
        <DialogTitle>Disconnect {channel.name}?</DialogTitle>
        <DialogDescription>
          It stops reaching your Agents at once. Conversations stay in Octopus.
        </DialogDescription>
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
        <Button
          variant="destructive"
          className="btn-disconnect-confirm"
          disabled={busy}
          onClick={act}
        >
          Disconnect
        </Button>
      </div>
    </div>
  );
}
