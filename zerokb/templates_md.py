"""Operator-editable output templates (templates/*.md).

A template is plain markdown with `**Field:** {placeholder}` lines and optional
numbered-list sections. We parse the field names so the pipeline knows exactly
what to ask the LLM for and what the pages render. Editing the template changes
both. Validated at startup with clear errors.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

FIELD_RE = re.compile(r"^\*\*(?P<name>[^:*]+):\*\*", re.MULTILINE)


@dataclass
class OutputTemplate:
    kind: str            # user_story | test_case | bug_report
    fields: list[str]    # ordered field names as written by the operator
    raw: str

    def field_key(self, name: str) -> str:
        return re.sub(r"[^a-z0-9]+", "_", name.strip().lower()).strip("_")

    @property
    def keys(self) -> list[str]:
        return [self.field_key(f) for f in self.fields]


def load_template(path: Path) -> OutputTemplate:
    raw = path.read_text(encoding="utf-8")
    # drop html comments (operator notes)
    body = re.sub(r"<!--.*?-->", "", raw, flags=re.DOTALL)
    fields = [m.group("name").strip() for m in FIELD_RE.finditer(body)]
    if not fields:
        raise ValueError(
            f"template {path.name}: no '**Field:**' lines found — "
            "check the format, fields must look like '**Title:** ...'"
        )
    return OutputTemplate(kind=path.stem, fields=fields, raw=raw)


def load_all(templates_dir: Path) -> dict[str, OutputTemplate]:
    required = ["user_story", "test_case", "bug_report"]
    out: dict[str, OutputTemplate] = {}
    for name in required:
        p = templates_dir / f"{name}.md"
        if not p.exists():
            raise FileNotFoundError(f"missing template: {p}")
        out[name] = load_template(p)
    return out
