"""ZeroKB command line interface."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import __version__
from .config import Config, load_config
from .sandbox import set_allowed_roots


def _setup(args) -> Config:
    cfg = load_config(args.config)
    set_allowed_roots(cfg.workspace_dir)
    cfg.workspace_dir.mkdir(parents=True, exist_ok=True)
    return cfg


def cmd_init(args) -> int:
    cfg = _setup(args)
    cfg.repos.mkdir(parents=True, exist_ok=True)
    cfg.docs.mkdir(parents=True, exist_ok=True)
    example = Path(__file__).resolve().parent.parent / "config.example.yaml"
    target = Path(args.config)
    if not target.exists() and example.exists():
        target.write_text(example.read_text(encoding="utf-8"), encoding="utf-8")
        print(f"created {target}")
    print(f"workspace: {cfg.workspace_dir}")
    print(f"put service repos in: {cfg.repos}")
    print(f"put docs in:          {cfg.docs}")
    return 0


def cmd_map(args) -> int:
    cfg = _setup(args)
    from .mapper.run import run_map

    run_map(cfg, skip_embeddings=args.no_embeddings)
    return 0


def cmd_update(args) -> int:
    cfg = _setup(args)
    from .mapper.run import run_map

    run_map(cfg, incremental=True, skip_embeddings=args.no_embeddings)
    if args.run:
        from .tasks.orchestrator import Orchestrator

        Orchestrator(cfg).run(max_hours=args.budget_hours)
    return 0


def cmd_run(args) -> int:
    cfg = _setup(args)
    from .tasks.orchestrator import Orchestrator

    Orchestrator(cfg).run(max_hours=args.budget_hours)
    return 0


def cmd_status(args) -> int:
    cfg = _setup(args)
    from .tasks.status import print_status

    print_status(cfg)
    return 0


def cmd_serve(args) -> int:
    cfg = _setup(args)
    if not _kb_ready(cfg):
        print(f"no knowledge base yet at {cfg.db_path}")
        print("run `zerokb map` first (and `zerokb run` to start filling it)")
        return 1
    from . import db as dbmod

    dbmod.connect(cfg.db_path).close()  # apply schema additions to older DBs
    import uvicorn

    from .web.app import create_app

    uvicorn.run(create_app(cfg), host=cfg.server.host, port=cfg.server.port)
    return 0


def _kb_ready(cfg: Config) -> bool:
    """True when kb.sqlite exists and has been mapped at least once."""
    if not cfg.db_path.exists():
        return False
    from . import db as dbmod

    con = dbmod.connect(cfg.db_path, create=False)
    try:
        return con.execute(
            "SELECT COUNT(*) c FROM sqlite_master WHERE name='services'"
        ).fetchone()["c"] > 0
    finally:
        con.close()


def cmd_export(args) -> int:
    cfg = _setup(args)
    if not _kb_ready(cfg):
        print(f"no knowledge base yet at {cfg.db_path} — run `zerokb map` first")
        return 1
    from .web.export import export_static

    out = export_static(cfg)
    print(f"static site written to {out}")
    return 0


def cmd_ask(args) -> int:
    cfg = _setup(args)
    if not _kb_ready(cfg):
        print(f"no knowledge base yet at {cfg.db_path} — run `zerokb map` first")
        return 1
    from .ask import answer_question

    result = answer_question(cfg, args.question)
    print(result)
    return 0


def cmd_eval(args) -> int:
    cfg = _setup(args)
    from .evalrun import run_eval

    return run_eval(cfg)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="zerokb", description="Local-first verified knowledge base generation")
    p.add_argument("--config", default="project.yaml", help="path to project.yaml")
    p.add_argument("--version", action="version", version=f"zerokb {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init", help="create workspace directories and config").set_defaults(fn=cmd_init)

    sp = sub.add_parser("map", help="build the deterministic code map (no LLM)")
    sp.add_argument("--no-embeddings", action="store_true", help="skip embedding computation")
    sp.set_defaults(fn=cmd_map)

    sp = sub.add_parser("update", help="re-map after code changes, refresh stale claims")
    sp.add_argument("--run", action="store_true", help="also run the analysis loop after re-mapping")
    sp.add_argument("--budget-hours", type=float, default=None)
    sp.add_argument("--no-embeddings", action="store_true")
    sp.set_defaults(fn=cmd_update)

    sp = sub.add_parser("run", help="run the analysis loop (resumable, Ctrl-C safe)")
    sp.add_argument("--budget-hours", type=float, default=None, help="stop after N hours")
    sp.set_defaults(fn=cmd_run)

    sub.add_parser("status", help="show pipeline progress").set_defaults(fn=cmd_status)
    sub.add_parser("serve", help="start the local web UI").set_defaults(fn=cmd_serve)
    sub.add_parser("export", help="export static HTML site").set_defaults(fn=cmd_export)

    sp = sub.add_parser("ask", help="ask a question, answered from verified knowledge")
    sp.add_argument("question")
    sp.set_defaults(fn=cmd_ask)

    sub.add_parser("eval", help="run golden-set eval on the fixture project").set_defaults(fn=cmd_eval)

    args = p.parse_args(argv)
    try:
        return args.fn(args)
    except KeyboardInterrupt:
        print("\ninterrupted — state is saved, re-run to continue")
        return 130


if __name__ == "__main__":
    sys.exit(main())
