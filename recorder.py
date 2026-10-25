#!/usr/bin/env python3
"""
stream — headless recorder for live streams you own or are permitted to record.

One process per source:
    recorder.py --source <name> [--config config.json]

Runs forever: waits for the source to go live, records it in segments,
restarts on drop with exponential backoff, remuxes finished segments,
and enforces disk retention so it can never fill the volume.

Stdlib only. No external Python deps.
"""

from __future__ import annotations

import argparse
import json
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

STOP = threading.Event()
MEDIA_EXT = (".ts", ".mp4", ".mkv", ".flv")

_proc: subprocess.Popen | None = None
_proc_lock = threading.Lock()


def log(msg: str) -> None:
    print(f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')} {msg}", flush=True)


# ---------------------------------------------------------------- notifications

def notify(cfg: dict, text: str) -> None:
    tg = (cfg.get("notify") or {}).get("telegram") or {}
    if not tg.get("enabled"):
        return
    try:
        data = urllib.parse.urlencode(
            {"chat_id": tg["chat_id"], "text": text, "disable_web_page_preview": "true"}
        ).encode()
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{tg['bot_token']}/sendMessage", data=data
        )
        urllib.request.urlopen(req, timeout=10).read()
    except Exception as exc:  # notifications must never break recording
        log(f"[notify] failed: {exc}")


# ---------------------------------------------------------------- url handling

def resolve_url(src: dict) -> str | None:
    """Direct sources are used as-is; streamlink sources are resolved to a media URL."""
    if src.get("mode", "direct") != "streamlink":
        return src["url"]

    sl = shutil.which("streamlink")
    if not sl:
        log("[resolve] mode=streamlink but streamlink is not installed (see README)")
        return None

    cmd = [sl, *src.get("streamlink_args", []), "--stream-url",
           src["url"], src.get("streamlink_quality", "best")]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired:
        log("[resolve] streamlink timed out")
        return None
    if res.returncode != 0:
        first = (res.stderr or res.stdout).strip().splitlines()[:1]
        log(f"[resolve] offline / no stream: {first[0] if first else 'unknown'}")
        return None
    return res.stdout.strip() or None


def input_opts(src: dict, url: str) -> list[str]:
    scheme = urllib.parse.urlparse(url).scheme.lower()
    opts: list[str] = []
    if scheme in ("http", "https"):
        opts += ["-reconnect", "1", "-reconnect_streamed", "1",
                 "-reconnect_delay_max", "10", "-rw_timeout", "20000000"]
    elif scheme == "rtsp":
        opts += ["-rtsp_transport", src.get("rtsp_transport", "tcp"),
                 "-timeout", "20000000"]
    elif scheme in ("rtmp", "rtmps", "srt"):
        opts += ["-rw_timeout", "20000000"]
    if src.get("user_agent"):
        opts += ["-user_agent", src["user_agent"]]
    headers = src.get("headers") or {}
    if headers:
        opts += ["-headers", "".join(f"{k}: {v}\r\n" for k, v in headers.items())]
    return opts


def is_live(src: dict, url: str) -> bool:
    cmd = ["ffprobe", "-v", "error", *input_opts(src, url),
           "-show_entries", "format=format_name", "-of", "default=nw=1", url]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=25)
    except subprocess.TimeoutExpired:
        return False
    return res.returncode == 0


def ffmpeg_cmd(src: dict, url: str, outdir: Path) -> list[str]:
    container = src.get("container", "ts")
    pattern = str(outdir / src.get("filename_pattern", "%Y-%m-%d_%H-%M-%S")) + f".{container}"
    cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "warning"]
    cmd += input_opts(src, url)
    cmd += ["-i", url, "-map", "0:v?", "-map", "0:a?", "-c", "copy",
            "-f", "segment", "-segment_time", str(int(src.get("segment_seconds", 600))),
            "-reset_timestamps", "1", "-strftime", "1"]
    if container == "mp4":
        cmd += ["-segment_format", "mp4", "-segment_format_options",
                "movflags=+frag_keyframe+empty_moov+default_base_moof"]
    elif container == "ts":
        cmd += ["-segment_format", "mpegts"]
    cmd += [pattern]
    return cmd


# ---------------------------------------------------------------- housekeeping

def media_files(outdir: Path) -> list[Path]:
    files = [p for p in outdir.iterdir() if p.is_file() and p.suffix.lower() in MEDIA_EXT]
    return sorted(files, key=lambda p: p.stat().st_mtime)


def _settled(outdir: Path, grace: int = 60) -> list[Path]:
    """Files no longer being written to — safe to delete or remux."""
    now = time.time()
    return [p for p in media_files(outdir) if now - p.stat().st_mtime > grace]


def enforce_retention(src: dict, outdir: Path) -> list[str]:
    ret = src.get("retention") or {}
    removed: list[str] = []

    def drop(p: Path) -> None:
        removed.append(p.name)
        p.unlink(missing_ok=True)

    if ret.get("max_days"):
        cutoff = time.time() - float(ret["max_days"]) * 86400
        for p in _settled(outdir):
            if p.stat().st_mtime < cutoff:
                drop(p)

    if ret.get("max_gb"):
        limit = float(ret["max_gb"]) * 1024 ** 3
        files = _settled(outdir)
        total = sum(p.stat().st_size for p in files)
        for p in files:
            if total <= limit:
                break
            total -= p.stat().st_size
            drop(p)

    if ret.get("min_free_gb"):
        need = float(ret["min_free_gb"]) * 1024 ** 3
        for p in _settled(outdir):
            if shutil.disk_usage(outdir).free >= need:
                break
            drop(p)

    if removed:
        shown = ", ".join(removed[:5]) + (" ..." if len(removed) > 5 else "")
        log(f"[janitor] removed {len(removed)} file(s): {shown}")
    return removed


def disk_ok(src: dict, outdir: Path) -> bool:
    min_free = (src.get("retention") or {}).get("min_free_gb")
    if not min_free:
        return True
    return shutil.disk_usage(outdir).free >= float(min_free) * 1024 ** 3


def remux_finished(src: dict, outdir: Path) -> None:
    if not src.get("remux_to_mp4") or src.get("container", "ts") != "ts":
        return
    for p in _settled(outdir, grace=90):
        if p.suffix != ".ts":
            continue
        target, tmp = p.with_suffix(".mp4"), p.with_suffix(".mp4.part")
        if target.exists():
            continue
        res = subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
             "-i", str(p), "-c", "copy", "-movflags", "+faststart", str(tmp)],
            capture_output=True, text=True)
        if res.returncode == 0 and tmp.exists() and tmp.stat().st_size > 0:
            tmp.rename(target)
            p.unlink(missing_ok=True)
            log(f"[remux] {p.name} -> {target.name}")
        else:
            tmp.unlink(missing_ok=True)
            log(f"[remux] failed {p.name}: {res.stderr.strip()[:200]}")


def housekeeping_loop(cfg: dict, src: dict, outdir: Path) -> None:
    while not STOP.wait(30):
        try:
            enforce_retention(src, outdir)
            remux_finished(src, outdir)
            if not disk_ok(src, outdir):
                log("[guard] free space still below min_free_gb — stopping current recording")
                notify(cfg, "streamrec: low disk space, recording stopped")
                stop_ffmpeg()
        except Exception as exc:
            log(f"[janitor] error: {exc}")


# ---------------------------------------------------------------- recording

def stop_ffmpeg() -> None:
    """Ask ffmpeg to finalize the current segment, then escalate."""
    with _proc_lock:
        proc = _proc
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.send_signal(signal.SIGINT)
        proc.wait(timeout=15)
    except Exception:
        try:
            proc.terminate()
            proc.wait(timeout=10)
        except Exception:
            proc.kill()


def record_once(cfg: dict, src: dict, outdir: Path) -> str:
    """Returns: offline | recorded | error | stop"""
    global _proc

    url = resolve_url(src)
    if not url:
        return "offline"
    if not is_live(src, url):
        log("[probe] source is offline")
        return "offline"

    log(f"[rec] source is live — starting recording into {outdir}")
    notify(cfg, f"streamrec: recording started ({src.get('label', 'source')})")

    started = time.time()
    with _proc_lock:
        if STOP.is_set():
            return "stop"
        _proc = subprocess.Popen(ffmpeg_cmd(src, url, outdir), stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        proc = _proc

    def drain() -> None:
        for line in proc.stderr:  # type: ignore[union-attr]
            line = line.strip()
            if line:
                log(f"[ffmpeg] {line}")

    threading.Thread(target=drain, daemon=True).start()
    rc = proc.wait()
    elapsed = int(time.time() - started)

    with _proc_lock:
        _proc = None

    log(f"[rec] recording ended after {elapsed}s (ffmpeg rc={rc})")
    notify(cfg, f"streamrec: recording ended after {elapsed // 60}m ({src.get('label', 'source')})")

    if STOP.is_set():
        return "stop"
    return "recorded" if elapsed >= 30 else "error"


# ---------------------------------------------------------------- main

def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    here = Path(__file__).resolve().parent
    ap.add_argument("--config", default=str(here / "config.json"))
    ap.add_argument("--source", help="source name from config.json")
    ap.add_argument("--list", action="store_true", help="list configured sources and exit")
    ap.add_argument("--duration", type=int, default=0,
                    help="stop after N seconds (smoke-testing)")
    args = ap.parse_args()

    cfg = json.loads(Path(args.config).read_text())
    sources = cfg.get("sources") or {}

    if args.list:
        for name, s in sources.items():
            flag = "on " if s.get("enabled", True) else "off"
            print(f"[{flag}] {name:20} {s.get('mode', 'direct'):11} {s.get('url', '')}")
        return 0

    if not args.source:
        ap.error("--source is required (or use --list)")
    src = sources.get(args.source)
    if src is None:
        log(f"[fatal] no such source: {args.source}")
        return 2
    if not src.get("enabled", True):
        log(f"[fatal] source '{args.source}' is disabled in config")
        return 2

    outdir = Path(src.get("out_dir") or (here / "recordings" / args.source))
    outdir.mkdir(parents=True, exist_ok=True)

    def shutdown(*_: object) -> None:
        log("[main] shutdown requested")
        STOP.set()
        stop_ffmpeg()

    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, shutdown)

    if args.duration:
        threading.Timer(args.duration, shutdown).start()

    threading.Thread(target=housekeeping_loop, args=(cfg, src, outdir), daemon=True).start()

    poll = int(src.get("poll_seconds", 30))
    max_backoff = int(src.get("max_backoff_seconds", 300))
    label = src.get("label", args.source)
    log(f"[main] watching '{label}' (mode={src.get('mode', 'direct')}, poll={poll}s) -> {outdir}")

    failures = 0
    while not STOP.is_set():
        enforce_retention(src, outdir)
        if not disk_ok(src, outdir):
            log("[guard] free space below min_free_gb — not starting a recording")
            STOP.wait(60)
            continue

        state = record_once(cfg, src, outdir)
        if state == "stop" or STOP.is_set():
            break
        if state == "recorded":
            failures, wait = 0, poll
        elif state == "offline":
            wait = poll
        else:
            failures += 1
            wait = min(poll * 2 ** min(failures, 5), max_backoff)
            log(f"[main] failure #{failures}, backing off {wait}s")
        STOP.wait(wait)

    stop_ffmpeg()
    remux_finished(src, outdir)
    log("[main] stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
