#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")" && pwd)"
RUNTIME_DIR="$ROOT_DIR/runtime/browser"
PROFILE_DIR="$ROOT_DIR/browser-profile"
CHROME_BIN="${CHROME_BIN:-/home/openclaw/.cache/ms-playwright/chromium-1234/chrome-linux64/chrome}"
DISPLAY_NUM="${DISPLAY_NUM:-99}"
VNC_PORT="${VNC_PORT:-5901}"
TARGET_URL="${1:-https://ru18.bongacams.com/katherine-ross}"

mkdir -p "$RUNTIME_DIR" "$PROFILE_DIR"

alive() {
  [[ -f "$1" ]] && kill -0 "$(cat "$1")" 2>/dev/null
}

if ! alive "$RUNTIME_DIR/xvfb.pid"; then
  Xvfb ":$DISPLAY_NUM" -screen 0 1365x900x24 -nolisten tcp \
    >"$RUNTIME_DIR/xvfb.log" 2>&1 &
  echo $! >"$RUNTIME_DIR/xvfb.pid"
  sleep 1
fi

export DISPLAY=":$DISPLAY_NUM"
if ! alive "$RUNTIME_DIR/chrome.pid"; then
  "$CHROME_BIN" \
    --user-data-dir="$PROFILE_DIR" \
    --no-sandbox \
    --no-first-run \
    --disable-dev-shm-usage \
    --autoplay-policy=no-user-gesture-required \
    --remote-debugging-address=127.0.0.1 \
    --remote-debugging-port=9222 \
    --window-size=1365,900 \
    "$TARGET_URL" >"$RUNTIME_DIR/chrome.log" 2>&1 &
  echo $! >"$RUNTIME_DIR/chrome.pid"
  sleep 2
fi

if ! alive "$RUNTIME_DIR/x11vnc.pid"; then
  x11vnc -display ":$DISPLAY_NUM" -forever -shared -localhost -rfbport "$VNC_PORT" \
    -nopw >"$RUNTIME_DIR/x11vnc.log" 2>&1 &
  echo $! >"$RUNTIME_DIR/x11vnc.pid"
fi

echo "Browser session is running."
echo "VNC listens only on 127.0.0.1:$VNC_PORT"
echo "Chrome DevTools listens only on 127.0.0.1:9222"
