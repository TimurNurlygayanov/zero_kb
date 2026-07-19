"""Single-pass AST analysis of one Python file.

Collects, deterministically and without any LLM:
- modules / classes / functions (entities)
- HTTP routes (FastAPI / Flask / aiohttp decorators)
- Kafka produce/consume sites, with topic-name resolution through module
  constants and environment variables (unresolved => linkage 'dynamic')
- DB tables (SQLAlchemy __tablename__, raw SQL string literals)
- outbound HTTP calls (requests/httpx/aiohttp patterns)
- periodic jobs (celery / APScheduler decorators)
- decision points: if/match on external-ish data (feeds branch models later)
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass, field
from pathlib import Path

ROUTE_METHODS = {"get", "post", "put", "delete", "patch", "head", "options", "route"}
PRODUCE_ATTRS = {"send", "send_and_wait", "produce", "publish"}
CONSUME_HINTS = {"KafkaConsumer", "AIOKafkaConsumer", "Consumer"}
HTTP_LIBS = {"requests", "httpx", "session", "client", "http", "aiohttp"}
JOB_DECORATORS = {"task", "shared_task", "periodic_task", "scheduled_job", "on_event", "repeat_every"}
SQL_TABLE_RE = re.compile(
    r"\b(?:FROM|INTO|UPDATE|JOIN|TABLE)\s+([a-zA-Z_][\w]*(?:\.[\w]+)?)", re.IGNORECASE
)
SQL_HINT_RE = re.compile(r"\b(SELECT|INSERT|UPDATE|DELETE|CREATE|ALTER)\b", re.IGNORECASE)
URL_RE = re.compile(r"https?://([^/\s\"']+)")


@dataclass
class Func:
    qualname: str
    name: str
    line_start: int
    line_end: int
    is_async: bool = False
    decorators: list[str] = field(default_factory=list)
    calls: list[str] = field(default_factory=list)


@dataclass
class Route:
    method: str
    path: str
    handler: str
    line: int


@dataclass
class KafkaOp:
    op: str              # produce | consume
    topic: str | None    # resolved name, or None
    raw_expr: str        # source expression for diagnostics
    line: int
    resolved: bool


@dataclass
class TableRef:
    table: str
    op: str              # model | read | write
    line: int


@dataclass
class HttpCall:
    method: str
    url: str | None      # literal / resolved URL or None
    host: str | None
    line: int


@dataclass
class JobDef:
    name: str
    kind: str            # celery | scheduler | other
    schedule: str | None
    line: int


@dataclass
class Decision:
    subject: str         # textual condition subject, e.g. "resp.status_code"
    line: int
    kind: str            # status_code | payload_field | exception | state_field | match


@dataclass
class FileAnalysis:
    path: str
    module: str
    imports: list[str] = field(default_factory=list)
    functions: list[Func] = field(default_factory=list)
    classes: list[Func] = field(default_factory=list)
    routes: list[Route] = field(default_factory=list)
    kafka: list[KafkaOp] = field(default_factory=list)
    tables: list[TableRef] = field(default_factory=list)
    http_calls: list[HttpCall] = field(default_factory=list)
    jobs: list[JobDef] = field(default_factory=list)
    decisions: list[Decision] = field(default_factory=list)
    constants: dict[str, str] = field(default_factory=dict)  # NAME -> str value
    env_reads: list[str] = field(default_factory=list)
    error: str | None = None


def _name_of(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return f"{_name_of(node.value)}.{node.attr}"
    if isinstance(node, ast.Call):
        return _name_of(node.func)
    return ""


def _str_value(node: ast.AST, constants: dict[str, str], env: dict[str, str]) -> str | None:
    """Resolve a node to a string through literals, constants, env, f-strings."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        return constants.get(node.id)
    if isinstance(node, ast.Attribute):  # settings.KAFKA_TOPIC style
        return constants.get(node.attr)
    if isinstance(node, ast.Call):
        fn = _name_of(node.func)
        # os.environ.get("X", "default") / os.getenv("X", "default")
        if fn.endswith(("environ.get", "getenv")) and node.args:
            key = _str_value(node.args[0], constants, env)
            if key and key in env:
                return env[key]
            if len(node.args) > 1:
                return _str_value(node.args[1], constants, env)
    if isinstance(node, ast.Subscript):  # os.environ["X"]
        base = _name_of(node.value)
        if base.endswith("environ"):
            key = _str_value(node.slice, constants, env)
            if key and key in env:
                return env[key]
    if isinstance(node, ast.JoinedStr):
        parts = []
        for v in node.values:
            if isinstance(v, ast.Constant):
                parts.append(str(v.value))
            else:
                inner = _str_value(v.value, constants, env) if isinstance(v, ast.FormattedValue) else None
                if inner is None:
                    return None
                parts.append(inner)
        return "".join(parts)
    return None


class _Visitor(ast.NodeVisitor):
    def __init__(self, fa: FileAnalysis, env: dict[str, str]):
        self.fa = fa
        self.env = env
        self.stack: list[str] = []

    # -- helpers --------------------------------------------------------------

    def _qual(self, name: str) -> str:
        return ".".join([*self.stack, name])

    def _resolve(self, node: ast.AST) -> str | None:
        return _str_value(node, self.fa.constants, self.env)

    # -- constants ------------------------------------------------------------

    def visit_Assign(self, node: ast.Assign):
        if not self.stack or len(self.stack) == 1:  # module or class level
            val = self._resolve(node.value)
            if val is not None:
                for t in node.targets:
                    if isinstance(t, ast.Name):
                        self.fa.constants[t.id] = val
                    # SQLAlchemy model: __tablename__ = "orders"
                    if isinstance(t, ast.Name) and t.id == "__tablename__":
                        self.fa.tables.append(TableRef(val, "model", node.lineno))
        self.generic_visit(node)

    def visit_Import(self, node: ast.Import):
        self.fa.imports.extend(a.name for a in node.names)

    def visit_ImportFrom(self, node: ast.ImportFrom):
        if node.module:
            self.fa.imports.append(node.module)

    # -- defs -----------------------------------------------------------------

    def _handle_def(self, node, is_async: bool):
        qual = self._qual(node.name)
        decos = [_name_of(d) for d in node.decorator_list]
        f = Func(qual, node.name, node.lineno, getattr(node, "end_lineno", node.lineno),
                 is_async, decos)
        self.fa.functions.append(f)
        self._extract_route(node, qual)
        self._extract_job(node, qual, decos)
        self.stack.append(node.name)
        self.generic_visit(node)
        self.stack.pop()

    def visit_FunctionDef(self, node):
        self._handle_def(node, False)

    def visit_AsyncFunctionDef(self, node):
        self._handle_def(node, True)

    def visit_ClassDef(self, node: ast.ClassDef):
        qual = self._qual(node.name)
        self.fa.classes.append(
            Func(qual, node.name, node.lineno, getattr(node, "end_lineno", node.lineno))
        )
        self.stack.append(node.name)
        self.generic_visit(node)
        self.stack.pop()

    # -- routes / jobs from decorators ----------------------------------------

    def _extract_route(self, node, qual: str):
        for d in node.decorator_list:
            if not isinstance(d, ast.Call):
                continue
            fn = _name_of(d.func)
            method = fn.rsplit(".", 1)[-1]
            if method in ROUTE_METHODS and d.args:
                path = self._resolve(d.args[0])
                if path and path.startswith("/"):
                    http_method = method.upper() if method != "route" else "ANY"
                    for kw in d.keywords:
                        if kw.arg == "methods":
                            vals = [self._resolve(e) for e in getattr(kw.value, "elts", [])]
                            http_method = ",".join(v for v in vals if v) or http_method
                    self.fa.routes.append(Route(http_method, path, qual, node.lineno))

    def _extract_job(self, node, qual: str, decos: list[str]):
        for d in decos:
            tail = d.rsplit(".", 1)[-1]
            if tail in JOB_DECORATORS:
                kind = "celery" if "task" in tail else "scheduler"
                self.fa.jobs.append(JobDef(qual, kind, None, node.lineno))
                return

    # -- calls: kafka, sql, http ----------------------------------------------

    def visit_Call(self, node: ast.Call):
        fn = _name_of(node.func)
        tail = fn.rsplit(".", 1)[-1]
        base = fn.split(".", 1)[0].lower()

        # kafka produce: producer.send("topic", ...)
        if tail in PRODUCE_ATTRS and node.args and ("produc" in fn.lower() or tail in {"send", "send_and_wait"}):
            topic = self._resolve(node.args[0])
            self.fa.kafka.append(
                KafkaOp("produce", topic, ast.unparse(node.args[0])[:80], node.lineno, topic is not None)
            )
        # kafka consume: KafkaConsumer("t1", "t2"), consumer.subscribe([...])
        elif tail in CONSUME_HINTS:
            for a in node.args:
                topic = self._resolve(a)
                if topic is not None or isinstance(a, (ast.Name, ast.Attribute)):
                    self.fa.kafka.append(
                        KafkaOp("consume", topic, ast.unparse(a)[:80], node.lineno, topic is not None)
                    )
        elif tail == "subscribe":
            for a in node.args:
                elts = getattr(a, "elts", [a])
                for e in elts:
                    topic = self._resolve(e)
                    self.fa.kafka.append(
                        KafkaOp("consume", topic, ast.unparse(e)[:80], node.lineno, topic is not None)
                    )

        # raw SQL in any call argument
        for a in list(node.args) + [kw.value for kw in node.keywords]:
            s = a.value if isinstance(a, ast.Constant) and isinstance(a.value, str) else None
            if s and SQL_HINT_RE.search(s):
                op = "write" if re.search(r"\b(INSERT|UPDATE|DELETE|CREATE|ALTER)\b", s, re.I) else "read"
                for m in SQL_TABLE_RE.finditer(s):
                    self.fa.tables.append(TableRef(m.group(1).lower(), op, node.lineno))

        # outbound http: requests.get(url), client.post(url), session.request(...)
        if tail in {"get", "post", "put", "delete", "patch", "request"} and base in HTTP_LIBS and node.args:
            url = self._resolve(node.args[0])
            host = None
            if url:
                m = URL_RE.search(url)
                host = m.group(1) if m else None
            self.fa.http_calls.append(HttpCall(tail.upper(), url, host, node.lineno))

        self.generic_visit(node)

    # -- decision points -------------------------------------------------------

    def _decision_from_expr(self, expr: ast.AST, line: int):
        text = ""
        try:
            text = ast.unparse(expr)[:120]
        except Exception:
            return
        low = text.lower()
        if "status_code" in low or "status" in low and ("==" in text or "in " in low):
            kind = "status_code" if "status_code" in low else "state_field"
            self.fa.decisions.append(Decision(text, line, kind))
        elif re.search(r"\.get\(|\[[\"']\w+[\"']\]", text) and ("==" in text or "is " in low or "not " in low):
            self.fa.decisions.append(Decision(text, line, "payload_field"))

    def visit_If(self, node: ast.If):
        self._decision_from_expr(node.test, node.lineno)
        self.generic_visit(node)

    def visit_Match(self, node):
        try:
            subj = ast.unparse(node.subject)[:120]
        except Exception:
            subj = "?"
        self.fa.decisions.append(Decision(subj, node.lineno, "match"))
        self.generic_visit(node)

    def visit_Try(self, node: ast.Try):
        for h in node.handlers:
            name = _name_of(h.type) if h.type is not None else "Exception"
            self.fa.decisions.append(Decision(f"except {name}", h.lineno, "exception"))
        self.generic_visit(node)


def analyze_python_file(path: Path, rel_path: str, env: dict[str, str] | None = None) -> FileAnalysis:
    module = rel_path.replace("\\", "/").removesuffix(".py").replace("/", ".")
    fa = FileAnalysis(path=rel_path, module=module)
    try:
        src = path.read_text(encoding="utf-8", errors="replace")
        tree = ast.parse(src)
    except (SyntaxError, OSError) as e:
        fa.error = f"{type(e).__name__}: {e}"
        return fa
    # two passes so module constants defined later still resolve
    collector = _Visitor(fa, env or {})
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            val = _str_value(node.value, fa.constants, env or {})
            if val is not None:
                for t in node.targets:
                    if isinstance(t, ast.Name):
                        fa.constants[t.id] = val
    collector.visit(tree)
    return fa
