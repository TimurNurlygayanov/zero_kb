"""`zerokb map` / `zerokb update`: build the deterministic code map.

Populates services, files, entities, edges, chunks (+FTS, +embeddings) and
priority scores. Incremental mode diffs file hashes: unchanged files are
skipped, changed files invalidate the claims that cite them, removed services
are archived as decommissioned.
"""

from __future__ import annotations

import fnmatch
import hashlib
import io
import json
import re
import subprocess
import tokenize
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
DUMP_SUFFIXES = {".sql", ".csv", ".json", ".jsonl"}
MAX_TOPIC_SAMPLES = 5
MAX_TABLE_SAMPLE_CHUNKS = 3
DUMP_TABLE_RE = re.compile(
    r"(?:CREATE\s+TABLE(?:\s+IF\s+NOT\s+EXISTS)?|INSERT\s+INTO)\s+[\"'`]?([a-zA-Z_]\w*)",
    re.IGNORECASE,
)

# -- infra repos (CI / deployment / config, not services) ----------------------

# marker -> glob relative to the repo root; presence suggests an infra repo
INFRA_MARKERS = {
    "gitlab-ci": [".gitlab-ci.yml", ".gitlab-ci.yaml"],
    "github-actions": [".github/workflows/*.yml", ".github/workflows/*.yaml"],
    "jenkins": ["Jenkinsfile", "*.Jenkinsfile", "jenkins/*"],
    "helm": ["helm/**/Chart.yaml", "charts/**/Chart.yaml", "Chart.yaml"],
    "terraform": ["*.tf", "terraform/**/*.tf", "**/*.tf"],
    "ansible": ["ansible/**/*", "playbooks/*.yml", "roles/*/tasks/*.yml"],
    "kubernetes": ["k8s/**/*.yaml", "manifests/**/*.yaml", "deploy/**/*.yaml"],
    "docker-compose": ["docker-compose.yml", "docker-compose.*.yml", "compose.yaml"],
    "argocd": ["argocd/**/*.yaml", "applications/**/*.yaml"],
}

# files worth chunking in an infra repo so descriptions can cite them
INFRA_SUFFIXES = {".yml", ".yaml", ".tf", ".tfvars", ".sh", ".ps1", ".groovy",
                  ".toml", ".ini", ".cfg", ".conf", ".env", ".properties"}
INFRA_NAMES = {"dockerfile", "jenkinsfile", "makefile", "vagrantfile"}
INFRA_MAX_FILE_BYTES = 200_000


def _repo_markers(repo_dir: Path) -> list[str]:
    found = []
    for marker, globs in INFRA_MARKERS.items():
        for g in globs:
            try:
                if next(repo_dir.glob(g), None) is not None:
                    found.append(marker)
                    break
            except (OSError, NotImplementedError):
                continue
    return found


def _py_files(repo_dir: Path, exclude_globs: list[str]) -> list[str]:
    out = []
    for p in repo_dir.rglob("*.py"):
        rel = str(p.relative_to(repo_dir)).replace("\\", "/")
        if _excluded(rel, exclude_globs):
            continue
        out.append(rel)
    return out


def classify_repo(repo_dir: Path, cfg: Config) -> str:
    """'testrepo' | 'infra' | 'internal' — deterministic, overridable in config.

    A repo is infra when it carries CI/deploy/IaC markers and has (almost) no
    Python application code. Services with a helm/ dir keep counting as
    services — the Python code is the deciding signal.
    """
    name = cfg.discovery.service_overrides.get(repo_dir.name, repo_dir.name)
    if repo_dir.name in cfg.discovery.test_repos or name in cfg.discovery.test_repos:
        return "testrepo"
    if repo_dir.name in cfg.discovery.infra_repos or name in cfg.discovery.infra_repos:
        return "infra"
    py_files = _py_files(repo_dir, cfg.discovery.exclude_globs)
    tests = [r for r in py_files if is_test_file(r)]
    # a pure test suite (e.g. a separate e2e repo) is not a service
    if len(tests) >= 2 and len(tests) >= 0.8 * len(py_files):
        return "testrepo"
    markers = _repo_markers(repo_dir)
    py = len(py_files) - len(tests)
    # conservative: no app code at all, or a handful of helper scripts among
    # several kinds of infra tooling. Borderline repos stay services — force
    # with discovery.infra_repos.
    if markers and (py == 0 or (py <= 3 and len(markers) >= 2)):
        return "infra"
    return "internal"


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _excluded(rel: str, globs: list[str]) -> bool:
    rel = rel.replace("\\", "/")
    return any(fnmatch.fnmatch(rel, g) or fnmatch.fnmatch("/" + rel, g) for g in globs)


def _git_root(d: Path) -> Path | None:
    """Enclosing git repo — services may be subdirectories of one mono-repo."""
    for p in (d, *d.parents):
        if (p / ".git").exists():
            return p
    return None


def _git_churn(repo_dir: Path, path_prefix: str = "") -> Counter:
    """Commits-touching-file count; recent history weighted double."""
    churn: Counter = Counter()
    cmd = ["git", "log", "--name-only", "--format=", "-n", "500"]
    if path_prefix:
        cmd += ["--", path_prefix]
    try:
        out = subprocess.run(
            cmd, cwd=repo_dir, capture_output=True, text=True, timeout=60,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return churn
    lines = [l.strip().replace("\\", "/") for l in out.splitlines() if l.strip()]
    for i, name in enumerate(lines):
        churn[name] += 2 if i < len(lines) // 3 else 1
    return churn


def _git_head(repo_dir: Path) -> str | None:
    try:
        out = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=repo_dir, capture_output=True, text=True, timeout=30,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    return out or None


def _read_source(path: Path) -> str:
    """Decode Python source honoring BOM / PEP-263 coding declarations."""
    raw = path.read_bytes()
    try:
        enc = tokenize.detect_encoding(io.BytesIO(raw).readline)[0]
    except (SyntaxError, UnicodeDecodeError):
        enc = "utf-8-sig"
    try:
        return raw.decode(enc, errors="replace")
    except LookupError:
        return raw.decode("utf-8-sig", errors="replace")


def _dump_tables(path: Path, text: str) -> set[str]:
    """Table names a data dump refers to (lowercase, best effort)."""
    suffix = path.suffix.lower()
    names: set[str] = set()
    if suffix == ".sql":
        names.update(m.group(1).lower() for m in DUMP_TABLE_RE.finditer(text))
    elif suffix == ".csv":
        names.add(path.stem.lower())
    elif suffix in (".json", ".jsonl"):
        names.add(path.stem.lower())
        try:
            first = text.splitlines()[0] if suffix == ".jsonl" else text
            data = json.loads(first)
            if isinstance(data, dict):
                names.update(str(k).lower() for k in data)
        except (json.JSONDecodeError, IndexError):
            pass
    return names


def _external_name(host: str) -> str:
    """api.stripe.com -> 'stripe'; bare/internal hosts keep their name."""
    h = host.split(":")[0].lower().strip(".")
    labels = [l for l in h.split(".") if l]
    if len(labels) < 2 or all(l.isdigit() for l in labels):
        return h  # bare host, or an IP address
    return labels[-2]


class Mapper:
    def __init__(self, cfg: Config, con):
        self.cfg = cfg
        self.con = con
        self.kafka_sites: list[dict] = []   # cross-service resolution after all parses
        self.http_sites: list[dict] = []
        self.dict_calls: list[dict] = []    # calls passing dict literals (wrapper produce sites)
        self.table_sites: list[dict] = []   # per-function table refs, for job-anchored edges
        self.beat_schedules: list[tuple[int, str, str]] = []  # (service_id, task name, schedule)
        self.route_handlers: dict[tuple[int, str], str] = {}  # (service_id, handler qual) -> "POST /x"
        self.seen_files: dict[int, set[str]] = {}
        self.analyzed_files: set[tuple[str, str]] = set()  # (service, rel) re-parsed this run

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
        self.analyzed_files.add((service_name, rel))

        source = _read_source(abs_path)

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
            # unparseable file: no entities, but keep the text searchable/citable
            self._store_chunks(service_name, file_id, rel, source, [])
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
            self.route_handlers[(service_id, f"{fa.module}.{r.handler}")] = f"{r.method} {r.path}"
        for t in fa.tables:
            tid = self.upsert_entity(service_id, "table", t.table, t.table,
                                     meta=self._entity_meta(service_id, "table", t.table))
            kind = "writes" if t.op in ("write", "model") else "reads"
            self.add_edge(mod_id, tid, kind)
            if t.func:
                self.table_sites.append({
                    "service_id": service_id, "table_id": tid, "kind": kind,
                    "func": f"{fa.module}.{t.func}", "path": fa.path, "line": t.line,
                })
        for jb in fa.jobs:
            meta = {"kind": jb.kind, "schedule": jb.schedule}
            if jb.schedule is None:
                # keep a schedule learned elsewhere (beat config, earlier map)
                meta["schedule"] = self._entity_meta(service_id, "job", f"{fa.module}.{jb.name}").get("schedule")
            self.upsert_entity(service_id, "job", jb.name.split(".")[-1],
                               f"{fa.module}.{jb.name}", file_id, jb.line, jb.line,
                               meta=meta)
        for task_name, sched in fa.beat_schedules:
            self.beat_schedules.append((service_id, task_name, sched))
        for dc in fa.dict_calls:
            self.dict_calls.append({
                "service_id": service_id, "service": service_name, "module_id": mod_id,
                "callee": dc.callee, "fields": dc.fields, "line": dc.line,
                "func": f"{fa.module}.{dc.func}" if dc.func else None,
                "file_id": file_id, "path": fa.path,
            })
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
                "fields": k.payload_fields, "param": k.param,
                "func": f"{fa.module}.{k.func}" if k.func else None,
            })
        for h in fa.http_calls:
            self.http_sites.append({
                "service_id": service_id, "service": service_name, "module_id": mod_id,
                "method": h.method, "url": h.url, "host": h.host, "line": h.line, "path": fa.path,
            })

    def map_infra_repo(self, service_id: int, name: str, repo_dir: Path,
                       internal_names: list[str]) -> int:
        """Chunk an infra repo's CI/deploy/config files and link it to the
        services it references by name. Returns files mapped."""
        managed: set[str] = set()
        count = 0
        for p in sorted(repo_dir.rglob("*")):
            if not p.is_file():
                continue
            rel = str(p.relative_to(repo_dir)).replace("\\", "/")
            if _excluded(rel, self.cfg.discovery.exclude_globs):
                continue
            if (p.suffix.lower() not in INFRA_SUFFIXES
                    and p.name.lower() not in INFRA_NAMES
                    and p.suffix.lower() != ".py"):
                continue
            if p.stat().st_size > INFRA_MAX_FILE_BYTES:
                continue
            sha = _sha(p)
            self.seen_files.setdefault(service_id, set()).add(rel)
            row = self.con.execute(
                "SELECT id, sha256 FROM files WHERE service_id=? AND path=?",
                (service_id, rel),
            ).fetchone()
            source = p.read_text(encoding="utf-8", errors="replace")
            low = source.lower()
            managed.update(n for n in internal_names if n.lower() in low)
            count += 1
            if row and row["sha256"] == sha:
                continue
            if row:
                self.con.execute(
                    "UPDATE files SET sha256=?, status='active' WHERE id=?", (sha, row["id"])
                )
                file_id = row["id"]
                self._invalidate_file(file_id, rel)
            else:
                file_id = self.con.execute(
                    "INSERT INTO files(service_id, path, sha256) VALUES(?,?,?)",
                    (service_id, rel, sha),
                ).lastrowid
            self._store_chunks(name, file_id, rel, source, [])

        repo_id = self.upsert_entity(
            service_id, "repo", name, f"repo:{name}",
            meta={"markers": _repo_markers(repo_dir), "manages": sorted(managed)},
        )
        for svc in sorted(managed):
            dst = self._service_anchor(svc)
            if dst:
                self.add_edge(repo_id, dst, "configures")
        return count

    def _entity_meta(self, service_id: int | None, kind: str, qualname: str) -> dict:
        """Current meta of an entity, {} when absent — for merge-style upserts."""
        row = self.con.execute(
            "SELECT meta FROM entities WHERE service_id IS ? AND kind=? AND qualname=?",
            (service_id, kind, qualname),
        ).fetchone()
        return dbmod.uj(row["meta"]) if row else {}

    def _job_entity(self, service_id: int, func_qual: str | None) -> int | None:
        """Job entity id when func_qual is a scheduled function."""
        if not func_qual:
            return None
        row = self.con.execute(
            "SELECT id FROM entities WHERE service_id=? AND kind='job' AND qualname=? "
            "AND status='active'", (service_id, func_qual),
        ).fetchone()
        return row["id"] if row else None

    def _trigger_for(self, service_id: int, func_qual: str | None) -> str | None:
        """What causes func_qual to run: 'POST /orders', 'interval: 300s', ..."""
        if not func_qual:
            return None
        route = self.route_handlers.get((service_id, func_qual))
        if route:
            return route
        row = self.con.execute(
            "SELECT name, meta FROM entities WHERE service_id=? AND kind='job' AND qualname=? "
            "AND status='active'", (service_id, func_qual),
        ).fetchone()
        if row:
            return dbmod.uj(row["meta"]).get("schedule") or f"job {row['name']}"
        return None

    def _service_anchor(self, service_name: str) -> int | None:
        """A stable per-service entity that cross-repo edges can point at."""
        row = self.con.execute(
            "SELECT id FROM services WHERE name=?", (service_name,)
        ).fetchone()
        if row is None:
            return None
        return self.upsert_entity(
            row["id"], "module", "service", f"__service__.{service_name}"
        )

    def _store_chunks(self, service: str, file_id: int, rel: str, source: str,
                      boundaries: list[tuple[int, int]]):
        chunks = chunk_by_boundaries(service, rel, source, boundaries) if boundaries \
            else chunk_plain(service, rel, source)
        # ids are content hashes: chunks whose text survived keep their id,
        # citations and embedding; only citations of gone chunks lose the link
        # (they keep file/line info)
        old = {
            r["id"]: r["embedding"]
            for r in self.con.execute("SELECT id, embedding FROM chunks WHERE file_id=?", (file_id,))
        }
        gone = [cid for cid in old if cid not in {ch.id for ch in chunks}]
        if gone:
            q = ",".join("?" * len(gone))
            self.con.execute(f"UPDATE citations SET chunk_id=NULL WHERE chunk_id IN ({q})", gone)
        self.con.execute("DELETE FROM chunks_fts WHERE id IN (SELECT id FROM chunks WHERE file_id=?)", (file_id,))
        self.con.execute("DELETE FROM chunks WHERE file_id=?", (file_id,))
        for ch in chunks:
            self.con.execute(
                "INSERT OR REPLACE INTO chunks(id, file_id, line_start, line_end, text, embedding) "
                "VALUES(?,?,?,?,?,?)",
                (ch.id, file_id, ch.line_start, ch.line_end, ch.text, old.get(ch.id)),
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

    def link_jobs(self):
        """Attach beat schedules to job entities; anchor table access on jobs."""
        for sid, task_name, sched in self.beat_schedules:
            for r in self.con.execute(
                "SELECT id, meta FROM entities WHERE service_id=? AND kind='job' AND name=? "
                "AND status='active'", (sid, task_name),
            ).fetchall():
                meta = dbmod.uj(r["meta"])
                meta["schedule"] = sched
                self.con.execute("UPDATE entities SET meta=? WHERE id=?", (j(meta), r["id"]))
        # reads/writes inside a scheduled function also anchor on the job entity,
        # so chains like "table -> job -> topic" stay walkable
        for t in self.table_sites:
            jid = self._job_entity(t["service_id"], t["func"])
            if jid:
                self.add_edge(jid, t["table_id"], t["kind"],
                              meta={"path": t["path"], "line": t["line"]})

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
        # one level of indirection: calls into a wrapper function whose payload
        # parameter reaches producer.send() count as produce sites of its topic
        wrappers = {
            (s["service_id"], s["func"].rsplit(".", 1)[-1]): s
            for s in self.kafka_sites
            if s["op"] == "produce" and s["param"] and s["func"] and s["topic"]
        }
        for dc in self.dict_calls:
            w = wrappers.get((dc["service_id"], dc["callee"]))
            if w:
                producers.setdefault(w["topic"], []).append({**dc, "topic": w["topic"]})
        for topic in sorted(set(producers) | set(consumers)):
            meta = self._entity_meta(None, "topic", topic)
            meta["producers"] = sorted({s["service"] for s in producers.get(topic, [])})
            meta["consumers"] = sorted({s["service"] for s in consumers.get(topic, [])})
            self._merge_topic_samples(meta, producers.get(topic, []))
            top_id = self.upsert_entity(None, "topic", topic, topic, meta=meta)
            for s in producers.get(topic, []):
                self.add_edge(s["module_id"], top_id, "produces",
                              meta={"path": s["path"], "line": s["line"]})
                jid = self._job_entity(s["service_id"], s.get("func"))
                if jid:
                    self.add_edge(jid, top_id, "produces",
                                  meta={"path": s["path"], "line": s["line"]})
            for s in consumers.get(topic, []):
                self.add_edge(top_id, s["module_id"], "consumes",
                              meta={"path": s["path"], "line": s["line"]})
                jid = self._job_entity(s["service_id"], s.get("func"))
                if jid:
                    self.add_edge(top_id, jid, "consumes",
                                  meta={"path": s["path"], "line": s["line"]})

    def _merge_topic_samples(self, meta: dict, sites: list[dict]) -> None:
        """Payload samples + publish triggers, merged so re-maps never lose them.
        Samples from files re-parsed this run are replaced, others kept."""
        samples = [s for s in meta.get("samples", [])
                   if (s.get("producer"), s.get("file")) not in self.analyzed_files]
        seen = {j(s.get("fields", {})) for s in samples}
        for s in sites:
            if not s.get("fields"):
                continue
            key = j(s["fields"])
            if key in seen:
                continue
            seen.add(key)
            samples.append({"fields": s["fields"], "producer": s["service"],
                            "file": s["path"], "line": s["line"]})
        if samples:
            meta["samples"] = samples[:MAX_TOPIC_SAMPLES]
        triggers = set(meta.get("publish_triggers", []))
        for s in sites:
            t = self._trigger_for(s["service_id"], s.get("func"))
            if t:
                triggers.add(t)
        if triggers:
            meta["publish_triggers"] = sorted(triggers)

    def link_externals(self):
        service_names = {
            r["name"].lower(): r["id"]
            for r in self.con.execute("SELECT id, name FROM services")
        }
        for site in self.http_sites:
            host = site["host"] or (site["url"] or "").split("/")[0] or None
            target_name = None
            if host:
                first = host.split(":")[0].split(".")[0].lower()
                # k8s-style hosts resolve to a known service by first label;
                # everything else keeps its registrable domain (stripe, twilio)
                target_name = first if first in service_names else _external_name(host)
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

    # -- reference data dumps -------------------------------------------------

    def map_data_samples(self):
        """Test-env DB dumps (.sql/.csv/.json/.jsonl): chunked for search and
        linked to table entities as low-trust reference context — never claims."""
        root = self.cfg.data_samples
        if not root.exists():
            return
        for p in sorted(root.rglob("*")):
            if not p.is_file() or p.suffix.lower() not in DUMP_SUFFIXES:
                continue
            rel = "data_samples/" + str(p.relative_to(root)).replace("\\", "/")
            sha = _sha(p)
            text = p.read_text(encoding="utf-8", errors="replace")
            row = self.con.execute(
                "SELECT id, sha256 FROM files WHERE service_id IS NULL AND path=?", (rel,)
            ).fetchone()
            if row:
                file_id = row["id"]
                if row["sha256"] != sha:
                    self.con.execute("UPDATE files SET sha256=? WHERE id=?", (sha, file_id))
                    self._store_chunks("data_samples", file_id, rel, text, [])
            else:
                file_id = self.con.execute(
                    "INSERT INTO files(service_id, path, sha256) VALUES(NULL,?,?)", (rel, sha)
                ).lastrowid
                self._store_chunks("data_samples", file_id, rel, text, [])
            chunk_ids = [r["id"] for r in self.con.execute(
                "SELECT id FROM chunks WHERE file_id=? ORDER BY line_start", (file_id,)
            )]
            for tname in _dump_tables(p, text):
                self._link_dump_to_table(tname, chunk_ids)

    def _link_dump_to_table(self, table: str, chunk_ids: list[str]) -> None:
        for r in self.con.execute(
            "SELECT id, meta FROM entities WHERE kind='table' AND lower(name)=? "
            "AND status='active'", (table.lower(),),
        ).fetchall():
            meta = dbmod.uj(r["meta"])
            merged = list(dict.fromkeys(meta.get("sample_chunk_ids", []) + chunk_ids))
            if not merged:
                continue
            # drop ids whose chunks are gone (a dump changed content)
            q = ",".join("?" * len(merged))
            alive = {c["id"] for c in self.con.execute(
                f"SELECT id FROM chunks WHERE id IN ({q})", merged)}
            meta["sample_chunk_ids"] = [c for c in merged if c in alive][:MAX_TABLE_SAMPLE_CHUNKS]
            self.con.execute("UPDATE entities SET meta=? WHERE id=?", (j(meta), r["id"]))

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
            "SELECT id, name, path FROM services WHERE kind IN ('internal','infra') AND status='active'"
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

    # a data_samples dir living inside repos_dir holds reference dumps, not a service
    repo_dirs = [d for d in sorted(repos.iterdir())
                 if d.is_dir() and not d.name.startswith(".") and d.name != cfg.data_samples.name]
    kinds = {d.name: classify_repo(d, cfg) for d in repo_dirs}
    internal_names = [
        cfg.discovery.service_overrides.get(d.name, d.name)
        for d in repo_dirs if kinds[d.name] == "internal"
    ]
    print(f"mapping {len(repo_dirs)} repos from {repos}")
    # register every service row first: infra repos link to services by name,
    # regardless of directory order
    sids = {
        d.name: m.upsert_service(
            cfg.discovery.service_overrides.get(d.name, d.name), str(d), kind=kinds[d.name]
        )
        for d in repo_dirs
    }
    for svc_dir in repo_dirs:
        name = cfg.discovery.service_overrides.get(svc_dir.name, svc_dir.name)
        kind = kinds[svc_dir.name]
        sid = sids[svc_dir.name]
        if kind == "infra":
            count = m.map_infra_repo(sid, name, svc_dir, internal_names)
            print(f"  {name}: {count} config/CI files (infra repo)")
            con.commit()
            continue
        is_test_repo = kind == "testrepo"
        deploy = parse_deploy(svc_dir)
        if not is_test_repo:
            for cname, schedule in deploy.cronjobs:
                m.upsert_entity(sid, "job", cname, f"cron:{cname}", meta={"kind": "cronjob", "schedule": schedule})
            for dep in sorted(set(deploy.depends_on)):
                dep_name = cfg.discovery.service_overrides.get(str(dep), str(dep))
                if dep_name == name or dep_name not in internal_names:
                    continue
                src = m._service_anchor(name)
                dst = m._service_anchor(dep_name)
                if src and dst:
                    m.add_edge(src, dst, "depends_on")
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

    m.link_jobs()
    m.link_kafka()
    m.link_externals()
    if cfg.boundaries_path.exists():
        import yaml as _yaml

        mapping = _yaml.safe_load(cfg.boundaries_path.read_text(encoding="utf-8")) or {}
        m.apply_boundaries({str(k): str(v) for k, v in mapping.items()})
        print(f"  applied {len(mapping)} operator boundary meanings")
    m.map_docs()
    m.map_data_samples()

    # churn + git commit — services may live in their own clone or as
    # subdirectories of one mono-repo; walk up to the enclosing .git
    heads: dict[Path, str | None] = {}
    for svc_dir in repo_dirs:
        root = _git_root(svc_dir)
        if root is None:
            continue
        sid = con.execute("SELECT id FROM services WHERE path=?", (str(svc_dir),)).fetchone()
        if not sid:
            continue
        prefix = str(svc_dir.relative_to(root)).replace("\\", "/")
        prefix = "" if prefix == "." else prefix + "/"
        churn = _git_churn(root, prefix.rstrip("/"))
        for rel, c in churn.items():
            if prefix:
                if not rel.startswith(prefix):
                    continue
                rel = rel[len(prefix):]
            con.execute(
                "UPDATE files SET churn=? WHERE service_id=? AND path=?",
                (float(c), sid["id"], rel),
            )
        if root not in heads:
            heads[root] = _git_head(root)
        if heads[root]:
            con.execute(
                "UPDATE files SET git_commit=? WHERE service_id=?", (heads[root], sid["id"])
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
