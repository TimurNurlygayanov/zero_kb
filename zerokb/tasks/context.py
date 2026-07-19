"""Shared task-execution context: prompts, retrieval, claim helpers."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from ..config import Config
from ..db import uj
from ..index.search import get_chunks, hybrid_search, render_chunks
from ..llm.client import OllamaClient
from ..style import load_banned_phrases
from ..templates_md import OutputTemplate, load_all


def find_prompts_dir(cfg: Config) -> Path:
    candidates = [
        Path.cwd() / "prompts",
        Path(__file__).resolve().parent.parent.parent / "prompts",
    ]
    for c in candidates:
        if c.exists():
            return c
    return candidates[-1]


def find_templates_dir(cfg: Config) -> Path:
    candidates = [
        Path.cwd() / "templates",
        Path(__file__).resolve().parent.parent.parent / "templates",
    ]
    for c in candidates:
        if c.exists():
            return c
    return candidates[-1]


class Ctx:
    def __init__(self, cfg: Config, con: sqlite3.Connection, client: OllamaClient):
        self.cfg = cfg
        self.con = con
        self.client = client
        self.prompts_dir = find_prompts_dir(cfg)
        self.templates: dict[str, OutputTemplate] = load_all(find_templates_dir(cfg))
        self.banned = load_banned_phrases(self.prompts_dir)
        self._prompt_cache: dict[str, str] = {}
        self._embed_ok: bool | None = None

    # -- prompts --------------------------------------------------------------

    def prompt(self, _template: str, **kwargs) -> str:
        # first arg is deliberately underscored: template variables (passed as
        # kwargs) may legitimately be called "name", "kind", etc.
        if _template not in self._prompt_cache:
            p = self.prompts_dir / f"{_template}.md"
            self._prompt_cache[_template] = p.read_text(encoding="utf-8")
        text = self._prompt_cache[_template]
        for k, v in kwargs.items():
            text = text.replace("{{" + k + "}}", str(v))
        return text

    def system(self) -> str:
        return self.prompt("system_base", language=self.cfg.style.language)

    # -- retrieval ------------------------------------------------------------

    def _query_vec(self, query: str):
        if self._embed_ok is False:
            return None
        try:
            vec = self.client.embed([query])[0]
            self._embed_ok = True
            return vec
        except Exception:
            self._embed_ok = False
            return None

    def retrieve(self, query: str, limit: int = 8, skip: int = 0) -> list[sqlite3.Row]:
        """Hybrid retrieval; `skip` offsets results so verifier runs see varied context."""
        ids = hybrid_search(self.con, query, self._query_vec(query), limit + skip)
        return get_chunks(self.con, ids[skip : skip + limit])

    def entity_chunks(self, entity: sqlite3.Row, limit: int = 6) -> list[sqlite3.Row]:
        """Chunks covering the entity's own lines, plus related ones by name."""
        rows: list[sqlite3.Row] = []
        if entity["file_id"] is not None:
            rows = self.con.execute(
                "SELECT c.*, f.path AS file_path FROM chunks c JOIN files f ON f.id=c.file_id "
                "WHERE c.file_id=? AND c.line_end >= ? AND c.line_start <= ? "
                "ORDER BY c.line_start LIMIT ?",
                (entity["file_id"], entity["line_start"] or 1,
                 entity["line_end"] or 10**9, limit),
            ).fetchall()
        if len(rows) < limit:
            seen = {r["id"] for r in rows}
            extra = self.retrieve(f"{entity['name']} {entity['qualname']}", limit - len(rows))
            rows += [r for r in extra if r["id"] not in seen]
        return rows

    def context_block(self, rows: list[sqlite3.Row]) -> str:
        return render_chunks(rows)

    # -- misc -----------------------------------------------------------------

    def entity(self, entity_id: int) -> sqlite3.Row | None:
        return self.con.execute("SELECT * FROM entities WHERE id=?", (entity_id,)).fetchone()

    def service_name(self, service_id: int | None) -> str:
        if service_id is None:
            return "-"
        r = self.con.execute("SELECT name FROM services WHERE id=?", (service_id,)).fetchone()
        return r["name"] if r else "?"

    def confirmed_claims(self, service_id: int | None = None, types: list[str] | None = None,
                         limit: int = 60) -> list[sqlite3.Row]:
        q = "SELECT * FROM claims WHERE status='confirmed' AND is_canary=0"
        params: list = []
        if service_id is not None:
            q += " AND service_id=?"
            params.append(service_id)
        if types:
            q += f" AND type IN ({','.join('?' * len(types))})"
            params += types
        q += " ORDER BY id LIMIT ?"
        params.append(limit)
        return self.con.execute(q, params).fetchall()

    def claims_text(self, rows: list[sqlite3.Row]) -> str:
        return "\n".join(f"- [claim {r['id']}] {r['text']}" for r in rows)
