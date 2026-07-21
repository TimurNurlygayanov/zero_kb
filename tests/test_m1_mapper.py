from pathlib import Path

import numpy as np
import pytest

from zerokb import db as dbmod
from zerokb.config import Config, DiscoveryConfig
from zerokb.mapper.deploy import parse_deploy
from zerokb.mapper.python_ast import analyze_python_file
from zerokb.mapper.run import _external_name, _read_source, classify_repo, run_map
from zerokb.mapper.tests_map import classify_level, is_test_file
from zerokb.index.chunker import chunk_by_boundaries
from zerokb.index.search import fts_search, get_chunks, render_chunks, vector_search

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "shopdemo"


DISCOVERY = DiscoveryConfig(test_repos=["e2e-tests"])


@pytest.fixture
def mapped(workspace):
    cfg = Config(workspace_dir=workspace, repos_dir=FIXTURES, discovery=DISCOVERY,
                 data_samples_dir=FIXTURES / "data_samples")
    run_map(cfg, skip_embeddings=True)
    con = dbmod.connect(cfg.db_path)
    yield cfg, con
    con.close()


def test_ast_analysis_routes_and_kafka():
    path = FIXTURES / "orders-service" / "app" / "main.py"
    fa = analyze_python_file(path, "app/main.py", env={})
    routes = {(r.method, r.path) for r in fa.routes}
    assert ("POST", "/orders") in routes
    assert ("GET", "/orders/{order_id}") in routes
    assert any(h.host == "billing-api:8080" or (h.url and "billing" in h.url) for h in fa.http_calls) or any(
        "BILLING" in c for c in fa.constants
    )
    # decision points: branch on billing response status
    assert any(d.kind == "status_code" for d in fa.decisions)


def test_ast_env_resolution():
    path = FIXTURES / "orders-service" / "app" / "events.py"
    fa = analyze_python_file(path, "app/events.py", env={"ORDER_EVENTS_TOPIC": "order-events"})
    produced = [k for k in fa.kafka if k.op == "produce"]
    assert produced and produced[0].topic == "order-events" and produced[0].resolved


def test_test_file_classification():
    assert is_test_file("tests/unit/test_orders.py")
    assert classify_level("tests/unit/test_orders.py", [], "") == "unit"
    assert classify_level("tests/e2e/test_flow.py", [], "") == "e2e"
    assert classify_level("tests/test_x.py", ["testcontainers"], "") == "integration"


def test_map_end_to_end(mapped):
    cfg, con = mapped
    services = {r["name"] for r in con.execute("SELECT name FROM services WHERE kind='internal'")}
    assert services == {"orders-service", "notifications-service"}

    # the e2e suite is a test repo, not a service
    trepo = con.execute("SELECT * FROM services WHERE name='e2e-tests'").fetchone()
    assert trepo["kind"] == "testrepo"
    e2e_files = con.execute(
        "SELECT meta FROM entities WHERE service_id=? AND kind='test_file'", (trepo["id"],)
    ).fetchall()
    assert e2e_files
    assert all(dbmod.uj(f["meta"])["level"] == "e2e" for f in e2e_files)

    # the deploy repo is auto-classified infra: markers + no python app code
    infra = con.execute("SELECT * FROM services WHERE name='deploy-config'").fetchone()
    assert infra["kind"] == "infra"
    repo = con.execute(
        "SELECT meta FROM entities WHERE service_id=? AND kind='repo'", (infra["id"],)
    ).fetchone()
    meta_repo = dbmod.uj(repo["meta"])
    assert meta_repo["manages"] == ["notifications-service", "orders-service"]
    assert {"gitlab-ci", "helm"} <= set(meta_repo["markers"])
    # its CI/config files are chunked so descriptions can cite them
    n_chunks = con.execute(
        "SELECT COUNT(*) c FROM chunks c JOIN files f ON f.id=c.file_id "
        "WHERE f.service_id=?", (infra["id"],),
    ).fetchone()["c"]
    assert n_chunks > 0
    # and it is linked to the services it manages
    n_edges = con.execute(
        "SELECT COUNT(*) c FROM edges WHERE kind='configures'").fetchone()["c"]
    assert n_edges == 2

    # topic linked across services with both producer and consumer
    topic = con.execute("SELECT * FROM entities WHERE kind='topic' AND name='order-events'").fetchone()
    assert topic is not None
    meta = dbmod.uj(topic["meta"])
    assert meta["producers"] == ["orders-service"]
    assert meta["consumers"] == ["notifications-service"]

    # external service detected from outbound http with no matching local service
    externals = {r["name"] for r in con.execute("SELECT name FROM entities WHERE kind='external_service'")}
    assert "mail-api" in externals

    # tables found from raw SQL
    tables = {r["name"] for r in con.execute("SELECT name FROM entities WHERE kind='table'")}
    assert "orders" in tables and "customers" in tables

    # routes, jobs, decisions, test files
    kinds = {r["kind"] for r in con.execute("SELECT DISTINCT kind FROM entities")}
    assert {"route", "job", "decision", "test_file", "module", "function"} <= kinds

    # chunks + FTS work
    hits = fts_search(con, "publish order event", limit=5)
    assert hits
    rendered = render_chunks(get_chunks(con, [hits[0][0]]))
    assert "[chunk " in rendered

    # priority: routes/topics score above plain functions on average
    top = con.execute(
        "SELECT kind FROM entities WHERE status='active' ORDER BY score DESC LIMIT 5"
    ).fetchall()
    assert any(r["kind"] in ("route", "topic", "job") for r in top)


def test_inbound_boundary_and_operator_meaning(mapped, workspace):
    cfg, con = mapped
    # consumed-only topic is flagged as an inbound boundary
    t = con.execute(
        "SELECT meta FROM entities WHERE kind='topic' AND name='iam-user-registered'"
    ).fetchone()
    assert t is not None
    meta = dbmod.uj(t["meta"])
    assert meta.get("boundary") == "inbound" and meta.get("external_side")

    # operator-provided meaning in boundaries.yaml wins and is marked as such
    (workspace / "boundaries.yaml").write_text(
        "iam-user-registered: A user registered a new account\n", encoding="utf-8"
    )
    run_map(cfg, skip_embeddings=True)
    meta = dbmod.uj(con.execute(
        "SELECT meta FROM entities WHERE kind='topic' AND name='iam-user-registered'"
    ).fetchone()["meta"])
    assert meta["interpretation"] == "A user registered a new account"
    assert meta["interpretation_source"] == "operator"


def test_remap_same_code_is_safe(mapped):
    """Re-running `zerokb map` on an unchanged repo must not touch claims or chunks."""
    cfg, con = mapped
    con.execute("INSERT INTO claims(type, text, status, created_at) VALUES('behavior','x','confirmed',0)")
    chunk = con.execute("SELECT id FROM chunks LIMIT 1").fetchone()["id"]
    cid = con.execute("SELECT last_insert_rowid() i").fetchone()["i"]
    con.execute(
        "INSERT INTO citations(claim_id, chunk_id, quote, valid) VALUES(?,?, 'q', 1)",
        (cid, chunk),
    )
    con.commit()
    run_map(cfg, skip_embeddings=True)  # full re-map, nothing changed
    assert con.execute("SELECT status FROM claims WHERE id=?", (cid,)).fetchone()["status"] == "confirmed"
    assert con.execute("SELECT chunk_id FROM citations WHERE claim_id=?", (cid,)).fetchone()["chunk_id"] == chunk


def test_incremental_update_marks_stale(mapped, workspace):
    cfg, con = mapped
    # plant a confirmed claim citing a file, then change the file and re-map
    con.execute("INSERT INTO claims(type, text, status, created_at) VALUES('behavior','x','confirmed',0)")
    cid = con.execute("SELECT last_insert_rowid() i").fetchone()["i"]
    con.execute(
        "INSERT INTO citations(claim_id, chunk_id, quote, file_path, valid) "
        "VALUES(?, NULL, 'q', 'app/mailer.py', 1)", (cid,),
    )
    con.commit()

    # copy fixture to tmp so we can safely modify it
    import shutil

    repos2 = workspace.parent / "repos2"
    shutil.copytree(FIXTURES, repos2)
    mailer = repos2 / "notifications-service" / "app" / "mailer.py"
    mailer.write_text(mailer.read_text(encoding="utf-8") + "\n# changed\n", encoding="utf-8")

    cfg2 = Config(workspace_dir=cfg.workspace_dir, repos_dir=repos2, discovery=DISCOVERY)
    run_map(cfg2, incremental=True, skip_embeddings=True)
    status = con.execute("SELECT status FROM claims WHERE id=?", (cid,)).fetchone()["status"]
    assert status == "stale"


def test_function_local_topics_do_not_bleed(tmp_path):
    src = (
        "from kafka import KafkaProducer\n\n"
        'TOPIC = "module-topic"\n'
        "producer = KafkaProducer()\n\n\n"
        "def send_a():\n"
        '    topic = "a-topic"\n'
        '    producer.send(topic, b"x")\n\n\n'
        "def send_b():\n"
        '    topic = "b-topic"\n'
        '    producer.send(topic, b"x")\n\n\n'
        "def send_module():\n"
        '    producer.send(TOPIC, b"x")\n'
    )
    p = tmp_path / "m.py"
    p.write_text(src, encoding="utf-8")
    fa = analyze_python_file(p, "m.py", env={})
    assert "topic" not in fa.constants
    topics = [k.topic for k in fa.kafka if k.op == "produce"]
    assert "module-topic" in topics
    # function-local `topic` vars stay unresolved instead of last-write-wins
    assert topics.count(None) == 2


def test_non_kafka_send_is_not_a_topic(tmp_path):
    src = (
        "def notify(websocket, email, queue):\n"
        '    websocket.send("msg")\n'
        '    email.send("hello")\n'
        '    queue.send("job")\n'
    )
    p = tmp_path / "ws.py"
    p.write_text(src, encoding="utf-8")
    fa = analyze_python_file(p, "ws.py", env={})
    assert fa.kafka == []
    # producer-ish call target still counts, even without an import
    p2 = tmp_path / "prod.py"
    p2.write_text('def go(producer):\n    producer.send("t")\n', encoding="utf-8")
    fa2 = analyze_python_file(p2, "prod.py", env={})
    assert [(k.op, k.topic) for k in fa2.kafka] == [("produce", "t")]


def test_external_host_names():
    assert _external_name("api.stripe.com") == "stripe"
    assert _external_name("api.twilio.com") == "twilio"
    assert _external_name("mail-api:9000") == "mail-api"
    assert _external_name("10.0.0.1") == "10.0.0.1"


def test_syntax_error_file_still_chunked(workspace, tmp_path):
    repos = tmp_path / "repos_broken"
    (repos / "svc-a" / "app").mkdir(parents=True)
    (repos / "svc-a" / "app" / "broken.py").write_text(
        "def broken(:\n    pass\n", encoding="utf-8"
    )
    cfg = Config(workspace_dir=workspace, repos_dir=repos)
    run_map(cfg, skip_embeddings=True)
    con = dbmod.connect(cfg.db_path)
    n = con.execute(
        "SELECT COUNT(*) c FROM chunks c JOIN files f ON f.id=c.file_id "
        "WHERE f.path='app/broken.py'"
    ).fetchone()["c"]
    con.close()
    assert n > 0


def test_bom_file_parses(tmp_path):
    p = tmp_path / "bom.py"
    p.write_bytes('TOPIC = "t"\n\n\ndef handler():\n    return TOPIC\n'.encode("utf-8-sig"))
    fa = analyze_python_file(p, "bom.py", env={})
    assert fa.error is None
    assert any(f.name == "handler" for f in fa.functions)
    assert fa.constants.get("TOPIC") == "t"
    assert _read_source(p).startswith("TOPIC")  # BOM stripped from chunk text


def test_vector_search_skips_dim_mismatch(con):
    fid = con.execute(
        "INSERT INTO files(service_id, path, sha256) VALUES(NULL, 'x.py', 'h')"
    ).lastrowid
    good = np.ones(4, dtype=np.float32)
    bad = np.ones(8, dtype=np.float32)
    for cid, vec in (("c1", good), ("c2", bad)):
        con.execute(
            "INSERT INTO chunks(id, file_id, line_start, line_end, text, embedding) "
            "VALUES(?,?,1,2,'a',?)", (cid, fid, vec.tobytes()),
        )
    res = vector_search(con, np.ones(4, dtype=np.float32))
    assert [cid for cid, _ in res] == ["c1"]


def test_helm_leaf_flattening_scoped(tmp_path):
    svc = tmp_path / "svc"
    (svc / "helm").mkdir(parents=True)
    (svc / "helm" / "values.yaml").write_text(
        "env:\n  FOO_TOPIC: foo-events\nservice:\n  url: http://internal\n",
        encoding="utf-8",
    )
    info = parse_deploy(svc)
    assert info.env["FOO_TOPIC"] == "foo-events"
    assert info.env["service.url"] == "http://internal"  # dotted key kept
    assert "url" not in info.env and "URL" not in info.env


def test_depends_on_edges(workspace, tmp_path):
    repos = tmp_path / "repos_dep"
    for svc in ("svc-a", "svc-b"):
        (repos / svc).mkdir(parents=True)
        (repos / svc / "app.py").write_text("def main():\n    pass\n", encoding="utf-8")
    (repos / "svc-a" / "docker-compose.yml").write_text(
        "services:\n  svc-a:\n    image: a\n    depends_on:\n      - svc-b\n",
        encoding="utf-8",
    )
    cfg = Config(workspace_dir=workspace, repos_dir=repos)
    run_map(cfg, skip_embeddings=True)
    con = dbmod.connect(cfg.db_path)
    n = con.execute("SELECT COUNT(*) c FROM edges WHERE kind='depends_on'").fetchone()["c"]
    con.close()
    assert n == 1


def test_chunk_ids_survive_line_shift():
    fn_text = "def f():\n    return 1"
    src1 = "import os\n\n\n" + fn_text + "\n"
    src2 = "import sys\nimport os\n\n\n" + fn_text + "\n"
    ids1 = {c.text: c.id for c in chunk_by_boundaries("svc", "a.py", src1, [(4, 5)])}
    ids2 = {c.text: c.id for c in chunk_by_boundaries("svc", "a.py", src2, [(5, 6)])}
    assert ids1[fn_text] == ids2[fn_text]
    # identical texts within one file still get distinct ids
    dup = "def a():\n    pass\n\n\ndef a():\n    pass\n"
    chunks = chunk_by_boundaries("svc", "d.py", dup, [(1, 2), (5, 6)])
    assert len({c.id for c in chunks}) == len(chunks)


def test_testrepo_autodetected(workspace):
    cfg = Config(workspace_dir=workspace, repos_dir=FIXTURES)  # no test_repos config
    assert classify_repo(FIXTURES / "e2e-tests", cfg) == "testrepo"
    assert classify_repo(FIXTURES / "orders-service", cfg) == "internal"
    assert classify_repo(FIXTURES / "deploy-config", cfg) == "infra"


def test_router_prefix_combining(tmp_path):
    src = (
        "from fastapi import APIRouter\n\n"
        'router = APIRouter(prefix="/orders")\n\n\n'
        '@router.get("/{order_id}")\n'
        "def get_order(order_id: int):\n    return {}\n\n\n"
        '@router.post("")\n'
        "def create_order():\n    return {}\n"
    )
    p = tmp_path / "r.py"
    p.write_text(src, encoding="utf-8")
    fa = analyze_python_file(p, "r.py", env={})
    routes = {(r.method, r.path) for r in fa.routes}
    assert ("GET", "/orders/{order_id}") in routes
    assert ("POST", "/orders") in routes


def test_topic_samples_and_triggers(mapped):
    cfg, con = mapped
    meta = dbmod.uj(con.execute(
        "SELECT meta FROM entities WHERE kind='topic' AND name='order-events'"
    ).fetchone()["meta"])
    samples = meta["samples"]
    assert 1 <= len(samples) <= 5
    # wrapper call in the POST /orders handler: publish_order_event({"id": ..., "status": "new"})
    s = next(s for s in samples if s["fields"].get("status") == "new")
    assert set(s["fields"]) == {"id", "status"}
    assert s["producer"] == "orders-service"
    assert s["file"] == "app/main.py" and isinstance(s["line"], int)
    # dedupe: identical field-sets appear once
    keys = [dbmod.j(s["fields"]) for s in samples]
    assert len(keys) == len(set(keys))
    # what triggers publishing: routes and the reconciler schedule
    triggers = meta["publish_triggers"]
    assert "POST /orders" in triggers
    assert "interval: 300s" in triggers


def test_payload_shape_direct(tmp_path):
    src = (
        "from kafka import KafkaProducer\n\n"
        'SOURCE = "shop"\n'
        "producer = KafkaProducer()\n\n\n"
        "def send(order_id, user):\n"
        '    producer.send("t", {"id": order_id, "src": SOURCE, "label": f"o-{order_id}",\n'
        '                        "extra": {"n": 1}, "user": user.name})\n'
    )
    p = tmp_path / "m.py"
    p.write_text(src, encoding="utf-8")
    fa = analyze_python_file(p, "m.py", env={})
    produced = [k for k in fa.kafka if k.op == "produce"]
    assert produced[0].payload_fields == {
        "id": "<order_id>", "src": "shop", "label": "<dynamic>",
        "extra": {"n": 1}, "user": "<field>",
    }


def test_data_samples_linked(mapped):
    cfg, con = mapped
    # the dump dir inside repos_dir is not mapped as a service
    assert con.execute(
        "SELECT COUNT(*) c FROM services WHERE name='data_samples'").fetchone()["c"] == 0
    # dump text is chunked and searchable
    n = con.execute(
        "SELECT COUNT(*) c FROM chunks c JOIN files f ON f.id=c.file_id "
        "WHERE f.path LIKE 'data_samples/%'").fetchone()["c"]
    assert n > 0
    # table entity carries the dump chunk ids, capped at 3
    meta = dbmod.uj(con.execute(
        "SELECT meta FROM entities WHERE kind='table' AND name='orders'"
    ).fetchone()["meta"])
    ids = meta["sample_chunk_ids"]
    assert ids and len(ids) <= 3
    text = con.execute("SELECT text FROM chunks WHERE id=?", (ids[0],)).fetchone()["text"]
    assert "INSERT INTO orders" in text
    # reference only: no claims were created from the dump
    assert con.execute("SELECT COUNT(*) c FROM claims").fetchone()["c"] == 0


def test_reads_edges_and_job_schedules(mapped):
    cfg, con = mapped
    jobs = {
        r["name"]: r for r in con.execute(
            "SELECT id, name, meta FROM entities WHERE kind='job' AND status='active'")
    }
    # apscheduler decorator schedule
    rec = jobs["republish_stuck_orders"]
    assert dbmod.uj(rec["meta"])["schedule"] == "interval: 300s"
    # celery beat schedule matched to the shared_task by name
    dig = jobs["send_daily_digest"]
    assert dbmod.uj(dig["meta"])["schedule"] == "cron 0 6 * * *"

    tables = {r["name"]: r["id"] for r in con.execute(
        "SELECT id, name FROM entities WHERE kind='table'")}
    topic = con.execute(
        "SELECT id FROM entities WHERE kind='topic' AND name='order-events'").fetchone()["id"]

    def edge(src, dst, kind):
        return con.execute(
            "SELECT COUNT(*) c FROM edges WHERE src=? AND dst=? AND kind=?",
            (src, dst, kind)).fetchone()["c"]

    # chain: orders(table) <- reads <- job -> produces -> order-events(topic)
    assert edge(rec["id"], tables["orders"], "reads") == 1
    assert edge(rec["id"], topic, "produces") == 1
    # digest job reads the customers table
    assert edge(dig["id"], tables["customers"], "reads") == 1


def test_new_meta_survives_remap(mapped):
    cfg, con = mapped
    run_map(cfg, skip_embeddings=True)  # nothing changed
    topic = dbmod.uj(con.execute(
        "SELECT meta FROM entities WHERE kind='topic' AND name='order-events'"
    ).fetchone()["meta"])
    assert topic.get("samples") and topic.get("publish_triggers")
    table = dbmod.uj(con.execute(
        "SELECT meta FROM entities WHERE kind='table' AND name='orders'"
    ).fetchone()["meta"])
    assert table.get("sample_chunk_ids")
    job = dbmod.uj(con.execute(
        "SELECT meta FROM entities WHERE kind='job' AND name='republish_stuck_orders'"
    ).fetchone()["meta"])
    assert job.get("schedule") == "interval: 300s"


def test_add_job_schedule(tmp_path):
    src = (
        "from apscheduler.schedulers.blocking import BlockingScheduler\n\n"
        "scheduler = BlockingScheduler()\n\n\n"
        "def poll():\n    pass\n\n\n"
        'scheduler.add_job(poll, "interval", minutes=5)\n'
    )
    p = tmp_path / "s.py"
    p.write_text(src, encoding="utf-8")
    fa = analyze_python_file(p, "s.py", env={})
    assert [(jb.name, jb.schedule) for jb in fa.jobs] == [("poll", "interval: 300s")]


def test_fstring_sql_tables(tmp_path):
    src = (
        'TABLE = "orders"\n\n\n'
        "def q(cur, tbl):\n"
        '    cur.execute(f"SELECT * FROM {TABLE} WHERE id = 1")\n'
        '    cur.execute(f"SELECT * FROM {tbl} WHERE id = 1")\n'
        '    cur.execute("DELETE FROM " + tbl)\n'
    )
    p = tmp_path / "sql.py"
    p.write_text(src, encoding="utf-8")
    fa = analyze_python_file(p, "sql.py", env={})
    tables = {(t.table, t.op) for t in fa.tables}
    assert ("orders", "read") in tables       # f-string resolved via module constant
    assert ("dynamic", "read") in tables      # unresolvable f-string
    assert ("dynamic", "write") in tables     # string concatenation
