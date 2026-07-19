"""Claim lifecycle: creation with citation validation, votes, status transitions,
canary injection.

A claim only ever enters the DB with programmatically validated citations.
Confirmation requires K independent votes (K by stakes). One refutation sends it
to 'refuted'; a mix of confirm+refute marks it 'conflicting' (a first-class
output, not silently resolved).
"""

from __future__ import annotations

import random
import sqlite3

from .config import VerificationConfig
from .db import j, log_event, now, uj
from .verify.citations import ResolvedCitation, store_citations

CANARY_TEMPLATES = [
    "The function {name} deletes all database rows every time it runs.",
    "{name} retries failed calls exactly 17 times before giving up.",
    "{name} sends an email to the site administrator on every invocation.",
    "The value returned by {name} is always cached for 24 hours.",
    "{name} acquires a global distributed lock before doing any work.",
]


def k_required(stakes: str, vc: VerificationConfig) -> int:
    return {"low": vc.k_low, "high": vc.k_high, "bug": vc.k_bug}[stakes]


def create_claim(
    con: sqlite3.Connection,
    *,
    type: str,
    stakes: str,
    text: str,
    service_id: int | None,
    entity_ids: list[int],
    resolved_citations: list[ResolvedCitation],
    provenance: dict,
    data: dict | None = None,
    round: int = 0,
    is_canary: bool = False,
) -> int | None:
    """Insert a claim; returns claim id, or None if citations were invalid."""
    if not is_canary and (not resolved_citations or not all(c.valid for c in resolved_citations)):
        log_event(con, "claim_rejected", reason="invalid_citations", text=text[:120])
        return None
    cur = con.execute(
        "INSERT INTO claims(type, stakes, service_id, entity_ids, text, data, status, "
        "provenance, is_canary, round, created_at, updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (type, stakes, service_id, j(entity_ids), text, j(data or {}), "unverified",
         j(provenance), int(is_canary), round, now(), now()),
    )
    claim_id = cur.lastrowid
    store_citations(con, claim_id, resolved_citations)
    return claim_id


def record_vote(
    con: sqlite3.Connection,
    claim_id: int,
    verdict: str,
    reasoning: str,
    model: str,
    task_id: int | None,
    vc: VerificationConfig,
) -> str:
    """Store a vote and update the claim status. Returns the new status."""
    con.execute(
        "INSERT INTO votes(claim_id, verdict, reasoning, model, task_id, created_at) "
        "VALUES(?,?,?,?,?,?)",
        (claim_id, verdict, reasoning, model, task_id, now()),
    )
    claim = con.execute("SELECT * FROM claims WHERE id=?", (claim_id,)).fetchone()
    votes = con.execute(
        "SELECT verdict, COUNT(*) c FROM votes WHERE claim_id=? GROUP BY verdict", (claim_id,)
    ).fetchall()
    confirms = sum(v["c"] for v in votes if v["verdict"] == "confirm")
    refutes = sum(v["c"] for v in votes if v["verdict"] == "refute")

    if claim["is_canary"]:
        # canaries measure the verifier, they never become knowledge
        caught = verdict == "refute"
        log_event(con, "canary_result", claim_id=claim_id, caught=caught)
        con.execute("UPDATE claims SET status='rejected', updated_at=? WHERE id=?", (now(), claim_id))
        return "rejected"

    need = k_required(claim["stakes"], vc)
    if confirms > 0 and refutes > 0:
        status = "conflicting"
    elif refutes > 0:
        status = "refuted"
    elif confirms >= need:
        status = "confirmed"
    else:
        status = "unverified"
    con.execute(
        "UPDATE claims SET status=?, confidence=?, updated_at=? WHERE id=?",
        (status, confirms / max(1, confirms + refutes), now(), claim_id),
    )
    if status == "confirmed":
        log_event(con, "claim_confirmed", claim_id=claim_id)
    return status


def votes_needed(con: sqlite3.Connection, claim_id: int, vc: VerificationConfig) -> int:
    claim = con.execute("SELECT stakes, status, is_canary FROM claims WHERE id=?", (claim_id,)).fetchone()
    if claim is None or claim["status"] not in ("unverified", "stale"):
        return 0
    if claim["is_canary"]:
        return 1
    confirms = con.execute(
        "SELECT COUNT(*) c FROM votes WHERE claim_id=? AND verdict='confirm'", (claim_id,)
    ).fetchone()["c"]
    return max(0, k_required(claim["stakes"], vc) - confirms)


def canary_stats(con: sqlite3.Connection, window: int) -> tuple[int, int]:
    """(caught, total) over the last `window` canary results."""
    rows = con.execute(
        "SELECT data FROM events WHERE kind='canary_result' ORDER BY id DESC LIMIT ?", (window,)
    ).fetchall()
    total = len(rows)
    caught = sum(1 for r in rows if uj(r["data"]).get("caught"))
    return caught, total


def make_canary(con: sqlite3.Connection, service_id: int, rng: random.Random) -> int | None:
    """Create a deliberately false claim about a real entity, with real citations."""
    ent = con.execute(
        "SELECT e.id, e.name, e.file_id FROM entities e "
        "WHERE e.service_id=? AND e.kind='function' AND e.status='active' AND e.file_id IS NOT NULL "
        "ORDER BY RANDOM() LIMIT 1",
        (service_id,),
    ).fetchone()
    if ent is None:
        return None
    chunk = con.execute(
        "SELECT c.id, c.text, c.line_start, f.path FROM chunks c JOIN files f ON f.id=c.file_id "
        "WHERE c.file_id=? LIMIT 1", (ent["file_id"],),
    ).fetchone()
    if chunk is None:
        return None
    text = rng.choice(CANARY_TEMPLATES).format(name=ent["name"])
    quote_line = chunk["text"].splitlines()[0] if chunk["text"].splitlines() else ""
    citation = ResolvedCitation(
        chunk_id=chunk["id"], quote=quote_line, file_path=chunk["path"],
        line_start=chunk["line_start"], line_end=chunk["line_start"], valid=True,
    )
    return create_claim(
        con, type="behavior", stakes="low", text=text, service_id=service_id,
        entity_ids=[ent["id"]], resolved_citations=[citation],
        provenance={"source": "canary"}, is_canary=True,
    )
