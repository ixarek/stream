"""One supervision tick: heartbeat contents plus the tab action taken."""

import json

import pytest

import browser_recorder as br
from fakes import FakeContext, FakePage

PLENTY = 500 * 1024**3
TARGET = "https://ru18.bongacams.com/katherine-ross"


class FakeProc:
    def __init__(self, returncode=None):
        self.returncode = returncode


@pytest.fixture
def heartbeat_file(tmp_path, monkeypatch):
    path = tmp_path / "heartbeat.json"
    monkeypatch.setattr(br, "HEARTBEAT_FILE", path)
    return path


def state(path):
    return json.loads(path.read_text())


@pytest.fixture
def monitor(monkeypatch):
    monkeypatch.setattr(br, "TARGET_URL", TARGET)
    return br.Monitor()


async def test_tick_reports_a_present_target_in_the_heartbeat(monitor, heartbeat_file):
    monitor.context = FakeContext([FakePage(TARGET)])

    await monitor.tick(now=1_000.0, free_bytes=PLENTY)

    assert state(heartbeat_file)["target_present"] is True
    assert state(heartbeat_file)["target_missing_for"] == 0.0
    assert state(heartbeat_file)["state"] == "watching"


async def test_missing_target_is_published_as_a_growing_age(monitor, heartbeat_file):
    monitor.context = FakeContext([FakePage("https://ru18.bongacams.com/")])

    await monitor.tick(now=1_000.0, free_bytes=PLENTY)
    assert state(heartbeat_file)["target_present"] is False
    assert state(heartbeat_file)["target_missing_for"] == 0.0

    await monitor.tick(now=1_020.0, free_bytes=PLENTY)
    assert state(heartbeat_file)["target_missing_for"] == 20.0


async def test_tab_is_reopened_once_the_grace_period_expires(monitor, heartbeat_file):
    context = FakeContext([FakePage("https://ru18.bongacams.com/")])
    monitor.context = context

    assert await monitor.tick(now=1_000.0, free_bytes=PLENTY) == br.ACTION_NONE
    assert await monitor.tick(now=1_040.0, free_bytes=PLENTY) == br.ACTION_RECOVER
    assert context.new_page_calls == 1


async def test_recovery_attempts_are_rate_limited_but_the_outage_keeps_ageing(
    monitor, heartbeat_file
):
    stray = FakePage("https://ru18.bongacams.com/")
    # Every reopen bounces back to the home page, as the live site does for an
    # offline model, so the recorder cannot heal itself.
    bounced = FakePage("about:blank", lands_on="https://ru18.bongacams.com/")
    context = FakeContext([stray], new_page=bounced)
    monitor.context = context

    await monitor.tick(now=1_000.0, free_bytes=PLENTY)
    await monitor.tick(now=1_040.0, free_bytes=PLENTY)
    assert context.new_page_calls == 1

    assert await monitor.tick(now=1_050.0, free_bytes=PLENTY) == br.ACTION_NONE
    assert context.new_page_calls == 1

    assert await monitor.tick(now=1_075.0, free_bytes=PLENTY) == br.ACTION_RECOVER
    assert context.new_page_calls == 2
    # The healthcheck relies on this number to spot a recorder that cannot heal.
    assert state(heartbeat_file)["target_missing_for"] == 75.0


async def test_returning_target_clears_the_outage(monitor, heartbeat_file):
    page = FakePage("https://ru18.bongacams.com/")
    monitor.context = FakeContext([page])

    await monitor.tick(now=1_000.0, free_bytes=PLENTY)
    page.url = TARGET
    await monitor.tick(now=1_030.0, free_bytes=PLENTY)

    assert state(heartbeat_file)["target_present"] is True
    assert state(heartbeat_file)["target_missing_for"] == 0.0


async def test_idle_target_tab_is_still_replaced_on_the_refresh_interval(monitor, heartbeat_file):
    old = FakePage(TARGET)
    context = FakeContext([old], new_page=FakePage("about:blank"))
    monitor.context = context

    # A fresh monitor has never refreshed, so the first tick replaces the tab.
    assert await monitor.tick(now=1_000.0, free_bytes=PLENTY) == br.ACTION_REFRESH
    assert old.closed is True
    assert await monitor.tick(now=1_030.0, free_bytes=PLENTY) == br.ACTION_NONE
    assert await monitor.tick(now=1_070.0, free_bytes=PLENTY) == br.ACTION_REFRESH
    assert context.new_page_calls == 2


async def test_low_disk_stops_recording_and_leaves_tabs_alone(monitor, heartbeat_file):
    context = FakeContext([FakePage("https://ru18.bongacams.com/")])
    monitor.context = context
    monitor.proc = FakeProc()
    stopped = []

    async def fake_stop():
        stopped.append(True)

    monitor.stop_ffmpeg = fake_stop

    assert await monitor.tick(now=2_000.0, free_bytes=1024) == br.ACTION_NONE
    assert stopped == [True]
    assert context.new_page_calls == 0
    assert state(heartbeat_file)["state"] == "recording"


async def test_recording_is_not_disturbed_by_a_missing_tab(monitor, heartbeat_file):
    context = FakeContext([FakePage("https://ru18.bongacams.com/")])
    monitor.context = context
    monitor.proc = FakeProc()

    await monitor.tick(now=1_000.0, free_bytes=PLENTY)
    assert await monitor.tick(now=1_100.0, free_bytes=PLENTY) == br.ACTION_NONE
    assert context.new_page_calls == 0
    assert state(heartbeat_file)["recording"] is True
