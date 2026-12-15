/**
 * Notifications, a page of its own (agent-notify.md §5): this device's switch,
 * and every device and webhook that is told, each removable.
 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";

import { NotificationsPage } from "./NotificationsPage";
import { useSessionStore } from "../stores/sessionStore";

const targets = [
  {
    id: "d1",
    type: "browser_push",
    label: "Safari on iPhone",
    config: {},
    enabled: true,
    created_at: "2026-12-15T00:00:00Z",
  },
  {
    id: "w1",
    type: "webhook",
    label: "ntfy",
    config: { url: "https://ntfy.example/hook" },
    enabled: true,
    created_at: "2026-12-15T00:00:00Z",
  },
];

let deleted: string[] = [];

beforeEach(() => {
  deleted = [];
  useSessionStore.getState().setToken("tok");
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: unknown, init?: RequestInit) => {
      if (init?.method === "DELETE") {
        deleted.push(String(url).split("/").pop() ?? "");
        return new Response(null, { status: 204 });
      }
      return new Response(JSON.stringify(targets), { status: 200 });
    })
  );
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("NotificationsPage", () => {
  it("lists every device and webhook told, and a device you no longer have is removed here", async () => {
    render(<NotificationsPage onToggleSidebar={() => {}} />);
    expect(screen.getByRole("heading", { name: "This device" })).toBeTruthy();
    expect(screen.getByRole("heading", { name: "Devices and webhooks" })).toBeTruthy();
    const phone = (await screen.findByText("Safari on iPhone")).closest(".notifier-item") as HTMLElement;
    expect(phone.textContent).toContain("Told when an Agent asks or tells you");
    expect(screen.getByText("https://ntfy.example/hook")).toBeTruthy();
    fireEvent.click(phone.querySelector(".btn-delete") as HTMLElement);
    await waitFor(() => expect(deleted).toEqual(["d1"]));
    await waitFor(() => expect(screen.queryByText("Safari on iPhone")).toBeNull());
  });
});
