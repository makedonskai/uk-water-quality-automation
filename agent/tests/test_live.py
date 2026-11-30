"""
Offline tests for live mode: the EA response parser, the retry and errors.

httpx.get is replaced with a fake, so no request leaves the computer
(conftest.py also blocks the network as a safety net). The fake responses
are trimmed copies of real EA answers from 30 Nov 2026.

    ../.venv/bin/pytest tests/test_live.py -v      (run from agent/)
"""

import json
import pathlib
import subprocess
import sys
from datetime import datetime, timedelta, timezone

import httpx
import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import backend
import config
from config import FAKE_NOW

AGENT_DIR = pathlib.Path(__file__).parent.parent


# ── helpers ───────────────────────────────────────────────────
@pytest.fixture
def live(monkeypatch, tmp_path):
    """Live mode, alerts in a temp folder, no AUTO_CONFIRM from the shell."""
    monkeypatch.setattr(config, "DATA_SOURCE", "live")
    monkeypatch.setattr(backend, "ALERTS_DIR", tmp_path / "alerts")
    monkeypatch.delenv("AUTO_CONFIRM", raising=False)
    return tmp_path / "alerts"


def sid(query):
    return backend.find_station(query)["stations"][0]["station_id"]


def minutes_ago(n):
    """EA-style UTC timestamp n minutes before the real clock."""
    t = datetime.now(timezone.utc) - timedelta(minutes=n)
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def measure(unit, value=None, when=None, qualifier="Stage", reading="dict"):
    """One item of /id/stations/{code}/measures, as EA returns it."""
    if reading == "dict":
        latest = {"dateTime": when, "value": value}
    elif reading == "link":                       # seen for dead measures
        latest = "http://environment.data.gov.uk/flood-monitoring/data/readings/X/2021-08-17T11-45-00Z"
    else:
        latest = None
    return {"parameter": "level", "qualifier": qualifier, "unitName": unit,
            "latestReading": latest}


def answer(items=None, status=200, content=None):
    """Build an httpx.Response like the EA API would send."""
    request = httpx.Request("GET", "https://example.test/measures")
    if content is not None:
        return httpx.Response(status, content=content, request=request)
    return httpx.Response(status, json={"meta": {}, "items": items or []},
                          request=request)


def fake_get(monkeypatch, *replies):
    """Replace httpx.get: each call takes the next reply (Response or exception).
    Returns the list of called URLs, so tests can count attempts."""
    calls, queue = [], list(replies)

    def get(url, timeout):
        calls.append(url)
        reply = queue.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply
    monkeypatch.setattr(backend.httpx, "get", get)
    return calls


# Real shape of Kingston (3400TH): the first level measure is mAOD and empty.
# The real value was 4.59 m (normal under the 30.11.2026 thresholds);
# 5.50 is used so the status is critical (>= 5.43) and an alert is possible.
KINGSTON_ITEMS = [
    measure("mAOD", reading="null"),
    {"parameter": "flow", "qualifier": "", "unitName": "m3/s", "latestReading": None},
    measure("mASD", 5.50, minutes_ago(15)),
]

# Real shape of Walthamstow (5380TH): Stage and Downstream Stage, both mASD.
WALTHAMSTOW_ITEMS = [
    measure("mASD", 0.047, minutes_ago(15)),
    measure("mASD", -1.066, minutes_ago(15), qualifier="Downstream Stage"),
]


# ── parser: picks the right measure ───────────────────────────
def test_kingston_takes_masd_not_empty_maod(monkeypatch, live):
    calls = fake_get(monkeypatch, answer(KINGSTON_ITEMS))
    r = backend.get_latest_level(sid("Kingston"))
    assert calls == [f"{config.EA_BASE_URL}/id/stations/3400TH/measures"]
    assert r["level_m"] == 5.50
    assert 14 <= r["age_min"] <= 16
    assert r["status"] == "critical"          # 5.50 >= critical 5.43


def test_walthamstow_ignores_downstream_stage(monkeypatch, live):
    fake_get(monkeypatch, answer(WALTHAMSTOW_ITEMS))
    r = backend.get_latest_level(sid("Walthamstow"))
    assert r["level_m"] == 0.047 and r["status"] == "normal"


def test_old_live_reading_is_stale(monkeypatch, live):
    fake_get(monkeypatch, answer([measure("mASD", 4.59, minutes_ago(90))]))
    assert backend.get_latest_level(sid("Kingston"))["status"] == "stale"


# ── parser: no usable value -> unknown, never a crash ─────────
@pytest.mark.parametrize("items", [
    [measure("mASD", reading="null")],                           # latestReading null
    [measure("mASD", reading="link")],                           # latestReading is a URL
    [measure("mAOD", 4.609, minutes_ago(15))],                   # Sunbury: only mAOD
    [measure("mASD", [4.1, 4.2], minutes_ago(15))],              # value is not a number
    [measure("mASD", True, minutes_ago(15))],                    # bool is not a level
    [measure("mASD", 4.59, "yesterday")],                        # time is not ISO
    [],                                                          # no measures at all
])
def test_no_usable_reading_is_unknown(monkeypatch, live, items):
    fake_get(monkeypatch, answer(items))
    r = backend.dispatch("get_latest_level", {"station_id": sid("Kingston")})
    assert "error" not in r
    assert r["level_m"] is None and r["measured_at"] is None and r["age_min"] is None
    assert r["status"] == "unknown"


# ── errors: the agent gets ea_unavailable, not a crash ────────
TIMEOUT = httpx.ReadTimeout("timed out")


@pytest.mark.parametrize("replies", [
    [TIMEOUT, TIMEOUT],                                          # timeout twice
    [httpx.ConnectError("no route"), httpx.ConnectError("no route")],
    [answer(status=500), answer(status=500)],                    # server error twice
    [answer(content=b"<html>oops</html>")],                      # broken JSON
    [answer(content=b'["not", "a", "dict"]')],                   # JSON, wrong shape
    [answer(content=b'{"meta": {}}')],                           # no "items"
])
def test_ea_errors_become_ea_unavailable(monkeypatch, live, replies):
    fake_get(monkeypatch, *replies)
    r = backend.dispatch("get_latest_level", {"station_id": sid("Kingston")})
    assert r["error"] == "ea_unavailable"
    assert "no fresh reading" in r["hint"]


def test_send_alert_when_ea_down_sends_nothing(monkeypatch, live):
    monkeypatch.setenv("AUTO_CONFIRM", "y")
    fake_get(monkeypatch, TIMEOUT, TIMEOUT)
    r = backend.dispatch("send_alert", {"station_id": sid("Kingston"), "reason": "x"})
    assert r["error"] == "ea_unavailable"
    assert not live.exists()


# ── retry: 2 attempts in total ────────────────────────────────
def test_retry_after_timeout_succeeds(monkeypatch, live):
    calls = fake_get(monkeypatch, TIMEOUT, answer(KINGSTON_ITEMS))
    r = backend.dispatch("get_latest_level", {"station_id": sid("Kingston")})
    assert len(calls) == 2
    assert r["level_m"] == 5.50


def test_two_timeouts_stop_after_two_attempts(monkeypatch, live):
    calls = fake_get(monkeypatch, TIMEOUT, TIMEOUT, answer(KINGSTON_ITEMS))
    r = backend.dispatch("get_latest_level", {"station_id": sid("Kingston")})
    assert len(calls) == 2                     # the third reply is never asked for
    assert r["error"] == "ea_unavailable"


def test_broken_json_is_not_retried(monkeypatch, live):
    calls = fake_get(monkeypatch, answer(content=b"oops"), answer(KINGSTON_ITEMS))
    r = backend.dispatch("get_latest_level", {"station_id": sid("Kingston")})
    assert len(calls) == 1 and r["error"] == "ea_unavailable"


# ── clock and alert folders per data source ───────────────────
def test_now_live_is_real_utc(live):
    now = backend._now()
    assert now.tzinfo is not None
    assert abs((datetime.now(timezone.utc) - now).total_seconds()) < 5


def test_now_fake_is_fixed():
    assert backend._now() == FAKE_NOW


def test_live_alert_goes_to_live_folder(monkeypatch, live):
    monkeypatch.setenv("AUTO_CONFIRM", "y")
    fake_get(monkeypatch, answer(KINGSTON_ITEMS), answer(KINGSTON_ITEMS))
    r = backend.send_alert(sid("Kingston"), "critical")
    assert r["status"] == "sent"
    files = list(live.rglob("*.json"))
    assert [f.parent.name for f in files] == ["live"]
    assert json.loads(files[0].read_text(encoding="utf-8"))["level_m"] == 5.50


def test_fake_alert_goes_to_fake_folder(monkeypatch, tmp_path):
    monkeypatch.setattr(backend, "ALERTS_DIR", tmp_path / "alerts")
    monkeypatch.setenv("AUTO_CONFIRM", "y")
    r = backend.send_alert(sid("Merton"), "critical")
    assert r["status"] == "sent"
    assert (tmp_path / "alerts" / "fake" / r["alert_file"]).exists()


# ── safety nets ───────────────────────────────────────────────
def test_conftest_forces_fake_and_blocks_network():
    import socket
    assert config.DATA_SOURCE == "fake"
    with pytest.raises(RuntimeError, match="network blocked"):
        socket.create_connection(("environment.data.gov.uk", 443))


def test_config_rejects_unknown_data_source():
    """A typo in .env must stop the program, not silently pick a mode.
    Run in a separate Python so this test's module state stays clean."""
    env = {"DATA_SOURCE": "Live2", "PATH": "/usr/bin:/bin"}
    p = subprocess.run([sys.executable, "-c", "import config"], cwd=AGENT_DIR,
                       env=env, capture_output=True, text=True)
    assert p.returncode != 0
    assert "DATA_SOURCE must be 'live' or 'fake'" in p.stderr
