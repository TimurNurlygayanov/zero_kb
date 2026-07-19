"""Deterministic citation validation.

The model cites chunk_id + short quote (never file paths or line numbers — local
models are unreliable at both). We locate the quote inside the chunk with
whitespace-tolerant matching and compute file:line ourselves. Quote not found
=> citation invalid => claim rejected.
"""

from __future__ import annotations

import difflib
import re
import sqlite3
from dataclasses import dataclass


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip().lower()


@dataclass
class ResolvedCitation:
    chunk_id: str
    quote: str
    file_path: str | None
    line_start: int | None
    line_end: int | None
    valid: bool
    reason: str = ""


def locate_quote(chunk_text: str, chunk_line_start: int, quote: str) -> tuple[int, int] | None:
    """Return (line_start, line_end) of quote inside chunk, or None."""
    if not quote.strip():
        return None
    nq = _norm(quote)
    lines = chunk_text.splitlines()
    # exact normalized containment over a sliding window of lines
    n_quote_lines = max(1, len(quote.splitlines()))
    for width in (n_quote_lines, n_quote_lines + 1, n_quote_lines + 2):
        for i in range(0, len(lines) - width + 1):
            window = " ".join(lines[i : i + width])
            if nq in _norm(window):
                return chunk_line_start + i, chunk_line_start + i + width - 1
    # fuzzy fallback: best matching window by similarity ratio
    best: tuple[float, int, int] | None = None
    for width in range(n_quote_lines, min(n_quote_lines + 3, len(lines)) + 1):
        for i in range(0, len(lines) - width + 1):
            window = _norm(" ".join(lines[i : i + width]))
            ratio = difflib.SequenceMatcher(None, nq, window).ratio()
            if best is None or ratio > best[0]:
                best = (ratio, i, width)
    if best and best[0] >= 0.85:
        _, i, width = best
        return chunk_line_start + i, chunk_line_start + i + width - 1
    return None


def resolve_citation(con: sqlite3.Connection, chunk_id: str, quote: str) -> ResolvedCitation:
    row = con.execute(
        "SELECT c.text, c.line_start, f.path FROM chunks c "
        "LEFT JOIN files f ON f.id = c.file_id WHERE c.id = ?",
        (chunk_id,),
    ).fetchone()
    if row is None:
        return ResolvedCitation(chunk_id, quote, None, None, None, False, "unknown chunk")
    loc = locate_quote(row["text"], row["line_start"], quote)
    if loc is None:
        return ResolvedCitation(
            chunk_id, quote, row["path"], None, None, False, "quote not found in chunk"
        )
    return ResolvedCitation(chunk_id, quote, row["path"], loc[0], loc[1], True)


def validate_citations(
    con: sqlite3.Connection, citations: list
) -> tuple[list[ResolvedCitation], bool]:
    """Resolve a list of schema Citation objects; all must be valid."""
    resolved = [resolve_citation(con, c.chunk_id, c.quote) for c in citations]
    return resolved, bool(resolved) and all(r.valid for r in resolved)


def store_citations(con: sqlite3.Connection, claim_id: int, resolved: list[ResolvedCitation]) -> None:
    for r in resolved:
        con.execute(
            "INSERT INTO citations(claim_id, chunk_id, quote, file_path, line_start, line_end, valid) "
            "VALUES(?,?,?,?,?,?,?)",
            (claim_id, r.chunk_id, r.quote, r.file_path, r.line_start, r.line_end, int(r.valid)),
        )
