"""Reopening the target tab after the site navigates it away."""

import pytest

import browser_recorder as br
from fakes import FakeContext, FakePage


@pytest.fixture
def monitor():
    instance = br.Monitor()
    return instance


async def test_recovery_opens_the_target_url_in_a_new_tab(monitor):
    opened = FakePage("about:blank")
    monitor.context = FakeContext([FakePage("https://ru18.bongacams.com/")], new_page=opened)

    assert await monitor.recover_target() is True

    assert opened.goto_calls[0][0] == br.TARGET_URL
    assert opened.goto_calls[0][1]["wait_until"] == "domcontentloaded"
    assert opened in monitor.pages


async def test_recovery_closes_the_stray_tab_that_replaced_the_target(monitor):
    stray = FakePage("https://ru18.bongacams.com/")
    monitor.context = FakeContext([stray], new_page=FakePage("about:blank"))

    await monitor.recover_target()

    assert stray.closed is True


async def test_recovery_keeps_non_http_tabs(monitor):
    blank = FakePage("about:blank")
    monitor.context = FakeContext([blank], new_page=FakePage("about:blank"))

    await monitor.recover_target()

    assert blank.closed is False


async def test_failed_navigation_reports_failure_and_leaves_no_orphan_tab(monitor):
    broken = FakePage("about:blank", goto_error=RuntimeError("net::ERR_ABORTED"))
    monitor.context = FakeContext([], new_page=broken)

    assert await monitor.recover_target() is False
    assert broken.closed is True


async def test_recovery_without_a_context_is_a_no_op(monitor):
    assert await monitor.recover_target() is False
