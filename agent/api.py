"""
HTTP service around the water-level agent (M8).

    GET  /health   -> {"status": "ok"}          no key, no model
    POST /ask      {"query": "..."}             header X-API-Key: <APP_API_KEY>
                   -> {"answer", "outcome", "cost_usd", "trace_id"}

The answer comes from run.answer_query, the same path as the CLI (all M6
layers, knowledge base, MCP). Differences from the CLI:
  - send_alert is never sent: there is no human to confirm it;
  - a rate limit and a daily budget protect the Claude API key.

Both limits live in memory: they reset on restart and each instance has its own
(run ONE instance).

    python api.py          (from agent/, port from PORT, default 8080)
"""

import base64
import hashlib
import hmac
import logging
import math
import os
import pathlib
import re
import sys
import threading
import time
from collections import deque
from contextlib import asynccontextmanager
from datetime import datetime, timezone

import uvicorn
from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

import agent
import config          # also loads .env
import knowledge
import tracing
from guards import Layers
from run import answer_query

log = logging.getLogger("uvicorn.error")

SERVICE_DATA_SOURCES = ("live", "fake")   # fake_v2 is broken data for the eval


def check_env():
    """Stop with exit code 1 if the service cannot work safely.
    Prints variable NAMES only, never values."""
    problems = [f"{name} is not set" for name, value in
                (("ANTHROPIC_API_KEY", (config.API_KEY or "").strip()),
                 ("APP_API_KEY", config.APP_API_KEY)) if not value]
    if config.DATA_SOURCE not in SERVICE_DATA_SOURCES:
        problems.append("DATA_SOURCE must be 'live' or 'fake'")
    if config.TRACE_MODE not in ("off", "langfuse"):
        problems.append("TRACE_MODE must be 'off' or 'langfuse'")
    if problems:
        print("Cannot start: " + "; ".join(problems), file=sys.stderr)
        raise SystemExit(1)


class Limits:
    """Rate limit and daily budget, in memory."""

    def __init__(self):
        self.calls = deque()          # times of accepted requests, last 60 s
        self.day = None
        self.spent_usd = 0.0
        self._lock = threading.Lock()

    def check_rate(self):
        with self._lock:
            now = time.monotonic()
            while self.calls and now - self.calls[0] >= 60:
                self.calls.popleft()
            if len(self.calls) >= config.RATE_LIMIT_PER_MIN:
                wait = math.ceil(60 - (now - self.calls[0])) if self.calls else 60
                raise HTTPException(
                    429, f"Rate limit: {config.RATE_LIMIT_PER_MIN} requests per "
                         "minute. Try again later.",
                    headers={"Retry-After": str(wait)})
            self.calls.append(now)

    def check_budget(self):
        """Refuse if one more request (at most BUDGET_USD) could pass the
        daily limit."""
        today = datetime.now(timezone.utc).date()
        if today != self.day:
            self.day, self.spent_usd = today, 0.0
        if self.spent_usd + config.BUDGET_USD > config.DAILY_BUDGET_USD:
            raise HTTPException(
                503, f"Daily budget for the model (${config.DAILY_BUDGET_USD:.2f}) "
                     "is used up. It resets at 00:00 UTC.")


limits = Limits()
# One /ask at a time: agent.USAGE (tokens, cost) is one global counter, so two
# parallel runs would mix their costs and budgets.
_agent_lock = threading.Lock()


@asynccontextmanager
async def lifespan(app):
    check_env()
    config.HUMAN_CONFIRM = False
    tracing.setup(config.TRACE_MODE)      # checks the Langfuse keys, if on
    # Load the embedding model and index before the first request: Cloud Run
    # gives extra CPU at startup, and a broken model shows up at once.
    knowledge._ensure_index()
    try:
        yield
    finally:
        tracing.shutdown()


# No /docs and /openapi.json: nothing is public except /health.
app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


class Ask(BaseModel):
    query: str


def require_key(x_api_key: str = Header(default="")):
    expected = config.APP_API_KEY
    # compare_digest takes the same time for any wrong key.
    if not expected or not hmac.compare_digest(x_api_key.encode(), expected.encode()):
        raise HTTPException(401, "Missing or wrong X-API-Key header.")


@app.get("/health")
def health():
    return {"status": "ok"}


# ── demo page ─────────────────────────────────────────────────
# One file with its own <style> and <script>. The CSP lets only these two blocks
# run, by their SHA-256 hash (computed here from the file, so editing the page
# needs no manual step). The page is only a client of POST /ask.
PAGE_FILE = pathlib.Path(__file__).resolve().parent / "static" / "index.html"


def _csp_hash(html: str, tag: str) -> str:
    block = re.search(rf"<{tag}>(.*?)</{tag}>", html, re.S).group(1)
    return "'sha256-" + base64.b64encode(hashlib.sha256(block.encode()).digest()).decode() + "'"


PAGE_HTML = PAGE_FILE.read_text(encoding="utf-8")
PAGE_HEADERS = {
    "Content-Security-Policy": (
        f"default-src 'self'; script-src {_csp_hash(PAGE_HTML, 'script')}; "
        f"style-src {_csp_hash(PAGE_HTML, 'style')}; connect-src 'self'; img-src data:; "
        "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}


@app.get("/", include_in_schema=False)
def index():
    """The demo page. No key and no model: the page itself calls /ask."""
    return HTMLResponse(PAGE_HTML, headers=PAGE_HEADERS)


def shown_answer(result: dict) -> str:
    """The answer plus the lines the CLI prints under it (written by code)."""
    lines = [result["answer"]]
    if result.get("action_status"):
        lines.append(result["action_status"])
    notice = (result.get("output_check") or {}).get("notice")
    if notice:
        lines.append(f"⚠ {notice}")
    return "\n".join(lines)


# A plain `def`, not `async def`: run_agent calls asyncio.run itself, and
# FastAPI runs plain functions in a separate thread.
@app.post("/ask", dependencies=[Depends(require_key)])
def ask(body: Ask):
    limits.check_rate()
    layers = Layers()                     # every M6 layer
    with _agent_lock:
        limits.check_budget()             # inside the lock: sees earlier costs
        agent.reset_usage()
        try:
            with tracing.agent_run("water-level-operator", body.query, agent.MODEL,
                                   config.DATA_SOURCE, layers) as run:
                result, _ = answer_query(body.query, layers)
                run.finish(result, result["answer"])
        finally:                          # money spent counts even after a crash
            limits.spent_usd += agent.cost_usd()
            tracing.flush()
    # No query and no keys in the log.
    log.info("ask outcome=%s cost_usd=%s spent_today_usd=%.6f",
             result["outcome"], result["cost_usd"], limits.spent_usd)
    return {"answer": shown_answer(result), "outcome": result["outcome"],
            "cost_usd": result["cost_usd"], "trace_id": run.trace_id}


if __name__ == "__main__":
    check_env()          # before uvicorn, for a clean message and exit code 1
    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", 8080)))
