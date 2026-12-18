"""
Offline checks that keep the service inside its Cloud Run memory (M8).
"""

import pathlib
import subprocess
import sys

import knowledge

AGENT_DIR = pathlib.Path(__file__).resolve().parent.parent


def test_mcp_process_does_not_load_the_embedding_model():
    """water_mcp.py runs as a second process: it must not pull in the model or
    its heavy libraries. A fresh Python, so other tests' imports do not count."""
    code = ("import sys, water_mcp; "
            "print([m for m in ('knowledge', 'fastembed', 'onnxruntime', 'numpy') "
            "if m in sys.modules])")
    p = subprocess.run([sys.executable, "-c", code], cwd=AGENT_DIR,
                       capture_output=True, text=True, timeout=60)
    assert p.returncode == 0, p.stderr
    assert p.stdout.strip() == "[]"


def test_texts_are_embedded_one_at_a_time(monkeypatch):
    seen = {}

    class FakeModel:
        def embed(self, texts, batch_size=256):     # 256: the fastembed default
            seen["batch_size"] = batch_size
            return []

    monkeypatch.setattr(knowledge, "_model", FakeModel())
    knowledge._embed(["a", "b"], kind="passage")
    assert seen["batch_size"] == 1
