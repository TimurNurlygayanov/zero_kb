"""Artifact helpers: refs (US-/TC-/BUG-), creation, template field mapping."""

from __future__ import annotations

import re
import sqlite3

import numpy as np

from .db import j, now

PREFIX = {"story": "US", "test_case": "TC", "bug": "BUG", "service_card": "CARD", "flow": "FLOW"}


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (name or "x").lower()).strip("-")[:20]


def next_ref(con: sqlite3.Connection, kind: str, service_name: str | None) -> str:
    prefix = PREFIX.get(kind, kind.upper())
    scope = f"{prefix}-{_slug(service_name)}" if service_name else prefix
    n = con.execute(
        "SELECT COUNT(*) c FROM artifacts WHERE kind=? AND ref LIKE ?",
        (kind, scope + "-%"),
    ).fetchone()["c"]
    return f"{scope}-{n + 1:03d}"


def create_artifact(
    con: sqlite3.Connection,
    *,
    kind: str,
    service_id: int | None,
    service_name: str | None,
    flow_entity_id: int | None,
    priority: str | None,
    title: str,
    fields: dict,
    claim_ids: list[int],
    status: str = "draft",
    embedding: np.ndarray | None = None,
) -> tuple[int, str]:
    ref = next_ref(con, kind, service_name)
    cur = con.execute(
        "INSERT INTO artifacts(kind, ref, service_id, flow_entity_id, priority, title, "
        "fields, claim_ids, status, embedding, created_at, updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (kind, ref, service_id, flow_entity_id, priority, title, j(fields), j(claim_ids),
         status, embedding.tobytes() if embedding is not None else None, now(), now()),
    )
    return cur.lastrowid, ref


def set_status(con: sqlite3.Connection, artifact_id: int, status: str) -> None:
    con.execute(
        "UPDATE artifacts SET status=?, updated_at=? WHERE id=?", (status, now(), artifact_id)
    )


def update_fields(con: sqlite3.Connection, artifact_id: int, patch: dict) -> None:
    from .db import uj

    row = con.execute("SELECT fields FROM artifacts WHERE id=?", (artifact_id,)).fetchone()
    fields = uj(row["fields"]) if row else {}
    fields.update(patch)
    con.execute(
        "UPDATE artifacts SET fields=?, updated_at=? WHERE id=?", (j(fields), now(), artifact_id)
    )


def priority_from_score(score: float, max_score: float) -> str:
    if max_score <= 0:
        return "P2"
    ratio = score / max_score
    if ratio >= 0.75:
        return "P0"
    if ratio >= 0.5:
        return "P1"
    if ratio >= 0.25:
        return "P2"
    return "P3"
