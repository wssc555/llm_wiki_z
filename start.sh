#!/usr/bin/env bash
# LLM Wiki headless service.
#
# ./start.sh        Foreground: serves the WebUI and HTTP/SSE API on
#                   0.0.0.0:19828 by default, then opens the default browser.
#                   Set LLM_WIKI_BIND_HOST=127.0.0.1 for loopback-only.
#                   Ctrl+C stops it.
# ./start.sh --bg   Background via nohup: output goes to wiki.log,
#                   PID is written to wiki.pid. Stop with ./stop.sh.
#
# WebUI build policy: skipped automatically when dist/index.html is newer
# than every source (build once, reuse afterwards). Set
# LLM_WIKI_FORCE_BUILD=1 to rebuild anyway, LLM_WIKI_SKIP_BUILD=1 to never
# build, LLM_WIKI_USE_PREBUILT=1 to prefer an already-packaged server binary.
set -euo pipefail

cd -- "$(dirname -- "$0")"

# Remote-access default: listen on all interfaces. Explicit env still wins,
# so `LLM_WIKI_BIND_HOST=127.0.0.1 ./start.sh` restores loopback-only mode.
export LLM_WIKI_BIND_HOST="${LLM_WIKI_BIND_HOST:-0.0.0.0}"

LOG_FILE="wiki.log"
PID_FILE="wiki.pid"

# --- Background mode: re-exec self under nohup ---------------------------
if [ "${1:-}" = "--bg" ] && [ "${LLM_WIKI_BG_CHILD:-0}" != "1" ]; then
  shift
  LLM_WIKI_BG_CHILD=1 nohup "$0" "$@" > "$LOG_FILE" 2>&1 &
  pid=$!
  echo "$pid" > "$PID_FILE"
  echo "LLM Wiki starting in background (PID $pid)."
  echo "  Log:  tail -f $LOG_FILE"
  echo "  Stop: ./stop.sh"
  exit 0
fi

needs_build() {
  [ -f dist/index.html ] || return 0
  [ "${LLM_WIKI_FORCE_BUILD:-0}" = "1" ] && return 0
  # Rebuild only when some source is newer than the last build output.
  [ -z "$(find src index.html package.json vite.config.ts tsconfig.app.json \
        -newer dist/index.html -print -quit 2>/dev/null)" ]
}

build_webui() {
  if [ "${LLM_WIKI_SKIP_BUILD:-0}" = "1" ]; then
    if [ ! -f dist/index.html ]; then
      echo "LLM_WIKI_SKIP_BUILD=1 but dist/index.html is missing." >&2
      exit 1
    fi
    echo "LLM_WIKI_SKIP_BUILD=1, skipping WebUI build."
    return
  fi

  if ! needs_build; then
    echo "dist/ is up to date, skipping WebUI build."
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
  npm run build:no-typecheck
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
