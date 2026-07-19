"""`zerokb export`: render the whole knowledge base as static HTML files."""

from __future__ import annotations

from pathlib import Path

from ..config import Config
from .. import db as dbmod
from ..sandbox import guarded_write
from ..tasks.status import gather_status
from . import data as D
from .common import STATIC_DIR, citations_by_artifact, jinja_env, ref_link, static_link


def export_static(cfg: Config) -> Path:
    con = dbmod.connect(cfg.db_path, create=False)
    env = jinja_env()
    out = cfg.out_dir
    css = (STATIC_DIR / "style.css").read_text(encoding="utf-8")
    base = {
        "project": cfg.project_name, "link": static_link, "ref_link": ref_link,
        "static_export": True, "inline_css": css,
    }

    def write(name: str, template: str, **ctx):
        html = env.get_template(template).render(**base, **ctx)
        guarded_write(out / name, html)

    write("index.html", "index.html",
          status=gather_status(con), services=D.services_overview(con))

    for s in con.execute("SELECT name FROM services WHERE kind='internal'").fetchall():
        d = D.service_detail(con, s["name"])
        write(f"service-{D.slug(s['name'])}.html", "service.html", d=d)

    tests_by_story: dict[str, list] = {}
    for t in D.artifacts_list(con, "test_case"):
        tests_by_story.setdefault(t["fields_parsed"].get("story"), []).append(t)
    for kind, page in (("story", "stories.html"), ("test_case", "tests.html")):
        groups = D.grouped_by_flow(con, kind)
        arts = [a for g in groups for a in g["items"]]
        write(page, page, groups=groups, tests_by_story=tests_by_story,
              citations_by_artifact=citations_by_artifact(con, arts))

    write("coverage.html", "coverage.html", d=D.coverage_page(con))

    report = D.bugs_report(con, cfg.budgets.bug_report_cap)
    write("bugs.html", "bugs.html", report=report,
          citations_by_artifact=citations_by_artifact(con, report["bugs"]))

    write("claims.html", "claims.html",
          claims=D.claims_list(con, status="confirmed", limit=1000),
          search=None, status="confirmed")

    for chunk_id in D.referenced_chunk_ids(con):
        d = D.chunk_view(con, chunk_id)
        if d:
            write(f"chunk-{chunk_id}.html", "chunk.html", d=d)

    con.close()
    return out / "index.html"
