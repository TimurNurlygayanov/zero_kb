import json
from pathlib import Path

import httpx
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


def test_vague_phrase_gate():
    from zerokb.style import find_vague

    assert find_vague("Run the flow and observe the expected result.") == [
        "observe the expected result"]
    assert find_vague("It Works As  Expected.") == ["works as expected"]
    found = find_vague("Verify the outcome, then check the result.")
    assert set(found) == {"verify the outcome", "check the result"}
    # precise expected results pass untouched
    assert find_vague(
        "orders.status becomes 'paid'; a message {'id': 1, 'status': 'paid'} "
        "is published to order-events.") == []


def test_style_gate_word_boundaries():
    cfg = Config().style
    # "possibly" is banned, but must not fire inside "impossibly"
    ok = check_text("The queue drains impossibly fast.", 80, cfg, DEFAULT_BANNED)
    assert ok.ok, ok.problems
    bad = check_text("The retry possibly fires twice.", 80, cfg, DEFAULT_BANNED)
    assert not bad.ok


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


# -- LLM client failure paths --------------------------------------------------

def _client_with(handler):
    from zerokb.config import ModelsConfig
    from zerokb.llm.client import OllamaClient

    return OllamaClient(ModelsConfig(), transport=httpx.MockTransport(handler))


def test_extract_retries_on_malformed_json():
    from zerokb.llm.schemas import VerdictOut

    calls = []

    def handler(request):
        body = json.loads(request.content)
        calls.append(body)
        content = ("not json at all" if len(calls) == 1
                   else json.dumps({"verdict": "confirm", "reasoning": "ok"}))
        return httpx.Response(
            200, json={"message": {"content": content}, "done_reason": "stop"})

    out = _client_with(handler).extract("judge", "sys", "user", VerdictOut)
    assert out.verdict == "confirm"
    assert len(calls) == 2
    # the retry tells the model what was wrong with its previous answer
    assert "previous answer was invalid" in calls[1]["messages"][1]["content"]


def test_analysis_truncation_retries_once_with_doubled_num_predict():
    from zerokb.llm.client import LLMError

    calls = []

    def handler(request):
        body = json.loads(request.content)
        calls.append(body["options"]["num_predict"])
        done = "length" if len(calls) == 1 else "stop"
        return httpx.Response(
            200, json={"message": {"content": "analysis text"}, "done_reason": done})

    # free-text (schema=None) analysis call: truncation must NOT return silently
    out = _client_with(handler).chat("extractor", "sys", "user")
    assert out == "analysis text"
    assert calls[1] == calls[0] * 2

    calls.clear()

    def always_truncated(request):
        body = json.loads(request.content)
        calls.append(body["options"]["num_predict"])
        return httpx.Response(
            200, json={"message": {"content": "partial"}, "done_reason": "length"})

    with pytest.raises(LLMError, match="truncated"):
        _client_with(always_truncated).chat("extractor", "sys", "user")
    assert len(calls) == 2  # one doubling, then fail — never ship a partial


def test_structured_truncation_bumps_num_predict_each_retry():
    from zerokb.llm.client import LLMError

    calls = []

    def handler(request):
        body = json.loads(request.content)
        calls.append(body["options"]["num_predict"])
        return httpx.Response(
            200, json={"message": {"content": "{"}, "done_reason": "length"})

    with pytest.raises(LLMError):
        _client_with(handler).chat("judge", "sys", "user", schema={"type": "object"})
    assert len(calls) == 3
    assert calls[1] == calls[0] * 2 and calls[2] == calls[1] * 2


# -- conflicting votes & artifact cascade --------------------------------------

def _make_backed_claim(con, *, type="story_fact", stakes="high"):
    from zerokb import claims as claims_mod
    from zerokb.verify.citations import ResolvedCitation

    con.execute("INSERT OR IGNORE INTO services(name) VALUES('svc')")
    con.execute("INSERT OR IGNORE INTO files(service_id, path, sha256) VALUES(1, 's/a.py', 'x')")
    con.execute(
        "INSERT OR IGNORE INTO chunks(id, file_id, line_start, line_end, text) "
        "VALUES('c1', 1, 1, 2, 'a = 1\nreturn a\n')")
    rc = ResolvedCitation("c1", "a = 1", "s/a.py", 1, 1, True)
    cid = claims_mod.create_claim(
        con, type=type, stakes=stakes, text="the story is right",
        service_id=1, entity_ids=[], resolved_citations=[rc], provenance={})
    aid = con.execute(
        "INSERT INTO artifacts(kind, ref, service_id, claim_ids, status) "
        "VALUES('story', ?, 1, ?, 'verified')",
        (f"US-t-{cid:03d}", json.dumps([cid])),
    ).lastrowid
    return cid, aid


def test_conflicting_votes_open_conflict_and_redraft_artifact(con):
    from zerokb import claims as claims_mod
    from zerokb.config import VerificationConfig

    vc = VerificationConfig()
    cid, aid = _make_backed_claim(con)
    claims_mod.record_vote(con, cid, "confirm", "looks right", "m", None, vc)
    status = claims_mod.record_vote(con, cid, "refute", "does not hold", "m", None, vc)
    assert status == "conflicting"
    row = con.execute("SELECT * FROM conflicts").fetchone()
    assert row["claim_a"] == cid and row["kind"] == "contradiction"
    assert row["status"] == "open"
    t = con.execute("SELECT * FROM tasks WHERE type='conflict_review'").fetchone()
    assert t is not None and json.loads(t["payload"])["claim_id"] == cid
    # the verified artifact stops rendering while the conflict is reviewed
    assert con.execute(
        "SELECT status FROM artifacts WHERE id=?", (aid,)).fetchone()["status"] == "draft"


def test_refuted_claim_archives_artifact(con):
    from zerokb import claims as claims_mod
    from zerokb.config import VerificationConfig

    cid, aid = _make_backed_claim(con)
    status = claims_mod.record_vote(
        con, cid, "refute", "code changed", "m", None, VerificationConfig())
    assert status == "refuted"
    assert con.execute(
        "SELECT status FROM artifacts WHERE id=?", (aid,)).fetchone()["status"] == "archived"
    kinds = [r["kind"] for r in con.execute("SELECT kind FROM events")]
    assert "artifact_archived" in kinds


def test_dedup_scoped_by_service_and_flow(con):
    from zerokb.artifacts import create_artifact
    from zerokb.dedup import is_duplicate

    con.execute("INSERT INTO services(name) VALUES('a')")
    con.execute("INSERT INTO services(name) VALUES('b')")
    con.execute(
        "INSERT INTO entities(id, service_id, kind, name) VALUES(10, 1, 'flow', 'f')")
    fields = {"steps": ["open the page", "submit the order form"]}
    create_artifact(con, kind="test_case", service_id=1, service_name="a",
                    flow_entity_id=10, priority="P1",
                    title="Check outcome when happy path", fields=fields, claim_ids=[])
    # same text, same service -> duplicate
    dup, _ = is_duplicate(con, "test_case", "Check outcome when happy path",
                          fields, service_id=1, flow_entity_id=99)
    assert dup
    # same text, same flow (other service) -> duplicate
    dup, _ = is_duplicate(con, "test_case", "Check outcome when happy path",
                          fields, service_id=2, flow_entity_id=10)
    assert dup
    # same text but a DIFFERENT service and flow -> not a duplicate
    dup, _ = is_duplicate(con, "test_case", "Check outcome when happy path",
                          fields, service_id=2, flow_entity_id=99)
    assert not dup
    # bugs stay globally deduped (no scope passed)
    dup, _ = is_duplicate(con, "test_case", "Check outcome when happy path", fields)
    assert dup
