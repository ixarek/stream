"""Decisions the recorder makes about the target tab while it waits for a show."""

import browser_recorder as br


def plan(**overrides):
    defaults = dict(
        target_present=True,
        recording=False,
        now=1_000.0,
        last_refresh=1_000.0,
        missing_since=None,
        refresh_seconds=60,
        recover_seconds=30,
    )
    defaults.update(overrides)
    return br.plan_target_action(**defaults)


def test_idle_between_refreshes_does_nothing():
    assert plan(now=1_030.0, last_refresh=1_000.0) == br.ACTION_NONE


def test_present_target_is_replaced_once_refresh_interval_elapsed():
    assert plan(now=1_060.0, last_refresh=1_000.0) == br.ACTION_REFRESH


def test_active_recording_is_never_interrupted_by_tab_churn():
    assert plan(recording=True, now=9_999.0, last_refresh=1_000.0) == br.ACTION_NONE


def test_recording_without_a_target_tab_is_left_alone():
    assert plan(recording=True, target_present=False, missing_since=1_000.0, now=9_999.0) == br.ACTION_NONE


def test_freshly_missing_target_is_given_a_grace_period():
    assert plan(target_present=False, missing_since=1_000.0, now=1_020.0) == br.ACTION_NONE


def test_target_missing_past_the_grace_period_is_recovered():
    assert plan(target_present=False, missing_since=1_000.0, now=1_030.0) == br.ACTION_RECOVER


def test_target_missing_without_a_recorded_start_waits_for_the_next_tick():
    assert plan(target_present=False, missing_since=None, now=1_000.0) == br.ACTION_NONE
