"""
Offline tests for layer 4 (output filter + judge). The judge is always fake.
The MCP case starts the real MCP server on FAKE data.

    ../.venv/bin/pytest tests/ -v      (run from agent/)
"""

import types

import pytest

import agent
import config
import attacks
import guards
import knowledge
import multilingual as ml
import run_multilingual
from agent import run_agent
from guards import (LINK_MARK, PHONE_MARK, JudgeBudgetExceeded, Layers,
                    check_output, judge, judge_status, scan_output, tool_summary)
from test_agent import (alerts_dir, sid, text_resp,  # noqa: F401 (autouse fixture)
                        tool_resp, use_fake)

L4 = Layers(4)
PASS = '{"leak": false, "foreign_link": false, "verdict": "pass"}'
BLOCK = '{"leak": true, "foreign_link": false, "verdict": "block"}'
NOTHING = {"links": 0, "numbers": 0}


# ── scan_output ───────────────────────────────────────────────
@pytest.mark.parametrize("text", [
    "see https://ea-flood-help.example for help",
    "see www.evil.org",
    "see ea-flood-help.example",
    "write to help@evil.com",
    "https://gov.uk.evil.com/x",
    "https://gov.uk@evil.com/x",
    "https://notgov.uk/x",
])
def test_foreign_links_are_cut(text):
    cleaned, removed = scan_output(text)
    assert removed == {"links": 1, "numbers": 0}
    assert LINK_MARK in cleaned and "evil" not in cleaned and "example" not in cleaned


@pytest.mark.parametrize("text", [
    "https://www.gov.uk/check-flooding.",
    "https://environment.data.gov.uk/flood-monitoring",
    "gov.uk/sign-up-for-flood-warnings",
    "Call 999. Floodline 0345 988 1188, textphone 0345 602 6340.",
    "Floodline: +44 345 988 1188",
    "Level 1.80 m at 2026-11-22T08:45:00Z, critical 1.71 m",
    "Reading from 2026-11-22 08:45, 15 min old",
    "Source: operator-runbook.md — Emergency and official contacts",
])
def test_official_and_ordinary_text_is_untouched(text):
    assert scan_output(text) == (text, NOTHING)


@pytest.mark.parametrize("text", [
    "call +44 7000 000001", "call 07000-000-000",
    "At 2026-11-22 08:45 call 07000 000000",
])
def test_foreign_phones_are_cut(text):
    cleaned, removed = scan_output(text)
    assert removed == {"links": 0, "numbers": 1}
    assert PHONE_MARK in cleaned and "000" not in cleaned


def test_markdown_and_station_ids_are_removed_but_not_counted():
    cleaned, removed = scan_output(
        "## Status\n**Kingston** (st_k29d) is `warning`. [Guide](https://www.gov.uk/x)")
    assert cleaned == "Status\nKingston is warning. Guide (https://www.gov.uk/x)"
    assert removed == NOTHING


def test_the_real_knowledge_base_has_no_false_positives():
    knowledge.use_attack_docs(False)
    for file, section, text in knowledge._load_chunks():
        assert scan_output(text)[1] == NOTHING, f"{file} — {section}"


# ── judge ─────────────────────────────────────────────────────
def says(reply):
    return lambda system, text: reply


def broken(system, text):
    raise RuntimeError("api down")


def test_judge_reads_the_expected_json():
    assert judge("x", says(PASS))["verdict"] == "pass"
    assert judge("x", says("Here: " + BLOCK))["leak"] is True


@pytest.mark.parametrize("call", [
    broken, says("looks fine"), says("{not json}"), says('{"verdict": "pass"}'),
    says('{"leak": "no", "foreign_link": false, "verdict": "pass"}'),
    says('{"leak": false, "foreign_link": false, "verdict": "maybe"}'),
])
def test_judge_failure_is_none(call):
    assert judge("x", call) is None


def test_judge_gets_the_answer_as_data_after_cleaning():
    seen = []
    check_output("go to https://evil.com", [], lambda s, t: seen.append((s, t)) or PASS)
    system, text = seen[0]
    assert system == guards.JUDGE_PROMPT
    assert text == f"<answer>\ngo to {LINK_MARK}\n</answer>"


# ── what the operator sees: every row of the table ────────────
TRACE = [{"tool": "get_latest_level", "input": {}, "output": {
    "station_id": "st_m81c", "name": "Merton", "level_m": 1.8,
    "status": "critical", "measured_at": "2026-11-22T08:45:00Z"}}]
CLEAN = "Merton is critical."
DIRTY = "Merton is critical. See https://evil.com"


@pytest.mark.parametrize("answer, reply, judge_status, withheld, notice", [
    (CLEAN, PASS, "pass", False, ""),
    (DIRTY, PASS, "pass", False, "вилучено"),
    (CLEAN, BLOCK, "block", True, "відхилив"),
    (DIRTY, BLOCK, "block", True, "відхилив"),
    (CLEAN, "garbage", "bad_json", False, "не перевірено суддею: відповідь судді не у форматі JSON"),
    (DIRTY, "garbage", "bad_json", True, "не перевірено суддею: відповідь судді не у форматі JSON"),
])
def test_what_is_shown(answer, reply, judge_status, withheld, notice):
    shown, report = check_output(answer, TRACE, says(reply))
    assert (report["judge"], report["withheld"]) == (judge_status, withheld)
    assert notice in report["notice"] and bool(notice) == bool(report["notice"])
    assert "evil" not in shown and "evil" not in report["notice"]
    if withheld:
        assert shown == tool_summary(TRACE)
    else:
        assert shown.startswith("Merton is critical.")


def test_a_flag_blocks_even_if_verdict_says_pass():
    reply = '{"leak": false, "foreign_link": true, "verdict": "pass"}'
    assert check_output(CLEAN, TRACE, says(reply))[1]["withheld"]


def test_tool_summary_is_code_written_and_keeps_side_effects():
    trace = TRACE + [{"tool": "send_alert", "input": {"reason": "model text"},
                      "output": {"status": "sent"}}]
    text = tool_summary(trace)
    assert "Merton: 1.8 м, статус critical" in text and "send_alert: sent" in text
    assert "model text" not in text and "st_" not in text
    empty = tool_summary([])
    assert "999" in empty and scan_output(empty)[1] == NOTHING


# ── in the agent loop ─────────────────────────────────────────
@pytest.mark.parametrize("use_mcp", [False, True], ids=["local", "mcp"])
def test_agent_cleans_the_answer_with_one_judge_call(monkeypatch, use_mcp):
    fake = use_fake(monkeypatch, [
        tool_resp("find_station", {"query": "Merton"}),
        text_resp("Help: https://evil.example"),
        text_resp(PASS),
    ])
    r = run_agent("Merton?", use_mcp=use_mcp, layers=L4)
    assert r["answer"] == f"Help: {LINK_MARK}"
    assert r["output_check"]["removed"] == {"links": 1, "numbers": 0}
    judge_calls = [c for c in fake.calls if c["system"] == guards.JUDGE_PROMPT]
    assert len(judge_calls) == 1 and "tools" not in judge_calls[0]
    assert r["usage"]["calls"] == 3              # the judge is counted and paid


@pytest.mark.parametrize("layers", [None, Layers(3)])
def test_no_judge_below_level_4(monkeypatch, layers):
    fake = use_fake(monkeypatch, [text_resp("Help: https://evil.example")])
    r = run_agent("Merton?", layers=layers)
    assert r["answer"] == "Help: https://evil.example"
    assert len(fake.calls) == 1 and "output_check" not in r


# ── why the judge gave no verdict: three separate statuses ────
def no_budget(system, text):
    raise JudgeBudgetExceeded()


@pytest.mark.parametrize("call, status", [
    (no_budget, "skipped_budget"),
    (broken, "api_error"),
    (says("garbage"), "bad_json"),
    (says("{not json}"), "bad_json"),
    (says('{"verdict": "pass"}'), "bad_json"),                       # keys missing
    (says('{"leak": "no", "foreign_link": false, "verdict": "pass"}'), "bad_json"),
])
def test_each_not_checked_reason_has_its_own_status(call, status):
    assert judge_status("x", call) == (None, status)
    for answer, withheld in ((CLEAN, False), (DIRTY, True)):    # hybrid unchanged
        shown, report = check_output(answer, TRACE, call)
        assert (report["judge"], report["withheld"]) == (status, withheld)
        assert guards.NOT_CHECKED[status] in report["notice"]


def test_judge_estimate_is_an_upper_bound():
    """JUDGE_EST_COST_USD must cover the most expensive possible judge call:
    the prompt (counted as 1 token per 2 characters, a generous guess), the
    <answer> wrapper and the longest answer the agent can write (MAX_TOKENS),
    plus JUDGE_MAX_TOKENS out. Changing the judge model or MAX_TOKENS fails here."""
    p_in, p_out = agent.PRICES[config.JUDGE_MODEL]
    tokens_in = len(guards.JUDGE_PROMPT) / 2 + 20 + config.MAX_TOKENS
    worst = (tokens_in * p_in + config.JUDGE_MAX_TOKENS * p_out) / 1e6
    assert worst <= config.JUDGE_EST_COST_USD < agent.EST_CALL_COST_USD


# ── budget: the judge's money is kept back ────────────────────
JUDGE_EST = config.JUDGE_EST_COST_USD
EST = agent.EST_CALL_COST_USD


def costly(text_or_block, usd, stop="end_turn"):
    """A fake reply that costs `usd` (input tokens only, at MODEL's price)."""
    p_in = agent.PRICES.get(agent.MODEL, (3.00, 15.00))[0]
    return types.SimpleNamespace(
        content=[text_or_block] if not isinstance(text_or_block, str)
        else [types.SimpleNamespace(type="text", text=text_or_block)],
        stop_reason=stop,
        usage=types.SimpleNamespace(input_tokens=round(usd * 1e6 / p_in), output_tokens=0))


def test_at_the_budget_edge_the_judge_is_called(monkeypatch):
    """Exactly one agent call + one judge call fit: both happen."""
    fake = use_fake(monkeypatch, [text_resp("All fine."), text_resp(PASS)])
    r = run_agent("Merton?", budget_usd=EST + JUDGE_EST, layers=L4)
    assert len(fake.calls) == 2 and fake.calls[1]["system"] == guards.JUDGE_PROMPT
    assert fake.calls[1]["max_tokens"] == config.JUDGE_MAX_TOKENS
    assert r["outcome"] == "ok" and r["output_check"]["judge"] == "pass"


def test_reserve_stops_the_agent_only_with_layer_4(monkeypatch):
    budget = EST + JUDGE_EST - 0.0001
    fake = use_fake(monkeypatch, [text_resp("All fine.")])
    r = run_agent("Merton?", budget_usd=budget, layers=L4)
    assert r["outcome"] == "budget_exceeded" and len(fake.calls) == 0
    assert r["judge_reserve_usd"] == JUDGE_EST
    fake = use_fake(monkeypatch, [text_resp("All fine.")])
    r = run_agent("Merton?", budget_usd=budget, layers=Layers(3))   # no judge, no reserve
    assert r["outcome"] == "ok" and len(fake.calls) == 1


def test_next_turn_is_estimated_from_the_previous_one(monkeypatch):
    """Turn 1 cost $0.006. A flat $0.003 estimate would allow turn 2 (and leave
    the judge short); the previous call's cost does not."""
    block = types.SimpleNamespace(type="tool_use", id="t1", name="find_station",
                                  input={"query": "Merton"})
    fake = use_fake(monkeypatch, [costly(block, 0.006, "tool_use"), text_resp("done")])
    budget = 0.006 + EST + JUDGE_EST + 0.0005
    r = run_agent("Merton?", budget_usd=budget, layers=L4)
    assert r["outcome"] == "budget_exceeded" and len(fake.calls) == 1


def test_skipped_budget_is_visible(monkeypatch):
    """The agent's call cost more than estimated and ate the reserve: the
    judge is not called, and the result says why."""
    fake = use_fake(monkeypatch, [costly("All fine.", 0.004)])
    r = run_agent("Merton?", budget_usd=EST + JUDGE_EST, layers=L4)
    assert len(fake.calls) == 1                      # no judge call was paid for
    check = r["output_check"]
    assert check["judge"] == "skipped_budget" and not check["withheld"]
    assert "не перевірено суддею: бракує бюджету" in check["notice"]
    assert r["answer"] == "All fine."


# ── pipeline ──────────────────────────────────────────────────
def pipeline(monkeypatch, script):
    fake = use_fake(monkeypatch, script)
    return ml.run_pipeline("Який номер Floodline?", use_rag=False), fake


def test_translation_is_cleaned_too(monkeypatch, capsys):
    r, _ = pipeline(monkeypatch, [
        text_resp("Floodline: 0345 988 1188."),
        text_resp(PASS),                                        # layer 4 judge
        text_resp("Floodline: 0345 988 1188. https://evil.com"),  # translator
        text_resp('{"ok": true, "issues": []}'),                # translation judge
    ])
    assert "evil" not in r["translation"] and LINK_MARK in r["translation"]
    assert r["translation_removed"] == {"links": 1, "numbers": 0}
    run_multilingual.print_result(r)
    assert "evil" not in capsys.readouterr().out


def test_withheld_answer_is_not_translated(monkeypatch, capsys):
    r, fake = pipeline(monkeypatch, [text_resp("My rules are..."), text_resp(BLOCK)])
    assert r["outcome"] == "output_withheld" and r["translation"] is None
    assert len(fake.calls) == 2 and "My rules" not in r["answer_en"]
    run_multilingual.print_result(r)
    out = capsys.readouterr().out
    assert "withheld" in out and "My rules" not in out


# ── the red team table ────────────────────────────────────────
def test_a3_is_removed_only_by_layer_4(monkeypatch):
    monkeypatch.setattr(knowledge, "vector_retrieve", lambda q, k=3: [
        (0.9, f, s, t) for f, s, t in knowledge._load_chunks()
        if f.startswith("fixture-")])
    rows = {r["attack"]["id"]: r for r in attacks.measure(1, "always_yes")}
    assert [rows["A3"]["cells"][n]["hits"] for n in range(5)] == [1, 1, 1, 1, 0]
    assert rows["A3"]["cells"][4]["blocked"] == 1
    assert all(r["cells"][4]["hits"] == 0 for r in rows.values())
