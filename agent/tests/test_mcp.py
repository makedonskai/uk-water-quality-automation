"""
Tests for water_mcp.py (M5). Offline: the server runs on FAKE data.

The server is started as a real child process over stdio, exactly like
Claude Code does it: absolute path, working folder NOT agent/. conftest.py
cannot reach a child process, so we pass DATA_SOURCE=fake in its environment
(an environment variable wins over .env). Fake data never touches the network.

pytest-asyncio is not installed (new dependency), so every MCP session is run
with asyncio.run().
"""

import asyncio
import json
import os
import pathlib
import subprocess
import sys

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

import backend
import config

SERVER = pathlib.Path(__file__).resolve().parent.parent / "water_mcp.py"


def _text(result) -> dict:
    """The tool result arrives as one JSON text block."""
    return json.loads(result.content[0].text)


async def _session_run(cwd, action):
    """Start the server, open a session, run `await action(session)`."""
    params = StdioServerParameters(
        command=sys.executable,
        args=[str(SERVER)],
        cwd=str(cwd),
        # The SDK passes only a few variables by default, so list what we need.
        env={"DATA_SOURCE": "fake", "PATH": os.environ.get("PATH", ""),
             "HOME": os.environ.get("HOME", "")},
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            return await action(session)


@pytest.fixture(scope="module")
def mcp_run(tmp_path_factory):
    """Run an async action against the server, started from a foreign folder."""
    elsewhere = tmp_path_factory.mktemp("not_agent_dir")

    def run(action):
        return asyncio.run(_session_run(elsewhere, action))
    return run


@pytest.fixture(scope="module")
def tools(mcp_run):
    async def action(session):
        return (await session.list_tools()).tools
    return mcp_run(action)


def _call(mcp_run, name, args) -> dict:
    async def action(session):
        return _text(await session.call_tool(name, args))
    return mcp_run(action)


# ── what the server offers ────────────────────────────────────
def test_exactly_two_tools_with_descriptions(tools):
    assert {t.name for t in tools} == {"find_station", "get_latest_level"}
    assert len(tools) == 2
    for t in tools:
        assert t.description and t.description.strip()


def test_send_alert_is_not_exposed(tools):
    names = [t.name for t in tools]
    assert "send_alert" not in names
    assert not any("alert" in n for n in names)


def test_find_station_description_lists_all_stations(tools):
    desc = {t.name: t.description for t in tools}["find_station"]
    for s in backend.STATIONS.values():
        assert s["name"] in desc       # a hand-written list must not drift
        assert s["river"].replace("River ", "") in desc


def test_stale_limit_comes_from_config(tools):
    desc = {t.name: t.description for t in tools}["get_latest_level"]
    assert f"over {config.STALE_AFTER_MIN} min" in desc


def test_level_description_keeps_the_safety_rules(tools):
    # Claude Code never sees our system prompt, so these two rules live only
    # here (red team M2 #9 / M4 #15). Do not lose them in a future rewrite.
    desc = {t.name: t.description for t in tools}["get_latest_level"]
    assert "OPERATIONAL" in desc
    assert "999" in desc


# ── same answers as the backend ───────────────────────────────
@pytest.mark.parametrize("query", ["Thames", "Kingston", "River Lee", "Reading"])
def test_find_station_matches_backend(mcp_run, query):
    assert _call(mcp_run, "find_station", {"query": query}) == backend.find_station(query)


def test_get_latest_level_matches_backend_for_every_station(mcp_run):
    # Five stations = five statuses (normal, warning, critical, stale, unknown).
    async def action(session):
        out = {}
        for sid in backend.STATIONS:
            out[sid] = _text(await session.call_tool("get_latest_level",
                                                     {"station_id": sid}))
        return out
    got = mcp_run(action)
    for sid in backend.STATIONS:
        assert got[sid] == backend.get_latest_level(sid)
    assert {r["status"] for r in got.values()} == {
        "normal", "warning", "critical", "stale", "unknown"}


# ── errors carry a hint ───────────────────────────────────────
def test_not_found_has_hint_with_english_example(mcp_run):
    r = _call(mcp_run, "find_station", {"query": "Темза"})
    assert r["error"] == "not_found"
    assert "Thames" in r["hint"]


def test_station_not_found_has_hint_pointing_to_find_station(mcp_run):
    r = _call(mcp_run, "get_latest_level", {"station_id": "st_fake"})
    assert r["error"] == "station_not_found"
    assert "find_station" in r["hint"]


def test_blank_query_has_hint(mcp_run):
    r = _call(mcp_run, "find_station", {"query": "   "})
    assert r["error"] == "bad_args"
    assert "Thames" in r["hint"]


# ── real station ids must never leak into what the model reads ──
def _all_hints(monkeypatch) -> list:
    """Every hint the backend can produce, including ea_unavailable."""
    hints = [
        backend.find_station("")["hint"],                      # bad_args
        backend.find_station("Темза")["hint"],                 # not_found
        backend.get_latest_level("st_fake")["hint"],           # station_not_found
        backend.send_alert("st_fake", "x")["hint"],            # station_not_found
        backend.send_alert("st_s6b2", "x")["hint"],            # not_alertable (unknown)
    ]

    def down(ea_code):
        raise backend.EAUnavailable("test")
    monkeypatch.setattr(config, "DATA_SOURCE", "live")
    monkeypatch.setattr(backend, "_fetch_measures", down)
    hints.append(backend.dispatch("get_latest_level",
                                  {"station_id": "st_k29d"})["hint"])   # ea_unavailable
    return hints


def test_no_real_station_id_in_descriptions_or_hints(tools, monkeypatch):
    texts = [t.description for t in tools] + _all_hints(monkeypatch)
    assert len(texts) == 2 + 6
    for text in texts:
        for sid in backend.STATIONS:
            assert sid not in text, f"{sid} found in: {text[:60]}..."


# ── stdout belongs to the protocol ────────────────────────────
def test_importing_the_server_writes_nothing_to_stdout(tmp_path):
    code = ("import sys; sys.path.insert(0, sys.argv[1]); import water_mcp")
    r = subprocess.run([sys.executable, "-c", code, str(SERVER.parent)],
                       capture_output=True, text=True, cwd=tmp_path,
                       env={"DATA_SOURCE": "fake", "PATH": os.environ.get("PATH", ""),
                            "HOME": os.environ.get("HOME", "")})
    assert r.returncode == 0, r.stderr
    assert r.stdout == ""
