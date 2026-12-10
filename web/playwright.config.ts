import { mkdirSync } from "node:fs";
import os from "node:os";
import path from "node:path";

import { defineConfig, devices } from "@playwright/test";

// Isolate the e2e backend's per-agent state (canonical memory/ + claude-home/)
// under a temp dir so runs never litter the developer's real
// ~/.octopus/agents (and never leave copied Claude credentials there). Removed
// in global-teardown. Exported so the teardown deletes the exact same path.
export const E2E_AGENTS_DIR = path.join(os.tmpdir(), "octopus-e2e-agents");

// Same isolation for agent-built applications (docs/plans/applications.md §9):
// the e2e backend writes app directories under here instead of the
// developer's real ~/.octopus/applications. Removed in global-teardown.
export const E2E_APPLICATIONS_DIR = path.join(
  os.tmpdir(),
  "octopus-e2e-applications",
);

// And for the metrics database. The session DB is `:memory:` per run, but the
// metrics one defaulted to `octopus-metrics.db` in the repo root — so the suite
// wrote into the developer's own metrics file and, worse, inherited the last
// run's rows: "an empty section says so rather than rendering blank" can only be
// asserted against a database that is actually empty. Removed in
// global-teardown.
export const E2E_METRICS_DB = path.join(os.tmpdir(), "octopus-e2e-metrics.db");

// And for everything accounts brought with them (multi-tenancy.md §6): the
// master key the server *creates* on first use, the per-account directory
// tree, and a research job's scratch + report. All three default into
// `~/.octopus`, which on a developer's box is the state directory of the
// install they actually run. Removed in global-teardown.
export const E2E_STATE_DIR = path.join(os.tmpdir(), "octopus-e2e-state");

// The four ports a run listens on. Fixed by default, so a run is the same run
// everywhere; each can be moved by its environment variable, because on a
// shared box any of them may already be someone else's (2026-12-09: another
// account's preview held the API port, and the suite refused to start rather
// than test against it). Every spec takes its URLs from here, never a literal.
const port = (name: string, fallback: number): number => {
  const raw = process.env[name];
  if (raw === undefined || raw === "") return fallback;
  const n = Number(raw);
  if (!Number.isInteger(n) || n < 1 || n > 65535) {
    throw new Error(`${name}=${raw} is not a port`);
  }
  return n;
};
export const E2E_API_PORT = port("OCTOPUS_E2E_API_PORT", 8765);
export const E2E_WEB_PORT = port("OCTOPUS_E2E_WEB_PORT", 5174);
/** The shared backend, as a spec's API calls reach it. */
export const E2E_SERVER = `http://localhost:${E2E_API_PORT}`;
/** The dev server the browser loads the app from. */
export const E2E_WEB = `http://localhost:${E2E_WEB_PORT}`;

// Accounts get a backend of their own (accounts.spec.ts). Claiming an install
// is a one-way door — it retires the token every other spec signs in with —
// so it cannot be done to the shared server. A second uvicorn on its own port,
// with its own everything, plus the dev server that proxies to it. Started
// fresh each run rather than reused: a leftover server from a previous run
// would already be claimed, and the spec would pass by testing nothing.
//
// Both buckets need them: the UI story is in accounts.spec.ts and the real
// turn — the one that proves an agent's tools still work once an account owns
// the session — is in accounts-llm.spec.ts. They were briefly started only for
// non-`@llm` runs, because two idle servers were destabilising the real-CLI
// half; the cause turned out to be two *workers* driving two `claude`
// processes at once, and `test:e2e:llm` runs serially now (package.json).
export const E2E_ACCOUNTS_PORT = port("OCTOPUS_E2E_ACCOUNTS_PORT", 8766);

// Every APIRequestContext in a run shares one keep-alive socket pool
// (playwright-core's happyEyeballs agent: `keepAlive: true`, no idle timeout),
// while uvicorn closes a connection idle for 5 s by default. A request written
// to a pooled socket in the instant the server closes it fails ECONNRESET — a
// browser retries that, Node does not — which is how a spec's afterAll cleanup
// failed a fast-bucket run (2026-12-08). The client never closes an idle
// socket, so the server must not either while a run lasts: an hour is longer
// than any bucket.
const UVICORN = "cd .. && .venv/bin/uvicorn server.main:app --host 0.0.0.0 --timeout-keep-alive 3600";
export const E2E_ACCOUNTS_WEB_PORT = port("OCTOPUS_E2E_ACCOUNTS_WEB_PORT", 5175);
export const E2E_ACCOUNTS_STATE_DIR = path.join(
  os.tmpdir(),
  "octopus-e2e-accounts",
);

// Made here, at config load, because uvicorn opens its metrics database before
// anything else runs and sqlite will not create the directory around it — the
// server exits "unable to open database file" and the run dies waiting for a
// port. The shared backend avoids this only by keeping its metrics DB loose in
// the temp directory.
mkdirSync(E2E_ACCOUNTS_STATE_DIR, { recursive: true });

export default defineConfig({
  testDir: "./e2e",
  globalTeardown: "./e2e/global-teardown.ts",
  timeout: 30_000,
  retries: 0,
  // Every spec drives ONE shared backend (a single uvicorn with an in-memory
  // DB) plus ONE Vite dev server, and each @llm turn spawns a real `claude`
  // process with its four MCP-server children. Playwright's default (half the
  // logical cores — 8 here) piles that many browsers, unbundled dev-server
  // page loads and concurrent model turns onto the box, and specs start
  // failing at `page.goto("/")` because the login page never finishes
  // loading. Capped so the suite is deterministic — and it costs nothing:
  // 8 workers took 4.2-4.4 min with 3 failures, 2 workers 2.6 min with none,
  // because the timeouts and worker restarts an overloaded run produces cost
  // far more than the parallelism saves.
  //
  // The same argument goes one step further for the `@llm` half, which
  // `test:e2e:llm` runs with `--workers=1`: two concurrent real-CLI turns on
  // this box time out about one run in three — a different test each time,
  // each passing alone — and serially the bucket is *faster* anyway (4.2 min
  // against 5.5). The pure-UI half keeps two workers, where they do help
  // (45 s).
  workers: 2,
  use: {
    baseURL: E2E_WEB,
    headless: true,
  },
  projects: [
    {
      name: "chromium",
      use: { browserName: "chromium" },
    },
    // The chat-scroll cases tagged @webkit, under mobile Safari's engine: the
    // iPhone and iPad are where a transcript is read most, and WebKit's
    // scrolling (momentum, no `overflow-anchor`) is not Chromium's
    // (chat-scroll.md §9). Opt-in with OCTOPUS_E2E_WEBKIT=1, because WebKit
    // needs system libraries a box may not have: `npx playwright install
    // webkit` then `sudo npx playwright install-deps webkit`. Without root,
    // OCTOPUS_E2E_WEBKIT_EXECUTABLE names a launcher that puts libraries
    // unpacked elsewhere on the path — WebKit's own launcher overwrites
    // LD_LIBRARY_PATH, so setting it outside does nothing.
    ...(process.env.OCTOPUS_E2E_WEBKIT === "1"
      ? [
          {
            name: "mobile-safari",
            use: {
              ...devices["iPhone 13"],
              ...(process.env.OCTOPUS_E2E_WEBKIT_EXECUTABLE
                ? { launchOptions: { executablePath: process.env.OCTOPUS_E2E_WEBKIT_EXECUTABLE } }
                : {}),
            },
            testMatch: /chat-scroll\.spec\.ts/,
            grep: /@webkit/,
          },
        ]
      : []),
  ],
  webServer: [
    {
      command: `${UVICORN} --port ${E2E_API_PORT}`,
      port: E2E_API_PORT,
      reuseExistingServer: true,
      timeout: 10_000,
      env: {
        ...process.env,
        // The backend spawns the `claude` CLI directly via PATH lookup.
        // ~/.local/bin is the typical install location and may not be on
        // a non-interactive shell's PATH. Prepend it so the e2e server
        // can find the binary without the user having to configure shell.
        PATH: `${process.env.HOME ?? ""}/.local/bin:${process.env.PATH ?? ""}`,
        OCTOPUS_AUTH_TOKEN: "changeme",
        // Tell pydantic-settings the actual uvicorn port (matches the
        // `port` above and `--port` in the command). The bg
        // MCP server reads settings.port to build OCTOPUS_API_BASE; the
        // default 8000 would have its callback POSTs hit a dead socket
        // and leave the BgTaskChip stuck in "Waiting for bg task…".
        OCTOPUS_PORT: `${E2E_API_PORT}`,
        OCTOPUS_DB_PATH: ":memory:",
        // Not the repo's octopus-metrics.db: see E2E_METRICS_DB above.
        OCTOPUS_METRICS_DB_PATH: E2E_METRICS_DB,
        // Per-agent memory dirs (docs/plans/memory.md) live under here; keep
        // them out of the developer's real ~/.octopus/agents. Cleaned in
        // e2e/global-teardown.ts.
        OCTOPUS_AGENTS_DIR: E2E_AGENTS_DIR,
        // Applications built by the e2e suite land here, not in the
        // developer's real ~/.octopus/applications.
        OCTOPUS_APPLICATIONS_DIR: E2E_APPLICATIONS_DIR,
        // Short auto-answer window so the AskUserQuestion-timeout e2e
        // fires in seconds instead of minutes. Existing interactive
        // real-CLI tests click within a second of the form appearing,
        // well under this budget.
        OCTOPUS_ASK_USER_QUESTION_TIMEOUT_SECONDS: "12",
        // Not the developer's own `~/.octopus`: see E2E_STATE_DIR above.
        OCTOPUS_MASTER_KEY_FILE: path.join(E2E_STATE_DIR, "master.key"),
        OCTOPUS_USERS_ROOT: path.join(E2E_STATE_DIR, "users"),
        // The rest of the state the suite writes. Left at their defaults
        // these land in `~/.octopus` — on a box that also runs a deployed
        // install with default paths, that install's own directories (the
        // attachment and Codex-login dirs the suite's uploads and sign-in
        // tests create). The accounts backend below gets the same three.
        OCTOPUS_ATTACHMENTS_DIR: path.join(E2E_STATE_DIR, "attachments"),
        OCTOPUS_LARGE_PROMPTS_DIR: path.join(E2E_STATE_DIR, "large-prompts"),
        OCTOPUS_CODEX_HOME_DIR: path.join(E2E_STATE_DIR, "codex"),
        // Antigravity sign-ins, one home each; antigravity.spec seeds one here.
        OCTOPUS_ANTIGRAVITY_HOME_DIR: path.join(E2E_STATE_DIR, "antigravity"),
        // A full-copy /fork copies the whole working dir here (fork-copy.spec).
        OCTOPUS_FORK_DIR: path.join(E2E_STATE_DIR, "fork"),
      },
    },
    {
      command: `bun dev --port ${E2E_WEB_PORT}`,
      port: E2E_WEB_PORT,
      reuseExistingServer: true,
      timeout: 10_000,
      env: {
        ...process.env,
        OCTOPUS_API_PORT: `${E2E_API_PORT}`,
      },
    },
    {
      command: `${UVICORN} --port ${E2E_ACCOUNTS_PORT}`,
      port: E2E_ACCOUNTS_PORT,
      reuseExistingServer: false,
      timeout: 10_000,
      env: {
        ...process.env,
        PATH: `${process.env.HOME ?? ""}/.local/bin:${process.env.PATH ?? ""}`,
        OCTOPUS_AUTH_TOKEN: "changeme",
        OCTOPUS_PORT: `${E2E_ACCOUNTS_PORT}`,
        // Where an outside app finds it (channels.spec half of accounts.spec):
        // the dev server, which has the sign-in page and proxies the rest.
        OCTOPUS_PUBLIC_BASE_URL: `http://localhost:${E2E_ACCOUNTS_WEB_PORT}`,
        OCTOPUS_DB_PATH: ":memory:",
        OCTOPUS_METRICS_DB_PATH: path.join(
          E2E_ACCOUNTS_STATE_DIR,
          "metrics.db",
        ),
        OCTOPUS_AGENTS_DIR: path.join(E2E_ACCOUNTS_STATE_DIR, "agents"),
        OCTOPUS_APPLICATIONS_DIR: path.join(
          E2E_ACCOUNTS_STATE_DIR,
          "applications",
        ),
        OCTOPUS_ATTACHMENTS_DIR: path.join(
          E2E_ACCOUNTS_STATE_DIR,
          "attachments",
        ),
        OCTOPUS_DEFAULT_WORKING_DIR: path.join(
          E2E_ACCOUNTS_STATE_DIR,
          "workspace",
        ),
        OCTOPUS_MASTER_KEY_FILE: path.join(
          E2E_ACCOUNTS_STATE_DIR,
          "master.key",
        ),
        OCTOPUS_USERS_ROOT: path.join(E2E_ACCOUNTS_STATE_DIR, "users"),
        OCTOPUS_LARGE_PROMPTS_DIR: path.join(
          E2E_ACCOUNTS_STATE_DIR,
          "large-prompts",
        ),
        OCTOPUS_CODEX_HOME_DIR: path.join(E2E_ACCOUNTS_STATE_DIR, "codex"),
        OCTOPUS_ANTIGRAVITY_HOME_DIR: path.join(E2E_ACCOUNTS_STATE_DIR, "antigravity"),
        OCTOPUS_FORK_DIR: path.join(E2E_ACCOUNTS_STATE_DIR, "fork"),
      },
    },
    {
      command: `bun dev --port ${E2E_ACCOUNTS_WEB_PORT}`,
      port: E2E_ACCOUNTS_WEB_PORT,
      reuseExistingServer: true,
      timeout: 10_000,
      env: {
        ...process.env,
        OCTOPUS_API_PORT: `${E2E_ACCOUNTS_PORT}`,
        // Its own dependency-optimizer cache; see `cacheDir` in
        // vite.config.ts. Kept in node_modules rather than the run's temp
        // state, so it survives between runs instead of cold-starting each
        // time.
        VITE_CACHE_DIR: "node_modules/.vite-e2e-accounts",
      },
    },
  ],
});
