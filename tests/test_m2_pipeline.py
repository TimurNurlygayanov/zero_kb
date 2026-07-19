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

    # service cards
    cards = con.execute(
        "SELECT COUNT(*) c FROM artifacts WHERE kind='service_card'").fetchone()["c"]
    assert cards == 2

    # flows include the cross-service kafka flow
    flows = [r["name"] for r in con.execute("SELECT name FROM entities WHERE kind='flow'")]
    assert any("order-events" in f for f in flows), flows

    # verified stories and test cases, priorities set, coverage recorded
    stories = con.execute(
        "SELECT COUNT(*) c FROM artifacts WHERE kind='story' AND status='verified'").fetchone()["c"]
    assert stories >= 2
    tcs = con.execute(
        "SELECT fields FROM artifacts WHERE kind='test_case' AND status='verified'").fetchall()
    assert len(tcs) >= 2
    automated = [json.loads(r["fields"]).get("automated") for r in tcs]
    assert any(a in ("unit", "integration", "e2e", "partial") for a in automated)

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
