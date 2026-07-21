"""Full pipeline integration test on the fixture project with a fake LLM.

Runs map -> the entire orchestrator loop to convergence, then asserts every
kind of output exists: confirmed claims, service cards, flows, stories,
test cases with coverage, and funnel-surviving bug reports.
"""

import json
from pathlib import Path

import pytest

from zerokb import db as dbmod
from zerokb.config import Config, DiscoveryConfig, VerificationConfig
from zerokb.mapper.run import run_map
from zerokb.tasks.orchestrator import Orchestrator
from zerokb.tasks.status import gather_status

from .fakellm import FakeClient

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "shopdemo"


@pytest.fixture
def pipeline(workspace, monkeypatch):
    cfg = Config(
        workspace_dir=workspace,
        repos_dir=FIXTURES,
        verification=VerificationConfig(k_low=1, k_high=1, k_bug=2, canary_rate=0.0),
        discovery=DiscoveryConfig(test_repos=["e2e-tests"]),
    )
    (workspace / "questions.yaml").write_text(
        "- How does an order get paid?\n", encoding="utf-8")
    run_map(cfg, skip_embeddings=True)
    orch = Orchestrator(cfg)
    fake = FakeClient(cfg.models)
    orch.client = fake
    orch.ctx.client = fake
    monkeypatch.setattr("zerokb.tasks.orchestrator.time.sleep", lambda s: None)
    return cfg, orch, fake


def test_full_pipeline_converges(pipeline):
    cfg, orch, fake = pipeline
    orch.run(max_hours=0.2)

    con = orch.con
    # all services reached done
    phases = {r["name"]: r["phase"] for r in con.execute("SELECT name, phase FROM services WHERE kind='internal'")}
    assert set(phases.values()) == {"done"}, phases

    # no task may end in 'failed' — failures are silent holes in the KB
    failed = con.execute(
        "SELECT type, error FROM tasks WHERE status='failed'").fetchall()
    assert not failed, [(r["type"], r["error"]) for r in failed]

    # confirmed claims exist and nothing is stuck unverified
    claims = {r["status"]: r["c"] for r in con.execute(
        "SELECT status, COUNT(*) c FROM claims WHERE is_canary=0 GROUP BY status")}
    assert claims.get("confirmed", 0) > 10
    assert claims.get("unverified", 0) == 0

    # every citation stored is programmatically valid
    invalid = con.execute("SELECT COUNT(*) c FROM citations WHERE valid=0").fetchone()["c"]
    assert invalid == 0

    # service cards: one per internal service, plus the infra repo's card
    cards = con.execute(
        "SELECT s.kind, COUNT(*) c FROM artifacts a JOIN services s ON s.id=a.service_id "
        "WHERE a.kind='service_card' GROUP BY s.kind").fetchall()
    by_kind = {r["kind"]: r["c"] for r in cards}
    assert by_kind == {"internal": 2, "infra": 1}, by_kind
    # narrative cards carry their complexity tier
    tiers = [json.loads(r["fields"]).get("tier") for r in con.execute(
        "SELECT fields FROM artifacts a JOIN services s ON s.id=a.service_id "
        "WHERE a.kind='service_card' AND s.kind='internal'")]
    assert all(t in ("small", "medium", "large") for t in tiers), tiers

    # glossary: definition claims mined, verified, deduped across services
    defs = con.execute(
        "SELECT data FROM claims WHERE type='definition' AND status='confirmed'").fetchall()
    terms = [json.loads(r["data"])["term"] for r in defs]
    assert terms == ["orders"], terms  # same term from 2 services stored once

    # infra repo: classified, linked to the services it manages, no phases
    infra = con.execute("SELECT * FROM services WHERE name='deploy-config'").fetchone()
    assert infra["kind"] == "infra" and infra["phase"] == "mapped"
    repo_meta = dbmod.uj(con.execute(
        "SELECT meta FROM entities WHERE service_id=? AND kind='repo'", (infra["id"],)
    ).fetchone()["meta"])
    assert repo_meta["manages"] == ["notifications-service", "orders-service"]
    assert "gitlab-ci" in repo_meta["markers"] and "helm" in repo_meta["markers"]
    assert con.execute(
        "SELECT COUNT(*) c FROM claims WHERE service_id=?", (infra["id"],)
    ).fetchone()["c"] == 0
    infra_card = json.loads(con.execute(
        "SELECT fields FROM artifacts WHERE kind='service_card' AND service_id=?",
        (infra["id"],),
    ).fetchone()["fields"])
    assert infra_card["tier"] == "infra"

    # flows include the cross-service kafka flow
    flows = [r["name"] for r in con.execute("SELECT name FROM entities WHERE kind='flow'")]
    assert any("order-events" in f for f in flows), flows

    # multi-hop chain flows became flow entities carrying their hops
    chain_metas = [
        dbmod.uj(r["meta"]) for r in con.execute("SELECT meta FROM entities WHERE kind='flow'")
        if dbmod.uj(r["meta"]).get("chain")
    ]
    assert len(chain_metas) >= 2, "expected chain flow entities"
    by_len = {len(m["chain"]): m["chain"] for m in chain_metas}
    hops = by_len[3]
    assert [h["name"] for h in hops] == ["orders-service", "orders", "notifications-service"]
    assert hops[0]["frequency"] == "per request"
    assert hops[2]["frequency"] == "continuous consumer"
    hops = by_len[5]  # row inserted -> worker republishes -> consumer
    assert [h["kind"] for h in hops] == ["service", "table", "job", "topic", "service"]
    assert hops[2]["name"] == "republish_stuck_orders" and hops[2]["frequency"]

    # every flow entity carries structured steps with real names for the diagram
    known = {r["name"] for r in con.execute("SELECT name FROM entities")}
    known |= {r["name"] for r in con.execute("SELECT name FROM services")}
    for r in con.execute("SELECT meta FROM entities WHERE kind='flow'"):
        meta = dbmod.uj(r["meta"])
        assert meta.get("steps_structured"), meta
        for s in meta["steps_structured"]:
            assert set(s) == {"actor", "action", "target"}
            assert s["actor"] in known and s["target"] in known, s

    # the seeded question got a detailed, cited, claim-linked answer
    qrow = con.execute("SELECT * FROM questions").fetchone()
    assert qrow["source"] == "file" and qrow["status"] == "answered"
    assert "order-events" in qrow["answer"]
    assert "Evidence:" in qrow["answer"] and "Unknown:" in qrow["answer"]
    assert json.loads(qrow["claim_ids"])

    # verified stories and test cases, priorities set, coverage recorded
    stories = con.execute(
        "SELECT COUNT(*) c FROM artifacts WHERE kind='story' AND status='verified'").fetchone()["c"]
    assert stories >= 2
    tcs = con.execute(
        "SELECT fields FROM artifacts WHERE kind='test_case' AND status='verified'").fetchall()
    assert len(tcs) >= 2
    automated = [json.loads(r["fields"]).get("automated") for r in tcs]
    assert any(a in ("unit", "integration", "e2e", "partial") for a in automated)

    # precision gate: no vague expected results, nothing shipped flagged vague
    from zerokb.style import find_vague
    for r in tcs:
        f = json.loads(r["fields"])
        assert not find_vague(f.get("expected_result", "")), f
        assert not f.get("vague")

    # branch models produced pairwise combinations beyond the happy path
    combo_tcs = [r for r in tcs if json.loads(r["fields"]).get("combination") not in (None, "happy path")]
    assert combo_tcs, "expected branch-combination test cases"

    # bug funnel: k_bug=2 votes each — race + contract mismatch survive as bugs
    bugs = con.execute(
        "SELECT title, fields FROM artifacts WHERE kind='bug' AND status='verified'").fetchall()
    assert bugs, "expected funnel-surviving bug reports"
    all_bugs_text = " ".join(r["title"] + r["fields"] for r in bugs)
    assert "order_id" in all_bugs_text or "atomic" in all_bugs_text
    for r in bugs:
        f = json.loads(r["fields"])
        assert f.get("how_to_trigger_it"), "every bug must carry a concrete trigger"

    # test repo: mined for scenarios (claims are system-level, not repo-level),
    # never enters the phase machine, invisible as a service
    trepo = con.execute("SELECT * FROM services WHERE name='e2e-tests'").fetchone()
    assert trepo["kind"] == "testrepo" and trepo["phase"] == "mapped"
    assert con.execute(
        "SELECT COUNT(*) c FROM claims WHERE service_id=?", (trepo["id"],)
    ).fetchone()["c"] == 0
    mined = con.execute(
        "SELECT COUNT(*) c FROM tasks WHERE service_id=? AND type='tests_as_source' AND status='done'",
        (trepo["id"],),
    ).fetchone()["c"]
    assert mined >= 1
    assert con.execute(
        "SELECT COUNT(*) c FROM artifacts WHERE service_id=?", (trepo["id"],)
    ).fetchone()["c"] == 0

    # inbound boundary got a business interpretation (labeled assumed) ...
    iam = dbmod.uj(con.execute(
        "SELECT meta FROM entities WHERE kind='topic' AND name='iam-user-registered'"
    ).fetchone()["meta"])
    assert iam.get("interpretation") == "A user registers a new account"
    assert iam.get("interpretation_source") in ("assumed", "docs")
    # ... and the story for that flow STARTS from the business action,
    # not from the raw kafka message
    iam_story = next(
        json.loads(r["fields"]) for r in con.execute(
            "SELECT fields FROM artifacts WHERE kind='story'")
        if "iam-user-registered" in json.loads(r["fields"]).get("flow", "")
    )
    first = iam_story["main_steps"][0].lower()
    assert first.startswith("a user registers"), first
    assert "iam-user-registered" in first          # technical trigger still named
    assert "(assumed)" in iam_story["main_steps"][0]

    # status report works
    s = gather_status(con)
    assert s["open_tasks"] == 0
    assert s["claims"]["confirmed"] > 10


def test_feedback_loop(pipeline):
    """Operator feedback regenerates the card via the queue and sticks."""
    from zerokb import feedback as fb

    cfg, orch, fake = pipeline
    orch.run(max_hours=0.2)
    con = orch.con
    svc = con.execute("SELECT id FROM services WHERE name='orders-service'").fetchone()
    fid = fb.add(con, svc["id"], "Do not mention the orders table.")
    con.commit()

    orch.run(max_hours=0.2)
    assert con.execute(
        "SELECT status FROM feedback WHERE id=?", (fid,)
    ).fetchone()["status"] == "applied"
    t = con.execute(
        "SELECT status FROM tasks WHERE type='service_card' AND payload LIKE '%feedback_id%'"
    ).fetchone()
    assert t and t["status"] == "done"

    # on-the-fly path (the web UI uses this when the LLM is reachable)
    fb.add(con, svc["id"], "Shorter opening please.")
    assert fb.apply_now(cfg, con, svc["id"], client=fake) is True
    assert con.execute(
        "SELECT COUNT(*) c FROM feedback WHERE service_id=? AND status='open'", (svc["id"],)
    ).fetchone()["c"] == 0
    # dismissed feedback stops being sent to the writer
    fb.dismiss(con, fid)
    assert all(
        r["id"] != fid for r in fb.active_for_service(con, svc["id"])
    )


def test_canary_is_caught(pipeline):
    cfg, orch, fake = pipeline
    import random

    from zerokb import claims as claims_mod
    from zerokb.tasks import queue as q
    from zerokb.tasks.handlers import HANDLERS

    con = orch.con
    svc = con.execute("SELECT id FROM services WHERE kind='internal' LIMIT 1").fetchone()
    cid = claims_mod.make_canary(con, svc["id"], random.Random(1))
    assert cid is not None
    q.enqueue(con, "verify_claim", "judge", svc["id"], {"claim_id": cid, "vote_index": 0}, 10)
    task = q.lease_next(con, "judge")
    result = HANDLERS["verify_claim"](orch.ctx, task)
    assert result["verdict"] == "refute"
    caught, total = claims_mod.canary_stats(con, 20)
    assert (caught, total) == (1, 1)
    # canary never becomes knowledge
    status = con.execute("SELECT status FROM claims WHERE id=?", (cid,)).fetchone()["status"]
    assert status == "rejected"


def test_pairwise_generator():
    from zerokb.testdesign import pairwise

    factors = {"a": ["1", "2", "3"], "b": ["x", "y"], "c": ["p", "q"]}
    cases = pairwise(factors)
    # every pair covered
    for f1, f2 in (("a", "b"), ("a", "c"), ("b", "c")):
        for l1 in factors[f1]:
            for l2 in factors[f2]:
                assert any(c[f1] == l1 and c[f2] == l2 for c in cases), (f1, l1, f2, l2)
    # and it is smaller than the full cartesian when levels grow
    big = {"a": [str(i) for i in range(4)], "b": [str(i) for i in range(4)],
           "c": [str(i) for i in range(4)], "d": [str(i) for i in range(4)]}
    big_cases = pairwise(big, max_cases=40)
    assert len(big_cases) < 4 ** 4


def test_adversarial_pipeline_survives_and_records_conflicts(workspace, monkeypatch):
    """Bad citations, a transient LLM error, and disagreeing verifiers must not
    fail tasks or strand claims — conflicts become first-class, reviewed output."""
    from .fakellm import AdversarialClient

    cfg = Config(
        workspace_dir=workspace,
        repos_dir=FIXTURES,
        verification=VerificationConfig(k_low=2, k_high=1, k_bug=2, canary_rate=0.0),
        discovery=DiscoveryConfig(test_repos=["e2e-tests"]),
    )
    run_map(cfg, skip_embeddings=True)
    orch = Orchestrator(cfg)
    fake = AdversarialClient(cfg.models, bad_citation_first=True, llm_error_first=True,
                             conflict_on="publishes an event on change")
    orch.client = fake
    orch.ctx.client = fake
    monkeypatch.setattr("zerokb.tasks.orchestrator.time.sleep", lambda s: None)
    orch.run(max_hours=0.2)
    con = orch.con

    failed = con.execute("SELECT type, error FROM tasks WHERE status='failed'").fetchall()
    assert not failed, [(r["type"], r["error"]) for r in failed]

    # (a) the hallucinated quote was rejected by the validator, never stored
    assert con.execute("SELECT COUNT(*) c FROM citations WHERE valid=0").fetchone()["c"] == 0
    assert con.execute(
        "SELECT COUNT(*) c FROM events WHERE kind='claim_rejected'").fetchone()["c"] >= 1

    # (b) the transient LLM error was retried and the task finished
    assert con.execute(
        "SELECT COUNT(*) c FROM tasks WHERE attempts > 1 AND status='done'"
    ).fetchone()["c"] >= 1

    # (d) disagreeing verifiers -> conflicts table + judge review, all settled
    assert con.execute("SELECT COUNT(*) c FROM conflicts").fetchone()["c"] >= 1
    reviews = con.execute(
        "SELECT status FROM tasks WHERE type='conflict_review'").fetchall()
    assert reviews and all(r["status"] == "done" for r in reviews)
    claims = {r["status"]: r["c"] for r in con.execute(
        "SELECT status, COUNT(*) c FROM claims WHERE is_canary=0 GROUP BY status")}
    assert claims.get("conflicting", 0) == 0
    assert claims.get("unverified", 0) == 0


def test_stale_claim_cascades_to_artifact_and_reverifies(pipeline):
    """A code change (claim goes stale) pulls the artifact out of 'verified'
    until a fresh round of votes confirms it again."""
    cfg, orch, fake = pipeline
    orch.run(max_hours=0.2)
    con = orch.con
    a = con.execute(
        "SELECT * FROM artifacts WHERE kind='story' AND status='verified' LIMIT 1"
    ).fetchone()
    cid = json.loads(a["claim_ids"])[0]
    con.execute("UPDATE claims SET status='stale' WHERE id=?", (cid,))
    con.commit()

    orch.run(max_hours=0.2)
    claim = con.execute("SELECT status, round FROM claims WHERE id=?", (cid,)).fetchone()
    assert claim["status"] == "confirmed" and claim["round"] == 1
    assert con.execute(
        "SELECT status FROM artifacts WHERE id=?", (a["id"],)
    ).fetchone()["status"] == "verified"
    # it went through draft in between — the cascade was real, not a no-op
    assert con.execute(
        "SELECT COUNT(*) c FROM events WHERE kind='artifact_redrafted'"
    ).fetchone()["c"] >= 1
    # the re-verification used fresh vote tasks (round in payload beats uq_tasks)
    assert con.execute(
        "SELECT COUNT(*) c FROM tasks WHERE type='story_verify' AND payload LIKE '%\"round\"%'"
    ).fetchone()["c"] >= 1


def test_canary_pause_recovers_and_never_lies_about_convergence(pipeline, capsys):
    """A poisoned canary window pauses verification but keeps injecting
    canaries, so a healthy verifier recovers the catch-rate and the run
    still converges — no self-latching pause, no false 'converged'."""
    cfg, orch, fake = pipeline
    con = orch.con
    for _ in range(20):
        dbmod.log_event(con, "canary_result", claim_id=0, caught=False)
    con.commit()

    orch.run(max_hours=0.2)
    out = capsys.readouterr().out
    assert "verification paused" in out
    # the fake verifier catches the injected canaries -> rate recovers -> converges
    assert "all phases converged" in out
    assert con.execute(
        "SELECT COUNT(*) c FROM claims WHERE is_canary=1").fetchone()["c"] >= 16
    assert con.execute(
        "SELECT COUNT(*) c FROM claims WHERE status='unverified' AND is_canary=0"
    ).fetchone()["c"] == 0


def test_chain_detection_deterministic(pipeline):
    """Chain detection is pure graph-walking: no LLM, stable output, stable keys."""
    from zerokb.tasks.chains import detect_chains

    cfg, orch, fake = pipeline
    chains = detect_chains(orch.con)
    by_len = {len(c["hops"]): c["hops"] for c in chains}
    assert set(by_len) == {3, 5}, chains

    # direct DB handoff: orders-service writes orders, notifications reads it
    hops = by_len[3]
    assert [(h["kind"], h["name"]) for h in hops] == [
        ("service", "orders-service"), ("table", "orders"),
        ("service", "notifications-service")]
    # writer acts per request (it has routes); reader is a continuous consumer
    assert hops[0]["frequency"] == "per request" and hops[0]["via_edge"] == ""
    assert hops[1]["via_edge"] == "writes"
    assert hops[2]["via_edge"] == "reads"
    assert hops[2]["frequency"] == "continuous consumer"

    # the full user scenario: row inserted -> worker picks it up on a schedule
    # -> republishes -> another service consumes
    hops = by_len[5]
    assert [(h["kind"], h["name"]) for h in hops] == [
        ("service", "orders-service"), ("table", "orders"),
        ("job", "republish_stuck_orders"), ("topic", "order-events"),
        ("service", "notifications-service")]
    assert hops[2]["service"] == "orders-service"  # same-service worker allowed
    assert hops[2]["via_edge"] == "reads"
    assert hops[2]["frequency"]  # job schedule (or 'scheduled job' fallback)
    assert hops[3]["via_edge"] == "produces"
    assert hops[4]["via_edge"] == "consumes"

    assert detect_chains(orch.con) == chains  # deterministic, keys included


def test_vague_test_case_bounced_then_fixed(workspace, monkeypatch):
    """A writer that answers 'observe the expected result' gets the complaint
    and must retry; the precise retry ships, the vague one never does."""
    from .fakellm import AdversarialClient

    cfg = Config(
        workspace_dir=workspace,
        repos_dir=FIXTURES,
        verification=VerificationConfig(k_low=1, k_high=1, k_bug=2, canary_rate=0.0),
        discovery=DiscoveryConfig(test_repos=["e2e-tests"]),
    )
    run_map(cfg, skip_embeddings=True)
    orch = Orchestrator(cfg)
    fake = AdversarialClient(cfg.models, vague_first=True)
    orch.client = fake
    orch.ctx.client = fake
    monkeypatch.setattr("zerokb.tasks.orchestrator.time.sleep", lambda s: None)
    orch.run(max_hours=0.2)
    con = orch.con

    assert not con.execute("SELECT 1 FROM tasks WHERE status='failed'").fetchall()
    assert con.execute(
        "SELECT COUNT(*) c FROM events WHERE kind='vague_bounced'").fetchone()["c"] >= 1
    from zerokb.style import find_vague
    for r in con.execute("SELECT fields FROM artifacts WHERE kind='test_case'").fetchall():
        f = json.loads(r["fields"])
        assert not find_vague(f.get("expected_result", "")), f
        assert not f.get("vague")


def test_question_reopens_when_cited_claim_changes(pipeline):
    """PLAN §11: an answer citing a claim that goes stale/refuted is no longer
    trustworthy — the question flips back to 'open' for a fresh pass."""
    from zerokb import claims as claims_mod

    cfg, orch, fake = pipeline
    orch.run(max_hours=0.2)
    con = orch.con
    qrow = con.execute("SELECT * FROM questions WHERE status='answered'").fetchone()
    assert qrow is not None
    cid = json.loads(qrow["claim_ids"])[0]
    claims_mod.cascade_claim_change(con, cid, "stale")
    assert con.execute(
        "SELECT status FROM questions WHERE id=?", (qrow["id"],)
    ).fetchone()["status"] == "open"
    assert con.execute(
        "SELECT COUNT(*) c FROM events WHERE kind='question_reopened'"
    ).fetchone()["c"] == 1


def test_dedup_gate(workspace):
    import numpy as np

    from zerokb.dedup import is_duplicate

    con = dbmod.connect(workspace / "kb.sqlite")
    con.execute(
        "INSERT INTO artifacts(kind, ref, title, fields, status) VALUES"
        "('story','US-x-001','Pay for an order', ?, 'verified')",
        (json.dumps({"main_steps": ["Customer starts payment", "System charges the card",
                                    "Order becomes paid"]}),),
    )
    dup, reason = is_duplicate(
        con, "story", "Pay for an order",
        {"main_steps": ["Customer starts payment", "System charges the card", "Order becomes paid"]},
    )
    assert dup and "US-x-001" in reason
    dup, _ = is_duplicate(
        con, "story", "Cancel a shipment",
        {"main_steps": ["Operator opens the shipment", "Operator cancels it",
                        "Customer gets a refund notice"]},
    )
    assert not dup
    con.close()
