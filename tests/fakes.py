"""Minimal stand-ins for the Playwright objects the monitor touches."""


class FakePage:
    def __init__(
        self,
        url: str,
        *,
        goto_error: Exception | None = None,
        lands_on: str | None = None,
        body: str = "",
        media: list[str] | None = None,
        error: Exception | None = None,
    ):
        self.url = url
        self.body = body
        # Resource URLs the page reports through the Performance API.
        self.media = list(media or [])
        # Raised by every DOM query, e.g. a dead Playwright driver.
        self.error = error
        self.closed = False
        self.goto_calls: list[tuple[str, dict]] = []
        self.goto_error = goto_error
        # Where navigation actually ends up; the live site bounces an offline
        # model's page back to its home URL.
        self.lands_on = lands_on
        self.handlers: dict[str, list] = {}

    def on(self, event: str, handler) -> None:
        self.handlers.setdefault(event, []).append(handler)

    async def goto(self, url: str, **kwargs):
        self.goto_calls.append((url, kwargs))
        if self.goto_error is not None:
            raise self.goto_error
        self.url = self.lands_on or url

    async def close(self) -> None:
        self.closed = True

    def is_closed(self) -> bool:
        return self.closed

    def locator(self, selector: str) -> "FakeLocator":
        return FakeLocator(self)

    async def evaluate(self, expression: str):
        if self.error is not None:
            raise self.error
        return list(self.media)


class FakeLocator:
    def __init__(self, page: FakePage):
        self.page = page

    async def inner_text(self, **kwargs) -> str:
        if self.page.error is not None:
            raise self.page.error
        return self.page.body


class FakeCDPSession:
    def __init__(self, page: FakePage):
        self.page = page
        self.handlers: dict[str, list] = {}
        self.sent: list[str] = []

    def on(self, event: str, handler) -> None:
        self.handlers.setdefault(event, []).append(handler)

    async def send(self, method: str, params: dict | None = None):
        self.sent.append(method)
        return {}

    def emit(self, event: str, params: dict) -> None:
        for handler in self.handlers.get(event, []):
            handler(params)


class FakeContext:
    def __init__(self, pages: list[FakePage], *, new_page: FakePage | None = None):
        self._pages = list(pages)
        self._new_page = new_page
        self.new_page_calls = 0
        self.new_page_error: Exception | None = None
        self.sessions: dict[int, FakeCDPSession] = {}

    @property
    def pages(self) -> list[FakePage]:
        return [page for page in self._pages if not page.closed]

    def on(self, event: str, handler) -> None:
        pass

    async def new_cdp_session(self, page: FakePage) -> FakeCDPSession:
        session = FakeCDPSession(page)
        self.sessions[id(page)] = session
        return session

    async def new_page(self) -> FakePage:
        self.new_page_calls += 1
        if self.new_page_error is not None:
            raise self.new_page_error
        page = self._new_page or FakePage("about:blank")
        self._pages.append(page)
        return page
