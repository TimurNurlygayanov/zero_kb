"""Dedup gate for stories / test cases / bugs.

Deterministic: token-overlap and step-subset checks, plus embedding cosine when
embeddings are available. A new item that is a duplicate or a step-subset of an
existing one is rejected before it ever becomes an artifact.
"""

from __future__ import annotations

import re
import sqlite3

import numpy as np

from .db import uj

SIM_THRESHOLD = 0.92
TOKEN_JACCARD_THRESHOLD = 0.8


def _tokens(text: str) -> set[str]:
    return {t for t in re.findall(r"[a-z0-9_]+", text.lower()) if len(t) > 2}


def _steps_of(fields: dict) -> list[str]:
    for key in ("main_steps", "steps"):
        v = fields.get(key)
        if isinstance(v, list):
            return [str(s) for s in v]
    # bug reports keep their trigger scenario here, not under "steps"
    trigger = fields.get("how_to_trigger_it")
    if isinstance(trigger, str) and trigger.strip():
        return [trigger]
    return []


def is_duplicate(
    con: sqlite3.Connection,
    kind: str,
    title: str,
    fields: dict,
    embedding: np.ndarray | None = None,
    service_id: int | None = None,
    flow_entity_id: int | None = None,
) -> tuple[bool, str]:
    """Returns (duplicate?, reason). Compared against existing artifacts of same kind.

    When a scope is given (stories/test cases), only artifacts from the same
    flow or the same service count as candidates — a happy-path test for one
    service is not a duplicate of a happy-path test for another. Bugs pass no
    scope: the same defect seen from two services must still merge.
    """
    new_tokens = _tokens(title + " " + " ".join(_steps_of(fields)))
    new_steps = [_tokens(s) for s in _steps_of(fields)]

    where = "kind=? AND status != 'rejected'"
    params: list = [kind]
    if service_id is not None or flow_entity_id is not None:
        where += (" AND (COALESCE(flow_entity_id,-1)=COALESCE(?,-2)"
                  " OR COALESCE(service_id,-1)=COALESCE(?,-2))")
        params += [flow_entity_id, service_id]
    rows = con.execute(
        f"SELECT id, ref, title, fields, embedding FROM artifacts WHERE {where}",
        params,
    ).fetchall()
    for r in rows:
        old_fields = uj(r["fields"])
        old_tokens = _tokens((r["title"] or "") + " " + " ".join(_steps_of(old_fields)))
        if new_tokens and old_tokens:
            jac = len(new_tokens & old_tokens) / len(new_tokens | old_tokens)
            if jac >= TOKEN_JACCARD_THRESHOLD:
                return True, f"near-duplicate of {r['ref']} (token overlap {jac:.2f})"
        # step-subset: every new step is contained in some old step
        old_steps = [_tokens(s) for s in _steps_of(old_fields)]
        if new_steps and old_steps and len(new_steps) < len(old_steps):
            def contained(ns):
                return any(ns and len(ns & os_) / len(ns) >= 0.8 for os_ in old_steps)
            if all(contained(ns) for ns in new_steps):
                return True, f"step-subset of {r['ref']}"
        if embedding is not None and r["embedding"]:
            old_vec = np.frombuffer(r["embedding"], dtype=np.float32)
            if old_vec.shape == embedding.shape:
                sim = float(old_vec @ embedding)
                if sim >= SIM_THRESHOLD:
                    return True, f"embedding-duplicate of {r['ref']} (cos {sim:.2f})"
    return False, ""
