"""Schema v28: the Link completion key the possible-slot count is deduplicated by (issue #41, round 4).

A v27 database (tests/fixtures/schema_v27.sql, dumped from the v27 tree) upgrades with every row and every value kept:
one nullable TEXT column added, NULL on every existing attempt (a row from before this version can still be matched by
the public-token hash its open question stored). Idempotent; a read-only connection never upgrades it; a fresh v28
database has the same shape; the completion key is not readable through a read-only connection.
"""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path

import pytest

from hermes_finance import db, tooldefs

V27 = (Path(__file__).parent / "fixtures" / "schema_v27.sql").read_text()


def _ddl(conn: sqlite3.Connection, name: str) -> str:
    """The table's shape: comments and whitespace are documentation and may change, the columns may not."""
    sql = conn.execute("SELECT sql FROM sqlite_master WHERE name=?", (name,)).fetchone()[0]
    return " ".join(re.sub(r"--[^\n]*", "", sql).split())


def _v27_db(path: Path) -> None:
    raw = sqlite3.connect(path)
    raw.executescript(V27)
    assert raw.execute("PRAGMA user_version").fetchone()[0] == 27
    raw.close()


def _tables(conn: sqlite3.Connection) -> list[str]:
    return [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' "
                                       "AND name NOT LIKE 'sqlite_%' ORDER BY name")]


def _rows(conn: sqlite3.Connection, cols: dict[str, list[str]]) -> dict[str, list[tuple]]:
    return {t: [tuple(r) for r in conn.execute(f"SELECT {', '.join(c)} FROM {t} ORDER BY rowid")]
            for t, c in cols.items()}


def test_v27_upgrades_to_v28_and_keeps_every_row(tmp_path):
    path = tmp_path / "v27.db"
    _v27_db(path)
    raw = sqlite3.connect(path)
    cols = {t: [r[1] for r in raw.execute(f"PRAGMA table_info({t})")] for t in _tables(raw)}
    before = _rows(raw, cols)
    assert before["items"] and before["accounts"] and before["transactions"] and before["settings"]
    assert [r[4] for r in before["link_attempts"]][:2] == ["exchanged", "duplicate_counted"]
    assert json.loads(before["link_attempts"][0][7])[0]["mask"] == "1234"   # the v26 snapshot is really there
    assert "completion" not in cols["link_attempts"]
    raw.close()

    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    db.init_schema(conn)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION == 31
    assert _rows(conn, cols) == before                       # every pre-existing table, row and value: unchanged
    link_cols = [r[1] for r in conn.execute("PRAGMA table_info(link_attempts)")]
    assert link_cols[-1] == "completion" and len(set(link_cols)) == len(link_cols)
    assert {r[1]: r[2] for r in conn.execute("PRAGMA table_info(link_attempts)")}["completion"] == "TEXT"
    assert [r[0] for r in conn.execute("SELECT completion FROM link_attempts ORDER BY id")] == [None, None]
    conn.close()


def test_the_upgrade_is_idempotent_and_keeps_a_rerun_schema(tmp_path):
    path = tmp_path / "v27.db"
    _v27_db(path)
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


def test_an_upgraded_v27_database_has_a_fresh_v28_shape(tmp_path):
    path = tmp_path / "v27.db"
    _v27_db(path)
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


def test_a_read_only_connection_never_upgrades_a_v27_database(tmp_path):
    path = tmp_path / "v27.db"
    _v27_db(path)
    with pytest.raises(tooldefs.ToolError) as refused:
        tooldefs.read_connection(path)
    assert "schema v27" in str(refused.value) and f"need v{db.SCHEMA_VERSION}" in str(refused.value)
    raw = sqlite3.connect(path)
    try:
        assert raw.execute("PRAGMA user_version").fetchone()[0] == 27
        assert "completion" not in {r[1] for r in raw.execute("PRAGMA table_info(link_attempts)")}
    finally:
        raw.close()


def test_the_completion_key_reads_as_null_to_a_read_only_connection(tmp_path):
    path = tmp_path / "v28.db"
    conn = db.connect(path)
    with conn:
        conn.execute("INSERT INTO link_attempts (created_at, institution_id, institution_name, outcome, item_id, "
                     "owner, challenge_hash, public_token_hash, evidence_hash, completion) VALUES "
                     "('2026-12-02T00:00:00Z', 'ins_1', 'Fictional Bank', 'possible_same_login', NULL, "
                     "'session:one', 'abc', 'def', 'ghi', 'jkl')")
    conn.close()
    ro = db.connect_readonly(path)
    try:
        row = ro.execute("SELECT outcome, completion, owner, challenge_hash, public_token_hash, evidence_hash "
                         "FROM link_attempts").fetchone()
        assert row["outcome"] == "possible_same_login"          # the row's history stays readable
        assert all(row[c] is None for c in ("completion", "owner", "challenge_hash", "public_token_hash",
                                            "evidence_hash"))
    finally:
        ro.close()
    raw = sqlite3.connect(path)
    try:   # still there: hidden, not deleted
        row = raw.execute("SELECT completion, owner FROM link_attempts").fetchone()
        assert row == ("jkl", "session:one")
    finally:
        raw.close()
