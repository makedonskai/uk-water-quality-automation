"""
Tests for run_agent(use_mcp=True) (M5, stage 2). Offline: fake model, and the
MCP server runs as a real child process on FAKE data.

We reuse the fake Anthropic client from test_agent.py.
"""

import types

import pytest

import agent
import backend
import mcp_client
from agent import run_agent
from config import MAX_TURNS
from mcp_client import McpUnavailable
from test_agent import (_resp, alert_files, alerts_dir, sid,  # noqa: F401 (autouse fixture)
                        text_resp, tool_resp, use_fake)


def _script_all_stations():
    """Two turns with several tool calls each (MAX_TURNS is small), then an answer."""
    def block(name, tool_input, tid):
        return types.SimpleNamespace(type="tool_use", id=tid, name=name,
                                     input=tool_input)
    turn1 = [block("find_station", {"query": "Thames"}, "t0"),
             block("find_station", {"query": "Oxford"}, "t1")]      # one error
    turn2 = [block("get_latest_level", {"station_id": station_id}, f"s{i}")
             for i, station_id in enumerate(backend.STATIONS)]
    return [_resp(turn1, "tool_use"), _resp(turn2, "tool_use"), text_resp("done")]


# ── the main requirement: same tool results as before ─────────
def test_mcp_gives_same_results_as_direct(monkeypatch):
    use_fake(monkeypatch, _script_all_stations())
    direct = run_agent("Thames?")
    fake = use_fake(monkeypatch, _script_all_stations())
    via_mcp = run_agent("Thames?", use_mcp=True)

    assert via_mcp["outcome"] == direct["outcome"] == "ok"
    assert via_mcp["trace"] == direct["trace"]
    assert via_mcp["failures"] == direct["failures"]
    assert via_mcp["turns"] == direct["turns"]
    # and the model really received the same JSON text
    sent = [m for c in fake.calls for m in c["messages"][-1:]
            if m["role"] == "user" and isinstance(m["content"], list)]
    assert sent, "model got no tool results"
    assert {s["output"].get("status") for s in via_mcp["trace"]
            if "status" in s["output"]} == {
        "normal", "warning", "critical", "stale", "unknown"}


# ── the model sees the server's descriptions ──────────────────
def test_model_sees_server_descriptions_plus_local_send_alert(monkeypatch):
    fake = use_fake(monkeypatch, [text_resp("ok")])
    run_agent("Kingston?", use_mcp=True)
    seen = {t["name"]: t for t in fake.calls[0]["tools"]}
    assert list(seen) == ["find_station", "get_latest_level", "send_alert"]
    assert "ONLY" in seen["find_station"]["description"]       # server text
    assert "OPERATIONAL" in seen["get_latest_level"]["description"]
    local = next(t for t in backend.TOOLS if t["function"]["name"] == "send_alert")
    assert seen["send_alert"]["description"] == local["function"]["description"]
    assert seen["find_station"]["description"] != next(
        t for t in backend.TOOLS
        if t["function"]["name"] == "find_station")["function"]["description"]


# ── send_alert stays local ────────────────────────────────────
def test_send_alert_runs_locally_with_confirmation(monkeypatch, alerts_dir):
    monkeypatch.setenv("AUTO_CONFIRM", "y")     # answers [y/N] in THIS process
    kingston = sid("Kingston")
    use_fake(monkeypatch, [
        tool_resp("find_station", {"query": "Kingston"}),
        tool_resp("get_latest_level", {"station_id": kingston}),
        tool_resp("send_alert", {"station_id": kingston, "reason": "above warning"}),
        text_resp("Alert sent."),
    ])
    r = run_agent("Kingston, alert if needed", use_mcp=True)
    assert r["outcome"] == "ok" and not r["failures"]
    assert r["trace"][2]["output"]["status"] == "sent"
    assert len(alert_files(alerts_dir)) == 1


def test_send_alert_declined_writes_nothing(monkeypatch, alerts_dir):
    monkeypatch.setenv("AUTO_CONFIRM", "n")
    kingston = sid("Kingston")
    use_fake(monkeypatch, [
        tool_resp("send_alert", {"station_id": kingston, "reason": "x"}),
        text_resp("Not sent."),
    ])
    r = run_agent("Kingston", use_mcp=True)
    assert r["trace"][0]["output"]["status"] == "declined_by_user"
    assert alert_files(alerts_dir) == []


# ── the server cannot start / dies ────────────────────────────
def test_server_not_started_gives_mcp_unavailable(monkeypatch, tmp_path):
    monkeypatch.setattr(mcp_client, "SERVER_PATH", tmp_path / "nope.py")
    fake = use_fake(monkeypatch, [])             # any model call would fail
    r = run_agent("Kingston?", use_mcp=True)
    assert r["outcome"] == "mcp_unavailable"
    assert "недоступний" in r["answer"] and r["error"]
    assert r["trace"] == [] and r["turns"] == 0
    assert fake.calls == [] and r["cost_usd"] == 0


def test_server_dies_mid_run_keeps_trace(monkeypatch):
    real_call = mcp_client.McpConnection.call
    n = {"calls": 0}

    async def flaky(self, name, args):
        n["calls"] += 1
        if n["calls"] == 2:
            raise McpUnavailable("pipe closed")
        return await real_call(self, name, args)
    monkeypatch.setattr(mcp_client.McpConnection, "call", flaky)
    use_fake(monkeypatch, [
        tool_resp("find_station", {"query": "Kingston"}),
        tool_resp("get_latest_level", {"station_id": sid("Kingston")}),
    ])
    r = run_agent("Kingston?", use_mcp=True)
    assert r["outcome"] == "mcp_unavailable"
    assert [s["tool"] for s in r["trace"]] == ["find_station"]   # first step kept


# ── budget, MAX_TURNS, other outcomes unchanged ───────────────
def test_budget_guard_with_mcp(monkeypatch):
    fake = use_fake(monkeypatch, [])
    r = run_agent("Kingston?", budget_usd=0.0003, use_mcp=True)
    assert r["outcome"] == "budget_exceeded" and fake.calls == []


def test_turns_exhausted_with_mcp(monkeypatch):
    use_fake(monkeypatch, [tool_resp("get_latest_level",
                                     {"station_id": sid("Kingston")})] * MAX_TURNS)
    r = run_agent("Kingston?", use_mcp=True)
    assert r["outcome"] == "turns_exhausted" and r["turns"] == MAX_TURNS


def test_api_error_with_mcp(monkeypatch):
    use_fake(monkeypatch, [RuntimeError("boom")])
    assert run_agent("Kingston?", use_mcp=True)["outcome"] == "api_error"


def test_use_mcp_does_not_combine_with_custom_tools():
    with pytest.raises(ValueError):
        run_agent("x", use_mcp=True, tools=[])
