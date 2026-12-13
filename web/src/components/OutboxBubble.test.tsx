import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { OutboxBubble } from "./OutboxBubble";
import type { OutboxEntry } from "../stores/outboxStore";

const base: OutboxEntry = { clientId: "c-0123456789", sessionId: "s1", content: "what I typed", state: "sending", at: 1 };

function draw(entry: Partial<OutboxEntry>) {
  const onRetry = vi.fn();
  const onEdit = vi.fn();
  render(<OutboxBubble entry={{ ...base, ...entry }} sessionId="s1" onRetry={onRetry} onEdit={onEdit} />);
  return { onRetry, onEdit };
}

describe("OutboxBubble", () => {
  it("draws the message as it was typed, saying it is on its way", () => {
    draw({});
    expect(screen.getByText("what I typed")).toBeTruthy();
    expect(screen.getByRole("status").textContent).toContain("Sending…");
    expect(screen.queryByRole("button", { name: /Retry/ })).toBeNull();
  });

  it("acknowledged, says nothing more: it is sent", () => {
    draw({ acked: true });
    expect(screen.queryByRole("status")).toBeNull();
    expect(screen.getByTestId("outbox-item").dataset.state).toBe("received");
  });

  it("waiting for a connection says it will go by itself", () => {
    draw({ state: "waiting" });
    expect(screen.getByRole("status").textContent).toContain("as soon as you're back online");
  });

  it("failed: says why, and Retry and Edit act on this message", () => {
    const { onRetry, onEdit } = draw({ state: "failed", error: "Octopus didn't answer." });
    expect(screen.getByRole("alert").textContent).toContain("Not sent — Octopus didn't answer.");
    fireEvent.click(screen.getByRole("button", { name: /Retry/ }));
    fireEvent.click(screen.getByRole("button", { name: /Edit/ }));
    expect(onRetry).toHaveBeenCalledWith("c-0123456789");
    expect(onEdit).toHaveBeenCalledWith("c-0123456789");
  });

  it("failed after a reload says only that it was not sent", () => {
    draw({ state: "failed", error: "Not sent." });
    expect(screen.getByRole("alert").textContent).toContain("Not sent.");
    expect(screen.getByRole("alert").textContent).not.toContain("— Not sent");
  });
});
