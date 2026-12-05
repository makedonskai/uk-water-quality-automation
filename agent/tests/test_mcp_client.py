"""
Tests for mcp_client.py (M5, stage 1). Offline: the server runs on FAKE data.

conftest.py sets config.DATA_SOURCE = "fake" for every test, and
mcp_client.server_params() passes it to the child process.
No pytest-asyncio (new dependency), so each session runs inside asyncio.run().
"""

import asyncio

import pytest
from mcp.types import CallToolResult, TextContent

import backend
import mcp_client
from mcp_client import McpUnavailable, mcp_session, result_to_dict


def _run(action):
    async def main():
        async with mcp_session() as conn:
            return await action(conn)
    return asyncio.run(main())


def _result(text, is_error=False):
    return CallToolResult(content=[TextContent(type="text", text=text)],
                          is_error=is_error)


# ── CallToolResult -> dict (no server needed) ─────────────────
def test_result_to_dict_unpacks_json_text():
    assert result_to_dict(_result('{"a": 1, "b": null}')) == {"a": 1, "b": None}


def test_result_to_dict_protocol_error_becomes_tool_error():
    r = result_to_dict(_result("Field required", is_error=True))
    assert r["error"] == "mcp_tool_error"
    assert "Field required" in r["hint"]


@pytest.mark.parametrize("text", ["not json", "[1, 2]", ""])
def test_result_to_dict_bad_response(text):
    assert result_to_dict(_result(text))["error"] == "mcp_bad_response"


# ── the server through our client ─────────────────────────────
def test_tools_come_from_server_in_anthropic_format():
    conn_tools = _run(lambda conn: _async(conn.tools))
    assert {t["name"] for t in conn_tools} == {"find_station", "get_latest_level"}
    for t in conn_tools:
        assert t["description"].strip()
        assert t["input_schema"]["type"] == "object"
    desc = {t["name"]: t["description"] for t in conn_tools}
    assert "ONLY" in desc["find_station"]       # the server's text, not backend.TOOLS


async def _async(value):
    return value


def test_call_matches_backend_dispatch_for_every_station():
    """Requirement 12: MCP gives the same dict as backend.dispatch."""
    async def action(conn):
        return {sid: await conn.call("get_latest_level", {"station_id": sid})
                for sid in backend.STATIONS}
    got = _run(action)
    for sid in backend.STATIONS:
        assert got[sid] == backend.dispatch("get_latest_level", {"station_id": sid})
    assert {r["status"] for r in got.values()} == {
        "normal", "warning", "critical", "stale", "unknown"}


@pytest.mark.parametrize("query", ["Thames", "Kingston", "River Lee", "Oxford", "  "])
def test_find_station_matches_backend_dispatch(query):
    got = _run(lambda conn: conn.call("find_station", {"query": query}))
    assert got == backend.dispatch("find_station", {"query": query})


def test_wrong_arguments_give_a_tool_error_not_a_crash():
    got = _run(lambda conn: conn.call("get_latest_level", {}))
    assert "error" in got


# ── the server cannot start ───────────────────────────────────
def test_missing_server_file_raises_mcp_unavailable(monkeypatch, tmp_path):
    monkeypatch.setattr(mcp_client, "SERVER_PATH", tmp_path / "nope.py")
    with pytest.raises(McpUnavailable):
        _run(lambda conn: _async(None))


def test_server_that_exits_at_once_raises_mcp_unavailable(monkeypatch, tmp_path):
    bad = tmp_path / "bad.py"
    bad.write_text("import sys; sys.exit(3)\n")
    monkeypatch.setattr(mcp_client, "SERVER_PATH", bad)
    with pytest.raises(McpUnavailable):
        _run(lambda conn: _async(None))


def test_server_that_never_answers_times_out(monkeypatch, tmp_path):
    hung = tmp_path / "hung.py"
    hung.write_text("import time; time.sleep(60)\n")
    monkeypatch.setattr(mcp_client, "SERVER_PATH", hung)
    monkeypatch.setattr(mcp_client, "START_TIMEOUT_SEC", 1)
    with pytest.raises(McpUnavailable):
        _run(lambda conn: _async(None))


def test_data_source_reaches_the_server(monkeypatch):
    monkeypatch.setattr(mcp_client.config, "DATA_SOURCE", "live")
    assert mcp_client.server_params().env["DATA_SOURCE"] == "live"
    monkeypatch.setattr(mcp_client.config, "DATA_SOURCE", "fake")
    assert mcp_client.server_params().env["DATA_SOURCE"] == "fake"
