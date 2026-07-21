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


def service_slugs(con: sqlite3.Connection) -> dict[str, str]:
    """name -> unique slug for every service.

    Two names can slug identically ("My Service" / "my_service"); collisions
    are disambiguated deterministically by id order: the older service keeps
    the plain slug, later ones get -2, -3, ... Both the live server and the
    static export use this map, so links always agree.
    """
    out: dict[str, str] = {}
    taken: set[str] = set()
    for r in con.execute("SELECT name FROM services ORDER BY id").fetchall():
        base = slug(r["name"])
        cand, n = base, 1
        while cand in taken:
            n += 1
            cand = f"{base}-{n}"
        out[r["name"]] = cand
        taken.add(cand)
    return out


def resolve_slug(con: sqlite3.Connection, s: str) -> sqlite3.Row | None:
    """Service row for a URL slug (inverse of service_slugs), or None."""
    for name, sl in service_slugs(con).items():
        if sl == s:
            return con.execute("SELECT * FROM services WHERE name=?", (name,)).fetchone()
    return None


def topic_slugs(con: sqlite3.Connection) -> dict[str, str]:
    """name -> unique slug for every active Kafka topic (same collision
    disambiguation scheme as service_slugs, so live and static links agree)."""
    out: dict[str, str] = {}
    taken: set[str] = set()
    for r in con.execute(
        "SELECT name FROM entities WHERE kind='topic' AND status='active' ORDER BY id"
    ).fetchall():
        base = slug(r["name"])
        cand, n = base, 1
        while cand in taken:
            n += 1
            cand = f"{base}-{n}"
        out[r["name"]] = cand
        taken.add(cand)
    return out


def resolve_topic_slug(con: sqlite3.Connection, s: str) -> sqlite3.Row | None:
    """Topic entity row for a URL slug, or None."""
    for name, sl in topic_slugs(con).items():
        if sl == s:
            return con.execute(
                "SELECT * FROM entities WHERE kind='topic' AND status='active' AND name=?",
                (name,),
            ).fetchone()
    return None


def services_overview(con: sqlite3.Connection, active: bool = True) -> list[dict]:
    slugs = service_slugs(con)
    cmp = "=" if active else "!="
    out = []
    for s in con.execute(
        f"SELECT * FROM services WHERE kind='internal' AND status {cmp} 'active' "
        "ORDER BY score DESC"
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
        out.append({**dict(s), "slug": slugs.get(s["name"], slug(s["name"])),
                    "counts": counts, "confirmed": confirmed})
    return out


def infra_overview(con: sqlite3.Connection) -> list[dict]:
    """Infra repos (CI / deployment / config) — described, but not services."""
    slugs = service_slugs(con)
    out = []
    for s in con.execute(
        "SELECT * FROM services WHERE kind='infra' ORDER BY name"
    ).fetchall():
        repo = con.execute(
            "SELECT meta FROM entities WHERE service_id=? AND kind='repo'", (s["id"],)
        ).fetchone()
        meta = uj(repo["meta"]) if repo else {}
        has_card = con.execute(
            "SELECT COUNT(*) c FROM artifacts WHERE kind='service_card' AND service_id=?",
            (s["id"],),
        ).fetchone()["c"]
        out.append({**dict(s), "slug": slugs.get(s["name"], slug(s["name"])),
                    "markers": meta.get("markers", []),
                    "manages": [{"name": n, "slug": slugs.get(n, slug(n))}
                                for n in meta.get("manages", [])],
                    "has_card": bool(has_card)})
    return out


def configured_by(con: sqlite3.Connection, service_name: str) -> list[dict]:
    """Infra repos whose scan found this service referenced."""
    slugs = service_slugs(con)
    out = []
    for r in con.execute(
        "SELECT e.name, e.meta, s.name AS repo_service FROM entities e "
        "JOIN services s ON s.id=e.service_id "
        "WHERE e.kind='repo' AND s.kind='infra' AND e.status='active'"
    ).fetchall():
        if service_name in uj(r["meta"]).get("manages", []):
            out.append({"name": r["repo_service"],
                        "slug": slugs.get(r["repo_service"], slug(r["repo_service"]))})
    return out


def feedback_overview(con: sqlite3.Connection, limit: int = 20) -> list[dict]:
    """Recent non-dismissed feedback across the whole KB (dashboard)."""
    return [
        dict(r) for r in con.execute(
            "SELECT f.*, s.name AS service_name FROM feedback f "
            "LEFT JOIN services s ON s.id=f.service_id "
            "WHERE f.status != 'dismissed' ORDER BY f.id DESC LIMIT ?", (limit,),
        )
    ]


def glossary_list(con: sqlite3.Connection) -> list[dict]:
    """Confirmed definition claims, alphabetical, with citations."""
    out = []
    for r in con.execute(
        "SELECT c.*, s.name AS service_name FROM claims c "
        "LEFT JOIN services s ON s.id=c.service_id "
        "WHERE c.type='definition' AND c.status='confirmed' AND c.is_canary=0"
    ).fetchall():
        d = uj(r["data"])
        term = d.get("term") or r["text"][:40]
        out.append({
            "term": term, "slug": slug(term),
            "definition": d.get("definition", r["text"]),
            "aliases": d.get("aliases", []),
            "service_name": r["service_name"],
            "citations": [
                dict(c) for c in con.execute(
                    "SELECT * FROM citations WHERE claim_id=? "
                    "AND valid=1 AND chunk_id IS NOT NULL", (r["id"],)
                )
            ],
        })
    out.sort(key=lambda t: t["term"].lower())
    return out


def card_blocks(text: str) -> list[dict]:
    """Split card prose into renderable blocks: '## ' headings, '- ' bullet
    lists, and plain paragraphs. The writer produces light markdown; anything
    else renders as a paragraph unchanged."""
    blocks: list[dict] = []
    para: list[str] = []
    items: list[str] = []

    def flush():
        if para:
            blocks.append({"kind": "p", "text": " ".join(para)})
            para.clear()
        if items:
            blocks.append({"kind": "ul", "items": items.copy()})
            items.clear()

    for line in (text or "").splitlines():
        s = line.strip()
        if not s:
            flush()
        elif s.startswith("#"):
            flush()
            blocks.append({"kind": "h", "text": s.lstrip("#").strip()})
        elif s.startswith(("- ", "* ")):
            if para:
                flush()
            items.append(s[2:].strip())
        else:
            if items:
                flush()
            para.append(s)
    flush()
    return blocks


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
    t_slugs = topic_slugs(con)
    topics = [
        {**dict(r), "meta_parsed": uj(r["meta"]),
         "slug": t_slugs.get(r["name"], slug(r["name"]))}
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
    card_fields = uj(card["fields"]) if card else {}
    blocks = card_blocks(card_fields.get("text") or "")
    repo = con.execute(
        "SELECT meta FROM entities WHERE service_id=? AND kind='repo'", (sid,)
    ).fetchone()
    repo_meta = uj(repo["meta"]) if repo else {}
    slugs = service_slugs(con)

    # sequence diagrams for the flows this service takes part in (one diagram
    # per flow entity; a flow counts if its meta names the service or one of
    # this service's artifacts belongs to it)
    art_flow_ids = {a["flow_entity_id"] for k in arts for a in arts[k]
                    if a.get("flow_entity_id")}
    flow_diagrams = []
    for f in con.execute(
        "SELECT * FROM entities WHERE kind='flow' AND status='active' "
        "ORDER BY score DESC"
    ).fetchall():
        fmeta = uj(f["meta"])
        involved = (f["id"] in art_flow_ids or name in (fmeta.get("services") or [])
                    or any(isinstance(h, dict) and h.get("name") == name
                           for h in fmeta.get("chain") or []))
        if not involved:
            continue
        diag = flow_diagram(con, fmeta)
        if diag:
            flow_diagrams.append({"name": f["name"], "diagram": diag})
    dedupe_diagrams(flow_diagrams)

    return {
        "service": dict(s), "slug": slugs.get(name, slug(name)),
        "card_blocks": blocks, "tier": card_fields.get("tier"),
        "entities": entities, "topics": topics, "externals": externals,
        "artifacts": arts, "claims": claims, "flow_diagrams": flow_diagrams,
        "graph": service_graph(con, name),
        "configured_by": configured_by(con, name) if s["kind"] == "internal" else [],
        "manages": [{"name": n, "slug": slugs.get(n, slug(n))}
                    for n in repo_meta.get("manages", [])],
        "markers": repo_meta.get("markers", []),
        "feedback": [
            dict(r) for r in con.execute(
                "SELECT * FROM feedback WHERE service_id=? AND status != 'dismissed' "
                "ORDER BY id DESC", (sid,),
            )
        ],
    }


def artifacts_list(con, kind: str, service_id: int | None = None,
                   status: str = "verified") -> list[dict]:
    q = "SELECT a.*, e.name AS flow_name, e.score AS flow_score, s.name AS service_name " \
        "FROM artifacts a " \
        "LEFT JOIN entities e ON e.id = a.flow_entity_id " \
        "LEFT JOIN services s ON s.id = a.service_id WHERE a.kind=? AND a.status=?"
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
        # every service this artifact belongs to (stories can span several)
        svc = d["fields_parsed"].get("service_s") or d["service_name"] or ""
        d["service_list"] = sorted({s.strip() for s in str(svc).split(",") if s.strip()})
        rows.append(d)
    return rows


def service_names_of(groups: list[dict]) -> list[str]:
    """Distinct service names across grouped artifacts — filter options."""
    return sorted({
        s for g in groups for a in g["items"] for s in a.get("service_list", [])
    })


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
                uncovered_combos.append({"flow": flow["name"], "combination": c,
                                         "services": meta.get("services", [])})
        rows.append({
            "flow": dict(flow), "meta": meta, "stories": story_rows,
            "services": meta.get("services", []),
            "branch_total": len(combos),
            "branch_covered": len([c for c in combos if c in covered]),
        })

    # per-service breakdown: a story/test counts for every service it spans,
    # flow branch combinations for every service in the flow
    def _auto_level(t) -> str:
        return t["fields_parsed"].get("automated") or "no"

    def _n_unit(tests) -> int:
        return sum(1 for t in tests if _auto_level(t) == "unit")

    def _n_int(tests) -> int:
        return sum(1 for t in tests if _auto_level(t) in ("integration", "e2e"))

    slugs = service_slugs(con)
    by_service = []
    for s in con.execute(
        "SELECT name FROM services WHERE kind='internal' AND status='active' ORDER BY name"
    ).fetchall():
        name = s["name"]
        s_rows = [sr for r in rows for sr in r["stories"]
                  if name in sr["story"]["service_list"]]
        s_tests = [t for t in all_tests if name in t["service_list"]]
        b_total = sum(r["branch_total"] for r in rows if name in r["services"])
        b_cov = sum(r["branch_covered"] for r in rows if name in r["services"])
        n = len(s_rows)
        by_service.append({
            "name": name, "slug": slugs.get(name, slug(name)),
            "stories": n,
            "with_tests": sum(1 for sr in s_rows if sr["n_tests"]),
            "fully_auto": sum(1 for sr in s_rows if sr["state"] == "green"),
            "pct_with_tests": round(100 * sum(1 for sr in s_rows if sr["n_tests"]) / n) if n else 0,
            "pct_auto": round(100 * sum(1 for sr in s_rows if sr["state"] == "green") / n) if n else 0,
            "tests": len(s_tests),
            "tests_auto": sum(1 for t in s_tests
                              if t["fields_parsed"].get("automated") not in (None, "no")),
            "tests_unit": _n_unit(s_tests),
            "tests_int": _n_int(s_tests),
            "branch_total": b_total, "branch_covered": b_cov,
            "pct_branch": round(100 * b_cov / b_total) if b_total else 0,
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
        "tests_unit": _n_unit(all_tests),
        "tests_int": _n_int(all_tests),
        "branch_total": branch_total,
        "branch_covered": branch_covered,
        "pct_branch": round(100 * branch_covered / branch_total) if branch_total else 0,
    }
    return {"matrix": rows, "summary": summary, "by_service": by_service,
            "service_names": [s["name"] for s in by_service],
            "uncovered_stories": uncovered_stories, "uncovered_combos": uncovered_combos}


def _claims_where(service_id=None, status=None, search=None) -> tuple[str, list]:
    q = " WHERE c.is_canary=0"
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
    return q, params


def claims_count(con, service_id=None, status=None, search=None) -> int:
    where, params = _claims_where(service_id, status, search)
    return con.execute(
        f"SELECT COUNT(*) n FROM claims c{where}", params
    ).fetchone()["n"]


def claims_list(con, service_id=None, status=None, search=None, limit=300) -> list[dict]:
    where, params = _claims_where(service_id, status, search)
    q = ("SELECT c.*, s.name AS service_name FROM claims c "
         "LEFT JOIN services s ON s.id = c.service_id" + where
         + " ORDER BY c.id DESC LIMIT ?")
    params.append(limit)
    out = []
    for r in con.execute(q, params).fetchall():
        d = dict(r)
        d["citations"] = [
            dict(c) for c in con.execute(
                "SELECT * FROM citations WHERE claim_id=? "
                "AND valid=1 AND chunk_id IS NOT NULL", (r["id"],)
            )
        ]
        prov = uj(r["provenance"])
        d["prov"] = {"model": prov.get("model"),
                     "task": prov.get("task_type") or prov.get("task")
                     or prov.get("source"),
                     "round": prov.get("round", r["round"])}
        votes = con.execute(
            "SELECT verdict, COUNT(*) n FROM votes WHERE claim_id=? GROUP BY verdict",
            (r["id"],),
        ).fetchall()
        d["votes"] = {v["verdict"]: v["n"] for v in votes}
        out.append(d)
    return out


def citations_for(con, claim_ids: list[int]) -> list[dict]:
    if not claim_ids:
        return []
    q = ",".join("?" * len(claim_ids))
    return [dict(r) for r in con.execute(
        f"SELECT * FROM citations WHERE claim_id IN ({q}) "
        "AND valid=1 AND chunk_id IS NOT NULL", claim_ids
    )]


def chunk_view(con, chunk_id: str) -> dict | None:
    r = con.execute(
        "SELECT c.*, f.path AS file_path, s.name AS service_name FROM chunks c "
        "LEFT JOIN files f ON f.id=c.file_id "
        "LEFT JOIN services s ON s.id=f.service_id WHERE c.id=?", (chunk_id,),
    ).fetchone()
    if r is None:
        return None
    lines = [
        {"no": r["line_start"] + i, "text": l}
        for i, l in enumerate(r["text"].splitlines())
    ]
    service = None
    if r["service_name"]:
        slugs = service_slugs(con)
        service = {"name": r["service_name"],
                   "slug": slugs.get(r["service_name"], slug(r["service_name"]))}
    return {"chunk": dict(r), "lines": lines, "service": service}


def referenced_chunk_ids(con) -> list[str]:
    """Chunks the static export must ship: exactly the set valid citations
    link to (same valid=1 filter the citation queries use)."""
    return [
        r["chunk_id"] for r in con.execute(
            "SELECT DISTINCT chunk_id FROM citations "
            "WHERE chunk_id IS NOT NULL AND valid=1"
        )
    ]


def conflicts_list(con) -> list[dict]:
    """Rows of the conflicts table with both claims' text, newest first.

    Degrades to [] when the table is empty or absent."""
    try:
        rows = con.execute(
            "SELECT k.*, ca.text AS text_a, cb.text AS text_b, "
            "sa.name AS service_a, sb.name AS service_b "
            "FROM conflicts k "
            "LEFT JOIN claims ca ON ca.id=k.claim_a "
            "LEFT JOIN claims cb ON cb.id=k.claim_b "
            "LEFT JOIN services sa ON sa.id=ca.service_id "
            "LEFT JOIN services sb ON sb.id=cb.service_id "
            "ORDER BY k.id DESC LIMIT 100"
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    return [dict(r) for r in rows]


# -- inline SVG dependency graph ---------------------------------------------

_GRAPH_MAX_SIDE = 10


def service_graph(con, name: str) -> dict | None:
    """Neighbor model for the service page's inline SVG: upstream boxes on
    the left (things that feed or configure this service), downstream on the
    right (things it feeds or calls), each with an edge label.

    Deterministic: neighbors sorted by name, truncated at 10 per side."""
    s = con.execute("SELECT * FROM services WHERE name=?", (name,)).fetchone()
    if s is None:
        return None
    sid = s["id"]
    slugs = service_slugs(con)
    up: dict[tuple, dict] = {}
    down: dict[tuple, dict] = {}

    def add(side: dict, nm: str, kind: str, label: str):
        key = (nm, kind)
        node = side.setdefault(key, {
            "name": nm, "kind": kind,
            "slug": slugs.get(nm) if kind in ("service", "infra") else None,
            "labels": [],
        })
        if label not in node["labels"] and len(node["labels"]) < 3:
            node["labels"].append(label)

    # Kafka topics: producer -> topic -> consumer
    for t in con.execute(
        "SELECT * FROM entities WHERE kind='topic' AND status='active'"
    ).fetchall():
        meta = uj(t["meta"])
        producers = meta.get("producers", [])
        consumers = meta.get("consumers", [])
        if name in producers:
            for c in consumers:
                if c != name:
                    add(down, c, "service", t["name"])
            if meta.get("external_side") and not consumers:
                add(down, t["name"], "external", "topic")
        if name in consumers:
            for p in producers:
                if p != name:
                    add(up, p, "service", t["name"])

    # HTTP calls out of this service
    for r in con.execute(
        "SELECT e.name AS dst_name, e.kind AS dst_kind, e.qualname AS dst_qual, "
        "e.service_id AS dst_sid, ed.meta AS edge_meta "
        "FROM edges ed JOIN entities src ON src.id=ed.src "
        "JOIN entities e ON e.id=ed.dst "
        "WHERE ed.kind='http_call' AND src.service_id=?", (sid,),
    ).fetchall():
        m = uj(r["edge_meta"])
        label = f"HTTP {m.get('method', '')}".strip()
        if r["dst_kind"] == "external_service":
            add(down, r["dst_name"], "external", label)
        elif r["dst_sid"] is not None and r["dst_sid"] != sid:
            other = con.execute(
                "SELECT name FROM services WHERE id=?", (r["dst_sid"],)
            ).fetchone()
            if other:
                add(down, other["name"], "service", label)

    # HTTP calls into this service
    for r in con.execute(
        "SELECT ss.name AS src_service, ed.meta AS edge_meta "
        "FROM edges ed JOIN entities dst ON dst.id=ed.dst "
        "JOIN entities src ON src.id=ed.src "
        "JOIN services ss ON ss.id=src.service_id "
        "WHERE ed.kind='http_call' AND dst.service_id=? AND src.service_id != ?",
        (sid, sid),
    ).fetchall():
        m = uj(r["edge_meta"])
        add(up, r["src_service"], "service", f"HTTP {m.get('method', '')}".strip())

    # infra repos configuring this service / services this infra repo configures
    for r in con.execute(
        "SELECT ss.name AS src_service FROM edges ed "
        "JOIN entities src ON src.id=ed.src "
        "JOIN entities dst ON dst.id=ed.dst "
        "JOIN services ss ON ss.id=src.service_id "
        "WHERE ed.kind='configures' AND dst.service_id=?", (sid,),
    ).fetchall():
        add(up, r["src_service"], "infra", "configures")
    for r in con.execute(
        "SELECT ds.name AS dst_service FROM edges ed "
        "JOIN entities src ON src.id=ed.src "
        "JOIN entities dst ON dst.id=ed.dst "
        "JOIN services ds ON ds.id=dst.service_id "
        "WHERE ed.kind='configures' AND src.service_id=?", (sid,),
    ).fetchall():
        add(down, r["dst_service"], "service", "configures")

    def finish(side: dict) -> tuple[list[dict], int]:
        nodes = sorted(side.values(), key=lambda n: (n["kind"], n["name"]))
        return nodes[:_GRAPH_MAX_SIDE], max(0, len(nodes) - _GRAPH_MAX_SIDE)

    upstream, up_more = finish(up)
    downstream, down_more = finish(down)
    if not upstream and not downstream:
        return None
    n_rows = max(len(upstream) + (1 if up_more else 0),
                 len(downstream) + (1 if down_more else 0), 1)
    return {
        "center": name, "upstream": upstream, "downstream": downstream,
        "up_more": up_more, "down_more": down_more,
        "height": max(120, 16 + n_rows * 46),
    }


# -- flow sequence diagrams ---------------------------------------------------

_DIAG_MAX_LANES = 8
_DIAG_MAX_STEPS = 12
_DIAG_LANE_W = 150
_DIAG_STEP_H = 40
_DIAG_TOP = 64


def _flow_steps(meta: dict) -> list[dict]:
    """Normalised (from, to, label) steps from flow meta.

    Prefers `steps_structured` ([{actor, action, target}]); falls back to the
    ordered `chain` hops; [] when neither is usable — the diagram then renders
    nothing rather than guessing."""
    steps: list[dict] = []
    for st in meta.get("steps_structured") or []:
        if not isinstance(st, dict):
            continue
        a = str(st.get("actor") or "").strip()
        t = str(st.get("target") or "").strip()
        if a and t:
            steps.append({"from": a, "to": t,
                          "label": str(st.get("action") or "").strip()})
    if steps:
        return steps
    hops = [h for h in (meta.get("chain") or [])
            if isinstance(h, dict) and str(h.get("name") or "").strip()]
    for prev, nxt in zip(hops, hops[1:]):
        steps.append({"from": str(prev["name"]).strip(), "to": str(nxt["name"]).strip(),
                      "label": str(nxt.get("via_edge") or "").strip()})
    return steps


def _diagram_kind_maps(con) -> tuple[set, dict]:
    """(service names, entity name -> kind) for lane classification."""
    svc = {r["name"] for r in con.execute(
        "SELECT name FROM services WHERE kind IN ('internal', 'infra')")}
    kinds: dict[str, str] = {}
    for r in con.execute(
        "SELECT name, kind FROM entities WHERE kind IN ('topic','table','job') "
        "AND status='active'"
    ).fetchall():
        kinds.setdefault(r["name"], r["kind"])
    return svc, kinds


def flow_diagram(con, meta: dict) -> dict | None:
    """Deterministic sequence-diagram model for a flow entity.

    Lanes are the distinct actors/targets in order of first appearance, each
    classified (service/topic/table/job/external) and linked when a page
    exists. Arrows run top-to-bottom, one per step, with the action text and
    a frequency annotation when the chain provides one. Capped at 8 lanes /
    12 steps with an explicit truncation note. Returns None when the flow has
    neither steps_structured nor a chain — no guessing."""
    if not isinstance(meta, dict):
        return None
    steps = _flow_steps(meta)
    if not steps:
        return None
    chain = [h for h in (meta.get("chain") or []) if isinstance(h, dict)]
    freq_by_name = {str(h.get("name")): str(h["frequency"])
                    for h in chain if h.get("frequency") and h.get("name")}
    kind_by_name = {str(h.get("name")): str(h["kind"])
                    for h in chain if h.get("kind") and h.get("name")}
    svc_names, entity_kinds = _diagram_kind_maps(con)
    s_slugs = service_slugs(con)
    t_slugs = topic_slugs(con)

    def classify(name: str) -> str:
        k = kind_by_name.get(name)
        if k in ("service", "topic", "table", "job", "external"):
            return k
        if name in svc_names:
            return "service"
        return entity_kinds.get(name, "external")

    lanes: list[dict] = []
    index: dict[str, int] = {}
    for st in steps:
        for name in (st["from"], st["to"]):
            if name not in index and len(lanes) < _DIAG_MAX_LANES:
                kind = classify(name)
                link_kind = link_arg = None
                if kind == "service" and name in s_slugs:
                    link_kind, link_arg = "service", s_slugs[name]
                elif kind == "topic" and name in t_slugs:
                    link_kind, link_arg = "topic", t_slugs[name]
                index[name] = len(lanes)
                lanes.append({"name": name, "kind": kind,
                              "x": 20 + _DIAG_LANE_W // 2 + len(lanes) * _DIAG_LANE_W,
                              "link_kind": link_kind, "link_arg": link_arg})
    dropped_lanes = {n for st in steps for n in (st["from"], st["to"])} - set(index)

    drawn: list[dict] = []
    dropped_steps = 0
    for st in steps:
        if st["from"] in dropped_lanes or st["to"] in dropped_lanes:
            dropped_steps += 1
            continue
        if len(drawn) >= _DIAG_MAX_STEPS:
            dropped_steps += 1
            continue
        y = _DIAG_TOP + 28 + len(drawn) * _DIAG_STEP_H
        x1 = lanes[index[st["from"]]]["x"]
        x2 = lanes[index[st["to"]]]["x"]
        drawn.append({
            "x1": x1, "x2": x2, "y": y,
            "self": st["from"] == st["to"],
            "label": st["label"][:44],
            "freq": (freq_by_name.get(st["to"]) or freq_by_name.get(st["from"]) or "")[:28],
        })
    if not drawn:
        return None
    note = ""
    if dropped_lanes or dropped_steps:
        parts = []
        if dropped_lanes:
            parts.append(f"{len(dropped_lanes)} more participants")
        if dropped_steps:
            parts.append(f"{dropped_steps} more steps")
        note = "Truncated: " + " and ".join(parts) + " not shown."
    fp = json.dumps([[l["name"] for l in lanes],
                     [[s["x1"], s["x2"], s["label"], s["freq"]] for s in drawn]])
    return {
        "lanes": lanes, "steps": drawn, "fp": fp,
        "width": 40 + len(lanes) * _DIAG_LANE_W,
        "height": _DIAG_TOP + 28 + len(drawn) * _DIAG_STEP_H + 18,
        "note": note,
    }


def dedupe_diagrams(rows: list[dict]) -> None:
    """Same diagram shape twice on one page reads as a rendering bug — keep
    the first, replace later ones with a 'same as' pointer (in place)."""
    seen: dict[str, str] = {}
    for r in rows:
        d = r.get("diagram")
        if not d:
            continue
        first = seen.get(d["fp"])
        if first:
            r["diagram"] = None
            r["diagram_same_as"] = first
        else:
            seen[d["fp"]] = r["name"]


def flow_diagrams_by_name(con) -> dict[str, dict]:
    """flow entity name -> diagram model, for every active flow that has one.

    One diagram per flow entity — that is the dedup: pages key into this map
    instead of rebuilding per artifact."""
    out: dict[str, dict] = {}
    fps: set[str] = set()
    for r in con.execute(
        "SELECT name, meta FROM entities WHERE kind='flow' AND status='active' "
        "ORDER BY id"
    ).fetchall():
        d = flow_diagram(con, uj(r["meta"]))
        if d and r["name"] not in out and d["fp"] not in fps:
            out[r["name"]] = d
            fps.add(d["fp"])
    return out


def _flow_mentions_topic(meta: dict, topic: str) -> bool:
    for h in meta.get("chain") or []:
        if isinstance(h, dict) and str(h.get("name") or "").strip() == topic:
            return True
    for st in meta.get("steps_structured") or []:
        if isinstance(st, dict) and topic in (
            str(st.get("actor") or "").strip(), str(st.get("target") or "").strip()
        ):
            return True
    return False


# -- Kafka topic pages --------------------------------------------------------

def topics_overview(con) -> list[dict]:
    """All active topics with slugs — for linking topic names anywhere."""
    slugs = topic_slugs(con)
    return [
        {**dict(r), "meta_parsed": uj(r["meta"]), "slug": slugs.get(r["name"], slug(r["name"]))}
        for r in con.execute(
            "SELECT * FROM entities WHERE kind='topic' AND status='active' ORDER BY name"
        )
    ]


def topic_detail(con, name: str) -> dict | None:
    """Everything the KB knows about one Kafka topic: who produces and
    consumes it (services and jobs, via edges + mapper meta), what publishes
    to it, sample messages, and the scenarios (flows, stories, claims) it is
    part of. Every meta key degrades gracefully to absent."""
    t = con.execute(
        "SELECT * FROM entities WHERE kind='topic' AND status='active' AND name=?",
        (name,),
    ).fetchone()
    if t is None:
        return None
    meta = uj(t["meta"])
    s_slugs = service_slugs(con)
    t_slugs = topic_slugs(con)

    def party(nm: str, kind: str = "service", service: str | None = None) -> dict:
        return {"name": nm, "kind": kind,
                "slug": s_slugs.get(service or nm),
                "service": service}

    producers: dict[tuple, dict] = {}
    consumers: dict[tuple, dict] = {}
    for nm in meta.get("producers", []) or []:
        producers[(nm, "service")] = party(nm)
    for nm in meta.get("consumers", []) or []:
        consumers[(nm, "service")] = party(nm)
    # edges catch what meta may not: jobs producing into / consuming from the
    # topic (produces: src -> topic; consumes: topic -> dst)
    for r in con.execute(
        "SELECT src.name AS nm, src.kind AS kind, s.name AS service_name "
        "FROM edges ed JOIN entities src ON src.id=ed.src "
        "LEFT JOIN services s ON s.id=src.service_id "
        "WHERE ed.kind='produces' AND ed.dst=?", (t["id"],),
    ).fetchall():
        if r["kind"] == "job":
            producers.setdefault((r["nm"], "job"),
                                 party(r["nm"], "job", r["service_name"]))
        elif r["service_name"]:
            producers.setdefault((r["service_name"], "service"), party(r["service_name"]))
    for r in con.execute(
        "SELECT dst.name AS nm, dst.kind AS kind, s.name AS service_name "
        "FROM edges ed JOIN entities dst ON dst.id=ed.dst "
        "LEFT JOIN services s ON s.id=dst.service_id "
        "WHERE ed.kind='consumes' AND ed.src=?", (t["id"],),
    ).fetchall():
        if r["kind"] == "job":
            consumers.setdefault((r["nm"], "job"),
                                 party(r["nm"], "job", r["service_name"]))
        elif r["service_name"]:
            consumers.setdefault((r["service_name"], "service"), party(r["service_name"]))

    samples = []
    for s in meta.get("samples", []) or []:
        if not isinstance(s, dict):
            continue
        samples.append({
            "json": json.dumps(s.get("fields", {}), indent=2, ensure_ascii=False,
                               sort_keys=True),
            "producer": s.get("producer"), "file": s.get("file"), "line": s.get("line"),
        })

    # scenarios: flows whose chain / structured steps mention this topic,
    # with their verified stories and the flow's (deduped) diagram
    flows = []
    all_stories = artifacts_list(con, "story")
    for f in con.execute(
        "SELECT * FROM entities WHERE kind='flow' AND status='active' ORDER BY score DESC"
    ).fetchall():
        fmeta = uj(f["meta"])
        if not _flow_mentions_topic(fmeta, name):
            continue
        stories = [a for a in all_stories if a["flow_entity_id"] == f["id"]]
        flows.append({"name": f["name"], "summary": fmeta.get("summary"),
                      "stories": stories, "diagram": flow_diagram(con, fmeta)})
    dedupe_diagrams(flows)

    # confirmed claims about the topic: exact entity match or the topic name
    # appearing in the claim text
    claims = []
    for r in con.execute(
        "SELECT c.*, s.name AS service_name FROM claims c "
        "LEFT JOIN services s ON s.id=c.service_id "
        "WHERE c.status='confirmed' AND c.is_canary=0 "
        "AND (c.text LIKE ? OR c.entity_ids LIKE ?) "
        "ORDER BY c.id DESC LIMIT 50",
        (f"%{name}%", f"%{t['id']}%"),
    ).fetchall():
        ok = name in r["text"]
        if not ok:
            try:
                ok = t["id"] in json.loads(r["entity_ids"] or "[]")
            except (ValueError, TypeError):
                ok = False
        if not ok:
            continue
        d = dict(r)
        d["citations"] = [
            dict(c) for c in con.execute(
                "SELECT * FROM citations WHERE claim_id=? "
                "AND valid=1 AND chunk_id IS NOT NULL", (r["id"],)
            )
        ]
        claims.append(d)

    def finish(side: dict) -> list[dict]:
        return sorted(side.values(), key=lambda p: (p["kind"], p["name"]))

    return {
        "topic": dict(t), "meta": meta,
        "slug": t_slugs.get(name, slug(name)),
        "interpretation": meta.get("interpretation"),
        "interpretation_source": meta.get("interpretation_source"),
        "external_side": bool(meta.get("external_side")),
        "producers": finish(producers), "consumers": finish(consumers),
        "publish_triggers": [str(x) for x in meta.get("publish_triggers", []) or []],
        "samples": samples, "flows": flows, "claims": claims,
    }


# -- operator questions -------------------------------------------------------

_QUESTION_STATUS_ORDER = {"open": 0, "partial": 1, "answered": 2, "dismissed": 3}


def questions_list(con) -> list[dict]:
    """All seeded questions, open first, with parsed answers and citations.

    Degrades to [] when the table does not exist yet (older DBs)."""
    try:
        rows = con.execute("SELECT * FROM questions ORDER BY id DESC").fetchall()
    except sqlite3.OperationalError:
        return []
    out = []
    for r in rows:
        d = dict(r)
        try:
            ids = [int(x) for x in json.loads(r["claim_ids"] or "[]")]
        except (ValueError, TypeError):
            ids = []
        d["claim_id_list"] = ids
        d["answer_blocks"] = card_blocks(r["answer"]) if r["answer"] else []
        d["citations"] = citations_for(con, ids)
        out.append(d)
    out.sort(key=lambda q: (_QUESTION_STATUS_ORDER.get(q["status"], 9), -q["id"]))
    return out
