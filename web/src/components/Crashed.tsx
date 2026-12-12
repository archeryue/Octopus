import { IconAlertTriangle } from "@tabler/icons-react";

import { Button } from "./ui/button";

/** One message that could not be drawn, in its place in the conversation. */
export function MessageCrashed() {
  return (
    <p className="message-crashed flex items-center gap-2 px-1 py-1 text-[13px] text-muted-foreground">
      <IconAlertTriangle size={15} className="shrink-0 text-warn-foreground" />
      This message could not be shown. Reloading the page may help.
    </p>
  );
}

/** What is left when Octopus itself could not be drawn: what happened and the
 * way back, instead of a white page. */
export function AppCrashed({ error }: { error: Error }) {
  return (
    <div role="alert" className="app-crashed flex min-h-dvh items-center justify-center bg-background p-6">
      <div className="max-w-md space-y-3 text-center">
        <IconAlertTriangle size={28} className="mx-auto text-warn-foreground" />
        <h1 className="text-[17px] font-semibold text-gray-950">Octopus ran into a problem</h1>
        <p className="text-[14px] text-gray-700">
          Your conversations and work are safe on the server. Reloading usually fixes this.
        </p>
        <p className="break-words font-mono text-[12px] text-muted-foreground">{error.message}</p>
        <Button className="btn-app-reload" onClick={() => window.location.reload()}>
          Reload
        </Button>
      </div>
    </div>
  );
}
