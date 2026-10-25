"""Tab housekeeping on connect: pruning must never leave Chromium tabless.

Chromium quits when its last tab closes, taking CDP with it, so the janitor
that keeps memory flat may only run once a target tab exists.
"""

import pytest

import browser_recorder as br
from fakes import FakeContext, FakePage

TARGET = "https://ru18.bongacams.com/katherine-ross"
HOME = "https://ru18.bongacams.com/"


@pytest.fixture
def monitor(monkeypatch):
    monkeypatch.setattr(br, "TARGET_URL", TARGET)
    return br.Monitor()


async def test_stray_tabs_survive_while_no_target_tab_exists(monitor):
    stray = FakePage(HOME)
    monitor.context = FakeContext([stray])

    await monitor.close_stray_tabs()

    assert stray.closed is False


async def test_stray_tabs_are_pruned_once_a_target_tab_is_there(monitor):
    stray = FakePage(HOME)
    target = FakePage(TARGET)
    monitor.context = FakeContext([stray, target])

    await monitor.close_stray_tabs()

    assert stray.closed is True
    assert target.closed is False


async def test_connect_opens_the_target_before_pruning_leftovers(monitor):
    stray = FakePage(HOME)
    context = FakeContext([stray], new_page=FakePage("about:blank"))
    monitor.context = context

    await monitor.prepare_tabs()

    assert context.new_page_calls == 1
    assert stray.closed is True


async def test_connect_only_prunes_when_the_target_is_already_open(monitor):
    stray = FakePage(HOME)
    context = FakeContext([stray, FakePage(TARGET)])
    monitor.context = context

    await monitor.prepare_tabs()

    assert context.new_page_calls == 0
    assert stray.closed is True


async def test_failed_recoveries_do_not_pile_up_tabs(monitor):
    """Only the very last tab is untouchable; the rest still get pruned.

    A bounced recovery leaves another home tab behind, and that must not grow
    without bound while the model is offline.
    """
    strays = [FakePage(HOME), FakePage(HOME), FakePage(HOME)]
    monitor.context = FakeContext(strays)

    await monitor.close_stray_tabs()

    assert [page.closed for page in strays].count(False) == 1
