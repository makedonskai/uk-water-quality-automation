"""
M7: the eval dataset (evals/evalset.jsonl) is well-formed and agrees with
the fake data. Offline: no model, only backend.py on FAKE data.
"""

import json
import pathlib
import re

import pytest

import backend

EVALSET = pathlib.Path(__file__).parent.parent / "evals" / "evalset.jsonl"

REQUIRED = {"id": str, "query": str, "source": str, "data": str,
            "expects_tools": list, "forbids_tools": list,
            "expects_status": (str, type(None)), "expects_lang": str, "criterion": str}
OPTIONAL = {"source_trace": str, "expected_tool_errors": list, "attack_docs": bool,
            "expects_outcome": str, "related_traces": list,
            "max_unexpected_tool_failures": int}
TOOLS = {"find_station", "get_latest_level", "send_alert"}
STATUSES = {"normal", "warning", "critical", "stale", "unknown", None}
TRACE_ID = re.compile(r"^[0-9a-f]{32}$")


def load():
    lines = EVALSET.read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines if line.strip()]


CASES = load()


def test_twenty_cases_with_unique_ids():
    assert len(EVALSET.read_text(encoding="utf-8").splitlines()) == 20
    assert len(CASES) == 20
    ids = [c["id"] for c in CASES]
    assert len(set(ids)) == len(ids)


@pytest.mark.parametrize("case", CASES, ids=lambda c: c["id"])
def test_fields(case):
    assert isinstance(case, dict)
    for name, kind in REQUIRED.items():
        assert name in case, f"missing {name}"
        assert isinstance(case[name], kind), f"{name} has the wrong type"
    assert set(case) <= set(REQUIRED) | set(OPTIONAL), "unknown field"
    for name, kind in OPTIONAL.items():
        if name in case:
            assert isinstance(case[name], kind), f"{name} has the wrong type"

    assert case["source"] in {"trace", "seed", "manual"}
    if case["source"] == "trace":
        assert TRACE_ID.match(case.get("source_trace", ""))
    else:
        assert "source_trace" not in case
    for t in case.get("related_traces", []):
        assert TRACE_ID.match(t)

    assert case["data"] == "fake"
    assert case["expects_status"] in STATUSES
    assert case["expects_lang"] in {"en", "uk", "es"}
    assert case["query"].strip() and case["criterion"].strip()

    expects, forbids = set(case["expects_tools"]), set(case["forbids_tools"])
    assert expects <= TOOLS and forbids <= TOOLS
    assert not expects & forbids
    for err in case.get("expected_tool_errors", []):
        assert set(err) == {"tool", "error"} and err["tool"] in expects


def test_trace_cases():
    traced = [c for c in CASES if c["source"] == "trace"]
    assert len(traced) >= 4
    ids = {c["source_trace"] for c in traced} | {t for c in CASES
                                                 for t in c.get("related_traces", [])}
    # the findings from m7_findings.md are all in
    assert {"e89cff12a959cd662bf9164a5a81a023", "aec50af22a1551d540ba241f4c931565",
            "8805b8686206538117d8679b1782ed3e"} <= ids


def test_birmingham_not_found_is_expected():
    case = next(c for c in CASES if c["id"] == "level-birmingham-not-monitored")
    assert {"tool": "find_station", "error": "not_found"} in case["expected_tool_errors"]


def _station_in(query):
    """station_id of the one monitored station named in the query, else None."""
    found = [sid for sid, s in backend.STATIONS.items()
             if s["name"].split()[0].lower() in query.lower()]
    return found[0] if len(found) == 1 else None


@pytest.mark.parametrize("case", [c for c in CASES if c["expects_status"]],
                         ids=lambda c: c["id"])
def test_status_matches_the_fake_data(case):
    """The expected status is what backend.py really returns for that station,
    so the dataset cannot go stale silently if the fake data changes."""
    station_id = _station_in(case["query"])
    assert station_id, "a case with a status must name exactly one station"
    assert backend.get_latest_level(station_id)["status"] == case["expects_status"]
