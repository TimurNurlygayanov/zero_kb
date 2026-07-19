"""Task handlers: each takes (ctx, task_row) and returns a result dict.

Handlers create claims (validated citations, unverified) and artifacts (drafts
until their backing claims confirm). They never write files — DB only.
"""

from __future__ import annotations

import json

from .. import artifacts as art
from .. import claims as claims_mod
from ..db import j, log_event, now, uj
from ..dedup import is_duplicate
from ..llm.schemas import (
    BoundaryOut, BranchModelOut, BugConfirmOut, CategoryOut, ContractOut,
    CoverageOut, FlowOut, ModuleSummaryOut, StoryOut, SuspicionsOut,
    TestCaseOut, TopicResolutionOut, VerdictOut,
)
from ..style import check_text, word_cap_for
from ..testdesign import combination_label, pairwise
from ..verify.citations import validate_citations
from ..verify.verifier import handle_verify_claim


def _prov(task, extra=None) -> dict:
    p = {"task_id": task["id"], "task_type": task["type"], "round": task["round"]}
    p.update(extra or {})
    return p


def _store_claims(ctx, task, service_id, entity_ids, claim_outs, *, type, stakes) -> list[int]:
    ids = []
    for c in claim_outs:
        resolved, ok = validate_citations(ctx.con, c.citations)
        cid = claims_mod.create_claim(
            ctx.con, type=type, stakes=stakes, text=c.text, service_id=service_id,
            entity_ids=entity_ids, resolved_citations=resolved, provenance=_prov(task),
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


def _style_gated_text(ctx, text: str, kind: str) -> str:
    cap = word_cap_for(kind, ctx.cfg.style)
    for _ in range(2):
        report = check_text(text, cap, ctx.cfg.style, ctx.banned)
        if report.ok:
            return text
        text = ctx.client.chat(
            "writer", ctx.system(),
            ctx.prompt("shorten", problems="; ".join(report.problems[:5]),
                       text=text, max_words=cap, language=ctx.cfg.style.language),
        )
    return text


def handle_service_card(ctx, task) -> dict:
    service_id = task["service_id"]
    claims = ctx.confirmed_claims(service_id, limit=80)
    text = ctx.client.chat(
        "writer", ctx.system(),
        ctx.prompt("service_card", service=ctx.service_name(service_id),
                   claims=ctx.claims_text(claims), structure=_structure_text(ctx, service_id),
                   language=ctx.cfg.style.language,
                   max_words=ctx.cfg.style.max_words_service_page),
    )
    text = _style_gated_text(ctx, text, "service_card")
    existing = ctx.con.execute(
        "SELECT id FROM artifacts WHERE kind='service_card' AND service_id=?", (service_id,)
    ).fetchone()
    if existing:
        ctx.con.execute(
            "UPDATE artifacts SET fields=?, updated_at=? WHERE id=?",
            (j({"text": text}), now(), existing["id"]),
        )
    else:
        art.create_artifact(
            ctx.con, kind="service_card", service_id=service_id,
            service_name=ctx.service_name(service_id), flow_entity_id=None,
            priority=None, title=ctx.service_name(service_id),
            fields={"text": text}, claim_ids=[c["id"] for c in claims], status="verified",
        )
    return {"words": len(text.split())}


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


def handle_flow(ctx, task) -> dict:
    payload = uj(task["payload"])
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

    claims = []
    for sid_row in ctx.con.execute(
        "SELECT id FROM services WHERE name IN (%s)" % ",".join("?" * len(involved)), involved
    ).fetchall() if involved else []:
        claims += ctx.confirmed_claims(sid_row["id"], limit=15)

    _, out = ctx.client.two_step(
        "extractor", "extractor", ctx.system(),
        ctx.prompt("flow", subject=f"{subject_entity['kind']} '{subject_entity['name']}'",
                   services=", ".join(involved) or "?",
                   boundaries=_boundary_block(ctx, involved, [subject_entity["id"]],
                                              mention_text=subject_entity["name"]),
                   context=ctx.context_block(rows[:10]), claims=ctx.claims_text(claims)),
        "Extract the flow as structured data (name, summary, steps, citations).",
        FlowOut,
    )
    resolved, ok = validate_citations(ctx.con, out.citations)
    if not ok:
        log_event(ctx.con, "claim_rejected", reason="flow_citations", flow=out.name)
        return {"rejected": "invalid citations"}

    flow_qual = f"flow:{out.name.lower().replace(' ', '-')[:40]}"
    flow_meta = j({"summary": out.summary, "steps": out.steps, "services": involved,
                   "subject_entity": subject_entity["id"]})
    existing = ctx.con.execute(
        "SELECT id FROM entities WHERE kind='flow' AND qualname=? AND service_id IS NULL",
        (flow_qual,),
    ).fetchone()
    if existing:
        flow_id = existing["id"]
        ctx.con.execute("UPDATE entities SET meta=? WHERE id=?", (flow_meta, flow_id))
    else:
        flow_id = ctx.con.execute(
            "INSERT INTO entities(service_id, kind, name, qualname, meta, score) "
            "VALUES(NULL, 'flow', ?, ?, ?, ?)",
            (out.name, flow_qual, flow_meta, subject_entity["score"]),
        ).lastrowid
    cid = claims_mod.create_claim(
        ctx.con, type="flow", stakes="high",
        text=f"Flow '{out.name}': " + " -> ".join(out.steps),
        service_id=None, entity_ids=[flow_id, subject_entity["id"]],
        resolved_citations=resolved, provenance=_prov(task),
        data={"flow_entity_id": flow_id},
    )
    return {"flow": out.name, "claim": cid}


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

    _, out = ctx.client.two_step(
        "judge", "judge", ctx.system(),
        ctx.prompt("contract_check", topic=topic["name"],
                   producer_service=", ".join(producers),
                   consumer_service=", ".join(consumers),
                   producer_context=ctx.context_block(_side_chunks("send produce")),
                   consumer_context=ctx.context_block(_side_chunks("read consume handle"))),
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
                resolved_citations=resolved, provenance=_prov(task),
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

    _, out = ctx.client.two_step(
        "writer", "writer", ctx.system(),
        ctx.prompt("user_story", flow_name=flow["name"], flow_summary=meta.get("summary", ""),
                   flow_steps="\n".join(f"{i+1}. {s}" for i, s in enumerate(meta.get("steps", []))),
                   claims=ctx.claims_text(flow_claims),
                   docs=_docs_context(ctx, flow["name"]),
                   boundaries=_boundary_block(
                       ctx, meta.get("services", []),
                       [meta.get("subject_entity")] if meta.get("subject_entity") else [],
                       mention_text=flow["name"] + " " + " ".join(meta.get("steps", []))),
                   language=ctx.cfg.style.language,
                   max_words=ctx.cfg.style.max_words_story),
        "Extract the single user story as structured data.",
        StoryOut,
    )
    resolved, ok = validate_citations(ctx.con, out.citations)
    if not ok:
        return {"rejected": "invalid citations"}

    services = meta.get("services", [])
    fields = {
        "title": out.title, "service_s": ", ".join(services), "flow": flow["name"],
        "priority": None, "story": f"As a {out.role}, I want {out.want}, so that {out.so_that}.",
        "main_steps": out.steps,
    }
    emb = _embed_or_none(ctx, out.title + " " + " ".join(out.steps))
    dup, reason = is_duplicate(ctx.con, "story", out.title, fields, emb)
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
        provenance=_prov(task),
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

    rows = ctx.retrieve(f"{story['title']} {combination}", limit=8)
    _, out = ctx.client.two_step(
        "writer", "writer", ctx.system(),
        ctx.prompt("test_case", story=f"{story['title']}: {sfields.get('story','')}",
                   combination=combination,
                   flow_steps="\n".join(fmeta.get("steps", [])),
                   boundaries=_boundary_block(
                       ctx, fmeta.get("services", []),
                       mention_text=" ".join(fmeta.get("steps", []))
                       + " " + " ".join(sfields.get("main_steps", []))
                       + " " + (flow["name"] if flow else "")),
                   context=ctx.context_block(rows),
                   language=ctx.cfg.style.language,
                   max_words=ctx.cfg.style.max_words_test_case),
        "Extract the single test case as structured data.",
        TestCaseOut,
    )
    resolved, ok = validate_citations(ctx.con, out.citations)
    if not ok:
        return {"rejected": "invalid citations"}
    fields = {
        "title": out.title, "priority": story["priority"], "story": story["ref"],
        "flow": sfields.get("flow"), "preconditions": out.preconditions,
        "steps": out.steps, "expected_result": out.expected,
        "automated": "no", "combination": combination,
    }
    emb = _embed_or_none(ctx, out.title + " " + " ".join(out.steps))
    dup, reason = is_duplicate(ctx.con, "test_case", out.title, fields, emb)
    if dup:
        log_event(ctx.con, "artifact_deduped", artifact_kind="test_case", reason=reason)
        return {"deduped": reason}
    tc_claim = claims_mod.create_claim(
        ctx.con, type="story_fact", stakes="high",
        text=f"Test case '{out.title}' ({combination}): expected result — {out.expected}",
        service_id=story["service_id"], entity_ids=[story["flow_entity_id"] or 0],
        resolved_citations=resolved, provenance=_prov(task),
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
        art.update_fields(ctx.con, tc["id"], {"automated": "no"})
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
        art.update_fields(ctx.con, tc["id"], {"automated": value, "automated_ref": out.test_ref})
    else:
        art.update_fields(ctx.con, tc["id"], {"automated": "no"})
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
            resolved_citations=resolved, provenance=_prov(task),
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
    rows = ctx.retrieve(claim["text"], limit=6, skip=payload.get("vote_index", 0) * 2)
    cited = ctx.con.execute(
        "SELECT c.*, f.path AS file_path FROM citations ct JOIN chunks c ON c.id=ct.chunk_id "
        "LEFT JOIN files f ON f.id=c.file_id WHERE ct.claim_id=?", (claim["id"],),
    ).fetchall()
    seen = {r["id"] for r in rows}
    rows += [r for r in cited if r["id"] not in seen]

    out = ctx.client.extract(
        "judge", ctx.system(),
        ctx.prompt("bug_confirm", category=data.get("category", "other"),
                   suspicion=claim["text"], context=ctx.context_block(rows)),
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
    rows = ctx.retrieve(body, limit=8, skip=payload.get("vote_index", 0) * 2)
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
    elif status in ("refuted", "conflicting"):
        art.set_status(ctx.con, a["id"], "rejected")
        log_event(ctx.con, "artifact_rejected", ref=a["ref"], reason=out.reasoning[:200])
    return {"verdict": verdict, "artifact_status": status}


HANDLERS = {
    "module_summary": handle_module_summary,
    "entity_semantics": handle_entity_semantics,
    "tests_as_source": handle_tests_as_source,
    "service_card": handle_service_card,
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
    "verify_claim": handle_verify_claim,
    "boundary_interpret": handle_boundary_interpret,
}
