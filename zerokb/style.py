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


def check_text(text: str, max_words: int, cfg: StyleConfig, banned: list[str]) -> StyleReport:
    problems: list[str] = []
    words = len(text.split())
    if words > max_words:
        problems.append(f"too long: {words} words (max {max_words})")
    low = text.lower()
    for phrase in banned:
        if phrase in low:
            problems.append(f"banned phrase: '{phrase}'")
    for sentence in re.split(r"[.!?]\s", text):
        n = len(sentence.split())
        if n > cfg.max_sentence_words:
            problems.append(f"sentence too long ({n} words): '{sentence[:60]}...'")
    return StyleReport(ok=not problems, problems=problems)


def word_cap_for(kind: str, cfg: StyleConfig) -> int:
    return {
        "service_card": cfg.max_words_service_page,
        "story": cfg.max_words_story,
        "test_case": cfg.max_words_test_case,
        "bug": cfg.max_words_bug_report,
    }.get(kind, cfg.max_words_service_page)
