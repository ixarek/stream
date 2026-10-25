"""Stream-start detection: page states, CDP responses, missed starts, dead driver."""

import pytest

import browser_recorder as br
from fakes import FakeContext, FakePage

PLENTY = 500 * 1024**3
TARGET = "https://ru18.bongacams.com/katherine-ross"
HLS = "https://live-edge1-rn.bcvcdn.com/hls/stream_Katherine-Ross/playlist.m3u8"
PUBLIC = "Katherine-Ross\nВ ПУБЛИЧНОМ ЧАТЕ\nПрофиль"
# Verbatim layout of the live page once the anonymous quota is used up.
GUEST_LIMIT = (
    "Katherine-Ross\nВ ПУБЛИЧНОМ ЧАТЕ\nПрофиль\nТы просмотрел всё\n"
    "доступное видео для\nгостей!\nСоздай\n100% БЕСПЛАТНЫЙ АККАУНТ"
)
DEAD = RuntimeError("BrowserContext.new_page: Connection closed while reading from the driver")


@pytest.fixture(autouse=True)
def heartbeat_file(tmp_path, monkeypatch):
    monkeypatch.setattr(br, "HEARTBEAT_FILE", tmp_path / "heartbeat.json")


@pytest.fixture
def monitor():
    instance = br.Monitor()
    instance.started = []

    async def fake_start(page, url):
        instance.started.append(url)

    instance.start_ffmpeg = fake_start
    return instance


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (PUBLIC, br.PAGE_PUBLIC),
        (GUEST_LIMIT, br.PAGE_GUEST_LIMIT),
        ("Katherine-Ross\nВ ПРИВАТНОМ ЧАТЕ\nПрофиль", br.PAGE_PRIVATE),
        ("Katherine-Ross\nНЕТ НА МЕСТЕ\nПрофиль", br.PAGE_OFFLINE),
        # Chat text must not change the status line's verdict.
        (
            "Katherine-Ross\nВ ПУБЛИЧНОМ ЧАТЕ\nKatherine-Ross Guys I'm finishing up soon, "
            "but can still do some private shows) going offline later",
            br.PAGE_PUBLIC,
        ),
        (
            "Katherine-Ross\nВ ПУБЛИЧНОМ ЧАТЕ\nПревышен максимальный дневной лимит просмотра "
            "видео, доступный гостям.",
            br.PAGE_GUEST_LIMIT,
        ),
        ("Loading…", br.PAGE_UNKNOWN),
    ],
)
def test_page_text_is_classified(body, expected):
    assert br.classify_page_text(body) == expected


def test_driver_death_is_recognised_but_ordinary_failures_are_not():
    assert br.driver_dead(DEAD)
    assert not br.driver_dead(TimeoutError("Timeout 60000ms exceeded"))


async def drain(monitor):
    while monitor.tasks:
        await next(iter(monitor.tasks))


async def test_cdp_hls_response_starts_recording_on_a_public_page(monitor):
    page = FakePage(TARGET, body=PUBLIC)
    context = FakeContext([page])
    monitor.context = context
    await monitor.hook_network(page)

    context.sessions[id(page)].emit(
        "Network.responseReceived",
        {"response": {"url": HLS, "status": 200, "mimeType": "application/vnd.apple.mpegurl"}},
    )
    await drain(monitor)

    assert context.sessions[id(page)].sent == ["Network.enable"]
    assert monitor.started == [HLS]


async def test_unrelated_and_failed_responses_are_ignored_without_tasks(monitor):
    page = FakePage(TARGET, body=PUBLIC)
    monitor.network_response(page, {"response": {"url": "https://x/app.js", "status": 200}})
    monitor.network_response(page, {"response": {"url": HLS, "status": 403}})
    assert not monitor.tasks
    assert monitor.started == []


async def test_guest_limited_page_never_starts_recording(monitor):
    page = FakePage(TARGET, body=GUEST_LIMIT)
    monitor.network_response(page, {"response": {"url": HLS, "status": 200}})
    await drain(monitor)
    assert monitor.started == []


async def test_probe_catches_a_stream_that_started_before_the_hook(monitor):
    page = FakePage(TARGET, body=PUBLIC, media=["https://cdn/other.m3u8", HLS])
    monitor.context = FakeContext([page])
    monitor.last_refresh = 1_000.0  # not due for a tab refresh

    assert await monitor.tick(now=1_010.0, free_bytes=PLENTY) == br.ACTION_NONE

    assert monitor.started == [HLS]
    assert monitor.page_state == br.PAGE_PUBLIC


async def test_probe_publishes_the_guest_limit(monitor, capsys):
    page = FakePage(TARGET, body=GUEST_LIMIT, media=[HLS])
    monitor.context = FakeContext([page])
    monitor.last_refresh = 1_000.0

    await monitor.tick(now=1_010.0, free_bytes=PLENTY)
    await monitor.tick(now=1_015.0, free_bytes=PLENTY)

    assert monitor.started == []
    assert br.json.loads(br.HEARTBEAT_FILE.read_text())["page_state"] == br.PAGE_GUEST_LIMIT
    assert capsys.readouterr().out.count("guest viewing quota used up") == 1


async def test_probe_is_rate_limited(monitor):
    page = FakePage(TARGET, body=PUBLIC)
    monitor.context = FakeContext([page])
    monitor.last_refresh = 1_000.0

    await monitor.tick(now=1_010.0, free_bytes=PLENTY)
    page.media = [HLS]
    await monitor.tick(now=1_020.0, free_bytes=PLENTY)
    assert monitor.started == []
    await monitor.tick(now=1_045.0, free_bytes=PLENTY)
    assert monitor.started == [HLS]


async def test_dead_driver_during_refresh_is_escalated(monitor):
    context = FakeContext([FakePage(TARGET)])
    context.new_page_error = DEAD
    monitor.context = context

    with pytest.raises(br.DriverDead):
        await monitor.tick(now=1_000.0, free_bytes=PLENTY)


async def test_dead_driver_during_probe_is_escalated(monitor):
    monitor.context = FakeContext([FakePage(TARGET, error=DEAD)])
    monitor.last_refresh = 1_000.0

    with pytest.raises(br.DriverDead):
        await monitor.tick(now=1_010.0, free_bytes=PLENTY)


async def test_failed_refresh_leaves_a_single_target_tab(monitor):
    old = FakePage(TARGET)
    broken = FakePage("about:blank", goto_error=TimeoutError("Timeout 60000ms exceeded"))
    context = FakeContext([old], new_page=broken)
    monitor.context = context

    assert await monitor.tick(now=1_000.0, free_bytes=PLENTY) == br.ACTION_REFRESH

    assert old.closed is False
    assert broken.closed is True


async def test_guest_limit_during_recording_stops_ffmpeg(monitor):
    class Proc:
        returncode = None

    monitor.context = FakeContext([FakePage(TARGET, body=GUEST_LIMIT)])
    monitor.proc = Proc()
    stopped = []

    async def fake_stop():
        stopped.append(True)

    monitor.stop_ffmpeg = fake_stop
    await monitor.tick(now=1_000.0, free_bytes=PLENTY)
    assert stopped == [True]
