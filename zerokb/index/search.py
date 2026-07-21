"""Hybrid retrieval: FTS5 keyword search + embedding cosine, merged by rank."""

from __future__ import annotations

import re
import sqlite3

import numpy as np


def _fts_query(text: str) -> str:
    # quote tokens so code-ish queries don't break FTS syntax
    tokens = re.findall(r"\w+", text)[:20]
    return " OR ".join(f'"{t}"' for t in tokens) if tokens else '""'


def fts_search(con: sqlite3.Connection, query: str, limit: int = 20) -> list[tuple[str, float]]:
    try:
        rows = con.execute(
            "SELECT id, bm25(chunks_fts) AS score FROM chunks_fts "
            "WHERE chunks_fts MATCH ? ORDER BY score LIMIT ?",
            (_fts_query(query), limit),
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    return [(r["id"], -float(r["score"])) for r in rows]  # higher = better


def vector_search(
    con: sqlite3.Connection, query_vec: np.ndarray, limit: int = 20,
    file_ids: list[int] | None = None,
) -> list[tuple[str, float]]:
    where = "WHERE embedding IS NOT NULL AND status='active'"
    params: list = []
    if file_ids:
        where += f" AND file_id IN ({','.join('?' * len(file_ids))})"
        params = list(file_ids)
    rows = con.execute(f"SELECT id, embedding FROM chunks {where}", params).fetchall()
    if not rows:
        return []
    # skip rows embedded with a different model/dimension than the query
    qv = query_vec.astype(np.float32).reshape(-1)
    ids, vecs = [], []
    for r in rows:
        v = np.frombuffer(r["embedding"], dtype=np.float32)
        if v.shape == qv.shape:
            ids.append(r["id"])
            vecs.append(v)
    if not vecs:
        return []
    mat = np.stack(vecs)
    sims = mat @ qv
    order = np.argsort(-sims)[:limit]
    return [(ids[i], float(sims[i])) for i in order]


def hybrid_search(
    con: sqlite3.Connection,
    query: str,
    query_vec: np.ndarray | None = None,
    limit: int = 12,
) -> list[str]:
    """Reciprocal-rank fusion of FTS and vector results."""
    scores: dict[str, float] = {}
    for rank, (cid, _) in enumerate(fts_search(con, query, limit * 2)):
        scores[cid] = scores.get(cid, 0) + 1.0 / (rank + 10)
    if query_vec is not None:
        for rank, (cid, _) in enumerate(vector_search(con, query_vec, limit * 2)):
            scores[cid] = scores.get(cid, 0) + 1.0 / (rank + 10)
    return [cid for cid, _ in sorted(scores.items(), key=lambda kv: -kv[1])[:limit]]


def get_chunks(con: sqlite3.Connection, chunk_ids: list[str]) -> list[sqlite3.Row]:
    if not chunk_ids:
        return []
    q = ",".join("?" * len(chunk_ids))
    rows = con.execute(
        f"SELECT c.*, f.path AS file_path FROM chunks c "
        f"LEFT JOIN files f ON f.id=c.file_id WHERE c.id IN ({q})",
        chunk_ids,
    ).fetchall()
    by_id = {r["id"]: r for r in rows}
    return [by_id[c] for c in chunk_ids if c in by_id]


def render_chunks(rows: list[sqlite3.Row]) -> str:
    """Chunk context block given to LLMs — chunk ids are what they must cite."""
    parts = []
    for r in rows:
        parts.append(
            f"[chunk {r['id']}] {r['file_path']} lines {r['line_start']}-{r['line_end']}\n"
            f"{r['text']}"
        )
    return "\n\n".join(parts)
