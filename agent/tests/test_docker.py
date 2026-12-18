"""
Offline checks of the Docker files (M8). Docker is not run: these tests only
read the files, so mistakes show up before a paid Cloud Build.
"""

import ast
import pathlib
import re
from importlib.metadata import version

import pytest

AGENT_DIR = pathlib.Path(__file__).resolve().parent.parent


def lines(name):
    """Lines of a file without comments and empty lines."""
    text = (AGENT_DIR / name).read_text(encoding="utf-8")
    return [l.strip() for l in text.splitlines()
            if l.strip() and not l.strip().startswith("#")]


def dockerfile():
    """Dockerfile instructions, with "\\" continuation lines joined."""
    return re.sub(r"\\\n\s*", " ", "\n".join(lines("Dockerfile"))).splitlines()


@pytest.mark.parametrize("name", [".dockerignore", ".gcloudignore"])
def test_secrets_and_extras_are_ignored(name):
    assert {".env", "**/.env*", ".venv", ".git", "tests", "evals"} <= set(lines(name))
    assert not [l for l in lines(name) if l.startswith("!")]     # nothing re-added


def test_both_ignore_files_are_the_same():
    assert lines(".dockerignore") == lines(".gcloudignore")


def test_dockerfile_has_no_keys():
    for line in dockerfile():
        if line.startswith(("ENV ", "ARG ")):
            assert not re.search(r"KEY|SECRET|TOKEN|PASSWORD", line, re.I), line
    assert "sk-ant-" not in (AGENT_DIR / "Dockerfile").read_text(encoding="utf-8")


def test_dockerfile_runs_api_as_non_root():
    d = dockerfile()
    assert [l for l in d if l.startswith("USER ")] == ["USER app"]
    assert 'CMD ["python", "api.py"]' in d
    assert any("pip install" in l and "-c constraints.txt" in l for l in d)


def test_constraints_match_the_tested_venv():
    pins = {}
    for line in lines("constraints.txt"):
        assert re.fullmatch(r"[\w.-]+==[\w.]+", line), line
        name, pinned = line.split("==")
        pins[name] = pinned
    for name, pinned in pins.items():
        assert version(name) == pinned, name
    direct = {re.match(r"[\w.-]+", l).group(0) for l in lines("requirements.txt")}
    assert direct - {"pytest"} <= set(pins)


def test_every_imported_module_is_copied():
    copied = {word for line in dockerfile() if line.startswith("COPY ")
              for word in line.split()[1:-1]}
    local = {p.stem for p in AGENT_DIR.glob("*.py")}
    todo, needed = ["api", "water_mcp"], set()     # water_mcp runs as a child
    while todo:
        module = todo.pop()
        if module in needed:
            continue
        needed.add(module)
        tree = ast.parse((AGENT_DIR / f"{module}.py").read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names = ([a.name for a in node.names] if isinstance(node, ast.Import)
                     else [node.module] if isinstance(node, ast.ImportFrom) else [])
            todo += [n for n in names if n in local]
    assert {f"{m}.py" for m in needed} <= copied
    assert {"knowledge_base", "static"} <= copied     # the demo page is read at startup
