"""Live web UI: dashboard, browsable knowledge base, /ask."""

from __future__ import annotations

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles

from ..config import Config
from .. import db as dbmod
from ..tasks.status import gather_status
from . import data as D
from .common import STATIC_DIR, citations_by_artifact, jinja_env, live_link, ref_link


def create_app(cfg: Config) -> FastAPI:
    app = FastAPI(title="ZeroKB")
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
    env = jinja_env()

    def con():
        return dbmod.connect(cfg.db_path, create=False)

    def render(template: str, **ctx) -> HTMLResponse:
        base = {"project": cfg.project_name, "link": live_link,
                "ref_link": ref_link, "static_export": False}
        return HTMLResponse(env.get_template(template).render(**base, **ctx))

    @app.get("/", response_class=HTMLResponse)
    def index():
        c = con()
        try:
            return render("index.html", status=gather_status(c),
                          services=D.services_overview(c))
        finally:
            c.close()

    @app.get("/service/{slug}", response_class=HTMLResponse)
    def service(slug: str):
        c = con()
        try:
            for s in c.execute("SELECT name FROM services").fetchall():
                if D.slug(s["name"]) == slug:
                    return render("service.html", d=D.service_detail(c, s["name"]))
            return HTMLResponse("service not found", status_code=404)
        finally:
            c.close()

    @app.get("/stories", response_class=HTMLResponse)
    def stories():
        c = con()
        try:
            groups = D.grouped_by_flow(c, "story")
            arts = [a for g in groups for a in g["items"]]
            tests_by_story: dict[str, list] = {}
            for t in D.artifacts_list(c, "test_case"):
                tests_by_story.setdefault(t["fields_parsed"].get("story"), []).append(t)
            return render("stories.html", groups=groups, tests_by_story=tests_by_story,
                          citations_by_artifact=citations_by_artifact(c, arts))
        finally:
            c.close()

    @app.get("/tests", response_class=HTMLResponse)
    def tests():
        c = con()
        try:
            groups = D.grouped_by_flow(c, "test_case")
            arts = [a for g in groups for a in g["items"]]
            return render("tests.html", groups=groups,
                          citations_by_artifact=citations_by_artifact(c, arts))
        finally:
            c.close()

    @app.get("/coverage", response_class=HTMLResponse)
    def coverage():
        c = con()
        try:
            return render("coverage.html", d=D.coverage_page(c))
        finally:
            c.close()

    @app.get("/bugs", response_class=HTMLResponse)
    def bugs():
        c = con()
        try:
            report = D.bugs_report(c, cfg.budgets.bug_report_cap)
            return render("bugs.html", report=report,
                          citations_by_artifact=citations_by_artifact(c, report["bugs"]))
        finally:
            c.close()

    @app.get("/claims", response_class=HTMLResponse)
    def claims(q: str = "", status: str = ""):
        c = con()
        try:
            return render("claims.html",
                          claims=D.claims_list(c, status=status or None, search=q or None),
                          search=q, status=status)
        finally:
            c.close()

    @app.get("/chunk/{chunk_id}", response_class=HTMLResponse)
    def chunk(chunk_id: str):
        c = con()
        try:
            d = D.chunk_view(c, chunk_id)
            if d is None:
                return HTMLResponse("chunk not found", status_code=404)
            return render("chunk.html", d=d)
        finally:
            c.close()

    @app.get("/ask", response_class=HTMLResponse)
    def ask_form():
        return render("ask.html", question=None, answer=None)

    @app.post("/ask", response_class=HTMLResponse)
    def ask(question: str = Form(...)):
        from ..ask import answer_question_structured

        answer = answer_question_structured(cfg, question)
        return render("ask.html", question=question, answer=answer)

    @app.get("/api/status")
    def api_status():
        c = con()
        try:
            return gather_status(c)
        finally:
            c.close()

    return app
