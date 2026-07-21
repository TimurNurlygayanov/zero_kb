"""Operator feedback on generated descriptions: the human review loop.

Feedback is an operator instruction attached to a service's description
("rephrase X", "this sentence is wrong, drop it", "don't mention Y"). It is
the highest-trust input: card writers must follow it, even over extracted
facts. Non-dismissed feedback is included in EVERY future regeneration, so a
correction sticks across `zerokb update` runs.

Two application paths:
- on the fly: the web UI regenerates the card immediately when Ollama is up;
- queued: otherwise the orchestrator picks open feedback up on its next seed
  round (high priority).
"""

from __future__ import annotations

import sqlite3

from .config import Config
from .db import j, log_event, now


DEFAULT_INSTRUCTION = "Rework this part — the operator flagged it as wrong or unclear."


def add(con: sqlite3.Connection, service_id: int | None, instruction: str,
        kind: str = "service_card", selected_text: str | None = None,
        page_url: str | None = None) -> int | None:
    instruction = " ".join(instruction.split())
    if not instruction and not selected_text:
        return None
    cur = con.execute(
        "INSERT INTO feedback(kind, service_id, instruction, selected_text, page_url, "
        "status, created_at) VALUES(?,?,?,?,?,'open',?)",
        (kind, service_id, instruction or DEFAULT_INSTRUCTION,
         (selected_text or "").strip()[:1000] or None, page_url, now()),
    )
    log_event(con, "feedback_added", service_id=service_id,
              instruction=(instruction or DEFAULT_INSTRUCTION)[:120])
    return cur.lastrowid


def active_for_service(con: sqlite3.Connection, service_id: int) -> list[sqlite3.Row]:
    """All feedback the writer must honor — open AND already-applied."""
    return con.execute(
        "SELECT * FROM feedback WHERE service_id=? AND status != 'dismissed' ORDER BY id",
        (service_id,),
    ).fetchall()


def mark_applied(con: sqlite3.Connection, service_id: int) -> int:
    cur = con.execute(
        "UPDATE feedback SET status='applied', applied_at=? "
        "WHERE service_id=? AND status='open'",
        (now(), service_id),
    )
    return cur.rowcount


def dismiss(con: sqlite3.Connection, feedback_id: int) -> None:
    con.execute("UPDATE feedback SET status='dismissed' WHERE id=?", (feedback_id,))


def open_service_ids(con: sqlite3.Connection) -> list[int]:
    return [
        r["service_id"] for r in con.execute(
            "SELECT DISTINCT service_id FROM feedback WHERE status='open' "
            "AND service_id IS NOT NULL"
        )
    ]


def apply_now(cfg: Config, con: sqlite3.Connection, service_id: int,
              client=None) -> bool:
    """Regenerate the service's card immediately (web-process path).

    Returns False when no LLM is reachable — the feedback stays open and the
    orchestrator applies it on its next round instead.
    """
    from .llm.client import LLMError, OllamaClient
    from .tasks.context import Ctx
    from .tasks.handlers import handle_infra_card, handle_service_card

    client = client or OllamaClient(cfg.models)
    if not client.ping():
        return False
    svc = con.execute("SELECT * FROM services WHERE id=?", (service_id,)).fetchone()
    if svc is None:
        return False
    ctx = Ctx(cfg, con, client)
    handler = handle_infra_card if svc["kind"] == "infra" else handle_service_card
    task = {"id": 0, "type": "feedback_apply", "round": 0,
            "service_id": service_id, "payload": j({"stage": "feedback"})}
    try:
        handler(ctx, task)
    except LLMError:
        return False
    return True
