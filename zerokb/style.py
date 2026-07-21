"""Deterministic style gate: short, plain, complete — enforced, not prompted."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from .config import StyleConfig

DEFAULT_BANNED = [
    "utilize", "leverage", "facilitate", "it is worth noting", "it seems",
    "possibly", "delve", "robust", "seamless", "cutting-edge", "furthermore",
    "in conclusion", "as an ai", "comprehensive overview",
]

# Precision gate for story text and test-case expected results: these phrases
# mean the writer named no exact field, value, or outcome. Deliberately a code
# default (NOT the operator-editable banned_phrases.txt, which is for cards)
# so tests stay deterministic.
VAGUE_PHRASES = [
    "observe the expected result",
    "verify the outcome",
    "works as expected",
    "the expected result occurs",
    "check the result",
    "should work correctly",
]


@dataclass
class StyleReport:
    ok: bool
    problems: list[str] = field(default_factory=list)


def load_banned_phrases(prompts_dir: Path | None) -> list[str]:
    if prompts_dir:
        f = prompts_dir / "banned_phrases.txt"
        if f.exists():
            return [
                line.strip().lower()
                for line in f.read_text(encoding="utf-8").splitlines()
                if line.strip() and not line.startswith("#")
            ]
    return DEFAULT_BANNED


def find_vague(text: str) -> list[str]:
    """Vague phrases found in the text (word-boundary, case-insensitive)."""
    low = " ".join(text.lower().split())
    return [
        p for p in VAGUE_PHRASES
        if re.search(r"(?<![a-z0-9])" + re.escape(p) + r"(?![a-z0-9])", low)
    ]


def check_text(text: str, max_words: int, cfg: StyleConfig, banned: list[str]) -> StyleReport:
    problems: list[str] = []
    words = len(text.split())
    if words > max_words:
        problems.append(f"too long: {words} words (max {max_words})")
    low = text.lower()
    for phrase in banned:
        # word-boundary match: "possibly" must not fire inside "impossibly"
        if re.search(r"(?<![a-z0-9])" + re.escape(phrase) + r"(?![a-z0-9])", low):
            problems.append(f"banned phrase: '{phrase}'")
    for sentence in re.split(r"[.!?]\s", text):
        n = len(sentence.split())
        if n > cfg.max_sentence_words:
            problems.append(f"sentence too long ({n} words): '{sentence[:60]}...'")
    return StyleReport(ok=not problems, problems=problems)
