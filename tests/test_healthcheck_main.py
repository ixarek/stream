"""End-to-end pass of the supervisor over a faked pipeline state."""

import json

import pytest

import stream_healthcheck as hc


@pytest.fixture
def pipeline(tmp_path, monkeypatch):
    """A pipeline where every service is up and nothing is being recorded."""
    heartbeat = tmp_path / "browser-recorder-heartbeat.json"
    uploader = tmp_path / "yadisk-uploader.json"
    uploader.write_text(json.dumps({"state": "idle"}))
    monkeypatch.setattr(hc, "RUNTIME", tmp_path)
    monkeypatch.setattr(hc, "RECORDER_HEARTBEAT", heartbeat)
    monkeypatch.setattr(hc, "UPLOADER_STATUS", uploader)
    monkeypatch.setattr(hc, "STATUS", tmp_path / "stream-healthcheck.json")
    monkeypatch.setattr(hc, "active", lambda service: True)
    monkeypatch.setattr(hc, "recording_healthy", lambda: False)
    monkeypatch.setattr(hc, "cdp_has_target", lambda: True)

    repairs: list[str] = []
    monkeypatch.setattr(hc, "restart_pipeline", lambda reason: repairs.append(reason))
    monkeypatch.setattr(hc, "run", lambda *args, **kwargs: pytest.fail(f"unexpected run{args}"))

    def write(state):
        heartbeat.write_text(json.dumps(state))

    return type("Pipeline", (), {"write": staticmethod(write), "repairs": repairs, "dir": tmp_path})


def status(pipeline):
    return json.loads((pipeline.dir / "stream-healthcheck.json").read_text())


def test_watching_with_its_tab_is_healthy(pipeline):
    pipeline.write({"state": "watching", "recording": False, "target_present": True,
                    "target_missing_for": 0.0})

    assert hc.main() == 0

    assert pipeline.repairs == []
    assert status(pipeline)["healthy"] is True


def test_a_short_tab_outage_does_not_trigger_a_repair(pipeline):
    pipeline.write({"state": "watching", "recording": False, "target_present": False,
                    "target_missing_for": 60.0})

    hc.main()

    assert pipeline.repairs == []
    assert status(pipeline)["healthy"] is True


def test_a_wedged_recorder_gets_the_browser_restarted(pipeline):
    pipeline.write({"state": "watching", "recording": False, "target_present": False,
                    "target_missing_for": 9000.0})

    hc.main()

    assert pipeline.repairs == ["target tab missing for 9000s"]
    assert status(pipeline)["healthy"] is False
    assert status(pipeline)["target_missing_for"] == 9000.0


def test_a_wedged_recorder_is_left_alone_while_recording(pipeline, monkeypatch):
    monkeypatch.setattr(hc, "recording_healthy", lambda: True)
    pipeline.write({"state": "recording", "recording": True, "target_present": False,
                    "target_missing_for": 9000.0})

    hc.main()

    assert pipeline.repairs == []
    assert status(pipeline)["healthy"] is False


def test_an_older_recorder_without_the_new_fields_falls_back_to_cdp(pipeline, monkeypatch):
    monkeypatch.setattr(hc, "cdp_has_target", lambda: False)
    pipeline.write({"state": "watching", "recording": False})

    hc.main()

    # Fresh heartbeat, no outage age to go by: unchanged tolerant behaviour.
    assert pipeline.repairs == []
