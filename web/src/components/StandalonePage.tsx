import type { ReactNode } from "react";
import { ServerBanner } from "./ServerBanner";

/** A page with no sidebar around it: signing in, letting an app in.
 *
 * `body` never scrolls (the app's own panes do), so a page that can be taller
 * than the window has to scroll itself. The card is centred with auto margins
 * because `items-center` would put the top of a tall one out of reach. It fills
 * what `StandaloneFrame` leaves under the server's banner.
 */
export function StandalonePage({
  className,
  card: Card = "div",
  cardClassName,
  children,
}: {
  className: string;
  card?: "div" | "main";
  cardClassName: string;
  children: ReactNode;
}) {
  return (
    <div
      className={`${className} flex min-h-0 flex-1 overflow-y-auto overscroll-contain bg-gray-50 p-4 sm:p-6`}
    >
      <Card className={`m-auto w-full rounded-2xl border border-gray-300 bg-card ${cardClassName}`}>
        {children}
      </Card>
    </div>
  );
}

/** The window such a page has, with the server's banner across the top.
 *
 * Not `--app-h`, which follows the phone's keyboard: pressing a button takes the
 * focus off the field, the height springs back and the centred card moves from
 * under the finger, so the press is never a click. */
export function StandaloneFrame({ children }: { children: ReactNode }) {
  return (
    <div className="flex h-dvh flex-col">
      <ServerBanner />
      {children}
    </div>
  );
}
