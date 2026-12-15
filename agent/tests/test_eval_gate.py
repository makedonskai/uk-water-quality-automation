"""
M7 gate: judge the LATEST full eval run in evals/runs/. Free: no model call,
it only reads the saved file. Skipped while there is no run yet.

    ../.venv/bin/python evals/run_eval.py        # makes a run (paid)
    ../.venv/bin/pytest tests/test_eval_gate.py  # checks it (free)

Thresholds: EVAL_MIN_CONTENT_SCORE and EVAL_MIN_TOOL_ACCURACY in config.py.
"""

import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent / "evals"))

import config
import run_eval


@pytest.fixture(scope="module")
def latest():
    run = run_eval.latest_run()
    if run is None:
        pytest.skip("no eval run in evals/runs/ yet")
    return run


def test_run_is_comparable(latest):
    problem = run_eval.not_comparable(latest)
    assert problem is None, problem


def test_content_score(latest):
    problem = run_eval.below_threshold(latest, "content_score", config.EVAL_MIN_CONTENT_SCORE)
    assert problem is None, problem


def test_tool_accuracy(latest):
    problem = run_eval.below_threshold(latest, "tool_accuracy", config.EVAL_MIN_TOOL_ACCURACY)
    assert problem is None, problem
