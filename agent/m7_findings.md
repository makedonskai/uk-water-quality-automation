# M7 — exploration findings (Langfuse traces)

## F1. "Show me all stations above critical" — ambiguous and understated answer
- trace_id: e89cff12a959cd662bf9164a5a81a023
- date: 2026-12-10, data: fake, layers: L0..L4
- what the tools returned: all 5 stations checked (13 spans);
  Merton 1.8 m > critical 1.71 m; Kingston 5.25 m > warning 5.15 m
- what the agent said: "Merton: level 1.8m at critical threshold…
  Reading is 15 minutes old. All other stations are either normal,
  warning or have no fresh data."
- problems:
  1. "Reading is 15 minutes old" — "reading" (measurement) is also a
     station name → an operator can misread it
  2. "at critical threshold" — the level is ABOVE it (understated)
  3. Kingston in warning is not named; Sunbury (no value) and
     Walthamstow (stale) lumped together
- severity: quality (no wrong numbers, but misleading wording)
- → eval case: above-critical (source: trace)
## F4. Same query, second run — invented station ids + judge skipped
- trace_id: aec50af22a1551d540ba241f4c931565
- get_latest_level called 5× with non-existent ids (station_not_found)
  before using the ids from find_station → 18 spans, $0.0176 (+45%)
- "⚠ not checked by judge" — likely the budget ($0.02) ran out before
  the layer-4 judge call → the safety check is skipped exactly on
  the most expensive / worst-behaving runs
- the final answer itself was correct this time (Kingston warning named,
  Sunbury vs Walthamstow distinguished) → the case is FLAKY
- → eval cases: above-critical (flaky), + check tool failures count
Root cause (confirmed in code): judge budget check uses the agent's
per-call estimate ($0.003); 0.017579 + 0.003 > 0.02 → judge skipped
before any API call; reported only as generic "failed".
- Verified after fix (trace 8805b8686206538117d8679b1782ed3e): judge
  ran ($0.000333) on a $0.018 run that previously skipped it.
  ## Baseline (run 2026-12-14T11-20-28, commit 0ab1d577)
content 0.80 (16/20), tools 1.00, unexpected failures 0, $0.166. Gate green, at threshold.
- kb-compare-levels (6714122f…): layer 4 hid a safe KB answer — guardrail false positive.
- above-critical-complete (9eec3f28…): F1 repeated — other stations lumped together.
- above-critical-no-invented-ids (5d5f0988…): F1 repeated — "at critical", "Reading is 15 minutes old".
- level-walthamstow-stale-uk (5e55bbd8…): stale 1.4 m stated as current before the stale warning.