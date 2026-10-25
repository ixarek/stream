"""Fault detection rules of the independent supervisor."""

import stream_healthcheck as hc


def diagnose(**overrides):
    defaults = dict(
        session_active=True,
        recorder_active=True,
        heartbeat_age=5.0,
        target_present=True,
        target_missing_for=0.0,
        recorder_starting=False,
    )
    defaults.update(overrides)
    return hc.diagnose(**defaults)


def test_healthy_pipeline_reports_nothing():
    assert diagnose() == []


def test_dead_browser_session_is_reported():
    assert diagnose(session_active=False) == ["browser-session inactive"]


def test_dead_recorder_is_reported():
    assert diagnose(recorder_active=False) == ["browser-recorder inactive"]


def test_stale_heartbeat_is_reported():
    assert diagnose(heartbeat_age=600.0) == ["recorder heartbeat stale (600s)"]


def test_stale_heartbeat_with_unreachable_target_reports_both():
    assert diagnose(heartbeat_age=600.0, target_present=False) == [
        "recorder heartbeat stale (600s)",
        "target tab missing/unreachable",
    ]


def test_recorder_still_starting_is_not_blamed_for_a_missing_target():
    assert diagnose(heartbeat_age=600.0, target_present=False, recorder_starting=True) == [
        "recorder heartbeat stale (600s)"
    ]


def test_live_recorder_that_cannot_restore_its_tab_is_reported():
    """The stall that ran unnoticed for hours: heartbeat fresh, tab gone."""
    reasons = diagnose(target_present=False, target_missing_for=900.0)
    assert reasons == ["target tab missing for 900s"]


def test_brief_tab_outage_is_tolerated():
    assert diagnose(target_present=False, target_missing_for=45.0) == []


def test_missing_age_is_ignored_when_older_recorders_do_not_publish_it():
    assert diagnose(target_present=False, target_missing_for=None) == []


def test_repair_runs_when_a_fault_is_found_and_nothing_is_being_recorded():
    assert hc.should_repair(["browser-session inactive"], recording_healthy=False) is True


def test_repair_is_deferred_while_a_recording_is_healthy():
    assert hc.should_repair(["target tab missing for 900s"], recording_healthy=True) is False


def test_no_repair_without_faults():
    assert hc.should_repair([], recording_healthy=False) is False


def test_outage_age_is_read_from_the_heartbeat():
    assert hc.target_missing_for({"target_missing_for": 42.5}) == 42.5


def test_heartbeat_from_an_older_recorder_has_no_outage_age():
    assert hc.target_missing_for({"state": "watching", "recording": False}) is None


def test_malformed_outage_age_is_ignored():
    assert hc.target_missing_for({"target_missing_for": "soon"}) is None


def test_target_presence_is_read_from_the_heartbeat():
    assert hc.heartbeat_target_present({"target_present": False}) is False
    assert hc.heartbeat_target_present({"target_present": True}) is True


def test_target_presence_is_unknown_for_an_older_recorder():
    assert hc.heartbeat_target_present({"state": "watching"}) is None
