#!/usr/bin/env bash
# Stop the LLM Wiki server started by ./start.sh (foreground or --bg).
set -u

cd -- "$(dirname -- "$0")"

PID_FILE="wiki.pid"
PORT=19828
stopped=0

# 1) PID recorded by ./start.sh --bg
if [ -f "$PID_FILE" ]; then
  pid=$(cat "$PID_FILE" 2>/dev/null || true)
  if [ -n "$pid" ] && kill "$pid" 2>/dev/null; then
    echo "Stopped PID $pid (from $PID_FILE)."
    stopped=1
  fi
  rm -f "$PID_FILE"
fi

# 2) Match by command line (covers both "uv run ... llm_wiki_server"
#    and the prebuilt "llm-wiki-server" binary)
if pgrep -f "llm[-_]wiki[-_]server" >/dev/null 2>&1; then
  pkill -f "llm[-_]wiki[-_]server" 2>/dev/null || true
  echo "Stopped llm-wiki-server process(es)."
  stopped=1
fi

# 3) Fallback: whatever still listens on the API port
if command -v fuser >/dev/null 2>&1; then
  if fuser -k "$PORT/tcp" >/dev/null 2>&1; then
    echo "Killed process listening on port $PORT."
    stopped=1
  fi
elif command -v lsof >/dev/null 2>&1; then
  port_pids=$(lsof -ti ":$PORT" 2>/dev/null || true)
  if [ -n "$port_pids" ]; then
    kill $port_pids 2>/dev/null || true
    echo "Killed process(es) on port $PORT: $(echo $port_pids | tr '\n' ' ')"
    stopped=1
  fi
fi

if [ "$stopped" = "0" ]; then
  echo "LLM Wiki does not appear to be running."
  exit 0
fi

# Wait briefly, then force-kill any survivor.
for _ in 1 2 3 4 5; do
  pgrep -f "llm[-_]wiki[-_]server" >/dev/null 2>&1 || break
  sleep 1
done
if pgrep -f "llm[-_]wiki[-_]server" >/dev/null 2>&1; then
  echo "Some process(es) survived SIGTERM, sending SIGKILL..."
  pkill -9 -f "llm[-_]wiki[-_]server" 2>/dev/null || true
fi

echo "LLM Wiki stopped."
