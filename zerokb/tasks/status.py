"""`zerokb status`: progress, throughput, ETA."""

from __future__ import annotations

from ..config import Config
from .. import db as dbmod
from ..db import now, uj


def gather_status(con) -> dict:
    services = con.execute(
        "SELECT name, phase, status, score FROM services WHERE kind='internal' "
        "ORDER BY score DESC"
    ).fetchall()
    claims = {
        r["status"]: r["c"]
        for r in con.execute(
            "SELECT status, COUNT(*) c FROM claims WHERE is_canary=0 GROUP BY status"
        )
    }
    tasks = {
        r["status"]: r["c"]
        for r in con.execute("SELECT status, COUNT(*) c FROM tasks GROUP BY status")
    }
    artifacts = {
        f"{r['kind']}:{r['status']}": r["c"]
        for r in con.execute("SELECT kind, status, COUNT(*) c FROM artifacts GROUP BY kind, status")
    }
    # throughput over last hour
    hour_ago = now() - 3600
    done_last_hour = con.execute(
        "SELECT COUNT(*) c FROM events WHERE kind='task_done' AND ts > ?", (hour_ago,)
    ).fetchone()["c"]
    open_tasks = tasks.get("pending", 0) + tasks.get("leased", 0)
    eta_hours = round(open_tasks / done_last_hour, 1) if done_last_hour else None
    # canary health
    rows = con.execute(
        "SELECT data FROM events WHERE kind='canary_result' ORDER BY id DESC LIMIT 20"
    ).fetchall()
    canary_total = len(rows)
    canary_caught = sum(1 for r in rows if uj(r["data"]).get("caught"))
    unexplored = con.execute(
        "SELECT COUNT(*) c FROM entities e WHERE e.status='active' "
        "AND e.kind IN ('module','route','topic','table','job') "
        "AND NOT EXISTS (SELECT 1 FROM claims c2 WHERE c2.entity_ids LIKE '%' || e.id || '%')"
    ).fetchone()["c"]
    return {
        "services": [dict(s) for s in services],
        "claims": claims,
        "tasks": tasks,
        "artifacts": artifacts,
        "tasks_per_hour": done_last_hour,
        "open_tasks": open_tasks,
        "eta_hours": eta_hours,
        "canary": {"caught": canary_caught, "total": canary_total},
        "unexplored_entities": unexplored,
    }


def print_status(cfg: Config) -> None:
    if not cfg.db_path.exists():
        print("no knowledge base yet — run `zerokb map` first")
        return
    con = dbmod.connect(cfg.db_path, create=False)
    s = gather_status(con)
    print(f"services ({len(s['services'])}):")
    for svc in s["services"]:
        print(f"  {svc['name']:<30} phase={svc['phase']:<10} "
              f"{'DECOMMISSIONED' if svc['status'] != 'active' else ''}")
    print(f"claims:    {s['claims']}")
    print(f"tasks:     {s['tasks']}")
    print(f"artifacts: {s['artifacts']}")
    print(f"throughput: {s['tasks_per_hour']} tasks/hour; open: {s['open_tasks']}"
          + (f"; ETA ~{s['eta_hours']}h" if s["eta_hours"] else ""))
    if s["canary"]["total"]:
        print(f"canary catch-rate: {s['canary']['caught']}/{s['canary']['total']}")
    print(f"unexplored entities: {s['unexplored_entities']}")
    con.close()
