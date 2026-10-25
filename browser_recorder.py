#!/usr/bin/env python3
"""Record a public HLS stream observed by the persistent Chromium session.

The browser handles the public page and its normal Cloudflare session. This
process attaches through localhost CDP, watches future media responses, and
hands an HLS URL already available to the guest browser to ffmpeg. It does not
solve challenges or enter private/paid shows.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
import subprocess
import time
import urllib.request
from datetime import datetime
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urlunsplit

from playwright.async_api import Browser, BrowserContext, CDPSession, Page, async_playwright

CDP_URL = os.environ.get("CDP_URL", "http://127.0.0.1:9222")
TARGET_FRAGMENT = os.environ.get("TARGET_FRAGMENT", "/katherine-ross")
STREAM_MATCH = os.environ.get(
    "STREAM_MATCH", f"stream_{TARGET_FRAGMENT.rstrip('/').rsplit('/', 1)[-1]}"
).lower()
OUTPUT_DIR = Path(os.environ.get("OUTPUT_DIR", "recordings/katherine-ross")).resolve()
HEARTBEAT_FILE = Path(
    os.environ.get("RECORDER_HEARTBEAT_FILE", "runtime/browser-recorder-heartbeat.json")
).resolve()
SEGMENT_SECONDS = int(os.environ.get("SEGMENT_SECONDS", "900"))
REFRESH_SECONDS = int(os.environ.get("REFRESH_SECONDS", "60"))
TARGET_URL = os.environ.get("TARGET_URL", f"https://ru18.bongacams.com{TARGET_FRAGMENT}")
TARGET_RECOVER_SECONDS = int(os.environ.get("TARGET_RECOVER_SECONDS", "30"))
MAX_GB = float(os.environ.get("MAX_GB", "5"))
MIN_FREE_GB = float(os.environ.get("MIN_FREE_GB", "5"))
# Show status is a standalone line under the model's name. Matching anywhere in
# the body let chat messages ("I can still do some private shows") flip a live
# public show to "private", so only whole lines count.
PRIVATE_MARKERS = ("В ПРИВАТНОМ ЧАТЕ", "IN PRIVATE CHAT", "PRIVATE CHAT", "PRIVATE SHOW")
OFFLINE_MARKERS = ("НЕТ НА МЕСТЕ", "OFFLINE")
PUBLIC_MARKERS = ("В ПУБЛИЧНОМ ЧАТЕ", "IN PUBLIC CHAT", "PUBLIC CHAT")
# Shown instead of the player once the anonymous viewing quota is used up. The
# page still says "public chat", but no HLS is ever requested, so nothing can
# be recorded until the persistent profile is signed in to a free account.
GUEST_LIMIT_MARKERS = (
    "ПРОСМОТРЕЛ ВСЁ ДОСТУПНОЕ ВИДЕО",
    "ПРЕВЫШЕН МАКСИМАЛЬНЫЙ ДНЕВНОЙ ЛИМИТ ПРОСМОТРА",
    "ПРОСМОТРЕЛ ВСЕ ДОСТУПНОЕ ВИДЕО",
    "WATCHED ALL AVAILABLE VIDEO",
)
# The Playwright node driver can die (it has run out of heap) while the CDP
# websocket to Chrome still looks connected. Every later call fails with one of
# these, and only a new process brings the driver back.
DRIVER_DEAD_MARKERS = (
    "Connection closed while reading from the driver",
    "pipe closed by peer",
)
PAGE_PROBE_SECONDS = int(os.environ.get("PAGE_PROBE_SECONDS", "30"))
# Recycle the whole process (and its node driver) while idle, well before the
# driver's heap can fill up.
RECYCLE_SECONDS = int(os.environ.get("RECORDER_RECYCLE_SECONDS", str(3 * 3600)))

ACTION_NONE = "none"
ACTION_REFRESH = "refresh"
ACTION_RECOVER = "recover"

PAGE_PUBLIC = "public"
PAGE_PRIVATE = "private"
PAGE_OFFLINE = "offline"
PAGE_GUEST_LIMIT = "guest_limit"
PAGE_UNKNOWN = "unknown"


class DriverDead(RuntimeError):
    """The Playwright driver is gone; the process must be restarted."""


def driver_dead(exc: BaseException) -> bool:
    text = str(exc)
    return any(marker in text for marker in DRIVER_DEAD_MARKERS)


def classify_page_text(body: str) -> str:
    """Name the show state the target page is displaying."""
    folded = " ".join(body.upper().split())
    lines = {" ".join(line.upper().split()) for line in body.splitlines()}
    if lines.intersection(OFFLINE_MARKERS):
        return PAGE_OFFLINE
    if lines.intersection(PRIVATE_MARKERS):
        return PAGE_PRIVATE
    if not lines.intersection(PUBLIC_MARKERS):
        return PAGE_UNKNOWN
    if any(marker in folded for marker in GUEST_LIMIT_MARKERS):
        return PAGE_GUEST_LIMIT
    return PAGE_PUBLIC


def log(message: str) -> None:
    print(f"{datetime.now():%Y-%m-%d %H:%M:%S} {message}", flush=True)


def redacted(url: str) -> str:
    p = urlsplit(url)
    return urlunsplit((p.scheme, p.netloc, p.path, "", ""))


def heartbeat(state: str, **extra: object) -> None:
    HEARTBEAT_FILE.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "updated_at": datetime.now().isoformat(timespec="seconds"),
        "epoch": time.time(),
        "state": state,
        **extra,
    }
    temporary = HEARTBEAT_FILE.with_suffix(".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2))
    temporary.replace(HEARTBEAT_FILE)



def plan_target_action(
    *,
    target_present: bool,
    recording: bool,
    now: float,
    last_refresh: float,
    missing_since: float | None,
    refresh_seconds: int = REFRESH_SECONDS,
    recover_seconds: int = TARGET_RECOVER_SECONDS,
) -> str:
    """Decide what to do with the target tab on this tick.

    A live recording is never disturbed: ffmpeg pulls the HLS URL directly and
    survives without the page. While idle the tab is replaced periodically to
    keep Chromium memory flat, and a tab that has been gone longer than the
    grace period is reopened -- the site sends the page back to its home URL
    once the show ends, which used to strand the monitor forever.
    """
    if recording:
        return ACTION_NONE
    if target_present:
        if now - last_refresh >= refresh_seconds:
            return ACTION_REFRESH
        return ACTION_NONE
    if missing_since is None:
        return ACTION_NONE
    if now - missing_since >= recover_seconds:
        return ACTION_RECOVER
    return ACTION_NONE


class Monitor:
    def __init__(self) -> None:
        self.browser: Browser | None = None
        self.context: BrowserContext | None = None
        self.proc: asyncio.subprocess.Process | None = None
        self.proc_url = ""
        self.last_public_video = 0.0
        self.last_refresh = 0.0
        self.target_missing_since: float | None = None
        self.last_recover = 0.0
        self.pages: set[Page] = set()
        self.hooked: set[Page] = set()
        self.tasks: set[asyncio.Task] = set()
        self.start_lock = asyncio.Lock()
        self.page_state = PAGE_UNKNOWN
        self.last_probe = 0.0

    def spawn(self, coro) -> None:
        """Run a background task and keep a reference so it is not collected."""
        task = asyncio.create_task(coro)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def target_page_state(self, page: Page) -> str:
        if TARGET_FRAGMENT.lower() not in page.url.lower():
            return PAGE_UNKNOWN
        try:
            body = (await page.locator("body").inner_text(timeout=3000))[:6000]
        except Exception as exc:
            if driver_dead(exc):
                raise DriverDead(str(exc)) from exc
            return PAGE_UNKNOWN
        return classify_page_text(body)

    async def target_page_public(self, page: Page) -> bool:
        return await self.target_page_state(page) == PAGE_PUBLIC

    def network_response(self, page: Page, params: dict) -> None:
        """Filter CDP responses synchronously; only HLS for the target matters.

        Raw CDP events are used instead of page.on("response"): the Playwright
        driver keeps every Response it reports alive for as long as the browser
        context lives, and the CDP default context never closes, so the driver
        ran out of heap after a few hours of tab refreshes.
        """
        response = params.get("response") or {}
        url = str(response.get("url", ""))
        mime = str(response.get("mimeType", "")).lower()
        if STREAM_MATCH not in url.lower():
            return
        if ".m3u8" not in url.lower() and "mpegurl" not in mime:
            return
        if int(response.get("status") or 0) >= 400:
            return
        self.spawn(self.media_seen(page, url))

    async def media_seen(self, page: Page, url: str) -> None:
        try:
            state = await self.target_page_state(page)
        except DriverDead:
            return
        if state != PAGE_PUBLIC:
            log(f"[skip] HLS ignored while target page is {state}: {redacted(url)}")
            return
        async with self.start_lock:
            if self.proc and self.proc.returncode is None:
                self.last_public_video = time.monotonic()
                return
            self.last_public_video = time.monotonic()
            await self.start_ffmpeg(page, url)

    @staticmethod
    def best_variant(url: str, request_headers: dict[str, str]) -> str:
        """Return the highest-bandwidth child of an HLS master, or the input URL."""
        try:
            request = urllib.request.Request(url, headers=request_headers)
            with urllib.request.urlopen(request, timeout=15) as response:
                text = response.read(2_000_000).decode("utf-8", errors="replace")
            lines = [line.strip() for line in text.splitlines() if line.strip()]
            choices: list[tuple[int, str]] = []
            for index, line in enumerate(lines[:-1]):
                if not line.startswith("#EXT-X-STREAM-INF:"):
                    continue
                attrs = line.partition(":")[2]
                bandwidth = 0
                for field in attrs.split(","):
                    if field.startswith("BANDWIDTH="):
                        bandwidth = int(field.partition("=")[2])
                child = lines[index + 1]
                if not child.startswith("#"):
                    choices.append((bandwidth, urljoin(url, child)))
            return max(choices, default=(0, url))[1]
        except Exception as exc:
            log(f"[hls] master parsing failed, using observed URL: {exc}")
            return url

    async def start_ffmpeg(self, page: Page, url: str) -> None:
        if self.proc and self.proc.returncode is None:
            if self.proc_url == url:
                return
            log("[rec] media URL changed; restarting ffmpeg")
            await self.stop_ffmpeg()

        assert self.context is not None
        OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        cookies = await self.context.cookies(url)
        cookie_header = "; ".join(f"{c['name']}={c['value']}" for c in cookies)
        user_agent = await page.evaluate("navigator.userAgent")
        request_headers = {"User-Agent": user_agent, "Referer": page.url}
        if cookie_header:
            request_headers["Cookie"] = cookie_header
        selected_url = await asyncio.to_thread(self.best_variant, url, request_headers)
        pattern = str(OUTPUT_DIR / "%Y-%m-%d_%H-%M-%S.ts")
        headers = f"Referer: {page.url}\r\n"
        if cookie_header:
            headers += f"Cookie: {cookie_header}\r\n"
        cmd = [
            "ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "warning",
            "-reconnect", "1", "-reconnect_streamed", "1",
            "-reconnect_delay_max", "10", "-rw_timeout", "20000000",
            "-user_agent", user_agent, "-headers", headers,
            "-i", selected_url, "-map", "0:v:0?", "-map", "0:a:0?", "-c", "copy",
            "-f", "segment", "-segment_time", str(SEGMENT_SECONDS),
            "-reset_timestamps", "1", "-strftime", "1",
            "-segment_format", "mpegts", pattern,
        ]
        log(f"[rec] starting public stream: {redacted(selected_url)}")
        self.proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE
        )
        self.proc_url = selected_url
        self.spawn(self.drain_ffmpeg(self.proc))

    async def drain_ffmpeg(self, proc: asyncio.subprocess.Process) -> None:
        assert proc.stderr is not None
        while line := await proc.stderr.readline():
            log(f"[ffmpeg] {line.decode(errors='replace').strip()}")
        rc = await proc.wait()
        log(f"[rec] ffmpeg ended (rc={rc})")
        if self.proc is proc:
            self.proc = None
            self.proc_url = ""

    async def stop_ffmpeg(self) -> None:
        proc = self.proc
        if not proc or proc.returncode is not None:
            return
        proc.send_signal(signal.SIGINT)
        try:
            await asyncio.wait_for(proc.wait(), 15)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()

    def attach_page(self, page: Page) -> None:
        if page in self.pages:
            return
        self.pages.add(page)
        page.on("close", lambda: self.forget_page(page))
        self.spawn(self.hook_network(page))
        if TARGET_FRAGMENT.lower() in page.url.lower():
            log(f"[page] watching {redacted(page.url)}")

    def forget_page(self, page: Page) -> None:
        self.pages.discard(page)
        self.hooked.discard(page)

    async def hook_network(self, page: Page) -> None:
        """Subscribe to the page's network responses through a raw CDP session."""
        if page in self.hooked or self.context is None:
            return
        self.hooked.add(page)
        try:
            session: CDPSession = await self.context.new_cdp_session(page)
            session.on("Network.responseReceived", lambda params: self.network_response(page, params))
            await session.send("Network.enable")
        except Exception as exc:
            self.hooked.discard(page)
            if not page.is_closed():
                log(f"[page] could not watch network: {exc}")

    async def scan_loaded_media(self, page: Page) -> None:
        """Pick up an HLS request the page made before our CDP hook was ready."""
        try:
            names = await asyncio.wait_for(
                page.evaluate(
                    "performance.getEntriesByType('resource').map(e => e.name)"
                    ".filter(n => n.includes('.m3u8'))"
                ),
                timeout=10,
            )
        except Exception as exc:
            if driver_dead(exc):
                raise DriverDead(str(exc)) from exc
            return
        matches = [name for name in names if STREAM_MATCH in name.lower()]
        if matches:
            await self.media_seen(page, matches[-1])

    async def probe_target(self, target: Page) -> None:
        """Record the page state, surface changes, and catch a missed stream start."""
        state = await self.target_page_state(target)
        if state != self.page_state:
            log(f"[page] target state: {self.page_state} -> {state}")
            if state == PAGE_GUEST_LIMIT:
                log(
                    "[page] guest viewing quota used up: the site shows no player, so "
                    "nothing can be recorded. Sign the browser profile in to a free "
                    "account (VNC on 127.0.0.1:5901)."
                )
        self.page_state = state
        if state == PAGE_PUBLIC:
            await self.scan_loaded_media(target)

    def find_target(self) -> Page | None:
        if self.context is None:
            return None
        return next(
            (p for p in self.context.pages if TARGET_FRAGMENT.lower() in p.url.lower()),
            None,
        )

    async def replace_target(self, target: Page) -> None:
        """Swap the target tab for a fresh one to keep Chromium memory flat."""
        replacement = None
        try:
            target_url = target.url
            replacement = await self.context.new_page()
            self.attach_page(replacement)
            # Hook before navigating so the player's first playlist is seen.
            await self.hook_network(replacement)
            await replacement.goto(target_url, wait_until="domcontentloaded", timeout=60_000)
            await target.close()
        except Exception as exc:
            if driver_dead(exc):
                raise DriverDead(str(exc)) from exc
            log(f"[page] replacement failed: {exc}")
            # Never leave two target tabs behind: keep the old one.
            if replacement is not None:
                try:
                    await asyncio.wait_for(replacement.close(), timeout=10)
                except Exception:
                    pass

    async def tick(self, now: float, free_bytes: float) -> str:
        """Run one supervision step and report the action taken."""
        target = self.find_target()
        recording = bool(self.proc and self.proc.returncode is None)
        if target is None:
            if self.target_missing_since is None:
                self.target_missing_since = now
        else:
            self.target_missing_since = None
        missing_for = 0.0 if self.target_missing_since is None else round(now - self.target_missing_since, 1)
        heartbeat(
            "recording" if recording else "watching",
            recording=recording,
            target_present=target is not None,
            target_missing_for=missing_for,
            page_state=self.page_state,
        )

        if free_bytes < MIN_FREE_GB * 1024**3:
            if recording:
                log("[guard] low disk space; stopping recording")
                await self.stop_ffmpeg()
            return ACTION_NONE

        # Back off between recovery attempts without resetting the outage clock
        # the healthcheck watches.
        gate = (
            None
            if self.target_missing_since is None
            else max(self.target_missing_since, self.last_recover)
        )
        action = plan_target_action(
            target_present=target is not None,
            recording=recording,
            now=now,
            last_refresh=self.last_refresh,
            missing_since=gate,
        )

        if recording:
            if target is not None and not await self.target_page_public(target):
                log("[rec] target left public show; stopping")
                await self.stop_ffmpeg()
        elif action == ACTION_REFRESH:
            self.last_refresh = now
            log("[page] replacing target tab while waiting for public show")
            await self.replace_target(target)
        elif action == ACTION_RECOVER:
            self.last_recover = now
            self.last_refresh = now
            await self.recover_target()
        elif target is not None and now - self.last_probe >= PAGE_PROBE_SECONDS:
            # The CDP hook only sees future responses; poll the page too so a
            # stream that began while we were not listening is still caught,
            # and so a blocked player is reported instead of silently waited on.
            self.last_probe = now
            await self.probe_target(target)
        return action

    async def prepare_tabs(self) -> None:
        """Bring the tabs into shape right after connecting to Chrome.

        The target tab comes first: pruning is what keeps memory flat, but it
        must never be the thing that ends the session.
        """
        if self.find_target() is None:
            await self.recover_target()
        else:
            await self.close_stray_tabs()

    async def close_stray_tabs(self) -> None:
        """Close restored home/preview tabs.

        They consume hundreds of MiB and have previously wedged the target
        renderer after boot. The very last tab is spared: Chromium quits once
        it closes and takes CDP down with it, leaving nobody able to reopen
        the page.
        """
        if self.context is None:
            return
        for page in list(self.context.pages):
            if page.url.startswith("http") and TARGET_FRAGMENT.lower() not in page.url.lower():
                if len(self.context.pages) <= 1:
                    return
                try:
                    await asyncio.wait_for(page.close(), timeout=10)
                except Exception as exc:
                    log(f"[page] could not close extra tab: {exc}")

    async def recover_target(self) -> bool:
        """Reopen the target page after the site navigated the tab away."""
        if self.context is None:
            return False
        log(f"[page] target tab missing; reopening {redacted(TARGET_URL)}")
        try:
            page = await self.context.new_page()
        except Exception as exc:
            if driver_dead(exc):
                raise DriverDead(str(exc)) from exc
            log(f"[page] could not open a tab: {exc}")
            return False
        self.attach_page(page)
        await self.hook_network(page)
        try:
            await page.goto(TARGET_URL, wait_until="domcontentloaded", timeout=60_000)
        except Exception as exc:
            if driver_dead(exc):
                raise DriverDead(str(exc)) from exc
            log(f"[page] target recovery failed: {exc}")
            self.forget_page(page)
            try:
                await asyncio.wait_for(page.close(), timeout=10)
            except Exception:
                pass
            return False
        await self.close_stray_tabs()
        return True

    @staticmethod
    def enforce_retention() -> None:
        files = sorted(OUTPUT_DIR.glob("*.ts"), key=lambda path: path.stat().st_mtime)
        settled = [path for path in files if time.time() - path.stat().st_mtime > 120]
        total = sum(path.stat().st_size for path in files)
        limit = MAX_GB * 1024**3
        minimum_free = MIN_FREE_GB * 1024**3
        removed = 0
        for path in settled:
            if total <= limit and shutil.disk_usage(OUTPUT_DIR).free >= minimum_free:
                break
            size = path.stat().st_size
            path.unlink(missing_ok=True)
            total -= size
            removed += 1
        if removed:
            log(f"[janitor] removed {removed} old segment(s)")

    async def run(self) -> None:
        OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        started = time.monotonic()
        async with async_playwright() as pw:
            while True:
                try:
                    self.browser = await pw.chromium.connect_over_cdp(CDP_URL)
                    if not self.browser.contexts:
                        raise RuntimeError("Chrome has no browser context")
                    self.context = self.browser.contexts[0]
                    for page in self.context.pages:
                        self.attach_page(page)
                    self.context.on("page", self.attach_page)
                    await self.prepare_tabs()
                    self.target_missing_since = None
                    self.last_recover = 0.0
                    log("[main] connected to persistent Chrome")
                    heartbeat("connected", recording=False)
                    while self.browser.is_connected():
                        await asyncio.sleep(5)
                        self.enforce_retention()
                        await self.tick(
                            time.monotonic(), shutil.disk_usage(OUTPUT_DIR).free
                        )
                        recording = bool(self.proc and self.proc.returncode is None)
                        if not recording and time.monotonic() - started >= RECYCLE_SECONDS:
                            log("[main] recycling idle recorder to reset the Playwright driver")
                            heartbeat("recycling", recording=False)
                            os._exit(0)
                    log("[main] Chrome disconnected")
                except asyncio.CancelledError:
                    raise
                except DriverDead as exc:
                    # The node driver cannot be revived in-process, and a new
                    # async_playwright() would inherit nothing useful. Let
                    # systemd (Restart=always) start a clean process.
                    log(f"[main] Playwright driver is dead; exiting for restart: {exc}")
                    heartbeat("driver_dead", error=str(exc)[:300])
                    await self.stop_ffmpeg()
                    os._exit(1)
                except Exception as exc:
                    log(f"[main] waiting for Chrome: {exc}")
                    heartbeat("waiting_for_chrome", error=str(exc)[:300])
                finally:
                    await self.stop_ffmpeg()
                    self.pages.clear()
                    self.hooked.clear()
                await asyncio.sleep(5)


async def amain() -> None:
    monitor = Monitor()
    await monitor.run()


if __name__ == "__main__":
    asyncio.run(amain())
