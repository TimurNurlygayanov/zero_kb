"""Task handlers: each takes (ctx, task_row) and returns a result dict.

Handlers create claims (validated citations, unverified) and artifacts (drafts
until their backing claims confirm). They never write files — DB only.
"""

from __future__ import annotations

import json
import re

from .. import artifacts as art
from .. import claims as claims_mod
from .. import feedback as fb
from ..db import j, log_event, now, uj
from ..dedup import is_duplicate
from ..index.search import get_chunks
from ..llm.schemas import (
    BoundaryOut, BranchModelOut, BugConfirmOut, CategoryOut, ConflictReviewOut,
    ContractOut, CoverageOut, FlowOut, GlossaryOut, ModuleSummaryOut,
    QuestionAnswerOut, StoryOut, SuspicionsOut, TestCaseOut, TopicResolutionOut,
    VerdictOut,
)
from ..style import check_text, find_vague
from ..testdesign import combination_label, pairwise
from ..verify.citations import ResolvedCitation, validate_citations
from ..verify.verifier import handle_verify_claim
from .chains import chain_key


def _prov(ctx, task, extra=None) -> dict:
    p = {"task_id": task["id"], "task_type": task["type"], "round": task["round"],
         "prompts": dict(ctx.used_prompts)}  # name -> sha1[:8] of each prompt used
    p.update(extra or {})
    return p


def _store_claims(ctx, task, service_id, entity_ids, claim_outs, *, type, stakes) -> list[int]:
    ids = []
    for c in claim_outs:
        resolved, ok = validate_citations(ctx.con, c.citations)
        cid = claims_mod.create_claim(
            ctx.con, type=type, stakes=stakes, text=c.text, service_id=service_id,
            entity_ids=entity_ids, resolved_citations=resolved, provenance=_prov(ctx, task),
        )
        if cid:
            ids.append(cid)
    return ids


def _embed_or_none(ctx, text: str):
    try:
        return ctx.client.embed([text])[0]
    except Exception:
        return None


# -- phase: semantics ----------------------------------------------------------

def handle_module_summary(ctx, task) -> dict:
    payload = uj(task["payload"])
    ent = ctx.entity(payload["entity_id"])
    if ent is None or ent["status"] != "active":
        return {"skipped": True}
    rows = ctx.entity_chunks(ent, limit=8)
    _, out = ctx.client.two_step(
        "extractor", "extractor", ctx.system(),
        ctx.prompt("module_summary", service=ctx.service_name(ent["service_id"]),
                   module=ent["qualname"], context=ctx.context_block(rows)),
        ctx.prompt("extract_claims"),
        ModuleSummaryOut,
    )
    ids = _store_claims(ctx, task, ent["service_id"], [ent["id"]], out.claims,
                        type="behavior", stakes="low")
    return {"claims": len(ids), "purpose": out.purpose[:200]}


def handle_entity_semantics(ctx, task) -> dict:
    payload = uj(task["payload"])
    ent = ctx.entity(payload["entity_id"])
    if ent is None or ent["status"] != "active":
        return {"skipped": True}
    rows = ctx.entity_chunks(ent, limit=8)
    _, out = ctx.client.two_step(
        "extractor", "extractor", ctx.system(),
        ctx.prompt("entity_semantics", service=ctx.service_name(ent["service_id"]),
                   kind=ent["kind"], name=ent["name"], context=ctx.context_block(rows)),
        ctx.prompt("extract_claims"),
        ModuleSummaryOut,
    )
    ids = _store_claims(ctx, task, ent["service_id"], [ent["id"]], out.claims,
                        type="semantics", stakes="high")
    return {"claims": len(ids)}


def handle_tests_as_source(ctx, task) -> dict:
    payload = uj(task["payload"])
    ent = ctx.entity(payload["entity_id"])
    if ent is None:
        return {"skipped": True}
    meta = uj(ent["meta"])
    rows = ctx.entity_chunks(ent, limit=8)
    _, out = ctx.client.two_step(
        "extractor", "extractor", ctx.system(),
        ctx.prompt("tests_as_source", service=ctx.service_name(ent["service_id"]),
                   path=ent["qualname"], level=meta.get("level", "unit"),
                   context=ctx.context_block(rows)),
        ctx.prompt("extract_claims"),
        ModuleSummaryOut,
    )
    # test-repo claims describe the SYSTEM, not the test repo — keep them global
    svc = ctx.con.execute(
        "SELECT kind FROM services WHERE id=?", (ent["service_id"],)
    ).fetchone()
    claim_service = None if (svc and svc["kind"] == "testrepo") else ent["service_id"]
    ids = _store_claims(ctx, task, claim_service, [ent["id"]], out.claims,
                        type="behavior", stakes="low")
    return {"claims": len(ids)}


# -- phase: card ---------------------------------------------------------------

def _structure_text(ctx, service_id: int) -> str:
    parts = []
    for kind, label in (("route", "Routes"), ("topic", "Topics"), ("table", "Tables"),
                        ("job", "Jobs"), ("external_service", "External deps")):
        if kind == "topic":
            rows = ctx.con.execute(
                "SELECT e.name FROM entities e JOIN edges ed ON ed.src=e.id OR ed.dst=e.id "
                "JOIN entities m ON (m.id=ed.src OR m.id=ed.dst) AND m.id != e.id "
                "WHERE e.kind='topic' AND m.service_id=? GROUP BY e.name", (service_id,),
            ).fetchall()
        elif kind == "external_service":
            rows = ctx.con.execute(
                "SELECT DISTINCT e.name FROM entities e JOIN edges ed ON ed.dst=e.id "
                "JOIN entities src ON src.id=ed.src "
                "WHERE e.kind='external_service' AND src.service_id=?", (service_id,),
            ).fetchall()
        else:
            rows = ctx.con.execute(
                "SELECT name FROM entities WHERE service_id=? AND kind=? AND status='active'",
                (service_id, kind),
            ).fetchall()
        if rows:
            parts.append(f"{label}: " + ", ".join(r["name"] for r in rows[:20]))
    return "\n".join(parts) or "(nothing found)"


def _style_gated_text(ctx, text: str, cap: int) -> tuple[str, bool]:
    """Returns (text, overflow). After 2 shorten attempts the text still ships
    (availability over polish) but the overflow is recorded, never silent."""
    for _ in range(2):
        report = check_text(text, cap, ctx.cfg.style, ctx.banned)
        if report.ok:
            return text, False
        text = ctx.client.chat(
            "writer", ctx.system(),
            ctx.prompt("shorten", problems="; ".join(report.problems[:5]),
                       text=text, max_words=cap, language=ctx.cfg.style.language),
        )
    report = check_text(text, cap, ctx.cfg.style, ctx.banned)
    if not report.ok:
        log_event(ctx.con, "style_overflow", words=len(text.split()), cap=cap,
                  problems="; ".join(report.problems[:3]))
    return text, not report.ok


def _service_tier(ctx, service_id: int) -> tuple[str, int]:
    """Deterministic complexity tier -> (tier, word cap). Small services get a
    short summary; complex ones get room to walk through their workflows."""
    name = ctx.service_name(service_id)
    entry = ctx.con.execute(
        "SELECT COUNT(*) c FROM entities WHERE service_id=? AND status='active' "
        "AND kind IN ('route','job')", (service_id,),
    ).fetchone()["c"]
    entry += sum(
        1 for t in ctx.con.execute(
            "SELECT meta FROM entities WHERE kind='topic' AND status='active'"
        ).fetchall()
        if name in (uj(t["meta"]).get("producers", []) + uj(t["meta"]).get("consumers", []))
    )
    total = ctx.con.execute(
        "SELECT COUNT(*) c FROM entities WHERE service_id=? AND status='active'",
        (service_id,),
    ).fetchone()["c"]
    st = ctx.cfg.style
    if total >= 60 or entry >= 15:
        return "large", st.max_words_service_large
    if total < 15 and entry < 5:
        return "small", st.max_words_service_small
    return "medium", st.max_words_service_page


DEPTH_GUIDANCE = {
    "small": (
        "This is a SMALL service. One engaging paragraph: the problem it solves and "
        "how, in plain words, facts woven in. Then one concrete example of it doing "
        "its job. No section headings. Stop there."
    ),
    "medium": (
        "This is a MEDIUM service. Open with the problem it solves and its role among "
        "the other services. Then 2-4 '## ' sections for its main workflows, each "
        "walking one request or event end to end with real route/topic names and the "
        "user stories it enables. Close with what data it owns and who it talks to."
    ),
    "large": (
        "This is a LARGE, central service. Open with the problem it solves and why it "
        "matters. Then one '## ' section per main workflow below: what triggers it "
        "(business action first), what happens step by step, what can branch or fail, "
        "which user stories it enables, and a concrete example with real names. "
        "Mention the services it works with by name."
    ),
}


def _service_stories_text(ctx, service_id: int) -> str:
    """Verified user stories, grouped by flow — the writer weaves them into the
    workflow sections instead of the reader finding them only in a table."""
    lines = []
    for r in ctx.con.execute(
        "SELECT a.title, a.fields, a.priority, e.name AS flow_name FROM artifacts a "
        "LEFT JOIN entities e ON e.id=a.flow_entity_id "
        "WHERE a.kind='story' AND a.service_id=? AND a.status='verified' "
        "ORDER BY a.priority, a.id LIMIT 20", (service_id,),
    ).fetchall():
        f = uj(r["fields"])
        flow = f.get("flow") or r["flow_name"] or "ungrouped"
        lines.append(f"- [{flow}] {r['title']}: {f.get('story', '')}")
    return "\n".join(lines) or "(no stories yet)"


def _service_flows_text(ctx, service_name: str) -> str:
    """Confirmed flows this service takes part in, with steps — workflow raw
    material for medium/large cards. Empty at the first (early) card pass."""
    lines = []
    for f in ctx.con.execute(
        "SELECT * FROM entities WHERE kind='flow' AND status='active' ORDER BY score DESC"
    ).fetchall():
        meta = uj(f["meta"])
        if service_name not in meta.get("services", []):
            continue
        confirmed = ctx.con.execute(
            "SELECT COUNT(*) c FROM claims WHERE type='flow' AND status='confirmed' "
            "AND entity_ids LIKE ?", (f"%{f['id']}%",),
        ).fetchone()["c"]
        if not confirmed:
            continue
        lines.append(f"- {f['name']}: {meta.get('summary', '')}")
        for i, s in enumerate(meta.get("steps", [])[:10]):
            lines.append(f"    {i + 1}. {s}")
    return "\n".join(lines) or "(no flows mapped yet)"


def _neighbors_text(ctx, service_id: int, service_name: str) -> str:
    """Services on the other side of shared topics, plus infra repos that
    deploy/configure this one."""
    neighbors: set[str] = set()
    for t in ctx.con.execute(
        "SELECT meta FROM entities WHERE kind='topic' AND status='active'"
    ).fetchall():
        meta = uj(t["meta"])
        touching = set(meta.get("producers", []) + meta.get("consumers", []))
        if service_name in touching:
            neighbors |= touching - {service_name}
    parts = []
    if neighbors:
        parts.append("Talks to (via topics): " + ", ".join(sorted(neighbors)))
    infra = [
        r["name"] for r in ctx.con.execute(
            "SELECT e.name, e.meta FROM entities e JOIN services s ON s.id=e.service_id "
            "WHERE e.kind='repo' AND s.kind='infra' AND e.status='active'"
        ).fetchall()
        if service_name in uj(r["meta"]).get("manages", [])
    ]
    if infra:
        parts.append("Deployed/configured by: " + ", ".join(sorted(infra)))
    return "\n".join(parts) or "(none known)"


def _feedback_text(ctx, service_id: int) -> str:
    lines = []
    for r in fb.active_for_service(ctx.con, service_id):
        line = f"- {r['instruction']}"
        if r["selected_text"]:
            line += f' (the operator selected this text: "{r["selected_text"][:150]}")'
        lines.append(line)
    return "\n".join(lines) or "(none)"


def handle_service_card(ctx, task) -> dict:
    service_id = task["service_id"]
    name = ctx.service_name(service_id)
    tier, cap = _service_tier(ctx, service_id)
    claims = ctx.confirmed_claims(service_id, limit=80)
    text = ctx.client.chat(
        "writer", ctx.system(),
        ctx.prompt("service_card", service=name,
                   claims=ctx.claims_text(claims), structure=_structure_text(ctx, service_id),
                   flows=_service_flows_text(ctx, name),
                   stories=_service_stories_text(ctx, service_id),
                   neighbors=_neighbors_text(ctx, service_id, name),
                   feedback=_feedback_text(ctx, service_id),
                   depth_guidance=DEPTH_GUIDANCE[tier],
                   language=ctx.cfg.style.language, max_words=cap),
    )
    text, overflow = _style_gated_text(ctx, text, cap)
    fields = {"text": text, "tier": tier}
    if overflow:
        fields["style_overflow"] = True
    existing = ctx.con.execute(
        "SELECT id FROM artifacts WHERE kind='service_card' AND service_id=?", (service_id,)
    ).fetchone()
    if existing:
        ctx.con.execute(
            "UPDATE artifacts SET fields=?, claim_ids=?, updated_at=? WHERE id=?",
            (j(fields), j([c["id"] for c in claims]), now(), existing["id"]),
        )
    else:
        art.create_artifact(
            ctx.con, kind="service_card", service_id=service_id,
            service_name=name, flow_entity_id=None,
            priority=None, title=name,
            fields=fields, claim_ids=[c["id"] for c in claims], status="verified",
        )
    applied = fb.mark_applied(ctx.con, service_id)
    return {"words": len(text.split()), "tier": tier, "feedback_applied": applied}


def handle_infra_card(ctx, task) -> dict:
    """Describe an infra repo (CI / deployment / config — not a service):
    what it manages and how it relates to the services, from its own files."""
    service_id = task["service_id"]
    name = ctx.service_name(service_id)
    repo = ctx.con.execute(
        "SELECT * FROM entities WHERE service_id=? AND kind='repo'", (service_id,)
    ).fetchone()
    meta = uj(repo["meta"]) if repo else {}
    rows = ctx.con.execute(
        "SELECT c.*, f.path AS file_path FROM chunks c JOIN files f ON f.id=c.file_id "
        "WHERE f.service_id=? AND c.status='active' ORDER BY f.path LIMIT 12",
        (service_id,),
    ).fetchall()
    cap = ctx.cfg.style.max_words_service_page
    text = ctx.client.chat(
        "writer", ctx.system(),
        ctx.prompt("infra_card", repo=name,
                   markers=", ".join(meta.get("markers", [])) or "(none detected)",
                   manages=", ".join(meta.get("manages", [])) or "(no services referenced)",
                   context=ctx.context_block(rows),
                   feedback=_feedback_text(ctx, service_id),
                   language=ctx.cfg.style.language, max_words=cap),
    )
    text, overflow = _style_gated_text(ctx, text, cap)
    fields = {"text": text, "tier": "infra",
              "markers": meta.get("markers", []), "manages": meta.get("manages", [])}
    if overflow:
        fields["style_overflow"] = True
    existing = ctx.con.execute(
        "SELECT id FROM artifacts WHERE kind='service_card' AND service_id=?", (service_id,)
    ).fetchone()
    if existing:
        ctx.con.execute(
            "UPDATE artifacts SET fields=?, updated_at=? WHERE id=?",
            (j(fields), now(), existing["id"]),
        )
    else:
        art.create_artifact(
            ctx.con, kind="service_card", service_id=service_id, service_name=name,
            flow_entity_id=None, priority=None, title=name,
            fields=fields, claim_ids=[], status="verified",
        )
    applied = fb.mark_applied(ctx.con, service_id)
    return {"words": len(text.split()), "feedback_applied": applied}


# -- glossary ------------------------------------------------------------------

def _norm_term(t: str) -> str:
    return " ".join(t.lower().replace("_", " ").replace("-", " ").split())


def _known_terms(ctx) -> set[str]:
    known: set[str] = set()
    for r in ctx.con.execute(
        "SELECT data FROM claims WHERE type='definition' AND is_canary=0 "
        "AND status IN ('unverified','confirmed')"
    ).fetchall():
        d = uj(r["data"])
        known.add(_norm_term(d.get("term", "")))
        known.update(_norm_term(a) for a in d.get("aliases", []))
    return known


def handle_glossary(ctx, task) -> dict:
    """Mine domain terms this service uses; each definition becomes a claim
    that goes through the normal adversarial verification before it renders."""
    service_id = task["service_id"]
    claims = ctx.confirmed_claims(service_id, limit=60)
    rows = ctx.retrieve(f"{ctx.service_name(service_id)} domain terms status types", limit=6)
    out = ctx.client.extract(
        "extractor", ctx.system(),
        ctx.prompt("glossary", service=ctx.service_name(service_id),
                   claims=ctx.claims_text(claims),
                   structure=_structure_text(ctx, service_id),
                   context=ctx.context_block(rows)),
        GlossaryOut,
    )
    known = _known_terms(ctx)
    created = 0
    for t in out.terms:
        term = t.term.strip()
        if not term or _norm_term(term) in known:
            continue
        resolved, ok = validate_citations(ctx.con, t.citations)
        if not ok:
            continue
        cid = claims_mod.create_claim(
            ctx.con, type="definition", stakes="low",
            text=f"In this system, '{term}' means: {t.definition.strip()}",
            service_id=service_id, entity_ids=[],
            resolved_citations=resolved, provenance=_prov(ctx, task),
            data={"term": term, "definition": t.definition.strip(),
                  "aliases": [a.strip() for a in t.aliases if a.strip()]},
        )
        if cid:
            known.add(_norm_term(term))
            created += 1
    return {"terms": created}


# -- phase: flows --------------------------------------------------------------

def handle_topic_resolve(ctx, task) -> dict:
    payload = uj(task["payload"])
    ent = ctx.entity(payload["entity_id"])
    if ent is None:
        return {"skipped": True}
    meta = uj(ent["meta"])
    rows = ctx.entity_chunks(ent, limit=6)
    out = ctx.client.extract(
        "extractor", ctx.system(),
        ctx.prompt("topic_resolve", service=ctx.service_name(ent["service_id"]),
                   op=meta.get("op", "?"), raw=meta.get("raw", "?"),
                   context=ctx.context_block(rows)),
        TopicResolutionOut,
    )
    name = out.topic_name.strip()
    if name and name != "UNRESOLVED" and " " not in name:
        meta["resolved_topic"] = name
        ctx.con.execute("UPDATE entities SET meta=? WHERE id=?", (j(meta), ent["id"]))
        # linkage stays 'dynamic' — resolved by LLM, excluded from bug reporting
        top_id = ctx.con.execute(
            "SELECT id FROM entities WHERE kind='topic' AND qualname=?", (name,)
        ).fetchone()
        if top_id is None:
            ctx.con.execute(
                "INSERT OR IGNORE INTO entities(service_id, kind, name, qualname, meta) "
                "VALUES(NULL, 'topic', ?, ?, ?)",
                (name, name, j({"llm_resolved": True})),
            )
        return {"resolved": name}
    return {"resolved": None}


def _known_names(ctx, involved: list[str]) -> set[str]:
    names = set(involved)
    for r in ctx.con.execute(
        "SELECT name FROM entities WHERE status='active' "
        "AND kind IN ('topic','table','job','external_service')"
    ).fetchall():
        names.add(r["name"])
    for r in ctx.con.execute("SELECT name FROM services").fetchall():
        names.add(r["name"])
    return names


def _structured_steps(ctx, out: FlowOut, involved: list[str]) -> list[dict]:
    """Keep only diagram steps whose actor AND target are real mapped names —
    invented systems never reach the web's SVG renderer."""
    names = _known_names(ctx, involved)
    steps = []
    for s in out.steps_structured[:10]:
        if s.actor in names and s.target in names:
            steps.append({"actor": s.actor, "action": s.action, "target": s.target})
        else:
            log_event(ctx.con, "structured_step_dropped", actor=s.actor, target=s.target)
    return steps


def _upsert_flow_entity(ctx, qualname: str, name: str, meta: dict, score: float) -> int:
    existing = ctx.con.execute(
        "SELECT id FROM entities WHERE kind='flow' AND qualname=? AND service_id IS NULL",
        (qualname,),
    ).fetchone()
    if existing:
        ctx.con.execute("UPDATE entities SET meta=? WHERE id=?", (j(meta), existing["id"]))
        return existing["id"]
    return ctx.con.execute(
        "INSERT INTO entities(service_id, kind, name, qualname, meta, score) "
        "VALUES(NULL, 'flow', ?, ?, ?, ?)", (name, qualname, j(meta), score),
    ).lastrowid


def _flow_claims_for(ctx, involved: list[str], limit: int = 15):
    claims = []
    for sid_row in ctx.con.execute(
        "SELECT id FROM services WHERE name IN (%s)" % ",".join("?" * len(involved)), involved
    ).fetchall() if involved else []:
        claims += ctx.confirmed_claims(sid_row["id"], limit=limit)
    return claims


def handle_flow(ctx, task) -> dict:
    payload = uj(task["payload"])
    if "hops" in payload:
        return _handle_chain_flow(ctx, task, payload)
    subject_entity = ctx.entity(payload["entity_id"])  # topic or route
    if subject_entity is None:
        return {"skipped": True}
    meta = uj(subject_entity["meta"])
    involved = sorted(set(meta.get("producers", []) + meta.get("consumers", [])))
    if subject_entity["kind"] == "route":
        involved = [ctx.service_name(subject_entity["service_id"])]

    rows = ctx.entity_chunks(subject_entity, limit=4)
    for edge in ctx.con.execute(
        "SELECT src, dst FROM edges WHERE src=? OR dst=?",
        (subject_entity["id"], subject_entity["id"]),
    ).fetchall():
        other = edge["src"] if edge["dst"] == subject_entity["id"] else edge["dst"]
        oent = ctx.entity(other)
        if oent:
            seen = {r["id"] for r in rows}
            rows += [r for r in ctx.entity_chunks(oent, limit=3) if r["id"] not in seen]

    claims = _flow_claims_for(ctx, involved)
    _, out = ctx.client.two_step(
        "extractor", "extractor", ctx.system(),
        ctx.prompt("flow", subject=f"{subject_entity['kind']} '{subject_entity['name']}'",
                   services=", ".join(involved) or "?",
                   boundaries=_boundary_block(ctx, involved, [subject_entity["id"]],
                                              mention_text=subject_entity["name"]),
                   chain="(none — single-subject flow)",
                   context=ctx.context_block(rows[:10]), claims=ctx.claims_text(claims)),
        "Extract the flow as structured data (name, summary, steps, "
        "steps_structured, citations).",
        FlowOut,
    )
    resolved, ok = validate_citations(ctx.con, out.citations)
    if not ok:
        log_event(ctx.con, "claim_rejected", reason="flow_citations", flow=out.name)
        return {"rejected": "invalid citations"}

    flow_qual = f"flow:{out.name.lower().replace(' ', '-')[:40]}"
    flow_meta = {"summary": out.summary, "steps": out.steps, "services": involved,
                 "subject_entity": subject_entity["id"],
                 "steps_structured": _structured_steps(ctx, out, involved)}
    flow_id = _upsert_flow_entity(ctx, flow_qual, out.name, flow_meta,
                                  subject_entity["score"])
    cid = claims_mod.create_claim(
        ctx.con, type="flow", stakes="high",
        text=f"Flow '{out.name}': " + " -> ".join(out.steps),
        service_id=None, entity_ids=[flow_id, subject_entity["id"]],
        resolved_citations=resolved, provenance=_prov(ctx, task),
        data={"flow_entity_id": flow_id},
    )
    return {"flow": out.name, "claim": cid}


def _chain_block(hops: list[dict]) -> str:
    lines = []
    for i, h in enumerate(hops):
        via = f"--{h['via_edge']}--> " if h["via_edge"] else ""
        freq = f" [runs: {h['frequency']}]" if h.get("frequency") else ""
        lines.append(f"{i + 1}. {via}{h['kind']} '{h['name']}'{freq}")
    return "\n".join(lines)


def _chain_hop_entities(ctx, hops: list[dict]):
    """The code behind each hop: the tables/topics/jobs themselves plus the
    modules on the connecting edges. Resolved by name (not id) so a re-map
    never invalidates a chain payload."""
    ents, seen = [], set()

    def add(rows):
        for r in rows:
            if r["id"] not in seen:
                seen.add(r["id"])
                ents.append(r)

    for i, h in enumerate(hops):
        if h["kind"] in ("table", "topic", "job"):
            add(ctx.con.execute(
                "SELECT * FROM entities WHERE kind=? AND name=? AND status='active'",
                (h["kind"], h["name"])).fetchall())
            continue
        svc = ctx.con.execute(
            "SELECT id FROM services WHERE name=?", (h["name"],)).fetchone()
        if svc is None:
            continue
        nbrs = [hops[k]["name"] for k in (i - 1, i + 1)
                if 0 <= k < len(hops) and hops[k]["kind"] in ("table", "topic")]
        for nb in nbrs:
            add(ctx.con.execute(
                "SELECT m.* FROM edges e JOIN entities m ON m.id=e.src "
                "JOIN entities r ON r.id=e.dst "
                "WHERE e.kind IN ('reads','writes','produces') AND m.service_id=? "
                "AND r.name=? AND r.kind IN ('table','topic')", (svc["id"], nb)).fetchall())
            add(ctx.con.execute(
                "SELECT m.* FROM edges e JOIN entities m ON m.id=e.dst "
                "JOIN entities r ON r.id=e.src "
                "WHERE e.kind='consumes' AND m.service_id=? "
                "AND r.name=? AND r.kind='topic'", (svc["id"], nb)).fetchall())
    return ents


def _handle_chain_flow(ctx, task, payload: dict) -> dict:
    """A deterministic multi-hop chain (payload['hops']) becomes one flow: the
    LLM describes the real logic hop by hop, frequencies included."""
    hops = payload["hops"]
    involved = sorted({h.get("service", h["name"]) for h in hops
                       if h["kind"] in ("service", "job")})
    rows = []
    for ent in _chain_hop_entities(ctx, hops):
        seen = {r["id"] for r in rows}
        rows += [r for r in ctx.entity_chunks(ent, limit=2) if r["id"] not in seen]
    claims = _flow_claims_for(ctx, involved, limit=10)
    chain_names = " -> ".join(h["name"] for h in hops)

    _, out = ctx.client.two_step(
        "extractor", "extractor", ctx.system(),
        ctx.prompt("flow", subject=f"chain '{chain_names}'",
                   services=", ".join(involved),
                   boundaries=_boundary_block(ctx, involved, [], mention_text=chain_names),
                   chain=_chain_block(hops),
                   context=ctx.context_block(rows[:12]), claims=ctx.claims_text(claims)),
        "Extract the flow as structured data (name, summary, steps, "
        "steps_structured, citations).",
        FlowOut,
    )
    resolved, ok = validate_citations(ctx.con, out.citations)
    if not ok:
        log_event(ctx.con, "claim_rejected", reason="flow_citations", flow=out.name)
        return {"rejected": "invalid citations"}

    flow_qual = f"flow:chain-{payload.get('chain_key') or chain_key(hops)}"
    score = ctx.con.execute(
        "SELECT MAX(score) m FROM services WHERE name IN (%s)"
        % ",".join("?" * len(involved)), involved,
    ).fetchone()["m"] or 0
    flow_meta = {"summary": out.summary, "steps": out.steps, "services": involved,
                 "chain": hops,
                 "steps_structured": _structured_steps(ctx, out, involved)}
    flow_id = _upsert_flow_entity(ctx, flow_qual, out.name, flow_meta, score)
    cid = claims_mod.create_claim(
        ctx.con, type="flow", stakes="high",
        text=f"Flow '{out.name}': " + " -> ".join(out.steps),
        service_id=None, entity_ids=[flow_id],
        resolved_citations=resolved, provenance=_prov(ctx, task),
        data={"flow_entity_id": flow_id},
    )
    return {"flow": out.name, "claim": cid, "chain_hops": len(hops)}


_SHAPE_PATTERNS = [
    r"class \w+\(\s*BaseModel",            # Pydantic model
    r"@dataclass",                          # dataclass
    r"\{\s*[\"'][\w.-]+[\"']\s*:",          # dict literal with a constant key
    r"\[\s*[\"'][\w.-]+[\"']\s*\]",         # constant-key subscript read
    r"\.get\(\s*[\"'][\w.-]+[\"']",         # constant-key .get() read
]


def _shapes_explicit(rows) -> bool:
    """Pragmatic PLAN §13.5 check: payload shape counts as explicit only when
    the chunks show literal keys or a schema class — never dynamic dicts."""
    import re as _re

    text = "\n".join(r["text"] for r in rows)
    return any(_re.search(p, text) for p in _SHAPE_PATTERNS)


def handle_contract_check(ctx, task) -> dict:
    payload = uj(task["payload"])
    topic = ctx.entity(payload["entity_id"])
    if topic is None:
        return {"skipped": True}
    meta = uj(topic["meta"])
    producers, consumers = meta.get("producers", []), meta.get("consumers", [])
    if not producers or not consumers:
        return {"skipped": "external side — no contract check across boundary"}

    def _side_chunks(direction: str):
        rows = []
        for e in ctx.con.execute(
            "SELECT meta FROM edges WHERE (kind='produces' AND dst=?) OR (kind='consumes' AND src=?)",
            (topic["id"], topic["id"]),
        ).fetchall():
            m = uj(e["meta"])
            if m.get("path"):
                rows += ctx.retrieve(f"{m['path']} {topic['name']} {direction}", limit=3)
        return rows or ctx.retrieve(f"{topic['name']} {direction}", limit=4)

    producer_rows = _side_chunks("send produce")
    consumer_rows = _side_chunks("read consume handle")
    # the judge may only compare shapes it can actually see — dynamic dicts are
    # reported honestly as a coverage gap, never judged into invented mismatches
    if not (_shapes_explicit(producer_rows) and _shapes_explicit(consumer_rows)):
        meta["contract"] = "unknown"
        ctx.con.execute("UPDATE entities SET meta=? WHERE id=?", (j(meta), topic["id"]))
        log_event(ctx.con, "contract_unknown", topic=topic["name"])
        return {"verdict": "unknown contract", "reason": "payload shapes not explicit"}

    _, out = ctx.client.two_step(
        "judge", "judge", ctx.system(),
        ctx.prompt("contract_check", topic=topic["name"],
                   producer_service=", ".join(producers),
                   consumer_service=", ".join(consumers),
                   producer_context=ctx.context_block(producer_rows),
                   consumer_context=ctx.context_block(consumer_rows)),
        "Extract the contract comparison as structured data.",
        ContractOut,
    )
    if out.verdict == "mismatch" and out.citations:
        resolved, ok = validate_citations(ctx.con, out.citations)
        if ok:
            cid = claims_mod.create_claim(
                ctx.con, type="suspicion", stakes="bug",
                text=f"Contract mismatch on topic '{topic['name']}': {out.detail}",
                service_id=None, entity_ids=[topic["id"]],
                resolved_citations=resolved, provenance=_prov(ctx, task),
                data={"category": "contract", "sent": out.sent_fields, "read": out.read_fields},
            )
            return {"mismatch": out.detail, "claim": cid}
    return {"verdict": out.verdict}


def _boundary_block(ctx, services: list[str], extra_entity_ids: list[int] = (),
                    mention_text: str | None = None) -> str:
    """Business context lines for interpreted triggers RELEVANT to this flow.

    Relevance = explicitly passed entity (the flow's subject), or a trigger the
    flow actually mentions. Handing every service-wide boundary to every writer
    leaks unrelated context into stories ("user registers" in a payment story).
    """
    lines: list[str] = []
    seen: set[int] = set()

    def add(ent):
        if ent is None or ent["id"] in seen:
            return
        seen.add(ent["id"])
        meta = uj(ent["meta"])
        interp = meta.get("interpretation")
        if not interp:
            return
        source = meta.get("interpretation_source", "assumed")
        label = "" if source == "operator" else f" ({source})" if source == "docs" else " (assumed)"
        line = f"- {ent['kind']} '{ent['name']}': {interp}{label}"
        for v in meta.get("interpretation_variations", [])[:4]:
            line += f"\n  variation: {v}"
        lines.append(line)

    for eid in extra_entity_ids:
        add(ctx.entity(eid))
    for r in ctx.con.execute(
        "SELECT * FROM entities WHERE kind IN ('topic', 'route') AND status='active'"
    ).fetchall():
        meta = uj(r["meta"])
        touching = set(meta.get("producers", []) + meta.get("consumers", []))
        if r["kind"] == "route" and r["service_id"] is not None:
            touching.add(ctx.service_name(r["service_id"]))
        if not (touching & set(services)):
            continue
        if mention_text is not None and r["name"] not in mention_text:
            continue
        add(r)
    return "\n".join(lines) or "(none known)"


def handle_boundary_interpret(ctx, task) -> dict:
    """Draft the business meaning of an inbound boundary trigger.

    Operator-provided meanings (boundaries.yaml) always win and are never
    overwritten. LLM drafts are labeled 'assumed' (or 'docs' when documentation
    backs them) and rendered with that label — they are context, not facts.
    """
    payload = uj(task["payload"])
    ent = ctx.entity(payload["entity_id"])
    if ent is None:
        return {"skipped": True}
    meta = uj(ent["meta"])
    if meta.get("interpretation_source") == "operator":
        return {"skipped": "operator-provided"}
    rows = ctx.entity_chunks(ent, limit=6)
    out = ctx.client.extract(
        "extractor", ctx.system(),
        ctx.prompt("boundary_interpret", kind=ent["kind"], name=ent["name"],
                   context=ctx.context_block(rows),
                   docs=_docs_context(ctx, ent["name"])),
        BoundaryOut,
    )
    meta["interpretation"] = out.meaning.strip()
    meta["interpretation_actor"] = out.actor.strip()
    meta["interpretation_variations"] = out.variations
    meta["interpretation_source"] = "docs" if out.based_on_docs else "assumed"
    ctx.con.execute("UPDATE entities SET meta=? WHERE id=?", (j(meta), ent["id"]))
    return {"meaning": out.meaning[:120], "source": meta["interpretation_source"]}


# -- phase: stories ------------------------------------------------------------

def _docs_context(ctx, query: str) -> str:
    rows = [
        r for r in ctx.retrieve(query, limit=4)
        if (r["file_path"] or "").startswith("docs/")
    ]
    return ctx.context_block(rows) if rows else "(no docs found)"


def _samples_block(ctx, mention_text: str) -> str:
    """Real message payload samples the mapper mined into topic meta
    (`samples`, `publish_triggers`) — lets writers state realistic payloads.
    Degrades to a placeholder when the mapper found none."""
    lines = []
    for t in ctx.con.execute(
        "SELECT name, meta FROM entities WHERE kind='topic' AND status='active'"
    ).fetchall():
        if t["name"] not in mention_text:
            continue
        meta = uj(t["meta"])
        for s in (meta.get("samples") or [])[:3]:
            if isinstance(s, dict) and s.get("fields"):
                line = f"- message on '{t['name']}': fields {s['fields']}"
                if s.get("producer"):
                    line += f" (produced by {s['producer']})"
                lines.append(line)
        for trig in (meta.get("publish_triggers") or [])[:3]:
            lines.append(f"- '{t['name']}' is published when: {trig}")
    return "\n".join(lines) or "(no message samples known)"


def _table_sample_chunks(ctx, mention_text: str, limit: int = 3):
    """Reference data-dump chunks for tables named in the flow
    (table meta.sample_chunk_ids, mined by the mapper when present)."""
    ids: list[str] = []
    for t in ctx.con.execute(
        "SELECT name, meta FROM entities WHERE kind='table' AND status='active'"
    ).fetchall():
        if t["name"] in mention_text:
            ids += [str(c) for c in (uj(t["meta"]).get("sample_chunk_ids") or [])]
    return get_chunks(ctx.con, ids[:limit]) if ids else []


VAGUE_COMPLAINT = (
    "\n\nYour previous attempt was rejected as too vague: it said '{phrase}'. "
    "Name the exact route/topic/table, the exact fields and the values they "
    "change to, and the observable outcome."
)


def handle_user_story(ctx, task) -> dict:
    payload = uj(task["payload"])
    flow = ctx.entity(payload["flow_entity_id"])
    if flow is None:
        return {"skipped": True}
    meta = uj(flow["meta"])
    flow_claims = ctx.con.execute(
        "SELECT * FROM claims WHERE type='flow' AND status='confirmed' AND entity_ids LIKE ?",
        (f"%{flow['id']}%",),
    ).fetchall()
    if not flow_claims:
        return {"skipped": "flow not confirmed yet"}

    mention = flow["name"] + " " + " ".join(meta.get("steps", []))
    base_prompt = ctx.prompt(
        "user_story", flow_name=flow["name"], flow_summary=meta.get("summary", ""),
        flow_steps="\n".join(f"{i+1}. {s}" for i, s in enumerate(meta.get("steps", []))),
        claims=ctx.claims_text(flow_claims),
        docs=_docs_context(ctx, flow["name"]),
        samples=_samples_block(ctx, mention),
        boundaries=_boundary_block(
            ctx, meta.get("services", []),
            [meta.get("subject_entity")] if meta.get("subject_entity") else [],
            mention_text=mention),
        language=ctx.cfg.style.language,
        max_words=ctx.cfg.style.max_words_story)
    complaint, vague = "", []
    for _ in range(3):  # 1 attempt + max 2 vague-bounce retries
        _, out = ctx.client.two_step(
            "writer", "writer", ctx.system(), base_prompt + complaint,
            "Extract the single user story as structured data.",
            StoryOut,
        )
        vague = find_vague(
            f"As a {out.role}, I want {out.want}, so that {out.so_that}. "
            + " ".join(out.steps))
        if not vague:
            break
        log_event(ctx.con, "vague_bounced", artifact_kind="story",
                  phrases="; ".join(vague))
        complaint = VAGUE_COMPLAINT.format(phrase=vague[0])
    resolved, ok = validate_citations(ctx.con, out.citations)
    if not ok:
        return {"rejected": "invalid citations"}

    services = meta.get("services", [])
    fields = {
        "title": out.title, "service_s": ", ".join(services), "flow": flow["name"],
        "priority": None, "story": f"As a {out.role}, I want {out.want}, so that {out.so_that}.",
        "main_steps": out.steps,
    }
    if vague:  # shipped anyway after 2 retries — flagged, never silent
        fields["vague"] = True
        log_event(ctx.con, "vague_shipped", artifact_kind="story", title=out.title[:80])
    emb = _embed_or_none(ctx, out.title + " " + " ".join(out.steps))
    dup, reason = is_duplicate(ctx.con, "story", out.title, fields, emb,
                               service_id=task["service_id"], flow_entity_id=flow["id"])
    if dup:
        log_event(ctx.con, "artifact_deduped", artifact_kind="story", reason=reason)
        return {"deduped": reason}

    max_score = ctx.con.execute("SELECT MAX(score) m FROM entities").fetchone()["m"] or 1
    prio = art.priority_from_score(flow["score"], max_score)
    fields["priority"] = prio
    sid_row = ctx.con.execute(
        "SELECT id FROM services WHERE name=?", (services[0],)
    ).fetchone() if services else None
    story_claim = claims_mod.create_claim(
        ctx.con, type="story_fact", stakes="high",
        text=f"Story '{out.title}' is a correct behavior of the system: "
             + "; ".join(out.steps),
        service_id=sid_row["id"] if sid_row else None,
        entity_ids=[flow["id"]], resolved_citations=resolved,
        provenance=_prov(ctx, task),
    )
    aid, ref = art.create_artifact(
        ctx.con, kind="story", service_id=sid_row["id"] if sid_row else None,
        service_name=services[0] if services else None, flow_entity_id=flow["id"],
        priority=prio, title=out.title, fields=fields,
        claim_ids=[story_claim] if story_claim else [], embedding=emb,
    )
    ctx.con.execute("UPDATE claims SET data=? WHERE id=?", (j({"artifact_id": aid}), story_claim))
    return {"story": ref}


# -- phase: tests --------------------------------------------------------------

def handle_branch_model(ctx, task) -> dict:
    payload = uj(task["payload"])
    flow = ctx.entity(payload["flow_entity_id"])
    if flow is None:
        return {"skipped": True}
    meta = uj(flow["meta"])
    services = meta.get("services", [])
    q = ",".join("?" * len(services)) if services else ""
    decisions = ctx.con.execute(
        f"SELECT d.* FROM entities d JOIN services s ON s.id=d.service_id "
        f"WHERE d.kind='decision' AND d.status='active'"
        + (f" AND s.name IN ({q})" if services else "")
        + " ORDER BY d.score DESC LIMIT 20",
        services,
    ).fetchall()
    dec_text = "\n".join(
        f"- {uj(d['meta']).get('subject', d['name'])} ({uj(d['meta']).get('kind')})"
        for d in decisions
    ) or "(none found)"
    rows = []
    for d in decisions[:8]:
        seen = {r["id"] for r in rows}
        rows += [r for r in ctx.entity_chunks(d, limit=2) if r["id"] not in seen]

    _, out = ctx.client.two_step(
        "extractor", "extractor", ctx.system(),
        ctx.prompt("branch_model", flow_name=flow["name"], decisions=dec_text,
                   context=ctx.context_block(rows[:10])),
        "Extract the branch model as structured data.",
        BranchModelOut,
    )
    factors: dict[str, list[str]] = {}
    for f in out.factors:
        resolved, ok = validate_citations(ctx.con, f.citations)
        if ok and f.levels:
            factors[f.name] = f.levels[:8]
    combos = pairwise(factors, max_cases=20) if factors else []
    meta["factors"] = factors
    meta["states"] = out.states
    meta["transitions"] = out.transitions
    meta["combinations"] = [combination_label(c) for c in combos]
    ctx.con.execute("UPDATE entities SET meta=? WHERE id=?", (j(meta), flow["id"]))
    return {"factors": len(factors), "combinations": len(combos)}


def handle_test_case(ctx, task) -> dict:
    payload = uj(task["payload"])
    story = ctx.con.execute(
        "SELECT * FROM artifacts WHERE id=?", (payload["story_artifact_id"],)
    ).fetchone()
    if story is None or story["status"] != "verified":
        return {"skipped": "story not verified"}
    combination = payload.get("combination", "happy path")
    flow = ctx.entity(story["flow_entity_id"]) if story["flow_entity_id"] else None
    fmeta = uj(flow["meta"]) if flow else {}
    sfields = uj(story["fields"])

    mention = (" ".join(fmeta.get("steps", []))
               + " " + " ".join(sfields.get("main_steps", []))
               + " " + (flow["name"] if flow else ""))
    rows = ctx.retrieve(f"{story['title']} {combination}", limit=8)
    seen = {r["id"] for r in rows}
    rows += [r for r in _table_sample_chunks(ctx, mention) if r["id"] not in seen]
    base_prompt = ctx.prompt(
        "test_case", story=f"{story['title']}: {sfields.get('story','')}",
        combination=combination,
        flow_steps="\n".join(fmeta.get("steps", [])),
        boundaries=_boundary_block(ctx, fmeta.get("services", []), mention_text=mention),
        samples=_samples_block(ctx, mention),
        context=ctx.context_block(rows),
        language=ctx.cfg.style.language,
        max_words=ctx.cfg.style.max_words_test_case)
    complaint, vague = "", []
    for _ in range(3):  # 1 attempt + max 2 vague-bounce retries
        _, out = ctx.client.two_step(
            "writer", "writer", ctx.system(), base_prompt + complaint,
            "Extract the single test case as structured data.",
            TestCaseOut,
        )
        vague = find_vague(out.expected)
        if not vague:
            break
        log_event(ctx.con, "vague_bounced", artifact_kind="test_case",
                  phrases="; ".join(vague))
        complaint = VAGUE_COMPLAINT.format(phrase=vague[0])
    resolved, ok = validate_citations(ctx.con, out.citations)
    if not ok:
        return {"rejected": "invalid citations"}
    fields = {
        "title": out.title, "priority": story["priority"], "story": story["ref"],
        "flow": sfields.get("flow"), "preconditions": out.preconditions,
        "steps": out.steps, "expected_result": out.expected,
        "automated": "no", "combination": combination,
    }
    if vague:  # shipped anyway after 2 retries — flagged, never silent
        fields["vague"] = True
        log_event(ctx.con, "vague_shipped", artifact_kind="test_case",
                  title=out.title[:80])
    emb = _embed_or_none(ctx, out.title + " " + " ".join(out.steps))
    dup, reason = is_duplicate(ctx.con, "test_case", out.title, fields, emb,
                               service_id=story["service_id"],
                               flow_entity_id=story["flow_entity_id"])
    if dup:
        log_event(ctx.con, "artifact_deduped", artifact_kind="test_case", reason=reason)
        return {"deduped": reason}
    tc_claim = claims_mod.create_claim(
        ctx.con, type="story_fact", stakes="high",
        text=f"Test case '{out.title}' ({combination}): expected result — {out.expected}",
        service_id=story["service_id"], entity_ids=[story["flow_entity_id"] or 0],
        resolved_citations=resolved, provenance=_prov(ctx, task),
    )
    aid, ref = art.create_artifact(
        ctx.con, kind="test_case", service_id=story["service_id"],
        service_name=ctx.service_name(story["service_id"]),
        flow_entity_id=story["flow_entity_id"], priority=story["priority"],
        title=out.title, fields=fields, claim_ids=[tc_claim] if tc_claim else [],
        embedding=emb,
    )
    ctx.con.execute("UPDATE claims SET data=? WHERE id=?", (j({"artifact_id": aid}), tc_claim))
    return {"test_case": ref}


def handle_coverage_map(ctx, task) -> dict:
    payload = uj(task["payload"])
    tc = ctx.con.execute("SELECT * FROM artifacts WHERE id=?", (payload["artifact_id"],)).fetchone()
    if tc is None:
        return {"skipped": True}
    fields = uj(tc["fields"])
    # candidates: the service's own tests plus every configured test repo (e2e suites)
    test_files = ctx.con.execute(
        "SELECT e.* FROM entities e JOIN services s ON s.id = e.service_id "
        "WHERE e.kind='test_file' AND e.status='active' "
        "AND (e.service_id IS ? OR s.kind='testrepo')",
        (tc["service_id"],),
    ).fetchall()
    if not test_files:
        art.update_fields(ctx.con, tc["id"], {"automated": "no", "automated_checked": True})
        return {"automated": "no", "reason": "no test files in service"}
    rows = []
    for tf in test_files:
        seen = {r["id"] for r in rows}
        rows += [r for r in ctx.entity_chunks(tf, limit=3) if r["id"] not in seen]
    out = ctx.client.extract(
        "judge", ctx.system(),
        ctx.prompt("coverage_map",
                   test_case=f"{tc['title']}\nSteps: {'; '.join(fields.get('steps', []))}\n"
                             f"Expected: {fields.get('expected_result')}",
                   level="any", context=ctx.context_block(rows[:10])),
        CoverageOut,
    )
    value = "no"
    if out.covered in ("yes", "partial"):
        level = out.level if out.level in ("unit", "integration", "e2e") else "unit"
        value = level if out.covered == "yes" else "partial"
        art.update_fields(ctx.con, tc["id"], {"automated": value, "automated_ref": out.test_ref,
                                              "automated_checked": True})
    else:
        art.update_fields(ctx.con, tc["id"], {"automated": "no", "automated_checked": True})
    return {"automated": value}


# -- phase: bugs ---------------------------------------------------------------

def _suspicion_exists(ctx, text: str) -> bool:
    """Near-duplicate suspicion check across ALL services (same root cause is
    often visible from several slices)."""
    import re as _re

    def toks(t):
        return {w for w in _re.findall(r"[a-z0-9_]+", t.lower()) if len(w) > 2}

    new = toks(text)
    if not new:
        return False
    for r in ctx.con.execute(
        "SELECT text FROM claims WHERE type='suspicion' AND is_canary=0"
    ).fetchall():
        old = toks(r["text"])
        if old and len(new & old) / len(new | old) >= 0.75:
            return True
    return False


def handle_bug_hunt(ctx, task) -> dict:
    payload = uj(task["payload"])
    service_id = task["service_id"]
    # focus areas: highest-scored decisions and modules, varied by payload["slice"]
    offset = payload.get("slice", 0) * 6
    ents = ctx.con.execute(
        "SELECT * FROM entities WHERE service_id=? AND kind IN ('decision','function') "
        "AND status='active' ORDER BY score DESC LIMIT 6 OFFSET ?",
        (service_id, offset),
    ).fetchall()
    if not ents:
        return {"skipped": "no entities in slice"}
    rows = []
    for e in ents:
        seen = {r["id"] for r in rows}
        rows += [r for r in ctx.entity_chunks(e, limit=2) if r["id"] not in seen]
    claims = ctx.confirmed_claims(service_id, limit=20)

    _, out = ctx.client.two_step(
        "judge", "judge", ctx.system(),
        ctx.prompt("bug_hunt", service=ctx.service_name(service_id),
                   context=ctx.context_block(rows[:10]), claims=ctx.claims_text(claims)),
        "Extract the suspicions (possibly empty list, max 3) as structured data.",
        SuspicionsOut,
    )
    created = 0
    for s in out.suspicions[:3]:
        resolved, ok = validate_citations(ctx.con, s.citations)
        if not ok:
            continue
        if _suspicion_exists(ctx, s.text):
            log_event(ctx.con, "suspicion_deduped", text=s.text[:100])
            continue
        cid = claims_mod.create_claim(
            ctx.con, type="suspicion", stakes="bug", text=s.text,
            service_id=service_id, entity_ids=[e["id"] for e in ents[:3]],
            resolved_citations=resolved, provenance=_prov(ctx, task),
            data={"category": s.category},
        )
        if cid:
            created += 1
    return {"suspicions": created}


def handle_bug_confirm(ctx, task) -> dict:
    """One adversarial 'prove it's fine' pass; K passes via vote_index payloads."""
    payload = uj(task["payload"])
    claim = ctx.con.execute("SELECT * FROM claims WHERE id=?", (payload["claim_id"],)).fetchone()
    if claim is None or claim["type"] != "suspicion" or claim["status"] not in ("unverified", "stale"):
        return {"skipped": True}
    data = uj(claim["data"])
    rows = ctx.retrieve_varied(claim["text"], payload.get("vote_index", 0), limit=6)
    cited = ctx.con.execute(
        "SELECT c.*, f.path AS file_path FROM citations ct JOIN chunks c ON c.id=ct.chunk_id "
        "LEFT JOIN files f ON f.id=c.file_id WHERE ct.claim_id=?", (claim["id"],),
    ).fetchall()
    seen = {r["id"] for r in rows}
    rows += [r for r in cited if r["id"] not in seen]

    # two-step: free-text "prove it's fine" analysis, then a small extraction
    _, out = ctx.client.two_step(
        "judge", "judge", ctx.system(),
        ctx.prompt("bug_confirm", category=data.get("category", "other"),
                   suspicion=claim["text"], context=ctx.context_block(rows)),
        "Extract the verdict ('real_concern' or 'code_is_fine'), the defense "
        "found, the concrete trigger, severity, and expected vs actual as "
        "structured data.",
        BugConfirmOut,
    )
    is_real = out.verdict.strip().lower().startswith("real") and out.trigger.strip()
    verdict = "confirm" if is_real else "refute"
    reasoning = out.trigger if is_real else f"defense: {out.defense_found}"
    status = claims_mod.record_vote(
        ctx.con, claim["id"], verdict, reasoning,
        ctx.client.role("judge").model, task["id"], ctx.cfg.verification,
    )
    if status == "confirmed":
        # survivor: keep richest confirm data for the report
        data.update({"trigger": out.trigger, "severity": out.severity or "medium",
                     "expected": out.expected, "actual": out.actual})
        ctx.con.execute("UPDATE claims SET data=? WHERE id=?", (j(data), claim["id"]))
    return {"verdict": verdict, "status": status}


def handle_categorize(ctx, task) -> dict:
    payload = uj(task["payload"])
    a = ctx.con.execute("SELECT * FROM artifacts WHERE id=?", (payload["artifact_id"],)).fetchone()
    if a is None:
        return {"skipped": True}
    fields = uj(a["fields"])
    if fields.get("flow"):
        return {"skipped": "already grouped"}
    flows = ctx.con.execute(
        "SELECT id, name FROM entities WHERE kind='flow' AND status='active'"
    ).fetchall()
    if not flows:
        return {"skipped": "no flows yet"}
    out = ctx.client.extract(
        "judge", ctx.system(),
        ctx.prompt("categorize",
                   item=f"{a['kind']}: {a['title']}",
                   flows="\n".join(f"- {f['name']}" for f in flows)),
        CategoryOut,
    )
    match = next((f for f in flows if f["name"].lower() == out.flow_name.strip().lower()), None)
    if match:
        art.update_fields(ctx.con, a["id"], {"flow": match["name"]})
        ctx.con.execute(
            "UPDATE artifacts SET flow_entity_id=?, updated_at=? WHERE id=?",
            (match["id"], now(), a["id"]),
        )
        return {"flow": match["name"]}
    return {"flow": None}


# -- operator questions --------------------------------------------------------

def _relevant_claims(ctx, question: str, limit: int = 12):
    """Confirmed claims ranked by plain token overlap with the question —
    the claims half of the hybrid retrieval for answers."""
    qt = {w for w in re.findall(r"[a-z0-9_]+", question.lower()) if len(w) > 2}
    scored = []
    for r in ctx.confirmed_claims(limit=500):
        ct = {w for w in re.findall(r"[a-z0-9_]+", r["text"].lower()) if len(w) > 2}
        n = len(qt & ct)
        if n:
            scored.append((-n, r["id"], r))
    scored.sort(key=lambda x: x[:2])
    return [r for _, _, r in scored[:limit]]


def handle_question_answer(ctx, task) -> dict:
    """Answer one operator-seeded question from code + confirmed claims only.
    Citations are validated like any claim; the answer never speculates.
    'answered' only when the model marks it complete — else 'partial' and the
    orchestrator retries once the confirmed-claims count grows."""
    payload = uj(task["payload"])
    qrow = ctx.con.execute(
        "SELECT * FROM questions WHERE id=?", (payload["question_id"],)).fetchone()
    if qrow is None or qrow["status"] in ("answered", "dismissed"):
        return {"skipped": True}
    claims = _relevant_claims(ctx, qrow["text"])
    rows = ctx.retrieve(qrow["text"], limit=10)
    _, out = ctx.client.two_step(
        "judge", "judge", ctx.system(),
        ctx.prompt("question_answer", question=qrow["text"],
                   claims=ctx.claims_text(claims) or "(no confirmed claims yet)",
                   context=ctx.context_block(rows),
                   language=ctx.cfg.style.language,
                   max_words=ctx.cfg.style.max_words_question_answer),
        "Extract the answer as structured data (answer, unknown, complete, citations).",
        QuestionAnswerOut,
    )
    resolved, ok = validate_citations(ctx.con, out.citations)
    if not ok or not resolved:
        log_event(ctx.con, "question_rejected", question_id=qrow["id"],
                  reason="invalid citations")
        return {"rejected": "invalid citations"}
    answer, _ = _style_gated_text(ctx, out.answer,
                                  ctx.cfg.style.max_words_question_answer)
    if out.unknown.strip():
        answer += f"\n\nUnknown: {out.unknown.strip()}"
    answer += "\n\nEvidence:\n" + "\n".join(
        f"- {c.file_path}:{c.line_start}-{c.line_end}" for c in resolved)
    status = "answered" if out.complete else "partial"
    ctx.con.execute(
        "UPDATE questions SET answer=?, claim_ids=?, status=?, answered_at=? WHERE id=?",
        (answer, j([c["id"] for c in claims]), status, now(), qrow["id"]),
    )
    log_event(ctx.con, "question_answered", question_id=qrow["id"], status=status)
    return {"question": qrow["id"], "status": status, "words": len(answer.split())}


# -- story / test case verification (artifact-backed claims) -------------------

def handle_story_verify(ctx, task) -> dict:
    payload = uj(task["payload"])
    a = ctx.con.execute("SELECT * FROM artifacts WHERE id=?", (payload["artifact_id"],)).fetchone()
    if a is None or a["status"] != "draft":
        return {"skipped": True}
    claim_ids = json.loads(a["claim_ids"] or "[]")
    fields = uj(a["fields"])
    prompt_name = "story_verify" if a["kind"] == "story" else "test_case_verify"
    body = f"{a['title']}\n{fields.get('story','')}\nSteps: {'; '.join(fields.get('main_steps', fields.get('steps', [])))}"
    if a["kind"] == "test_case":
        body += f"\nExpected: {fields.get('expected_result','')}"
    rows = ctx.retrieve_varied(body, payload.get("vote_index", 0), limit=8)
    out = ctx.client.extract(
        "judge", ctx.system(),
        ctx.prompt(prompt_name, story=body, test_case=body, context=ctx.context_block(rows)),
        VerdictOut,
    )
    verdict = "confirm" if out.verdict.strip().lower().startswith("confirm") else "refute"
    status = "draft"
    for cid in claim_ids:
        status = claims_mod.record_vote(
            ctx.con, cid, verdict, out.reasoning, ctx.client.role("judge").model,
            task["id"], ctx.cfg.verification,
        )
    if status == "confirmed":
        art.set_status(ctx.con, a["id"], "verified")
    elif status == "refuted":
        art.set_status(ctx.con, a["id"], "rejected")
        log_event(ctx.con, "artifact_rejected", ref=a["ref"], reason=out.reasoning[:200])
    # 'conflicting' leaves the artifact in draft — the conflict_review task
    # seeded by record_vote owns the resolution
    return {"verdict": verdict, "artifact_status": status}


# -- conflicts & red team ------------------------------------------------------

def _cited_chunks(ctx, claim_id: int):
    return ctx.con.execute(
        "SELECT c.*, f.path AS file_path FROM citations ct JOIN chunks c ON c.id=ct.chunk_id "
        "LEFT JOIN files f ON f.id=c.file_id WHERE ct.claim_id=?", (claim_id,),
    ).fetchall()


def _set_conflict_status(ctx, claim_id: int, status: str, notes: str) -> None:
    ctx.con.execute(
        "UPDATE conflicts SET status=?, notes=? "
        "WHERE claim_a=? AND claim_b=? AND kind='contradiction'",
        (status, notes[:300], claim_id, claim_id),
    )


def handle_conflict_review(ctx, task) -> dict:
    """Weigh both sides of a confirm/refute split (PLAN task 12b): resolve the
    claim, or promote the contradiction into the bug funnel as a suspicion."""
    payload = uj(task["payload"])
    claim = ctx.con.execute(
        "SELECT * FROM claims WHERE id=?", (payload["claim_id"],)
    ).fetchone()
    if claim is None or claim["status"] != "conflicting":
        return {"skipped": True}
    votes = ctx.con.execute(
        "SELECT verdict, reasoning FROM votes WHERE claim_id=? ORDER BY id", (claim["id"],)
    ).fetchall()
    confirm_ev = "\n".join(
        f"- {v['reasoning']}" for v in votes if v["verdict"] == "confirm") or "(none)"
    refute_ev = "\n".join(
        f"- {v['reasoning']}" for v in votes if v["verdict"] == "refute") or "(none)"
    rows = ctx.retrieve_varied(claim["text"], vote_index=len(votes), limit=6)
    cited = _cited_chunks(ctx, claim["id"])
    seen = {r["id"] for r in rows}
    rows += [r for r in cited if r["id"] not in seen]

    _, out = ctx.client.two_step(
        "judge", "judge", ctx.system(),
        ctx.prompt("conflict_review", claim=claim["text"],
                   confirm_evidence=confirm_ev, refute_evidence=refute_ev,
                   context=ctx.context_block(rows)),
        "Extract the resolution ('confirm', 'refute', or 'suspicion') and 1-2 "
        "short sentences of reasoning as structured data.",
        ConflictReviewOut,
    )
    res = out.resolution.strip().lower()
    if res == "confirm":
        ctx.con.execute("UPDATE claims SET status='confirmed', updated_at=? WHERE id=?",
                        (now(), claim["id"]))
        _set_conflict_status(ctx, claim["id"], "dismissed", f"confirmed on review: {out.reasoning}")
        # backing artifacts stuck in draft become verified with their claim
        for a in claims_mod.artifacts_backed_by(ctx.con, claim["id"]):
            if a["kind"] in ("story", "test_case") and a["status"] == "draft":
                art.set_status(ctx.con, a["id"], "verified")
    elif res == "refute":
        ctx.con.execute("UPDATE claims SET status='refuted', updated_at=? WHERE id=?",
                        (now(), claim["id"]))
        _set_conflict_status(ctx, claim["id"], "dismissed", f"refuted on review: {out.reasoning}")
        claims_mod.cascade_claim_change(ctx.con, claim["id"], "refuted")
    else:
        # cannot be settled from code — first-class output, into the bug funnel
        cit_rows = ctx.con.execute(
            "SELECT * FROM citations WHERE claim_id=? AND valid=1", (claim["id"],)
        ).fetchall()
        resolved = [
            ResolvedCitation(r["chunk_id"], r["quote"], r["file_path"],
                             r["line_start"], r["line_end"], True)
            for r in cit_rows
        ]
        cid = claims_mod.create_claim(
            ctx.con, type="suspicion", stakes="bug",
            text=f"Verifiers disagree and review could not settle it: {claim['text']}",
            service_id=claim["service_id"], entity_ids=uj(claim["entity_ids"], []),
            resolved_citations=resolved, provenance=_prov(ctx, task),
            data={"category": "conflicting_logic", "source_claim": claim["id"]},
        )
        _set_conflict_status(ctx, claim["id"], "in_funnel", out.reasoning)
        log_event(ctx.con, "conflict_promoted", claim_id=claim["id"], suspicion=cid)
        return {"resolution": "suspicion", "suspicion": cid}
    log_event(ctx.con, "conflict_resolved", claim_id=claim["id"], resolution=res)
    return {"resolution": res}


def handle_challenge(ctx, task) -> dict:
    """Red-team pass (PLAN task 13): try hard to break a confirmed claim using
    retrieval context no prior vote has seen. Refutations go through the normal
    record_vote path, so artifacts cascade."""
    payload = uj(task["payload"])
    claim = ctx.con.execute(
        "SELECT * FROM claims WHERE id=?", (payload["claim_id"],)
    ).fetchone()
    if claim is None or claim["status"] != "confirmed" or claim["is_canary"]:
        return {"skipped": True}
    n_votes = ctx.con.execute(
        "SELECT COUNT(*) c FROM votes WHERE claim_id=?", (claim["id"],)
    ).fetchone()["c"]
    entity_names = []
    for eid in uj(claim["entity_ids"], []):
        e = ctx.entity(eid)
        if e:
            entity_names.append(e["qualname"] or e["name"])
    query = f"{claim['text']} {' '.join(entity_names)}"
    rows = ctx.retrieve_varied(query, vote_index=n_votes + 1, limit=6)
    _, out = ctx.client.two_step(
        "judge", "judge", ctx.system(),
        ctx.prompt("challenge", claim=claim["text"],
                   service=ctx.service_name(claim["service_id"]),
                   context=ctx.context_block(rows)),
        "Extract the final verdict ('confirm' or 'refute') and 1-2 short "
        "sentences of reasoning as structured data.",
        VerdictOut,
    )
    verdict = "confirm" if out.verdict.strip().lower().startswith("confirm") else "refute"
    status = claims_mod.record_vote(
        ctx.con, claim["id"], verdict, out.reasoning,
        ctx.client.role("judge").model, task["id"], ctx.cfg.verification,
    )
    if verdict == "refute":
        log_event(ctx.con, "challenge_refuted", claim_id=claim["id"])
    return {"verdict": verdict, "claim_status": status}


HANDLERS = {
    "module_summary": handle_module_summary,
    "entity_semantics": handle_entity_semantics,
    "tests_as_source": handle_tests_as_source,
    "service_card": handle_service_card,
    "infra_card": handle_infra_card,
    "glossary": handle_glossary,
    "topic_resolve": handle_topic_resolve,
    "flow": handle_flow,
    "contract_check": handle_contract_check,
    "user_story": handle_user_story,
    "story_verify": handle_story_verify,
    "branch_model": handle_branch_model,
    "test_case": handle_test_case,
    "coverage_map": handle_coverage_map,
    "bug_hunt": handle_bug_hunt,
    "bug_confirm": handle_bug_confirm,
    "categorize": handle_categorize,
    "question_answer": handle_question_answer,
    "verify_claim": handle_verify_claim,
    "boundary_interpret": handle_boundary_interpret,
    "conflict_review": handle_conflict_review,
    "challenge": handle_challenge,
}
