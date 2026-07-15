#!/usr/bin/env bash
#
# tracker.sh — manage the support tracker.
#
#   ./tracker.sh start [port]   start the web dashboard in the background
#                               (default port 8242)
#   ./tracker.sh stop           stop the background dashboard
#   ./tracker.sh entry          launch the TUI app (foreground)
#
set -uo pipefail

# always operate from the folder this script lives in
cd "$(dirname "${BASH_SOURCE[0]}")" || exit 1

PIDFILE=".tracker-server.pid"
LOGFILE=".tracker-server.log"

# prefer the virtualenv's python if there is one, else system python3
if [ -x "venv/bin/python3" ]; then
  PY="venv/bin/python3"
else
  PY="python3"
fi

# read a setting from the single config file (tracker/config.py or config.py)
cfg() {  # cfg KEY DEFAULT
  "$PY" - "$1" "$2" <<'PYCFG' 2>/dev/null
import importlib.util, os, sys
key, dflt = sys.argv[1], sys.argv[2]
val = None
for rel in ("tracker/config.py", "config.py"):
    if os.path.exists(rel):
        try:
            s = importlib.util.spec_from_file_location("c", rel)
            m = importlib.util.module_from_spec(s); s.loader.exec_module(m)
            v = getattr(m, key, None)
            if v is not None:
                val = v; break
        except Exception:
            pass
print(val if val is not None else dflt)
PYCFG
}

# all settings live in the config file; these are just fallbacks
DB="$(cfg DB_PATH issues.db)";            DB="${DB:-issues.db}"
DEFAULT_PORT="$(cfg SERVER_PORT 8242)";   DEFAULT_PORT="${DEFAULT_PORT:-8242}"

server_running() {
  [ -f "$PIDFILE" ] || return 1
  local pid
  pid="$(cat "$PIDFILE" 2>/dev/null)"
  [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null
}

start() {
  local port="${1:-$DEFAULT_PORT}"
  if server_running; then
    echo "Already running (PID $(cat "$PIDFILE")). Use './tracker.sh stop' first."
    return 1
  fi
  if [ ! -f "serve.py" ]; then
    echo "serve.py not found here ($(pwd)) — run tracker.sh from the tracker folder."
    return 1
  fi
  if [ ! -f "$DB" ]; then
    echo "Database not found: $DB — check the DB setting at the top of tracker.sh."
    return 1
  fi
  echo "Starting dashboard on port $port ..."
  # host and db come from the config file (serve.py reads them); we pass the
  # port so this script knows exactly what to health-check.
  nohup "$PY" -u serve.py --port "$port" --no-open >"$LOGFILE" 2>&1 &
  local pid=$!
  echo "$pid" >"$PIDFILE"
  local ok=""
  for _ in 1 2 3 4 5 6; do
    kill -0 "$pid" 2>/dev/null || break        # process already exited
    if "$PY" -c "import socket,sys; s=socket.socket(); s.settimeout(0.4); \
sys.exit(0 if s.connect_ex(('127.0.0.1',$port))==0 else 1)" 2>/dev/null; then
      ok=1; break
    fi
    sleep 1
  done
  if [ -n "$ok" ]; then
    echo "Started (PID $pid). Log: $LOGFILE"
    grep -E "local:|network:" "$LOGFILE" 2>/dev/null
  else
    echo "Did NOT come up on port $port. Log says:"
    echo "------------------------------------------------------------"
    tail -n 30 "$LOGFILE" 2>/dev/null
    echo "------------------------------------------------------------"
    kill "$pid" 2>/dev/null
    rm -f "$PIDFILE"
    return 1
  fi
}

stop() {
  if ! server_running; then
    echo "Not running."
    rm -f "$PIDFILE"
    return 0
  fi
  local pid
  pid="$(cat "$PIDFILE")"
  echo "Stopping (PID $pid) ..."
  kill "$pid" 2>/dev/null
  for _ in 1 2 3 4 5; do
    kill -0 "$pid" 2>/dev/null || break
    sleep 1
  done
  if kill -0 "$pid" 2>/dev/null; then
    echo "Not responding to stop; forcing."
    kill -9 "$pid" 2>/dev/null
  fi
  rm -f "$PIDFILE"
  echo "Stopped."
}

entry() {
  if [ ! -f "tracker_tui.py" ]; then
    echo "tracker_tui.py not found here ($(pwd))."
    exit 1
  fi
  exec "$PY" tracker_tui.py "$@"
}

case "${1:-}" in
  start) shift; start "$@" ;;
  stop)  stop ;;
  entry) shift; entry "$@" ;;
  *)     echo "Usage: ./tracker.sh {start [port] | stop | entry}"; exit 1 ;;
esac
