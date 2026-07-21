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
KAFKA_LIBS = {"kafka", "aiokafka", "confluent_kafka", "faust"}
HTTP_LIBS = {"requests", "httpx", "session", "client", "http", "aiohttp"}
JOB_DECORATORS = {"task", "shared_task", "periodic_task", "scheduled_job", "on_event", "repeat_every"}
SQL_TABLE_RE = re.compile(
    r"\b(?:FROM|INTO|UPDATE|JOIN|TABLE)\s+([a-zA-Z_][\w]*(?:\.[\w]+)?)", re.IGNORECASE
)
SQL_HINT_RE = re.compile(r"\b(SELECT|INSERT|UPDATE|DELETE|CREATE|ALTER)\b", re.IGNORECASE)
SQL_START_RE = re.compile(r"\s*(SELECT|INSERT|UPDATE|DELETE)\b", re.IGNORECASE)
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
    payload_fields: dict | None = None  # dict-literal payload shape, best effort
    param: str | None = None            # payload comes from this function parameter
    func: str | None = None             # enclosing function qualname


@dataclass
class TableRef:
    table: str
    op: str              # model | read | write
    line: int
    func: str | None = None             # enclosing function qualname


@dataclass
class DictCall:
    """A call passing a dict literal — candidate produce-wrapper call site."""
    callee: str          # called function name (last attribute component)
    fields: dict
    line: int
    func: str | None     # enclosing function qualname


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
    dict_calls: list[DictCall] = field(default_factory=list)
    beat_schedules: list[tuple[str, str]] = field(default_factory=list)  # (task name, schedule)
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


def _leading_str(node: ast.AST) -> str | None:
    """Leading constant text of a JoinedStr / string concatenation."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr) and node.values:
        return _leading_str(node.values[0])
    if isinstance(node, ast.BinOp):
        return _leading_str(node.left)
    return None


def _dict_shape(node: ast.Dict, resolve, depth: int = 0) -> dict | None:
    """Best-effort payload shape of a dict literal with constant string keys.

    Constants keep their value, f-strings become '<dynamic>', bare variables
    '<name>', anything else '<field>'; nested dicts recurse."""
    if depth > 3:
        return None
    fields: dict = {}
    for k, v in zip(node.keys, node.values):
        if not (isinstance(k, ast.Constant) and isinstance(k.value, str)):
            return None
        if isinstance(v, ast.Dict):
            fields[k.value] = _dict_shape(v, resolve, depth + 1) or "<dynamic>"
        elif isinstance(v, ast.Constant):
            val = v.value
            fields[k.value] = val if isinstance(val, (str, int, float, bool)) or val is None else str(val)
        else:
            s = resolve(v)
            if s is not None:
                fields[k.value] = s
            elif isinstance(v, ast.JoinedStr):
                fields[k.value] = "<dynamic>"
            elif isinstance(v, ast.Name):
                fields[k.value] = f"<{v.id}>"
            else:
                fields[k.value] = "<field>"
    return fields


def _payload_name(node: ast.AST) -> str | None:
    """The variable a payload expression derives from: json.dumps(x).encode() -> x."""
    while True:
        if isinstance(node, ast.Call):
            if node.args:
                node = node.args[0]
            elif isinstance(node.func, ast.Attribute):
                node = node.func.value
            else:
                return None
        elif isinstance(node, ast.Attribute):
            node = node.value
        elif isinstance(node, ast.Name):
            return node.id
        else:
            return None


INTERVAL_KWS = ("weeks", "days", "hours", "minutes", "seconds")
CRON_KWS = ("minute", "hour", "day", "month", "day_of_week", "day_of_month", "month_of_year")


def _schedule_str(trigger: str | None, kws: dict[str, ast.AST]) -> str | None:
    """'interval: 300s' / 'cron 0 6 * * *' from scheduler kwargs, when static."""
    def const(name):
        v = kws.get(name)
        return v.value if isinstance(v, ast.Constant) else None

    if trigger == "interval" or (trigger is None and any(k in kws for k in INTERVAL_KWS)):
        mult = {"weeks": 604800, "days": 86400, "hours": 3600, "minutes": 60, "seconds": 1}
        total = sum(v * f for k, f in mult.items()
                    if isinstance((v := const(k)), (int, float)) and not isinstance(v, bool))
        return f"interval: {int(total)}s" if total else "interval"
    if trigger == "cron" or (trigger is None and any(k in kws for k in CRON_KWS)):
        def cf(*names):
            for n in names:
                v = const(n)
                if v is not None:
                    return str(v)
            return "*"
        return (f"cron {cf('minute')} {cf('hour')} {cf('day', 'day_of_month')} "
                f"{cf('month', 'month_of_year')} {cf('day_of_week')}")
    return None


def _schedule_from_value(node: ast.AST) -> str | None:
    """Schedule from a crontab(...) call or a plain number of seconds."""
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
        return f"interval: {int(node.value)}s"
    if isinstance(node, ast.Call) and _name_of(node.func).rsplit(".", 1)[-1] == "crontab":
        return _schedule_str("cron", {kw.arg: kw.value for kw in node.keywords if kw.arg})
    return None


class _Visitor(ast.NodeVisitor):
    def __init__(self, fa: FileAnalysis, env: dict[str, str]):
        self.fa = fa
        self.env = env
        self.stack: list[str] = []
        self.scopes: list[str] = []  # "class" | "func", parallel to stack
        self.func_stack: list[tuple[str, set[str]]] = []  # (qualname, param names)
        self.kafka_import = False
        self.routers: dict[str, str] = {}  # module-level APIRouter name -> prefix

    # -- helpers --------------------------------------------------------------

    def _qual(self, name: str) -> str:
        return ".".join([*self.stack, name])

    def _func(self) -> str | None:
        return self.func_stack[-1][0] if self.func_stack else None

    def _resolve(self, node: ast.AST) -> str | None:
        return _str_value(node, self.fa.constants, self.env)

    # -- constants ------------------------------------------------------------

    def visit_Assign(self, node: ast.Assign):
        # module or class level only — never function-local variables
        if "func" not in self.scopes and len(self.scopes) <= 1:
            val = self._resolve(node.value)
            if val is not None:
                for t in node.targets:
                    if isinstance(t, ast.Name):
                        self.fa.constants[t.id] = val
                    # SQLAlchemy model: __tablename__ = "orders"
                    if isinstance(t, ast.Name) and t.id == "__tablename__":
                        self.fa.tables.append(TableRef(val, "model", node.lineno))
            elif (isinstance(node.value, ast.Call)
                    and _name_of(node.value.func).rsplit(".", 1)[-1] == "APIRouter"):
                prefix = ""
                for kw in node.value.keywords:
                    if kw.arg == "prefix":
                        prefix = self._resolve(kw.value) or ""
                for t in node.targets:
                    if isinstance(t, ast.Name):
                        self.routers[t.id] = prefix
            # celery beat: app.conf.beat_schedule = {"name": {"task": ..., "schedule": ...}}
            for t in node.targets:
                if (isinstance(t, ast.Attribute) and t.attr == "beat_schedule"
                        and isinstance(node.value, ast.Dict)):
                    self._extract_beat(node.value)
        self.generic_visit(node)

    def _extract_beat(self, sched_dict: ast.Dict):
        for v in sched_dict.values:
            if not isinstance(v, ast.Dict):
                continue
            entry = {k.value: ev for k, ev in zip(v.keys, v.values)
                     if isinstance(k, ast.Constant)}
            task = entry.get("task")
            sched = _schedule_from_value(entry.get("schedule")) if "schedule" in entry else None
            if isinstance(task, ast.Constant) and isinstance(task.value, str) and sched:
                self.fa.beat_schedules.append((task.value.rsplit(".", 1)[-1], sched))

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
        self._extract_job(node, qual)
        args = node.args
        params = {a.arg for a in args.posonlyargs + args.args + args.kwonlyargs}
        self.stack.append(node.name)
        self.scopes.append("func")
        self.func_stack.append((qual, params))
        self.generic_visit(node)
        self.stack.pop()
        self.scopes.pop()
        self.func_stack.pop()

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
        self.scopes.append("class")
        self.generic_visit(node)
        self.stack.pop()
        self.scopes.pop()

    # -- routes / jobs from decorators ----------------------------------------

    def _extract_route(self, node, qual: str):
        for d in node.decorator_list:
            if not isinstance(d, ast.Call):
                continue
            fn = _name_of(d.func)
            method = fn.rsplit(".", 1)[-1]
            if method in ROUTE_METHODS and d.args:
                path = self._resolve(d.args[0])
                if path is None:
                    continue
                prefix = self.routers.get(fn.rsplit(".", 1)[0], "")
                if prefix:
                    path = prefix.rstrip("/") + ("/" + path.lstrip("/") if path.lstrip("/") else "")
                if path.startswith("/"):
                    http_method = method.upper() if method != "route" else "ANY"
                    for kw in d.keywords:
                        if kw.arg == "methods":
                            vals = [self._resolve(e) for e in getattr(kw.value, "elts", [])]
                            http_method = ",".join(v for v in vals if v) or http_method
                    self.fa.routes.append(Route(http_method, path, qual, node.lineno))

    def _extract_job(self, node, qual: str):
        for d in node.decorator_list:
            tail = _name_of(d).rsplit(".", 1)[-1]
            if tail not in JOB_DECORATORS:
                continue
            kind = "celery" if "task" in tail else "scheduler"
            schedule = None
            if isinstance(d, ast.Call):
                kws = {kw.arg: kw.value for kw in d.keywords if kw.arg}
                if "run_every" in kws:  # celery periodic_task
                    schedule = _schedule_from_value(kws["run_every"])
                else:  # apscheduler scheduled_job("interval", seconds=N) / repeat_every(seconds=N)
                    trigger = None
                    if d.args and isinstance(d.args[0], ast.Constant) and isinstance(d.args[0].value, str):
                        trigger = d.args[0].value
                    schedule = _schedule_str(trigger, kws)
            self.fa.jobs.append(JobDef(qual, kind, schedule, node.lineno))
            return

    # -- calls: kafka, sql, http ----------------------------------------------

    def visit_Call(self, node: ast.Call):
        fn = _name_of(node.func)
        tail = fn.rsplit(".", 1)[-1]
        base = fn.split(".", 1)[0].lower()
        low = fn.lower()
        # only treat send/subscribe-style calls as Kafka when the file gives
        # evidence: a kafka import, or a producer/consumer-ish call target
        kafkaish = self.kafka_import or "produc" in low or "consum" in low or "kafka" in low

        # kafka produce: producer.send("topic", ...)
        if tail in PRODUCE_ATTRS and node.args and kafkaish:
            topic = self._resolve(node.args[0])
            payload = node.args[1] if len(node.args) > 1 else None
            if payload is None:
                payload = next((kw.value for kw in node.keywords if kw.arg == "value"), None)
            fields = param = None
            if isinstance(payload, ast.Dict):
                fields = _dict_shape(payload, self._resolve)
            elif payload is not None:
                # payload derives from a parameter => this function is a produce wrapper
                name = _payload_name(payload)
                if name and self.func_stack and name in self.func_stack[-1][1]:
                    param = name
            self.fa.kafka.append(
                KafkaOp("produce", topic, ast.unparse(node.args[0])[:80], node.lineno,
                        topic is not None, payload_fields=fields, param=param, func=self._func())
            )
        # kafka consume: KafkaConsumer("t1", "t2"), consumer.subscribe([...])
        elif tail in CONSUME_HINTS and kafkaish:
            for a in node.args:
                topic = self._resolve(a)
                if topic is not None or isinstance(a, (ast.Name, ast.Attribute)):
                    self.fa.kafka.append(
                        KafkaOp("consume", topic, ast.unparse(a)[:80], node.lineno,
                                topic is not None, func=self._func())
                    )
        elif tail == "subscribe" and kafkaish:
            for a in node.args:
                elts = getattr(a, "elts", [a])
                for e in elts:
                    topic = self._resolve(e)
                    self.fa.kafka.append(
                        KafkaOp("consume", topic, ast.unparse(e)[:80], node.lineno,
                                topic is not None, func=self._func())
                    )
        # apscheduler: scheduler.add_job(func, "interval", seconds=300)
        elif tail == "add_job" and node.args:
            target = node.args[0]
            fname = target.id if isinstance(target, ast.Name) else \
                target.attr if isinstance(target, ast.Attribute) else None
            if fname:
                kws = {kw.arg: kw.value for kw in node.keywords if kw.arg}
                trigger = self._resolve(node.args[1]) if len(node.args) > 1 else None
                if trigger is None and "trigger" in kws:
                    trigger = self._resolve(kws["trigger"])
                self.fa.jobs.append(
                    JobDef(fname, "scheduler", _schedule_str(trigger, kws), node.lineno)
                )

        # dict-literal argument => candidate call into a produce wrapper
        for a in node.args:
            if isinstance(a, ast.Dict):
                shape = _dict_shape(a, self._resolve)
                if shape:
                    self.fa.dict_calls.append(DictCall(tail, shape, node.lineno, self._func()))
                break

        # raw SQL in any call argument (literal, f-string or concatenation)
        for a in list(node.args) + [kw.value for kw in node.keywords]:
            s = a.value if isinstance(a, ast.Constant) and isinstance(a.value, str) else None
            dynamic = False
            if s is None and isinstance(a, (ast.JoinedStr, ast.BinOp)):
                s = self._resolve(a)
                if s is None:
                    lead = _leading_str(a)
                    if lead and SQL_START_RE.match(lead):
                        s, dynamic = lead, True
            if s and SQL_HINT_RE.search(s):
                op = "write" if re.search(r"\b(INSERT|UPDATE|DELETE|CREATE|ALTER)\b", s, re.I) else "read"
                found = False
                for m in SQL_TABLE_RE.finditer(s):
                    self.fa.tables.append(TableRef(m.group(1).lower(), op, node.lineno, func=self._func()))
                    found = True
                if dynamic and not found:
                    self.fa.tables.append(TableRef("dynamic", op, node.lineno, func=self._func()))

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


def _scoped_assigns(tree: ast.Module):
    """Assigns at module or class level only — never function-local ones."""
    def walk(node, class_depth):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                continue
            if isinstance(child, ast.ClassDef):
                if class_depth == 0:
                    yield from walk(child, 1)
                continue
            if isinstance(child, ast.Assign):
                yield child
            yield from walk(child, class_depth)
    yield from walk(tree, 0)


def analyze_python_file(path: Path, rel_path: str, env: dict[str, str] | None = None) -> FileAnalysis:
    module = rel_path.replace("\\", "/").removesuffix(".py").replace("/", ".")
    fa = FileAnalysis(path=rel_path, module=module)
    try:
        # bytes: ast.parse honors PEP-263 coding declarations and strips BOMs
        src = path.read_bytes()
        tree = ast.parse(src)
    except (SyntaxError, ValueError, OSError) as e:
        fa.error = f"{type(e).__name__}: {e}"
        return fa
    # two passes so module constants defined later still resolve
    collector = _Visitor(fa, env or {})
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            if any(a.name.split(".")[0] in KAFKA_LIBS for a in node.names):
                collector.kafka_import = True
        elif isinstance(node, ast.ImportFrom):
            if node.module and node.module.split(".")[0] in KAFKA_LIBS:
                collector.kafka_import = True
    for node in _scoped_assigns(tree):
        val = _str_value(node.value, fa.constants, env or {})
        if val is not None:
            for t in node.targets:
                if isinstance(t, ast.Name):
                    fa.constants[t.id] = val
    collector.visit(tree)
    return fa
