/**
 * What a person reads for two kinds of tool call (interaction-review.md §2.7):
 * an agent's question to them, and a Connector's tool — never Octopus's
 * wiring (the shell call and its JSON, `mcp__…` names, content blocks).
 */

import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";

import { MessageBubble } from "./MessageBubble";
import { useSessionStore, type Message } from "../stores/sessionStore";

afterEach(cleanup);

const ask: Message = {
  role: "assistant",
  type: "tool_use",
  tool_name: "Bash",
  tool_use_id: "t-ask",
  tool_input: { command: 'octox ask "Which deploy?" --option "Staging: first" --option "Prod: now"' },
  octo: { noun: "ask", verb: null, args: { questions: [{ question: "Which deploy?", options: [] }] } },
};
const pick: Message = {
  role: "assistant",
  type: "tool_use",
  tool_name: "mcp__lamp_house_61f866__pick",
  tool_use_id: "t-pick",
  tool_input: { colour: "amber" },
};

function withResults(...results: Message[]) {
  useSessionStore.setState({
    messages: { s1: results },
    connectorInstallations: [
      { id: "61f866aa", kind: "mcp", label: "Lamp House", server: { url: "http://x" } } as never,
    ],
    connectorCatalog: [],
  });
}

beforeEach(() => withResults());

describe("an agent's question", () => {
  it("is one line saying what it asked, not its shell call", () => {
    withResults({ role: "user", type: "tool_result", tool_use_id: "t-ask", content: '{"question_id": "q1"}' });
    render(<MessageBubble message={ask} sessionId="s1" agentName="Octo" />);
    expect(screen.getByTestId("ask-card").textContent).toBe("Octo asked you: Which deploy?");
    expect(document.body.textContent).not.toContain("octox ask");
  });

  it("refused, says why", () => {
    withResults({
      role: "user",
      type: "tool_result",
      tool_use_id: "t-ask",
      content: '{"error": {"status": 403, "message": "This agent may not ask its person."}}',
    });
    render(<MessageBubble message={ask} sessionId="s1" agentName="Octo" />);
    expect(screen.getByTestId("ask-card").textContent).toContain("Octo couldn't ask you");
    expect(screen.getByTestId("ask-card").textContent).toContain("This agent may not ask its person.");
  });
});

describe("a Connector's tool", () => {
  it("is named by its Connector, with its answer unwrapped on the row and in full when opened", () => {
    withResults({
      role: "user",
      type: "tool_result",
      tool_use_id: "t-pick",
      content: '[{"type":"text","text":"Picked amber.\\nThe lamp is on."}]',
    });
    render(<MessageBubble message={pick} sessionId="s1" />);
    const row = screen.getByTestId("connector-call");
    expect(row.querySelector(".connector-call-name")?.textContent).toBe("Lamp House · pick");
    expect(row.querySelector(".connector-call-preview")?.textContent).toBe("Picked amber.");
    expect(row.textContent).not.toContain("mcp__");
    expect(row.textContent).not.toContain('"type"');
    fireEvent.click(row.querySelector("button")!);
    expect(row.querySelector(".connector-call-answer")?.textContent).toBe("Picked amber.\nThe lamp is on.");
    expect(row.textContent).toContain('"colour": "amber"');
  });

  it("before its answer, says it is waiting", () => {
    render(<MessageBubble message={pick} sessionId="s1" />);
    expect(screen.getByTestId("connector-call").querySelector(".connector-call-preview")?.textContent).toBe("…");
  });
});
