import { afterEach, describe, expect, it } from "vitest";
import { clearPageLink, pageLink, viewOf, viewOfUrl } from "./pageLink";

afterEach(() => window.history.replaceState(null, "", "/"));

describe("pageLink", () => {
  it("reads what the address asks for, and nothing from an empty one", () => {
    window.history.replaceState(null, "", "/?session=s1&allow=");
    expect(pageLink("session")).toBe("s1");
    expect(pageLink("allow")).toBeNull();
  });

  it("forgets only itself once acted on", () => {
    window.history.replaceState(null, "", "/?session=s1&x=2#here");
    clearPageLink("session");
    expect(window.location.search + window.location.hash).toBe("?x=2#here");
  });
});

describe("a page a notification opens (durable-sign-ins.md §4)", () => {
  it("names the Engines and Connectors pages by the person's words, and nothing else", () => {
    expect(viewOf("engines")).toBe("harness");
    expect(viewOf("connectors")).toBe("connectors");
    expect(viewOf("account")).toBeNull();
    expect(viewOf(null)).toBeNull();
    expect(viewOfUrl("/?view=engines")).toBe("harness");
    expect(viewOfUrl("/?view=nope")).toBeNull();
  });
});
