import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { MessageBubble } from "./MessageBubble";
import { QuestionPrompt, expiryLabel } from "./QuestionPrompt";

afterEach(cleanup);

const question = {
  question_id: "q1",
  questions: [{ question: "Switch?", header: "Deploy", options: [{ label: "Yes", description: "" }], multiSelect: false }],
};

describe("a question (interaction-review.md §1.3)", () => {
  it("says who asks, and when it is answered for nobody", () => {
    const at = new Date(Date.now() + 30 * 60_000).toISOString();
    render(<QuestionPrompt question={{ ...question, expires_at: at }} agentName="Octo" onSubmit={() => {}} />);
    expect(screen.getByText("Octo is asking")).toBeTruthy();
    expect(document.querySelector(".question-expiry")?.textContent).toBe(
      `Unanswered, Octo goes on by itself ${expiryLabel(at)}.`
    );
  });

  it("says nothing of expiry when it never expires", () => {
    render(<QuestionPrompt question={{ ...question, expires_at: null }} agentName="Octo" onSubmit={() => {}} />);
    expect(document.querySelector(".question-expiry")).toBeNull();
  });

  it("names the day when it is not today", () => {
    const now = new Date(2026, 11, 13, 23, 50);
    const tomorrow = new Date(2026, 11, 14, 0, 20).toISOString();
    expect(expiryLabel(tomorrow, now)).toContain(new Date(tomorrow).toLocaleDateString());
    expect(expiryLabel(new Date(2026, 11, 13, 23, 55).toISOString(), now)).toMatch(/^at /);
  });

  it("an answer nobody gave is one line, not the person's, with what was said folded away", () => {
    render(
      <MessageBubble
        message={{ role: "user", type: "question_answer", content: "No human is available…", auto: true }}
        sessionId="s1"
        agentName="Octo"
      />
    );
    expect(screen.getByText(/No one answered in time, so Octo chose\./)).toBeTruthy();
    expect(screen.queryByText("You")).toBeNull();
    const details = document.querySelector("details.text-center") as HTMLDetailsElement;
    expect(details.open).toBe(false);
    expect(details.textContent).toContain("No human is available…");
  });

  it("an answer the person gave is still theirs", () => {
    render(<MessageBubble message={{ role: "user", type: "question_answer", content: "Yes" }} sessionId="s1" />);
    expect(screen.getByText("You")).toBeTruthy();
    expect(document.querySelector(".msg-auto-answer")).toBeNull();
  });
});

describe("a typed answer (interaction-review.md §3)", () => {
  it("is sent with Enter", () => {
    const onSubmit = vi.fn();
    render(<QuestionPrompt question={question} agentName="Octo" onSubmit={onSubmit} />);
    const box = screen.getByLabelText("Your own answer");
    fireEvent.change(box, { target: { value: "blue" } });
    fireEvent.keyDown(box, { key: "Enter" });
    expect(onSubmit).toHaveBeenCalledWith("q1", [expect.objectContaining({ text: "blue" })]);
  });

  it("is not sent by the Enter that commits an IME's words", () => {
    const onSubmit = vi.fn();
    render(<QuestionPrompt question={question} agentName="Octo" onSubmit={onSubmit} />);
    const box = screen.getByLabelText("Your own answer");
    fireEvent.change(box, { target: { value: "蓝" } });
    fireEvent.keyDown(box, { key: "Enter", keyCode: 229 });
    expect(onSubmit).not.toHaveBeenCalled();
  });
});
