"""Persistent task queue: priority-ordered, leased, resumable."""

from __future__ import annotations

import sqlite3

from ..db import j, now

LEASE_SECONDS = 1800


def enqueue(
    con: sqlite3.Connection,
    type: str,
    role: str,
    service_id: int | None,
    payload: dict,
    priority: float = 0.0,
    round: int = 0,
) -> int | None:
    """Idempotent: (type, service_id, payload) is unique — re-seeding is safe."""
    cur = con.execute(
        "INSERT OR IGNORE INTO tasks(type, role, service_id, payload, priority, round, created_at, updated_at) "
        "VALUES(?,?,?,?,?,?,?,?)",
        (type, role, service_id, j(payload), priority, round, now(), now()),
    )
    return cur.lastrowid if cur.rowcount else None


def lease_next(con: sqlite3.Connection, role: str | None = None) -> sqlite3.Row | None:
    t = now()
    where = "(status='pending' OR (status='leased' AND lease_until < ?))"
    params: list = [t]
    if role:
        where += " AND role=?"
        params.append(role)
    row = con.execute(
        f"SELECT * FROM tasks WHERE {where} ORDER BY priority DESC, id ASC LIMIT 1", params
    ).fetchone()
    if row is None:
        return None
    con.execute(
        "UPDATE tasks SET status='leased', lease_until=?, attempts=attempts+1, updated_at=? WHERE id=?",
        (t + LEASE_SECONDS, t, row["id"]),
    )
    return con.execute("SELECT * FROM tasks WHERE id=?", (row["id"],)).fetchone()


def pending_roles(con: sqlite3.Connection) -> list[tuple[str, int]]:
    t = now()
    rows = con.execute(
        "SELECT role, COUNT(*) c FROM tasks "
        "WHERE status='pending' OR (status='leased' AND lease_until < ?) "
        "GROUP BY role ORDER BY c DESC",
        (t,),
    ).fetchall()
    return [(r["role"], r["c"]) for r in rows]


def complete(con: sqlite3.Connection, task_id: int, result: dict | None = None) -> None:
    con.execute(
        "UPDATE tasks SET status='done', result=?, updated_at=? WHERE id=?",
        (j(result or {}), now(), task_id),
    )


def fail(con: sqlite3.Connection, task_id: int, error: str, max_attempts: int) -> None:
    row = con.execute("SELECT attempts FROM tasks WHERE id=?", (task_id,)).fetchone()
    status = "failed" if row and row["attempts"] >= max_attempts else "pending"
    con.execute(
        "UPDATE tasks SET status=?, error=?, lease_until=NULL, updated_at=? WHERE id=?",
        (status, error[:500], now(), task_id),
    )


def counts(con: sqlite3.Connection) -> dict[str, int]:
    return {
        r["status"]: r["c"]
        for r in con.execute("SELECT status, COUNT(*) c FROM tasks GROUP BY status")
    }


def open_tasks_for_service(con: sqlite3.Connection, service_id: int, types: list[str]) -> int:
    q = ",".join("?" * len(types))
    return con.execute(
        f"SELECT COUNT(*) c FROM tasks WHERE service_id=? AND type IN ({q}) "
        "AND status IN ('pending','leased')",
        (service_id, *types),
    ).fetchone()["c"]
