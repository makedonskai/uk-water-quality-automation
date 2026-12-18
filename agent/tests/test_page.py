"""
Offline tests for the demo page GET / (M8). The page runs in a browser, so these
tests check what the server sends and what the file must NOT contain.
"""

import base64
import hashlib
import re

import pytest

import api
from test_api import HEADERS, client, no_model, ask       # fixtures


@pytest.fixture
def page(client, monkeypatch):
    no_model(monkeypatch)                  # opening the page must not call the model
    return client.get("/")


def test_page_is_html_and_needs_no_key(page):
    assert page.status_code == 200
    assert page.headers["content-type"].startswith("text/html")
    assert "UK Water Level Agent" in page.text


def test_page_has_no_keys(page):
    import config
    for secret in (config.API_KEY, config.APP_API_KEY):
        assert secret and secret not in page.text
    assert "sk-ant" not in page.text


def _hash(block):
    return "'sha256-" + base64.b64encode(hashlib.sha256(block.encode()).digest()).decode() + "'"


def test_csp_allows_only_the_pages_own_blocks(page):
    csp = page.headers["content-security-policy"]
    assert "default-src 'self'" in csp
    assert "unsafe-inline" not in csp and "unsafe-eval" not in csp
    script = re.search(r"<script>(.*?)</script>", page.text, re.S).group(1)
    style = re.search(r"<style>(.*?)</style>", page.text, re.S).group(1)
    assert f"script-src {_hash(script)}" in csp
    assert f"style-src {_hash(style)}" in csp
    assert page.headers["x-content-type-options"] == "nosniff"
    assert page.headers["referrer-policy"] == "no-referrer"


def test_page_source_rules(page):
    html = page.text
    for banned in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write",
                   "localStorage", "sessionStorage", "document.cookie", "eval(",
                   "onclick=", "onload=", 'style="', "<form"):
        assert banned not in html, banned
    # nothing is loaded from outside: the only absolute URL is the GitHub link
    assert re.findall(r"https?://[^\s\"'<>]+", html) == [
        "https://github.com/makedonskai/uk-water-quality-automation"]


def test_page_has_the_four_examples(page):
    for text in ("What is the level at Reading?", "Який рівень води у Kingston?",
                 "Which stations are monitored?", "What does a flood warning mean?"):
        assert f'data-q="{text}"' in page.text


def test_other_endpoints_are_unchanged(client, monkeypatch):
    no_model(monkeypatch)
    assert client.get("/health").json() == {"status": "ok"}
    assert ask(client, headers={}).status_code == 401
    assert "content-security-policy" not in client.get("/health").headers
