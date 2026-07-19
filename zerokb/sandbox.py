"""Write sandbox: all framework writes must stay inside the workspace directory.

Source repos and docs are inputs — read-only by contract. Every module that writes
files goes through guarded_open/guarded_write; a write outside the allowed root
raises SandboxViolation. The LLM itself never touches the filesystem at all.
"""

from __future__ import annotations

import io
from pathlib import Path

_allowed_roots: list[Path] = []


class SandboxViolation(RuntimeError):
    pass


def set_allowed_roots(*roots: Path) -> None:
    global _allowed_roots
    _allowed_roots = [Path(r).resolve() for r in roots]


def check_write_allowed(path: str | Path) -> Path:
    p = Path(path).resolve()
    if not _allowed_roots:
        raise SandboxViolation("write sandbox not initialized (set_allowed_roots)")
    for root in _allowed_roots:
        if p == root or root in p.parents:
            return p
    raise SandboxViolation(f"write outside workspace refused: {p}")


def guarded_write(path: str | Path, content: str | bytes) -> Path:
    p = check_write_allowed(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        p.write_bytes(content)
    else:
        p.write_text(content, encoding="utf-8")
    return p


def guarded_open(path: str | Path, mode: str = "r") -> io.IOBase:
    if any(m in mode for m in ("w", "a", "x", "+")):
        p = check_write_allowed(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        return open(p, mode, encoding=None if "b" in mode else "utf-8")
    return open(path, mode, encoding=None if "b" in mode else "utf-8")
