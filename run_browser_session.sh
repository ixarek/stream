#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")" && pwd)"
RUNTIME_DIR="$ROOT_DIR/runtime/browser"
PROFILE_DIR="$ROOT_DIR/browser-profile"
CHROME_BIN="${CHROME_BIN:-/home/openclaw/.cache/ms-playwright/chromium-1234/chrome-linux64/chrome}"
DISPLAY_NUM="${DISPLAY_NUM:-99}"
VNC_PORT="${VNC_PORT:-5901}"
TARGET_URL="${TARGET_URL:-https://ru18.bongacams.com/katherine-ross}"

mkdir -p "$RUNTIME_DIR" "$PROFILE_DIR"
rm -f "$RUNTIME_DIR"/*.pid

pids=()
cleanup() {
  trap - EXIT INT TERM
  for pid in "${pids[@]}"; do
    kill "$pid" 2>/dev/null || true
  done
  wait || true
}
trap cleanup EXIT INT TERM

Xvfb ":$DISPLAY_NUM" -screen 0 1365x900x24 -ac -nolisten tcp \
  >"$RUNTIME_DIR/xvfb.log" 2>&1 &
pids+=("$!")
echo "$!" >"$RUNTIME_DIR/xvfb.pid"
sleep 1

export DISPLAY=":$DISPLAY_NUM"
"$CHROME_BIN" \
  --proxy-server=http://127.0.0.1:17890 \
  --disable-quic \
  --force-webrtc-ip-handling-policy=disable_non_proxied_udp \
  --user-data-dir="$PROFILE_DIR" \
  --no-sandbox \
  --no-first-run \
  --disable-dev-shm-usage \
  --autoplay-policy=no-user-gesture-required \
  --remote-debugging-address=127.0.0.1 \
  --remote-debugging-port=9222 \
  --window-size=1365,900 \
  "$TARGET_URL" >"$RUNTIME_DIR/chrome.log" 2>&1 &
pids+=("$!")
echo "$!" >"$RUNTIME_DIR/chrome.pid"
sleep 2

x11vnc -display ":$DISPLAY_NUM" -forever -shared -localhost -rfbport "$VNC_PORT" \
  -nopw >"$RUNTIME_DIR/x11vnc.log" 2>&1 &
pids+=("$!")
echo "$!" >"$RUNTIME_DIR/x11vnc.pid"

# A Chrome process can remain alive after its renderer or DevTools endpoint has
# wedged. Treat three consecutive failed CDP probes as a session failure so
# systemd restarts Xvfb, Chrome and VNC together.
watchdog() {
  local failures=0
  local session_started_epoch
  session_started_epoch="$(date +%s)"
  while sleep 30; do
    if curl --silent --show-error --fail --max-time 10 \
      http://127.0.0.1:9222/json/version >/dev/null; then
      failures=0
    else
      failures=$((failures + 1))
      echo "CDP health check failed ($failures/3)" >&2
      if (( failures >= 3 )); then
        return 1
      fi
    fi
    if (( $(date +%s) - session_started_epoch >= 21600 )); then
      if ! pgrep -f 'ffmpeg.*stream_Katherine-Ross' >/dev/null; then
        echo "Proactive six-hour browser restart" >&2
        return 1
      fi
    fi
  done
}
watchdog >"$RUNTIME_DIR/watchdog.log" 2>&1 &
pids+=("$!")
echo "$!" >"$RUNTIME_DIR/watchdog.pid"

set +e
wait -n -p finished_pid "${pids[@]}"
finished_status=$?
set -e
echo "$(date --iso-8601=seconds) child exited: pid=${finished_pid:-unknown} status=$finished_status" \
  >>"$RUNTIME_DIR/supervisor.log"
exit 1
