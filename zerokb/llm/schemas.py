"""Pydantic output schemas for LLM extraction calls.

Deliberately small: one object per call, short string fields. Long lists truncate
and constrained decoding on big schemas degrades local-model output quality.
"""

from __future__ import annotations

from pydantic import BaseModel, Field


class Citation(BaseModel):
    chunk_id: str = Field(description="ID of the code chunk that proves the claim")
    quote: str = Field(description="Short exact quote from that chunk (1-3 lines)")


class ClaimOut(BaseModel):
    text: str = Field(description="One clear sentence stating the fact")
    citations: list[Citation] = Field(min_length=1, max_length=4)


class ModuleSummaryOut(BaseModel):
    purpose: str = Field(description="What this module does, 1-2 short sentences")
    claims: list[ClaimOut] = Field(max_length=6)


class VerdictOut(BaseModel):
    verdict: str = Field(description="'confirm' or 'refute'")
    reasoning: str = Field(description="1-2 short sentences why")


class StepEdge(BaseModel):
    actor: str = Field(description="Who acts: a service/topic/table/job/external name from the given context")
    action: str = Field(description="What happens, 2-5 plain words, e.g. 'publishes order status'")
    target: str = Field(description="What is acted on: a service/topic/table/job/external name from the given context")


class FlowOut(BaseModel):
    name: str = Field(description="Short business-flow name, e.g. 'Order payment'")
    summary: str = Field(description="1-2 short sentences")
    steps: list[str] = Field(min_length=2, max_length=10)
    steps_structured: list[StepEdge] = Field(
        default_factory=list, max_length=10,
        description="The same flow as actor/action/target records for a diagram; "
                    "actor and target must be names from the provided context")
    citations: list[Citation] = Field(min_length=1, max_length=6)


class ContractOut(BaseModel):
    sent_fields: list[str] = Field(default_factory=list, max_length=20)
    read_fields: list[str] = Field(default_factory=list, max_length=20)
    verdict: str = Field(description="'match', 'mismatch', or 'unknown' (dynamic shapes)")
    detail: str = Field(default="", description="Which field is missing/unread, short")
    citations: list[Citation] = Field(default_factory=list, max_length=4)


class TopicResolutionOut(BaseModel):
    topic_name: str = Field(description="Resolved topic name, or 'UNRESOLVED'")
    reasoning: str


class StoryOut(BaseModel):
    title: str
    role: str = Field(description="Who: user, operator, or calling system")
    want: str = Field(description="The action, short")
    so_that: str = Field(description="The result, short")
    steps: list[str] = Field(min_length=1, max_length=7)
    citations: list[Citation] = Field(min_length=1, max_length=4)


class FactorOut(BaseModel):
    name: str = Field(description="Decision factor, e.g. 'billing-api response'")
    levels: list[str] = Field(min_length=2, max_length=8)
    citations: list[Citation] = Field(min_length=1, max_length=2)


class BranchModelOut(BaseModel):
    factors: list[FactorOut] = Field(max_length=8)
    states: list[str] = Field(default_factory=list, max_length=10,
                              description="Entity status values if a state machine exists")
    transitions: list[str] = Field(default_factory=list, max_length=15,
                                   description="'state_a -> state_b: trigger'")


class TestCaseOut(BaseModel):
    title: str
    preconditions: str
    steps: list[str] = Field(min_length=1, max_length=8)
    expected: str
    citations: list[Citation] = Field(min_length=1, max_length=3)


class SuspicionOut(BaseModel):
    category: str = Field(description="race_condition|error_handling|conflicting_logic|contract|state_machine|other")
    text: str = Field(description="What looks wrong, 1-2 short sentences")
    citations: list[Citation] = Field(min_length=1, max_length=4)


class SuspicionsOut(BaseModel):
    suspicions: list[SuspicionOut] = Field(default_factory=list, max_length=3)


class BugConfirmOut(BaseModel):
    verdict: str = Field(description="'real_concern' or 'code_is_fine'")
    defense_found: str = Field(description="The lock/idempotency/transaction/check that protects it, or 'none'")
    trigger: str = Field(description="Concrete trigger scenario if real, else empty")
    severity: str = Field(description="critical|high|medium|low, empty if code_is_fine")
    expected: str = Field(default="", description="What should happen")
    actual: str = Field(default="", description="What happens instead")


class CoverageOut(BaseModel):
    covered: str = Field(description="'no', 'partial', or 'yes'")
    level: str = Field(description="'unit', 'integration', 'e2e', or '' if not covered")
    test_ref: str = Field(default="", description="path of the covering test file")
    reasoning: str


class BoundaryOut(BaseModel):
    meaning: str = Field(description="The business action behind this trigger, one short sentence, e.g. 'A user registered a new account'")
    actor: str = Field(description="Who causes it: user, operator, or an upstream system")
    variations: list[str] = Field(default_factory=list, max_length=6,
                                  description="Variation dimensions visible in the payload fields the code reads, e.g. 'domain: eu vs us'")
    based_on_docs: bool = Field(description="true only if docs (not just naming) support this meaning")


class TermOut(BaseModel):
    term: str = Field(description="The domain term as used in the code/docs, e.g. 'chargeback'")
    definition: str = Field(description="What it means in THIS system, 1-2 plain short sentences")
    aliases: list[str] = Field(default_factory=list, max_length=4,
                               description="Other spellings seen in code, e.g. 'cb', 'charge_back'")
    citations: list[Citation] = Field(min_length=1, max_length=3)


class GlossaryOut(BaseModel):
    terms: list[TermOut] = Field(default_factory=list, max_length=10)


class ConflictReviewOut(BaseModel):
    resolution: str = Field(description="'confirm', 'refute', or 'suspicion' (cannot be settled from code)")
    reasoning: str = Field(description="1-2 short sentences why")


class CategoryOut(BaseModel):
    flow_name: str = Field(description="Best-matching business flow name from the given list")


class AnswerOut(BaseModel):
    answer: str = Field(description="Short, plain answer")
    citations: list[Citation] = Field(default_factory=list, max_length=5)


class QuestionAnswerOut(BaseModel):
    answer: str = Field(description="Detailed plain answer built ONLY from the given code and claims")
    unknown: str = Field(default="", description="What the code/claims do not show, short; empty if nothing")
    complete: bool = Field(description="true only if the answer fully covers the question")
    citations: list[Citation] = Field(min_length=1, max_length=6)
