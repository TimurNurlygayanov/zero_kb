"""Chunking with stable IDs.

Code chunks follow function/class boundaries when known, otherwise fixed
windows. Chunk id = sha1(service:path:line_start)[:12] — stable across runs
so citations survive re-mapping of unchanged files.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass

MAX_CHUNK_LINES = 80
OVERLAP = 5


@dataclass
class Chunk:
    id: str
    line_start: int  # 1-based inclusive
    line_end: int
    text: str


def chunk_id(service: str, rel_path: str, line_start: int) -> str:
    key = f"{service}:{rel_path}:{line_start}".encode()
    return hashlib.sha1(key).hexdigest()[:12]


def chunk_by_boundaries(
    service: str, rel_path: str, source: str, boundaries: list[tuple[int, int]]
) -> list[Chunk]:
    """boundaries: sorted (start,end) line pairs of defs; gaps become window chunks."""
    lines = source.splitlines()
    n = len(lines)
    chunks: list[Chunk] = []
    covered = 0  # last line already chunked (0-based count)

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
                chunks.append(Chunk(chunk_id(service, rel_path, s), s, e, text))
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
