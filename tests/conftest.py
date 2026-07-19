import sqlite3

import pytest

from zerokb import db as dbmod
from zerokb.sandbox import set_allowed_roots


@pytest.fixture
def workspace(tmp_path):
    ws = tmp_path / "workspace"
    ws.mkdir()
    set_allowed_roots(ws)
    return ws


@pytest.fixture
def con(workspace) -> sqlite3.Connection:
    con = dbmod.connect(workspace / "kb.sqlite")
    yield con
    con.close()
