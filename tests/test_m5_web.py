"""Web UI + static export tests on a fully-built fixture knowledge base."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from zerokb.config import Config, DiscoveryConfig, VerificationConfig
from zerokb.mapper.run import run_map
from zerokb.tasks.orchestrator import Orchestrator
from zerokb.web.app import create_app
from zerokb.web.export import export_static

from .fakellm import FakeClient

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "shopdemo"


@pytest.fixture(scope="module")
def built_kb(tmp_path_factory):
    ws = tmp_path_factory.mktemp("ws")
    from zerokb.sandbox import set_allowed_roots

    set_allowed_roots(ws)
    cfg = Config(
        workspace_dir=ws, repos_dir=FIXTURES,
        verification=VerificationConfig(k_low=1, k_high=1, k_bug=2, canary_rate=0.0),
        discovery=DiscoveryConfig(test_repos=["e2e-tests"]),
    )
    run_map(cfg, skip_embeddings=True)
    orch = Orchestrator(cfg)
    fake = FakeClient(cfg.models)
    orch.client = fake
    orch.ctx.client = fake
    import zerokb.tasks.orchestrator as om

    original_sleep = om.time.sleep
    om.time.sleep = lambda s: None
    try:
        orch.run(max_hours=0.2)
    finally:
        om.time.sleep = original_sleep
    orch.con.close()
    return cfg


def test_live_pages(built_kb):
    client = TestClient(create_app(built_kb))
    for path in ["/", "/stories", "/tests", "/coverage", "/bugs", "/claims", "/ask",
                 "/service/orders-service", "/glossary", "/api/status"]:
        r = client.get(path)
        assert r.status_code == 200, path
    # dashboard shows both services but NOT the test repo;
    # the infra repo appears in its own section, not among services
    home = client.get("/").text
    assert "orders-service" in home and "notifications-service" in home
    assert "e2e-tests" not in home
    assert "deploy-config" in home and "Infrastructure" in home
    # infra repo page: labeled, links to the services it manages
    infra = client.get("/service/deploy-config").text
    assert "not a service" in infra and 'href="/service/orders-service"' in infra
    # glossary page renders the verified term with evidence
    gloss = client.get("/glossary").text
    assert "orders" in gloss and 'id="t-orders"' in gloss and "/chunk/" in gloss
    # verified glossary terms are linked inside the service description
    svc_desc = client.get("/service/orders-service").text
    assert 'class="term"' in svc_desc and "#t-orders" in svc_desc
    # the description is a structured narrative: sections + bullets render as
    # HTML, and the raw facts list is collapsed into an evidence appendix
    assert "<h3>Order lifecycle</h3>" in svc_desc
    assert "<li>" in svc_desc
    assert "<details>" in svc_desc and "Verified facts" in svc_desc
    # service page links artifacts to their detail anchors
    svc = client.get("/service/orders-service").text
    assert 'href="/stories#US-' in svc
    # inline SVG dependency graph with clickable neighbor boxes
    assert 'class="depgraph"' in svc and 'class="gbox' in svc
    # evidence popovers carry the cited quote
    assert 'class="ev-pop"' in svc
    # live dashboard: poller script + extended stats
    home_live = client.get("/").text
    assert 'src="/static/dashboard.js?v=' in home_live
    assert 'data-stat="tasks_per_hour"' in home_live and "citations rejected" in home_live
    assert client.get("/static/dashboard.js").status_code == 200
    st = client.get("/api/status").json()
    assert {"tasks_per_hour_by_role", "stale_claims", "citations",
            "recent_refutations"} <= set(st)
    # stories/tests pages carry the service filter dropdown and tagged cards
    # (which services have artifacts is pipeline-dependent, so only /stories
    # is pinned to a concrete service name)
    for page in ("/stories", "/tests"):
        html = client.get(page).text
        assert 'id="svc-filter"' in html, page
        assert '<option value="' in html, page
        assert 'data-services="' in html, page
        assert 'class="flow-group"' in html, page
    assert '<option value="orders-service">' in client.get("/stories").text
    # coverage page: summary stats + clickable heat map cells
    cov = client.get("/coverage").text
    assert "Heat map" in cov and 'class="cell' in cov and 'href="/stories#US-' in cov
    # per-service coverage table + service filter over heat map and gap lists
    assert "By service" in cov
    assert 'href="/service/orders-service"' in cov
    assert 'id="svc-filter"' in cov
    assert '<div class="heatrow" data-services="' in cov
    assert '<tr data-services="' in cov
    # bugs page carries a trigger and evidence links
    bugs = client.get("/bugs").text
    assert "How to trigger it" in bugs and "/chunk/" in bugs
    # a cited chunk resolves
    import re

    m = re.search(r'href="/chunk/([0-9a-f]{12})', bugs)
    assert m
    assert client.get(f"/chunk/{m.group(1)}").status_code == 200
    # claims filter works
    assert client.get("/claims?status=confirmed").status_code == 200
    assert client.get("/service/nope").status_code == 404


def test_feedback_endpoints(built_kb):
    import re

    client = TestClient(create_app(built_kb))
    # every live page ships the double-shift capture script
    assert 'src="/static/feedback.js?v=' in client.get("/").text
    assert client.get("/static/feedback.js").status_code == 200

    # selection on a service page -> queued (no Ollama in tests), quote stored
    r = client.post("/feedback", json={
        "selected": "It owns the orders table.",
        "instruction": "This is wrong — drop it.",
        "url": "/service/orders-service",
    })
    assert r.status_code == 200 and r.json()["status"] == "queued"
    page = client.get("/service/orders-service").text
    assert "This is wrong — drop it." in page
    assert "It owns the orders table." in page  # the selected quote is shown
    # ... and lands on the dashboard review list with a page link
    home = client.get("/").text
    assert "Review feedback" in home and 'href="/service/orders-service"' in home

    # selection on a non-service page is saved as general feedback
    r = client.post("/feedback", json={
        "selected": "some claim text", "instruction": "", "url": "/claims"})
    assert r.json()["status"] == "saved"

    # dismiss removes it from the page and from future prompts
    fid = re.search(r'action="/feedback/(\d+)/dismiss"', page).group(1)
    client.post(f"/feedback/{fid}/dismiss", data={"back": "/service/orders-service"})
    assert "This is wrong — drop it." not in client.get("/service/orders-service").text

    # empty payloads are ignored
    assert client.post("/feedback", json={"selected": "", "instruction": "",
                                          "url": "/x"}).json()["status"] == "ignored"


def test_topic_pages_and_flow_diagrams(built_kb):
    """Topic detail pages: producers/consumers, publish triggers, sample
    messages, and scenarios with the flow's sequence diagram — live + static.
    Diagrams render only from steps_structured/chain; absent otherwise."""
    from zerokb import db as dbmod
    from zerokb.db import j, uj
    from zerokb.web import data as D

    client = TestClient(create_app(built_kb))
    con = dbmod.connect(built_kb.db_path, create=False)
    t = con.execute(
        "SELECT * FROM entities WHERE kind='topic' AND name='order-events'"
    ).fetchone()
    assert t is not None
    flow = con.execute(
        "SELECT e.* FROM entities e JOIN artifacts a ON a.flow_entity_id=e.id "
        "WHERE a.kind='story' AND a.status='verified' AND e.status='active' LIMIT 1"
    ).fetchone()
    assert flow is not None
    orig_topic_meta, orig_flow_meta = t["meta"], flow["meta"]
    tmeta = uj(orig_topic_meta)
    tmeta["samples"] = [{"fields": {"order_id": 17, "status": "paid"},
                         "producer": "orders-service",
                         "file": "orders-service/app/events.py", "line": 12}]
    tmeta["publish_triggers"] = ["POST /orders"]
    fmeta = uj(orig_flow_meta)
    fmeta["steps_structured"] = [
        {"actor": "orders-service", "action": "publishes order event",
         "target": "order-events"},
        {"actor": "order-events", "action": "delivers message",
         "target": "notifications-service"},
    ]
    fmeta["chain"] = [
        {"kind": "service", "name": "orders-service", "frequency": "per request"},
        {"kind": "topic", "name": "order-events", "via_edge": "produces"},
        {"kind": "service", "name": "notifications-service", "via_edge": "consumes"},
    ]
    try:
        con.execute("UPDATE entities SET meta=? WHERE id=?", (j(tmeta), t["id"]))
        con.execute("UPDATE entities SET meta=? WHERE id=?", (j(fmeta), flow["id"]))
        con.commit()

        html = client.get("/topic/order-events").text
        # producers and consumers link to their service pages
        assert 'href="/service/orders-service"' in html
        assert 'href="/service/notifications-service"' in html
        # publish triggers + pretty-printed sample with a source caption
        assert "POST /orders" in html
        assert "Sample messages" in html and "order_id" in html
        assert "orders-service/app/events.py" in html
        # scenarios: the flow, its stories, and the sequence diagram
        assert "Scenarios" in html and 'href="/stories#' in html
        assert 'class="flowdiag"' in html and "per request" in html
        assert "publishes order event" in html
        # diagram lane headers are clickable (topic lane -> topic page)
        assert 'href="/topic/order-events"' in html

        # topic names are linked from the service page topic table
        svc = client.get("/service/orders-service").text
        assert 'href="/topic/order-events"' in svc
        # ... and the service page shows the flow diagram for its flows
        assert 'class="flowdiag"' in svc

        # unknown topic 404s
        assert client.get("/topic/nope").status_code == 404

        # no steps_structured AND no chain -> no diagram, no guessing
        assert D.flow_diagram(con, {"name": "x"}) is None
        assert D.flow_diagram(con, {"steps_structured": [], "chain": []}) is None
        # chain-only fallback still draws
        chain_only = D.flow_diagram(con, {"chain": fmeta["chain"]})
        assert chain_only and len(chain_only["lanes"]) == 3

        # static export ships the topic page with the same content
        out = export_static(built_kb).parent
        st = (out / "topic-order-events.html").read_text(encoding="utf-8")
        assert "Sample messages" in st and "POST /orders" in st
        assert 'href="service-orders-service.html"' in st
        assert 'class="flowdiag"' in st
        # and the static service page links the topic
        svc_st = (out / "service-orders-service.html").read_text(encoding="utf-8")
        assert 'href="topic-order-events.html"' in svc_st
    finally:
        con.execute("UPDATE entities SET meta=? WHERE id=?", (orig_topic_meta, t["id"]))
        con.execute("UPDATE entities SET meta=? WHERE id=?", (orig_flow_meta, flow["id"]))
        con.commit()
        con.close()


def test_questions_page(built_kb):
    """Questions: live form POST inserts an open question, answers render with
    light markdown + citations, dismiss works, static export is read-only."""
    from zerokb import db as dbmod
    from zerokb.db import j

    client = TestClient(create_app(built_kb))
    con = dbmod.connect(built_kb.db_path, create=False)
    qids = []
    try:
        # live page carries the add form
        html = client.get("/questions").text
        assert "<textarea" in html and 'action="/questions"' in html

        # POST inserts an open question (via the retry_write path)
        r = client.post("/questions", data={"text": "How are refunds handled?"},
                        follow_redirects=False)
        assert r.status_code == 303
        row = con.execute(
            "SELECT * FROM questions WHERE text='How are refunds handled?'"
        ).fetchone()
        assert row is not None and row["status"] == "open" and row["source"] == "web"
        qids.append(row["id"])
        html = client.get("/questions").text
        assert "How are refunds handled?" in html and ">open<" in html

        # an answered question renders the answer blocks + evidence links
        cid = con.execute(
            "SELECT claim_id FROM citations WHERE valid=1 AND chunk_id IS NOT NULL LIMIT 1"
        ).fetchone()["claim_id"]
        cur = con.execute(
            "INSERT INTO questions(text, source, status, answer, claim_ids) "
            "VALUES('Where do orders live?', 'file', 'answered', ?, ?)",
            ("Orders land in the orders table.\n\n- stored on POST\n- event emitted",
             j([cid])),
        )
        qids.append(cur.lastrowid)
        con.commit()
        html = client.get("/questions").text
        assert "Orders land in the orders table." in html
        assert "<li>stored on POST</li>" in html
        assert "/chunk/" in html  # citations resolved from claim_ids

        # dismiss flips the status
        client.post(f"/questions/{qids[0]}/dismiss")
        row = con.execute("SELECT status FROM questions WHERE id=?", (qids[0],)).fetchone()
        assert row["status"] == "dismissed"

        # blank text is ignored
        n = con.execute("SELECT COUNT(*) c FROM questions").fetchone()["c"]
        client.post("/questions", data={"text": "   "})
        assert con.execute("SELECT COUNT(*) c FROM questions").fetchone()["c"] == n

        # static parity: same questions, read-only (no form, no dismiss)
        out = export_static(built_kb).parent
        qs = (out / "questions.html").read_text(encoding="utf-8")
        assert "Where do orders live?" in qs
        assert "Orders land in the orders table." in qs
        assert "<textarea" not in qs and "/dismiss" not in qs
        assert 'href="chunk-' in qs  # citation links stay intact in the export
    finally:
        for qid in qids:
            con.execute("DELETE FROM questions WHERE id=?", (qid,))
        con.commit()
        con.close()


def test_brand_shows_project_name(built_kb):
    """The sidebar brand shows the configured project name, falling back to
    the ZeroKB mark when the name is unset/default."""
    # fixture config keeps the default project name -> ZeroKB fallback
    home = TestClient(create_app(built_kb)).get("/").text
    assert '<span class="brand-name">ZeroKB</span>' in home
    named = built_kb.model_copy(update={"project_name": "Shop Demo"})
    home = TestClient(create_app(named)).get("/").text
    assert '<span class="brand-name">Shop Demo</span>' in home
    assert "ZeroKB" in home  # the mark/subtitle keeps the product name


def test_card_blocks():
    from zerokb.web.data import card_blocks

    blocks = card_blocks(
        "Intro paragraph\nsame paragraph.\n\n## Order lifecycle\nProse here.\n- a\n- b\n\nClosing."
    )
    assert [b["kind"] for b in blocks] == ["p", "h", "p", "ul", "p"]
    assert blocks[0]["text"] == "Intro paragraph same paragraph."
    assert blocks[1]["text"] == "Order lifecycle"
    assert blocks[3]["items"] == ["a", "b"]


def test_invalid_citations_never_render(built_kb):
    """Citations that failed validation (valid=0, NULL chunk/file/line) must
    not appear as evidence links — no 'None:None' anchors to /chunk/None."""
    from zerokb import db as dbmod
    from zerokb.web import data as D

    con = dbmod.connect(built_kb.db_path, create=False)
    try:
        cur = con.execute(
            "INSERT INTO claims(type, stakes, text, status, is_canary) "
            "VALUES('behavior','low','A claim with a rejected citation.','confirmed',0)"
        )
        cid = cur.lastrowid
        con.execute(
            "INSERT INTO citations(claim_id, chunk_id, quote, valid) "
            "VALUES(?, NULL, 'not found anywhere', 0)", (cid,),
        )
        con.commit()
        # data layer: the invalid citation is filtered everywhere
        row = next(c for c in D.claims_list(con, status="confirmed", limit=1000)
                   if c["id"] == cid)
        assert row["citations"] == []
        assert D.citations_for(con, [cid]) == []
        assert None not in D.referenced_chunk_ids(con)
        # rendered page: no broken evidence link
        html = TestClient(create_app(built_kb)).get("/claims?status=confirmed").text
        assert "A claim with a rejected citation." in html
        assert "/chunk/None" not in html and "None:None" not in html
    finally:
        con.execute("DELETE FROM citations WHERE claim_id=?", (cid,))
        con.execute("DELETE FROM claims WHERE id=?", (cid,))
        con.commit()
        con.close()


def test_slug_collision_disambiguation(built_kb):
    """Two service names that slug identically get distinct deterministic
    slugs (-2 suffix), and both resolve on the live server."""
    from zerokb import db as dbmod
    from zerokb.web import data as D

    con = dbmod.connect(built_kb.db_path, create=False)
    ids = []
    try:
        for name in ("My Service", "my_service"):
            cur = con.execute(
                "INSERT INTO services(name, kind, status) VALUES(?, 'internal', 'active')",
                (name,),
            )
            ids.append(cur.lastrowid)
        con.commit()
        slugs = D.service_slugs(con)
        assert slugs["My Service"] == "my-service"
        assert slugs["my_service"] == "my-service-2"
        assert D.resolve_slug(con, "my-service")["name"] == "My Service"
        assert D.resolve_slug(con, "my-service-2")["name"] == "my_service"
        # stable across calls (deterministic by id order)
        assert D.service_slugs(con) == slugs
        client = TestClient(create_app(built_kb))
        assert client.get("/service/my-service").status_code == 200
        assert client.get("/service/my-service-2").status_code == 200
    finally:
        for i in ids:
            con.execute("DELETE FROM services WHERE id=?", (i,))
        con.commit()
        con.close()


def test_ask_closes_connection(built_kb, monkeypatch):
    """/ask must close its DB connection even though it opens one outside the
    route's try/finally pattern."""
    import zerokb.ask as ask_mod
    from zerokb import db as dbmod

    opened = []
    real_connect = dbmod.connect

    def tracking_connect(*a, **kw):
        con = real_connect(*a, **kw)
        opened.append(con)
        return con

    monkeypatch.setattr(ask_mod.dbmod, "connect", tracking_connect)
    monkeypatch.setattr(ask_mod, "OllamaClient", FakeClient)
    client = TestClient(create_app(built_kb))
    r = client.post("/ask", data={"question": "What happens when an order is paid?"})
    assert r.status_code == 200
    assert opened, "ask did not open a DB connection at all?"
    for con in opened:
        with pytest.raises(Exception):  # closed connections refuse queries
            con.execute("SELECT 1")


def test_ask_prefilter_strips_stopwords():
    from zerokb.ask import _informative_words

    words = _informative_words("What happens when a payment event is retried?")
    assert "what" not in words and "when" not in words
    assert "payment" in words and "retried" in words
    assert _informative_words("What is it?") == []


def test_conflicts_section_renders(built_kb):
    """Rows in the conflicts table appear on the bugs page; an empty table
    degrades to no section."""
    from zerokb import db as dbmod

    client = TestClient(create_app(built_kb))
    assert "<h2>Conflicts</h2>" not in client.get("/bugs").text  # empty table

    con = dbmod.connect(built_kb.db_path, create=False)
    try:
        ca = con.execute(
            "INSERT INTO claims(type, stakes, text, status, is_canary) "
            "VALUES('contract','high','Producer sends field id.','confirmed',0)"
        ).lastrowid
        cb = con.execute(
            "INSERT INTO claims(type, stakes, text, status, is_canary) "
            "VALUES('contract','high','Consumer reads field order_id.','confirmed',0)"
        ).lastrowid
        con.execute(
            "INSERT INTO conflicts(claim_a, claim_b, kind, status, notes) "
            "VALUES(?,?,'contract_mismatch','open','field name mismatch')", (ca, cb),
        )
        con.commit()
        html = client.get("/bugs").text
        assert "Conflicts" in html
        assert "Producer sends field id." in html
        assert "Consumer reads field order_id." in html
        assert "contract_mismatch" in html and "field name mismatch" in html
        # the static export renders the same section
        out = export_static(built_kb).parent
        bugs_static = (out / "bugs.html").read_text(encoding="utf-8")
        assert "Conflicts" in bugs_static and "contract_mismatch" in bugs_static
    finally:
        con.execute("DELETE FROM conflicts WHERE claim_a=?", (ca,))
        con.execute("DELETE FROM claims WHERE id IN (?,?)", (ca, cb))
        con.commit()
        con.close()


def test_export_chunk_link_integrity(built_kb):
    """Every chunk-*.html link in the static export points at a file that was
    actually exported — no 404s in the static KB."""
    import re

    out = export_static(built_kb).parent
    linked = set()
    for page in out.glob("*.html"):
        linked |= set(re.findall(r'href="(chunk-[0-9a-f]+)\.html',
                                 page.read_text(encoding="utf-8")))
    assert linked, "no chunk links in the export at all?"
    for name in linked:
        assert (out / f"{name}.html").exists(), name


def test_static_export(built_kb):
    index = export_static(built_kb)
    assert index.exists()
    out = index.parent
    names = {p.name for p in out.glob("*.html")}
    assert {"index.html", "stories.html", "tests.html", "coverage.html",
            "bugs.html", "claims.html", "glossary.html"} <= names
    assert any(n.startswith("service-") for n in names)
    assert "service-deploy-config.html" in names
    # term links resolve to the static glossary page
    svc_static = (out / "service-orders-service.html").read_text(encoding="utf-8")
    assert 'href="glossary.html#t-orders"' in svc_static
    assert any(n.startswith("chunk-") for n in names)
    html = index.read_text(encoding="utf-8")
    # self-contained: inline css, relative links, no server paths
    assert "<style>" in html
    assert 'href="stories.html"' in html
    assert 'href="/static' not in html
    # evidence links in static bugs page point at exported chunk pages
    bugs = (out / "bugs.html").read_text(encoding="utf-8")
    assert 'href="chunk-' in bugs
    # cross-links work in static mode too: service -> story anchor, coverage cells
    svc = next(p for p in out.glob("service-orders-service.html")).read_text(encoding="utf-8")
    assert 'href="stories.html#US-' in svc
    cov = (out / "coverage.html").read_text(encoding="utf-8")
    assert 'href="stories.html#US-' in cov
    # the service filter works in the static export too (client-side JS)
    stories_static = (out / "stories.html").read_text(encoding="utf-8")
    assert 'id="svc-filter"' in stories_static and 'data-services="' in stories_static
    # the live-only dashboard poller never ships in the static export
    assert "dashboard.js" not in html
    # claims page keeps a client-side filter + truncation notice in static mode
    claims_static = (out / "claims.html").read_text(encoding="utf-8")
    assert 'id="claim-filter"' in claims_static and "of " in claims_static


def test_diagram_dedup_same_shape_once():
    from zerokb.web.data import dedupe_diagrams

    d1 = {"fp": "A", "lanes": [], "steps": []}
    d2 = {"fp": "A", "lanes": [], "steps": []}
    d3 = {"fp": "B", "lanes": [], "steps": []}
    rows = [{"name": "one", "diagram": d1}, {"name": "two", "diagram": d2},
            {"name": "three", "diagram": d3}, {"name": "four", "diagram": None}]
    dedupe_diagrams(rows)
    assert rows[0]["diagram"] is d1
    assert rows[1]["diagram"] is None and rows[1]["diagram_same_as"] == "one"
    assert rows[2]["diagram"] is d3
    assert "diagram_same_as" not in rows[3]
