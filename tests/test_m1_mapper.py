from pathlib import Path

import pytest

from zerokb import db as dbmod
from zerokb.config import Config, DiscoveryConfig
from zerokb.mapper.python_ast import analyze_python_file
from zerokb.mapper.run import run_map
from zerokb.mapper.tests_map import classify_level, is_test_file
from zerokb.index.search import fts_search, get_chunks, render_chunks

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "shopdemo"


DISCOVERY = DiscoveryConfig(test_repos=["e2e-tests"])


@pytest.fixture
def mapped(workspace):
    cfg = Config(workspace_dir=workspace, repos_dir=FIXTURES, discovery=DISCOVERY)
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
