import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useSessionStore } from "../stores/sessionStore";
import { reportTimezone, resetReportedTimezone } from "./reportTimezone";

describe("reportTimezone (schedule-tool.md §10)", () => {
  const fetchMock = vi.fn();
  let zone = "America/Los_Angeles";

  beforeEach(() => {
    resetReportedTimezone();
    fetchMock.mockReset();
    fetchMock.mockResolvedValue(new Response(JSON.stringify({ timezone: zone }), { status: 200 }));
    vi.stubGlobal("fetch", fetchMock);
    vi.spyOn(Intl, "DateTimeFormat").mockImplementation(
      () => ({ resolvedOptions: () => ({ timeZone: zone }) }) as unknown as Intl.DateTimeFormat,
    );
    useSessionStore.getState().setToken("tok-1");
  });
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
    useSessionStore.getState().setToken("");
  });

  it("puts the browser's zone, with the bearer", async () => {
    await reportTimezone();
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toMatch(/\/api\/preferences$/);
    expect(init.method).toBe("PUT");
    expect(init.headers.Authorization).toBe("Bearer tok-1");
    expect(JSON.parse(init.body)).toEqual({ timezone: "America/Los_Angeles" });
  });

  it("writes again only when the zone or the token changes", async () => {
    await reportTimezone();
    await reportTimezone();
    expect(fetchMock).toHaveBeenCalledTimes(1);
    zone = "Asia/Shanghai";
    await reportTimezone();
    expect(fetchMock).toHaveBeenCalledTimes(2);
    useSessionStore.getState().setToken("tok-2");
    await reportTimezone();
    expect(fetchMock).toHaveBeenCalledTimes(3);
    zone = "America/Los_Angeles";
  });

  it("retries after a failure, and never throws", async () => {
    fetchMock.mockRejectedValueOnce(new Error("offline"));
    await expect(reportTimezone()).resolves.toBeUndefined();
    await reportTimezone();
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("does nothing signed out", async () => {
    useSessionStore.getState().setToken("");
    await reportTimezone();
    expect(fetchMock).not.toHaveBeenCalled();
  });
});
