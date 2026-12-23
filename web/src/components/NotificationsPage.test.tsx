/**
 * Notifications, a page of its own (agent-notify.md §5): this device's switch,
 * every device and webhook that is told, each removable, and which of the
 * person's apps may notify them (§8), each off until they turn it on.
 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";

import { NotificationsPage } from "./NotificationsPage";
import { useSessionStore, type Application } from "../stores/sessionStore";

const app = (o: Partial<Application>) =>
  ({
    id: "a1",
    name: "Shape",
    description: "",
    icon: "⚖️",
    app_dir: "/tmp/a1",
    status: "ready",
    archived: false,
    created_at: "2026-12-01T00:00:00Z",
    updated_at: "2026-12-01T00:00:00Z",
    pinned: true,
    allow_notifications: false,
    bundled: null,
    ...o,
  }) as Application;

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
let granted: { url: string; body: unknown }[] = [];
let refuse: string | null = null;

beforeEach(() => {
  deleted = [];
  granted = [];
  refuse = null;
  useSessionStore.getState().setToken("tok");
  useSessionStore.setState({ applications: [] });
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: unknown, init?: RequestInit) => {
      if (init?.method === "DELETE") {
        deleted.push(String(url).split("/").pop() ?? "");
        return new Response(null, { status: 204 });
      }
      if (init?.method === "PUT" && String(url).endsWith("/notifications")) {
        if (refuse) return new Response(JSON.stringify({ detail: refuse }), { status: 403 });
        const body = JSON.parse(String(init.body));
        granted.push({ url: String(url), body });
        const id = String(url).split("/").slice(-2)[0];
        const row = useSessionStore.getState().applications.find((a) => a.id === id)!;
        return new Response(JSON.stringify({ ...row, allow_notifications: body.allowed }), { status: 200 });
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

  it("lists the person's apps, each off until they turn it on, and turns one on and off", async () => {
    useSessionStore.setState({
      applications: [
        app({ id: "a2", name: "Sapphire", allow_notifications: true }),
        app({ id: "a1", name: "Shape" }),
        // Octopus's own apps never notify, and an archived app is out of use.
        app({ id: "b1", name: "Artifacts", bundled: "artifacts" }),
        app({ id: "x1", name: "Old", archived: true }),
      ],
    });
    render(<NotificationsPage onToggleSidebar={() => {}} />);
    expect(screen.getByRole("heading", { name: "App notifications" })).toBeTruthy();
    const rows = [...document.querySelectorAll(".app-notification-item")].map((r) => r.getAttribute("data-app"));
    // By the names the person gave them.
    expect(rows).toEqual(["a2", "a1"]);
    const shape = screen.getByRole("switch", { name: "Let Shape notify you" });
    expect(shape.getAttribute("aria-checked")).toBe("false");
    expect(screen.getByRole("switch", { name: "Stop Sapphire notifying you" }).getAttribute("aria-checked")).toBe("true");

    fireEvent.click(shape);
    await waitFor(() =>
      expect(granted).toEqual([{ url: `${window.location.origin}/api/applications/a1/notifications`, body: { allowed: true } }])
    );
    await waitFor(() =>
      expect(screen.getByRole("switch", { name: "Stop Shape notifying you" }).getAttribute("aria-checked")).toBe("true")
    );
    expect(useSessionStore.getState().applications.find((a) => a.id === "a1")!.allow_notifications).toBe(true);

    fireEvent.click(screen.getByRole("switch", { name: "Stop Shape notifying you" }));
    await waitFor(() => expect(granted[1].body).toEqual({ allowed: false }));
    await screen.findByRole("switch", { name: "Let Shape notify you" });
  });

  it("says why when the switch could not be moved, and leaves it as it was", async () => {
    useSessionStore.setState({ applications: [app({})] });
    refuse = "letting an app notify them on their devices is the person's own to decide";
    render(<NotificationsPage onToggleSidebar={() => {}} />);
    fireEvent.click(screen.getByRole("switch", { name: "Let Shape notify you" }));
    await screen.findByText(refuse);
    expect(screen.getByRole("switch", { name: "Let Shape notify you" }).getAttribute("aria-checked")).toBe("false");
  });

  it("says so when the person has no apps", () => {
    render(<NotificationsPage onToggleSidebar={() => {}} />);
    expect(screen.getByText(/No apps of yours yet/)).toBeTruthy();
  });
});
