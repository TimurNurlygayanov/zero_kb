"""View models shared by the live server and the static export."""

from __future__ import annotations

import json
import re
import sqlite3

from ..db import uj

PRIORITY_ORDER = {"P0": 0, "P1": 1, "P2": 2, "P3": 3, None: 4}
SEVERITY_ORDER = {"critical": 0, "high": 1, "medium": 2, "low": 3, None: 4}


def slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (name or "x").lower()).strip("-")


def services_overview(con: sqlite3.Connection) -> list[dict]:
    out = []
    for s in con.execute(
        "SELECT * FROM services WHERE kind='internal' ORDER BY score DESC"
    ).fetchall():
        counts = {}
        for kind in ("story", "test_case", "bug"):
            counts[kind] = con.execute(
                "SELECT COUNT(*) c FROM artifacts WHERE kind=? AND service_id=? AND status='verified'",
                (kind, s["id"]),
            ).fetchone()["c"]
        confirmed = con.execute(
            "SELECT COUNT(*) c FROM claims WHERE service_id=? AND status='confirmed' AND is_canary=0",
            (s["id"],),
        ).fetchone()["c"]
        out.append({**dict(s), "slug": slug(s["name"]), "counts": counts, "confirmed": confirmed})
    return out


def service_detail(con: sqlite3.Connection, name: str) -> dict | None:
    s = con.execute("SELECT * FROM services WHERE name=?", (name,)).fetchone()
    if s is None:
        return None
    sid = s["id"]
    card = con.execute(
        "SELECT fields FROM artifacts WHERE kind='service_card' AND service_id=?", (sid,)
    ).fetchone()
    entities = {}
    for kind in ("route", "table", "job"):
        entities[kind] = [
            dict(r) for r in con.execute(
                "SELECT * FROM entities WHERE service_id=? AND kind=? AND status='active' "
                "ORDER BY score DESC", (sid, kind),
            )
        ]
    topics = [
        {**dict(r), "meta_parsed": uj(r["meta"])}
        for r in con.execute("SELECT * FROM entities WHERE kind='topic' AND status='active'")
        if name in (uj(r["meta"]).get("producers", []) + uj(r["meta"]).get("consumers", []))
    ]
    externals = [
        dict(r) for r in con.execute(
            "SELECT DISTINCT e.* FROM entities e JOIN edges ed ON ed.dst=e.id "
            "JOIN entities src ON src.id=ed.src "
            "WHERE e.kind='external_service' AND src.service_id=?", (sid,),
        )
    ]
    arts = {}
    for kind in ("story", "test_case", "bug"):
        arts[kind] = artifacts_list(con, kind, service_id=sid)
    claims = claims_list(con, service_id=sid, status="confirmed", limit=200)
    card_text = uj(card["fields"]).get("text") if card else None
    paragraphs = [p.strip() for p in (card_text or "").split("\n\n") if p.strip()]
    return {
        "service": dict(s), "slug": slug(name),
        "card_paragraphs": paragraphs,
        "entities": entities, "topics": topics, "externals": externals,
        "artifacts": arts, "claims": claims,
    }


def artifacts_list(con, kind: str, service_id: int | None = None,
                   status: str = "verified") -> list[dict]:
    q = "SELECT a.*, e.name AS flow_name, e.score AS flow_score FROM artifacts a " \
        "LEFT JOIN entities e ON e.id = a.flow_entity_id WHERE a.kind=? AND a.status=?"
    params: list = [kind, status]
    if service_id is not None:
        q += " AND a.service_id=?"
        params.append(service_id)
    rows = []
    for r in con.execute(q, params).fetchall():
        d = dict(r)
        d["fields_parsed"] = uj(r["fields"])
        d["claim_id_list"] = json.loads(r["claim_ids"] or "[]")
        d["flow_group"] = d["fields_parsed"].get("flow") or d["flow_name"] or "Ungrouped"
        rows.append(d)
    return rows


def grouped_by_flow(con, kind: str, service_id: int | None = None) -> list[dict]:
    """Groups ordered by flow priority (score), items by priority within group."""
    items = artifacts_list(con, kind, service_id)
    flow_scores: dict[str, float] = {}
    groups: dict[str, list] = {}
    for it in items:
        g = it["flow_group"]
        groups.setdefault(g, []).append(it)
        flow_scores[g] = max(flow_scores.get(g, 0), it.get("flow_score") or 0)
    key = "priority"
    order = SEVERITY_ORDER if kind == "bug" else PRIORITY_ORDER
    result = []
    for g in sorted(groups, key=lambda g: (-flow_scores.get(g, 0), g)):
        result.append({
            "flow": g, "score": flow_scores.get(g, 0),
            "items": sorted(groups[g], key=lambda a: order.get(a[key], 9)),
        })
    return result


def bugs_report(con, cap: int) -> dict:
    bugs = artifacts_list(con, "bug")
    bugs.sort(key=lambda b: SEVERITY_ORDER.get(b["priority"], 9))
    raw = [
        dict(r) for r in con.execute(
            "SELECT c.*, s.name AS service_name FROM claims c "
            "LEFT JOIN services s ON s.id=c.service_id "
            "WHERE c.type='suspicion' AND c.is_canary=0 AND c.status != 'confirmed' "
            "ORDER BY c.id DESC LIMIT 100"
        )
    ]
    return {"bugs": bugs[:cap], "over_cap": max(0, len(bugs) - cap), "raw_suspicions": raw}


def coverage_page(con) -> dict:
    """Heat-map data: per flow, one clickable cell per story, plus a summary
    and explicit lists of what is NOT covered."""
    all_stories = artifacts_list(con, "story")
    all_tests = artifacts_list(con, "test_case")
    tests_by_story: dict[str, list] = {}
    for t in all_tests:
        tests_by_story.setdefault(t["fields_parsed"].get("story"), []).append(t)

    rows = []
    uncovered_stories: list[dict] = []
    uncovered_combos: list[dict] = []
    for flow in con.execute(
        "SELECT * FROM entities WHERE kind='flow' AND status='active' ORDER BY score DESC"
    ).fetchall():
        meta = uj(flow["meta"])
        story_rows = []
        for s in sorted(
            (s for s in all_stories if s["flow_entity_id"] == flow["id"]),
            key=lambda a: PRIORITY_ORDER.get(a["priority"], 9),
        ):
            tcs = tests_by_story.get(s["ref"], [])
            n_auto = sum(1 for t in tcs if t["fields_parsed"].get("automated") not in (None, "no"))
            state = ("green" if tcs and n_auto == len(tcs)
                     else ("yellow" if n_auto else ("red" if tcs else "none")))
            story_rows.append({
                "story": s, "tests": tcs, "n_tests": len(tcs), "n_auto": n_auto,
                "state": state,
            })
            if state in ("none", "red"):
                uncovered_stories.append({"story": s, "flow": flow["name"], "state": state})
        combos = meta.get("combinations", [])
        covered = {t["fields_parsed"].get("combination") for sr in story_rows for t in sr["tests"]}
        for c in combos:
            if c not in covered:
                uncovered_combos.append({"flow": flow["name"], "combination": c})
        rows.append({
            "flow": dict(flow), "meta": meta, "stories": story_rows,
            "branch_total": len(combos),
            "branch_covered": len([c for c in combos if c in covered]),
        })

    n_stories = len(all_stories)
    with_tests = sum(1 for r in rows for sr in r["stories"] if sr["n_tests"])
    fully_auto = sum(1 for r in rows for sr in r["stories"] if sr["state"] == "green")
    branch_total = sum(r["branch_total"] for r in rows)
    branch_covered = sum(r["branch_covered"] for r in rows)
    summary = {
        "stories": n_stories,
        "with_tests": with_tests,
        "fully_auto": fully_auto,
        "pct_with_tests": round(100 * with_tests / n_stories) if n_stories else 0,
        "pct_auto": round(100 * fully_auto / n_stories) if n_stories else 0,
        "tests": len(all_tests),
        "tests_auto": sum(1 for t in all_tests
                          if t["fields_parsed"].get("automated") not in (None, "no")),
        "branch_total": branch_total,
        "branch_covered": branch_covered,
        "pct_branch": round(100 * branch_covered / branch_total) if branch_total else 0,
    }
    return {"matrix": rows, "summary": summary,
            "uncovered_stories": uncovered_stories, "uncovered_combos": uncovered_combos}


def claims_list(con, service_id=None, status=None, search=None, limit=300) -> list[dict]:
    q = ("SELECT c.*, s.name AS service_name FROM claims c "
         "LEFT JOIN services s ON s.id = c.service_id WHERE c.is_canary=0")
    params: list = []
    if service_id is not None:
        q += " AND c.service_id=?"
        params.append(service_id)
    if status:
        q += " AND c.status=?"
        params.append(status)
    if search:
        q += " AND c.text LIKE ?"
        params.append(f"%{search}%")
    q += " ORDER BY c.id DESC LIMIT ?"
    params.append(limit)
    out = []
    for r in con.execute(q, params).fetchall():
        d = dict(r)
        d["citations"] = [
            dict(c) for c in con.execute(
                "SELECT * FROM citations WHERE claim_id=?", (r["id"],)
            )
        ]
        out.append(d)
    return out


def citations_for(con, claim_ids: list[int]) -> list[dict]:
    if not claim_ids:
        return []
    q = ",".join("?" * len(claim_ids))
    return [dict(r) for r in con.execute(
        f"SELECT * FROM citations WHERE claim_id IN ({q})", claim_ids
    )]


def chunk_view(con, chunk_id: str) -> dict | None:
    r = con.execute(
        "SELECT c.*, f.path AS file_path FROM chunks c "
        "LEFT JOIN files f ON f.id=c.file_id WHERE c.id=?", (chunk_id,),
    ).fetchone()
    if r is None:
        return None
    lines = [
        {"no": r["line_start"] + i, "text": l}
        for i, l in enumerate(r["text"].splitlines())
    ]
    return {"chunk": dict(r), "lines": lines}


def referenced_chunk_ids(con) -> list[str]:
    return [
        r["chunk_id"] for r in con.execute(
            "SELECT DISTINCT chunk_id FROM citations WHERE chunk_id IS NOT NULL"
        )
    ]
