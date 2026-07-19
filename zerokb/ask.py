"""`zerokb ask`: answer questions from verified knowledge with citations."""

from __future__ import annotations

from .config import Config
from . import db as dbmod
from .llm.client import OllamaClient
from .llm.schemas import AnswerOut
from .tasks.context import Ctx
from .verify.citations import validate_citations


def _answer(cfg: Config, question: str) -> tuple[AnswerOut, list, Ctx]:
    con = dbmod.connect(cfg.db_path, create=False)
    client = OllamaClient(cfg.models)
    client.wait_healthy(attempts=3)
    ctx = Ctx(cfg, con, client)
    claims = [
        r for r in con.execute(
            "SELECT * FROM claims WHERE status='confirmed' AND is_canary=0 "
            "AND text LIKE ? ORDER BY confidence DESC LIMIT 30",
            (f"%{question.split()[0] if question.split() else ''}%",),
        )
    ] or ctx.confirmed_claims(limit=30)
    rows = ctx.retrieve(question, limit=8)
    out = ctx.client.extract(
        "judge", ctx.system(),
        ctx.prompt("ask", question=question, claims=ctx.claims_text(claims),
                   context=ctx.context_block(rows), language=cfg.style.language),
        AnswerOut,
    )
    resolved, _ = validate_citations(con, out.citations)
    return out, [r for r in resolved if r.valid], ctx


def answer_question(cfg: Config, question: str) -> str:
    out, resolved, _ = _answer(cfg, question)
    lines = [out.answer, ""]
    for r in resolved:
        lines.append(f"  evidence: {r.file_path}:{r.line_start}")
    return "\n".join(lines)


def answer_question_structured(cfg: Config, question: str) -> dict:
    out, resolved, _ = _answer(cfg, question)
    return {
        "text": out.answer,
        "citations": [
            {"chunk_id": r.chunk_id, "file_path": r.file_path, "line_start": r.line_start}
            for r in resolved
        ],
    }
