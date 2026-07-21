"""`zerokb eval`: run the pipeline on the bundled fixture with the REAL models
and score the result against fixtures/shopdemo/golden.yaml.

Use this after editing prompts — it tells you whether the pipeline still finds
the planted facts and bugs, instead of judging prompt changes by feel.
"""

from __future__ import annotations

from pathlib import Path

import yaml

from .config import Config
from . import db as dbmod
from .mapper.run import run_map
from .sandbox import set_allowed_roots
from .tasks.orchestrator import Orchestrator

FIXTURE = Path(__file__).resolve().parent.parent / "fixtures" / "shopdemo"


def run_eval(cfg: Config, budget_hours: float = 2.0) -> int:
    golden = yaml.safe_load((FIXTURE / "golden.yaml").read_text(encoding="utf-8"))["expect"]
    ws = cfg.workspace_dir / "eval"
    set_allowed_roots(cfg.workspace_dir)
    eval_cfg = cfg.model_copy(update={"workspace_dir": ws, "repos_dir": FIXTURE})
    if eval_cfg.db_path.exists():
        eval_cfg.db_path.unlink()

    print(f"eval: mapping fixture from {FIXTURE}")
    run_map(eval_cfg)
    print(f"eval: running pipeline (budget {budget_hours}h) — this uses the real models")
    Orchestrator(eval_cfg).run(max_hours=budget_hours)

    con = dbmod.connect(eval_cfg.db_path, create=False)
    checks: list[tuple[str, bool, str]] = []

    phases = {r["name"]: r["phase"] for r in con.execute(
        "SELECT name, phase FROM services WHERE kind='internal'")}
    for svc in golden.get("phases_done", []):
        checks.append((f"service {svc} reaches done", phases.get(svc) == "done",
                       f"phase={phases.get(svc)}"))

    flows = [r["name"].lower() for r in con.execute("SELECT name FROM entities WHERE kind='flow'")]
    wanted = [w.lower() for w in golden.get("flows_contain_any", [])]
    checks.append(("expected flow found", any(any(w in f for f in flows) for w in wanted),
                   f"flows={flows}"))

    confirmed = con.execute(
        "SELECT COUNT(*) c FROM claims WHERE status='confirmed' AND is_canary=0").fetchone()["c"]
    checks.append((f"confirmed claims >= {golden['min_confirmed_claims']}",
                   confirmed >= golden["min_confirmed_claims"], f"got {confirmed}"))

    for kind, key in (("story", "min_stories"), ("test_case", "min_test_cases")):
        n = con.execute(
            "SELECT COUNT(*) c FROM artifacts WHERE kind=? AND status='verified'", (kind,)
        ).fetchone()["c"]
        checks.append((f"verified {kind}s >= {golden[key]}", n >= golden[key], f"got {n}"))

    claims_text = [
        (r["text"] or "").lower()
        for r in con.execute(
            "SELECT text FROM claims WHERE status='confirmed' AND is_canary=0")
    ]
    for want in golden.get("claims_contain_all", []):
        w = want.lower()
        checks.append((f"confirmed claim mentions '{want}'",
                       any(w in t for t in claims_text), f"{len(claims_text)} claims scanned"))

    bug_rows = [
        ((r["title"] or "") + " " + (r["fields"] or "")).lower()
        for r in con.execute("SELECT title, fields FROM artifacts WHERE kind='bug'")
    ]
    for spec in golden.get("bugs_expected", []):
        hit = any(
            all(k.lower() in b for k in spec.get("all", []))
            and (not spec.get("any") or any(k.lower() in b for k in spec["any"]))
            for b in bug_rows
        )
        checks.append((f"planted bug found: {spec['name']}", hit, f"{len(bug_rows)} bugs"))
    if "max_bugs" in golden:
        checks.append((f"bug count <= {golden['max_bugs']} (funnel precision)",
                       len(bug_rows) <= golden["max_bugs"], f"got {len(bug_rows)}"))

    for kind, key in (("story", "max_stories"), ("test_case", "max_test_cases")):
        if key in golden:
            n = con.execute(
                "SELECT COUNT(*) c FROM artifacts WHERE kind=? AND status='verified'", (kind,)
            ).fetchone()["c"]
            checks.append((f"verified {kind}s <= {golden[key]} (dedup precision)",
                           n <= golden[key], f"got {n}"))

    rendered = claims_text + [
        ((r["title"] or "") + " " + (r["fields"] or "")).lower()
        for r in con.execute("SELECT title, fields FROM artifacts WHERE status='verified'")
    ]
    for phrase in golden.get("forbidden_phrases", []):
        p = phrase.lower()
        offenders = [t[:80] for t in rendered if p in t]
        checks.append((f"forbidden phrase absent: '{phrase}'", not offenders,
                       offenders[0] if offenders else "clean"))

    total_cit = con.execute("SELECT COUNT(*) c FROM citations").fetchone()["c"]
    rejected = con.execute(
        "SELECT COUNT(*) c FROM events WHERE kind='claim_rejected'").fetchone()["c"]
    ratio = rejected / max(1, total_cit + rejected)
    checks.append((f"citation rejection ratio <= {golden['max_invalid_citations_ratio']}",
                   ratio <= golden["max_invalid_citations_ratio"], f"got {ratio:.2f}"))

    if "min_canary_catch_rate" in golden:
        canaries = con.execute(
            "SELECT COUNT(*) c FROM claims WHERE is_canary=1 AND status!='unverified'"
        ).fetchone()["c"]
        caught = con.execute(
            "SELECT COUNT(*) c FROM claims WHERE is_canary=1 AND status='refuted'"
        ).fetchone()["c"]
        rate = caught / canaries if canaries else 1.0
        checks.append((f"canary catch rate >= {golden['min_canary_catch_rate']}",
                       rate >= golden["min_canary_catch_rate"],
                       f"caught {caught}/{canaries}"))
    con.close()

    print("\n=== eval results ===")
    passed = 0
    for name, ok, detail in checks:
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}  ({detail})")
        passed += ok
    print(f"score: {passed}/{len(checks)}")
    return 0 if passed == len(checks) else 1
