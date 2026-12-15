/** A run of routine steps as one line, opened on a click (`lib/foldSteps`). */

import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";

import { StepsRow } from "./StepsRow";
import type { StepsItem } from "../lib/foldSteps";

afterEach(cleanup);

const item: StepsItem = {
  kind: "steps",
  messages: [
    { role: "assistant", type: "tool_use", tool_name: "Bash", tool_use_id: "a", tool_input: { command: "ls" } },
    { role: "user", type: "tool_result", tool_use_id: "a", content: "boom", is_error: true },
    { role: "assistant", type: "tool_use", tool_name: "Bash", tool_use_id: "b", tool_input: { command: "pytest -q" } },
  ],
};

describe("StepsRow", () => {
  it("folded, says what was done and what failed, and draws none of the steps", () => {
    const renderStep = vi.fn(() => <div className="step" />);
    render(<StepsRow item={item} open={false} working={false} onToggle={() => {}} renderStep={renderStep} />);
    expect(screen.getByRole("button").textContent).toContain("Ran 2 commands");
    expect(screen.getByText("1 failed")).toBeTruthy();
    expect(screen.getByRole("button").getAttribute("aria-expanded")).toBe("false");
    expect(renderStep).not.toHaveBeenCalled();
  });

  it("while the turn works, says what it is doing now", () => {
    render(<StepsRow item={item} open={false} working onToggle={() => {}} renderStep={() => null} />);
    expect(screen.getByLabelText("working")).toBeTruthy();
    expect(screen.getByText("pytest -q")).toBeTruthy();
  });

  it("opened, draws every step as the transcript does", () => {
    const onToggle = vi.fn();
    const { container } = render(
      <StepsRow item={item} open working={false} onToggle={onToggle} renderStep={(m) => <div className="step">{m.type}</div>} />
    );
    expect(Array.from(container.querySelectorAll(".step")).map((s) => s.textContent)).toEqual([
      "tool_use",
      "tool_result",
      "tool_use",
    ]);
    fireEvent.click(screen.getByRole("button"));
    expect(onToggle).toHaveBeenCalledOnce();
  });
});
