#!/usr/bin/env bash
# Idle-safe restart for Research console app (gateway keeps 8775; app is 8766).
# Usage:
#   bash AI_research/Base_CodingCLi/scripts/restart_service.sh
#   bash AI_research/Base_CodingCLi/scripts/restart_service.sh --force
set -euo pipefail

FORCE=0
for arg in "$@"; do
  case "$arg" in
    --force|-f) FORCE=1 ;;
    -h|--help)
      sed -n '2,5p' "$0"
      exit 0
      ;;
    *)
      echo "unknown arg: $arg" >&2
      exit 2
      ;;
  esac
done

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
STATE="$ROOT/state"
RUNTIME="$STATE/app_runtime.json"
VIDEO_DB="$STATE/video.db"
PUBLIC_URL="${AI_RESEARCH_PUBLIC_URL:-http://127.0.0.1:8775}"
APP_PORT_DEFAULT=8766
LOG_DIR="$STATE/maintenance"
mkdir -p "$LOG_DIR" "$ROOT/logs"

PY="$ROOT/../.AI_research/bin/python"
if [[ ! -x "$PY" ]]; then
  PY="$(command -v python3)"
fi

echo "== Research restart =="
echo "root=$ROOT"
echo "python=$PY"

if [[ "$FORCE" -ne 1 ]]; then
  export RS_VIDEO_DB="$VIDEO_DB"
  "$PY" - <<'PY'
import os, sqlite3, sys
from pathlib import Path
db = Path(os.environ["RS_VIDEO_DB"])
if not db.is_file():
    print("warn: video.db missing; skip render idle check")
    raise SystemExit(0)
con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
try:
    try:
        active_renders = con.execute(
            "select count(*) from renders where status in ('SUBMITTING','RUNNING','QUEUED','PENDING','DOWNLOADING')"
        ).fetchone()[0]
    except sqlite3.OperationalError:
        active_renders = 0
    try:
        active_scripts = con.execute(
            "select count(*) from scripts where status in ('RESEARCHING','WRITING') or (status='DRAFT' and stage is not null)"
        ).fetchone()[0]
    except sqlite3.OperationalError:
        active_scripts = 0
finally:
    con.close()
print("active renders", active_renders, "active scripts", active_scripts)
if active_renders or active_scripts:
    raise SystemExit("ABORT: research has active renders or scripts; pass --force to override")
PY
fi

APP_PORT="$APP_PORT_DEFAULT"
OLD_PID=""
OLD_INSTANCE=""
if [[ -f "$RUNTIME" ]]; then
  eval "$(
    "$PY" - "$RUNTIME" <<'PY'
import json, shlex, sys
try:
    rt = json.loads(open(sys.argv[1], encoding="utf-8").read())
except Exception:
    rt = {}
print(f"OLD_PID={shlex.quote(str(rt.get('pid') or ''))}")
print(f"OLD_INSTANCE={shlex.quote(str(rt.get('instance_id') or ''))}")
print(f"APP_PORT={shlex.quote(str(rt.get('port') or 8766))}")
if rt.get("python"):
    print(f"PY={shlex.quote(rt['python'])}")
PY
  )"
fi

LISTEN_PID="$(lsof -nP -iTCP:${APP_PORT} -sTCP:LISTEN -t 2>/dev/null | head -1 || true)"
if [[ -n "${LISTEN_PID}" ]]; then
  OLD_PID="${LISTEN_PID}"
elif [[ -n "${OLD_PID}" ]]; then
  # Runtime file had a stale PID that is no longer listening on APP_PORT.
  OLD_PID=""
fi

if [[ -n "${OLD_PID}" ]]; then
  echo "stopping app pid=${OLD_PID} port=${APP_PORT}"
  KILL_ERR="$(mktemp)"
  trap 'rm -f "$KILL_ERR"' EXIT
  if ! kill -TERM "${OLD_PID}" 2>"$KILL_ERR"; then
    if kill -0 "${OLD_PID}" 2>/dev/null; then
      echo "ABORT: cannot signal pid ${OLD_PID}: $(cat "$KILL_ERR" 2>/dev/null)" >&2
      echo "hint: run this script in your own Terminal (outside Cursor sandbox)" >&2
      exit 1
    fi
  fi
  rm -f "$KILL_ERR"
  for _ in $(seq 1 120); do
    if ! kill -0 "${OLD_PID}" 2>/dev/null \
      && ! lsof -nP -iTCP:${APP_PORT} -sTCP:LISTEN >/dev/null 2>&1; then
      echo "stopped"
      break
    fi
    sleep 0.5
  done
  if lsof -nP -iTCP:${APP_PORT} -sTCP:LISTEN >/dev/null 2>&1; then
    echo "ABORT: app port ${APP_PORT} still busy after SIGTERM" >&2
    exit 1
  fi
else
  echo "no app listener on ${APP_PORT}"
fi

# Prefer letting the gateway respawn the app so ports/env stay consistent.
GATEWAY_UP=0
if curl -sf -o /dev/null --max-time 2 "${PUBLIC_URL}/__gateway/status" 2>/dev/null; then
  GATEWAY_UP=1
fi

if [[ "$GATEWAY_UP" -eq 1 ]]; then
  echo "waking gateway ${PUBLIC_URL}"
  # Any proxied request makes the gateway spawn a fresh app process.
  curl -sS -o /dev/null --max-time 5 "${PUBLIC_URL}/api/live" || true
  curl -sS -o /dev/null --max-time 5 "${PUBLIC_URL}/" || true
else
  echo "gateway not answering; starting app directly on ${APP_PORT}"
  export AI_RESEARCH_WEB_CONFIG="${AI_RESEARCH_WEB_CONFIG:-$ROOT/config/web.yaml}"
  export AI_RESEARCH_APP_PORT="$APP_PORT"
  export RS_ROOT="$ROOT" RS_LOG="$LOG_DIR/manual-restart.log"
  SPAWNED="$("$PY" - <<'PY'
import os, subprocess, sys
with open(os.environ["RS_LOG"], "ab") as log:
    proc = subprocess.Popen(
        [sys.executable, os.path.join(os.environ["RS_ROOT"], "run_web.py"),
         "serve", "--host", "127.0.0.1", "--port", os.environ["AI_RESEARCH_APP_PORT"]],
        cwd=os.environ["RS_ROOT"],
        env=os.environ.copy(),
        stdin=subprocess.DEVNULL,
        stdout=log,
        stderr=subprocess.STDOUT,
        start_new_session=True,
        close_fds=True,
    )
print(proc.pid)
PY
  )"
  echo "spawned ${SPAWNED}"
fi

export RS_PUBLIC="$PUBLIC_URL" RS_APP_PORT="$APP_PORT" RS_RUNTIME="$RUNTIME" RS_OLD_INSTANCE="$OLD_INSTANCE"
"$PY" - <<'PY'
from urllib.request import urlopen
from pathlib import Path
import json, os, time
public = os.environ["RS_PUBLIC"].rstrip("/")
app_port = os.environ["RS_APP_PORT"]
runtime_path = Path(os.environ["RS_RUNTIME"])
old_instance = os.environ.get("RS_OLD_INSTANCE") or None
deadline = time.monotonic() + 180
last = None
while time.monotonic() < deadline:
    for url in (f"{public}/api/live", f"http://127.0.0.1:{app_port}/api/live",
                f"http://127.0.0.1:{app_port}/api/health"):
        try:
            body = json.load(urlopen(url, timeout=2))
            if body.get("status") != "ok":
                last = body
                continue
            live_id = body.get("instance_id")
            if old_instance and live_id and live_id == old_instance:
                last = {"waiting_for_new_instance": live_id}
                continue
            if live_id:
                print("ready", url, {"instance_id": live_id, "port": app_port})
            elif runtime_path.is_file():
                current = json.loads(runtime_path.read_text(encoding="utf-8"))
                print("ready", url, {"pid": current.get("pid"), "instance_id": current.get("instance_id"), "port": current.get("port")})
            else:
                print("ready", url, body)
            print("OK Research restarted")
            raise SystemExit(0)
        except SystemExit:
            raise
        except Exception as exc:
            last = str(exc)
    time.sleep(1)
raise SystemExit(f"Research not ready: {last}")
PY
