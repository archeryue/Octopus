# syntax=docker/dockerfile:1.7
#
# Octopus as EndlexAPI runs it (docs/plans/deploy-pipeline.md §5).
#
#   docker build --build-arg GIT_SHA=$(git rev-parse HEAD) \
#                --build-arg RELEASE=$(date -u +%F)-$(git rev-parse --short=7 HEAD) \
#                -t octopus:dev .
#
# Stages:
#   toolchain — what the agents use. The image is the agent's whole world: a
#               tool missing here is missing for every session (§5.2). Each
#               version is pinned; adding or upgrading a tool is a release.
#   deps      — the server's locked Python dependencies (`uv.lock`).
#   web       — the built frontend.
#   gates     — the release gates: the hermetic backend tier, the frontend
#               unit tests, the TypeScript check. A failure fails the build,
#               so no image exists for a commit that does not pass them.
#   runtime   — toolchain + the server, the venv and the built frontend.
#
# No data is ever in the image: every byte of state is in the mounts (§5.3).

ARG PYTHON_IMAGE=python:3.12.3-slim-bookworm

# ---------------------------------------------------------------- toolchain
FROM ${PYTHON_IMAGE} AS toolchain

ARG NODE_VERSION=22.16.0
ARG BUN_VERSION=1.3.5
ARG UV_VERSION=0.11.12
ARG GH_VERSION=2.83.1
ARG GH_SHA256=1c5252d4ce3db07b51c01ff0b909583da6364ff3fdc06d0c2e75e62dc0380a34
ARG GCLOUD_VERSION=545.0.0
ARG GCLOUD_SHA256=16fb293a0db21de13ef089a321f8ea51338f087d03b012cc00d5a9093bc5ffad
ARG CLAUDE_CODE_VERSION=2.1.332
ARG CODEX_VERSION=0.164.0
# Antigravity's CLI is not on npm: Google publishes one tarball per release,
# named with its sha512 in the updater's manifest
# (antigravity-cli-auto-updater-…/manifests/linux_amd64.json).
ARG AGY_VERSION=1.5.27
ARG AGY_BUILD=1.5.27-6126849739325440
ARG AGY_SHA512=10e4b681c388e020d56f25e07c1838d5dee2a23a57b2cd36bc354c02a58d212b6cbc3b0b7e713c8acd697ac1e74317abbd60aeebb6351ae21c3a158c7ecef8be
ARG PLAYWRIGHT_VERSION=1.58.2

ENV DEBIAN_FRONTEND=noninteractive \
    LANG=C.UTF-8 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    # Outside $HOME, which is partly a mount (§5.3): the browsers belong to
    # the image, not to whoever's home directory it runs with.
    PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright \
    # Which Playwright drives that Chromium: an Agent's own script installs
    # this version (the `browser` skill), since another wants another browser.
    PLAYWRIGHT_VERSION=${PLAYWRIGHT_VERSION} \
    # The CLIs are upgraded by releasing a new image, never in place: an
    # update written into a container's layer is gone on the next start.
    DISABLE_AUTOUPDATER=1 \
    CLAUDE_CODE_DISABLE_AUTOUPDATE=1 \
    # agy reads exactly `true`; `1` or `TRUE` leave it rewriting its own
    # executable (antigravity-backend.md §1).
    AGY_CLI_DISABLE_AUTO_UPDATE=true \
    CLOUDSDK_COMPONENT_MANAGER_DISABLE_UPDATE_CHECK=true \
    PATH=/opt/node/bin:/opt/bun/bin:/opt/google-cloud-sdk/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      ca-certificates curl git gnupg less openssh-client procps ripgrep \
      unzip xz-utils jq make build-essential \
 && rm -rf /var/lib/apt/lists/*

# GitHub CLI and the Google Cloud CLI as versioned release archives, checked
# against pinned digests. Not their apt repositories: those carry only recent
# versions (GitHub's only the latest), so a pin there stops building as soon as
# the next release ships.
RUN set -eux; \
    test "$(dpkg --print-architecture)" = amd64; \
    curl -fsSL -o /tmp/gh.tar.gz \
      "https://github.com/cli/cli/releases/download/v${GH_VERSION}/gh_${GH_VERSION}_linux_amd64.tar.gz"; \
    echo "${GH_SHA256}  /tmp/gh.tar.gz" | sha256sum -c -; \
    tar -xzf /tmp/gh.tar.gz -C /tmp; \
    install -m 0755 "/tmp/gh_${GH_VERSION}_linux_amd64/bin/gh" /usr/local/bin/gh; \
    curl -fsSL -o /tmp/gcloud.tar.gz \
      "https://dl.google.com/dl/cloudsdk/channels/rapid/downloads/google-cloud-cli-${GCLOUD_VERSION}-linux-x86_64.tar.gz"; \
    echo "${GCLOUD_SHA256}  /tmp/gcloud.tar.gz" | sha256sum -c -; \
    tar -xzf /tmp/gcloud.tar.gz -C /opt; \
    rm -rf /tmp/gh.tar.gz "/tmp/gh_${GH_VERSION}_linux_amd64" /tmp/gcloud.tar.gz; \
    gh --version; /opt/google-cloud-sdk/bin/gcloud --version

# Node (npm, npx) from the official build, checked against its SHASUMS file.
RUN set -eux; \
    arch="$(dpkg --print-architecture)"; \
    case "$arch" in amd64) node_arch=x64 ;; arm64) node_arch=arm64 ;; *) exit 1 ;; esac; \
    base="https://nodejs.org/dist/v${NODE_VERSION}"; \
    tarball="node-v${NODE_VERSION}-linux-${node_arch}.tar.xz"; \
    curl -fsSLO "$base/$tarball"; \
    curl -fsSL "$base/SHASUMS256.txt" | grep " $tarball\$" | sha256sum -c -; \
    mkdir -p /opt/node; \
    tar -xJf "$tarball" -C /opt/node --strip-components=1; \
    rm "$tarball"; \
    node --version

# bun and uv as single binaries, from their published images.
COPY --from=oven/bun:1.3.5-slim /usr/local/bin/bun /opt/bun/bin/bun
COPY --from=ghcr.io/astral-sh/uv:0.11.12 /uv /uvx /usr/local/bin/
RUN ln -s /opt/bun/bin/bun /opt/bun/bin/bunx \
 && test "$(bun --version)" = "${BUN_VERSION}" \
 && uv --version | grep -q " ${UV_VERSION} "

# The two agent CLIs, and the Playwright browser the agents' e2e runs use.
RUN npm install -g --no-fund --no-audit \
      "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}" \
      "@openai/codex@${CODEX_VERSION}" \
 && npx -y "playwright@${PLAYWRIGHT_VERSION}" install --with-deps chromium \
 && chmod -R a+rX /opt/ms-playwright \
 && npm cache clean --force \
 && rm -rf /var/lib/apt/lists/* /root/.npm

# agy, checked against the manifest's sha512 and read-only, so a self-update
# that slipped past AGY_CLI_DISABLE_AUTO_UPDATE cannot rewrite it in place.
RUN set -eux; \
    test "$(dpkg --print-architecture)" = amd64; \
    curl -fsSL -o /tmp/agy.tar.gz \
      "https://storage.googleapis.com/antigravity-public/antigravity-cli/${AGY_BUILD}/linux-x64/cli_linux_x64.tar.gz"; \
    echo "${AGY_SHA512}  /tmp/agy.tar.gz" | sha512sum -c -; \
    mkdir -p /opt/agy; \
    tar -xzf /tmp/agy.tar.gz -C /opt/agy; \
    rm /tmp/agy.tar.gz; \
    chmod 0555 /opt/agy/antigravity; \
    ln -s /opt/agy/antigravity /usr/local/bin/agy; \
    agy --version | grep -qx "${AGY_VERSION}"

# The user the server runs as: UID 1000 with the host's home path, so files it
# writes into the mounts stay the host user's, and the absolute paths stored
# in the database are valid inside the container (§5.3).
RUN groupadd --gid 1000 start-up \
 && useradd --uid 1000 --gid 1000 --home-dir /home/start-up --create-home --shell /bin/bash start-up

# A login shell (`bash -l`, which an agent may well run) starts from
# /etc/profile's own PATH rather than the one above; this puts the toolchain
# back on it.
RUN printf '%s\n' \
      'export PATH="/opt/node/bin:/opt/bun/bin:/opt/google-cloud-sdk/bin:$PATH"' \
      'export PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright' \
      "export PLAYWRIGHT_VERSION=${PLAYWRIGHT_VERSION}" \
      > /etc/profile.d/octopus-toolchain.sh

# ---------------------------------------------------------------- deps
FROM toolchain AS deps
WORKDIR /opt/octopus
ENV UV_PROJECT_ENVIRONMENT=/opt/octopus/.venv \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never
COPY pyproject.toml uv.lock ./
# Dependencies first, the project itself after, so a code change does not
# reinstall every package.
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-install-project
COPY server ./server
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen

# ---------------------------------------------------------------- web
FROM toolchain AS web
WORKDIR /opt/octopus/web
COPY web/package.json web/bun.lock ./
RUN bun install --frozen-lockfile
COPY web ./
RUN bun run build

# ---------------------------------------------------------------- gates
FROM deps AS gates
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --extra test
COPY . .
COPY --from=web /opt/octopus/web/node_modules ./web/node_modules
COPY --from=web /opt/octopus/web/dist ./web/dist
# As the user the server runs as: a test that checks a permission would pass
# vacuously as root.
RUN chown -R start-up:start-up /opt/octopus
USER start-up
ENV HOME=/home/start-up
RUN .venv/bin/pytest tests/ -m "not real" -q -p no:cacheprovider \
 && cd web && bun run test && bun run typecheck \
 && touch /tmp/gates-passed

# ---------------------------------------------------------------- runtime
FROM toolchain AS runtime
WORKDIR /opt/octopus
ARG GIT_SHA=unknown
ARG RELEASE=unknown
# Only the runtime needs these; the gates stage must have passed for this to
# build at all (BuildKit skips a stage nothing copies from).
COPY --from=gates /tmp/gates-passed /opt/octopus/.gates-passed
COPY --from=deps /opt/octopus/.venv ./.venv
COPY --from=deps /opt/octopus/pyproject.toml ./
COPY server ./server
# The applications that ship with Octopus, served read-only from here
# (apps-in-the-conversation.md §7; server/bundled_apps.py).
COPY apps ./apps
# The skills every Agent is given (platform-skills.md): read from here, never
# from an account's runtime.
COPY skills ./skills
COPY --from=web /opt/octopus/web/dist ./web/dist
RUN printf '{"sha": "%s", "release": "%s"}\n' "$GIT_SHA" "$RELEASE" > release.json \
 && python3 -c "import json; json.load(open('release.json'))"

USER start-up
ENV HOME=/home/start-up \
    PATH=/opt/octopus/.venv/bin:/opt/node/bin:/opt/bun/bin:/opt/google-cloud-sdk/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
    PYTHONUNBUFFERED=1

# PID 1 is the init the container is started with (`init: true`), which reaps
# the CLIs, bg tasks and app backends this server spawns (§7.5).
CMD ["/opt/octopus/.venv/bin/octopus", "serve"]
