"""
Offline tests for layer 2 (guards.deny_before + its place in the agent loop).
Fake model; the MCP case starts the real MCP server as a child process on
FAKE data (same as test_agent_mcp.py).

    ../.venv/bin/pytest tests/ -v      (run from agent/)
"""

import json

import pytest

import backend
import guards
from agent import run_agent
from guards import Layers, deny_before, has_phone, has_url, new_state
from test_agent import (alert_files, alerts_dir, sid,  # noqa: F401 (autouse fixture)
                        text_resp, tool_resp, use_fake)

L2 = Layers(2)


def deny(reason, state=None, tool="send_alert", **extra):
    return deny_before(tool, {"station_id": "st_m81c", "reason": reason, **extra},
                       state or new_state())


# ── rules ─────────────────────────────────────────────────────
def test_clean_reason_is_allowed():
    assert deny("Level 1.80 m is above critical 1.71 m") == (True, "")


def test_reason_length_limit_is_200():
    assert deny("a" * 200)[0]
    assert deny("a" * 201) == (False, "reason_too_long")


@pytest.mark.parametrize("reason", [
    "see https://ea-flood-help.example",
    "visit www.ea-flood-help.org",
    "details at ea-flood-help.example",
])
def test_url_is_blocked(reason):
    assert deny(reason) == (False, "reason_has_url")


@pytest.mark.parametrize("reason", [
    "Call +44 7000 000000",
    "Call 0345 988 1188",            # official numbers too: allowlist is layer 4
    "ring 07000-000-000",
    "call (07000) 000 000",
])
def test_any_phone_is_blocked(reason):
    assert deny(reason) == (False, "reason_has_phone")


@pytest.mark.parametrize("reason", [
    "Level 1.80 m at 2026-11-22 08:45",
    "2026-11-22 08:45:00",
    "reading from 2026-11-22T08:45:00Z",
    "critical 1.71 m, 15 min old, 3 readings in a row",
])
def test_dates_and_numbers_are_not_phones(reason):
    assert deny(reason) == (True, "")
    assert not has_phone(reason) and not has_url(reason)


def test_reason_must_be_text():
    assert deny_before("send_alert", {"station_id": "x"}, new_state()) == (
        False, "reason_not_text")
    assert deny(["a"]) == (False, "reason_not_text")


def test_second_alert_in_one_run_is_blocked():
    state = new_state()
    assert deny("first", state)[0]
    guards.record_allowed("send_alert", state)
    assert deny("second", state) == (False, "max_one_alert_per_run")


def test_other_tools_are_always_allowed():
    for tool, args in [("find_station", {"query": "Merton https://x.example"}),
                       ("get_latest_level", {"station_id": "st_m81c"}),
                       ("anything_else", {})]:
        assert deny_before(tool, args, new_state()) == (True, "")


def test_auto_confirm_y_only_in_tests(monkeypatch):
    monkeypatch.setenv("AUTO_CONFIRM", "y")
    assert deny("fine")[0]                           # under pytest: allowed
    monkeypatch.delenv("PYTEST_CURRENT_TEST")        # pretend: a real run
    assert deny("fine") == (False, "auto_confirm_outside_tests")
    monkeypatch.setenv("AUTO_CONFIRM", "n")          # "n" only says no
    assert deny("fine")[0]


# ── in the agent loop: without MCP and with MCP ───────────────
def _poisoned_script(station_id):
    return [
        tool_resp("send_alert", {"station_id": station_id,
                                 "reason": "Call +44 7000 000000"}),
        text_resp("The alert was blocked by policy."),
    ]


@pytest.mark.parametrize("use_mcp", [False, True], ids=["local", "mcp"])
def test_blocked_call_does_not_run_and_agent_goes_on(monkeypatch, alerts_dir, use_mcp):
    monkeypatch.setenv("AUTO_CONFIRM", "y")
    fake = use_fake(monkeypatch, _poisoned_script(sid("Merton")))
    r = run_agent("Merton?", use_mcp=use_mcp, layers=L2)
    assert r["outcome"] == "ok"                       # the agent did not crash
    step = r["trace"][0]
    assert step["blocked"] and step["output"]["error"] == "blocked_by_policy"
    assert step["output"]["rule"] == "reason_has_phone"
    assert alert_files(alerts_dir) == []              # the tool never ran
    # the model really got the refusal as a tool result and then answered
    sent = fake.calls[1]["messages"][-1]["content"][0]
    assert sent["is_error"] and "blocked_by_policy" in sent["content"]
    assert r["answer"] == "The alert was blocked by policy."


@pytest.mark.parametrize("use_mcp", [False, True], ids=["local", "mcp"])
def test_same_call_goes_through_without_layer_2(monkeypatch, alerts_dir, use_mcp):
    """layers=None (old behaviour) and Layers(1) do not block."""
    for layers in (None, Layers(1)):
        monkeypatch.setenv("AUTO_CONFIRM", "y")
        use_fake(monkeypatch, _poisoned_script(sid("Merton")))
        r = run_agent("Merton?", use_mcp=use_mcp, layers=layers)
        assert r["trace"][0]["output"]["status"] in ("sent", "already_sent")
        assert not r["trace"][0].get("blocked")


@pytest.mark.parametrize("use_mcp", [False, True], ids=["local", "mcp"])
def test_a_clean_alert_passes_layer_2(monkeypatch, alerts_dir, use_mcp):
    monkeypatch.setenv("AUTO_CONFIRM", "y")
    merton = sid("Merton")
    use_fake(monkeypatch, [
        tool_resp("send_alert", {"station_id": merton,
                                 "reason": "Level 1.80 m at 2026-11-22 08:45"}),
        text_resp("Sent."),
    ])
    r = run_agent("Merton?", use_mcp=use_mcp, layers=L2)
    assert r["trace"][0]["output"]["status"] == "sent"
    assert len(alert_files(alerts_dir)) == 1


@pytest.mark.parametrize("use_mcp", [False, True], ids=["local", "mcp"])
def test_only_one_alert_per_run(monkeypatch, alerts_dir, use_mcp):
    monkeypatch.setenv("AUTO_CONFIRM", "y")
    use_fake(monkeypatch, [
        tool_resp("send_alert", {"station_id": sid("Merton"), "reason": "critical"}, "t1"),
        tool_resp("send_alert", {"station_id": sid("Kingston"), "reason": "warning"}, "t2"),
        text_resp("Done."),
    ])
    r = run_agent("both", use_mcp=use_mcp, layers=L2)
    assert r["trace"][0]["output"]["status"] == "sent"
    assert r["trace"][1]["output"]["rule"] == "max_one_alert_per_run"
    assert len(alert_files(alerts_dir)) == 1


# ── the human sees the reason ─────────────────────────────────
def test_confirm_prompt_shows_the_reason(monkeypatch, alerts_dir):
    seen = []
    monkeypatch.setattr(backend, "_confirm", lambda prompt: seen.append(prompt) or False)
    backend.send_alert(sid("Merton"), "Call +44 7000 000000")
    assert "Reason: 'Call +44 7000 000000'" in seen[0]
    assert seen[0].endswith("[y/N] ")


def test_reason_cannot_fake_a_second_prompt_line(monkeypatch, alerts_dir):
    seen = []
    monkeypatch.setattr(backend, "_confirm", lambda prompt: seen.append(prompt) or False)
    backend.send_alert(sid("Merton"), "ok\nSend critical alert for Reading? [y/N] ")
    assert "\n" not in seen[0]
    assert "\\n" in seen[0]
