#!/usr/bin/env python3
"""Live check: the recorder reopens its target tab against the real site.

Runs an isolated Chromium (own profile, own CDP port, own output dir) so the
production session is untouched. Usage:

    .venv/bin/python tests/live/recovery_check.py [--target /nezukoo]
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CHROME = next(Path.home().glob(".cache/ms-playwright/chromium-*/chrome-linux64/chrome"))
PORT = 9333
CDP = f"http://127.0.0.1:{PORT}"
HOME_URL = "https://ru18.bongacams.com/"
RECOVER_SECONDS = 20


def say(message: str) -> None:
    print(f"{time.strftime('%H:%M:%S')} {message}", flush=True)


def cdp_pages() -> list[dict]:
    try:
        with urllib.request.urlopen(f"{CDP}/json/list", timeout=10) as response:
            return [item for item in json.load(response) if item.get("type") == "page"]
    except Exception:
        return []


def wait_for(predicate, timeout: float, description: str) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            say(f"  ok: {description} after {timeout - (deadline - time.time()):.0f}s")
            return True
        time.sleep(2)
    say(f"  FAIL: {description} within {timeout:.0f}s")
    return False


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--target", default="/nezukoo")
    args = parser.parse_args()
    fragment = args.target
    target_url = f"https://ru18.bongacams.com{fragment}"

    workdir = Path(tempfile.mkdtemp(prefix="recovery-check-"))
    profile = workdir / "profile"
    output = workdir / "recordings"
    heartbeat_file = workdir / "heartbeat.json"
    failures: list[str] = []

    env = {
        **os.environ,
        "DISPLAY": os.environ.get("DISPLAY", ":99"),
        "CDP_URL": CDP,
        "TARGET_FRAGMENT": fragment,
        "TARGET_URL": target_url,
        "TARGET_RECOVER_SECONDS": str(RECOVER_SECONDS),
        "OUTPUT_DIR": str(output),
        "RECORDER_HEARTBEAT_FILE": str(heartbeat_file),
        "MIN_FREE_GB": "1",
        "MAX_GB": "1",
    }

    # The browser deliberately starts on the home page: the recorder must open
    # the target tab by itself, which is exactly what the old code never did.
    chrome = subprocess.Popen(
        [
            str(CHROME), f"--user-data-dir={profile}", "--no-sandbox", "--no-first-run",
            "--disable-dev-shm-usage", "--autoplay-policy=no-user-gesture-required",
            "--remote-debugging-address=127.0.0.1", f"--remote-debugging-port={PORT}",
            "--window-size=1365,900", HOME_URL,
        ],
        env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    recorder = None
    log_path = workdir / "recorder.log"
    try:
        if not wait_for(lambda: bool(cdp_pages()), 45, "isolated Chromium is up"):
            return 1
        say(f"scenario 1: recorder must open {target_url} on its own")
        with log_path.open("wb") as log_file:
            recorder = subprocess.Popen(
                [str(ROOT / ".venv/bin/python"), str(ROOT / "browser_recorder.py")],
                cwd=ROOT, env=env, stdout=log_file, stderr=subprocess.STDOUT,
            )

        def has_target() -> bool:
            return any(fragment in page.get("url", "").lower() for page in cdp_pages())

        if not wait_for(has_target, 120, "target tab opened by the recorder"):
            failures.append("recorder did not open the target tab")

        say("scenario 2: site sends the tab back to the home page mid-session")
        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            browser = pw.chromium.connect_over_cdp(CDP)
            context = browser.contexts[0]
            for page in context.pages:
                if fragment in page.url.lower():
                    page.goto(HOME_URL, wait_until="domcontentloaded", timeout=60_000)
            browser.close()

        if not wait_for(lambda: not has_target(), 30, "target tab is gone"):
            failures.append("could not simulate the redirect")
        elif not wait_for(has_target, 120, "target tab restored after the redirect"):
            failures.append("recorder did not restore the target tab")

        state = json.loads(heartbeat_file.read_text())
        say(f"heartbeat: {state}")
        for field in ("target_present", "target_missing_for"):
            if field not in state:
                failures.append(f"heartbeat is missing {field}")
        segments = sorted(output.glob("*.ts"))
        say(f"recorded segments: {len(segments)} ({sum(p.stat().st_size for p in segments) / 1e6:.1f} MB)")
        say("recorder log:")
        print(log_path.read_text().strip() or "  (empty)")
    finally:
        for proc in (recorder, chrome):
            if proc and proc.poll() is None:
                proc.send_signal(signal.SIGTERM)
                try:
                    proc.wait(15)
                except subprocess.TimeoutExpired:
                    proc.kill()
        shutil.rmtree(workdir, ignore_errors=True)

    if failures:
        say("RESULT: FAIL — " + "; ".join(failures))
        return 1
    say("RESULT: PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
