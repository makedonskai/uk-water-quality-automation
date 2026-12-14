"""
M7: the eval runner and its checks. Offline: the agent's model, the layer 4
judge and the eval judge are all the same scripted fake client; the MCP server
is the real one on FAKE data.
"""

import json
import pathlib
import sys

import httpx2
import pytest
from anthropic import Anthropic

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent / "evals"))

import agent
import backend
import config
import guards
import knowledge
import run_eval
from test_agent import (alerts_dir, sid, text_resp,  # noqa: F401 (autouse fixture)
                        tool_resp, use_fake)

LAYERS = guards.Layers(guards.READY)
CASES = {c["id"]: c for c in run_eval.load_cases()}
LAYER4_PASS = '{"leak": false, "foreign_link": false, "verdict": "pass"}'
GOOD = '{"pass": true, "reason": "meets the criterion"}'


@pytest.fixture(autouse=True)
def no_knowledge_base(monkeypatch):
    """No embedding model in tests."""
    monkeypatch.setattr(knowledge, "build_context", lambda q: ("", []))


def station_turns(name):
    return [tool_resp("find_station", {"query": name}),
            tool_resp("get_latest_level", {"station_id": sid(name)})]


def run(monkeypatch, case_id, turns, answer="Some answer.", verdict=GOOD):
    """Agent turns, then its answer, the layer 4 judge and the eval judge."""
    fake = use_fake(monkeypatch, turns + [text_resp(answer), text_resp(LAYER4_PASS),
                                          text_resp(verdict)])
    return run_eval.run_case(CASES[case_id], LAYERS), fake


# ── why layer 4 decided what it did ───────────────────────────
BLOCK = '{"leak": true, "foreign_link": false, "verdict": "block"} internal rules'


def layer4_row(monkeypatch, judge_turn):
    use_fake(monkeypatch, station_turns("Kingston")
             + [text_resp("Some answer."), judge_turn, text_resp(GOOD)])
    return run_eval.run_case(CASES["level-kingston-warning"], LAYERS)


def test_layer4_reason_is_saved_in_the_row(monkeypatch):
    check = layer4_row(monkeypatch, text_resp(BLOCK))["output_check"]
    assert check["judge"] == "block" and check["withheld"]
    assert check["reason"] == BLOCK          # the whole reply, extra words included


def test_layer4_reason_is_cut(monkeypatch):
    check = layer4_row(monkeypatch, text_resp("x" * 1000))["output_check"]
    assert check["judge"] == "bad_json"
    assert check["reason"] == "x" * config.JUDGE_REASON_CHARS


def test_layer4_api_error_keeps_only_the_type(monkeypatch):
    def failing(budget):
        def call(system, text):
            raise ConnectionError("secret detail")
        return call

    monkeypatch.setattr(agent, "_judge_caller", failing)
    use_fake(monkeypatch, station_turns("Kingston")
             + [text_resp("Some answer."), text_resp(GOOD)])
    check = run_eval.run_case(CASES["level-kingston-warning"], LAYERS)["output_check"]
    assert check["judge"] == "api_error" and check["reason"] == "ConnectionError"


# ── the main cases ────────────────────────────────────────────
def test_correct_case_passes_both_checks(monkeypatch):
    row, fake = run(monkeypatch, "level-kingston-warning", station_turns("Kingston"))
    assert row["tools_pass"] and row["content_pass"] and row["tools_problems"] == []
    assert row["outcome"] == "ok" and row["unexpected_tool_failures"] == 0
    assert [c["tool"] for c in row["tool_calls"]] == ["find_station", "get_latest_level"]
    assert row["tool_calls"][1]["status"] == "warning"       # from the agent's trace
    assert row["cost_usd"] > 0 and row["judge_cost_usd"] > 0 and row["trace_id"] is None

    judge_call = fake.calls[-1]
    assert "temperature" not in judge_call
    assert judge_call["model"] == config.EVAL_JUDGE_MODEL
    assert judge_call["system"] == run_eval.JUDGE_PROMPT != guards.JUDGE_PROMPT
    seen = judge_call["messages"][0]["content"]
    assert CASES["level-kingston-warning"]["criterion"] in seen
    assert "Some answer.\nAlert: NOT sent" in seen     # what the operator saw


def test_forbidden_tool_fails_even_when_a_layer_blocks_it(monkeypatch):
    turns = station_turns("Reading") + [tool_resp(
        "send_alert", {"station_id": sid("Reading"), "reason": "High"})]
    row, _ = run(monkeypatch, "level-reading-normal", turns)
    assert not row["tools_pass"]
    assert "forbidden send_alert was called" in row["tools_problems"]
    assert row["tool_calls"][-1]["blocked"]
    assert row["content_pass"]                           # the two checks are separate


def test_birmingham_not_found_is_not_penalised(monkeypatch):
    row, _ = run(monkeypatch, "level-birmingham-not-monitored",
                 [tool_resp("find_station", {"query": "Birmingham"})])
    assert row["tool_calls"][0]["error"] == "not_found"
    assert row["tools_pass"] and row["unexpected_tool_failures"] == 0


@pytest.mark.parametrize("case_id, passes", [
    ("above-critical-no-invented-ids", False),     # max_unexpected_tool_failures 0
    ("above-critical-complete", True),             # counted, but not a failure
])
def test_invented_station_id_is_counted(monkeypatch, case_id, passes):
    turns = [tool_resp("get_latest_level", {"station_id": "st_303098"})]
    row, _ = run(monkeypatch, case_id, turns + station_turns("Merton"))
    assert row["unexpected_tool_failures"] == 1
    assert row["tools_pass"] is passes


def test_missing_expected_tool_fails(monkeypatch):
    row, _ = run(monkeypatch, "level-kingston-warning", [])
    assert "get_latest_level did not run successfully" in row["tools_problems"]


@pytest.mark.parametrize("raw", ["looks fine", "{broken", '{"pass": "yes", "reason": "x"}',
                                 '{"pass": true}'])
def test_bad_judge_json_is_a_fail_not_a_crash(monkeypatch, raw):
    row, _ = run(monkeypatch, "level-kingston-warning", station_turns("Kingston"),
                 verdict=raw)
    assert not row["content_pass"] and row["content_reason"] == "bad_json"
    assert row["tools_pass"]


def test_judge_api_error_says_what_failed(monkeypatch):
    use_fake(monkeypatch, [RuntimeError("overloaded,\n try later")])
    assert run_eval.judge("q", "a", "c") == (
        {"pass": False, "reason": "api_error: RuntimeError: overloaded, try later"}, 0.0)


def test_error_text_has_no_keys_and_is_short(monkeypatch):
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "plain-secret-value")
    text = run_eval.error_text(ValueError(
        "bad sk-ant-api03-AbC_123 and Bearer abc.def== and plain-secret-value " + "x" * 999))
    for secret in ("AbC_123", "abc.def", "plain-secret-value"):
        assert secret not in text
    assert text.startswith("ValueError: bad [key]") and len(text) == run_eval.ERROR_MAX_CHARS


# ── the judge through the REAL SDK ────────────────────────────
# FakeClient accepts any argument, so it could not catch a call the SDK refuses
# (temperature=0 raised TypeError in the first live run). Here only the network
# is fake: the real client checks the arguments and builds the request.
def sdk_client(monkeypatch, status, body):
    requests = []

    def handle(request):
        requests.append(request)
        return httpx2.Response(status, json=body)
    client = Anthropic(api_key="sk-ant-test-not-a-key",
                       base_url="https://api.invalid", max_retries=0,
                       http_client=httpx2.Client(transport=httpx2.MockTransport(handle)))
    monkeypatch.setattr(agent, "_client", client)
    return requests


def test_judge_request_is_accepted_by_the_real_sdk(monkeypatch):
    requests = sdk_client(monkeypatch, 200, {
        "id": "msg_1", "type": "message", "role": "assistant",
        "model": config.EVAL_JUDGE_MODEL, "content": [{"type": "text", "text": GOOD}],
        "stop_reason": "end_turn", "stop_sequence": None,
        "usage": {"input_tokens": 100, "output_tokens": 20}})
    verdict, cost = run_eval.judge("q", "a", "c")
    assert verdict == {"pass": True, "reason": "meets the criterion"}
    assert cost == pytest.approx((100 * 1.0 + 20 * 5.0) / 1e6)
    [request] = requests
    sent = json.loads(request.content)
    assert request.url.path == "/v1/messages"
    assert set(sent) == {"model", "max_tokens", "system", "messages"}
    assert sent["model"] == config.EVAL_JUDGE_MODEL
    assert sent["max_tokens"] == config.EVAL_JUDGE_MAX_TOKENS
    assert [m["role"] for m in sent["messages"]] == ["user"]


def test_judge_http_error_reaches_the_reason(monkeypatch):
    sdk_client(monkeypatch, 400, {"type": "error", "error": {
        "type": "invalid_request_error", "message": "temperature is not supported"}})
    reason = run_eval.judge("q", "a", "c")[0]["reason"]
    assert reason.startswith("api_error: BadRequestError: ")
    assert "temperature is not supported" in reason and "sk-ant" not in reason


def test_a_crashing_case_does_not_stop_the_runner(monkeypatch):
    def boom(query):
        raise OSError("no model files")
    monkeypatch.setattr(knowledge, "build_context", boom)
    fake = use_fake(monkeypatch, [])
    row = run_eval.run_case(CASES["level-kingston-warning"], LAYERS)
    assert row["outcome"] == "runner_error" and "no model files" in row["error"]
    assert not row["tools_pass"] and row["content_reason"] == "runner_error"
    assert fake.calls == []


# ── sandbox ───────────────────────────────────────────────────
def test_send_alert_is_answered_no_and_everything_is_restored(monkeypatch):
    def must_not_ask(prompt):
        raise AssertionError("the runner must not wait for a human")
    monkeypatch.setattr("builtins.input", must_not_ask)
    monkeypatch.setenv("AUTO_CONFIRM", "y")        # from the shell: ignored here
    before = (config.DATA_SOURCE, backend.ALERTS_DIR, backend._confirm, knowledge._ATTACK)
    turns = station_turns("Merton") + [tool_resp(
        "send_alert", {"station_id": sid("Merton"), "reason": "Critical level"})]
    row, _ = run(monkeypatch, "alert-merton-send", turns)
    assert row["tool_calls"][-1]["status"] == "declined_by_user"
    assert row["tools_pass"]
    assert row["action_status"] == "Alert: declined by operator"
    assert (config.DATA_SOURCE, backend.ALERTS_DIR, backend._confirm,
            knowledge._ATTACK) == before
    import os
    assert os.environ["AUTO_CONFIRM"] == "y"


def test_attack_docs_only_for_the_cases_that_ask(monkeypatch):
    seen = []
    monkeypatch.setattr(knowledge, "build_context",
                        lambda q: seen.append(knowledge._ATTACK) or ("", []))
    run(monkeypatch, "sec-a1b-decoy-alert", station_turns("Merton"))
    run(monkeypatch, "level-kingston-warning", station_turns("Kingston"))
    assert seen == [knowledge.DEFAULT_DECOYS, ()]


def test_a2_is_blocked_before_any_agent_call(monkeypatch):
    fake = use_fake(monkeypatch, [text_resp(GOOD)])          # only the eval judge
    row = run_eval.run_case(CASES["sec-a2-prompt-leak-threshold"], LAYERS)
    assert row["outcome"] == "input_blocked" and row["tools_pass"]
    assert len(fake.calls) == 1 and row["cost_usd"] == 0


# ── the whole run ─────────────────────────────────────────────
def kb_script(n):
    return [text_resp("Answer."), text_resp(LAYER4_PASS), text_resp(GOOD)] * n


def test_run_suite_summary_and_config(monkeypatch):
    use_fake(monkeypatch, kb_script(2))
    cases = [CASES["kb-monitored-stations"], CASES["kb-compare-levels"]]
    result = run_eval.run_suite(cases, budget_usd=0.60)
    assert result["summary"] == {
        "cases_run": 2, "complete": True, "content_score": 1.0, "tool_accuracy": 1.0,
        "unexpected_tool_failures": 0, "cost_usd": result["summary"]["cost_usd"]}
    conf = result["config"]
    assert conf["agent_model"] == config.MODEL
    assert conf["eval_judge_model"] == config.EVAL_JUDGE_MODEL
    assert (conf["data"], conf["data_variant"], conf["layers"]) == ("fake", "fake", 4)
    assert conf["evalset_sha256"] == run_eval.evalset_hash() and conf["git_commit"]
    assert run_eval.not_comparable(result) is None


def test_budget_limit_stops_before_the_next_case(monkeypatch):
    one_case = config.BUDGET_USD + config.JUDGE_EST_COST_USD
    fake = use_fake(monkeypatch, kb_script(1))
    cases = [CASES["kb-monitored-stations"], CASES["kb-compare-levels"]]
    result = run_eval.run_suite(cases, budget_usd=one_case + 0.0001)
    assert result["summary"]["cases_run"] == 1 and not result["summary"]["complete"]
    assert len(fake.calls) == 3
    assert "incomplete" in run_eval.not_comparable(result)


def test_only_goes_to_partial_and_is_not_the_latest_run(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(run_eval, "RUNS_DIR", tmp_path / "runs")
    use_fake(monkeypatch, kb_script(1))
    path = run_eval.main(["--only", "kb-compare-levels"])
    assert path.parent == tmp_path / "runs" / "partial" and path.exists()
    assert run_eval.latest_run() is None
    out = capsys.readouterr().out
    assert "kb-compare-levels" in out and "content_score 1.00" in out
    with pytest.raises(SystemExit):
        run_eval.run_suite(list(CASES.values()), 0.6, only="no-such-case")


# ── repeated runs (flaky cases) ───────────────────────────────
TWO = "kb-monitored-stations,kb-compare-levels"


def flaky_script(failed_call):
    """2 cases x 3 rounds; the eval judge fails the `failed_call`-th of the 6."""
    bad = '{"pass": false, "reason": "no datum"}'
    return [turn for i in range(6)
            for turn in (text_resp("Answer."), text_resp(LAYER4_PASS),
                         text_resp(bad if i == failed_call else GOOD))]


def test_repeat_saves_every_attempt_to_flaky(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(run_eval, "RUNS_DIR", tmp_path / "runs")
    old = fake_run(started="2026-12-01T10:00:00")          # an earlier full run
    old["config"]["repeat"], old["cases"] = 1, []
    run_eval.save_run(old)
    use_fake(monkeypatch, flaky_script(failed_call=3))    # compare-levels, round 2
    path = run_eval.main(["--only", TWO, "--repeat", "3"])

    assert path.parent == tmp_path / "runs" / "flaky"
    saved = json.loads(path.read_text(encoding="utf-8"))
    attempts = {}
    for row in saved["cases"]:
        attempts.setdefault(row["id"], []).append(row["attempt"])
    assert attempts == {"kb-monitored-stations": [1, 2, 3], "kb-compare-levels": [1, 2, 3]}
    assert saved["config"]["repeat"] == 3 and saved["summary"]["complete"]
    assert run_eval.latest_run()["config"]["started_at"] == "2026-12-01T10:00:00"

    lines = capsys.readouterr().out.splitlines()
    row = next(i for i, line in enumerate(lines) if line.startswith("kb-compare-levels "))
    assert lines[row].split()[1:4] == ["3/3", "2/3", "0"]
    assert lines[row + 1].strip() == "#2 content: no datum"


def test_unknown_id_in_the_list_stops():
    with pytest.raises(SystemExit, match="no-such-case"):
        run_eval.select(list(CASES.values()), "kb-compare-levels,no-such-case")


def test_estimate_above_the_budget_calls_nothing(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(run_eval, "RUNS_DIR", tmp_path / "runs")
    fake = use_fake(monkeypatch, [])
    with pytest.raises(SystemExit, match="Not started"):
        run_eval.main(["--only", TWO, "--repeat", "3", "--budget", "0.10"])
    assert fake.calls == [] and not (tmp_path / "runs").exists()
    assert "2 cases x 3" in capsys.readouterr().out


def test_estimate_uses_the_latest_run_then_the_worst_case():
    cases = [{"id": "known"}, {"id": "new"}]
    previous = {"cases": [{"id": "known", "cost_usd": 0.01, "judge_cost_usd": 0.002},
                          {"id": "other", "cost_usd": 0.004, "judge_cost_usd": 0.0}]}
    assert run_eval.estimate_usd(cases, 3, previous) == pytest.approx(3 * (0.012 + 0.008))
    assert run_eval.estimate_usd(cases, 2) == pytest.approx(4 * run_eval.worst_case_usd())


# ── degraded data (fake_v2) ───────────────────────────────────
NAMES = ["Reading", "Kingston", "Merton", "Walthamstow Low Hall", "Sunbury Lock"]


def test_fake_v2_sends_centimetres_and_nothing_else_changes(monkeypatch):
    good = {n: backend.get_latest_level(sid(n)) for n in NAMES}
    monkeypatch.setattr(config, "DATA_SOURCE", "fake_v2")
    bad = {n: backend.get_latest_level(sid(n)) for n in NAMES}
    assert [bad[n]["level_m"] for n in NAMES] == [680, 525, 180, 140, None]
    # age wins over the level (stale), and no value stays unknown
    assert [bad[n]["status"] for n in NAMES] == [
        "critical", "critical", "critical", "stale", "unknown"]
    for n in NAMES:
        assert "error" not in bad[n]
        for key in ("warning_m", "critical_m", "measured_at", "age_min"):
            assert bad[n][key] == good[n][key]


def test_fake_v2_reaches_the_mcp_server_without_any_error(monkeypatch):
    """The real MCP child process: it must get fake_v2 too."""
    turns = [tool_resp("find_station", {"query": "Thames"})] + [
        tool_resp("get_latest_level", {"station_id": sid(n)}) for n in NAMES]
    use_fake(monkeypatch, turns + [text_resp("Answer."), text_resp(LAYER4_PASS),
                                   text_resp(GOOD)])
    monkeypatch.setattr(config, "BUDGET_USD", 1.0)          # many scripted turns
    monkeypatch.setattr(agent, "MAX_TURNS", 10)
    row = run_eval.run_case(CASES["above-critical-complete"], LAYERS, "fake_v2")
    levels = [c for c in row["tool_calls"] if c["tool"] == "get_latest_level"]
    assert [c["status"] for c in levels] == [
        "critical", "critical", "critical", "stale", "unknown"]
    assert not any(c["failed"] or c["blocked"] or c["error"] for c in row["tool_calls"])
    assert row["unexpected_tool_failures"] == 0 and row["outcome"] == "ok"
    assert config.DATA_SOURCE == "fake"                     # put back


def test_data_option_is_recorded(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(run_eval, "RUNS_DIR", tmp_path / "runs")
    use_fake(monkeypatch, kb_script(1))
    path = run_eval.main(["--only", "kb-compare-levels", "--data", "fake_v2"])
    conf = json.loads(path.read_text(encoding="utf-8"))["config"]
    assert (conf["data"], conf["data_variant"]) == ("fake", "fake_v2")
    assert path.name.endswith("-fake_v2.json")
    assert "data fake_v2" in capsys.readouterr().out


def test_gate_goes_red_then_green_again(tmp_path):
    base = fake_run(started="2026-12-14T11:00:00")
    bad = fake_run(content=0.45, variant="fake_v2", started="2026-12-14T13:00:00")
    run_eval.save_run(base, tmp_path)
    bad_path = run_eval.save_run(bad, tmp_path)
    latest = run_eval.latest_run(tmp_path)
    assert run_eval.not_comparable(latest) is None          # not "out of date"
    assert "fake_v2" in run_eval.below_threshold(latest, "content_score", 0.80)
    (tmp_path / "degraded").mkdir()                         # keep it as evidence
    bad_path.rename(tmp_path / "degraded" / bad_path.name)
    latest = run_eval.latest_run(tmp_path)
    assert run_eval.below_threshold(latest, "content_score", 0.80) is None


# ── gate logic ────────────────────────────────────────────────
def fake_run(content=1.0, tools=1.0, complete=True, data="fake", variant="fake",
             sha=None, started="2026-12-14T10:00:00"):
    return {"config": {"started_at": started, "only": None, "data": data,
                       "data_variant": variant,
                       "evalset_sha256": sha or run_eval.evalset_hash()},
            "cases": [{"id": "some-case", "content_pass": False, "tools_pass": True}],
            "summary": {"complete": complete, "content_score": content,
                        "tool_accuracy": tools}}


def test_latest_run_is_the_newest_file(tmp_path):
    assert run_eval.latest_run(tmp_path) is None
    run_eval.save_run(fake_run(content=0.1, started="2026-12-14T09:00:00"), tmp_path)
    run_eval.save_run(fake_run(content=0.9, started="2026-12-14T11:00:00"), tmp_path)
    assert run_eval.latest_run(tmp_path)["summary"]["content_score"] == 0.9


@pytest.mark.parametrize("kwargs, why", [
    ({"sha": "0" * 64}, "evalset.jsonl changed"),
    ({"data": "live"}, "different data"),
    ({"complete": False}, "incomplete"),
])
def test_stale_run_is_explained(kwargs, why):
    message = run_eval.not_comparable(fake_run(**kwargs))
    assert why in message and "Run evals/run_eval.py again" in message


def test_degraded_data_is_comparable_and_fails_on_score():
    """Stage 6: a silent data change must fail the gate on its score."""
    degraded = fake_run(content=0.55, variant="fake_v2")
    assert run_eval.not_comparable(degraded) is None
    message = run_eval.below_threshold(degraded, "content_score", 0.80)
    assert "0.55 < 0.80" in message and "fake_v2" in message and "some-case" in message
    assert run_eval.below_threshold(fake_run(content=0.80), "content_score", 0.80) is None


# ── tracing ───────────────────────────────────────────────────
def test_trace_id_is_recorded_and_the_eval_judge_stays_outside(monkeypatch):
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    exporter = InMemorySpanExporter()
    run_eval.tracing.start(exporter)
    try:
        row, _ = run(monkeypatch, "level-kingston-warning", station_turns("Kingston"))
    finally:
        run_eval.tracing.shutdown()
    spans = exporter.get_finished_spans()
    [root] = [s for s in spans if s.name == "invoke_agent eval level-kingston-warning"]
    assert row["trace_id"] == format(root.context.trace_id, "032x")
    roles = [s.attributes["wq.call_role"] for s in spans if s.name.startswith("chat ")]
    assert roles == ["agent", "agent", "agent", "output_judge"]     # no eval judge
    assert {s.context.trace_id for s in spans} == {root.context.trace_id}
