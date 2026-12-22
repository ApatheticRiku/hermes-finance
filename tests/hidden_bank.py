"""A business bank on top of the demo database, for the tests of #47's "hide everywhere": every kind of account and record
a read could pick up, each one marked with MARK in its name or id. A read that still answers with MARK, or with a figure
the plain demo doesn't have, is one that forgot the hidden accounts. All synthetic."""

from __future__ import annotations

import json
import shutil
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from agent_tools import TODAY, build_demo
from factory import acct, bank, snapshot, tx
from hermes_finance import classify, config, db

MARK = "zqx"
ITEM = "zqx_item"
BANK = "Zqx Business Bank"
CHECKING, CARD, BROKERAGE, LOAN, SHARED = "zqx_chk", "zqx_cc", "zqx_inv", "zqx_loan", "zqx_shared"
BANK_ACCOUNTS = (CHECKING, CARD, BROKERAGE, LOAN)
# SHARED is a business account at a household bank: its bank still shows, the account doesn't
MANUAL = ((90, "loan"), (91, "credit_card"), (92, "investment"))
HIDDEN = (*BANK_ACCOUNTS, SHARED, *(f"manual:{i}" for i, _ in MANUAL))


def months_back(today: date, n: int) -> date:
    y, m = divmod(today.year * 12 + today.month - 1 - n, 12)
    return date(y, m + 1, 1)


def add_business(path: Path, today: date = TODAY) -> None:
    conn = db.connect(path)
    bank(conn, ITEM, BANK, status="error", error_code="ITEM_LOGIN_REQUIRED", last_sync=f"{today}T08:00:00Z")
    acct(conn, CHECKING, ITEM, "Zqx Operating", current=48111.11, available=48000.0, mask="9901")
    acct(conn, CARD, ITEM, "Zqx Company Card", "credit", "credit card", current=3222.22, limit=20000.0, mask="9902")
    acct(conn, BROKERAGE, ITEM, "Zqx Treasury", "investment", "brokerage", current=77333.33, mask="9903")
    acct(conn, LOAN, ITEM, "Zqx Van Loan", "loan", "auto", current=15444.44, mask="9904")
    acct(conn, SHARED, "demo_nova", "Zqx Payroll", current=6555.55, available=6555.55, mask="9905")
    for account_id, amount in ((CHECKING, 48111.11), (CARD, 3222.22), (BROKERAGE, 77333.33), (LOAN, 15444.44), (SHARED, 6555.55)):
        for back in (90, 60, 30, 12, 1, 0):
            snapshot(conn, account_id, (today - timedelta(days=back)).isoformat(), amount - back)
    ids = []
    for n in range(14):
        first = months_back(today, n)
        for day, amount, name, cat, account_id, item in (
                (2, -9100.0, "Zqx Client Payment", "Income", CHECKING, ITEM),
                (3, 1800.0, "Zqx Office Rent", "Rent & Utilities", CHECKING, ITEM),
                (5, 61.0, "Zqx Software", "Entertainment", CARD, ITEM),
                (8, 240.0 + n, "Zqx Supplies", "Groceries", CARD, ITEM),
                (11, 95.5, "Zqx Lunch", "Eating Out", CARD, ITEM),
                (12, 3000.0, "Zqx Card Payment", "Card payment", CHECKING, ITEM),
                (14, 700.0, "Zqx Wages", "Other", SHARED, "demo_nova"),
                (15, 350.0, "Zqx Truck Finance", "Car payment", CHECKING, ITEM),
                (16, -20.0, "Zqx Refund", "Other Shopping", CARD, ITEM)):
            d = first + timedelta(days=day - 1)
            if d <= today:
                ids.append(tx(conn, d.isoformat(), amount, name, cat=cat, account_id=account_id, item_id=item,
                              tid=f"zqx_{n:02}_{day:02}", pending=n == 0 and day == 16))
    with conn:
        conn.execute("INSERT INTO holdings (account_id, security_id, item_id, ticker_symbol, security_name, security_type, "
                     "quantity, institution_price, institution_value, cost_basis, iso_currency, updated_at) VALUES "
                     "(?, 'zqx_sec', ?, 'ZQX', 'Zqx Fund', 'etf', 100, 700.0, 70000.0, 50000.0, 'USD', ?)",
                     (BROKERAGE, ITEM, db.now()))
        for back in range(40):
            conn.execute("INSERT INTO holding_snapshots (date, account_id, security_id, ticker, quantity, price, value) "
                         "VALUES (?, ?, 'zqx_sec', 'ZQX', 100, 700.0, 70000.0)",
                         ((today - timedelta(days=back)).isoformat(), BROKERAGE))
        conn.execute("INSERT INTO liabilities (account_id, kind, item_id, last_statement_balance, minimum_payment_amount, "
                     "next_payment_due_date, is_overdue, interest_rate, raw_json, updated_at) VALUES "
                     "(?, 'credit', ?, 3100.0, 95.0, ?, 1, 24.9, ?, ?)",
                     (CARD, ITEM, (today + timedelta(days=3)).isoformat(), json.dumps({"note": "zqx"}), db.now()))
        for i, kind in MANUAL:
            conn.execute("INSERT INTO manual_accounts (id, kind, name, institution, balance, credit_limit, interest_rate, "
                         "original_amount, monthly_payment, match_pattern, balance_as_of, created_at, updated_at) "
                         "VALUES (?, ?, ?, 'Zqx Lender', ?, ?, 8.5, ?, ?, ?, ?, ?, ?)",
                         (i, kind, f"Zqx Manual {i}", 5000.0 + i, 9000.0 if kind == "credit_card" else None,
                          12000.0 if kind == "loan" else None, 350.0 if kind == "loan" else None,
                          "Zqx Truck Finance" if kind == "loan" else None, months_back(today, 6).isoformat(), db.now(), db.now()))
            conn.execute("INSERT INTO manual_balance_history VALUES (?, ?, ?)", (i, months_back(today, 6).isoformat(), 5000.0 + i))
        conn.execute("INSERT INTO tags (name, created_at) VALUES ('zqxtag', ?)", (db.now(),))
        tag = conn.execute("SELECT id FROM tags WHERE name = 'zqxtag'").fetchone()[0]
        for tid in ids[:6]:
            conn.execute("INSERT INTO transaction_tags (transaction_id, tag_id) VALUES (?, ?)", (tid, tag))
            conn.execute("INSERT INTO transaction_notes (transaction_id, note, updated_at) VALUES (?, 'zqx note', ?)",
                         (tid, db.now()))
        conn.execute("INSERT INTO ai_reviews (transaction_id, run_id, reviewed_at, verdict, note) "
                     "VALUES (?, 'ai-test', ?, 'flagged', 'zqx: is this business?')", (ids[2], db.now()))
        conn.execute("INSERT INTO sync_log (item_id, started_at, finished_at, added, modified, removed, error) "
                     "VALUES (?, ?, ?, 3, 0, 0, 'Zqx Business Bank needs a login')", (ITEM, db.now(), db.now()))
    classify.apply(conn)
    # a decision of the owner's on a business payment, more than once: the rules page suggests rules from those
    for tid in [t for t in ids if t.endswith("_11")][:4]:
        classify.set_category(conn, tid, "Other Shopping", "user")
    conn.close()


def pair_of_databases(folder: Path, today: date = TODAY) -> tuple[Path, Path]:
    """(the demo as it is, the same file with the business bank added)."""
    plain, business = folder / "plain" / "finance.db", folder / "business" / "finance.db"
    for p in (plain, business):
        config.ensure_data_dir(p.parent)
    build_demo(plain, today)
    conn = db.connect(plain)
    with conn:   # every bank synced on the pinned day, so the ages in both files read the same
        conn.execute("UPDATE items SET last_sync_at = ?", (f"{today}T08:00:00Z",))
    classify.apply(conn)
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()
    shutil.copy(plain, business)
    add_business(business, today)
    return plain, business


def differences(a: Any, b: Any, at: str = "") -> list[str]:
    """Where two answers differ, as readable paths."""
    if isinstance(a, dict) and isinstance(b, dict):
        return [d for k in sorted({*a, *b}, key=str)
                for d in (differences(a[k], b[k], f"{at}.{k}") if k in a and k in b
                          else [f"{at}.{k}: only {'without' if k in a else 'with'} the business bank"])]
    if isinstance(a, list) and isinstance(b, list):
        if len(a) != len(b):
            return [f"{at}: {len(a)} rows without the business bank, {len(b)} with it hidden"]
        return [d for i, (x, y) in enumerate(zip(a, b)) for d in differences(x, y, f"{at}[{i}]")]
    return [] if a == b else [f"{at}: {str(a)[:80]!r} != {str(b)[:80]!r}"]


def mentions(x: Any, at: str = "") -> list[str]:
    """Every place an answer names something of the business bank's."""
    if isinstance(x, dict):
        return [m for k, v in x.items() for m in ([f"{at}.{k} (key)"] if MARK in str(k).lower() else []) + mentions(v, f"{at}.{k}")]
    if isinstance(x, list):
        return [m for i, v in enumerate(x) for m in mentions(v, f"{at}[{i}]")]
    return [f"{at}: {x[:90]!r}"] if isinstance(x, str) and MARK in x.lower() else []
