"""
MCP server (stdio) with two read-only tools for river water levels.

It wraps functions that already exist in backend.py; there is no logic here,
only the descriptions (the contract the model reads) and the calls.

send_alert is deliberately NOT here: it is irreversible and needs a human
confirmation (input() would read stdin, and stdin is the MCP protocol itself).
It stays inside the agent (agent.py).

Data source: config.DATA_SOURCE ("live" by default, DATA_SOURCE=fake for tests).

Run (use absolute paths, Claude Code starts the process from another folder):
    /abs/path/.venv/bin/python /abs/path/agent/water_mcp.py

RULE: nothing in this file, or in anything it imports, may print to stdout.
stdout is the protocol. Logs go to stderr only (backend.py already does that).
Do not import service/: its logger writes to stdout.
"""

import pathlib
import sys

# backend.py and config.py live next to this file. Running a script puts its
# folder on sys.path anyway, but we say it explicitly so the server also
# works when it is imported or started from another working directory.
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

# The course skeleton: FastMCP was renamed MCPServer in SDK 2.0 (same API).
try:
    from mcp.server import MCPServer as _Server          # SDK >= 2.0
except ImportError:
    from mcp.server.fastmcp import FastMCP as _Server    # SDK 1.x

import backend
import config

mcp = _Server("water-levels")

# ── descriptions: the only thing the model sees ───────────────
# Plain constants (not docstrings) because the second one needs an f-string,
# and Python does not treat an f-string as a docstring.
FIND_STATION_DESC = """\
Find a monitored UK river-level station by station name or river name.
Call this FIRST whenever the user mentions a place or a river. It is the ONLY
source of station_id: never invent or guess an id.

Only 5 Environment Agency stations are monitored: Reading, Kingston and
Sunbury Lock (River Thames), Merton (River Wandle), Walthamstow Low Hall
(River Lee). Anything else returns not_found.

query: an ENGLISH station or river name, case-insensitive, whole word,
e.g. "Thames", "Kingston", "River Lee". Translate other languages first
("Темза" -> "Thames").

Returns {"stations": [{"station_id", "name", "river"}]}.
Several stations means the request is ambiguous: list the names and ask the
user which one they mean. Do not pick one yourself. Do not show station_id
to the user.

Do NOT use for flood forecasts or warnings, water quality, rainfall or
weather, or stations outside the list above.

Errors come with a "hint" that shows a correct value: not_found, bad_args.
"""

GET_LATEST_LEVEL_DESC = f"""\
Latest water LEVEL reading for ONE monitored station (Environment Agency
Flood Monitoring API).

station_id: looks like st_xxxx. Copy it from the find_station result.
Never invent one.

Returns: level_m (metres above the station's own datum, mASD), measured_at
(UTC, ISO 8601), age_min (minutes since that reading), warning_m,
critical_m, status.

status is computed by code. Report it exactly as given; never recompute it
from level_m.
- normal / warning / critical: a fresh reading compared with THIS
  station's thresholds.
- stale: a value exists but the reading is OLD (over {config.STALE_AFTER_MIN} min). Say the data
  is out of date and give age_min; it is not a current breach.
- unknown: there is NO value (level_m is null), even if measured_at is
  recent. Say the station reports no value; do NOT say the data is old.

- warning_m and critical_m are this system's OPERATIONAL thresholds.
  A "warning" or "critical" status is NOT an official Environment
  Agency Flood Alert, Flood Warning or Severe Flood Warning: never
  call it that.
- Do not give safety or evacuation advice. If there may be danger,
  refer the user to official Environment Agency flood warnings and,
  in an emergency, 999.

Each station has its own zero (site datum), so never compare level_m
between stations or say one river is "higher" than another. Compare each
level only with its own warning_m / critical_m.

Do NOT use for flood forecasts, predicting whether the level will rise,
flood warnings, water quality, or stations not returned by find_station.

Errors (with a "hint"): station_not_found (call find_station first);
ea_unavailable (EA API unreachable: tell the user there is no fresh
reading right now; do not guess or reuse an old level).
"""


# ── tools ─────────────────────────────────────────────────────
# Both go through backend.dispatch, not straight to the functions: dispatch
# turns "EA API is down" into {"error": "ea_unavailable", "hint": ...} and a
# bug into {"error": "tool_crashed"}. Without it the server would raise and
# the model would see an unreadable traceback.
@mcp.tool(description=FIND_STATION_DESC)
def find_station(query: str) -> dict:
    return backend.dispatch("find_station", {"query": query})


@mcp.tool(description=GET_LATEST_LEVEL_DESC)
def get_latest_level(station_id: str) -> dict:
    return backend.dispatch("get_latest_level", {"station_id": station_id})


if __name__ == "__main__":
    mcp.run()   # stdio
