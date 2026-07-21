"""Adversarial claim verification (refutation-biased) + canary health."""

from __future__ import annotations

import json

from .. import claims as claims_mod
from ..db import uj
from ..llm.schemas import VerdictOut


def handle_verify_claim(ctx, task) -> dict:
    payload = uj(task["payload"])
    claim_id = payload["claim_id"]
    claim = ctx.con.execute("SELECT * FROM claims WHERE id=?", (claim_id,)).fetchone()
    if claim is None or claim["status"] not in ("unverified", "stale"):
        return {"skipped": True}

    # varied retrieval per vote round so votes are not identical context replays
    vote_index = payload.get("vote_index", 0)
    entity_names = []
    for eid in json.loads(claim["entity_ids"] or "[]"):
        e = ctx.entity(eid)
        if e:
            entity_names.append(e["qualname"] or e["name"])
    query = f"{claim['text']} {' '.join(entity_names)}"
    rows = ctx.retrieve_varied(query, vote_index, limit=6)
    # always include the cited chunks themselves
    cited = ctx.con.execute(
        "SELECT c.*, f.path AS file_path FROM citations ct "
        "JOIN chunks c ON c.id = ct.chunk_id LEFT JOIN files f ON f.id=c.file_id "
        "WHERE ct.claim_id=?", (claim_id,),
    ).fetchall()
    seen = {r["id"] for r in rows}
    rows += [r for r in cited if r["id"] not in seen]

    # two-step: free-text adversarial analysis first, then a small extraction —
    # reasoning inside the JSON constraint degrades the judge (PLAN §13.6)
    _, out = ctx.client.two_step(
        "judge",
        "judge",
        ctx.system(),
        ctx.prompt(
            "verify_claim",
            service=ctx.service_name(claim["service_id"]),
            claim=claim["text"],
            context=ctx.context_block(rows),
        ),
        "Extract the final verdict ('confirm' or 'refute') and 1-2 short "
        "sentences of reasoning as structured data.",
        VerdictOut,
    )
    verdict = "confirm" if out.verdict.strip().lower().startswith("confirm") else "refute"
    status = claims_mod.record_vote(
        ctx.con, claim_id, verdict, out.reasoning, ctx.client.role("judge").model,
        task["id"], ctx.cfg.verification,
    )
    return {"verdict": verdict, "claim_status": status}


def canary_health(ctx) -> tuple[bool, float]:
    """(healthy?, catch_rate). Unhealthy => pause verification, flag operator."""
    vc = ctx.cfg.verification
    caught, total = claims_mod.canary_stats(ctx.con, vc.canary_window)
    if total < 5:
        return True, 1.0
    rate = caught / total
    return rate >= vc.canary_min_catch_rate, rate
