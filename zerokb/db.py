"""SQLite storage: schema, connection factory, small helpers.

One file per project (workspace/kb.sqlite), WAL mode, all state lives here so the
pipeline is resumable at any point.
"""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

from .sandbox import check_write_allowed

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS services (
    id INTEGER PRIMARY KEY,
    name TEXT UNIQUE NOT NULL,
    path TEXT,
    status TEXT NOT NULL DEFAULT 'active',      -- active | decommissioned
    kind TEXT NOT NULL DEFAULT 'internal',      -- internal | external | testrepo | infra
    score REAL NOT NULL DEFAULT 0,
    phase TEXT NOT NULL DEFAULT 'mapped',       -- per-service phase machine
    updated_at REAL
);

CREATE TABLE IF NOT EXISTS files (
    id INTEGER PRIMARY KEY,
    service_id INTEGER REFERENCES services(id),
    path TEXT NOT NULL,                          -- relative to repos root
    sha256 TEXT NOT NULL,
    git_commit TEXT,
    churn REAL NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'active'        -- active | removed
);
-- NULL service_id (docs) must still dedup: NULLs are distinct in plain UNIQUE
CREATE UNIQUE INDEX IF NOT EXISTS uq_files ON files(COALESCE(service_id, -1), path);

CREATE TABLE IF NOT EXISTS entities (
    id INTEGER PRIMARY KEY,
    service_id INTEGER REFERENCES services(id),
    kind TEXT NOT NULL,      -- module|class|function|route|topic|table|job|external_service|flow|decision|repo
    name TEXT NOT NULL,
    qualname TEXT,
    file_id INTEGER REFERENCES files(id),
    line_start INTEGER,
    line_end INTEGER,
    meta TEXT NOT NULL DEFAULT '{}',
    score REAL NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'active'        -- active | stale | removed
);
-- global entities (topics, flows, externals) have NULL service_id
CREATE UNIQUE INDEX IF NOT EXISTS uq_entities
    ON entities(COALESCE(service_id, -1), kind, qualname);
CREATE INDEX IF NOT EXISTS idx_entities_kind ON entities(kind);
CREATE INDEX IF NOT EXISTS idx_entities_service ON entities(service_id);

CREATE TABLE IF NOT EXISTS edges (
    id INTEGER PRIMARY KEY,
    src INTEGER NOT NULL REFERENCES entities(id),
    dst INTEGER NOT NULL REFERENCES entities(id),
    kind TEXT NOT NULL,      -- calls|imports|produces|consumes|reads|writes|http_call|handles
    meta TEXT NOT NULL DEFAULT '{}',
    linkage TEXT NOT NULL DEFAULT 'resolved',    -- resolved | dynamic (uncertain)
    UNIQUE(src, dst, kind)
);

CREATE TABLE IF NOT EXISTS chunks (
    id TEXT PRIMARY KEY,                         -- stable: sha1(service:path:occurrence:text)
    file_id INTEGER REFERENCES files(id),
    line_start INTEGER NOT NULL,
    line_end INTEGER NOT NULL,
    text TEXT NOT NULL,
    embedding BLOB,
    status TEXT NOT NULL DEFAULT 'active'
);
CREATE INDEX IF NOT EXISTS idx_chunks_file ON chunks(file_id);

CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
    id UNINDEXED, text, tokenize='porter unicode61'
);

CREATE TABLE IF NOT EXISTS claims (
    id INTEGER PRIMARY KEY,
    type TEXT NOT NULL,        -- behavior|semantics|flow|contract|story_fact|suspicion|doc_fact|definition
    stakes TEXT NOT NULL DEFAULT 'low',          -- low | high | bug
    service_id INTEGER REFERENCES services(id),
    entity_ids TEXT NOT NULL DEFAULT '[]',       -- JSON list of entity ids
    text TEXT NOT NULL,
    data TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'unverified',   -- unverified|confirmed|refuted|conflicting|stale|rejected
    confidence REAL NOT NULL DEFAULT 0,
    provenance TEXT NOT NULL DEFAULT '{}',       -- task, model, prompt version, round
    is_canary INTEGER NOT NULL DEFAULT 0,
    round INTEGER NOT NULL DEFAULT 0,
    created_at REAL,
    updated_at REAL
);
CREATE INDEX IF NOT EXISTS idx_claims_status ON claims(status);
CREATE INDEX IF NOT EXISTS idx_claims_service ON claims(service_id);

CREATE TABLE IF NOT EXISTS citations (
    id INTEGER PRIMARY KEY,
    claim_id INTEGER NOT NULL REFERENCES claims(id),
    chunk_id TEXT REFERENCES chunks(id),
    quote TEXT NOT NULL,
    file_path TEXT,
    line_start INTEGER,
    line_end INTEGER,
    valid INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_citations_claim ON citations(claim_id);

CREATE TABLE IF NOT EXISTS votes (
    id INTEGER PRIMARY KEY,
    claim_id INTEGER NOT NULL REFERENCES claims(id),
    verdict TEXT NOT NULL,     -- confirm | refute
    reasoning TEXT,
    model TEXT,
    task_id INTEGER,
    created_at REAL
);
CREATE INDEX IF NOT EXISTS idx_votes_claim ON votes(claim_id);

CREATE TABLE IF NOT EXISTS conflicts (
    id INTEGER PRIMARY KEY,
    claim_a INTEGER NOT NULL REFERENCES claims(id),
    claim_b INTEGER NOT NULL REFERENCES claims(id),
    kind TEXT NOT NULL,        -- contradiction | contract_mismatch | doc_vs_code
    status TEXT NOT NULL DEFAULT 'open',         -- open | in_funnel | reported | dismissed
    notes TEXT,
    UNIQUE(claim_a, claim_b, kind)
);

CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY,
    type TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'extractor',      -- which model role runs it
    service_id INTEGER REFERENCES services(id),
    payload TEXT NOT NULL DEFAULT '{}',
    priority REAL NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending',      -- pending|leased|done|failed|cancelled
    lease_until REAL,
    attempts INTEGER NOT NULL DEFAULT 0,
    result TEXT,
    error TEXT,
    round INTEGER NOT NULL DEFAULT 0,
    created_at REAL,
    updated_at REAL
);
-- idempotent enqueue must also hold for global tasks (NULL service_id)
CREATE UNIQUE INDEX IF NOT EXISTS uq_tasks
    ON tasks(type, COALESCE(service_id, -1), payload);
CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status, priority);

CREATE TABLE IF NOT EXISTS artifacts (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,        -- service_card|flow|story|test_case|bug|suspicion
    ref TEXT UNIQUE,           -- human id: US-billing-001, TC-..., BUG-...
    service_id INTEGER REFERENCES services(id),
    flow_entity_id INTEGER REFERENCES entities(id),
    priority TEXT,             -- P0..P3 or severity
    title TEXT,
    fields TEXT NOT NULL DEFAULT '{}',           -- template fields as JSON
    claim_ids TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'draft',        -- draft|verified|rejected|archived
    embedding BLOB,
    created_at REAL,
    updated_at REAL
);
CREATE INDEX IF NOT EXISTS idx_artifacts_kind ON artifacts(kind, status);

CREATE TABLE IF NOT EXISTS feedback (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL DEFAULT 'service_card',   -- service_card | general
    service_id INTEGER REFERENCES services(id),
    instruction TEXT NOT NULL,                   -- operator's change request
    selected_text TEXT,                          -- the exact text flagged
    page_url TEXT,                               -- where it was flagged
    status TEXT NOT NULL DEFAULT 'open',         -- open | applied | dismissed
    created_at REAL,
    applied_at REAL
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    ts REAL NOT NULL,
    kind TEXT NOT NULL,        -- task_done|claim_confirmed|canary_result|phase_change|...
    data TEXT NOT NULL DEFAULT '{}'
);

-- operator-seeded questions the pipeline must answer in detail (workspace/
-- questions.yaml and the web UI both insert here; question_answer tasks
-- consume; answers re-checked when the claims they cite change)
CREATE TABLE IF NOT EXISTS questions (
    id INTEGER PRIMARY KEY,
    text TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'web',          -- web | file
    status TEXT NOT NULL DEFAULT 'open',         -- open | answered | partial | dismissed
    answer TEXT,                                 -- rendered markdown-ish answer
    claim_ids TEXT NOT NULL DEFAULT '[]',        -- confirmed claims the answer cites
    created_at REAL,
    answered_at REAL
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_questions ON questions(text);
"""


def connect(db_path: str | Path, create: bool = True) -> sqlite3.Connection:
    p = Path(db_path)
    if create:
        check_write_allowed(p)
        p.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(p, timeout=60)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA foreign_keys=ON")
    con.execute("PRAGMA synchronous=NORMAL")
    if create:
        con.executescript(SCHEMA)
        _migrate(con)
    return con


# columns added after a table first shipped — CREATE IF NOT EXISTS won't add
# them to existing DBs, so patch them in explicitly
_COLUMN_MIGRATIONS = [
    ("feedback", "selected_text", "TEXT"),
    ("feedback", "page_url", "TEXT"),
]


def _migrate(con: sqlite3.Connection) -> None:
    for table, col, decl in _COLUMN_MIGRATIONS:
        cols = {r[1] for r in con.execute(f"PRAGMA table_info({table})")}
        if cols and col not in cols:
            con.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")


def now() -> float:
    return time.time()


def j(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True)


def uj(s: str | None, default=None):
    if not s:
        return default if default is not None else {}
    return json.loads(s)


def set_meta(con: sqlite3.Connection, key: str, value) -> None:
    con.execute(
        "INSERT INTO meta(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, j(value)),
    )


def get_meta(con: sqlite3.Connection, key: str, default=None):
    row = con.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return json.loads(row["value"]) if row else default


def log_event(con: sqlite3.Connection, kind: str, **data) -> None:
    con.execute(
        "INSERT INTO events(ts, kind, data) VALUES(?, ?, ?)", (now(), kind, j(data))
    )
