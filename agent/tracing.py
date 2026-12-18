"""
M7: tracing by the OpenTelemetry GenAI conventions, exported to Langfuse
over OTLP (or printed to the console).

One run gives one trace:
    invoke_agent {name}          the whole run (opened by run.py / run_multilingual.py)
    ├── chat {model}             every model call: agent, layer 4 judge,
    │                            translator, translation judge, back-translate
    └── execute_tool {name}      every tool the agent really ran (MCP and local)

The agent is NOT rewritten. instrument() swaps two functions of the `agent`
module for wrapped versions and uninstrument() puts the originals back:
    agent._call        every model call goes through it  -> chat spans
    agent._agent_loop  gets dispatch_fn as an argument   -> execute_tool spans
With --trace off nothing is swapped, so the agent runs exactly as before.

Not sent: system prompts and knowledge base text. Sent: the query, the shown
answer, tool arguments and tool results (cut to RESULT_MAX_CHARS; EA data is
public).
"""

import base64
import contextlib
import contextvars
import inspect
import json
import os
import sys

import httpx
from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import (BatchSpanProcessor, ConsoleSpanExporter,
                                            SimpleSpanProcessor, SpanExporter,
                                            SpanExportResult)
from opentelemetry.trace import SpanKind, Status, StatusCode

import agent
import guards

MODES = ("off", "console", "langfuse")
RESULT_MAX_CHARS = 2000
TRUNCATED_MARK = "…[truncated]"
FLUSH_TIMEOUT_SEC = 10

# Anthropic prompt caching, as a share of the normal input price.
CACHE_WRITE_X = 1.25      # writing a 5-minute cache entry
CACHE_READ_X = 0.10       # reading from the cache

# Outcomes that mean "something broke", not "the agent said no".
ERROR_OUTCOMES = {"api_error", "mcp_unavailable",
                  "agent_api_error", "agent_mcp_unavailable"}

# What a model call is for, from the start of its system prompt.
# tests/test_tracing.py checks these against the real prompt functions,
# so an edited prompt breaks a test instead of silently becoming "other".
ROLE_PREFIXES = (
    (guards.JUDGE_PROMPT, "output_judge"),                 # M6 layer 4
    ("You translate a finished answer", "translator"),      # M4, simple and agent
    ("You check a translation", "translation_judge"),       # M4 judge
    ("Translate the text from", "back_translate"),          # M4 translator tool
)
AGENT_PROMPT_START = "You are an assistant for the duty operator"

_state = {"provider": None, "tracer": None, "exporter": None,
          "mode": "off", "originals": None}
# Running totals of the current invoke_agent span. asyncio.run copies the
# context into its task, and the dict is shared, so calls made inside the
# agent loop still add to it.
_totals = contextvars.ContextVar("wq_trace_totals", default=None)


# ── setup ─────────────────────────────────────────────────────
class _CountingExporter(SpanExporter):
    """Passes spans on and counts what was not delivered.
    BatchSpanProcessor only logs a failed export; this lets the run say so."""

    def __init__(self, inner):
        self.inner = inner
        self.sent = 0
        self.failed = 0

    def export(self, spans):
        try:
            result = self.inner.export(spans)
        except Exception:
            result = SpanExportResult.FAILURE
        if result == SpanExportResult.SUCCESS:
            self.sent += len(spans)
        else:
            self.failed += len(spans)
        return result

    def shutdown(self):
        self.inner.shutdown()

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        flush = getattr(self.inner, "force_flush", None)
        return flush(timeout_millis) if flush else True


def check_langfuse() -> tuple[str, str]:
    """Check the keys BEFORE any span is exported. Returns (base_url, auth header).
    Stops the run with a clear message otherwise. Never prints key values."""
    public = os.getenv("LANGFUSE_PUBLIC_KEY", "").strip()
    secret = os.getenv("LANGFUSE_SECRET_KEY", "").strip()
    base = (os.getenv("LANGFUSE_BASE_URL") or os.getenv("LANGFUSE_HOST") or "").strip().rstrip("/")
    missing = [name for name, value in (("LANGFUSE_PUBLIC_KEY", public),
                                        ("LANGFUSE_SECRET_KEY", secret),
                                        ("LANGFUSE_BASE_URL (or LANGFUSE_HOST)", base))
               if not value]
    if missing:
        raise SystemExit("--trace langfuse: not set in .env (repo root): "
                         + ", ".join(missing) + ".\n  Run without tracing: --trace off")
    auth = "Basic " + base64.b64encode(f"{public}:{secret}".encode()).decode()
    try:
        r = httpx.get(f"{base}/api/public/projects",
                      headers={"Authorization": auth}, timeout=10)
    except httpx.HTTPError as e:
        raise SystemExit(f"--trace langfuse: Langfuse is not reachable at {base} "
                         f"({type(e).__name__}). Check LANGFUSE_BASE_URL and the network.")
    if r.status_code in (401, 403):
        raise SystemExit(f"--trace langfuse: Langfuse rejected the keys (HTTP {r.status_code}). "
                         "Check LANGFUSE_PUBLIC_KEY / LANGFUSE_SECRET_KEY and that "
                         f"they belong to the region of {base} (EU vs US).")
    if r.status_code != 200:
        raise SystemExit(f"--trace langfuse: unexpected answer from {base} "
                         f"(HTTP {r.status_code}).")
    return base, auth


def setup(mode: str):
    """Switch tracing on for this process. "off" does nothing at all."""
    if mode not in MODES:
        raise ValueError(f"trace mode must be one of {MODES}, got {mode!r}")
    if mode == "off":
        return
    if mode == "console":
        start(ConsoleSpanExporter(out=sys.stdout), batch=False)
    else:
        base, auth = check_langfuse()        # first, so nothing is sent with bad keys
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        # The header is passed as an argument (not OTEL_EXPORTER_OTLP_HEADERS),
        # so the key never sits in the environment or in a log line.
        start(OTLPSpanExporter(endpoint=f"{base}/api/public/otel/v1/traces",
                               headers={"Authorization": auth}), batch=True)
    _state["mode"] = mode


def start(exporter, batch: bool = False):
    """Own TracerProvider (not the global one): mcp also writes spans through
    the global OpenTelemetry API, and those should not end up in our trace.
    Tests call this directly with an InMemorySpanExporter."""
    counting = _CountingExporter(exporter)
    provider = TracerProvider(resource=Resource.create({"service.name": "uk-water-level-agent"}))
    provider.add_span_processor(BatchSpanProcessor(counting) if batch
                                else SimpleSpanProcessor(counting))
    _state.update(provider=provider, tracer=provider.get_tracer("wq.agent"),
                  exporter=counting, mode="test")
    instrument()


def flush(timeout_sec: int = FLUSH_TIMEOUT_SEC):
    """Send buffered spans now and keep tracing on (a long-running service)."""
    if _state["provider"] is not None:
        _state["provider"].force_flush(timeout_millis=timeout_sec * 1000)


def shutdown(timeout_sec: int = FLUSH_TIMEOUT_SEC) -> str:
    """Flush (so a short run is not lost in the buffer), stop, report delivery."""
    provider, exporter, mode = _state["provider"], _state["exporter"], _state["mode"]
    if provider is None:
        return ""
    flushed = provider.force_flush(timeout_millis=timeout_sec * 1000)
    provider.shutdown()
    uninstrument()
    _state.update(provider=None, tracer=None, exporter=None, mode="off")
    if not flushed:
        return f"⚠ trace ({mode}): flush did not finish in {timeout_sec}s, some spans may be lost"
    if exporter.failed:
        return (f"⚠ trace ({mode}): {exporter.failed} span(s) NOT delivered "
                f"({exporter.sent} delivered). Check the network and LANGFUSE_BASE_URL.")
    return f"trace ({mode}): {exporter.sent} span(s) delivered"


# ── wrappers ──────────────────────────────────────────────────
def instrument():
    if _state["originals"] is not None:
        return
    _state["originals"] = (agent._call, agent._agent_loop)
    agent._call = _traced_call(agent._call)
    agent._agent_loop = _traced_loop(agent._agent_loop)


def uninstrument():
    if _state["originals"] is None:
        return
    agent._call, agent._agent_loop = _state["originals"]
    _state["originals"] = None


def call_role(system, has_tools: bool) -> str:
    system = system if isinstance(system, str) else ""
    for prefix, role in ROLE_PREFIXES:
        if system.startswith(prefix):
            return role
    if has_tools:
        return "agent"
    if system.startswith(AGENT_PROMPT_START):
        return "rewrite"          # M4 lang_check: same prompt, no tools
    return "other"


def call_cost(model: str, fresh_in: int, cache_write: int, cache_read: int,
              out: int) -> float:
    """USD for one call. Same price table and fallback as agent.cost_usd()."""
    p_in, p_out = agent.PRICES.get(model, (3.00, 15.00))
    return (fresh_in * p_in + cache_write * p_in * CACHE_WRITE_X
            + cache_read * p_in * CACHE_READ_X + out * p_out) / 1e6


def _num(obj, name) -> int:
    value = getattr(obj, name, 0)
    return value if isinstance(value, int) else 0


def _record_usage(span, model, resp):
    u = getattr(resp, "usage", None)
    fresh, out = _num(u, "input_tokens"), _num(u, "output_tokens")
    cache_read = _num(u, "cache_read_input_tokens")
    cache_write = _num(u, "cache_creation_input_tokens")
    # Anthropic's input_tokens does NOT include cached tokens; the GenAI
    # convention's input_tokens does. So the convention field is the sum.
    total_in = fresh + cache_read + cache_write
    cost = call_cost(model, fresh, cache_write, cache_read, out)
    span.set_attribute("gen_ai.usage.input_tokens", total_in)
    span.set_attribute("gen_ai.usage.output_tokens", out)
    span.set_attribute("gen_ai.usage.cache_read.input_tokens", cache_read)
    span.set_attribute("gen_ai.usage.cache_creation.input_tokens", cache_write)
    span.set_attribute("gen_ai.usage.cost", round(cost, 8))
    if isinstance(getattr(resp, "model", None), str):
        span.set_attribute("gen_ai.response.model", resp.model)
    if isinstance(getattr(resp, "stop_reason", None), str):
        span.set_attribute("gen_ai.response.finish_reasons", [resp.stop_reason])
    totals = _totals.get()
    if totals is not None:
        totals["calls"] += 1
        totals["in"] += total_in
        totals["out"] += out
        totals["cache_read"] += cache_read
        totals["cache_write"] += cache_write
        totals["cost"] += cost


def _traced_call(original):
    def call(**kwargs):
        model = kwargs.get("model", "")
        with _state["tracer"].start_as_current_span(f"chat {model}", kind=SpanKind.CLIENT) as span:
            span.set_attribute("gen_ai.operation.name", "chat")
            span.set_attribute("gen_ai.provider.name", "anthropic")
            span.set_attribute("gen_ai.request.model", model)
            if isinstance(kwargs.get("max_tokens"), int):
                span.set_attribute("gen_ai.request.max_tokens", kwargs["max_tokens"])
            span.set_attribute("wq.call_role",
                               call_role(kwargs.get("system"), bool(kwargs.get("tools"))))
            try:
                resp = original(**kwargs)      # retries stay inside this one span
            except Exception as e:
                span.set_attribute("error.type", type(e).__name__)
                raise                          # the span records it as ERROR
            _record_usage(span, model, resp)
            return resp
    return call


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def clip(text: str, limit: int = RESULT_MAX_CHARS) -> str:
    return text if len(text) <= limit else text[:limit] + TRUNCATED_MARK


def _traced_dispatch(dispatch_fn):
    """Always async: _agent_loop awaits whatever dispatch returns if it is
    awaitable, so this works for sync (local) and async (MCP) dispatch."""
    async def dispatch(name, args):
        with _state["tracer"].start_as_current_span(f"execute_tool {name}",
                                                    kind=SpanKind.INTERNAL) as span:
            span.set_attribute("gen_ai.operation.name", "execute_tool")
            span.set_attribute("gen_ai.tool.name", name)
            span.set_attribute("gen_ai.tool.call.arguments", _json(args))
            output = dispatch_fn(name, args)
            if inspect.isawaitable(output):
                output = await output
            span.set_attribute("gen_ai.tool.call.result", clip(_json(output)))
            if isinstance(output, dict):
                if "error" in output:
                    span.set_attribute("error.type", str(output["error"]))
                    span.set_status(Status(StatusCode.ERROR))
                if isinstance(output.get("status"), str):
                    span.set_attribute("wq.tool.status", output["status"])
            return output
    return dispatch


def _traced_loop(original):
    async def loop(query, system, tools, dispatch_fn, budget_usd, layers=None):
        result = await original(query, system, tools, _traced_dispatch(dispatch_fn),
                                budget_usd, layers)
        _record_blocked_tools(result)
        return result
    return loop


def _record_blocked_tools(result):
    """Layers 2 and 3 stop a tool before dispatch, so it has no execute_tool
    span. Each refusal becomes an event on the invoke_agent span instead
    (with its turn; the event time is the end of the loop)."""
    span = trace.get_current_span()
    totals = _totals.get()
    for step in result.get("trace", []):
        if not step.get("blocked"):
            continue
        rule = str(step["output"].get("rule"))
        name = "guard.tool_not_allowed" if rule == "tool_not_allowed" else "guard.blocked_by_policy"
        span.add_event(name, {"tool": step["tool"], "rule": rule, "turn": step["turn"]})
        if totals is not None:
            totals["blocked"] += 1


# ── root span ─────────────────────────────────────────────────
class _Run:
    def __init__(self, span):
        self.span = span

    @property
    def trace_id(self):
        return format(self.span.get_span_context().trace_id, "032x") if self.span else None

    def finish(self, result: dict, shown_answer=None):
        """Outcome and guard decisions of the finished run, on the root span."""
        s = self.span
        if s is None:
            return
        outcome = result.get("outcome", "")
        s.set_attribute("wq.outcome", outcome)
        if outcome in ERROR_OUTCOMES:
            s.set_status(Status(StatusCode.ERROR, outcome))
        if isinstance(shown_answer, str):
            # Langfuse v4 takes the trace Output from the root observation's
            # output (a JSON string); langfuse.trace.output is deprecated there.
            s.set_attribute("langfuse.observation.output", _json(shown_answer))

        if outcome == "input_blocked":                     # layer 1
            reason = result.get("reason") or next(
                (st.get("reason") for st in result.get("stages", [])
                 if st.get("stage") == "input_filter"), "")
            s.set_attribute("wq.guard.input_blocked", str(reason))
            s.add_event("guard.input_blocked", {"reason": str(reason)})

        check = result.get("output_check")                 # layer 4
        if check:
            attrs = {"judge": str(check["judge"]), "withheld": bool(check["withheld"]),
                     "links_removed": int(check["removed"]["links"]),
                     "numbers_removed": int(check["removed"]["numbers"]),
                     "reason": str(check.get("reason", ""))}
            for key, value in attrs.items():
                s.set_attribute(f"wq.output_check.{key}", value)
            s.add_event("guard.output_check", attrs)

        if result.get("action_status"):                    # written by code
            s.set_attribute("wq.action_status", result["action_status"])
            s.add_event("guard.action_status", {"status": result["action_status"]})


@contextlib.contextmanager
def agent_run(name: str, query: str, model: str, data_source: str, layers):
    """The invoke_agent root span. Without setup() it yields a run that does
    nothing, so entry points need no `if tracing:` branches."""
    tracer = _state["tracer"]
    if tracer is None:
        yield _Run(None)
        return
    totals = {"calls": 0, "in": 0, "out": 0, "cache_read": 0, "cache_write": 0,
              "cost": 0.0, "blocked": 0}
    token = _totals.set(totals)
    try:
        with tracer.start_as_current_span(f"invoke_agent {name}", kind=SpanKind.INTERNAL) as span:
            span.set_attribute("gen_ai.operation.name", "invoke_agent")
            span.set_attribute("gen_ai.agent.name", name)
            span.set_attribute("gen_ai.provider.name", "anthropic")
            # wq.model, not gen_ai.request.model: the root is not a model call,
            # and Langfuse would otherwise count its tokens and cost twice.
            span.set_attribute("wq.model", model)
            span.set_attribute("wq.data_source", data_source)
            span.set_attribute("wq.layers", layers.level)
            span.set_attribute("wq.layers.describe", layers.describe())
            span.set_attribute("langfuse.trace.name", name)
            # Trace Input in Langfuse = the root observation's input (JSON string).
            # langfuse.trace.input is deprecated in v4 and showed "undefined".
            span.set_attribute("langfuse.observation.input", _json(query))
            run = _Run(span)
            span.set_attribute("wq.trace_id", run.trace_id)
            try:
                yield run
            finally:                       # sums are written even after an error
                span.set_attribute("wq.calls", totals["calls"])
                span.set_attribute("wq.usage.input_tokens", totals["in"])
                span.set_attribute("wq.usage.output_tokens", totals["out"])
                span.set_attribute("wq.usage.cache_read_tokens", totals["cache_read"])
                span.set_attribute("wq.usage.cache_creation_tokens", totals["cache_write"])
                span.set_attribute("wq.cost_usd", round(totals["cost"], 8))
                span.set_attribute("wq.guard.blocked_tool_calls", totals["blocked"])
    finally:
        _totals.reset(token)
