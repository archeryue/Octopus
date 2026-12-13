import { describe, expect, it } from "vitest";

import type { ConnectorCatalogEntry, ConnectorInstallationInfo } from "../api";
import { connectorTool, connectorToolLabel } from "./connectorTool";

const lamp = { id: "61f866aa", kind: "mcp", label: "Lamp House", server: { url: "http://x" } } as unknown as ConnectorInstallationInfo;
const github = { id: "4a2f0c11", kind: "github", label: "archeryue", server: null } as unknown as ConnectorInstallationInfo;
const catalog = [{ kind: "github", display_name: "GitHub" }] as unknown as ConnectorCatalogEntry[];

describe("a Connector's tool, as a person reads it (interaction-review.md §2.7)", () => {
  it("reads the installation and the tool out of the model's name", () => {
    expect(connectorTool("mcp__lamp_house_61f866__pick")).toEqual({ key: "lamp_house", idPrefix: "61f866", tool: "pick" });
    expect(connectorTool("mcp__github_4a2f0c__search_issues")).toEqual({ key: "github", idPrefix: "4a2f0c", tool: "search_issues" });
  });

  it("is not an app's tool, Octopus's own, or any other tool", () => {
    expect(connectorTool("mcp__apps__notes_abc123__pick")).toBeNull();
    expect(connectorTool("mcp__bg__run")).toBeNull();
    expect(connectorTool("Bash")).toBeNull();
    expect(connectorTool(undefined)).toBeNull();
  });

  it("is named by a custom Connector's own name, and a built-in one by its service", () => {
    expect(connectorToolLabel(connectorTool("mcp__lamp_house_61f866__pick")!, [lamp, github], catalog)).toBe("Lamp House · pick");
    expect(connectorToolLabel(connectorTool("mcp__github_4a2f0c__search_issues")!, [lamp, github], catalog)).toBe(
      "GitHub · search issues"
    );
    // The catalog not read yet: the kind, capitalised.
    expect(connectorToolLabel(connectorTool("mcp__github_4a2f0c__search_issues")!, [github], [])).toBe("Github · search issues");
  });

  it("one disconnected since is named from its key", () => {
    expect(connectorToolLabel(connectorTool("mcp__lamp_house_61f866__pick")!, [], [])).toBe("lamp house · pick");
  });
});
