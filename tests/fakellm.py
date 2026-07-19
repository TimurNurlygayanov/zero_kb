"""Deterministic fake LLM client for pipeline tests (no Ollama needed).

Parses real chunk ids + quotes out of the prompts it receives, so citations it
returns are genuinely valid — exercising the citation validator honestly.
Refutes canary claims (they contain known-false patterns); confirms real ones.
"""

from __future__ import annotations

import hashlib
import re

import numpy as np

from zerokb.config import ModelRole, ModelsConfig
from zerokb.llm import schemas as S

CHUNK_RE = re.compile(r"\[chunk ([0-9a-f]{12})\] (\S+) lines (\d+)-(\d+)\n(.*?)(?=\n\n\[chunk |\Z)", re.DOTALL)

CANARY_MARKERS = [
    "deletes all database rows", "exactly 17 times", "email to the site administrator",
    "cached for 24 hours", "global distributed lock",
]


class FakeClient:
    def __init__(self, cfg: ModelsConfig | None = None):
        self.cfg = cfg or ModelsConfig()
        self.calls: list[tuple[str, str]] = []
        self._last_chunks: list[tuple[str, str]] = []  # (chunk_id, first_line)

    def role(self, name: str) -> ModelRole:
        return getattr(self.cfg, name)

    def ping(self) -> bool:
        return True

    def wait_healthy(self, **kw) -> None:
        pass

    def _chunks_from(self, prompt: str) -> list[tuple[str, str]]:
        found = []
        for m in CHUNK_RE.finditer(prompt):
            first_line = next((l for l in m.group(5).splitlines() if l.strip()), "")
            if first_line:
                found.append((m.group(1), first_line))
        if found:
            self._last_chunks = found
        return self._last_chunks

    def _cite(self, prompt: str, n: int = 1) -> list[S.Citation]:
        chunks = self._chunks_from(prompt)
        return [S.Citation(chunk_id=c, quote=q) for c, q in chunks[:n]] or [
            S.Citation(chunk_id="000000000000", quote="nothing")
        ]

    # -- API ------------------------------------------------------------------

    def chat(self, role, system, user, schema=None, retries=3) -> str:
        self.calls.append(("chat", user[:80]))
        self._chunks_from(user)
        if "too long" in user or "Rewrite it" in user:
            m = re.search(r"Text:\n(.*)", user, re.DOTALL)
            words = (m.group(1) if m else user).split()
            return " ".join(words[:60])
        return "The service stores orders. It sends events when orders change."

    def extract(self, role, system, user, model_cls, retries=3):
        self.calls.append(("extract:" + model_cls.__name__, user[:80]))
        cite = self._cite(user, 1)
        name = model_cls.__name__

        if name == "ModuleSummaryOut":
            return S.ModuleSummaryOut(
                purpose="Handles orders.",
                claims=[
                    S.ClaimOut(text="This code stores order data.", citations=cite),
                    S.ClaimOut(text="This code publishes an event on change.", citations=cite),
                ],
            )
        if name == "VerdictOut":
            low = user.lower()
            if any(m in low for m in CANARY_MARKERS):
                return S.VerdictOut(verdict="refute", reasoning="Code shows nothing like this.")
            return S.VerdictOut(verdict="confirm", reasoning="The code shows exactly this.")
        if name == "FlowOut":
            m = re.search(r"flow around (\w+) '([^']+)'", user)
            subject = m.group(2) if m else "orders"
            return S.FlowOut(
                name=f"{subject} flow",
                summary=f"Handles {subject}.",
                steps=[f"Request arrives for {subject}", "Data is saved", "Event is sent"],
                citations=cite,
            )
        if name == "StoryOut":
            m = re.search(r"Flow: (.+?) —", user)
            fname = (m.group(1) if m else "order").strip()
            # honor boundary context the way a real writer model is instructed to:
            # first step = business action + technical trigger, keeping "(assumed)"
            bm = re.search(r"- topic '([^']+)': (.+?)( \(assumed\))?\n", user)
            first_step = f"Start the {fname}"
            if bm:
                marker = " (assumed)" if bm.group(3) else ""
                first_step = f"{bm.group(2)}{marker}; a message arrives in {bm.group(1)}"
            return S.StoryOut(
                title=f"Track {fname}", role="customer", want=f"to complete the {fname}",
                so_that="I get the result",
                steps=[first_step, "System processes it", "Result is visible"],
                citations=cite,
            )
        if name == "BranchModelOut":
            return S.BranchModelOut(
                factors=[S.FactorOut(name="backend response", levels=["200", "402", "5xx"],
                                     citations=cite)],
                states=["new", "paid", "shipped"],
                transitions=["new -> paid: charge ok", "paid -> shipped: ship call"],
            )
        if name == "TestCaseOut":
            m = re.search(r"Target combination to cover: (.+)", user)
            combo = (m.group(1) if m else "happy path").strip()
            return S.TestCaseOut(
                title=f"Check outcome when {combo}"[:70],
                preconditions=f"System ready, condition: {combo}",
                steps=[f"Set up {combo}", "Run the flow", f"Observe result for {combo}"],
                expected="The system responds as coded.",
                citations=cite,
            )
        if name == "SuspicionsOut":
            return S.SuspicionsOut(suspicions=[
                S.SuspicionOut(category="race_condition",
                               text="Status check and update are not atomic.",
                               citations=cite),
            ])
        if name == "BugConfirmOut":
            return S.BugConfirmOut(
                verdict="real_concern", defense_found="none",
                trigger="Two concurrent requests both pass the status check.",
                severity="high", expected="One charge.", actual="Two charges.",
            )
        if name == "CoverageOut":
            return S.CoverageOut(covered="yes", level="unit",
                                 test_ref="tests/unit/test_orders.py", reasoning="Test asserts it.")
        if name == "CategoryOut":
            m = re.search(r"^- (.+)$", user, re.MULTILINE)
            return S.CategoryOut(flow_name=m.group(1).strip() if m else "unknown")
        if name == "BoundaryOut":
            based_on_docs = "registered" in user and "docs" in user.lower() and "(no docs found)" not in user
            return S.BoundaryOut(
                meaning="A user registers a new account",
                actor="user",
                variations=["domain: different logic for eu vs us"],
                based_on_docs=based_on_docs,
            )
        if name == "TopicResolutionOut":
            return S.TopicResolutionOut(topic_name="UNRESOLVED", reasoning="Not visible.")
        if name == "ContractOut":
            return S.ContractOut(
                sent_fields=["id", "status"], read_fields=["order_id", "status"],
                verdict="mismatch", detail="consumer reads 'order_id' but producer sends 'id'",
                citations=cite,
            )
        if name == "AnswerOut":
            return S.AnswerOut(answer="Orders are stored and events sent.", citations=cite)
        raise AssertionError(f"FakeClient has no stub for {name}")

    def two_step(self, analyze_role, extract_role, system, user, extract_instruction, model_cls):
        analysis = self.chat(analyze_role, system, user)
        return analysis, self.extract(extract_role, system, user, model_cls)

    def embed(self, texts, retries=3) -> np.ndarray:
        vecs = []
        for t in texts:
            seed = int(hashlib.sha1(t.encode()).hexdigest()[:8], 16)
            rng = np.random.default_rng(seed)
            v = rng.standard_normal(64).astype(np.float32)
            vecs.append(v / np.linalg.norm(v))
        return np.stack(vecs)
