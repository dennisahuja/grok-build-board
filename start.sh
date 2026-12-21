#!/usr/bin/env bash
# Start (or reuse) the Grok Build live board on http://127.0.0.1:8787
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
PORT="${GROK_BOARD_PORT:-8787}"
HOST="${GROK_BOARD_HOST:-127.0.0.1}"
CURRENT="${GROK_BOARD_CURRENT:-}"
LOG="${GROK_BOARD_LOG:-$HOME/.cache/grok-build-board.log}"
PIDFILE="${GROK_BOARD_PID:-$HOME/.cache/grok-build-board.pid}"
URL="http://${HOST}:${PORT}/"

mkdir -p "$(dirname "$LOG")"

already_up() {
  curl -fsS -o /dev/null --max-time 1 "$URL" 2>/dev/null
}

start_server() {
  # Prefer python3 on PATH
  nohup python3 "$DIR/server.py" --host "$HOST" --port "$PORT" --current "$CURRENT" \
    >>"$LOG" 2>&1 &
  echo $! >"$PIDFILE"
}

case "${1:-start}" in
  stop)
    if [[ -f "$PIDFILE" ]] && kill -0 "$(cat "$PIDFILE")" 2>/dev/null; then
      kill "$(cat "$PIDFILE")" 2>/dev/null || true
      rm -f "$PIDFILE"
      echo "Stopped Grok Build board."
    else
      # fall back: anything on the port
      if lsof -ti:"$PORT" >/dev/null 2>&1; then
        lsof -ti:"$PORT" | xargs kill 2>/dev/null || true
        echo "Stopped process on port $PORT."
      else
        echo "Board was not running."
      fi
    fi
    ;;
  status)
    if already_up; then
      echo "Up → $URL"
      [[ -f "$PIDFILE" ]] && echo "pid $(cat "$PIDFILE")"
    else
      echo "Down"
      exit 1
    fi
    ;;
  start|*)
    if already_up; then
      echo "Already running → $URL"
    else
      start_server
      # wait briefly for listen
      for _ in 1 2 3 4 5 6 7 8 9 10; do
        already_up && break
        sleep 0.2
      done
      if already_up; then
        echo "Started → $URL (log: $LOG)"
      else
        echo "Failed to start. See $LOG" >&2
        exit 1
      fi
    fi
    # Open browser unless GROK_BOARD_NO_OPEN=1
    if [[ "${GROK_BOARD_NO_OPEN:-}" != "1" ]]; then
      open "$URL" 2>/dev/null || true
    fi
    ;;
esac
