"""Shared rendering machinery for the live app and the static export."""

from __future__ import annotations

import json
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape

from . import data as D

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
STATIC_DIR = Path(__file__).resolve().parent / "static"


def jinja_env() -> Environment:
    return Environment(
        loader=FileSystemLoader(str(TEMPLATES_DIR)),
        autoescape=select_autoescape(["html"]),
    )


def live_link(kind: str, arg: str | None = None) -> str:
    return {
        "index": "/",
        "stories": "/stories",
        "tests": "/tests",
        "coverage": "/coverage",
        "bugs": "/bugs",
        "claims": "/claims",
        "ask": "/ask",
        "service": f"/service/{arg}",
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
        "ask": "index.html",
        "service": f"service-{arg}.html",
        "chunk": f"chunk-{arg}.html",
        "story_ref": f"stories.html#{arg}",
        "test_ref": f"tests.html#{arg}",
        "bug_ref": f"bugs.html#{arg}",
    }[kind]


def ref_link(link, kind: str, ref: str) -> str:
    """Deep link for an artifact by its kind."""
    return link({"story": "story_ref", "test_case": "test_ref", "bug": "bug_ref"}[kind], ref)


def citations_by_artifact(con, artifacts: list[dict]) -> dict[int, list[dict]]:
    out: dict[int, list[dict]] = {}
    for a in artifacts:
        ids = a.get("claim_id_list") or json.loads(a.get("claim_ids") or "[]")
        out[a["id"]] = D.citations_for(con, ids)
    return out
