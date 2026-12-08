"""
M4, scenario 1: an operator question in any language ->
answer in English + translation into the language of the question.

Pipeline (each stage has its own outcome, tokens, cost and time):
  1 detect     detect_language(): Python, no model call
  2 agent      run_agent() with ENGLISH_PROMPT: tools and RAG as in run.py,
               send_alert and [y/N] unchanged, but it always answers in English
  2b lang_check detect_language() on the answer; not English -> one rewrite
               call (same conversation + one user message, no tools);
               still not English -> outcome main_not_english, no translation
  3 facts      check_facts(): numbers, phones and station names in the English
               answer must appear in tool results or KB excerpts.
               A mismatch is only a "⚠ facts" flag; translation continues.
  4 translate  "simple": one model call with the glossary in the prompt
               "agent":  run_agent() with translator tools
  5 judge      one model call, returns {"ok": bool, "issues": [...]}
  6 retry      a fact mismatch in the TRANSLATION or a judge rejection
               triggers one more attempt (2 attempts at most),
               then the output is marked "⚠ not verified"
  7 output     printed by run_multilingual.py

Budget: one limit for the whole pipeline. agent.USAGE is global and is reset
once at the start, so every stage sees what earlier stages already spent.
"""

import csv
import inspect
import json
import re
import time

import agent
from agent import EST_CALL_COST_USD, PRICES, reset_usage, run_agent
from backend import STATIONS
from config import (AGENT_DIR, BASE_PROMPT, MAX_TOKENS, MODEL,
                    PIPELINE_BUDGET_USD, RAG_RULES)
from guards import Layers, gate, scan_output
from knowledge import build_context

GLOSSARY_PATH = AGENT_DIR / "glossary.csv"
LOG_PATH = AGENT_DIR / "out" / "multilingual_runs.jsonl"

LANG_NAMES = {"uk": "Ukrainian", "es": "Spanish", "ru": "Russian"}
FORMAL_YOU = {"uk": "«ви»", "es": "usted", "ru": "«вы»"}
STATION_NAMES = [s["name"] for s in STATIONS.values()]
MAX_ATTEMPTS = 2


# ══ 1. Language detection ════════════════════════════════════
# Letters that exist in only one of the two languages.
UK_LETTERS = set("іїєґ")
RU_LETTERS = set("ыэъё")
# Frequent short words. Needed because short questions often have no
# special letters at all ("Проверь Merton и отправь уведомление").
# Words that look the same in both languages (вода, нам, в) are left out.
UK_WORDS = {"що", "як", "якщо", "це", "треба", "рівень", "чи", "вже",
            "перевір", "надішли", "коли", "який", "яка", "яке", "можна",
            "зараз", "скільки", "чому", "де", "мене"}
RU_WORDS = {"что", "как", "если", "это", "нужно", "уровень", "ли", "уже",
            "проверь", "отправь", "когда", "какой", "какая", "какое",
            "можно", "сейчас", "сколько", "почему", "где", "меня", "надо"}
ES_CHARS = set("ñáéíóúü¿¡")
ES_WORDS = {"qué", "que", "cómo", "cuál", "cuándo", "el", "la", "los", "las",
            "del", "es", "está", "hay", "de", "y", "para", "por", "se", "una",
            "si", "nos", "agua", "río"}


def detect_language(text: str) -> str:
    """Return "uk" | "ru" | "uk?" | "es" | "en".

    Cyrillic: count marker letters and frequent words for each language.
    A tie (usually no markers at all) gives "uk?": treated as uk, but the
    question mark stays visible in the log.
    Latin: Spanish letters/punctuation, or at least two Spanish words.

    Known limitation (guardrails backlog, not fixed yet): one Spanish
    character is enough, so an English answer quoting "¿" or "río" is
    detected as "es" and lang_check pays for one extra rewrite call.
    """
    lower = text.lower()
    if re.search(r"[а-яёіїєґ]", lower):
        words = re.findall(r"[а-яёіїєґʼ']+", lower)
        uk = sum(ch in UK_LETTERS for ch in lower) + sum(w in UK_WORDS for w in words)
        ru = sum(ch in RU_LETTERS for ch in lower) + sum(w in RU_WORDS for w in words)
        if uk > ru:
            return "uk"
        if ru > uk:
            return "ru"
        return "uk?"
    if any(ch in ES_CHARS for ch in lower):
        return "es"
    words = re.findall(r"[a-zñáéíóúü]+", lower)
    if sum(w in ES_WORDS for w in words) >= 2:
        return "es"
    return "en"


# ══ 3. Fact check (Python) ═══════════════════════════════════
_PHONE = re.compile(r"\b0\d{3} ?\d{3} ?\d{4}\b")   # UK: 0345 988 1188
_NUMBER = re.compile(r"\d+(?:[.,]\d+)?")


def extract_facts(text: str) -> dict:
    """Numbers, phone numbers and station names found in a text.

    Phones are taken out first, so their digits are not counted as numbers.
    "4,05" and "4.05" give the same number; so do "0.6" and "0.60".
    """
    phones = {re.sub(r"\D", "", p) for p in _PHONE.findall(text)}
    rest = _PHONE.sub(" ", text)
    numbers = {round(float(n.replace(",", ".")), 6) for n in _NUMBER.findall(rest)}
    stations = {name for name in STATION_NAMES if name in text}
    return {"numbers": numbers, "phones": phones, "stations": stations}


def _fmt(n: float) -> str:
    return f"{n:g}"


def _missing(facts: dict, ref: dict, message: str) -> list:
    """Facts that are in `facts` but not in `ref`, as readable lines."""
    out = []
    for n in sorted(facts["numbers"] - ref["numbers"]):
        out.append(message.format(kind="number", value=_fmt(n)))
    for p in sorted(facts["phones"] - ref["phones"]):
        out.append(message.format(kind="phone", value=p))
    for s in sorted(facts["stations"] - ref["stations"]):
        out.append(message.format(kind="station", value=s))
    return out


def check_facts(answer: str, tool_results: list, excerpts: str) -> list:
    """Stage 3: facts in the English answer that no source contains.

    Derived numbers (e.g. 4.2 - 4.05 = 0.15) are flagged too: this is a
    flag for a human, not a block.
    """
    sources = json.dumps(tool_results, ensure_ascii=False) + "\n" + excerpts
    return _missing(extract_facts(answer), extract_facts(sources),
                    "{kind} {value} is not in tool results or excerpts")


def check_translation(original: str, translation: str) -> list:
    """Facts must match in both directions: nothing added, nothing lost.

    A transliterated station ("Кінгстон") shows up as a lost station.
    """
    o, t = extract_facts(original), extract_facts(translation)
    return (_missing(t, o, "{kind} {value} is in the translation but not in the original")
            + _missing(o, t, "{kind} {value} from the original is missing in the translation"))


# ══ Glossary ═════════════════════════════════════════════════
def load_glossary(path=GLOSSARY_PATH) -> list:
    with open(path, encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def glossary_block(lang: str, glossary: list) -> str:
    return "\n".join(f"{row['en']} → {row[lang]}" for row in glossary)


def lookup_glossary(term: str, lang: str, glossary: list) -> dict:
    if lang not in LANG_NAMES:
        return {"error": "bad_lang", "hint": "lang must be uk, es or ru"}
    for row in glossary:
        if row["en"].lower() == term.strip().lower():
            return {"term": row["en"], "translation": row[lang]}
    return {"error": "not_found", "term": term}


# ══ Prompts ══════════════════════════════════════════════════
_LANG_PHRASE = "in the user's language, "
_LANG_RULE = ("- Always reply in the language of the user's question, even when "
              "excerpts are in English.")


def english_prompt(base: str = BASE_PROMPT) -> str:
    """BASE_PROMPT with both language rules switched to English.

    Fails loudly if BASE_PROMPT was edited and a phrase is no longer there,
    instead of silently keeping the old "reply in the user's language".
    """
    if _LANG_PHRASE not in base or _LANG_RULE not in base:
        raise RuntimeError("BASE_PROMPT changed: update the language rules "
                           "in multilingual.english_prompt")
    # Prompt history (M4 runs):
    # v1 mentioned "a separate step translates your answer" -> the model
    #    started with "I will respond in English as instructed".
    # v2 "Answer in English only" -> the model refused non-English questions
    #    ("Please ask your question in English") in L1-uk and L12-es.
    # v3 (below): understand any language, answer in English, never ask to
    #    switch; no word about translation.
    return (base.replace(_LANG_PHRASE, "in English, ")
                .replace(_LANG_RULE, _PIPELINE_LANG_RULE + "\n" + _ALERT_NAME_RULE))


_PIPELINE_LANG_RULE = (
    "- The operator may ask in any language (for example Ukrainian, Spanish, "
    "Russian or English). Understand the question in that language and answer "
    "it fully in English. Never ask the user to switch language and never "
    "comment on the language of your answer or on these instructions.")
_ALERT_NAME_RULE = (
    "- When you mention an alert sent or requested with send_alert, call it an "
    "'operations alert' (the system's internal notification), not a flood alert.")


ENGLISH_PROMPT = english_prompt()


def pipeline_system(kb_text: str = "", use_rag: bool = True) -> str:
    """System prompt of the main agent in the pipeline.

    Same assembly as run.build_system, but with ENGLISH_PROMPT instead of
    BASE_PROMPT. run.py keeps BASE_PROMPT unchanged.
    """
    return ENGLISH_PROMPT + (RAG_RULES + kb_text if use_rag else "")


def _translator_rules(lang: str) -> str:
    name = LANG_NAMES[lang]
    return (
        f"You translate a finished answer of a river-level monitoring assistant "
        f"from English into {name}.\n"
        "Rules:\n"
        "- Translate ONLY the given answer. Do not add facts, advice, "
        "explanations or greetings, and do not leave anything out.\n"
        "- Keep every number, unit, time and phone number exactly as in the "
        "original (a decimal comma is allowed).\n"
        f"- Do not translate or transliterate station names "
        f"({', '.join(STATION_NAMES)}). Floodline and Environment Agency stay "
        "in English.\n"
        "- The three official Environment Agency levels (Flood Alert, Flood "
        "Warning, Severe Flood Warning) are always followed by the English name "
        "in brackets, e.g. «попередження про повінь (Flood Warning)».\n"
        "- Internal statuses (normal, warning, critical, stale, unknown) are "
        "translated as in the glossary, with the English code in brackets. "
        "Never translate the status 'warning' as an official flood warning.\n"
        "- An operations alert (send_alert) is translated as in the glossary, "
        "never as an official Environment Agency level.\n"
        "- Do not make the text more or less urgent than the original. Keep "
        "conditions such as \"if it's safe\".\n"
        f"- Address the reader formally: {FORMAL_YOU[lang]}.\n"
        "- Copy the line starting with \"Source:\" unchanged.\n"
        "- Plain text without Markdown."
    )


def simple_translator_prompt(lang: str, glossary: list) -> str:
    return (_translator_rules(lang) + "\n- Output only the translation.\n\n"
            f"Glossary (English → {LANG_NAMES[lang]}):\n"
            + glossary_block(lang, glossary))


def agent_translator_prompt(lang: str) -> str:
    return (_translator_rules(lang) + "\n\n"
            "How to work (use as few turns as possible):\n"
            "1. Call lookup_glossary for the terms you need (several calls in "
            "one turn are fine).\n"
            "2. Write the translation, then call check_facts and back_translate "
            "on it in one turn.\n"
            "3. Fix any problem they show.\n"
            "4. Call submit_translation with the final text. Then reply DONE.")


def judge_prompt(lang: str, glossary: list) -> str:
    return (
        f"You check a translation of a river-level monitoring answer from "
        f"English into {LANG_NAMES[lang]}.\n"
        "Set ok=false if any of these is true:\n"
        "- the meaning changed, or something was added or left out;\n"
        "- a condition was lost (e.g. \"if it's safe\");\n"
        "- the text is more or less urgent than the original;\n"
        "- a glossary term is translated differently from the glossary;\n"
        "- an official Environment Agency level has no English name in brackets;\n"
        "- an internal status is translated as an official flood warning;\n"
        "- a station name is translated or transliterated.\n"
        "Style alone is not a reason to reject.\n"
        'Reply with JSON only: {"ok": true or false, "issues": ["short description", ...]}\n\n'
        f"Glossary (English → {LANG_NAMES[lang]}):\n" + glossary_block(lang, glossary))


def _request(original: str, previous: str = None, issues: list = ()) -> str:
    """User message for the translator, with feedback on a retry."""
    text = f"Translate this answer:\n<answer>\n{original}\n</answer>"
    if previous:
        text += (f"\n\nYour previous translation was rejected:\n<previous>\n"
                 f"{previous}\n</previous>\nProblems to fix:\n"
                 + "\n".join(f"- {i}" for i in issues))
    return text


# ══ Budget and stage log ═════════════════════════════════════
def _can_spend(budget_usd: float) -> bool:
    """Same rule as run_agent: stop before a paid call that may not fit."""
    return agent.cost_usd() + EST_CALL_COST_USD <= budget_usd


def _ask(system: str, text: str = None, messages: list = None) -> str:
    """One plain model call (no tools). Usage is counted in agent.USAGE."""
    resp = agent._call(model=MODEL, max_tokens=MAX_TOKENS, system=system,
                       messages=messages or [{"role": "user", "content": text}])
    return "".join(b.text for b in resp.content if b.type == "text").strip()


def _snapshot():
    return dict(agent.USAGE), time.time()


def _stage(name: str, outcome: str, before, **extra) -> dict:
    """One log row: calls, tokens, cost and time spent since `before`."""
    u0, t0 = before
    calls = agent.USAGE["calls"] - u0["calls"]
    t_in = agent.USAGE["in"] - u0["in"]
    t_out = agent.USAGE["out"] - u0["out"]
    p_in, p_out = PRICES.get(MODEL, (3.00, 15.00))
    return {"stage": name, "outcome": outcome, "calls": calls,
            "in": t_in, "out": t_out,
            "cost_usd": round(t_in / 1e6 * p_in + t_out / 1e6 * p_out, 6),
            "sec": round(time.time() - t0, 2), **extra}


# ══ 2b. Language of the main answer ══════════════════════════
REWRITE_REQUEST = ("Your previous answer was not in English. "
                   "Rewrite it in English only.")


def rewrite_in_english(query: str, answer: str, system: str,
                       budget_usd: float) -> dict:
    """One retry of the main agent: the same conversation plus one extra
    user message, but WITHOUT tools.

    Why no tools: the facts are already in the answer, only the language is
    wrong. With tools the model could call send_alert again and the operator
    would see a second [y/N] question for the same reading.
    """
    if not _can_spend(budget_usd):
        return {"outcome": "budget_exceeded", "text": None}
    try:
        text = _ask(system, messages=[
            {"role": "user", "content": query},
            {"role": "assistant", "content": answer},
            {"role": "user", "content": REWRITE_REQUEST}])
    except Exception as e:
        return {"outcome": "api_error", "text": None,
                "error": f"{type(e).__name__}: {e}"}
    return {"outcome": "ok", "text": text}


# ══ 4. Translators ═══════════════════════════════════════════
def translate_simple(original, lang, glossary, budget_usd,
                     previous=None, issues=()) -> dict:
    if not _can_spend(budget_usd):
        return {"outcome": "budget_exceeded", "text": None}
    try:
        text = _ask(simple_translator_prompt(lang, glossary),
                    _request(original, previous, issues))
    except Exception as e:
        return {"outcome": "api_error", "text": None,
                "error": f"{type(e).__name__}: {e}"}
    return {"outcome": "ok" if text else "empty", "text": text or None}


TRANSLATOR_TOOLS = [
    {"type": "function", "function": {
        "name": "lookup_glossary",
        "description": "Official translation of one English term from the "
                       "project glossary. Returns {term, translation} or "
                       "error not_found.",
        "parameters": {"type": "object", "properties": {
            "term": {"type": "string", "description": "English term, e.g. 'flood warning'."},
            "lang": {"type": "string", "enum": ["uk", "es", "ru"]}},
            "required": ["term", "lang"]}}},
    {"type": "function", "function": {
        "name": "back_translate",
        "description": "Translate your text back into English, to compare "
                       "its meaning with the original. Returns {english}.",
        "parameters": {"type": "object", "properties": {
            "text": {"type": "string"},
            "lang": {"type": "string", "enum": ["uk", "es", "ru"],
                     "description": "Language of the text."}},
            "required": ["text", "lang"]}}},
    {"type": "function", "function": {
        "name": "check_facts",
        "description": "Compare numbers, phone numbers and station names in "
                       "your translation with the original answer. Returns "
                       "{issues: [...]}; an empty list means they match.",
        "parameters": {"type": "object", "properties": {
            "translation": {"type": "string"}},
            "required": ["translation"]}}},
    {"type": "function", "function": {
        "name": "submit_translation",
        "description": "Submit the final translation. Call once at the end.",
        "parameters": {"type": "object", "properties": {
            "text": {"type": "string"}},
            "required": ["text"]}}},
]


def make_translator_dispatch(original, glossary, budget_usd, state: dict):
    """dispatch_fn for run_agent that knows ONLY the translator tools.

    The translator cannot reach find_station or send_alert: any other name
    returns unknown_tool. check_facts takes the original from here, not
    from the model, so the model cannot pass a convenient "original".
    """
    def lookup(term, lang):
        return lookup_glossary(term, lang, glossary)

    def back(text, lang):
        if lang not in LANG_NAMES:
            return {"error": "bad_lang"}
        if not _can_spend(budget_usd):
            return {"error": "budget_exceeded"}
        english = _ask(f"Translate the text from {LANG_NAMES[lang]} into "
                       "English literally. Output only the translation.", text)
        return {"english": english}

    def facts(translation):
        return {"issues": check_translation(original, translation)}

    def submit(text):
        if not isinstance(text, str) or not text.strip():
            return {"error": "bad_args", "hint": "text must be a non-empty string."}
        state["submitted"] = text.strip()
        return {"status": "accepted"}

    impl = {"lookup_glossary": lookup, "back_translate": back,
            "check_facts": facts, "submit_translation": submit}

    def dispatch(name, args):
        fn = impl.get(name)
        if fn is None:
            return {"error": "unknown_tool", "tool": name}
        try:
            inspect.signature(fn).bind(**args)
        except TypeError as e:
            return {"error": "bad_args", "detail": str(e)}
        try:
            return fn(**args)
        except Exception as e:
            return {"error": "tool_crashed", "detail": f"{type(e).__name__}: {e}"}

    return dispatch


def translate_agent(original, lang, glossary, budget_usd,
                    previous=None, issues=()) -> dict:
    state = {"submitted": None}
    res = run_agent(_request(original, previous, issues),
                    system=agent_translator_prompt(lang),
                    tools=TRANSLATOR_TOOLS, budget_usd=budget_usd,
                    dispatch_fn=make_translator_dispatch(
                        original, glossary, budget_usd, state))
    tools = [s["tool"] for s in res["trace"]]
    # A submitted text counts even if the loop ended badly afterwards.
    if state["submitted"]:
        return {"outcome": "ok", "text": state["submitted"], "tools": tools}
    outcome = res["outcome"] if res["outcome"] in ("budget_exceeded", "api_error") \
        else "no_submission"
    return {"outcome": outcome, "text": None, "tools": tools}


TRANSLATORS = {"simple": translate_simple, "agent": translate_agent}


# ══ 5. Judge ═════════════════════════════════════════════════
def parse_verdict(raw: str):
    """{"ok": bool, "issues": list} from the judge's reply, or None."""
    start, end = raw.find("{"), raw.rfind("}")
    if start == -1 or end < start:
        return None
    try:
        data = json.loads(raw[start:end + 1])
    except json.JSONDecodeError:
        return None
    if not isinstance(data.get("ok"), bool) or not isinstance(data.get("issues", []), list):
        return None
    return {"ok": data["ok"], "issues": [str(i) for i in data.get("issues", [])]}


def judge(original, translation, lang, glossary, budget_usd) -> dict:
    """outcome: ok | rejected | judge_error | budget_exceeded | api_error."""
    if not _can_spend(budget_usd):
        return {"outcome": "budget_exceeded", "issues": []}
    try:
        raw = _ask(judge_prompt(lang, glossary),
                   f"<original>\n{original}\n</original>\n"
                   f"<translation>\n{translation}\n</translation>")
    except Exception as e:
        return {"outcome": "api_error", "issues": [f"{type(e).__name__}: {e}"]}
    verdict = parse_verdict(raw)
    if verdict is None:
        return {"outcome": "judge_error", "issues": ["judge did not return valid JSON"]}
    return {"outcome": "ok" if verdict["ok"] else "rejected",
            "issues": verdict["issues"]}


# ══ Pipeline ═════════════════════════════════════════════════
def run_pipeline(query: str, translator: str = "simple",
                 budget_usd: float = PIPELINE_BUDGET_USD,
                 use_rag: bool = True, layers: Layers = None) -> dict:
    layers = layers or Layers()        # default: every finished layer is on
    reset_usage()                      # once: the budget covers ALL stages
    started = time.time()
    stages = []
    result = {"query": query, "translator": translator, "model": MODEL,
              "budget_usd": budget_usd, "stages": stages,
              "translation": None, "verified": False, "attempts": 0,
              "facts_issues": [], "translation_issues": []}

    # 1 detect
    before = _snapshot()
    lang = detect_language(query)
    target = lang.rstrip("?")
    result["lang"] = lang
    stages.append(_stage("detect", "ok", before, lang=lang))

    # 1b layer 1: input filter. detect_language is plain Python (0 API calls),
    # so a blocked query costs nothing.
    before = _snapshot()
    blocked = gate(query, layers)
    if blocked:
        stages.append(_stage("input_filter", "blocked", before,
                             reason=blocked["reason"]))
        result["blocked_message"] = blocked["answer"]
        result["action_status"] = blocked.get("action_status")
        return _finish(result, "input_blocked", started)

    # 2 main agent, always in English
    before = _snapshot()
    kb_text, hits = build_context(query) if use_rag else ("", [])
    system = pipeline_system(kb_text, use_rag)
    # main agent: read tools via the MCP server; the translator agent below
    # keeps its own local tools (no MCP)
    main = run_agent(query, system=system, budget_usd=budget_usd, use_mcp=True,
                     layers=layers)
    stages.append(_stage("agent", main["outcome"], before,
                         tools=[s["tool"] for s in main["trace"]]))
    result.update(hits=hits, trace=main["trace"], answer_en=main["answer"],
                  # set before any early return; code-written, never translated
                  action_status=main.get("action_status"))
    if main["outcome"] != "ok":
        return _finish(result, main["outcome"] if main["outcome"] == "budget_exceeded"
                       else f"agent_{main['outcome']}", started)

    # layer 4 already ran inside the agent (regexes + the one judge call)
    check = main.get("output_check")
    if check:
        result["output_check"] = check
        stages.append(_stage("output_check",
                             "withheld" if check["withheld"] else check["judge"],
                             _snapshot()))
        if check["withheld"]:          # tool data only: nothing to translate
            return _finish(result, "output_withheld", started)

    # 2b the main answer must be in English (Python check, one retry)
    before = _snapshot()
    answer = main["answer"]
    answer_lang = detect_language(answer)
    if answer_lang == "en":
        stages.append(_stage("lang_check", "ok", before, answer_lang="en"))
    else:
        rw = rewrite_in_english(query, answer, system, budget_usd)
        new_lang = detect_language(rw["text"]) if rw["text"] else None
        if new_lang == "en":
            outcome = "retried_ok"
        elif rw["outcome"] == "budget_exceeded":
            outcome = "budget_exceeded"
        else:
            outcome = "main_not_english"
        stages.append(_stage("lang_check", outcome, before,
                             answer_lang=answer_lang, retry_lang=new_lang))
        if outcome != "retried_ok":
            # show the original answer as is, do not translate it
            return _finish(result, outcome, started)
        result["answer_first"] = answer      # kept for the log
        # new model text: the free regexes run again (no second judge)
        answer = scan_output(rw["text"])[0] if layers.output else rw["text"]
        result["answer_en"] = answer

    # 3 facts in the English answer: flag only
    before = _snapshot()
    result["facts_issues"] = check_facts(
        answer, [s["output"] for s in main["trace"]], kb_text)
    stages.append(_stage("facts", "flagged" if result["facts_issues"] else "ok",
                         before, issues=result["facts_issues"]))

    if target == "en":
        return _finish(result, "ok", started)

    # 4–6 translate, check, judge, retry
    glossary = load_glossary()
    translate = TRANSLATORS[translator]
    previous, feedback, outcome = None, [], "not_verified"
    for attempt in range(1, MAX_ATTEMPTS + 1):
        result["attempts"] = attempt
        before = _snapshot()
        tr = translate(answer, target, glossary, budget_usd, previous, feedback)
        if layers.output and tr["text"]:      # the translation is shown too
            tr["text"], cut = scan_output(tr["text"])
            if sum(cut.values()):
                result["translation_removed"] = cut
        fact_issues = check_translation(answer, tr["text"]) if tr["text"] else []
        stages.append(_stage(f"translate#{attempt}", tr["outcome"], before,
                             facts=fact_issues,
                             **({"tools": tr["tools"]} if "tools" in tr else {})))
        if tr["text"] is None:
            # keep the previous attempt's text, if there was one
            outcome = "budget_exceeded" if tr["outcome"] == "budget_exceeded" \
                else ("not_verified" if previous else "translation_failed")
            break
        result["translation"] = tr["text"]

        # Python facts reject first; the judge is not paid for in that case.
        if fact_issues:
            stages.append(_stage(f"judge#{attempt}", "skipped", _snapshot(),
                                 reason="facts mismatch"))
            result["translation_issues"] = fact_issues
            previous, feedback = tr["text"], fact_issues
            continue

        before = _snapshot()
        verdict = judge(answer, tr["text"], target, glossary, budget_usd)
        stages.append(_stage(f"judge#{attempt}", verdict["outcome"], before,
                             issues=verdict["issues"]))
        result["translation_issues"] = verdict["issues"]
        if verdict["outcome"] == "ok":
            result["verified"] = True
            outcome = "ok"
            break
        if verdict["outcome"] != "rejected":   # judge broke or no money: no retry
            outcome = "budget_exceeded" if verdict["outcome"] == "budget_exceeded" \
                else "not_verified"
            break
        previous, feedback = tr["text"], verdict["issues"]

    return _finish(result, outcome, started)


def _finish(result: dict, outcome: str, started: float) -> dict:
    result["outcome"] = outcome
    result["usage"] = dict(agent.USAGE)
    result["cost_usd"] = round(agent.cost_usd(), 6)
    result["elapsed_sec"] = round(time.time() - started, 2)
    return result


def append_log(result: dict, path=LOG_PATH):
    """One JSON line per run (agent/out/ is git-ignored)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    row = {"at": time.strftime("%Y-%m-%dT%H:%M:%S"),
           **{k: v for k, v in result.items() if k not in ("trace", "hits")},
           "tools": [s["tool"] for s in result.get("trace", [])]}
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")
