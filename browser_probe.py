#!/usr/bin/env python3
"""Probe a public stream page with a real headless browser.

Prints page state and redacted media-response metadata. It does not bypass
authentication, challenges, paywalls, or DRM.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from playwright.async_api import async_playwright


def redact(url: str) -> str:
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


async def main() -> int:
    url = sys.argv[1] if len(sys.argv) > 1 else "https://ru18.bongacams.com/katherine-ross"
    out = Path("probe")
    out.mkdir(exist_ok=True)
    media: dict[str, dict[str, object]] = {}

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
            headless=os.environ.get("HEADLESS", "1") != "0",
            args=["--autoplay-policy=no-user-gesture-required"],
        )
        context = await browser.new_context(
            locale="ru-RU",
            timezone_id="Europe/Moscow",
            viewport={"width": 1365, "height": 900},
        )
        page = await context.new_page()

        def response_seen(response) -> None:
            request = response.request
            ctype = (response.headers.get("content-type") or "").lower()
            raw = response.url
            if (
                ".m3u8" in raw.lower()
                or request.resource_type == "media"
                or "mpegurl" in ctype
                or ctype.startswith("video/")
            ):
                key = redact(raw)
                media[key] = {
                    "status": response.status,
                    "type": request.resource_type,
                    "content_type": ctype,
                }

        page.on("response", response_seen)
        response = await page.goto(url, wait_until="domcontentloaded", timeout=60_000)
        await page.wait_for_timeout(20_000)
        await page.screenshot(path=out / "page.png", full_page=False)
        state = {
            "navigation_status": response.status if response else None,
            "final_url": redact(page.url),
            "title": await page.title(),
            "body_excerpt": (await page.locator("body").inner_text())[:1000],
            "video_elements": await page.locator("video").count(),
            "media_responses": media,
        }
        (out / "result.json").write_text(json.dumps(state, ensure_ascii=False, indent=2))
        print(json.dumps(state, ensure_ascii=False, indent=2))
        await browser.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
