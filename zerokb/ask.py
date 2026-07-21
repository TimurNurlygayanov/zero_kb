"""`zerokb ask`: answer questions from verified knowledge with citations."""

from __future__ import annotations

import re
import sqlite3

from .config import Config
from . import db as dbmod
from .llm.client import OllamaClient
from .llm.schemas import AnswerOut
from .tasks.context import Ctx
from .verify.citations import validate_citations

# Small English stopword list — enough to keep question words ("what", "when",
# "does") out of the claim pre-filter without pulling in a dependency.
_STOPWORDS = frozenset("""
a about after again all also am an and any are as at be because been before
being between both but by can could did do does doing down during each few for
from further had has have having he her here hers him his how i if in into is
it its itself just like me more most my no nor not now of off on once only or
other our ours out over own same she should so some such than that the their
theirs them then there these they this those through to too under until up us
very was we were what when where which while who whom why will with would you
your yours happen happens happened
""".split())


def _informative_words(question: str, top: int = 4) -> list[str]:
    """The most informative words of the question, for claim pre-filtering."""
    words = re.findall(r"[A-Za-z_][A-Za-z0-9_\-]*", question.lower())
    uniq: list[str] = []
    for w in words:
        if len(w) >= 3 and w not in _STOPWORDS and w not in uniq:
            uniq.append(w)
    # longer words are usually more specific ("payment" over "get")
    uniq.sort(key=len, reverse=True)
    return uniq[:top]


def _prefilter_claims(con: sqlite3.Connection, question: str) -> list[sqlite3.Row]:
    words = _informative_words(question)
    if not words:
        return []
    cond = " OR ".join("text LIKE ?" for _ in words)
    return con.execute(
        f"SELECT * FROM claims WHERE status='confirmed' AND is_canary=0 AND ({cond}) "
        "ORDER BY confidence DESC LIMIT 30",
        [f"%{w}%" for w in words],
    ).fetchall()


def _answer(cfg: Config, question: str, client=None) -> tuple[AnswerOut, list]:
    con = dbmod.connect(cfg.db_path, create=False)
    try:
        client = client or OllamaClient(cfg.models)
        client.wait_healthy(attempts=3)
        ctx = Ctx(cfg, con, client)
        claims = _prefilter_claims(con, question) or ctx.confirmed_claims(limit=30)
        rows = ctx.retrieve(question, limit=8)
        out = ctx.client.extract(
            "judge", ctx.system(),
            ctx.prompt("ask", question=question, claims=ctx.claims_text(claims),
                       context=ctx.context_block(rows), language=cfg.style.language),
            AnswerOut,
        )
        resolved, _ = validate_citations(con, out.citations)
        return out, [r for r in resolved if r.valid]
    finally:
        con.close()


def answer_question(cfg: Config, question: str) -> str:
    out, resolved = _answer(cfg, question)
    lines = [out.answer, ""]
    for r in resolved:
        lines.append(f"  evidence: {r.file_path}:{r.line_start}")
    return "\n".join(lines)


def answer_question_structured(cfg: Config, question: str) -> dict:
    out, resolved = _answer(cfg, question)
    return {
        "text": out.answer,
        "citations": [
            {"chunk_id": r.chunk_id, "file_path": r.file_path, "line_start": r.line_start}
            for r in resolved
        ],
    }
