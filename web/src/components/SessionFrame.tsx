/**
 * Everything drawn in a conversation beside the words — an app's card, an app
 * link, an artifact, a Connector's or an Application's page — sits in one
 * frame (plugins.md §5; rule 2: nothing outside it sets a height).
 *
 * - **Its height is known before anything loads.** The holder passes it: a
 *   card's from its first version's shape, a page's the last it reported. One
 *   that grows while it is above the reader waits until it is seen, so the
 *   transcript under the reader never moves (chat-scroll.md §5).
 * - **Mounted when near**: the frame tells its holder (`onNear`), so a long
 *   conversation does not hold forty live pages.
 * - **Who it is from** is drawn by Octopus, outside the content, so no page can
 *   pass for another (`from`).
 */

import { useEffect, useLayoutEffect, useRef, type ReactNode } from "react";
import { IconArrowsDiagonal, IconPlugConnected } from "@tabler/icons-react";

export interface FromLine {
  /** Its provider: a Connector's or an Application's name. */
  name: string;
  /** What of it this is: the tool the page came with. */
  what: string;
  /** Show it beside the chat. */
  onLarger?: () => void;
}

export function SessionFrame({
  className,
  height,
  from,
  testId,
  data,
  onNear,
  children,
}: {
  className?: string;
  /** Reserved height in px; none for content whose height is its own. */
  height?: number;
  from?: FromLine;
  testId?: string;
  data?: Record<`data-${string}` | `aria-${string}`, string | number | boolean | undefined>;
  /** Told whether the frame is near the screen (within a screen's height). */
  onNear?: (near: boolean) => void;
  children: ReactNode;
}) {
  const box = useRef<HTMLDivElement>(null);
  const told = useRef(onNear);
  useLayoutEffect(() => {
    told.current = onNear;
  });
  const watchNear = onNear !== undefined;

  useEffect(() => {
    if (!watchNear || !box.current || typeof IntersectionObserver === "undefined") return;
    const io = new IntersectionObserver(([e]) => told.current?.(e.isIntersecting), { rootMargin: "100% 0px" });
    io.observe(box.current);
    return () => io.disconnect();
  }, [watchNear]);
  // Under a from line, the height reserved is the content's; without one, the
  // whole frame's.
  const sized = useRef<HTMLDivElement>(null);
  const waiting = useRef<IntersectionObserver | null>(null);
  const placed = useRef(false);

  // A new height while the frame is above the reader waits until it is seen;
  // otherwise it is set before the browser paints, so what the frame holds
  // never shows at the height before. Set on the element itself: the frame is
  // the one thing that sizes it, and a re-render for it would be one too many.
  useLayoutEffect(() => {
    const el = from ? sized.current : box.current;
    if (!el) return;
    const apply = () => {
      el.style.height = height === undefined ? "" : `${height}px`;
    };
    waiting.current?.disconnect();
    waiting.current = null;
    // Its first height is its reservation, wherever it is.
    const first = !placed.current;
    placed.current = true;
    const above = (box.current?.getBoundingClientRect().bottom ?? 1) < 0;
    if (first || !above || !box.current || typeof IntersectionObserver === "undefined") {
      apply();
      return;
    }
    const io = new IntersectionObserver(([e]) => {
      if (!e.isIntersecting) return;
      io.disconnect();
      if (waiting.current === io) waiting.current = null;
      apply();
    });
    io.observe(box.current);
    waiting.current = io;
  }, [height, from]);

  useEffect(() => () => waiting.current?.disconnect(), []);

  const body = children;
  // With a from line, the height is the content's, under the line; without
  // one, it is the whole frame's, its border included.
  return (
    <div
      ref={box}
      className={className}
      data-testid={testId}
      {...data}
    >
      {from && (
        <div className="flex h-8 items-center gap-1.5 border-b border-gray-300 bg-gray-50 px-2.5 text-[12px] text-gray-700">
          <IconPlugConnected size={13} className="shrink-0 text-primary" />
          <span className="min-w-0 truncate">
            <span className="font-medium text-gray-900">{from.name}</span> · {from.what}
          </span>
          {from.onLarger && (
            <button
              type="button"
              className="btn-page-expand ml-auto inline-flex size-6 items-center justify-center rounded-md hover:bg-gray-200"
              title="Show in the side panel"
              aria-label="Show in the side panel"
              onClick={from.onLarger}
            >
              <IconArrowsDiagonal size={13} />
            </button>
          )}
        </div>
      )}
      {from ? (
        // Always this one element, its height alone changing: a wrapper that
        // came and went would remount what it holds, and reload a live page.
        <div ref={sized} className="relative">
          {body}
        </div>
      ) : (
        body
      )}
    </div>
  );
}
