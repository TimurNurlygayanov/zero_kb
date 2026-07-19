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
                 "/service/orders-service", "/api/status"]:
        r = client.get(path)
        assert r.status_code == 200, path
    # dashboard shows both services but NOT the test repo
    home = client.get("/").text
    assert "orders-service" in home and "notifications-service" in home
    assert "e2e-tests" not in home
    # service page links artifacts to their detail anchors
    svc = client.get("/service/orders-service").text
    assert 'href="/stories#US-' in svc
    # coverage page: summary stats + clickable heat map cells
    cov = client.get("/coverage").text
    assert "Heat map" in cov and 'class="cell' in cov and 'href="/stories#US-' in cov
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


def test_static_export(built_kb):
    index = export_static(built_kb)
    assert index.exists()
    out = index.parent
    names = {p.name for p in out.glob("*.html")}
    assert {"index.html", "stories.html", "tests.html", "coverage.html",
            "bugs.html", "claims.html"} <= names
    assert any(n.startswith("service-") for n in names)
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
