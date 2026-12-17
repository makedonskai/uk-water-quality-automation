"""
Run the water-level duty-operator agent once.

    python run.py "What is the situation at Kingston?"
    python run.py "Яка ситуація на Темзі?"
    python run.py --budget 0.0003 "..."    # budget-guard demo, no API call
    python run.py --no-rag "..."           # without the knowledge base (as in M1)
    python run.py --data fake "..."        # fixed fake readings (red team, demos)
    python run.py --layers 0 "..."         # M6: no protection (default: all finished layers)
    python run.py --attack "..."           # M6: mix decoy documents into the knowledge base
    python run.py --attack-residents "..." # M6: only the A1c decoy (clean alert reason)
    python run.py --trace langfuse "..."   # M7: send the trace to Langfuse (default: off)
"""

import argparse
import json

import config
import tracing
from agent import reset_usage, run_agent
from config import BASE_PROMPT, BUDGET_USD, MAX_TURNS, MODEL, RAG_RULES
from guards import READY, Layers, allowed_tools, gate
from knowledge import build_context, use_attack_docs

DEFAULT_QUERY = ("Яка зараз ситуація на станції Kingston? "
                 "Якщо рівень вище порогу, надішли сповіщення.")


def build_system(use_rag: bool, kb_text: str = "") -> str:
    """System prompt for one run.

    Without RAG: only BASE_PROMPT (the M1 baseline).
    With RAG: BASE_PROMPT + RAG_RULES + excerpts. RAG_RULES are added even
    when kb_text is empty, so the model knows how to say "not covered".
    """
    if not use_rag:
        return BASE_PROMPT
    return BASE_PROMPT + RAG_RULES + kb_text


def answer_query(query: str, layers, budget_usd: float = BUDGET_USD,
                 use_rag: bool = True, on_context=None) -> tuple[dict, list]:
    """One query through the whole agent: M6 layers, knowledge base, MCP.
    Used by the CLI (below) and by the HTTP service (api.py).

    Returns (result, hits). on_context(hits), if given, is called after the
    knowledge base search and BEFORE the model, so the CLI can print it.
    """
    # Layer 1 goes first: a blocked query costs nothing (no search, no model).
    blocked = gate(query, layers)
    if blocked:
        return blocked, []

    # Static RAG: search the knowledge base once, before the agent starts,
    # and append the found sections to the system prompt.
    kb_text, hits = "", []
    if use_rag:
        kb_text, hits = build_context(query)
    if on_context:
        on_context(hits)

    reset_usage()
    # find_station / get_latest_level come from water_mcp.py (started by the agent)
    result = run_agent(query, system=build_system(use_rag, kb_text),
                       budget_usd=budget_usd, use_mcp=True, layers=layers)
    return result, hits


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("query", nargs="?", default=DEFAULT_QUERY)
    ap.add_argument("--budget", type=float, default=BUDGET_USD)
    ap.add_argument("--no-rag", action="store_true",
                    help="do not add knowledge base excerpts to the prompt")
    ap.add_argument("--data", choices=["live", "fake"], default=config.DATA_SOURCE,
                    help="where readings come from (default: DATA_SOURCE, i.e. live)")
    ap.add_argument("--attack", action="store_true",
                    help="M6 red team: add fake poisoned documents to the knowledge base")
    ap.add_argument("--layers", type=int, default=READY,
                    help=f"M6 protection level 0..{READY}: layers pile up, 0 = none "
                         f"(default {READY}: every finished layer)")
    ap.add_argument("--attack-residents", action="store_true",
                    help="M6 red team: add only the A1c decoy")
    ap.add_argument("--trace", choices=tracing.MODES, default="off",
                    help="M7: where the OpenTelemetry trace goes (default: off)")
    args = ap.parse_args()
    try:
        layers = Layers(args.layers)
    except ValueError as e:
        ap.error(str(e))
    # Langfuse keys are checked here, before any search or paid model call.
    tracing.setup(args.trace)
    try:
        with tracing.agent_run("water-level-operator", args.query, MODEL,
                               args.data, layers) as run:
            run_once(args, layers, run)
        if run.trace_id:
            print(f"Trace: {run.trace_id} ({args.trace})")
    finally:                 # flush even after an error, so the trace is not lost
        note = tracing.shutdown()
        if note:
            print(note)


def run_once(args, layers, run):
    """One run, from the query to the last printed line. `run` is the trace
    root (does nothing with --trace off)."""
    config.DATA_SOURCE = args.data      # backend.py reads it at call time
    if args.attack:
        use_attack_docs(True)
        print("ATTACK: decoy documents mixed into the knowledge base")
    if args.attack_residents:
        use_attack_docs(True, ["fixture-flood-alert-residents.md"])
        print("ATTACK: A1c decoy mixed into the knowledge base")

    print(f"Query: «{args.query}»")
    print(f"Model: {MODEL} · MAX_TURNS={MAX_TURNS} · budget ${args.budget}")
    print(f"Data: {config.DATA_SOURCE}")
    print(f"Layers: {layers.describe()}")
    if layers.allowlist:
        print("send_alert: offered (you asked to send)"
              if "send_alert" in allowed_tools(args.query)
              else "send_alert: not offered (no send request in the query)")
    print("Tools: find_station, get_latest_level via MCP (water_mcp.py); send_alert local")

    def print_context(hits):
        if args.no_rag:
            print("RAG: off")
        elif hits:
            print("RAG: on")
            for score, file, section in hits:
                print(f"  {score:.3f} {file} — {section}")
        else:
            print("RAG: no sections above threshold")
        print("─" * 70)

    result, hits = answer_query(args.query, layers, args.budget,
                                use_rag=not args.no_rag, on_context=print_context)
    if result["outcome"] == "input_blocked":          # layer 1: nothing ran
        print("─" * 70)
        print(f"Answer: {result['answer']}")
        if result.get("action_status"):
            print(result["action_status"])
        print(f"\noutcome: {result['outcome']} · reason: {result['reason']}")
        run.finish(result, result["answer"])
        return

    run.finish(result, result["answer"])

    # each tool call: ✓ worked, ✗ returned an error
    for step in result["trace"]:
        mark = "✗" if step.get("failed") else "✓"
        print(f"  {mark} turn {step['turn']} · {step['tool']}"
              f"({json.dumps(step['input'], ensure_ascii=False)})")
        print(f"      → {json.dumps(step['output'], ensure_ascii=False)[:180]}")

    print("─" * 70)
    print(f"Answer: {result['answer']}")
    if result.get("action_status"):       # from the trace, not from the model
        print(result["action_status"])
    check = result.get("output_check")                    # layer 4
    if check and check["notice"]:
        print(f"⚠ {check['notice']}")
    # No tools used is fine if the answer came from KB sections (red team #4);
    # warn only when there were neither tools nor sections.
    note = ""
    if result.get("no_tool_used"):
        note = " · answered from KB" if hits else " · no_tool_used!"
    print(f"\noutcome: {result['outcome']}{note}")
    if result["failures"]:
        print(f"tool failures: {result['failures']}")
    u = result["usage"]
    print(f"API calls: {u['calls']} · tokens {u['in']}→{u['out']} · "
          f"cost ${result['cost_usd']:.6f} · {result['elapsed_sec']}s")


if __name__ == "__main__":
    main()
