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
# WebUI build policy: rebuilt on every start (no typecheck). Set
# LLM_WIKI_SKIP_BUILD=1 to reuse an existing dist/ build,
# LLM_WIKI_USE_PREBUILT=1 to prefer an already-packaged server binary.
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

build_webui() {
  if [ "${LLM_WIKI_SKIP_BUILD:-0}" = "1" ]; then
    if [ ! -f dist/index.html ]; then
      echo "LLM_WIKI_SKIP_BUILD=1 but dist/index.html is missing." >&2
      exit 1
    fi
    echo "LLM_WIKI_SKIP_BUILD=1, skipping WebUI build."
    if [ ! -f dist-worker/index.mjs ]; then
      echo "Warning: background ingest worker is missing. Run npm run build:worker." >&2
    fi
    return
  fi

  if ! command -v npm >/dev/null 2>&1; then
    if [ -f dist/index.html ]; then
      echo "npm not found; using existing dist/ build." >&2
      if [ ! -f dist-worker/index.mjs ]; then
        echo "Warning: background ingest worker is missing; ingest will remain queued." >&2
      fi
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
