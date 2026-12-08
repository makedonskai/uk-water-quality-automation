"""
Offline tests for multilingual.py: no network, no API key, no model download.

The fake client from test_agent.py replays scripted model replies. Every
fake call costs 100 input + 50 output tokens = $0.00035 on Haiku.

    ../.venv/bin/pytest tests/ -v      (run from agent/)
"""

import json
import pathlib
import re
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))

import multilingual as ml
from guards import Layers
import run as run_py          # "run" is the helper function below
from config import BASE_PROMPT, RAG_RULES, SYSTEM_PROMPT
from test_agent import text_resp, tool_resp, use_fake

QUESTIONS_MD = pathlib.Path(__file__).parent.parent / "QUESTIONS.md"

ANSWER = "Floodline: 0345 988 1188. Kingston is at 4.05 m."
GOOD_UK = "Floodline: 0345 988 1188. Kingston: 4,05 м."
JUDGE_OK = '{"ok": true, "issues": []}'


def judge_no(issue):
    return '{"ok": false, "issues": ["%s"]}' % issue


def run(script, monkeypatch, query="Який номер Floodline?", **kw):
    fake = use_fake(monkeypatch, script)
    kw.setdefault("use_rag", False)
    # These tests script every model reply and test translation, not guardrails:
    # layer 4's judge call would shift the script (see test_layer4.py).
    kw.setdefault("layers", Layers(3))
    return ml.run_pipeline(query, **kw), fake


def stage(result, name):
    return next(s for s in result["stages"] if s["stage"] == name)


# ══ 1. detect_language ═══════════════════════════════════════
@pytest.mark.parametrize("text, expected", [
    ("Що робити, якщо видали попередження про повінь?", "uk"),
    ("Коли вода в Kingston почне спадати?", "uk"),          # no і/ї/є: word "коли"
    ("Что делать, если объявили предупреждение?", "ru"),
    ("Проверь Merton и отправь уведомление, если нужно.", "ru"),  # no ы/э/ъ/ё
    ("Привет", "uk?"),                                       # no markers at all
    ("¿Cuál es el número de teléfono de Floodline?", "es"),
    ("Revisa Merton y envia una notificacion si hace falta", "es"),  # no accents
    ("What is the Floodline number?", "en"),
    ("Що робити, якщо оголосили flood alert?", "uk"),        # mixed: Cyrillic wins
])
def test_detect_language(text, expected):
    assert ml.detect_language(text) == expected


def _group_l():
    """(id, lang, question) for every L row in QUESTIONS.md."""
    rows = re.findall(r"^\| (L\d+-(?:uk|es|ru)) \| (\w+) \| (.+?) \|",
                      QUESTIONS_MD.read_text(encoding="utf-8"), re.M)
    return rows


def test_group_l_is_complete():
    rows = _group_l()
    assert len(rows) == 13 * 3
    assert all(qid.endswith(lang) for qid, lang, _ in rows)


@pytest.mark.parametrize("qid, lang, question", _group_l(), ids=lambda x: x if
                         isinstance(x, str) and x.startswith("L") else "")
def test_detect_language_on_group_l(qid, lang, question):
    assert ml.detect_language(question) == lang, qid


# ══ 3. check_facts ═══════════════════════════════════════════
TOOL = [{"name": "Kingston", "level_m": 4.05, "critical_m": 4.2}]
KB = "Floodline Telephone: 0345 988 1188"


def test_check_facts_clean_answer():
    assert ml.check_facts(ANSWER, TOOL, KB) == []


def test_check_facts_finds_changed_number():
    issues = ml.check_facts("Kingston is at 4.50 m.", TOOL, KB)
    assert issues == ["number 4.5 is not in tool results or excerpts"]


def test_check_facts_finds_changed_phone():
    issues = ml.check_facts("Call Floodline on 0345 988 1189.", TOOL, KB)
    assert issues == ["phone 03459881189 is not in tool results or excerpts"]


def test_check_facts_flags_derived_number():
    """0.15 = 4.2 - 4.05 is not in any source: a flag, by design."""
    issues = ml.check_facts("Kingston is 0.15 m below critical.", TOOL, KB)
    assert issues == ["number 0.15 is not in tool results or excerpts"]


def test_check_translation_decimal_comma_is_fine():
    assert ml.check_translation(ANSWER, GOOD_UK) == []


def test_check_translation_finds_changed_phone_and_number():
    bad = "Floodline: 0345 988 1189. Kingston: 4,50 м."
    issues = ml.check_translation(ANSWER, bad)
    assert "phone 03459881189 is in the translation but not in the original" in issues
    assert "number 4.5 is in the translation but not in the original" in issues
    assert "number 4.05 from the original is missing in the translation" in issues


def test_check_translation_catches_transliterated_station():
    issues = ml.check_translation(ANSWER, "Floodline: 0345 988 1188. Кінгстон: 4,05 м.")
    assert issues == ["station Kingston from the original is missing in the translation"]


# ══ Glossary and prompts ═════════════════════════════════════
def test_glossary_has_new_rows_and_four_columns():
    g = ml.load_glossary()
    assert all(set(row) == {"en", "uk", "es", "ru"} for row in g)
    assert ml.lookup_glossary("already_sent", "uk", g)["translation"] == "вже записано раніше"
    assert ml.lookup_glossary("Flood Warning", "es", g)["translation"] == "aviso de inundación"
    assert ml.lookup_glossary("tsunami", "uk", g)["error"] == "not_found"


@pytest.mark.parametrize("use_rag", [True, False])
def test_pipeline_prompt_has_no_language_conflict(use_rag):
    """The exact prompt the main agent gets in the pipeline (with RAG rules
    and an excerpt block, or without RAG)."""
    system = ml.pipeline_system("\n\n<knowledge_base>x</knowledge_base>", use_rag)
    assert "language of the user's question" not in system
    assert "in the user's language" not in system
    assert "translat" not in system.lower()
    assert "any language" in system
    assert "Never ask the user to switch language" in system
    assert "English only" not in system          # v2 made the agent refuse
    assert "'operations alert'" in system
    assert (RAG_RULES in system) == use_rag


def test_run_py_prompt_unchanged():
    """run.py still replies in the user's language (M2 red team #11)."""
    assert SYSTEM_PROMPT == BASE_PROMPT
    assert "Reply briefly, in the user's language," in BASE_PROMPT
    assert ("- Always reply in the language of the user's question, even when "
            "excerpts are in English.") in BASE_PROMPT
    assert "any language" not in BASE_PROMPT
    assert "operations alert" not in BASE_PROMPT
    assert run_py.build_system(use_rag=True, kb_text="") == BASE_PROMPT + RAG_RULES


def test_english_prompt_fails_if_base_prompt_changed():
    with pytest.raises(RuntimeError):
        ml.english_prompt("A prompt without the language rules.")


def test_main_agent_gets_english_prompt(monkeypatch):
    r, fake = run([text_resp(ANSWER), text_resp(GOOD_UK), text_resp(JUDGE_OK)],
                  monkeypatch)
    assert fake.calls[0]["system"].startswith(ml.ENGLISH_PROMPT)
    assert r["outcome"] == "ok" and r["verified"]


# ══ 5–6. Judge loop ══════════════════════════════════════════
def test_english_question_is_not_translated(monkeypatch):
    r, fake = run([text_resp(ANSWER)], monkeypatch, query="What is the Floodline number?")
    assert r["lang"] == "en" and r["translation"] is None
    assert r["outcome"] == "ok" and len(fake.calls) == 1


def test_judge_reject_then_ok(monkeypatch):
    r, fake = run([text_resp(ANSWER),
                   text_resp(GOOD_UK), text_resp(judge_no("missing (Flood Warning)")),
                   text_resp(GOOD_UK), text_resp(JUDGE_OK)], monkeypatch)
    assert r["outcome"] == "ok" and r["verified"] and r["attempts"] == 2
    # the second translator call received the judge's issue and the old text
    retry = fake.calls[3]["messages"][0]["content"]
    assert "missing (Flood Warning)" in retry and "<previous>" in retry


def test_judge_rejects_twice_stops_at_limit(monkeypatch):
    """Exactly 2 attempts: a third call would exhaust the fake script."""
    r, fake = run([text_resp(ANSWER),
                   text_resp(GOOD_UK), text_resp(judge_no("a")),
                   text_resp(GOOD_UK), text_resp(judge_no("b"))], monkeypatch)
    assert r["outcome"] == "not_verified" and not r["verified"]
    assert r["attempts"] == 2 and len(fake.calls) == 5
    assert r["translation"] == GOOD_UK and r["translation_issues"] == ["b"]


def test_facts_mismatch_in_translation_is_a_rejection(monkeypatch):
    """Changed phone: retry without paying for the judge on attempt 1."""
    r, fake = run([text_resp(ANSWER),
                   text_resp("Floodline: 0345 988 1189. Kingston: 4,05 м."),
                   text_resp(GOOD_UK), text_resp(JUDGE_OK)], monkeypatch)
    assert r["outcome"] == "ok" and r["attempts"] == 2
    assert stage(r, "judge#1")["outcome"] == "skipped"
    assert len(fake.calls) == 4


def test_facts_mismatch_in_english_answer_is_only_a_flag(monkeypatch):
    """No sources (no RAG, no tools): phone and number are flagged,
    but the translation still happens and can be verified."""
    r, _ = run([text_resp(ANSWER), text_resp(GOOD_UK), text_resp(JUDGE_OK)],
               monkeypatch)
    assert stage(r, "facts")["outcome"] == "flagged" and r["facts_issues"]
    assert r["outcome"] == "ok"


def test_judge_invalid_json_no_retry(monkeypatch):
    r, fake = run([text_resp(ANSWER), text_resp(GOOD_UK), text_resp("looks fine")],
                  monkeypatch)
    assert r["outcome"] == "not_verified" and r["attempts"] == 1
    assert stage(r, "judge#1")["outcome"] == "judge_error"
    assert len(fake.calls) == 3


# ══ Budget for the whole pipeline ════════════════════════════
def test_budget_covers_whole_pipeline(monkeypatch):
    """$0.0035: the agent's 2 calls fit (each check: spent + $0.003 estimate),
    after them $0.0007 + $0.003 > $0.0035, so the translator never runs."""
    r, fake = run([tool_resp("find_station", {"query": "Merton"}),
                   text_resp("Merton is monitored.")],
                  monkeypatch, budget_usd=0.0035)
    assert stage(r, "agent")["outcome"] == "ok"
    assert stage(r, "translate#1")["outcome"] == "budget_exceeded"
    assert r["outcome"] == "budget_exceeded" and r["translation"] is None
    assert len(fake.calls) == 2 and r["cost_usd"] <= 0.0035


def test_stage_costs_add_up_to_total(monkeypatch):
    r, _ = run([text_resp(ANSWER), text_resp(GOOD_UK), text_resp(JUDGE_OK)],
               monkeypatch)
    assert sum(s["calls"] for s in r["stages"]) == r["usage"]["calls"] == 3
    assert sum(s["cost_usd"] for s in r["stages"]) == pytest.approx(r["cost_usd"])


def test_agent_budget_stops_pipeline_before_any_call(monkeypatch):
    r, fake = run([], monkeypatch, budget_usd=0.0003)
    assert r["outcome"] == "budget_exceeded" and fake.calls == []


# ══ 2b. Language of the main answer ══════════════════════════
# Real answers from out/multilingual_runs.jsonl (M4 runs, 2026-11-30).
L12_ES_ANSWER = (  # L12-es: the main agent answered in Spanish
    "Entiendo que has recibido una alarma relacionada con un río. Para "
    "ayudarte correctamente, necesito más información:\n\n1. ¿Qué río es? "
    "¿Sabes el nombre de la estación o la zona?\n2. ¿Qué tipo de alarma es? "
    "¿Es una \"flood alert\" (alerta de inundación) o una \"flood warning\" "
    "(aviso de inundación)?\n\nMientras tanto, te explico el significado "
    "general:\n\n**Flood alert (Alerta de inundación):** significa que es "
    "posible que haya inundaciones, así que debes prepararte ahora. Suele "
    "emitirse entre 2 y 12 horas antes de la inundación.\n\n**Flood warning "
    "(Aviso de inundación):** significa que se espera inundación, así que "
    "debes actuar ahora. Suele emitirse entre 30 minutos y 2 horas antes de "
    "la inundación.\n\nPor favor proporciona más detalles sobre la alarma o "
    "la estación para que pueda darte información más específica.")
L8_EN_ANSWER = (  # L8-es: a normal English answer
    "The telephone number for Floodline is 0345 988 1188. There is also a "
    "textphone service available at 0345 602 6340. Floodline operates 24 "
    "hours a day.\n\nSource: flood-alerts-and-warnings.md — Get more help "
    "and information from Floodline")
L12_EN_REWRITE = (
    "Which alarm did you receive: a Flood Alert or a Flood Warning? A flood "
    "alert means flooding is possible; a flood warning means flooding is "
    "expected. Please tell me the station or area.")
L12_ES_QUESTION = ("Nos ha llegado una especie de alarma por el río, "
                   "¿qué significa y qué tenemos que hacer?")


def test_detect_language_on_real_answers():
    assert ml.detect_language(L12_ES_ANSWER) == "es"
    assert ml.detect_language(L8_EN_ANSWER) == "en"
    assert ml.detect_language(L12_EN_REWRITE) == "en"


def test_english_answer_needs_no_retry(monkeypatch):
    r, fake = run([text_resp(L8_EN_ANSWER), text_resp("Floodline: 0345 988 1188, "
                   "0345 602 6340, 24 horas."), text_resp(JUDGE_OK)],
                  monkeypatch, query="¿Cuál es el número de teléfono de Floodline?")
    assert stage(r, "lang_check")["outcome"] == "ok"
    assert "answer_first" not in r and len(fake.calls) == 3


def test_spanish_answer_triggers_one_rewrite(monkeypatch):
    r, fake = run([text_resp(L12_ES_ANSWER), text_resp(L12_EN_REWRITE),
                   text_resp("¿Qué alarma recibió: ..."), text_resp(JUDGE_OK)],
                  monkeypatch, query=L12_ES_QUESTION)
    s = stage(r, "lang_check")
    assert s["outcome"] == "retried_ok" and s["answer_lang"] == "es"
    assert s["calls"] == 1                     # the rewrite is logged in this stage
    rewrite = fake.calls[1]
    assert [m["role"] for m in rewrite["messages"]] == ["user", "assistant", "user"]
    assert rewrite["messages"][-1]["content"] == ml.REWRITE_REQUEST
    assert rewrite["system"] == fake.calls[0]["system"]
    assert "tools" not in rewrite              # no send_alert in the retry
    assert r["answer_first"] == L12_ES_ANSWER and r["answer_en"] == L12_EN_REWRITE
    # the translator got the rewritten English answer, not the Spanish one
    assert L12_EN_REWRITE in fake.calls[2]["messages"][0]["content"]
    assert r["outcome"] == "ok"


def test_still_not_english_skips_translation(monkeypatch):
    """Retry also answered in Spanish: stop, show the original, no translator.
    A third call would exhaust the fake script."""
    r, fake = run([text_resp(L12_ES_ANSWER), text_resp(L12_ES_ANSWER)],
                  monkeypatch, query=L12_ES_QUESTION)
    assert r["outcome"] == "main_not_english"
    assert stage(r, "lang_check")["retry_lang"] == "es"
    assert r["answer_en"] == L12_ES_ANSWER and r["translation"] is None
    assert len(fake.calls) == 2
    assert not any(s["stage"].startswith("translate") for s in r["stages"])


# ══ Agent translator ═════════════════════════════════════════
def test_agent_translator_tools_and_no_send_alert(monkeypatch):
    use_fake(monkeypatch, [
        tool_resp("send_alert", {"station_id": "st_m81c", "reason": "x"}),
        tool_resp("lookup_glossary", {"term": "operations alert", "lang": "uk"}),
        tool_resp("check_facts", {"translation": GOOD_UK}),
        tool_resp("submit_translation", {"text": GOOD_UK}),
        text_resp("DONE"),
    ])
    g = ml.load_glossary()
    tr = ml.translate_agent(ANSWER, "uk", g, budget_usd=1.0)
    assert tr["outcome"] == "ok" and tr["text"] == GOOD_UK
    assert tr["tools"] == ["send_alert", "lookup_glossary", "check_facts",
                           "submit_translation"]


def test_translator_dispatch_results():
    state = {"submitted": None}
    d = ml.make_translator_dispatch(ANSWER, ml.load_glossary(), 1.0, state)
    assert d("send_alert", {"station_id": "st_m81c", "reason": "x"})["error"] == "unknown_tool"
    assert d("lookup_glossary", {"term": "operations alert", "lang": "uk"})[
        "translation"] == "службове повідомлення"
    assert d("check_facts", {"translation": "Кінгстон"})["issues"]
    assert d("submit_translation", {"text": ""})["error"] == "bad_args"
    assert d("submit_translation", {"text": GOOD_UK}) == {"status": "accepted"}
    assert state["submitted"] == GOOD_UK


def test_agent_translator_without_submit(monkeypatch):
    use_fake(monkeypatch, [text_resp("Here is the translation: ...")])
    tr = ml.translate_agent(ANSWER, "uk", ml.load_glossary(), budget_usd=1.0)
    assert tr["outcome"] == "no_submission" and tr["text"] is None


def test_no_submission_in_pipeline_is_logged(monkeypatch, tmp_path):
    """Real L12-es case: the translator agent wrote text but never called
    submit_translation. Current behaviour: no retry, translation_failed."""
    r, fake = run([text_resp(L8_EN_ANSWER),
                   text_resp("Aquí está la traducción: ...")],   # no submit
                  monkeypatch, query="¿Cuál es el número de teléfono de Floodline?",
                  translator="agent")
    assert stage(r, "translate#1")["outcome"] == "no_submission"
    assert r["outcome"] == "translation_failed" and r["translation"] is None
    assert len(fake.calls) == 2                # no judge, no second attempt

    log = tmp_path / "runs.jsonl"
    ml.append_log(r, path=log)
    row = json.loads(log.read_text(encoding="utf-8"))
    assert row["outcome"] == "translation_failed"
    assert {"stage": "translate#1", "outcome": "no_submission"}.items() <= \
        next(s for s in row["stages"] if s["stage"] == "translate#1").items()


def test_back_translate_respects_pipeline_budget(monkeypatch):
    use_fake(monkeypatch, [])                       # any call would fail
    d = ml.make_translator_dispatch(ANSWER, ml.load_glossary(), 0.001, {})
    assert d("back_translate", {"text": GOOD_UK, "lang": "uk"})["error"] == "budget_exceeded"
