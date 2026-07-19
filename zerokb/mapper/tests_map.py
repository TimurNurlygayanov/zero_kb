"""Existing-test inventory: find tests, classify level, link to code."""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class TestFile:
    path: str
    level: str                    # unit | integration | e2e
    imports: list[str] = field(default_factory=list)
    test_names: list[str] = field(default_factory=list)


INTEGRATION_HINTS = {"testcontainers", "docker", "kafka", "psycopg", "clickhouse", "sqlalchemy"}
E2E_HINTS = {"selenium", "playwright", "e2e"}


def is_test_file(rel_path: str) -> bool:
    name = Path(rel_path).name
    parts = rel_path.replace("\\", "/").lower().split("/")
    return (
        name.startswith("test_")
        or name.endswith("_test.py")
        or any(p in ("tests", "test") for p in parts)
    ) and name.endswith(".py")


def classify_level(rel_path: str, imports: list[str], source: str) -> str:
    low = rel_path.replace("\\", "/").lower()
    for level in ("e2e", "integration", "unit"):
        if f"/{level}" in low or f"{level}/" in low or f"_{level}" in low:
            return level
    imp = {i.split(".")[0].lower() for i in imports}
    if imp & E2E_HINTS or re.search(r"\be2e\b", source, re.I):
        return "e2e"
    if imp & INTEGRATION_HINTS or "localhost" in source:
        return "integration"
    return "unit"


def analyze_test_file(path: Path, rel_path: str) -> TestFile | None:
    try:
        source = path.read_text(encoding="utf-8", errors="replace")
        tree = ast.parse(source)
    except (SyntaxError, OSError):
        return None
    imports: list[str] = []
    test_names: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.extend(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imports.append(node.module)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test"):
            test_names.append(node.name)
    return TestFile(
        path=rel_path,
        level=classify_level(rel_path, imports, source),
        imports=imports,
        test_names=test_names,
    )
