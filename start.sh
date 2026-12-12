#!/usr/bin/env bash
# LLM Wiki headless service.
#
# Serves the WebUI and the HTTP/SSE API on 127.0.0.1:19828, then opens the
# default browser. Foreground process: Ctrl+C stops it. Daemonizing is the job
# of systemd / launchd, not this script.
#
# Builds the WebUI first so a fresh checkout works on first launch. Set
# LLM_WIKI_SKIP_BUILD=1 to reuse an existing dist/ build. Set
# LLM_WIKI_USE_PREBUILT=1 to prefer an already-packaged server binary.
set -euo pipefail

cd -- "$(dirname -- "$0")"

build_webui() {
  if [ "${LLM_WIKI_SKIP_BUILD:-0}" = "1" ]; then
    if [ ! -f dist/index.html ]; then
      echo "LLM_WIKI_SKIP_BUILD=1 but dist/index.html is missing." >&2
      exit 1
    fi
    return
  fi

  if ! command -v npm >/dev/null 2>&1; then
    if [ -f dist/index.html ]; then
      echo "npm not found; using existing dist/ build." >&2
      return
    fi
    echo "npm not found and dist/ is missing. Install Node.js 20+." >&2
    exit 1
  fi

  if [ ! -d node_modules ]; then
    echo "Installing frontend dependencies..."
    if [ -f package-lock.json ]; then
      npm ci
    else
      npm install
    fi
  fi

  echo "Building WebUI..."
  npm run build
}

build_webui

if [ "${LLM_WIKI_USE_PREBUILT:-0}" = "1" ]; then
  for candidate in "bin/llm-wiki-server" "target/release/llm-wiki-server"; do
    if [ -x "$candidate" ]; then
      exec "$candidate" "$@"
    fi
  done
fi

if command -v uv >/dev/null 2>&1; then
  exec uv run --no-dev python -m llm_wiki_server "$@"
fi

for candidate in "bin/llm-wiki-server" "target/release/llm-wiki-server"; do
  if [ -x "$candidate" ]; then
    exec "$candidate" "$@"
  fi
done

echo "Neither uv nor a prebuilt llm-wiki-server was found." >&2
echo "Install uv (https://docs.astral.sh/uv/) and run:  uv sync" >&2
exit 1
