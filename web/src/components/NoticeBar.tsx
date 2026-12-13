/** The notice at the foot of the screen (stores/noticeStore). A polite live
 *  region, so a screen reader says it without moving focus. */

import { IconX } from "@tabler/icons-react";

import { useNoticeStore } from "../stores/noticeStore";

export function NoticeBar() {
  const notice = useNoticeStore((s) => s.notice);
  const dismiss = useNoticeStore((s) => s.dismiss);
  return (
    <div
      className="notice-region pointer-events-none fixed inset-x-0 bottom-28 z-[120] flex justify-center px-4"
      role="status"
      aria-live="polite"
    >
      {notice && (
        <div
          key={notice.id}
          className={`notice pointer-events-auto flex max-w-md items-center gap-3 rounded-xl px-4 py-2.5 text-[13.5px] shadow-lg ${
            notice.tone === "error" ? "bg-destructive text-white" : "bg-gray-950 text-white"
          }`}
          data-testid="notice"
        >
          <span className="min-w-0 flex-1">{notice.text}</span>
          {notice.action && (
            <button
              type="button"
              className="notice-action shrink-0 rounded-md px-2 py-1 font-semibold underline-offset-2 hover:underline"
              onClick={() => {
                const run = notice.action!.run;
                dismiss(notice.id);
                void run();
              }}
            >
              {notice.action.label}
            </button>
          )}
          <button
            type="button"
            className="shrink-0 rounded-md p-1 opacity-70 hover:opacity-100"
            aria-label="Dismiss"
            onClick={() => dismiss(notice.id)}
          >
            <IconX size={14} />
          </button>
        </div>
      )}
    </div>
  );
}
