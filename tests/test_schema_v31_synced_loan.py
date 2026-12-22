"""v31 (issue #67): manual_accounts.linked_account_id, the synced loan a car or home is financed by.

schema_v30.sql is a synthetic v30 database: a manual car loan with a payment, a car linked to it, a home with no loan,
and a synced mortgage. schema_v28.sql is the shape release 0.8.1 shipped. Both upgrade with every row and value kept,
and nothing gets linked on its own."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from hermes_finance import db

FIXTURES = Path(__file__).parent / "fixtures"


def _load(path: Path, version: int) -> sqlite3.Connection:
    raw = sqlite3.connect(path)
    raw.executescript((FIXTURES / f"schema_v{version}.sql").read_text())
    assert raw.execute("PRAGMA user_version").fetchone()[0] == version
    return raw


def _tables(conn: sqlite3.Connection) -> list[str]:
    return [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' "
                                       "AND name NOT LIKE 'sqlite\\_%' ESCAPE '\\' ORDER BY name")]


def _cols(conn: sqlite3.Connection) -> dict[str, list[str]]:
    return {t: [r[1] for r in conn.execute(f"PRAGMA table_info({t})")] for t in _tables(conn)}


def _rows(conn: sqlite3.Connection, cols: dict[str, list[str]]) -> dict[str, list[tuple]]:
    return {t: [tuple(r) for r in conn.execute(f"SELECT {', '.join(c)} FROM {t} ORDER BY rowid")]
            for t, c in cols.items()}


def _master(conn: sqlite3.Connection) -> list[tuple]:
    return sorted((tuple(r) for r in conn.execute("SELECT type, name, tbl_name, sql FROM sqlite_master")), key=repr)


@pytest.mark.parametrize("version", [28, 30])
def test_the_upgrade_keeps_every_row_and_links_nothing(tmp_path, version):
    path = tmp_path / "old.db"
    raw = _load(path, version)
    cols = _cols(raw)
    before = _rows(raw, cols)
    assert before["manual_accounts"] and before["accounts"] and before["transactions"]
    assert "linked_account_id" not in cols["manual_accounts"]
    raw.close()

    conn = db.connect(path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION == 31
    assert _rows(conn, cols) == before                       # every pre-existing table, row and value
    info = [tuple(r)[1:5] for r in conn.execute("PRAGMA table_info(manual_accounts)")]
    assert info[-1] == ("linked_account_id", "TEXT", 0, None)
    assert {r[0] for r in conn.execute("SELECT linked_account_id FROM manual_accounts")} == {None}
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    conn.close()


def test_the_v30_fixture_has_the_links_worth_keeping(tmp_path):
    raw = _load(tmp_path / "v30.db", 30)
    assert raw.execute("SELECT kind, linked_loan_id FROM manual_accounts ORDER BY id").fetchall() == \
        [("loan", None), ("vehicle", 1), ("property", None)]
    assert raw.execute("SELECT current_balance FROM accounts WHERE type = 'loan'").fetchall() == [(310250.55,)]
    assert raw.execute("SELECT kind, interest_rate FROM liabilities").fetchall() == [("mortgage", 5.125)]
    raw.close()


def test_a_rerun_and_an_interrupted_run_change_nothing_and_keep_the_link(tmp_path):
    path = tmp_path / "v30.db"
    _load(path, 30).close()
    conn = db.connect(path)
    with conn:
        conn.execute("UPDATE manual_accounts SET linked_account_id = 'acc_mortgage' WHERE kind = 'property'")
    master, rows = _master(conn), _rows(conn, _cols(conn))
    db.init_schema(conn)
    assert _master(conn) == master and _rows(conn, _cols(conn)) == rows
    with conn:
        conn.execute("PRAGMA user_version = 30")             # as if it stopped before the version was written
    conn.close()
    conn = db.connect(path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 31
    assert _master(conn) == master and _rows(conn, _cols(conn)) == rows
    conn.close()


def test_a_fresh_and_an_upgraded_database_have_the_same_definitions(tmp_path):
    path = tmp_path / "v30.db"
    _load(path, 30).close()
    upgraded, fresh = db.connect(path), db.connect(tmp_path / "fresh.db")
    assert _master(upgraded) == _master(fresh)
    upgraded.close()
    fresh.close()
