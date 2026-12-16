#!/bin/bash
# Print the directory of a Playwright package that drives this machine's
# Chromium, installing it once into a shared cache. Never downloads a browser:
# the image's own is used, so the package's version must be the image's.
set -euo pipefail
browsers="${PLAYWRIGHT_BROWSERS_PATH:-/opt/ms-playwright}"
version="${PLAYWRIGHT_VERSION:-1.58.2}"
cache="${XDG_CACHE_HOME:-$HOME/.cache}/octopus-playwright/$version"
pkg="$cache/node_modules/playwright"
if [ ! -f "$pkg/package.json" ]; then
  mkdir -p "$cache"
  # Two Agents asking at once must not install over each other.
  (
    flock 9
    if [ ! -f "$pkg/package.json" ]; then
      PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD=1 npm install --silent --no-fund --no-audit \
        --prefix "$cache" "playwright@$version" >&2
    fi
  ) 9>"$cache/.lock"
fi
rev=$(node -e '
  const b = require(process.argv[1]).browsers.find((x) => x.name === "chromium");
  console.log(b.revision);' "$cache/node_modules/playwright-core/browsers.json")
if [ ! -d "$browsers/chromium-$rev" ]; then
  echo "Playwright $version wants chromium-$rev, but $browsers holds: $(ls "$browsers" | tr '\n' ' ')" >&2
  echo "The image's Playwright version differs from $version; set PLAYWRIGHT_VERSION to it." >&2
  exit 1
fi
echo "$pkg"
