"""The long loop: seed tasks per phase, execute by role batches, advance phases.

Per-service phase machine (services progress independently, priority first):
  mapped -> semantics -> card -> flows -> stories -> tests -> bugs -> done

Cross-service work (topic flows, contract checks) is seeded per topic as soon as
every service touching that topic has passed 'semantics'. Verification tasks are
seeded continuously for any unverified claim; canaries are injected at a
configured rate and pause verification if the catch-rate drops.
"""

from __future__ import annotations

import random
import time

from .. import claims as claims_mod
from ..config import Config
from .. import db as dbmod
from ..db import j, log_event, now, uj
from ..llm.client import LLMError, OllamaClient
from . import queue as q
from .context import Ctx
from .handlers import HANDLERS

PHASES = ["mapped", "semantics", "card", "flows", "stories", "tests", "bugs", "done"]

VERIFY_TYPES = {"verify_claim", "story_verify", "bug_confirm"}


class Orchestrator:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.con = dbmod.connect(cfg.db_path)
        self.client = OllamaClient(cfg.models)
        self.ctx = Ctx(cfg, self.con, self.client)
        self.rng = random.Random(42)
        self.verification_paused = False

    # ---------------------------------------------------------------- seeding

    def seed(self) -> None:
        self._reset_stale_claims()
        for svc in self.con.execute(
            "SELECT * FROM services WHERE kind='internal' AND status='active' "
            "ORDER BY score DESC"
        ).fetchall():
            self._seed_service(svc)
        self._seed_test_repos()
        self._seed_topics()
        self._seed_verification()
        self._materialize_bugs()

    def _seed_test_repos(self) -> None:
        """Test repos (e.g. a separate e2e suite) get scenario mining and serve
        as coverage evidence — but no phases, no cards, no bug hunting."""
        for svc in self.con.execute(
            "SELECT * FROM services WHERE kind='testrepo' AND status='active'"
        ).fetchall():
            for e in self.con.execute(
                "SELECT id, score FROM entities WHERE service_id=? AND kind='test_file' "
                "AND status='active'", (svc["id"],),
            ).fetchall():
                q.enqueue(self.con, "tests_as_source", "extractor", svc["id"],
                          {"entity_id": e["id"]}, svc["score"] + e["score"] + 1)

    def _materialize_bugs(self) -> None:
        """Confirmed suspicions (funnel survivors) become bug-report artifacts."""
        from .. import artifacts as art

        from ..dedup import is_duplicate

        for c in self.con.execute(
            "SELECT * FROM claims WHERE type='suspicion' AND status='confirmed' "
            "AND is_canary=0 AND data NOT LIKE '%artifact_id%'"
        ).fetchall():
            data = uj(c["data"])
            dup, reason = is_duplicate(
                self.con, "bug", c["text"],
                {"steps": [data.get("trigger", "")]},
            )
            if dup:
                data["artifact_id"] = "deduped"
                self.con.execute("UPDATE claims SET data=? WHERE id=?", (j(data), c["id"]))
                log_event(self.con, "bug_deduped", claim_id=c["id"], reason=reason)
                continue
            fields = {
                "severity": data.get("severity", "medium"),
                "service_s": self.ctx.service_name(c["service_id"]),
                "flow": data.get("flow"),
                "what_is_wrong": c["text"],
                "how_to_trigger_it": data.get("trigger", ""),
                "expected": data.get("expected", ""),
                "actual": data.get("actual", ""),
                "category": data.get("category", "other"),
            }
            aid, ref = art.create_artifact(
                self.con, kind="bug", service_id=c["service_id"],
                service_name=None, flow_entity_id=None,
                priority=fields["severity"], title=c["text"][:80],
                fields=fields, claim_ids=[c["id"]], status="verified",
            )
            data["artifact_id"] = aid
            self.con.execute("UPDATE claims SET data=? WHERE id=?", (j(data), c["id"]))
            log_event(self.con, "bug_reported", ref=ref, severity=fields["severity"])

    def _reset_stale_claims(self) -> None:
        for c in self.con.execute("SELECT id FROM claims WHERE status='stale'").fetchall():
            self.con.execute("DELETE FROM votes WHERE claim_id=?", (c["id"],))
            self.con.execute(
                "UPDATE claims SET status='unverified', updated_at=? WHERE id=?",
                (now(), c["id"]),
            )

    def _phase_idx(self, svc) -> int:
        return PHASES.index(svc["phase"]) if svc["phase"] in PHASES else 0

    def _advance(self, svc, to_phase: str) -> None:
        self.con.execute(
            "UPDATE services SET phase=?, updated_at=? WHERE id=?", (to_phase, now(), svc["id"])
        )
        log_event(self.con, "phase_change", service=svc["name"], phase=to_phase)
        print(f"[phase] {svc['name']} -> {to_phase}")

    def _service_settled(self, service_id: int) -> bool:
        """No open non-verify tasks and no unverified claims for this service."""
        open_tasks = self.con.execute(
            "SELECT COUNT(*) c FROM tasks WHERE service_id=? AND status IN ('pending','leased')",
            (service_id,),
        ).fetchone()["c"]
        unverified = self.con.execute(
            "SELECT COUNT(*) c FROM claims WHERE service_id=? AND status='unverified' AND is_canary=0",
            (service_id,),
        ).fetchone()["c"]
        return open_tasks == 0 and unverified == 0

    def _seed_service(self, svc) -> None:
        sid, phase = svc["id"], svc["phase"]
        base_prio = svc["score"]

        if phase == "mapped":
            n = 0
            for e in self.con.execute(
                "SELECT id, kind, score FROM entities WHERE service_id=? AND status='active' "
                "AND kind IN ('module','route','topic','table','job','test_file') "
                "ORDER BY score DESC LIMIT ?",
                (sid, self.cfg.budgets.max_tasks_per_phase),
            ).fetchall():
                if e["kind"] == "module":
                    q.enqueue(self.con, "module_summary", "extractor", sid,
                              {"entity_id": e["id"]}, base_prio + e["score"])
                elif e["kind"] == "test_file":
                    q.enqueue(self.con, "tests_as_source", "extractor", sid,
                              {"entity_id": e["id"]}, base_prio + e["score"])
                else:
                    q.enqueue(self.con, "entity_semantics", "extractor", sid,
                              {"entity_id": e["id"]}, base_prio + e["score"])
                n += 1
            for e in self.con.execute(
                "SELECT id FROM entities WHERE service_id=? AND kind='kafka_dynamic' AND status='active'",
                (sid,),
            ).fetchall():
                q.enqueue(self.con, "topic_resolve", "extractor", sid,
                          {"entity_id": e["id"]}, base_prio + 1)
            self._advance(svc, "semantics")

        elif phase == "semantics":
            if self._service_settled(sid):
                q.enqueue(self.con, "service_card", "writer", sid, {}, base_prio + 5)
                self._advance(svc, "card")

        elif phase == "card":
            has_card = self.con.execute(
                "SELECT COUNT(*) c FROM artifacts WHERE kind='service_card' AND service_id=?",
                (sid,),
            ).fetchone()["c"]
            if has_card and self._service_settled(sid):
                # route-level flows for this service's top entry points
                for e in self.con.execute(
                    "SELECT id, score FROM entities WHERE service_id=? AND kind='route' "
                    "AND status='active' ORDER BY score DESC LIMIT 10", (sid,),
                ).fetchall():
                    q.enqueue(self.con, "flow", "extractor", sid,
                              {"entity_id": e["id"]}, base_prio + e["score"])
                self._advance(svc, "flows")

        elif phase == "flows":
            if self._service_settled(sid) and self._global_flows_settled():
                for f in self._flows_for_service(svc["name"]):
                    q.enqueue(self.con, "user_story", "writer", sid,
                              {"flow_entity_id": f["id"]}, base_prio + f["score"])
                self._advance(svc, "stories")

        elif phase == "stories":
            if self._service_settled(sid):
                for f in self._flows_for_service(svc["name"]):
                    q.enqueue(self.con, "branch_model", "extractor", sid,
                              {"flow_entity_id": f["id"]}, base_prio + f["score"])
                for a in self.con.execute(
                    "SELECT id, flow_entity_id FROM artifacts WHERE kind='story' "
                    "AND service_id=? AND status='verified'", (sid,),
                ).fetchall():
                    q.enqueue(self.con, "test_case", "writer", sid,
                              {"story_artifact_id": a["id"], "combination": "happy path"},
                              base_prio + 2)
                self._advance(svc, "tests")

        elif phase == "tests":
            # branch combinations become extra test cases once branch models exist
            for a in self.con.execute(
                "SELECT a.id, a.flow_entity_id FROM artifacts a WHERE a.kind='story' "
                "AND a.service_id=? AND a.status='verified'", (sid,),
            ).fetchall():
                flow = self.ctx.entity(a["flow_entity_id"]) if a["flow_entity_id"] else None
                combos = (uj(flow["meta"]).get("combinations", []) if flow else [])[:8]
                for combo in combos:
                    q.enqueue(self.con, "test_case", "writer", sid,
                              {"story_artifact_id": a["id"], "combination": combo},
                              base_prio + 1)
            for a in self.con.execute(
                "SELECT id FROM artifacts WHERE kind='test_case' AND service_id=? "
                "AND status='verified' AND fields NOT LIKE '%\"automated_checked\"%'",
                (sid,),
            ).fetchall():
                q.enqueue(self.con, "coverage_map", "judge", sid, {"artifact_id": a["id"]},
                          base_prio)
            if self._service_settled(sid):
                for s in range(3):  # three slices of the service, best-scored first
                    q.enqueue(self.con, "bug_hunt", "judge", sid, {"slice": s}, base_prio + 3)
                self._advance(svc, "bugs")

        elif phase == "bugs":
            if self._service_settled(sid):
                for a in self.con.execute(
                    "SELECT id FROM artifacts WHERE service_id=? AND kind IN ('story','test_case') "
                    "AND status='verified' AND flow_entity_id IS NULL", (sid,),
                ).fetchall():
                    q.enqueue(self.con, "categorize", "judge", sid, {"artifact_id": a["id"]},
                              base_prio)
                self._advance(svc, "done")

    def _global_flows_settled(self) -> bool:
        """Cross-service flow work (service_id NULL) done and flow claims settled."""
        open_global = self.con.execute(
            "SELECT COUNT(*) c FROM tasks WHERE service_id IS NULL "
            "AND type IN ('flow','contract_check','verify_claim') AND status IN ('pending','leased')"
        ).fetchone()["c"]
        unverified_flows = self.con.execute(
            "SELECT COUNT(*) c FROM claims WHERE type='flow' AND status='unverified'"
        ).fetchone()["c"]
        return open_global == 0 and unverified_flows == 0

    def _flows_for_service(self, service_name: str):
        return [
            f for f in self.con.execute(
                "SELECT * FROM entities WHERE kind='flow' AND status='active' ORDER BY score DESC"
            ).fetchall()
            if service_name in uj(f["meta"]).get("services", [])
        ]

    def _seed_topics(self) -> None:
        """Topic flows + contract checks once every touching service passed semantics.
        Inbound boundaries get a business interpretation first (high priority) so
        story/test writers already have it."""
        for topic in self.con.execute(
            "SELECT * FROM entities WHERE kind='topic' AND status='active'"
        ).fetchall():
            meta = uj(topic["meta"])
            if meta.get("boundary") == "inbound" and not meta.get("interpretation"):
                q.enqueue(self.con, "boundary_interpret", "extractor", None,
                          {"entity_id": topic["id"]}, topic["score"] + 8)
            names = set(meta.get("producers", []) + meta.get("consumers", []))
            if not names:
                continue
            ready = True
            for n in names:
                svc = self.con.execute("SELECT phase FROM services WHERE name=?", (n,)).fetchone()
                if svc is None or PHASES.index(svc["phase"]) < PHASES.index("card"):
                    ready = False
            if not ready:
                continue
            q.enqueue(self.con, "flow", "extractor", None,
                      {"entity_id": topic["id"]}, topic["score"] + 2)
            if meta.get("producers") and meta.get("consumers"):
                q.enqueue(self.con, "contract_check", "judge", None,
                          {"entity_id": topic["id"]}, topic["score"] + 2)

    def _seed_verification(self) -> None:
        healthy, rate = self._canary_check()
        if not healthy:
            if not self.verification_paused:
                print(f"[warning] canary catch-rate {rate:.0%} below threshold — "
                      "verification paused; tune prompts/verify_claim.md and restart")
                log_event(self.con, "verification_paused", rate=rate)
                self.verification_paused = True
            return
        self.verification_paused = False

        vc = self.cfg.verification
        for c in self.con.execute(
            "SELECT id, type, stakes, service_id FROM claims "
            "WHERE status='unverified' ORDER BY id LIMIT 500"
        ).fetchall():
            need = claims_mod.votes_needed(self.con, c["id"], vc)
            task_type = "bug_confirm" if c["type"] == "suspicion" else "verify_claim"
            for i in range(need):
                q.enqueue(self.con, task_type, "judge", c["service_id"],
                          {"claim_id": c["id"], "vote_index": i}, priority=10)
        for a in self.con.execute(
            "SELECT id, service_id, claim_ids FROM artifacts "
            "WHERE kind IN ('story','test_case') AND status='draft'"
        ).fetchall():
            import json as _json
            for cid in _json.loads(a["claim_ids"] or "[]"):
                need = claims_mod.votes_needed(self.con, cid, vc)
                for i in range(need):
                    q.enqueue(self.con, "story_verify", "judge", a["service_id"],
                              {"artifact_id": a["id"], "vote_index": i}, priority=9)
        # canary injection
        if self.rng.random() < vc.canary_rate:
            svc = self.con.execute(
                "SELECT id FROM services WHERE kind='internal' AND status='active' "
                "ORDER BY RANDOM() LIMIT 1"
            ).fetchone()
            if svc:
                cid = claims_mod.make_canary(self.con, svc["id"], self.rng)
                if cid:
                    q.enqueue(self.con, "verify_claim", "judge", svc["id"],
                              {"claim_id": cid, "vote_index": 0}, priority=10)

    def _canary_check(self) -> tuple[bool, float]:
        vc = self.cfg.verification
        caught, total = claims_mod.canary_stats(self.con, vc.canary_window)
        if total < 5:
            return True, 1.0
        rate = caught / total
        return rate >= vc.canary_min_catch_rate, rate

    # ---------------------------------------------------------------- run loop

    def run(self, max_hours: float | None = None) -> None:
        self.client.wait_healthy()
        deadline = time.time() + max_hours * 3600 if max_hours else None
        print("orchestrator running — Ctrl-C to stop (state is saved)")
        current_role: str | None = None
        role_since = 0.0
        idle_rounds = 0

        while True:
            if deadline and time.time() > deadline:
                print("time budget reached — stopping")
                break
            self.seed()
            self.con.commit()

            roles = q.pending_roles(self.con)
            if not roles:
                idle_rounds += 1
                if idle_rounds >= 3:
                    print("no more work — all phases converged")
                    break
                time.sleep(2)
                continue
            idle_rounds = 0

            # role batching: stick with current role while it has work
            min_batch = self.cfg.models.min_role_batch_seconds
            available = dict(roles)
            if current_role not in available or (
                time.time() - role_since > min_batch
                and roles[0][0] != current_role
            ):
                current_role = roles[0][0]
                role_since = time.time()

            task = q.lease_next(self.con, current_role)
            if task is None:
                current_role = None
                continue
            self._execute(task)
            self.con.commit()

    def _execute(self, task) -> None:
        handler = HANDLERS.get(task["type"])
        if handler is None:
            q.fail(self.con, task["id"], f"unknown task type {task['type']}",
                   self.cfg.budgets.max_attempts_per_task)
            return
        t0 = time.time()
        try:
            result = handler(self.ctx, task)
            q.complete(self.con, task["id"], result)
            log_event(self.con, "task_done", type=task["type"], role=task["role"],
                      seconds=round(time.time() - t0, 1))
            brief = {k: v for k, v in (result or {}).items() if k != "skipped"}
            print(f"[done] #{task['id']} {task['type']} "
                  f"({self.ctx.service_name(task['service_id'])}) {brief} "
                  f"{time.time() - t0:.0f}s")
        except LLMError as e:
            if not self.client.ping():
                print("[watchdog] Ollama unreachable — waiting for it to come back...")
                try:
                    self.client.wait_healthy(attempts=60, delay=5)
                except LLMError:
                    print("[watchdog] Ollama did not recover — stopping (state saved)")
                    raise SystemExit(1)
            q.fail(self.con, task["id"], str(e), self.cfg.budgets.max_attempts_per_task)
            print(f"[retry] #{task['id']} {task['type']}: {e}")
        except Exception as e:  # noqa: BLE001 — a bad task must not kill a multi-day run
            q.fail(self.con, task["id"], f"{type(e).__name__}: {e}",
                   self.cfg.budgets.max_attempts_per_task)
            print(f"[error] #{task['id']} {task['type']}: {type(e).__name__}: {e}")
