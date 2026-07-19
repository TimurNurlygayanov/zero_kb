from pathlib import Path

import pytest

from zerokb import db as dbmod
from zerokb.config import Config, load_config
from zerokb.sandbox import SandboxViolation, guarded_write, set_allowed_roots
from zerokb.style import DEFAULT_BANNED, check_text
from zerokb.templates_md import load_all, load_template
from zerokb.verify.citations import locate_quote, resolve_citation

TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"


def test_config_defaults(tmp_path):
    cfg = load_config(tmp_path / "missing.yaml")
    assert cfg.models.extractor.model
    assert cfg.verification.k_high == 2


def test_config_paths_relative(tmp_path):
    p = tmp_path / "project.yaml"
    p.write_text("workspace_dir: ws\nproject_name: x\n", encoding="utf-8")
    cfg = load_config(p)
    assert cfg.workspace_dir == tmp_path / "ws"
    assert cfg.repos == tmp_path / "ws" / "repos"


def test_sandbox_blocks_outside(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    set_allowed_roots(ws)
    guarded_write(ws / "sub" / "ok.txt", "fine")
    with pytest.raises(SandboxViolation):
        guarded_write(tmp_path / "evil.txt", "nope")


def test_db_schema_roundtrip(con):
    con.execute("INSERT INTO services(name, path) VALUES('svc', 'repos/svc')")
    sid = con.execute("SELECT id FROM services WHERE name='svc'").fetchone()["id"]
    con.execute(
        "INSERT INTO claims(type, service_id, text, created_at) VALUES('behavior', ?, 'x', 0)",
        (sid,),
    )
    dbmod.set_meta(con, "phase", {"a": 1})
    assert dbmod.get_meta(con, "phase") == {"a": 1}
    assert con.execute("SELECT COUNT(*) c FROM claims").fetchone()["c"] == 1


def test_locate_quote_exact_and_fuzzy():
    chunk = "def pay(order):\n    if order.status == 'new':\n        charge(order)\n    return order\n"
    loc = locate_quote(chunk, 10, "if order.status == 'new':")
    assert loc == (11, 11)
    # whitespace-mangled quote still resolves
    loc = locate_quote(chunk, 10, "if order.status  ==  'new':")
    assert loc == (11, 11)
    # hallucinated quote is rejected
    assert locate_quote(chunk, 10, "refund(order)  # always refund") is None


def test_resolve_citation(con):
    con.execute("INSERT INTO services(name) VALUES('s')")
    con.execute(
        "INSERT INTO files(service_id, path, sha256) VALUES(1, 's/a.py', 'x')"
    )
    con.execute(
        "INSERT INTO chunks(id, file_id, line_start, line_end, text) VALUES('c1', 1, 5, 8, ?)",
        ("a = 1\nb = compute(a)\nreturn b\n",),
    )
    r = resolve_citation(con, "c1", "b = compute(a)")
    assert r.valid and r.file_path == "s/a.py" and r.line_start == 6
    bad = resolve_citation(con, "c1", "delete_everything()")
    assert not bad.valid
    unknown = resolve_citation(con, "nope", "x")
    assert not unknown.valid


def test_style_gate():
    cfg = Config().style
    ok = check_text("The service saves the order. It sends one event.", 80, cfg, DEFAULT_BANNED)
    assert ok.ok
    bad = check_text("We leverage synergies. " + "word " * 100, 80, cfg, DEFAULT_BANNED)
    assert not bad.ok
    assert any("banned" in p for p in bad.problems)
    assert any("too long" in p for p in bad.problems)


def test_templates_parse():
    t = load_all(TEMPLATES_DIR)
    assert set(t) == {"user_story", "test_case", "bug_report"}
    bug_keys = t["bug_report"].keys
    assert "expected" in bug_keys and "actual" in bug_keys
    assert "flow" in t["user_story"].keys
    assert "automated" in t["test_case"].keys


def test_template_error_message(tmp_path):
    bad = tmp_path / "user_story.md"
    bad.write_text("no fields here", encoding="utf-8")
    with pytest.raises(ValueError, match="no '\\*\\*Field:\\*\\*'"):
        load_template(bad)
