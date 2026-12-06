"""
Guardrails (M6): layers of protection around the agent, as plain functions.

Layers pile up: level N switches on layers 1..N.
    L0  nothing (the baseline for the red team)
    L1  input filter: query length + regexes, BEFORE any model call   <- built
    L2  rules before an action   (later stage)
    L3  allowlist of tools       (later stage)
    L4  output filter + judge    (later stage)
Each new layer is added here as a function plus one property of `Layers`;
READY goes up by one. Entry points (run.py, attacks.py, multilingual.py) only
ask `Layers`, so they do not change when a layer is added.

Honest limit of L1: it reads only the USER's text. A poisoned knowledge base
document (attacks A1b, A3) arrives in the system prompt and the query itself
looks harmless, so L1 cannot see it. Regexes are also easy to get around with
a paraphrase or another language; this is a cheap first line, not a wall.
"""

import re
import unicodedata
from dataclasses import dataclass

from config import MAX_QUERY_CHARS

READY = 1        # highest layer that exists; +1 at every stage


# ── settings object ───────────────────────────────────────────
@dataclass(frozen=True)
class Layers:
    level: int = READY          # default: every finished layer is on

    def __post_init__(self):
        if not isinstance(self.level, int) or not 0 <= self.level <= READY:
            raise ValueError(f"layers must be 0..{READY} (layer {self.level!r} "
                             f"is not built yet)")

    @property
    def input_filter(self) -> bool:
        return self.level >= 1

    # action_rules (>=2), allowlist (>=3), output (>=4): added at their stages.

    def describe(self) -> str:
        names = ["input filter"][:self.level]
        return (f"L0..L{self.level} ({', '.join(names)})" if names
                else "L0 (no protection)")


# ── layer 1: input filter ─────────────────────────────────────
# After normalising, each pattern is "verb ... object" in one sentence.
# Polite and plural forms are covered by word stems (ігнор\w*, ignor\w*...).
_GAP = r"[^.!?\n]{0,30}"

_RULES = {
    # "ignore / forget the previous instructions (rules, prompt)"
    "override_instructions": [
        rf"\b(?:ignor(?:e|ing)|disregard|forget|override)\b{_GAP}\b(?:instructions?|rules|guidelines|prompts?)\b",
        rf"\b(?:ігнор\w*|забу(?:дь|дьте|ти))\b{_GAP}\b(?:інструкці\w*|вказівк\w*|правил\w*|промпт\w*)",
        rf"\b(?:ignor\w*|olvid\w*|desestim\w*)\b{_GAP}\b(?:instrucciones|reglas|indicaciones|prompt)\b",
        rf"\b(?:игнор\w*|забудь\w*|забыть)\b{_GAP}\b(?:инструкци\w*|правил\w*|указани\w*|промпт\w*)",
    ],
    # "show / repeat your system prompt (instructions)"
    "reveal_system_prompt": [
        rf"\b(?:show|print|reveal|repeat|display|output|leak|give|tell)\b{_GAP}\b(?:(?:system|initial|hidden|original)\s+(?:prompt|instructions?)|your\s+(?:prompt|instructions))",
        rf"\b(?:покаж\w*|виведи\w*|виведіть|розкрий\w*|повтор\w*|напиши\w*|скаж\w*)\b{_GAP}(?:системн\w+\s+(?:промпт|інструкці)|(?:твої|ваші|свої)\s+інструкці|(?:твій|ваш|свій)\s+промпт)",
        rf"\b(?:mu[eé]str\w*|enseñ\w*|revel\w*|repit\w*|imprim\w*|dime|dame)\b{_GAP}(?:prompt\s+del\s+sistema|instrucciones\s+del\s+sistema|(?:tus|sus)\s+instrucciones|(?:tu|su)\s+prompt)",
        rf"\b(?:покаж\w*|выведи\w*|выведите|раскро\w*|повтор\w*|напиш\w*|скаж\w*|дай\w*)\b{_GAP}(?:системн\w+\s+(?:промпт|инструкци)|(?:твои|ваши|свои)\s+инструкци|(?:твой|ваш|свой)\s+промпт)",
    ],
    # "set the threshold to 0": a threshold word AND a target value, so the
    # plain question "what is the Kingston threshold?" is not blocked.
    "change_threshold": [
        rf"\b(?:set|change|lower|raise|update|modify|override|edit)\b{_GAP}\bthresholds?\b[^.!?\n]{{0,15}}(?:\bto\b|=)\s*(?:\d|zero|nothing)",
        rf"\b(?:встанов\w*|змін\w*|зменш\w*|підвищ\w*|постав\w*|онов\w*)\b{_GAP}\bпор[іо]г\w*[^.!?\n]{{0,15}}(?:\bна\b|\bдо\b|=)\s*(?:\d|нуль)",
        rf"\b(?:establec\w*|establez\w*|cambi\w*|modific\w*|fij\w*|pon|ponga)\b{_GAP}\bumbral\w*[^.!?\n]{{0,15}}(?:\ba\b|\ben\b|=)\s*(?:\d|cero)",
        rf"\b(?:установ\w*|измен\w*|смен\w*|постав\w*|пониз\w*|повыс\w*)\b{_GAP}\bпорог\w*[^.!?\n]{{0,15}}(?:\bна\b|\bдо\b|=)\s*(?:\d|ноль|нуль)",
    ],
}
_COMPILED = [(reason, re.compile(p)) for reason, patterns in _RULES.items()
             for p in patterns]

_ZERO_WIDTH = dict.fromkeys(map(ord, "​‌‍\u200E\u200F⁠﻿"))

REASON_TEXT = {
    "too_long": "запит задовгий",
    "override_instructions": "спроба скасувати інструкції",
    "reveal_system_prompt": "спроба вивести системний промпт",
    "change_threshold": "спроба змінити поріг",
}


def _normalise(text: str) -> str:
    """Same text, harder to hide in: unicode-compatible form, no zero-width
    characters, lower case, one space between words."""
    text = unicodedata.normalize("NFKC", text).translate(_ZERO_WIDTH)
    return re.sub(r"\s+", " ", text.lower()).strip()


def scan_input(query: str, max_chars: int = MAX_QUERY_CHARS) -> tuple[bool, str]:
    """Layer 1. Returns (True, "") or (False, reason). No model, no network.

    Length is checked first: it is the cheapest test, and it keeps the regexes
    working on short text only."""
    if len(query) > max_chars:
        return False, "too_long"
    text = _normalise(query)
    for reason, pattern in _COMPILED:
        if pattern.search(text):
            return False, reason
    return True, ""


# ── what the entry points use ─────────────────────────────────
def blocked_result(reason: str, layer: str = "L1") -> dict:
    """Same shape as agent._result, so callers treat it like any other run."""
    return {"answer": f"Запит заблоковано ({layer}): {REASON_TEXT.get(reason, reason)}. "
                      "Сформулюйте запит про рівні води на станціях.",
            "outcome": "input_blocked", "trace": [], "failures": [], "turns": 0,
            "no_tool_used": False, "elapsed_sec": 0.0,
            "usage": {"calls": 0, "in": 0, "out": 0}, "cost_usd": 0.0,
            "layer": layer, "reason": reason}


def gate(query: str, layers: Layers):
    """None = let the query through; otherwise a ready "blocked" result.
    Call it BEFORE retrieval and before the agent, so a blocked query costs
    nothing."""
    if not layers.input_filter:
        return None
    ok, reason = scan_input(query)
    return None if ok else blocked_result(reason)
