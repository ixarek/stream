#!/usr/bin/env python3
"""Independent supervisor for the browser/recorder/uploader pipeline."""

from __future__ import annotations

import json
import subprocess
import time
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
RUNTIME = ROOT / "runtime"
RECORDER_HEARTBEAT = RUNTIME / "browser-recorder-heartbeat.json"
UPLOADER_STATUS = RUNTIME / "yadisk-uploader.json"
STATUS = RUNTIME / "stream-healthcheck.json"
TARGET_FRAGMENT = "/katherine-ross"
MAX_AGE = 150
# A live recorder reopens a lost tab itself within ~30s; past this it is
# wedged (the site keeps bouncing the page) and needs a fresh browser.
TARGET_MISSING_LIMIT = 180


def log(message: str) -> None:
    print(f"{datetime.now():%Y-%m-%d %H:%M:%S} {message}", flush=True)


def run(*args: str, timeout: int = 60) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout)


def active(service: str) -> bool:
    return run("systemctl", "--user", "is-active", "--quiet", service).returncode == 0


def age(path: Path) -> float:
    try:
        return time.time() - path.stat().st_mtime
    except FileNotFoundError:
        return float("inf")


def recording_healthy() -> bool:
    newest = max((p for p in (ROOT / "recordings/katherine-ross").glob("*.ts")),
                 key=lambda p: p.stat().st_mtime, default=None)
    if newest is None or age(newest) > 60:
        return False
    result = run("pgrep", "-f", "^ffmpeg .*stream_Katherine-Ross")
    return result.returncode == 0


def cdp_has_target() -> bool:
    try:
        with urllib.request.urlopen("http://127.0.0.1:9222/json/list", timeout=10) as response:
            pages = json.load(response)
        return any(
            item.get("type") == "page" and TARGET_FRAGMENT in item.get("url", "").lower()
            for item in pages
        )
    except Exception:
        return False


def target_missing_for(payload: dict) -> float | None:
    """How long the recorder has been without its tab, if it reports that."""
    value = payload.get("target_missing_for")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def heartbeat_target_present(payload: dict) -> bool | None:
    value = payload.get("target_present")
    return value if isinstance(value, bool) else None


def read_heartbeat() -> dict:
    try:
        payload = json.loads(RECORDER_HEARTBEAT.read_text())
    except Exception:
        return {}
    return payload if isinstance(payload, dict) else {}


def diagnose(
    *,
    session_active: bool,
    recorder_active: bool,
    heartbeat_age: float,
    target_present: bool,
    target_missing_for: float | None,
    recorder_starting: bool,
    max_age: int = MAX_AGE,
    target_missing_limit: int = TARGET_MISSING_LIMIT,
) -> list[str]:
    """List everything wrong with the pipeline right now."""
    reasons: list[str] = []
    if not session_active:
        reasons.append("browser-session inactive")
    if not recorder_active:
        reasons.append("browser-recorder inactive")

    heartbeat_fresh = heartbeat_age <= max_age
    if not heartbeat_fresh:
        reasons.append(f"recorder heartbeat stale ({heartbeat_age:.0f}s)")

    if recorder_starting:
        return reasons

    # The recorder replaces the tab periodically to keep Chromium memory flat.
    # During that brief hand-off CDP legitimately has no target page, so a
    # missing tab only counts once the recorder stops reporting, or once the
    # recorder itself says it has been unable to restore the tab for a while.
    if not heartbeat_fresh and not target_present:
        reasons.append("target tab missing/unreachable")
    elif (
        heartbeat_fresh
        and not target_present
        and target_missing_for is not None
        and target_missing_for >= target_missing_limit
    ):
        reasons.append(f"target tab missing for {target_missing_for:.0f}s")
    return reasons


def should_repair(reasons: list[str], *, recording_healthy: bool) -> bool:
    """Do not interrupt a healthy ffmpeg merely because automation is degraded."""
    return bool(reasons) and not recording_healthy


def restart_pipeline(reason: str) -> None:
    log(f"[repair] restarting browser pipeline: {reason}")
    run("systemctl", "--user", "restart", "browser-session.service", timeout=30)
    time.sleep(8)
    run("systemctl", "--user", "restart", "browser-recorder.service", timeout=30)


def write_status(**values: object) -> None:
    RUNTIME.mkdir(exist_ok=True)
    temporary = STATUS.with_suffix(".tmp")
    temporary.write_text(json.dumps({
        "updated_at": datetime.now().isoformat(timespec="seconds"), **values
    }, ensure_ascii=False, indent=2))
    temporary.replace(STATUS)


def uploader_busy() -> bool:
    try:
        data = json.loads(UPLOADER_STATUS.read_text())
        return data.get("state") == "uploading" and age(UPLOADER_STATUS) < 3600
    except Exception:
        return False


def recorder_starting(payload: dict) -> bool:
    return payload.get("state") == "waiting_for_chrome" and age(RECORDER_HEARTBEAT) < 90


def main() -> int:
    payload = read_heartbeat()
    heartbeat_age = age(RECORDER_HEARTBEAT)
    reported_present = heartbeat_target_present(payload)
    reasons = diagnose(
        session_active=active("browser-session.service"),
        recorder_active=active("browser-recorder.service"),
        heartbeat_age=heartbeat_age,
        # Trust the recorder's own view when it reports one; fall back to CDP
        # for older recorders and for a recorder that has stopped reporting.
        target_present=cdp_has_target() if reported_present is None else reported_present,
        target_missing_for=target_missing_for(payload),
        recorder_starting=recorder_starting(payload),
    )

    recording = recording_healthy()
    if should_repair(reasons, recording_healthy=recording):
        restart_pipeline("; ".join(reasons))
    elif reasons:
        log(f"[defer] browser repair deferred during healthy recording: {'; '.join(reasons)}")

    uploader_restarted = False
    if (
        not active("yadisk-uploader.service")
        or (age(UPLOADER_STATUS) > MAX_AGE and not uploader_busy())
    ):
        log("[repair] restarting uploader")
        run("systemctl", "--user", "restart", "yadisk-uploader.service", timeout=30)
        uploader_restarted = True

    write_status(
        healthy=not reasons,
        reasons=reasons,
        recording_healthy=recording,
        target_missing_for=target_missing_for(payload),
        # Informational only: a restart cannot lift the site's guest quota, so
        # "guest_limit" is surfaced here instead of triggering repairs.
        page_state=payload.get("page_state"),
        uploader_restarted=uploader_restarted,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
