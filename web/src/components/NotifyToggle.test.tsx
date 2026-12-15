/**
 * The switch for this browser's notifications, and the one-line offer under
 * an Agent's question (browser-notifications.md).
 */

import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";

vi.mock("../lib/browserNotifications", () => ({
  currentState: vi.fn(),
  turnOn: vi.fn(async () => "on"),
  turnOff: vi.fn(async () => undefined),
}));

import * as notifications from "../lib/browserNotifications";
import { NotifyToggle } from "./NotifyToggle";

const state = (s: notifications.NotifyState) => vi.mocked(notifications.currentState).mockResolvedValue(s);

afterEach(() => {
  cleanup();
  localStorage.clear();
  vi.clearAllMocks();
});

describe("the offer under a question", () => {
  it("shows while notifications are off, and turns them on", async () => {
    state("off");
    render(<NotifyToggle offer />);
    fireEvent.click(await screen.findByRole("button", { name: "Turn on" }));
    expect(notifications.turnOn).toHaveBeenCalledOnce();
    await vi.waitFor(() => expect(screen.queryByTestId("notify-offer")).toBeNull());
  });

  it("goes for good once put away", async () => {
    state("off");
    render(<NotifyToggle offer />);
    fireEvent.click(await screen.findByRole("button", { name: "Not now" }));
    expect(screen.queryByTestId("notify-offer")).toBeNull();
    cleanup();
    render(<NotifyToggle offer />);
    await Promise.resolve();
    expect(screen.queryByTestId("notify-offer")).toBeNull();
  });

  it("is not offered where it cannot be turned on with a click", async () => {
    for (const s of ["on", "blocked", "unsupported", "needs-home-screen"] as const) {
      state(s);
      const { container } = render(<NotifyToggle offer />);
      await Promise.resolve();
      await Promise.resolve();
      expect(container.textContent).toBe("");
      cleanup();
    }
  });
});

describe("the switch on the Account page", () => {
  it("turns it off where it is on", async () => {
    state("on");
    render(<NotifyToggle />);
    fireEvent.click(await screen.findByRole("button", { name: "Turn off" }));
    expect(notifications.turnOff).toHaveBeenCalledOnce();
    expect(await screen.findByRole("button", { name: "Turn on" })).toBeTruthy();
  });

  it("says how to get there on an iPhone, and offers no button it cannot keep", async () => {
    state("needs-home-screen");
    render(<NotifyToggle />);
    expect(await screen.findByText(/Add to Home Screen/)).toBeTruthy();
    expect(screen.queryByRole("button")).toBeNull();
  });
});
