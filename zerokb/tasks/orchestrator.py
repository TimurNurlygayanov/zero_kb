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
import re
import time

import yaml

from .. import claims as claims_mod
from .. import feedback as fb
from ..config import Config
from .. import db as dbmod
from ..db import j, log_event, now, uj
from ..llm.client import LLMError, OllamaClient
from . import queue as q
from .chains import detect_chains
from .context import Ctx
from .handlers import HANDLERS

PHASES = ["mapped", "semantics", "card", "flows", "stories", "tests", "bugs", "done"]

VERIFY_TYPES = {"verify_claim", "story_verify", "bug_confirm"}

# claim types owned end-to-end by artifact verification (story_verify) — the
# generic verify_claim seeding must never touch them, or cross-prompt votes
# land on the same tally and strand artifacts in draft
ARTIFACT_BACKED_TYPES = ("story_fact",)


def _transition_cases(meta: dict) -> list[str]:
    """PLAN §14: every valid state transition, plus one representative invalid
    (unguarded-looking) transition per source state."""
    transitions = meta.get("transitions", [])
    states = meta.get("states", [])
    cases = [f"state transition: {t}" for t in transitions]
    valid: set[tuple[str, str]] = set()
    for t in transitions:
        m = re.match(r"\s*(\S+)\s*->\s*(\S+?)\s*(?::|$)", t)
        if m:
            valid.add((m.group(1), m.group(2)))
    for a in states:
        for b in states:
            if a != b and (a, b) not in valid:
                cases.append(f"invalid transition: {a} -> {b} (must be rejected)")
                break
    return cases


def _boundary_cases(factors: dict) -> list[str]:
    """PLAN §14: boundary values for factors whose levels are all numeric."""
    cases = []
    for name, levels in factors.items():
        nums = []
        for lv in levels:
            try:
                nums.append(float(lv))
            except (TypeError, ValueError):
                break
        if len(nums) != len(levels) or not nums:
            continue  # mixed or non-numeric levels — boundaries mean nothing
        lo, hi = f"{min(nums):g}", f"{max(nums):g}"
        cases += [
            f"boundary: {name} just below {lo}",
            f"boundary: {name} = {lo}",
            f"boundary: {name} = {hi}",
            f"boundary: {name} just above {hi}",
        ]
    return cases


class Orchestrator:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.con = dbmod.connect(cfg.db_path)
        self.client = OllamaClient(cfg.models)
        self.ctx = Ctx(cfg, self.con, self.client)
        self.rng = random.Random(42)
        self.verification_paused = False
        self._paused_canaries = 0
        self._last_seed = 0.0
        self._seed_dirty = True

    # ---------------------------------------------------------------- seeding

    def seed(self) -> None:
        self._reset_stale_claims()
        for svc in self.con.execute(
            "SELECT * FROM services WHERE kind='internal' AND status='active' "
            "ORDER BY score DESC"
        ).fetchall():
            self._seed_service(svc)
        self._seed_test_repos()
        self._seed_infra_repos()
        self._seed_feedback()
        self._seed_topics()
        self._seed_chains()
        self._seed_questions()
        self._seed_verification()
        self._seed_challenges()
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

    def _seed_infra_repos(self) -> None:
        """Infra repos (CI/deploy/config) get one description card linked to
        the services they manage — no phases, no claims, no bug hunting."""
        for svc in self.con.execute(
            "SELECT * FROM services WHERE kind='infra' AND status='active'"
        ).fetchall():
            q.enqueue(self.con, "infra_card", "writer", svc["id"], {}, svc["score"] + 1)

    def _seed_feedback(self) -> None:
        """Open operator feedback -> immediate card regeneration, ahead of
        everything else. The feedback id in the payload makes the task unique
        so a card that was already written once regenerates anyway."""
        for sid in fb.open_service_ids(self.con):
            svc = self.con.execute(
                "SELECT * FROM services WHERE id=? AND status='active'", (sid,)
            ).fetchone()
            if svc is None:
                continue
            latest = self.con.execute(
                "SELECT MAX(id) m FROM feedback WHERE service_id=? AND status='open'", (sid,)
            ).fetchone()["m"]
            task_type = "infra_card" if svc["kind"] == "infra" else "service_card"
            q.enqueue(self.con, task_type, "writer", sid,
                      {"stage": "feedback", "feedback_id": latest}, priority=20)

    def _materialize_bugs(self) -> None:
        """Confirmed suspicions (funnel survivors) become bug-report artifacts."""
        from .. import artifacts as art

        from ..dedup import is_duplicate

        for c in self.con.execute(
            "SELECT * FROM claims WHERE type='suspicion' AND status='confirmed' "
            "AND is_canary=0 AND data NOT LIKE '%artifact_id%'"
        ).fetchall():
            data = uj(c["data"])
            # same field shape as stored bugs, so dedup compares triggers
            dup, reason = is_duplicate(
                self.con, "bug", c["text"],
                {"how_to_trigger_it": data.get("trigger", "")},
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
            # artifacts backed by the stale claim stop rendering until re-verified
            claims_mod.cascade_claim_change(self.con, c["id"], "stale")
            self.con.execute("DELETE FROM votes WHERE claim_id=?", (c["id"],))
            # round bump makes re-verification task payloads unique (uq_tasks
            # would otherwise swallow them as already-done)
            self.con.execute(
                "UPDATE claims SET status='unverified', round=round+1, updated_at=? WHERE id=?",
                (now(), c["id"]),
            )

    def _phase_idx(self, svc) -> int:
        return PHASES.index(svc["phase"]) if svc["phase"] in PHASES else 0

    def _advance(self, svc, to_phase: str) -> None:
        self.con.execute(
            "UPDATE services SET phase=?, updated_at=? WHERE id=?", (to_phase, now(), svc["id"])
        )
        self._seed_dirty = True  # phase change: re-seed on the next loop turn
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
                q.enqueue(self.con, "glossary", "extractor", sid, {}, base_prio + 4)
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
            if self._service_settled(sid) and self._flows_settled_for(svc["name"]):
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
            cap = self.cfg.budgets.max_combination_cases
            for a in self.con.execute(
                "SELECT a.id, a.flow_entity_id FROM artifacts a WHERE a.kind='story' "
                "AND a.service_id=? AND a.status='verified'", (sid,),
            ).fetchall():
                flow = self.ctx.entity(a["flow_entity_id"]) if a["flow_entity_id"] else None
                fmeta = uj(flow["meta"]) if flow else {}
                all_combos = fmeta.get("combinations", [])
                if len(all_combos) > cap:
                    log_event(self.con, "combinations_truncated",
                              flow=flow["name"], kept=cap, dropped=len(all_combos) - cap)
                    print(f"[budget] {flow['name']}: pairwise coverage truncated "
                          f"to {cap} of {len(all_combos)} combinations")
                combos = all_combos[:cap]
                # state-transition and boundary cases (PLAN §14) on top of pairwise
                combos += _transition_cases(fmeta)
                combos += _boundary_cases(fmeta.get("factors", {}))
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
                # regenerate the card now that flows and stories exist — the
                # final narrative can describe workflows the early card couldn't
                q.enqueue(self.con, "service_card", "writer", sid, {"stage": "final"},
                          base_prio + 4)
                self._advance(svc, "done")

    def _flows_settled_for(self, service_name: str) -> bool:
        """Per-service barrier: flow work touching THIS service is done. One
        stuck flow elsewhere must not freeze every service's stories."""
        for t in self.con.execute(
            "SELECT payload FROM tasks WHERE service_id IS NULL "
            "AND type IN ('flow','contract_check') AND status IN ('pending','leased')"
        ).fetchall():
            p = uj(t["payload"])
            if "hops" in p:  # pending chain flow: blocks only the services on it
                if service_name in {h.get("service", h["name"]) for h in p["hops"]
                                    if h["kind"] in ("service", "job")}:
                    return False
                continue
            ent = self.ctx.entity(p.get("entity_id") or -1)
            if ent is None:
                return False  # unknown subject: stay conservative
            meta = uj(ent["meta"])
            touching = set(meta.get("producers", []) + meta.get("consumers", []))
            if not touching or service_name in touching:
                return False
        for c in self.con.execute(
            "SELECT entity_ids FROM claims WHERE type='flow' "
            "AND status IN ('unverified','conflicting')"
        ).fetchall():
            for eid in uj(c["entity_ids"], []):
                e = self.ctx.entity(eid)
                if e is not None and e["kind"] == "flow" \
                        and service_name in uj(e["meta"]).get("services", []):
                    return False
        return True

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

    def _seed_chains(self) -> None:
        """Multi-hop chains (service -> table -> worker -> topic -> service...)
        become flow tasks once every touching service passed 'card' — the same
        readiness gate as topic flows. Payload carries the hops; the stable
        chain key + hop list make re-seeding idempotent via uq_tasks."""
        for chain in detect_chains(self.con):
            names = {h.get("service", h["name"]) for h in chain["hops"]
                     if h["kind"] in ("service", "job")}
            ready, max_score = True, 0.0
            for n in names:
                svc = self.con.execute(
                    "SELECT phase, score FROM services WHERE name=?", (n,)
                ).fetchone()
                if svc is None or PHASES.index(svc["phase"]) < PHASES.index("card"):
                    ready = False
                    break
                max_score = max(max_score, svc["score"])
            if ready:
                q.enqueue(self.con, "flow", "extractor", None,
                          {"chain_key": chain["key"], "hops": chain["hops"]},
                          max_score + 3)

    def _ingest_questions_file(self) -> None:
        """workspace/questions.yaml: a YAML list of strings, or plain lines.
        The web UI inserts into the same table with source='web'."""
        p = self.cfg.questions_path
        if not p.exists():
            return
        raw = p.read_text(encoding="utf-8")
        try:
            data = yaml.safe_load(raw)
        except yaml.YAMLError:
            data = None
        if isinstance(data, list):
            items = [str(x).strip() for x in data]
        else:  # plain lines (possibly "- " prefixed) or unparseable YAML
            items = [ln.strip().lstrip("- ").strip() for ln in raw.splitlines()]
        for text in items:
            if text and not text.startswith("#"):
                self.con.execute(
                    "INSERT OR IGNORE INTO questions(text, source, created_at) "
                    "VALUES(?, 'file', ?)", (text, now()),
                )

    def _seed_questions(self) -> None:
        """Operator questions -> question_answer tasks. Answers want a populated
        KB, so seeding waits until every internal service passed 'card'.
        'partial' answers retry only when the confirmed-claims count grew since
        the last attempt; the count in the payload makes retries unique."""
        self._ingest_questions_file()
        lagging = self.con.execute(
            "SELECT COUNT(*) c FROM services WHERE kind='internal' AND status='active' "
            "AND phase IN ('mapped','semantics')"
        ).fetchone()["c"]
        if lagging:
            return
        n_claims = self.con.execute(
            "SELECT COUNT(*) c FROM claims WHERE status='confirmed' AND is_canary=0"
        ).fetchone()["c"]
        prior: dict[int, tuple[int, bool]] = {}  # qid -> (max count tried, has open task)
        for t in self.con.execute(
            "SELECT payload, status FROM tasks WHERE type='question_answer'"
        ).fetchall():
            p = uj(t["payload"])
            qid = p.get("question_id")
            if qid is None:
                continue
            cnt, open_ = prior.get(qid, (-1, False))
            prior[qid] = (max(cnt, p.get("confirmed_claims", 0)),
                          open_ or t["status"] in ("pending", "leased"))
        for qr in self.con.execute(
            "SELECT id, status FROM questions WHERE status IN ('open','partial')"
        ).fetchall():
            cnt, open_ = prior.get(qr["id"], (-1, False))
            if open_:
                continue  # an attempt is already queued
            if cnt >= 0:
                if qr["status"] == "partial" and n_claims <= cnt:
                    continue  # nothing new to answer from
                if qr["status"] == "open" and n_claims == cnt:
                    continue  # reopened but the KB did not change yet
            q.enqueue(self.con, "question_answer", "judge", None,
                      {"question_id": qr["id"], "confirmed_claims": n_claims},
                      priority=8)

    def _seed_verification(self) -> None:
        healthy, rate = self._canary_check()
        if not healthy:
            if not self.verification_paused:
                print(f"[warning] canary catch-rate {rate:.0%} below threshold — "
                      "verification paused; tune prompts/verify_claim.md and restart")
                log_event(self.con, "verification_paused", rate=rate)
                self.verification_paused = True
            # keep injecting canaries while paused — without fresh results the
            # catch-rate could never recover and the pause would latch forever
            self._inject_canary(force=True)
            return
        self.verification_paused = False
        self._paused_canaries = 0

        vc = self.cfg.verification
        # artifact-backed claims are excluded: artifact verification (below)
        # owns them end to end, one prompt, one tally
        placeholders = ",".join("?" * len(ARTIFACT_BACKED_TYPES))
        for c in self.con.execute(
            f"SELECT id, type, stakes, service_id, round FROM claims "
            f"WHERE status='unverified' AND type NOT IN ({placeholders}) "
            f"ORDER BY id LIMIT 500", ARTIFACT_BACKED_TYPES,
        ).fetchall():
            need = claims_mod.votes_needed(self.con, c["id"], vc)
            task_type = "bug_confirm" if c["type"] == "suspicion" else "verify_claim"
            for i in range(need):
                payload = {"claim_id": c["id"], "vote_index": i}
                if c["round"]:
                    payload["round"] = c["round"]  # re-verification after stale
                q.enqueue(self.con, task_type, "judge", c["service_id"], payload, priority=10)
        for a in self.con.execute(
            "SELECT id, service_id, claim_ids FROM artifacts "
            "WHERE kind IN ('story','test_case') AND status='draft'"
        ).fetchall():
            for cid in uj(a["claim_ids"], []):
                crow = self.con.execute(
                    "SELECT round FROM claims WHERE id=?", (cid,)).fetchone()
                need = claims_mod.votes_needed(self.con, cid, vc)
                for i in range(need):
                    payload = {"artifact_id": a["id"], "vote_index": i}
                    if crow and crow["round"]:
                        payload["round"] = crow["round"]
                    q.enqueue(self.con, "story_verify", "judge", a["service_id"],
                              payload, priority=9)
        if self.rng.random() < vc.canary_rate:
            self._inject_canary()

    def _inject_canary(self, force: bool = False) -> None:
        vc = self.cfg.verification
        if force:
            # paused mode: one open canary at a time, bounded by the window so a
            # hopeless verifier drains the queue and the run exits honestly
            if self._paused_canaries >= vc.canary_window:
                return
            open_canaries = self.con.execute(
                "SELECT COUNT(*) c FROM claims WHERE is_canary=1 AND status='unverified'"
            ).fetchone()["c"]
            if open_canaries:
                return
            self._paused_canaries += 1
        svc = self.con.execute(
            "SELECT id FROM services WHERE kind='internal' AND status='active' "
            "ORDER BY RANDOM() LIMIT 1"
        ).fetchone()
        if svc:
            cid = claims_mod.make_canary(self.con, svc["id"], self.rng)
            if cid:
                q.enqueue(self.con, "verify_claim", "judge", svc["id"],
                          {"claim_id": cid, "vote_index": 0}, priority=10)

    def _seed_challenges(self) -> None:
        """Red-team pass (PLAN task 13) once a service is done: challenge its
        confirmed high-stakes claims. uq_tasks bounds it to once per claim."""
        n = self.cfg.verification.challenge_per_service
        if n <= 0:
            return
        for svc in self.con.execute(
            "SELECT id FROM services WHERE kind='internal' AND status='active' AND phase='done'"
        ).fetchall():
            for c in self.con.execute(
                "SELECT id FROM claims WHERE service_id=? AND status='confirmed' "
                "AND is_canary=0 AND stakes IN ('high','bug') ORDER BY id LIMIT ?",
                (svc["id"], n),
            ).fetchall():
                q.enqueue(self.con, "challenge", "judge", svc["id"],
                          {"claim_id": c["id"]}, priority=5)

    def _canary_check(self) -> tuple[bool, float]:
        vc = self.cfg.verification
        caught, total = claims_mod.canary_stats(self.con, vc.canary_window)
        if total < 5:
            return True, 1.0
        rate = caught / total
        return rate >= vc.canary_min_catch_rate, rate

    # ---------------------------------------------------------------- run loop

    def _maybe_seed(self, force: bool = False) -> None:
        """Full seed() is O(project) — run it only when the work state changed
        (phase transition, empty lease) or every seed_interval_seconds."""
        interval = self.cfg.budgets.seed_interval_seconds
        if force or self._seed_dirty or time.time() - self._last_seed >= interval:
            self.seed()
            self._last_seed = time.time()
            self._seed_dirty = False

    def _report_idle_exit(self) -> None:
        """Honest exit status: 'converged' only when nothing is left unverified."""
        unverified = self.con.execute(
            "SELECT COUNT(*) c FROM claims WHERE status='unverified' "
            "AND is_canary=0 AND type != 'suspicion'"
        ).fetchone()["c"]
        if unverified == 0:
            print("no more work — all phases converged")
        elif self.verification_paused:
            print(f"stopping: verification is PAUSED (canary catch-rate below "
                  f"threshold) with {unverified} claims unverified — "
                  "tune prompts/verify_claim.md and restart")
        else:
            print(f"stopping: no runnable tasks but {unverified} claims are "
                  "still unverified — verification is blocked, not converged")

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
            self._maybe_seed()
            self.con.commit()

            roles = q.pending_roles(self.con)
            if not roles:
                # a throttled seed may be the only thing standing between us and
                # more work — force one before concluding we are idle
                self._maybe_seed(force=True)
                self.con.commit()
                roles = q.pending_roles(self.con)
            if not roles:
                idle_rounds += 1
                if idle_rounds >= 3:
                    self._report_idle_exit()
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
                self._seed_dirty = True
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
        self.ctx.reset_used_prompts()  # provenance: prompt hashes per task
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
