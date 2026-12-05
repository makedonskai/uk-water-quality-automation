"""
MCP client for the agent (M5): starts water_mcp.py, lists its tools, calls them.

The agent starts the server itself as a child process (stdio) and closes it
when the run ends. The MCP SDK is async, so everything here is `async def`;
agent.run_agent() hides that behind a normal function (asyncio.run).

Usage:
    async with mcp_session() as conn:
        conn.tools                       # tool schemas in Anthropic format
        await conn.call("find_station", {"query": "Thames"})   # -> dict

If the server cannot start, or dies later, McpUnavailable is raised.
"""

import asyncio
import json
import os
import pathlib
import sys
from contextlib import asynccontextmanager

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

import config

SERVER_PATH = pathlib.Path(__file__).resolve().parent / "water_mcp.py"
START_TIMEOUT_SEC = 15      # initialize + list_tools; a hung server must not hang us
CALL_TIMEOUT_SEC = 30


class McpUnavailable(Exception):
    """The MCP server did not start, did not answer, or died."""


def server_params() -> StdioServerParameters:
    """How to start the server: same python as the agent, absolute path."""
    return StdioServerParameters(
        command=sys.executable,
        args=[str(SERVER_PATH)],
        cwd=str(SERVER_PATH.parent),
        # The SDK passes only a few variables to the child, so we list them.
        # DATA_SOURCE is read at call time, so --data fake reaches the server.
        # The API key is NOT passed: the server does not need it.
        env={"DATA_SOURCE": config.DATA_SOURCE,
             "PATH": os.environ.get("PATH", ""),
             "HOME": os.environ.get("HOME", "")},
    )


def to_anthropic_tools(mcp_tools: list) -> list:
    """MCP Tool objects -> the format of the Anthropic Messages API."""
    return [{"name": t.name, "description": t.description or "",
             "input_schema": t.input_schema} for t in mcp_tools]


def result_to_dict(result) -> dict:
    """CallToolResult -> the same dict that backend.dispatch returned.

    The server returns a dict; the SDK packs it as one JSON text block.
    We unpack it. If is_error is set, the SDK rejected the call before our
    code ran (e.g. wrong arguments); we turn that into a normal tool error
    so the agent handles it like any other.
    """
    text = result.content[0].text if result.content else ""
    if result.is_error:
        return {"error": "mcp_tool_error", "hint": text}
    try:
        out = json.loads(text)
    except ValueError:
        return {"error": "mcp_bad_response", "hint": text[:200]}
    if not isinstance(out, dict):
        return {"error": "mcp_bad_response", "hint": text[:200]}
    return out


class McpConnection:
    def __init__(self, session: ClientSession, mcp_tools: list):
        self._session = session
        self.names = {t.name for t in mcp_tools}
        self.tools = to_anthropic_tools(mcp_tools)

    async def call(self, name: str, args: dict) -> dict:
        try:
            async with asyncio.timeout(CALL_TIMEOUT_SEC):
                result = await self._session.call_tool(name, args)
        except Exception as e:      # server died, pipe closed, timeout
            raise McpUnavailable(f"{type(e).__name__}: {e}") from e
        return result_to_dict(result)


@asynccontextmanager
async def mcp_session():
    """Start the server, open a session, close both on exit (even on error)."""
    started = False
    try:
        async with stdio_client(server_params()) as (read, write):
            async with ClientSession(read, write) as session:
                async with asyncio.timeout(START_TIMEOUT_SEC):
                    await session.initialize()
                    listed = await session.list_tools()
                started = True
                yield McpConnection(session, listed.tools)
    except Exception as e:
        if started:
            raise               # a bug or error inside the run: do not hide it
        raise McpUnavailable(f"{type(e).__name__}: {e}") from e
