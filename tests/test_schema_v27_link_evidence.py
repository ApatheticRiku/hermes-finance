"""Schema v27: the link-attempt evidence a possible_same_login question needs (issue #41, round 3).

A v26 database (tests/fixtures/schema_v26.sql, dumped from the tree before this change) upgrades with every row and
every value kept: seven nullable columns added, NULL on every existing attempt. The question's token is stored only as
a SHA-256 hash, and the comparison labels plus the three hash columns read as NULL through any read-only connection.
Idempotent; a read-only connection never upgrades it; a fresh v27 database has the same shape.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from pathlib import Path

import pytest

from hermes_finance import db, tooldefs

V26 = (Path(__file__).parent / "fixtures" / "schema_v26.sql").read_text()
NEW_COLUMNS = ["owner", "challenge_hash", "challenge_expires_at", "public_token_hash", "evidence_hash",
               "settled_at", "settled_how"]


def _ddl(conn: sqlite3.Connection, name: str) -> str:
    """The table's shape: comments and whitespace are documentation and may change, the columns may not."""
    sql = conn.execute("SELECT sql FROM sqlite_master WHERE name=?", (name,)).fetchone()[0]
    return " ".join(re.sub(r"--[^\n]*", "", sql).split())


def _v26_db(path: Path) -> None:
    raw = sqlite3.connect(path)
    raw.executescript(V26)
    assert raw.execute("PRAGMA user_version").fetchone()[0] == 26
    raw.close()


def _tables(conn: sqlite3.Connection) -> list[str]:
    return [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' "
                                       "AND name NOT LIKE 'sqlite_%' ORDER BY name")]


def _rows(conn: sqlite3.Connection, cols: dict[str, list[str]]) -> dict[str, list[tuple]]:
    return {t: [tuple(r) for r in conn.execute(f"SELECT {', '.join(c)} FROM {t} ORDER BY rowid")]
            for t, c in cols.items()}


def test_v26_upgrades_to_v27_and_keeps_every_row(tmp_path):
    path = tmp_path / "v26.db"
    _v26_db(path)
    raw = sqlite3.connect(path)
    cols = {t: [r[1] for r in raw.execute(f"PRAGMA table_info({t})")] for t in _tables(raw)}
    before = _rows(raw, cols)
    assert before["items"] and before["accounts"] and before["transactions"] and before["settings"]
    assert [r[4] for r in before["link_attempts"]][:2] == ["exchanged", "duplicate_counted"]
    assert json.loads(before["link_attempts"][0][7])[0]["mask"] == "1234"   # the v26 snapshot is really there
    for column in NEW_COLUMNS:
        assert column not in cols["link_attempts"]
    raw.close()

    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    db.init_schema(conn)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION == 31
    assert _rows(conn, cols) == before                       # every pre-existing table, row and value: unchanged
    link_cols = [r[1] for r in conn.execute("PRAGMA table_info(link_attempts)")]
    assert [c for c in link_cols if c in NEW_COLUMNS] == NEW_COLUMNS and len(set(link_cols)) == len(link_cols)
    types = {r[1]: r[2] for r in conn.execute("PRAGMA table_info(link_attempts)")}
    assert all(types[c] == "TEXT" for c in NEW_COLUMNS)
    assert [tuple(r) for r in conn.execute(f"SELECT {', '.join(NEW_COLUMNS)} FROM link_attempts ORDER BY id")] == \
        [(None,) * len(NEW_COLUMNS)] * 2
    # the question a 409 writes: its token as a hash, the evidence as a hash (never the token or labels in the clear)
    token, public = "one-use-token-value", "public-production-11111111-2222-3333-4444-555555555555"
    with conn:
        conn.execute("INSERT INTO link_attempts (created_at, institution_id, institution_name, outcome, item_id, "
                     "owner, challenge_hash, challenge_expires_at, public_token_hash, evidence_hash, settled_at, "
                     "settled_how) VALUES ('2026-12-02T00:00:00Z', 'ins_1', 'Fictional Bank', 'possible_same_login', "
                     "NULL, 'session:one', ?, '2026-12-02T00:10:00Z', ?, ?, NULL, NULL)",
                     (hashlib.sha256(token.encode()).hexdigest(), hashlib.sha256(public.encode()).hexdigest(),
                      hashlib.sha256(b"evidence").hexdigest()))
    row = conn.execute("SELECT * FROM link_attempts ORDER BY id DESC LIMIT 1").fetchone()
    assert row["challenge_hash"] == hashlib.sha256(token.encode()).hexdigest()
    assert token not in json.dumps(dict(row)) and public not in json.dumps(dict(row))
    conn.close()


def test_the_upgrade_is_idempotent_and_keeps_a_rerun_schema(tmp_path):
    path = tmp_path / "v26.db"
    _v26_db(path)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    db.init_schema(conn)
    master = sorted(tuple(r) for r in conn.execute("SELECT type, name, tbl_name, sql FROM sqlite_master"))
    rows = _rows(conn, {t: [r[1] for r in conn.execute(f"PRAGMA table_info({t})")] for t in _tables(conn)})
    db.init_schema(conn)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 31
    assert sorted(tuple(r) for r in conn.execute("SELECT type, name, tbl_name, sql FROM sqlite_master")) == master
    assert _rows(conn, {t: [r[1] for r in conn.execute(f"PRAGMA table_info({t})")] for t in _tables(conn)}) == rows
    conn.close()


def test_an_upgraded_v26_database_has_a_fresh_v27_shape(tmp_path):
    path = tmp_path / "v26.db"
    _v26_db(path)
    upgraded = db.connect(path)
    fresh = db.connect(tmp_path / "fresh.db")
    try:
        shape = lambda c: {t: [r[1] for r in c.execute(f"PRAGMA table_info({t})")] for t in _tables(c)}
        assert shape(upgraded) == shape(fresh)
        assert _ddl(upgraded, "link_attempts") == _ddl(fresh, "link_attempts")
        db.init_schema(upgraded)
        assert shape(upgraded) == shape(fresh)
    finally:
        upgraded.close()
        fresh.close()


def test_a_read_only_connection_never_upgrades_a_v26_database(tmp_path):
    path = tmp_path / "v26.db"
    _v26_db(path)
    with pytest.raises(tooldefs.ToolError) as refused:
        tooldefs.read_connection(path)
    assert "schema v26" in str(refused.value) and f"need v{db.SCHEMA_VERSION}" in str(refused.value)
    raw = sqlite3.connect(path)
    try:
        assert raw.execute("PRAGMA user_version").fetchone()[0] == 26
        assert not set(NEW_COLUMNS) & {r[1] for r in raw.execute("PRAGMA table_info(link_attempts)")}
    finally:
        raw.close()


def test_the_question_columns_read_as_null_to_a_read_only_connection(tmp_path):
    path = tmp_path / "v27.db"
    conn = db.connect(path)
    with conn:
        conn.execute("INSERT INTO link_attempts (created_at, institution_id, institution_name, outcome, item_id, "
                     "accounts, owner, challenge_hash, challenge_expires_at, public_token_hash, evidence_hash) VALUES "
                     "('2026-12-02T00:00:00Z', 'ins_1', 'Fictional Bank', 'exchanged', 'item_x', ?, 'session:one', "
                     "'abc', '2026-12-02T00:10:00Z', 'def', 'ghi')",
                     (json.dumps([{"name": "Checking", "mask": "1234", "subtype": "checking"}]),))
    conn.close()
    ro = db.connect_readonly(path)
    try:
        row = ro.execute("SELECT outcome, item_id, accounts, challenge_hash, public_token_hash, evidence_hash, "
                         "challenge_expires_at FROM link_attempts").fetchone()
        assert (row["outcome"], row["item_id"]) == ("exchanged", "item_x")   # the row's history stays readable
        assert row["accounts"] is None and row["challenge_hash"] is None and row["public_token_hash"] is None
        assert row["evidence_hash"] is None
        assert row["challenge_expires_at"] == "2026-12-02T00:10:00Z"          # an expiry is not a secret
    finally:
        ro.close()
    raw = sqlite3.connect(path)
    try:   # still there: hidden, not deleted
        row = raw.execute("SELECT accounts, challenge_hash FROM link_attempts").fetchone()
        assert json.loads(row[0])[0]["mask"] == "1234" and row[1] == "abc"
    finally:
        raw.close()
