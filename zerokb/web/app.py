"""Live web UI: dashboard, browsable knowledge base, /ask."""

from __future__ import annotations

import re
import sqlite3
import time

from fastapi import Body, FastAPI, Form
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from ..config import Config
from .. import db as dbmod
from .. import feedback as fb
from ..tasks.status import gather_status
from . import data as D
from .common import (
    STATIC_DIR, citations_by_artifact, jinja_env, live_link, make_term_linker, ref_link,
)


def retry_write(fn, attempts: int = 6, base_delay: float = 0.05):
    """Run a short write transaction, retrying on SQLite busy/locked errors.

    The web process shares the WAL database with the orchestrator (single
    writer at a time); a busy orchestrator must not turn a quick feedback
    write into a 500."""
    for i in range(attempts):
        try:
            return fn()
        except sqlite3.OperationalError as e:
            msg = str(e).lower()
            if ("locked" not in msg and "busy" not in msg) or i == attempts - 1:
                raise
            time.sleep(base_delay * (2 ** i))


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
                          services=D.services_overview(c),
                          archived=D.services_overview(c, active=False),
                          infra=D.infra_overview(c),
                          feedback=D.feedback_overview(c))
        finally:
            c.close()

    @app.get("/service/{slug}", response_class=HTMLResponse)
    def service(slug: str):
        c = con()
        try:
            s = D.resolve_slug(c, slug)
            if s is None:
                return HTMLResponse("service not found", status_code=404)
            linkify = make_term_linker(D.glossary_list(c), live_link,
                                       topics=D.topic_slugs(c))
            return render("service.html", d=D.service_detail(c, s["name"]),
                          linkify=linkify)
        finally:
            c.close()

    @app.get("/topic/{slug}", response_class=HTMLResponse)
    def topic(slug: str):
        c = con()
        try:
            t = D.resolve_topic_slug(c, slug)
            if t is None:
                return HTMLResponse("topic not found", status_code=404)
            return render("topic.html", d=D.topic_detail(c, t["name"]))
        finally:
            c.close()

    @app.get("/questions", response_class=HTMLResponse)
    def questions():
        c = con()
        try:
            return render("questions.html", questions=D.questions_list(c))
        finally:
            c.close()

    @app.post("/questions")
    def questions_post(text: str = Form("")):
        text = text.strip()
        c = con()
        try:
            if text:
                def save():
                    c.execute(
                        "INSERT INTO questions(text, source, status, created_at) "
                        "VALUES(?, 'web', 'open', ?) "
                        "ON CONFLICT(text) DO NOTHING",
                        (text, dbmod.now()),
                    )
                    c.commit()

                try:
                    retry_write(save)
                except sqlite3.OperationalError as e:
                    if "no such table" not in str(e).lower():
                        raise  # pre-questions DB: degrade to a no-op
            return RedirectResponse("/questions", status_code=303)
        finally:
            c.close()

    @app.post("/questions/{question_id}/dismiss")
    def question_dismiss(question_id: int):
        c = con()
        try:
            def dismiss():
                c.execute("UPDATE questions SET status='dismissed' WHERE id=?",
                          (question_id,))
                c.commit()

            retry_write(dismiss)
            return RedirectResponse("/questions", status_code=303)
        finally:
            c.close()

    @app.post("/feedback")
    def feedback_post(body: dict = Body(...)):
        """Double-shift popup target: selected text + page URL (+ note).
        Feedback on a service page regenerates that description — on the fly
        when the LLM is up, queued for the orchestrator otherwise.

        Deliberately a sync endpoint: FastAPI runs it in a worker thread, so
        the multi-second Ollama call in fb.apply_now never blocks the event
        loop. The feedback row is committed BEFORE regeneration, so no write
        lock is held across the LLM call."""
        selected = str(body.get("selected", "")).strip()
        instruction = str(body.get("instruction", "")).strip()
        url = str(body.get("url", ""))[:500]
        if not selected and not instruction:
            return {"status": "ignored"}
        c = con()
        try:
            service = None
            m = re.match(r"/service/([^/?#]+)", url)
            if m:
                service = D.resolve_slug(c, m.group(1))

            def save():
                fb.add(c, service["id"] if service else None, instruction,
                       kind="service_card" if service else "general",
                       selected_text=selected, page_url=url)
                c.commit()

            retry_write(save)
            if service is None:
                return {"status": "saved"}
            # slow path: LLM regeneration; DB writes happen only after the
            # model returns, so the write transaction stays short
            applied = fb.apply_now(cfg, c, service["id"])
            retry_write(c.commit)
            return {"status": "applied" if applied else "queued"}
        finally:
            c.close()

    @app.post("/feedback/{feedback_id}/dismiss")
    def feedback_dismiss(feedback_id: int, back: str = Form("/")):
        c = con()
        try:
            def dismiss():
                fb.dismiss(c, feedback_id)
                c.commit()

            retry_write(dismiss)
            return RedirectResponse(back if back.startswith("/") else "/", status_code=303)
        finally:
            c.close()

    @app.get("/glossary", response_class=HTMLResponse)
    def glossary():
        c = con()
        try:
            return render("glossary.html", terms=D.glossary_list(c))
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
                          service_names=D.service_names_of(groups),
                          diagrams=D.flow_diagrams_by_name(c),
                          linkify=make_term_linker(D.glossary_list(c), live_link,
                                                   topics=D.topic_slugs(c)),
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
                          service_names=D.service_names_of(groups),
                          linkify=make_term_linker(D.glossary_list(c), live_link,
                                                   topics=D.topic_slugs(c)),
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
                          conflicts=D.conflicts_list(c),
                          citations_by_artifact=citations_by_artifact(c, report["bugs"]))
        finally:
            c.close()

    @app.get("/claims", response_class=HTMLResponse)
    def claims(q: str = "", status: str = ""):
        c = con()
        try:
            rows = D.claims_list(c, status=status or None, search=q or None)
            total = D.claims_count(c, status=status or None, search=q or None)
            return render("claims.html", claims=rows, total=total,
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
