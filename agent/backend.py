"""
Backend for the water-level duty-operator agent.

Three tools form a chain:
    find_station  ->  get_latest_level  ->  send_alert
Only find_station hands out station_id, so the model cannot skip it.

Data source (config.DATA_SOURCE, read at call time):
    fake     fixed scenarios in _FAKE_READINGS, clock fixed at FAKE_NOW
    fake_v2  eval only (M7): the same scenarios, but the supplier quietly sends
             levels in CENTIMETRES while thresholds stay in metres. No error and
             no warning anywhere, on purpose.
    live  EA Flood Monitoring API, real UTC clock
"""

import inspect
import json
import os
import sys
from datetime import datetime, timezone

import httpx

import config
from config import (ALERTS_DIR, EA_ATTEMPTS, EA_BASE_URL, EA_TIMEOUT_SEC,
                    FAKE_NOW, STALE_AFTER_MIN)

# ── stations ──────────────────────────────────────────────────
# Keys are internal ids. The model only learns them from find_station.
# Thresholds copied once from data/reference/thresholds.csv (metres, mASD).
# Rule (30.11.2026): warning = EA typicalRangeHigh,
# critical = midpoint of typicalRangeHigh and maxOnRecord (rounded to 0.01).
# Sunbury Lock is not updated yet (wrong scale / station code, see README).
STATIONS = {
    "st_7f3a": {"name": "Reading", "river": "River Thames",
                "ea_code": "2200TH", "warning_m": 7.0, "critical_m": 7.27},
    "st_k29d": {"name": "Kingston", "river": "River Thames",
                "ea_code": "3400TH", "warning_m": 5.15, "critical_m": 5.43},
    "st_m81c": {"name": "Merton", "river": "River Wandle",
                "ea_code": "4150TH", "warning_m": 1.6, "critical_m": 1.71},
    "st_w4e0": {"name": "Walthamstow Low Hall", "river": "River Lee",
                "ea_code": "5380TH", "warning_m": 1.35, "critical_m": 1.77},
    "st_s6b2": {"name": "Sunbury Lock", "river": "River Thames",
                "ea_code": "3404TH", "warning_m": 0.17, "critical_m": 0.30},
}

# ── data source: fake ─────────────────────────────────────────
# One scenario per station. FAKE_NOW is 2026-11-22 09:00 UTC.
# Kingston and Merton values were moved with the new thresholds
# (were 4.05 and 0.72) so every station keeps its old status.
_FAKE_READINGS = {
    "2200TH": {"value_m": 6.80, "measured_at": "2026-11-22T08:45:00Z"},  # normal
    "3400TH": {"value_m": 5.25, "measured_at": "2026-11-22T08:45:00Z"},  # warning
    "4150TH": {"value_m": 1.80, "measured_at": "2026-11-22T08:45:00Z"},  # critical
    "5380TH": {"value_m": 1.40, "measured_at": "2026-11-19T08:45:00Z"},  # stale
    "3404TH": {"value_m": None, "measured_at": "2026-11-22T08:45:00Z"},  # unknown
}


# ── data source: live (EA Flood Monitoring API) ───────────────
class EAUnavailable(Exception):
    """EA API could not be reached or answered with something we can't read.
    dispatch() turns it into {"error": "ea_unavailable"} for the model."""


def _fetch_measures(ea_code: str) -> list:
    """GET /id/stations/{ea_code}/measures and return its "items" list.

    One retry: up to EA_ATTEMPTS tries, each with a EA_TIMEOUT_SEC timeout.
    Retried: timeout, network error, non-200 status (httpx.HTTPError).
    Not retried: broken JSON (an answer arrived; asking again will not fix it).
    """
    url = f"{EA_BASE_URL}/id/stations/{ea_code}/measures"
    for attempt in range(1, EA_ATTEMPTS + 1):
        try:
            resp = httpx.get(url, timeout=EA_TIMEOUT_SEC)
            resp.raise_for_status()                # 404 / 500 -> HTTPStatusError
            break
        except httpx.HTTPError as e:
            print(f"[ea] {ea_code} attempt {attempt}/{EA_ATTEMPTS} failed: "
                  f"{type(e).__name__}: {e}", file=sys.stderr)
            if attempt == EA_ATTEMPTS:
                raise EAUnavailable(f"{type(e).__name__}: {e}") from e
    try:
        data = resp.json()
    except ValueError as e:                        # not JSON at all
        raise EAUnavailable(f"bad JSON: {e}") from e
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list):
        raise EAUnavailable("response has no 'items' list")
    return items


def _valid_time(text) -> bool:
    """True for an ISO timestamp with a timezone, like "2026-11-30T15:45:00Z"."""
    if not isinstance(text, str):
        return False
    try:
        return datetime.fromisoformat(text).tzinfo is not None
    except ValueError:
        return False


def _pick_level(items: list) -> dict:
    """First water-level measure on our threshold scale with a usable reading.

    A station can have several "level" measures (seen in real responses):
    mASD and mAOD, "Stage" and "Downstream Stage", dead ones with unit "---".
    Our thresholds are in mASD (metres above site datum), so only
    level + Stage + mASD is accepted. latestReading can be a dict, null,
    or a URL string; only a dict with a number and a time counts.
    Nothing usable -> value None, which evaluate() reports as "unknown".
    """
    for m in items:
        if not isinstance(m, dict):
            continue
        if (m.get("parameter"), m.get("qualifier"), m.get("unitName")) != ("level", "Stage", "mASD"):
            continue
        r = m.get("latestReading")
        # type() not isinstance(): in Python True/False also count as int
        if (isinstance(r, dict) and type(r.get("value")) in (int, float)
                and _valid_time(r.get("dateTime"))):
            return {"value_m": float(r["value"]), "measured_at": r["dateTime"]}
    return {"value_m": None, "measured_at": None}


# ── the two functions the rest of the code uses ───────────────
def _read_latest(ea_code: str) -> dict:
    """Return the latest reading: {"value_m": float | None, "measured_at": ISO str | None}.
    Live mode raises EAUnavailable if the API cannot be used."""
    if config.DATA_SOURCE == "live":
        return _pick_level(_fetch_measures(ea_code))
    reading = dict(_FAKE_READINGS[ea_code])
    if config.DATA_SOURCE == "fake_v2" and reading["value_m"] is not None:
        reading["value_m"] = round(reading["value_m"] * 100, 2)     # cm, not m
    return reading


def _now() -> datetime:
    """Current time: the real UTC clock in live mode, FAKE_NOW in fake mode."""
    if config.DATA_SOURCE == "live":
        return datetime.now(timezone.utc)
    return FAKE_NOW


# ── rule computed by Python, not by the model ─────────────────
def evaluate(value_m, measured_at: datetime, warning_m: float,
             critical_m: float) -> str:
    """Return unknown | stale | critical | warning | normal.

    Order matters: missing and stale data are checked before the level,
    so an old high reading never counts as a current breach.
    Boundaries use >= like service/evaluator.py.
    """
    if value_m is None:
        return "unknown"
    age_min = (_now() - measured_at).total_seconds() / 60
    if age_min > STALE_AFTER_MIN:
        return "stale"
    if value_m >= critical_m:
        return "critical"
    if value_m >= warning_m:
        return "warning"
    return "normal"


def _assess(station_id: str) -> dict:
    """Read the latest value for a known station and attach its status."""
    s = STATIONS[station_id]
    reading = _read_latest(s["ea_code"])
    # Live mode: no usable reading means no measurement time either.
    # evaluate() checks value None first, so it never uses this time.
    measured_at = None
    age_min = None
    if reading["measured_at"] is not None:
        measured_at = datetime.fromisoformat(reading["measured_at"])
        age_min = int((_now() - measured_at).total_seconds() // 60)
    return {
        "station_id": station_id,
        "name": s["name"],
        "river": s["river"],
        "level_m": reading["value_m"],
        "measured_at": reading["measured_at"],
        "age_min": age_min,
        "warning_m": s["warning_m"],
        "critical_m": s["critical_m"],
        "status": evaluate(reading["value_m"], measured_at,
                           s["warning_m"], s["critical_m"]),
    }


# ── tools ─────────────────────────────────────────────────────
def find_station(query: str) -> dict:
    if not isinstance(query, str) or not query.strip():
        return {"error": "bad_args",
                "hint": 'query must be a non-empty English station or river '
                        'name, e.g. "Thames" or "Kingston".'}
    q = query.strip().lower()
    matches = []
    for station_id, s in STATIONS.items():
        name, river = s["name"].lower(), s["river"].lower()
        words = (name + " " + river).split()
        if q in (name, river) or q in words:
            matches.append({"station_id": station_id,
                            "name": s["name"], "river": s["river"]})
    if not matches:
        return {"error": "not_found",
                "hint": 'No monitored station matches. Use English names only, '
                        'e.g. "Thames" (not "Темза"). Known stations: '
                        + ", ".join(s["name"] for s in STATIONS.values())}
    return {"stations": matches}


# One text for get_latest_level and send_alert. It must not contain a real
# station_id: the model could copy it and skip find_station.
_UNKNOWN_ID_HINT = ("Unknown station_id. Call find_station first and copy the "
                    "station_id it returns. Never invent an id.")


def _known(station_id) -> bool:
    """True only for a string id that exists (a list or number is never valid)."""
    return isinstance(station_id, str) and station_id in STATIONS


def get_latest_level(station_id: str) -> dict:
    if not _known(station_id):
        return {"error": "station_not_found", "hint": _UNKNOWN_ID_HINT}
    return _assess(station_id)


def _confirm(prompt: str) -> bool:
    """Ask a human. Empty answer means no.

    AUTO_CONFIRM=y|n skips the question (used in tests).
    Later this can become a Telegram button without touching send_alert.
    """
    auto = os.getenv("AUTO_CONFIRM")
    if auto is not None:
        return auto.strip().lower() == "y"
    try:
        answer = input(prompt)
    except (EOFError, OSError):      # no terminal to ask, so the answer is no
        return False
    return answer.strip().lower() in ("y", "yes")


def send_alert(station_id: str, reason: str) -> dict:
    # 1. unknown station
    if not _known(station_id):
        return {"error": "station_not_found", "hint": _UNKNOWN_ID_HINT}

    # 2. status is recomputed here; the model's opinion is not trusted
    check = _assess(station_id)
    if check["status"] not in ("warning", "critical"):
        return {"error": "not_alertable", "status": check["status"],
                "hint": "Alerts are sent only for fresh warning/critical readings."}

    # 3. one alert per reading: key = station_id + reading time
    # Live and fake alerts never mix: out/alerts/live/ vs out/alerts/fake/.
    stamp = check["measured_at"].replace(":", "").replace("-", "")
    folder = ALERTS_DIR / config.DATA_SOURCE
    path = folder / f"{station_id}_{stamp}.json"
    if path.exists():
        return {"status": "already_sent", "alert_file": path.name}

    # 4. human confirmation
    if not config.HUMAN_CONFIRM:          # HTTP service: nobody to ask
        return {"status": "confirmation_required",
                "hint": "The alert was NOT sent. An operator must confirm it; "
                        "tell the user this."}
    # The human must see the reason too (it is text the model wrote). repr()
    # shows a line break as \\n, so the reason cannot fake a second prompt line.
    shown = repr(reason if isinstance(reason, str) else str(reason))[:300]
    prompt = (f"Send {check['status']} alert for {check['name']} "
              f"({check['level_m']} m at {check['measured_at']})? "
              f"Reason: {shown} [y/N] ")
    if not _confirm(prompt):
        return {"status": "declined_by_user"}

    # 5. side effect: stage 1 writes a JSON file instead of Telegram
    folder.mkdir(parents=True, exist_ok=True)
    record = {**check, "reason": reason, "sent_at": _now().isoformat()}
    path.write_text(json.dumps(record, ensure_ascii=False, indent=2),
                    encoding="utf-8")
    return {"status": "sent", "alert_file": path.name,
            "alert_status": check["status"]}


# ── tool schemas for the model (contract) ─────────────────────
TOOLS = [
    {"type": "function", "function": {
        "name": "find_station",
        "description": (
            "Find monitored river-level stations by station name or river name "
            "(case-insensitive, whole word, e.g. 'Kingston' or 'Thames'). "
            "Returns {stations: [{station_id, name, river}]}. This is the ONLY "
            "source of station_id. Several matches mean the request is "
            "ambiguous: list them and ask the user to choose. "
            "Error not_found means the station is not monitored."),
        "parameters": {
            "type": "object",
            "properties": {"query": {"type": "string",
                                     "description": "Station or river name."}},
            "required": ["query"]}}},
    {"type": "function", "function": {
        "name": "get_latest_level",
        "description": (
            "Latest water LEVEL for one station, in metres: level_m, "
            "measured_at (UTC), age_min, warning_m, critical_m and status "
            "(normal | warning | critical | stale | unknown). The status is "
            "computed by code: report it as given, do not recompute it. "
            "station_id must come from find_station. Does NOT forecast "
            "floods and does NOT measure water quality."),
        "parameters": {
            "type": "object",
            "properties": {"station_id": {"type": "string"}},
            "required": ["station_id"]}}},
    {"type": "function", "function": {
        "name": "send_alert",
        "description": (
            "Send an operations alert for a station whose latest reading is "
            "warning or critical. Has real consequences: a human must "
            "confirm, and you get status sent | declined_by_user | "
            "already_sent, or error not_alertable / station_not_found. "
            "Only say the alert was sent if status is 'sent'. "
            "station_id must come from find_station."),
        "parameters": {
            "type": "object",
            "properties": {
                "station_id": {"type": "string"},
                "reason": {"type": "string",
                           "description": "One short sentence for operators."}},
            "required": ["station_id", "reason"]}}},
]

IMPL = {
    "find_station": find_station,
    "get_latest_level": get_latest_level,
    "send_alert": send_alert,
}


def dispatch(name: str, args: dict) -> dict:
    fn = IMPL.get(name)
    if fn is None:
        return {"error": "unknown_tool", "tool": name}
    # 1. model's mistake: missing or extra argument names
    try:
        inspect.signature(fn).bind(**args)
    except TypeError as e:
        return {"error": "bad_args", "detail": str(e)}
    # 2. EA API down (live mode only): not our bug, say what happened.
    #    send_alert also ends here, so no alert goes out without fresh data.
    # 3. our bug: the tool itself raised; keep the agent alive but say so
    try:
        return fn(**args)
    except EAUnavailable as e:
        print(f"[ea] {name}: ea_unavailable ({e})", file=sys.stderr)
        return {"error": "ea_unavailable",
                "hint": "The Environment Agency API is not reachable right now. "
                        "Tell the user there is no fresh reading; do not guess a level."}
    except Exception as e:
        return {"error": "tool_crashed", "detail": f"{type(e).__name__}: {e}"}
