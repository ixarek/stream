#!/usr/bin/env python3
"""Remux settled stream segments, upload them to Yandex Disk, then delete locally."""

from __future__ import annotations

import json
import os
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

SOURCE_DIR = Path(os.environ.get("UPLOAD_SOURCE_DIR", "recordings/katherine-ross")).resolve()
REMOTE_DIR = os.environ.get("YADISK_REMOTE_DIR", "Streams/Katherine-Ross").strip("/")
REMOTE = os.environ.get("YADISK_REMOTE", "yadisk")
OAUTH_TOKEN = os.environ.get("YANDEX_DISK_OAUTH_TOKEN", "")
POLL_SECONDS = int(os.environ.get("UPLOAD_POLL_SECONDS", "30"))
SETTLE_SECONDS = int(os.environ.get("UPLOAD_SETTLE_SECONDS", "90"))
STATUS_FILE = Path(os.environ.get("UPLOAD_STATUS_FILE", "runtime/yadisk-uploader.json")).resolve()


def log(message: str) -> None:
    print(f"{datetime.now():%Y-%m-%d %H:%M:%S} {message}", flush=True)


def run(cmd: list[str], timeout: int = 3600) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def write_status(**values: object) -> None:
    STATUS_FILE.parent.mkdir(parents=True, exist_ok=True)
    payload = {"updated_at": datetime.now().isoformat(timespec="seconds"), **values}
    tmp = STATUS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2))
    tmp.replace(STATUS_FILE)


def recorder_active() -> bool:
    needle = str(SOURCE_DIR).encode()
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            cmdline = (entry / "cmdline").read_bytes()
        except (OSError, PermissionError):
            continue
        if b"ffmpeg" in cmdline and needle in cmdline:
            return True
    return False


def ready_ts_files() -> list[Path]:
    files = sorted(SOURCE_DIR.glob("*.ts"), key=lambda path: path.stat().st_mtime)
    if not files:
        return []
    active = recorder_active()
    newest = files[-1] if active else None
    now = time.time()
    return [
        path for path in files
        if path != newest and now - path.stat().st_mtime >= SETTLE_SECONDS
    ]


def valid_media(path: Path) -> bool:
    result = run([
        "ffprobe", "-v", "error", "-show_entries",
        "format=duration:stream=codec_type", "-of", "json", str(path),
    ], timeout=120)
    if result.returncode != 0:
        log(f"[verify] ffprobe failed for {path.name}: {result.stderr.strip()[:300]}")
        return False
    try:
        data = json.loads(result.stdout)
        duration = float((data.get("format") or {}).get("duration") or 0)
        types = {stream.get("codec_type") for stream in data.get("streams", [])}
        return duration > 0 and "video" in types
    except (ValueError, TypeError, json.JSONDecodeError):
        return False


def remux(path: Path) -> Path | None:
    final = path.with_suffix(".mp4.ready")
    temporary = path.with_suffix(".mp4.remuxing")
    if final.exists() and valid_media(final):
        return final
    temporary.unlink(missing_ok=True)
    log(f"[remux] {path.name} -> {final.name}")
    result = run([
        "ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-y",
        "-i", str(path), "-map", "0:v:0?", "-map", "0:a:0?",
        "-c", "copy", "-movflags", "+faststart", "-f", "mp4", str(temporary),
    ], timeout=1800)
    if result.returncode != 0 or not temporary.exists() or not valid_media(temporary):
        log(f"[remux] failed for {path.name}: {result.stderr.strip()[:300]}")
        temporary.unlink(missing_ok=True)
        return None
    temporary.replace(final)
    # The MP4 is an independently verified, lossless remux of this TS.
    path.unlink(missing_ok=True)
    return final


def webdav_remote_size(remote_path: str) -> int | None:
    result = run(["rclone", "size", "--json", remote_path], timeout=120)
    if result.returncode != 0:
        return None


def rest_request(
    method: str,
    endpoint: str,
    params: dict[str, str] | None = None,
    timeout: int = 60,
) -> tuple[int, dict[str, object]]:
    url = endpoint if endpoint.startswith("https://") else f"https://cloud-api.yandex.net/v1/disk/{endpoint}"
    if params:
        url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
    request = urllib.request.Request(
        url, method=method, headers={"Authorization": f"OAuth {OAUTH_TOKEN}"}
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
            return response.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            data = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            data = {"message": raw.decode(errors="replace")[:500]}
        return exc.code, data


def rest_size(remote_path: str) -> int | None:
    status, data = rest_request("GET", "resources", {"path": remote_path, "fields": "size"})
    if status == 200:
        try:
            return int(data["size"])
        except (KeyError, TypeError, ValueError):
            return None
    return None


def rest_wait_operation(href: str, timeout: int = 300) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status, data = rest_request("GET", href)
        if status == 200 and data.get("status") == "success":
            return True
        if status == 200 and data.get("status") == "failed":
            return False
        time.sleep(2)
    return False


def rest_upload(path: Path, final_name: str) -> bool:
    remote_final = f"{REMOTE_DIR}/{final_name}"
    remote_temp = f"{remote_final}.uploading"
    local_size = path.stat().st_size

    if rest_size(remote_final) == local_size:
        log(f"[upload] REST object already present and verified: {final_name}")
        path.unlink(missing_ok=True)
        return True

    if rest_size(remote_temp) != local_size:
        status, data = rest_request(
            "GET", "resources/upload", {"path": remote_temp, "overwrite": "true"}
        )
        href = data.get("href")
        if status != 200 or not isinstance(href, str):
            log(f"[upload] REST could not get upload URL (HTTP {status})")
            return False
        log(f"[upload] REST sending {final_name} ({local_size / 1024**2:.1f} MiB)")
        result = run([
            "curl", "--silent", "--show-error", "--fail", "--location",
            "--retry", "5", "--retry-all-errors", "--connect-timeout", "30",
            "--max-time", "3600", "--upload-file", str(path), href,
        ], timeout=3700)
        if result.returncode != 0 or rest_size(remote_temp) != local_size:
            log(f"[upload] REST PUT failed: {result.stderr.strip()[-500:]}")
            return False

    status, data = rest_request(
        "POST", "resources/move",
        {"from": remote_temp, "path": remote_final, "overwrite": "true"},
    )
    if status == 202:
        href = data.get("href")
        if not isinstance(href, str) or not rest_wait_operation(href):
            log("[upload] REST move operation failed")
            return False
    elif status not in (201,):
        log(f"[upload] REST move failed (HTTP {status})")
        return False

    if rest_size(remote_final) != local_size:
        log("[upload] REST final size mismatch; preserving local file")
        return False
    path.unlink(missing_ok=True)
    log(f"[upload] REST verified and removed locally: {final_name}")
    return True
    try:
        return int(json.loads(result.stdout)["bytes"])
    except (KeyError, TypeError, ValueError, json.JSONDecodeError):
        return None


def upload(path: Path) -> bool:
    final_name = path.name.removesuffix(".ready")
    if OAUTH_TOKEN:
        return rest_upload(path, final_name)
    remote_final = f"{REMOTE}:{REMOTE_DIR}/{final_name}"
    remote_temp = f"{remote_final}.uploading"
    local_size = path.stat().st_size

    if webdav_remote_size(remote_final) == local_size:
        log(f"[upload] already present and verified: {final_name}")
        path.unlink(missing_ok=True)
        return True

    if webdav_remote_size(remote_temp) != local_size:
        log(f"[upload] sending {final_name} ({local_size / 1024**2:.1f} MiB)")
        result = run([
            "rclone", "copyto", str(path), remote_temp,
            # Yandex WebDAV can store the complete PUT but delay its response.
            # Avoid retransmitting it: verify the remote size after one attempt.
            "--retries", "1", "--low-level-retries", "1",
            "--timeout", "5m", "--contimeout", "30s",
        ])
        if result.returncode != 0 and webdav_remote_size(remote_temp) != local_size:
            log(f"[upload] copy failed: {(result.stderr or result.stdout).strip()[-500:]}")
            return False
        if result.returncode != 0:
            log("[upload] PUT response timed out, but remote size is complete")
    else:
        log(f"[upload] complete temporary object already exists: {final_name}")
    if webdav_remote_size(remote_temp) != local_size:
        log("[upload] remote temporary size mismatch; preserving local file")
        return False

    result = run(["rclone", "moveto", remote_temp, remote_final], timeout=300)
    if result.returncode != 0 or webdav_remote_size(remote_final) != local_size:
        log(f"[upload] finalization/verification failed for {final_name}")
        return False
    path.unlink(missing_ok=True)
    log(f"[upload] verified and removed locally: {final_name}")
    return True


def cycle() -> None:
    SOURCE_DIR.mkdir(parents=True, exist_ok=True)
    for ts_path in ready_ts_files():
        remux(ts_path)
    pending = sorted(SOURCE_DIR.glob("*.mp4.ready"), key=lambda path: path.stat().st_mtime)
    for path in pending:
        write_status(state="uploading", file=path.name, pending=len(pending))
        if not upload(path):
            write_status(state="retry_wait", file=path.name, pending=len(pending))
            return
    write_status(state="idle", pending=0, recorder_active=recorder_active())


def main() -> None:
    log(f"[main] watching {SOURCE_DIR} -> {REMOTE}:{REMOTE_DIR}")
    while True:
        try:
            cycle()
        except Exception as exc:
            log(f"[main] cycle failed: {exc}")
            write_status(state="error", error=str(exc))
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
