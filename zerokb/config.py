"""Project configuration: loads and validates project.yaml."""

from __future__ import annotations

from pathlib import Path

import yaml
from pydantic import BaseModel, Field


class ModelRole(BaseModel):
    model: str
    num_ctx: int = 16384
    temperature: float = 0.2
    max_predict: int = 2048


class ModelsConfig(BaseModel):
    ollama_url: str = "http://127.0.0.1:11434"
    extractor: ModelRole = ModelRole(model="qwen3-coder:30b")
    judge: ModelRole = ModelRole(model="qwen3.6:27b", temperature=0.1)
    writer: ModelRole = ModelRole(model="qwen3.6:27b", temperature=0.3)
    embedder: ModelRole = ModelRole(model="nomic-embed-text", num_ctx=8192)
    # keep tasks for one role together at least this long to avoid model-swap thrashing
    min_role_batch_seconds: int = 300
    request_timeout: int = 600


class VerificationConfig(BaseModel):
    # adaptive K: votes required to confirm, by claim stakes
    k_low: int = 1        # descriptive claims (module/entity semantics)
    k_high: int = 2       # claims feeding stories, flows, contracts
    k_bug: int = 3        # bug-funnel survivors
    max_rounds: int = 20
    canary_rate: float = 0.05          # fraction of verify tasks that are canaries
    canary_min_catch_rate: float = 0.8 # below this, verification pauses
    canary_window: int = 20            # rolling window of canary results
    # red-team pass: confirmed high-stakes claims challenged per 'done' service
    challenge_per_service: int = 10


class BudgetConfig(BaseModel):
    max_tasks_per_phase: int = 2000
    max_attempts_per_task: int = 3
    bug_report_cap: int = 30
    # branch-combination test cases per story (extras are logged as dropped)
    max_combination_cases: int = 8
    # full seed() scans run at most this often unless work state changed
    seed_interval_seconds: int = 30


class StyleConfig(BaseModel):
    language: str = "English"
    max_words_service_page: int = 400        # medium services
    max_words_service_small: int = 180       # few routes/topics — short summary
    max_words_service_large: int = 900       # complex services — workflow detail
    # roomy caps: precision beats brevity — concrete field names, values and
    # outcomes are required; vague filler is caught by the style gate instead
    max_words_story: int = 150
    max_words_test_case: int = 250
    max_words_bug_report: int = 150
    # operator-seeded questions get room for a detailed, cited answer
    max_words_question_answer: int = 300
    max_sentence_words: int = 25


class PriorityConfig(BaseModel):
    domain_keywords: list[str] = Field(
        default_factory=lambda: [
            "payment", "order", "user", "auth", "billing", "invoice",
            "account", "notification", "money", "balance", "transaction",
        ]
    )
    w_centrality: float = 3.0
    w_churn: float = 2.0
    w_entrypoint: float = 2.5
    w_keywords: float = 1.5
    w_doc_mentions: float = 1.0
    w_test_density: float = -1.0  # well-tested areas can wait


class DiscoveryConfig(BaseModel):
    # one directory under repos_dir == one service, unless overridden
    service_overrides: dict[str, str] = Field(default_factory=dict)
    # repos that contain TESTS about the system (e.g. a separate e2e suite).
    # They are scanned for scenarios/evidence/coverage, but are NOT services:
    # no service page, no fact-checking phases, hidden from the dashboard.
    test_repos: list[str] = Field(default_factory=list)
    # test level assumed for test-repo files when the path doesn't say otherwise
    test_repo_level: str = "e2e"
    # repos that are NOT services: CI pipelines, deployment, config, IaC.
    # They get a description page linked to the services they manage, but no
    # story/test/bug phases. Auto-detected too (infra markers + almost no
    # Python); list a repo here to force it.
    infra_repos: list[str] = Field(default_factory=list)
    exclude_globs: list[str] = Field(
        default_factory=lambda: [
            "**/migrations/**", "**/node_modules/**", "**/.git/**",
            "**/venv/**", "**/.venv/**", "**/build/**", "**/dist/**",
            "**/__pycache__/**", "**/*_pb2.py", "**/*_pb2_grpc.py",
            "**/vendor/**", "**/vendored/**",
        ]
    )
    test_dir_hints: dict[str, str] = Field(
        default_factory=lambda: {
            "unit": "unit", "integration": "integration", "e2e": "e2e",
        }
    )


class ServerConfig(BaseModel):
    host: str = "127.0.0.1"
    port: int = 8642


class Config(BaseModel):
    project_name: str = "my-project"
    workspace_dir: Path = Path("workspace")
    repos_dir: Path | None = None   # default: workspace/repos
    docs_dir: Path | None = None    # default: workspace/docs
    boundaries_file: Path | None = None  # default: workspace/boundaries.yaml
    data_samples_dir: Path | None = None  # default: workspace/data_samples
    questions_file: Path | None = None    # default: workspace/questions.yaml
    models: ModelsConfig = ModelsConfig()
    verification: VerificationConfig = VerificationConfig()
    budgets: BudgetConfig = BudgetConfig()
    style: StyleConfig = StyleConfig()
    priority: PriorityConfig = PriorityConfig()
    discovery: DiscoveryConfig = DiscoveryConfig()
    server: ServerConfig = ServerConfig()

    @property
    def repos(self) -> Path:
        return self.repos_dir or self.workspace_dir / "repos"

    @property
    def docs(self) -> Path:
        return self.docs_dir or self.workspace_dir / "docs"

    @property
    def db_path(self) -> Path:
        return self.workspace_dir / "kb.sqlite"

    @property
    def out_dir(self) -> Path:
        return self.workspace_dir / "out"

    @property
    def boundaries_path(self) -> Path:
        """Operator-editable business meanings for boundary triggers
        (inbound topics / public routes). Highest-trust source."""
        return self.boundaries_file or self.workspace_dir / "boundaries.yaml"

    @property
    def data_samples(self) -> Path:
        """Optional reference data dumps from a test env (.sql/.csv/.json) —
        show the model what real rows look like. Never treated as facts."""
        return self.data_samples_dir or self.workspace_dir / "data_samples"

    @property
    def questions_path(self) -> Path:
        """Operator-seeded questions (one per line / yaml list) the pipeline
        must answer in detail with citations."""
        return self.questions_file or self.workspace_dir / "questions.yaml"


def load_config(path: str | Path = "project.yaml") -> Config:
    p = Path(path)
    if not p.exists():
        return Config()
    data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    cfg = Config.model_validate(data)
    # resolve paths relative to the config file location
    base = p.parent
    if not cfg.workspace_dir.is_absolute():
        cfg.workspace_dir = base / cfg.workspace_dir
    for attr in ("repos_dir", "docs_dir"):
        v = getattr(cfg, attr)
        if v is not None and not v.is_absolute():
            setattr(cfg, attr, base / v)
    return cfg
