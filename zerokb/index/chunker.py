"""Chunking with stable IDs.

Code chunks follow function/class boundaries when known, otherwise fixed
windows. Chunk id = sha1(service:path:occurrence:normalized_text)[:12] —
content-addressed, so chunks that merely shift lines (e.g. an import added
at the top of the file) keep their IDs and citations survive re-mapping.
"""

from __future__ import annotations

import hashlib
from collections import Counter
from dataclasses import dataclass

MAX_CHUNK_LINES = 80
OVERLAP = 5


@dataclass
class Chunk:
    id: str
    line_start: int  # 1-based inclusive
    line_end: int
    text: str


def _norm(text: str) -> str:
    return "\n".join(l.rstrip() for l in text.splitlines()).strip()


def chunk_id(service: str, rel_path: str, text: str, occurrence: int = 0) -> str:
    key = f"{service}:{rel_path}:{occurrence}:{_norm(text)}".encode()
    return hashlib.sha1(key).hexdigest()[:12]


def chunk_by_boundaries(
    service: str, rel_path: str, source: str, boundaries: list[tuple[int, int]]
) -> list[Chunk]:
    """boundaries: sorted (start,end) line pairs of defs; gaps become window chunks."""
    lines = source.splitlines()
    n = len(lines)
    chunks: list[Chunk] = []
    covered = 0  # last line already chunked (0-based count)
    seen: Counter = Counter()  # identical texts get an occurrence counter

    def add(start: int, end: int):
        start, end = max(1, start), min(n, end)
        if end < start:
            return
        # split oversized ranges into windows
        s = start
        while s <= end:
            e = min(s + MAX_CHUNK_LINES - 1, end)
            text = "\n".join(lines[s - 1 : e])
            if text.strip():
                norm = _norm(text)
                occ = seen[norm]
                seen[norm] += 1
                chunks.append(Chunk(chunk_id(service, rel_path, text, occ), s, e, text))
            if e >= end:
                break
            s = e + 1 - OVERLAP
        return

    for start, end in sorted(boundaries):
        if start > covered + 1:
            add(covered + 1, start - 1)
        if end > covered:
            add(max(start, covered + 1), end)
            covered = end
    if covered < n:
        add(covered + 1, n)
    return chunks


def chunk_plain(service: str, rel_path: str, source: str) -> list[Chunk]:
    return chunk_by_boundaries(service, rel_path, source, [])
