"""Shared rendering machinery for the live app and the static export."""

from __future__ import annotations

import json
import re
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape
from markupsafe import Markup, escape

from . import data as D

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
STATIC_DIR = Path(__file__).resolve().parent / "static"


def asset_version() -> int:
    """Cache-buster for /static links: newest mtime across static assets, so
    browsers pick up upgraded CSS/JS instead of serving a stale cache."""
    try:
        return max(int(p.stat().st_mtime) for p in STATIC_DIR.iterdir())
    except (OSError, ValueError):
        return 0


def jinja_env() -> Environment:
    env = Environment(
        loader=FileSystemLoader(str(TEMPLATES_DIR)),
        autoescape=select_autoescape(["html"]),
    )
    env.globals["asset_v"] = asset_version()
    return env


def live_link(kind: str, arg: str | None = None) -> str:
    return {
        "index": "/",
        "stories": "/stories",
        "tests": "/tests",
        "coverage": "/coverage",
        "bugs": "/bugs",
        "claims": "/claims",
        "glossary": "/glossary",
        "questions": "/questions",
        "ask": "/ask",
        "service": f"/service/{arg}",
        "topic": f"/topic/{arg}",
        "chunk": f"/chunk/{arg}",
        # deep links to one artifact card (anchor = its ref)
        "story_ref": f"/stories#{arg}",
        "test_ref": f"/tests#{arg}",
        "bug_ref": f"/bugs#{arg}",
    }[kind]


def static_link(kind: str, arg: str | None = None) -> str:
    return {
        "index": "index.html",
        "stories": "stories.html",
        "tests": "tests.html",
        "coverage": "coverage.html",
        "bugs": "bugs.html",
        "claims": "claims.html",
        "glossary": "glossary.html",
        "questions": "questions.html",
        "ask": "index.html",
        "service": f"service-{arg}.html",
        "topic": f"topic-{arg}.html",
        "chunk": f"chunk-{arg}.html",
        "story_ref": f"stories.html#{arg}",
        "test_ref": f"tests.html#{arg}",
        "bug_ref": f"bugs.html#{arg}",
    }[kind]


def ref_link(link, kind: str, ref: str) -> str:
    """Deep link for an artifact by its kind."""
    return link({"story": "story_ref", "test_case": "test_ref", "bug": "bug_ref"}[kind], ref)


def make_term_linker(terms: list[dict], link, topics: dict[str, str] | None = None):
    """Returns text -> Markup: prose with the first occurrence of each glossary
    term (or alias) turned into a link to its definition, tooltip included,
    and — when `topics` (name -> slug, data.topic_slugs()) is given — every
    first Kafka topic mention linked to its topic page.

    `terms` is data.glossary_list() output — only verified definitions link.
    """
    by_low: dict[str, dict] = {}
    for name, tslug in (topics or {}).items():
        name = name.strip()
        if len(name) >= 3:
            # topic entries first: an exact topic name beats a glossary term
            by_low[name.lower()] = {
                "slug": tslug, "definition": "Kafka topic — open its page",
                "href": link("topic", tslug),
            }
    for t in terms:
        for name in [t["term"], *t.get("aliases", [])]:
            name = name.strip()
            if len(name) >= 3:
                by_low.setdefault(name.lower(), {
                    "slug": t["slug"], "definition": t["definition"],
                    "href": f'{link("glossary")}#t-{t["slug"]}',
                })
    if not by_low:
        return lambda text: escape(text)
    # longest first so 'payment intent' wins over 'payment'; the lookarounds
    # keep matches out of code-ish tokens like 'POST /orders' or 'orders.id',
    # while still linking sentence-final mentions ('publishes order-events.')
    names = sorted(by_low, key=len, reverse=True)
    rx = re.compile(
        "|".join(rf"(?<![\w/.\-]){re.escape(n)}(?![\w/\-]|\.[\w/])" for n in names),
        re.IGNORECASE,
    )

    def linkify(text) -> Markup:
        s = str(text or "")
        out, pos, seen = [], 0, set()
        for m in rx.finditer(s):
            t = by_low.get(m.group(0).lower())
            if t is None or t["slug"] in seen:
                continue
            seen.add(t["slug"])
            out.append(escape(s[pos:m.start()]))
            out.append(Markup('<a class="term" href="{href}" title="{title}">').format(
                href=t["href"], title=t["definition"]))
            out.append(escape(m.group(0)))
            out.append(Markup("</a>"))
            pos = m.end()
        out.append(escape(s[pos:]))
        return Markup("").join(out)

    return linkify


def citations_by_artifact(con, artifacts: list[dict]) -> dict[int, list[dict]]:
    out: dict[int, list[dict]] = {}
    for a in artifacts:
        ids = a.get("claim_id_list") or json.loads(a.get("claim_ids") or "[]")
        out[a["id"]] = D.citations_for(con, ids)
    return out
