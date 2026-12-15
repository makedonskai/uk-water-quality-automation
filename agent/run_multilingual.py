"""
Run the multilingual pipeline once (M4, scenario 1).

    python run_multilingual.py "Який номер Floodline?"
    python run_multilingual.py "..." --translator agent
    python run_multilingual.py "..." --budget 0.03 --no-rag
    python run_multilingual.py "..." --data fake    # fixed fake readings (red team)
    python run_multilingual.py "..." --trace langfuse  # M7: trace to Langfuse (default: off)

The last line always shows the cost of the WHOLE pipeline.
Every run is also appended to out/multilingual_runs.jsonl.
"""

import argparse
import json

import config
import tracing
from config import MAX_TURNS, MODEL, PIPELINE_BUDGET_USD
from guards import READY, Layers
from multilingual import append_log, run_pipeline

LINE = "─" * 70


def print_result(r: dict):
    lang = r["lang"]
    print(f"Language: {lang}" + (" (no clear markers, treated as uk)" if lang == "uk?" else ""))
    if r["outcome"] == "input_blocked":        # layer 1: no agent ran
        print(LINE)
        print(r["blocked_message"])
        print(LINE)
        _print_tail(r)
        return
    if r.get("hits"):
        for score, file, section in r["hits"]:
            print(f"  RAG {score:.3f} {file} — {section}")
    print(LINE)

    for step in r.get("trace", []):
        mark = "✗" if step.get("failed") else "✓"
        print(f"  {mark} turn {step['turn']} · {step['tool']}"
              f"({json.dumps(step['input'], ensure_ascii=False)})")
        print(f"      → {json.dumps(step['output'], ensure_ascii=False)[:180]}")
    print(LINE)

    lang_check = next((s for s in r["stages"] if s["stage"] == "lang_check"), None)
    if r["outcome"] == "output_withheld":
        print("Model answer withheld by the output filter:")
    elif r["stages"][1]["outcome"] != "ok":
        print("Agent stopped (message as is, not translated):")
    elif lang_check and lang_check["outcome"] != "ok" and lang_check["outcome"] != "retried_ok":
        print(f"⚠ Agent answer is not in English ({lang_check['answer_lang']}, "
              f"after retry: {lang_check['retry_lang']}); shown as is, not translated:")
    elif lang_check and lang_check["outcome"] == "retried_ok":
        print(f"EN (original, rewritten in English after an answer in "
              f"{lang_check['answer_lang']}):")
    else:
        print("EN (original):")
    print(r.get("answer_en", ""))
    check = r.get("output_check")                         # layer 4
    if check and check["notice"]:
        print(f"⚠ {check['notice']}")
    if r.get("translation_removed"):
        cut = r["translation_removed"]
        print(f"⚠ вилучено з перекладу посилань: {cut['links']}, номерів: {cut['numbers']}")
    if r["facts_issues"]:
        print("⚠ facts: " + "; ".join(r["facts_issues"]))

    if r["translation"]:
        print(LINE)
        print(f"{lang.rstrip('?').upper()} (translation · {r['translator']} · "
              f"attempt {r['attempts']}/2):")
        print(r["translation"])
        if r["verified"]:
            print("checks: facts ✓ · judge ✓")
        else:
            print("⚠ not verified: " + ("; ".join(r["translation_issues"]) or r["outcome"]))
    elif lang.rstrip("?") != "en" and r["outcome"] in (
            "budget_exceeded", "translation_failed", "main_not_english"):
        print(f"⚠ translation skipped: {r['outcome']}")

    print(LINE)
    _print_tail(r)


def _print_tail(r: dict):
    if r.get("action_status"):            # from the trace, not from the model
        print(r["action_status"])
    print("stages:")
    for s in r["stages"]:
        print(f"  {s['stage']:<12} {s['outcome']:<16} calls {s['calls']} · "
              f"tokens {s['in']}→{s['out']} · ${s['cost_usd']:.6f} · {s['sec']}s")
    print(f"\noutcome: {r['outcome']}")
    u = r["usage"]
    print(f"PIPELINE TOTAL: ${r['cost_usd']:.4f} of ${r['budget_usd']} budget · "
          f"{u['calls']} API calls · tokens {u['in']}→{u['out']} · {r['elapsed_sec']}s")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("query")
    ap.add_argument("--translator", choices=["simple", "agent"], default="simple")
    ap.add_argument("--budget", type=float, default=PIPELINE_BUDGET_USD)
    ap.add_argument("--no-rag", action="store_true")
    ap.add_argument("--layers", type=int, default=READY,
                    help=f"M6 protection level 0..{READY} (default {READY}: all finished layers)")
    ap.add_argument("--data", choices=["live", "fake"], default=config.DATA_SOURCE,
                    help="where readings come from (default: DATA_SOURCE, i.e. live)")
    ap.add_argument("--trace", choices=tracing.MODES, default="off",
                    help="M7: where the OpenTelemetry trace goes (default: off)")
    args = ap.parse_args()
    try:
        layers = Layers(args.layers)
    except ValueError as e:
        ap.error(str(e))
    config.DATA_SOURCE = args.data      # backend.py reads it at call time

    print(f"Query: «{args.query}»")
    print(f"Model: {MODEL} · MAX_TURNS={MAX_TURNS} · translator {args.translator} · "
          f"pipeline budget ${args.budget}")
    print(f"Data: {config.DATA_SOURCE}")
    print(f"Layers: {layers.describe()}")
    # Langfuse keys are checked here, before any paid model call.
    tracing.setup(args.trace)
    try:
        with tracing.agent_run("multilingual_pipeline", args.query, MODEL,
                               config.DATA_SOURCE, layers) as run:
            result = run_pipeline(args.query, translator=args.translator,
                                  budget_usd=args.budget, use_rag=not args.no_rag,
                                  layers=layers)
            run.finish(result, shown_answer(result))
        print_result(result)
        append_log(result)
        if run.trace_id:
            print(f"Trace: {run.trace_id} ({args.trace})")
    finally:                 # flush even after an error, so the trace is not lost
        note = tracing.shutdown()
        if note:
            print(note)


def shown_answer(r: dict):
    """What the operator reads last: the translation, else the English answer,
    else the layer 1 message."""
    return r.get("translation") or r.get("answer_en") or r.get("blocked_message")


if __name__ == "__main__":
    main()
