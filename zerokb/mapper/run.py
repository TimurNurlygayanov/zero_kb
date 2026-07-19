"""`zerokb map` / `zerokb update`: build the deterministic code map.

Populates services, files, entities, edges, chunks (+FTS, +embeddings) and
priority scores. Incremental mode diffs file hashes: unchanged files are
skipped, changed files invalidate the claims that cite them, removed services
are archived as decommissioned.
"""

from __future__ import annotations

import fnmatch
import hashlib
import subprocess
from collections import Counter
from pathlib import Path

from ..config import Config
from .. import db as dbmod
from ..db import j, now
from ..index.chunker import chunk_by_boundaries, chunk_plain
from .deploy import parse_deploy
from .python_ast import FileAnalysis, analyze_python_file
from .tests_map import analyze_test_file, is_test_file

DOC_SUFFIXES = {".md", ".txt", ".rst", ".adoc", ".html"}


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _excluded(rel: str, globs: list[str]) -> bool:
    rel = rel.replace("\\", "/")
    return any(fnmatch.fnmatch(rel, g) or fnmatch.fnmatch("/" + rel, g) for g in globs)


def _git_churn(repo_dir: Path) -> Counter:
    """Commits-touching-file count; recent history weighted double."""
    churn: Counter = Counter()
    try:
        out = subprocess.run(
            ["git", "log", "--name-only", "--format=", "-n", "500"],
            cwd=repo_dir, capture_output=True, text=True, timeout=60,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return churn
    lines = [l.strip().replace("\\", "/") for l in out.splitlines() if l.strip()]
    for i, name in enumerate(lines):
        churn[name] += 2 if i < len(lines) // 3 else 1
    return churn


class Mapper:
    def __init__(self, cfg: Config, con):
        self.cfg = cfg
        self.con = con
        self.kafka_sites: list[dict] = []   # cross-service resolution after all parses
        self.http_sites: list[dict] = []
        self.seen_files: dict[int, set[str]] = {}

    # -- db helpers -----------------------------------------------------------

    def upsert_service(self, name: str, path: str | None, kind: str = "internal") -> int:
        self.con.execute(
            "INSERT INTO services(name, path, kind, updated_at) VALUES(?,?,?,?) "
            "ON CONFLICT(name) DO UPDATE SET path=excluded.path, kind=excluded.kind, "
            "status='active', updated_at=excluded.updated_at",
            (name, path, kind, now()),
        )
        return self.con.execute(
            "SELECT id FROM services WHERE name=?", (name,)
        ).fetchone()["id"]

    def upsert_entity(
        self, service_id: int | None, kind: str, name: str, qualname: str,
        file_id: int | None = None, line_start: int | None = None,
        line_end: int | None = None, meta: dict | None = None,
    ) -> int:
        row = self.con.execute(
            "SELECT id FROM entities WHERE service_id IS ? AND kind=? AND qualname=?",
            (service_id, kind, qualname),
        ).fetchone()
        if row:
            self.con.execute(
                "UPDATE entities SET file_id=?, line_start=?, line_end=?, meta=?, "
                "name=?, status='active' WHERE id=?",
                (file_id, line_start, line_end, j(meta or {}), name, row["id"]),
            )
            return row["id"]
        cur = self.con.execute(
            "INSERT INTO entities(service_id, kind, name, qualname, file_id, line_start, line_end, meta) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (service_id, kind, name, qualname, file_id, line_start, line_end, j(meta or {})),
        )
        return cur.lastrowid

    def add_edge(self, src: int, dst: int, kind: str, linkage: str = "resolved", meta: dict | None = None):
        self.con.execute(
            "INSERT OR IGNORE INTO edges(src, dst, kind, linkage, meta) VALUES(?,?,?,?,?)",
            (src, dst, kind, linkage, j(meta or {})),
        )

    # -- per-file -------------------------------------------------------------

    def map_python_file(
        self, service_id: int, service_name: str, abs_path: Path, rel: str,
        env: dict[str, str], incremental: bool,
        force_test: bool = False, default_test_level: str = "e2e",
    ) -> None:
        sha = _sha(abs_path)
        self.seen_files.setdefault(service_id, set()).add(rel)
        row = self.con.execute(
            "SELECT id, sha256 FROM files WHERE service_id=? AND path=?", (service_id, rel)
        ).fetchone()
        if row and row["sha256"] == sha:
            return  # unchanged — everything about it (chunks, claims) stays valid
        changed = row is not None and row["sha256"] != sha
        if row:
            self.con.execute(
                "UPDATE files SET sha256=?, status='active' WHERE id=?", (sha, row["id"])
            )
            file_id = row["id"]
        else:
            file_id = self.con.execute(
                "INSERT INTO files(service_id, path, sha256) VALUES(?,?,?)",
                (service_id, rel, sha),
            ).lastrowid
        if changed:
            self._invalidate_file(file_id, rel)

        source = abs_path.read_text(encoding="utf-8", errors="replace")

        if is_test_file(rel) or force_test:
            tf = analyze_test_file(abs_path, rel)
            if tf:
                # test-repo files without path hints default to the configured level
                level = tf.level
                if force_test and level == "unit" and "unit" not in rel.lower():
                    level = default_test_level
                self.upsert_entity(
                    service_id, "test_file", Path(rel).name, rel, file_id,
                    meta={"level": level, "tests": tf.test_names, "imports": tf.imports},
                )
            self._store_chunks(service_name, file_id, rel, source, [])
            return

        fa = analyze_python_file(abs_path, rel, env)
        if fa.error:
            return
        self._store_analysis(service_id, service_name, file_id, fa)
        boundaries = [(f.line_start, f.line_end) for f in fa.functions + fa.classes]
        self._store_chunks(service_name, file_id, rel, source, boundaries)

    def _store_analysis(self, service_id: int, service_name: str, file_id: int, fa: FileAnalysis):
        mod_id = self.upsert_entity(
            service_id, "module", fa.module.split(".")[-1], fa.module, file_id, 1, None,
            meta={"imports": fa.imports[:50], "path": fa.path},
        )
        for c in fa.classes:
            self.upsert_entity(service_id, "class", c.name, f"{fa.module}.{c.qualname}",
                               file_id, c.line_start, c.line_end)
        for f in fa.functions:
            self.upsert_entity(service_id, "function", f.name, f"{fa.module}.{f.qualname}",
                               file_id, f.line_start, f.line_end,
                               meta={"decorators": f.decorators, "async": f.is_async})
        for r in fa.routes:
            rid = self.upsert_entity(
                service_id, "route", f"{r.method} {r.path}", f"{r.method} {r.path}",
                file_id, r.line, r.line, meta={"handler": f"{fa.module}.{r.handler}"},
            )
            self.add_edge(rid, mod_id, "handles")
        for t in fa.tables:
            tid = self.upsert_entity(service_id, "table", t.table, t.table, meta={})
            kind = "writes" if t.op in ("write", "model") else "reads"
            self.add_edge(mod_id, tid, kind)
        for jb in fa.jobs:
            self.upsert_entity(service_id, "job", jb.name.split(".")[-1],
                               f"{fa.module}.{jb.name}", file_id, jb.line, jb.line,
                               meta={"kind": jb.kind, "schedule": jb.schedule})
        for d in fa.decisions:
            self.upsert_entity(
                service_id, "decision", d.subject[:60], f"{fa.path}:{d.line}",
                file_id, d.line, d.line, meta={"kind": d.kind, "subject": d.subject},
            )
        for k in fa.kafka:
            self.kafka_sites.append({
                "service_id": service_id, "service": service_name, "module_id": mod_id,
                "op": k.op, "topic": k.topic, "raw": k.raw_expr, "line": k.line,
                "resolved": k.resolved, "file_id": file_id, "path": fa.path,
            })
        for h in fa.http_calls:
            self.http_sites.append({
                "service_id": service_id, "service": service_name, "module_id": mod_id,
                "method": h.method, "url": h.url, "host": h.host, "line": h.line, "path": fa.path,
            })

    def _store_chunks(self, service: str, file_id: int, rel: str, source: str,
                      boundaries: list[tuple[int, int]]):
        # citations of stale claims keep file/line info but drop the chunk link
        self.con.execute(
            "UPDATE citations SET chunk_id=NULL "
            "WHERE chunk_id IN (SELECT id FROM chunks WHERE file_id=?)", (file_id,),
        )
        self.con.execute("DELETE FROM chunks_fts WHERE id IN (SELECT id FROM chunks WHERE file_id=?)", (file_id,))
        self.con.execute("DELETE FROM chunks WHERE file_id=?", (file_id,))
        chunks = chunk_by_boundaries(service, rel, source, boundaries) if boundaries \
            else chunk_plain(service, rel, source)
        for ch in chunks:
            self.con.execute(
                "INSERT OR REPLACE INTO chunks(id, file_id, line_start, line_end, text) VALUES(?,?,?,?,?)",
                (ch.id, file_id, ch.line_start, ch.line_end, ch.text),
            )
            self.con.execute("INSERT INTO chunks_fts(id, text) VALUES(?,?)", (ch.id, ch.text))

    def _invalidate_file(self, file_id: int, rel: str):
        """Code changed => claims citing this file become stale for re-verification."""
        rows = self.con.execute(
            "SELECT DISTINCT claim_id FROM citations WHERE file_path=?", (rel,)
        ).fetchall()
        for r in rows:
            self.con.execute(
                "UPDATE claims SET status='stale', updated_at=? WHERE id=? AND status IN ('confirmed','unverified')",
                (now(), r["claim_id"]),
            )
        if rows:
            dbmod.log_event(self.con, "claims_stale", file=rel, count=len(rows))

    # -- cross-service --------------------------------------------------------

    def link_kafka(self):
        service_names = {
            r["name"] for r in self.con.execute("SELECT name FROM services WHERE kind='internal'")
        }
        producers: dict[str, list[dict]] = {}
        consumers: dict[str, list[dict]] = {}
        for site in self.kafka_sites:
            if site["topic"]:
                (producers if site["op"] == "produce" else consumers).setdefault(
                    site["topic"], []
                ).append(site)
            else:
                # unresolved topic — targeted LLM resolution task later; never a bug source
                self.upsert_entity(
                    site["service_id"], "kafka_dynamic", site["raw"][:60],
                    f"{site['path']}:{site['line']}", site["file_id"], site["line"], site["line"],
                    meta={"op": site["op"], "raw": site["raw"]},
                )
        for topic in sorted(set(producers) | set(consumers)):
            top_id = self.upsert_entity(
                None, "topic", topic, topic,
                meta={
                    "producers": sorted({s["service"] for s in producers.get(topic, [])}),
                    "consumers": sorted({s["service"] for s in consumers.get(topic, [])}),
                },
            )
            for s in producers.get(topic, []):
                self.add_edge(s["module_id"], top_id, "produces",
                              meta={"path": s["path"], "line": s["line"]})
            for s in consumers.get(topic, []):
                self.add_edge(top_id, s["module_id"], "consumes",
                              meta={"path": s["path"], "line": s["line"]})

    def link_externals(self):
        service_names = {
            r["name"].lower(): r["id"]
            for r in self.con.execute("SELECT id, name FROM services")
        }
        for site in self.http_sites:
            host = site["host"] or (site["url"] or "").split("/")[0] or None
            target_name = None
            if host:
                base = host.split(":")[0].split(".")[0].lower()
                target_name = base
            elif site["url"]:
                target_name = site["url"].split("/")[0].lower() or None
            if not target_name:
                continue
            if target_name in service_names:
                dst_service = service_names[target_name]
                dst = self.upsert_entity(dst_service, "module", "service", f"__service__.{target_name}")
                self.add_edge(site["module_id"], dst, "http_call",
                              meta={"method": site["method"], "url": site["url"]})
            else:
                # closed repo / third party: external boundary, observed interface only
                ext = self.upsert_entity(
                    None, "external_service", target_name, f"external:{target_name}",
                    meta={"observed_calls": []},
                )
                self.add_edge(site["module_id"], ext, "http_call",
                              meta={"method": site["method"], "url": site["url"]},
                              linkage="resolved")
        # topics nobody local consumes/produces => external party on the other side.
        # A topic we only CONSUME is an inbound boundary: some business action out
        # there produces it — stories must start from that action, not the message.
        for r in self.con.execute("SELECT id, name, meta FROM entities WHERE kind='topic'"):
            meta = dbmod.uj(r["meta"])
            if not meta.get("consumers") or not meta.get("producers"):
                meta["external_side"] = True
                if meta.get("consumers") and not meta.get("producers"):
                    meta["boundary"] = "inbound"
                elif meta.get("producers") and not meta.get("consumers"):
                    meta["boundary"] = "outbound"
                self.con.execute("UPDATE entities SET meta=? WHERE id=?", (j(meta), r["id"]))

    def apply_boundaries(self, mapping: dict[str, str]) -> None:
        """Operator-provided business meanings from boundaries.yaml — the
        highest-trust interpretation source; overrides anything the LLM drafted."""
        if not mapping:
            return
        for r in self.con.execute(
            "SELECT id, name, meta FROM entities WHERE kind IN ('topic', 'route')"
        ).fetchall():
            if r["name"] in mapping:
                meta = dbmod.uj(r["meta"])
                meta["interpretation"] = str(mapping[r["name"]])
                meta["interpretation_source"] = "operator"
                self.con.execute("UPDATE entities SET meta=? WHERE id=?", (j(meta), r["id"]))

    # -- docs -----------------------------------------------------------------

    def map_docs(self):
        docs = self.cfg.docs
        if not docs.exists():
            return
        for p in sorted(docs.rglob("*")):
            if not p.is_file() or p.suffix.lower() not in DOC_SUFFIXES:
                continue
            rel = "docs/" + str(p.relative_to(docs)).replace("\\", "/")
            sha = _sha(p)
            row = self.con.execute(
                "SELECT id, sha256 FROM files WHERE service_id IS NULL AND path=?", (rel,)
            ).fetchone()
            if row and row["sha256"] == sha:
                continue
            if row:
                self.con.execute("UPDATE files SET sha256=? WHERE id=?", (sha, row["id"]))
                file_id = row["id"]
            else:
                file_id = self.con.execute(
                    "INSERT INTO files(service_id, path, sha256) VALUES(NULL,?,?)", (rel, sha)
                ).lastrowid
            self._store_chunks("docs", file_id, rel, p.read_text(encoding="utf-8", errors="replace"), [])

    # -- priority -------------------------------------------------------------

    def prioritize(self):
        pc = self.cfg.priority
        degree: Counter = Counter()
        for e in self.con.execute("SELECT src, dst FROM edges"):
            degree[e["src"]] += 1
            degree[e["dst"]] += 1
        max_deg = max(degree.values(), default=1)
        churn_by_file = {
            r["id"]: r["churn"] for r in self.con.execute("SELECT id, churn FROM files")
        }
        max_churn = max(churn_by_file.values(), default=1) or 1
        keywords = [k.lower() for k in pc.domain_keywords]

        for e in self.con.execute(
            "SELECT id, kind, name, qualname, file_id FROM entities WHERE status='active'"
        ).fetchall():
            score = 0.0
            score += pc.w_centrality * degree.get(e["id"], 0) / max_deg
            score += pc.w_churn * churn_by_file.get(e["file_id"], 0) / max_churn
            if e["kind"] in ("route", "topic", "job"):
                score += pc.w_entrypoint
            text = f"{e['name']} {e['qualname']}".lower()
            if any(k in text for k in keywords):
                score += pc.w_keywords
            self.con.execute("UPDATE entities SET score=? WHERE id=?", (score, e["id"]))

        for s in self.con.execute("SELECT id FROM services WHERE kind='internal'").fetchall():
            top = self.con.execute(
                "SELECT AVG(score) a FROM (SELECT score FROM entities WHERE service_id=? "
                "ORDER BY score DESC LIMIT 10)", (s["id"],),
            ).fetchone()["a"]
            self.con.execute("UPDATE services SET score=? WHERE id=?", (top or 0, s["id"]))

    # -- removal detection ----------------------------------------------------

    def handle_removed(self):
        for s in self.con.execute(
            "SELECT id, name, path FROM services WHERE kind='internal' AND status='active'"
        ).fetchall():
            if s["path"] and not Path(s["path"]).exists():
                self.con.execute(
                    "UPDATE services SET status='decommissioned', updated_at=? WHERE id=?",
                    (now(), s["id"]),
                )
                self.con.execute(
                    "UPDATE claims SET status='stale', updated_at=? "
                    "WHERE service_id=? AND status IN ('confirmed','unverified')",
                    (now(), s["id"]),
                )
                dbmod.log_event(self.con, "service_decommissioned", service=s["name"])
                continue
            seen = self.seen_files.get(s["id"], set())
            for f in self.con.execute(
                "SELECT id, path FROM files WHERE service_id=? AND status='active'", (s["id"],)
            ).fetchall():
                if f["path"] not in seen:
                    self.con.execute("UPDATE files SET status='removed' WHERE id=?", (f["id"],))
                    self.con.execute(
                        "UPDATE entities SET status='removed' WHERE file_id=?", (f["id"],)
                    )
                    self._invalidate_file(f["id"], f["path"])


def run_map(cfg: Config, incremental: bool = False, skip_embeddings: bool = False) -> None:
    con = dbmod.connect(cfg.db_path)
    m = Mapper(cfg, con)
    repos = cfg.repos
    if not repos.exists():
        print(f"repos dir not found: {repos} — run `zerokb init` and add service clones")
        return

    services = [d for d in sorted(repos.iterdir()) if d.is_dir() and not d.name.startswith(".")]
    print(f"mapping {len(services)} services from {repos}")
    for svc_dir in services:
        name = cfg.discovery.service_overrides.get(svc_dir.name, svc_dir.name)
        is_test_repo = svc_dir.name in cfg.discovery.test_repos or name in cfg.discovery.test_repos
        sid = m.upsert_service(name, str(svc_dir), kind="testrepo" if is_test_repo else "internal")
        deploy = parse_deploy(svc_dir)
        if not is_test_repo:
            for cname, schedule in deploy.cronjobs:
                m.upsert_entity(sid, "job", cname, f"cron:{cname}", meta={"kind": "cronjob", "schedule": schedule})
        count = 0
        for p in sorted(svc_dir.rglob("*.py")):
            rel = str(p.relative_to(svc_dir)).replace("\\", "/")
            if _excluded(rel, cfg.discovery.exclude_globs):
                continue
            m.map_python_file(sid, name, p, rel, deploy.env, incremental,
                              force_test=is_test_repo,
                              default_test_level=cfg.discovery.test_repo_level)
            count += 1
        print(f"  {name}: {count} python files" + (" (test repo)" if is_test_repo else ""))
        con.commit()

    m.link_kafka()
    m.link_externals()
    if cfg.boundaries_path.exists():
        import yaml as _yaml

        mapping = _yaml.safe_load(cfg.boundaries_path.read_text(encoding="utf-8")) or {}
        m.apply_boundaries({str(k): str(v) for k, v in mapping.items()})
        print(f"  applied {len(mapping)} operator boundary meanings")
    m.map_docs()

    # churn
    for svc_dir in services:
        if (svc_dir / ".git").exists():
            churn = _git_churn(svc_dir)
            sid = con.execute("SELECT id FROM services WHERE path=?", (str(svc_dir),)).fetchone()
            if sid:
                for rel, c in churn.items():
                    con.execute(
                        "UPDATE files SET churn=? WHERE service_id=? AND path=?",
                        (float(c), sid["id"], rel),
                    )

    if incremental:
        m.handle_removed()
    m.prioritize()
    dbmod.set_meta(con, "last_map", now())
    con.commit()

    if not skip_embeddings:
        _embed_missing(cfg, con)
        con.commit()

    n_ent = con.execute("SELECT COUNT(*) c FROM entities WHERE status='active'").fetchone()["c"]
    n_chunks = con.execute("SELECT COUNT(*) c FROM chunks").fetchone()["c"]
    n_stale = con.execute("SELECT COUNT(*) c FROM claims WHERE status='stale'").fetchone()["c"]
    print(f"map done: {n_ent} entities, {n_chunks} chunks" + (f", {n_stale} stale claims queued for re-verification" if n_stale else ""))
    con.close()


def _embed_missing(cfg: Config, con, batch: int = 32) -> None:
    from ..llm.client import LLMError, OllamaClient

    client = OllamaClient(cfg.models)
    if not client.ping():
        print("warning: Ollama not reachable — skipping embeddings (keyword search still works)")
        return
    rows = con.execute(
        "SELECT id, text FROM chunks WHERE embedding IS NULL AND status='active'"
    ).fetchall()
    if not rows:
        return
    print(f"embedding {len(rows)} chunks...")
    for i in range(0, len(rows), batch):
        chunk_batch = rows[i : i + batch]
        try:
            vecs = client.embed([r["text"][:2000] for r in chunk_batch])
        except LLMError as e:
            print(f"warning: embedding failed ({e}) — continuing without")
            return
        for r, v in zip(chunk_batch, vecs):
            con.execute("UPDATE chunks SET embedding=? WHERE id=?", (v.tobytes(), r["id"]))
        con.commit()
