import importlib.util
import json
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location(
    "krw_resume", Path(__file__).resolve().parents[1] / "deploy/vps/krw_resume.py")
krw = importlib.util.module_from_spec(spec)
spec.loader.exec_module(krw)


@pytest.mark.parametrize("prior,current,expected", [
    ("RUNNING", "STOPPED", 1), ("PAUSED", "STOPPED", 0),
    ("STOPPED", "STOPPED", 0), ("RUNNING", "STOPPED RUNNING STOPPED", 0),
    ("", "STOPPED", 0), ("RUNNING", "", 0),
])
def test_restart_once(tmp_path, monkeypatch, prior, current, expected):
    marker = tmp_path / "boot"
    marker.write_text("id old")
    monkeypatch.setattr(krw, "MARK", marker)
    calls = []

    def docker(*args, logs=False):
        if args[0] == "inspect":
            return "id new"
        if logs:
            seq = prior if "--until" in args else current
            return "\n".join("freqtrade.worker - INFO - Changing state from STOPPED to: "+s
                             for s in seq.split())
        if args[-1] in ("read", "resume"):
            calls.append(args[-1])
            return "stopped"
        return json.dumps(dict(observed_at=krw.time.time(), complete=True, breaker_complete=True,
                               breaker_triggered=False, triggered=False, pending_halts=[]))

    monkeypatch.setattr(krw, "docker", docker)
    krw.main()
    krw.main()
    assert calls.count("resume") == expected
    assert marker.read_text() == "id new"


def test_breaker():
    health = dict(observed_at=100, complete=True, breaker_complete=True, breaker_triggered=False)
    peak = dict(triggered=False, pending_halts=[])
    assert krw.healthy(health, peak, 101)
    assert not krw.healthy(health, peak, 250)
    assert not krw.healthy(health, dict(peak, triggered=True), 101)
    assert not krw.healthy(health, dict(peak, pending_halts=["krw"]), 101)
    assert not krw.healthy(dict(health, breaker_complete=False), peak, 101)
