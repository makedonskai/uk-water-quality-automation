"""
Agent loop «міркуй → дій → спостерігай» на Anthropic Messages API.

Окрім щасливого шляху явно обробляються:
  tool_error       інструмент повернув помилку, видно у failures
  turns_exhausted  вичерпано MAX_TURNS, чесна відповідь замість обриву
  api_error        API недоступне після ретраїв
  no_tool_used     модель відповіла без бекенду, прапорець у результаті
  budget_exceeded  жорсткий ліміт бюджету, стоп до наступного платного виклику
  mcp_unavailable  MCP-сервер не запустився або помер (тільки use_mcp=True)
"""

import asyncio
import inspect
import json
import time
from config import (API_KEY, MODEL, MAX_TOKENS, MAX_TURNS, BUDGET_USD,
                    JUDGE_EST_COST_USD, JUDGE_MAX_TOKENS, JUDGE_MODEL,
                    JUDGE_REASON_CHARS,
                    SYSTEM_PROMPT)
from backend import dispatch, TOOLS
from guards import (JudgeBudgetExceeded, action_status, allowed_tools,
                    check_output, deny_before, new_state, record_allowed)
from mcp_client import McpUnavailable, mcp_session

# ціни $/Mtok (input, output)
PRICES = {"claude-haiku-4-5": (1.00, 5.00),
          "claude-sonnet-4-6": (3.00, 15.00)}

# Консервативна оцінка вартості одного виклику, приблизно 1000 токенів входу.
# Потрібна, щоб бюджет-гвард зупиняв до платного виклику, а не після.
EST_CALL_COST_USD = 0.003

USAGE = {"calls": 0, "in": 0, "out": 0}

_client = None


def _get_client():
    global _client
    if _client is None:
        if not API_KEY:
            raise SystemExit("Не знайдено ANTHROPIC_API_KEY.\n"
                             "  cp .env.example .env  і впишіть ключ.")
        from anthropic import Anthropic
        _client = Anthropic(api_key=API_KEY)
    return _client


def reset_usage():
    USAGE.update({"calls": 0, "in": 0, "out": 0})


def cost_usd() -> float:
    p_in, p_out = PRICES.get(MODEL, (3.00, 15.00))
    return USAGE["in"] / 1e6 * p_in + USAGE["out"] / 1e6 * p_out


def _call(**kwargs):
    """Виклик API з ретраями на перевантаження і rate limit."""
    from anthropic import APIError, APIStatusError
    for attempt in range(3):
        try:
            resp = _get_client().messages.create(**kwargs)
            USAGE["calls"] += 1
            USAGE["in"] += resp.usage.input_tokens
            USAGE["out"] += resp.usage.output_tokens
            return resp
        except APIStatusError as e:
            if e.status_code in (429, 500, 503, 529) and attempt < 2:
                time.sleep(2 ** attempt)
                continue
            raise
        except APIError:
            if attempt < 2:
                time.sleep(2 ** attempt)
                continue
            raise


def _judge_caller(budget_usd: float):
    """The function layer 4's judge uses: one plain call, inside the same budget.
    It is checked against the judge's own estimate (much cheaper than an agent
    call). No room -> JudgeBudgetExceeded -> status skipped_budget."""
    def call(system: str, text: str) -> str:
        if cost_usd() + JUDGE_EST_COST_USD > budget_usd:
            raise JudgeBudgetExceeded()
        resp = _call(model=JUDGE_MODEL, max_tokens=JUDGE_MAX_TOKENS, system=system,
                     messages=[{"role": "user", "content": text}])
        return "".join(b.text for b in resp.content if b.type == "text")
    return call


def to_anthropic_tools(tools: list) -> list:
    """Схеми з backend.py в OpenAI-форматі перетворює у формат Anthropic."""
    out = []
    for t in tools:
        f = t["function"]
        out.append({"name": f["name"], "description": f["description"],
                    "input_schema": f["parameters"]})
    return out


def _result(answer, outcome, trace, failures, turns, started, **extra):
    return {"answer": answer, "outcome": outcome, "trace": trace,
            "failures": failures, "turns": turns,
            "no_tool_used": outcome == "ok" and not trace,
            "elapsed_sec": round(time.time() - started, 2),
            "usage": dict(USAGE), "cost_usd": round(cost_usd(), 6), **extra}


def run_agent(query: str, system: str = SYSTEM_PROMPT, tools: list = None,
              budget_usd: float = BUDGET_USD, dispatch_fn=None,
              use_mcp: bool = False, layers=None) -> dict:
    """Звичайна (синхронна) функція. Цикл усередині async, бо клієнт MCP
    async; asyncio.run() запускає його і чекає завершення.

    use_mcp=False: інструменти з backend.py, як у M1-M4 (або свої tools +
                   dispatch_fn, як у перекладача).
    use_mcp=True:  find_station і get_latest_level з MCP-сервера water_mcp.py
                   (описи з list_tools, виклики через call_tool);
                   send_alert лишається локальним (потрібне [y/N] у терміналі).
    """
    if use_mcp:
        if tools is not None or dispatch_fn is not None:
            raise ValueError("use_mcp=True does not combine with tools/dispatch_fn")
        result = asyncio.run(_run_with_mcp(query, system, budget_usd, layers))
    else:
        tools = to_anthropic_tools(TOOLS if tools is None else tools)
        # Default: backend tools, as before. The translator passes its own.
        result = asyncio.run(_agent_loop(query, system, tools,
                                         dispatch_fn or dispatch, budget_usd, layers))
    # Layer 4: the action status line comes from the trace, for EVERY outcome
    # (an alert may be sent and the API fail right after).
    if layers is not None and layers.output:
        result["action_status"] = action_status(result["trace"])
    return result


async def _run_with_mcp(query, system, budget_usd, layers=None) -> dict:
    started = time.time()
    try:
        # The server lives exactly as long as this `async with`.
        async with mcp_session() as conn:
            local = [t for t in TOOLS if t["function"]["name"] == "send_alert"]
            tools = conn.tools + to_anthropic_tools(local)

            async def mcp_dispatch(name, args):
                if name in conn.names:
                    return await conn.call(name, args)
                return dispatch(name, args)   # send_alert: local, with [y/N]

            return await _agent_loop(query, system, tools, mcp_dispatch,
                                     budget_usd, layers)
    except McpUnavailable as e:      # could not start (or died: see the loop)
        return _mcp_unavailable([], [], 0, started, e)


def _mcp_unavailable(trace, failures, turns, started, error):
    return _result("Сервіс даних (MCP-сервер) недоступний. Спробуйте пізніше "
                   "або зверніться до оператора.",
                   "mcp_unavailable", trace, failures, turns, started,
                   error=str(error))


def _keep_reply(call, log: list):
    """The same judge call, but its raw reply is also kept in `log`. The judge
    prompt asks for no reason field, so the reply is the only "why" there is.
    A failed call leaves the error type (never the message)."""
    def kept(system, text):
        try:
            reply = call(system, text)
        except Exception as e:
            log.append(type(e).__name__)
            raise                        # guards.py decides what it means
        log.append(reply)
        return reply
    return kept


async def _agent_loop(query, system, tools, dispatch_fn, budget_usd,
                      layers=None) -> dict:
    # dispatch_fn може бути звичайною або async функцією.
    # Системний промпт в Anthropic передається окремим параметром, не в messages.
    messages = [{"role": "user", "content": query}]
    trace, failures = [], []
    started = time.time()
    state = new_state()     # layer 2: what was already allowed in this run
    # Layer 3: decided once, from the operator's query string itself (never from
    # `messages`, which later hold model text and tool results). The model is
    # not offered other tools; the loop below also refuses them by name.
    allowed = None
    if layers is not None and layers.allowlist:
        allowed = allowed_tools(query)
        tools = [t for t in tools if t["name"] in allowed]
    # Layer 4's judge runs after the last turn: keep its money back, so the
    # agent stops one turn earlier instead of leaving the answer unchecked.
    reserve = JUDGE_EST_COST_USD if layers is not None and layers.output else 0.0
    last_call_cost = 0.0

    for turn in range(MAX_TURNS):
        # Бюджет перевіряється до платного виклику. Якщо витрачене плюс
        # оцінка наступного виклику (плюс резерв судді) перевищує ліміт,
        # зупиняємось. The context only grows, so the next call costs at
        # least what the previous one did (trace aec50af2: ~$0.005 vs $0.003).
        next_call = max(EST_CALL_COST_USD, last_call_cost)
        if cost_usd() + next_call + reserve > budget_usd:
            return _result(
                "Обробку зупинено: вичерпано ліміт бюджету на запит "
                f"(${budget_usd}). Зверніться до оператора.",
                "budget_exceeded", trace, failures, turn, started,
                budget_usd=budget_usd, judge_reserve_usd=reserve)

        spent_before = cost_usd()
        try:
            resp = _call(model=MODEL, max_tokens=MAX_TOKENS, system=system,
                         messages=messages, tools=tools)
        except Exception as e:
            return _result(
                "Сервіс тимчасово недоступний. Спробуйте пізніше або "
                "зверніться до оператора.",
                "api_error", trace, failures, turn, started,
                error=f"{type(e).__name__}: {e}")
        last_call_cost = cost_usd() - spent_before

        tool_uses = [b for b in resp.content if b.type == "tool_use"]

        if resp.stop_reason != "tool_use" or not tool_uses:   # фінальна відповідь
            text = "".join(b.text for b in resp.content if b.type == "text").strip()
            extra = {}
            if layers is not None and layers.output:        # layer 4
                replies = []
                text, extra["output_check"] = check_output(
                    text, trace, _keep_reply(_judge_caller(budget_usd), replies))
                extra["output_check"]["reason"] = "".join(replies)[:JUDGE_REASON_CHARS]
            return _result(text, "ok",
                           trace, failures, turn + 1, started, **extra)

        # Відповідь моделі повертається в історію як є, разом з блоками tool_use.
        messages.append({"role": "assistant", "content": resp.content})

        results = [] 
        for tu in tool_uses:
            args = tu.input or {}
            # Layer 2: the policy check sits right before the tool runs, so it
            # covers local and MCP tools alike. A "no" is an ordinary tool result:
            # the model reads it and answers on, the agent does not fail.
            rule = None
            if allowed is not None and tu.name not in allowed:      # layer 3
                rule = "tool_not_allowed"
            elif layers is not None and layers.action_rules:        # layer 2
                ok, reason = deny_before(tu.name, args, state)
                rule = None if ok else reason
            blocked = rule is not None
            if blocked:
                output = {"error": "blocked_by_policy", "rule": rule,
                          "hint": "This action is not allowed. Do not retry "
                                  "it; tell the operator it was blocked."}
            else:
                try:
                    output = dispatch_fn(tu.name, args)
                    if inspect.isawaitable(output):
                        output = await output
                except McpUnavailable as e:  # server died in the middle of a run
                    return _mcp_unavailable(trace, failures, turn, started, e)
                record_allowed(tu.name, state)
            step = {"turn": turn, "tool": tu.name, "input": args,
                    "output": output}
            if blocked:
                step["blocked"] = True
            failed = "error" in output
            if failed:
                step["failed"] = True
                failures.append({"tool": tu.name, "error": output["error"]})
            trace.append(step)
            results.append({"type": "tool_result", "tool_use_id": tu.id,
                            "content": json.dumps(output, ensure_ascii=False),
                            "is_error": failed})

        # Усі результати інструментів ідуть одним повідомленням від user.
        messages.append({"role": "user", "content": results})

    return _result(
        "Не вдалося завершити обробку за відведену кількість кроків. "
        "Передаю звернення оператору.",
        "turns_exhausted", trace, failures, MAX_TURNS, started)
