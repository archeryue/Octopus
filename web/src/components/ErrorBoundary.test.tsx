/**
 * A render error stays where it happened: the part says so, the rest of the
 * page is untouched, and it can be tried again.
 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";

import { AppCrashed } from "./Crashed";
import { ErrorBoundary } from "./ErrorBoundary";

let broken = true;
function Fragile({ text }: { text: string }) {
  if (broken) throw new Error("permissions is undefined");
  return <p>{text}</p>;
}

const fallback = (error: Error, retry: () => void) => (
  <button onClick={retry}>failed: {error.message}</button>
);

beforeEach(() => {
  broken = true;
  vi.spyOn(console, "error").mockImplementation(() => {});
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe("ErrorBoundary", () => {
  it("keeps a throw to its own part, and the rest is drawn", () => {
    render(
      <div>
        <p>beside it</p>
        <ErrorBoundary label="part" fallback={fallback}>
          <Fragile text="drawn" />
        </ErrorBoundary>
      </div>
    );
    expect(screen.getByText("failed: permissions is undefined")).toBeTruthy();
    expect(screen.getByText("beside it")).toBeTruthy();
    expect(console.error).toHaveBeenCalledWith("[part] could not be drawn", expect.any(Error), expect.anything());
  });

  it("draws again when asked to", () => {
    render(
      <ErrorBoundary label="part" fallback={fallback}>
        <Fragile text="drawn" />
      </ErrorBoundary>
    );
    broken = false;
    fireEvent.click(screen.getByText(/failed/));
    expect(screen.getByText("drawn")).toBeTruthy();
  });

  it("starts over when what it shows changes", () => {
    const { rerender } = render(
      <ErrorBoundary label="part" resetKey="a" fallback={fallback}>
        <Fragile text="a" />
      </ErrorBoundary>
    );
    broken = false;
    rerender(
      <ErrorBoundary label="part" resetKey="b" fallback={fallback}>
        <Fragile text="b" />
      </ErrorBoundary>
    );
    expect(screen.getByText("b")).toBeTruthy();
  });

  it("at the top, says what happened and offers the way back", () => {
    const reload = vi.fn();
    vi.stubGlobal("location", { ...window.location, reload });
    render(
      <ErrorBoundary label="Octopus" fallback={(error) => <AppCrashed error={error} />}>
        <Fragile text="never" />
      </ErrorBoundary>
    );
    expect(screen.getByRole("alert")).toHaveTextContent("Octopus ran into a problem");
    expect(screen.getByRole("alert")).toHaveTextContent("permissions is undefined");
    fireEvent.click(screen.getByText("Reload"));
    expect(reload).toHaveBeenCalledOnce();
    vi.unstubAllGlobals();
  });
});
