"""#47 part 1, "hide everywhere": a hidden account leaves every total, report and agent answer, keeps syncing, and shows
only in the account filter. The owner's hidden accounts and SimpleFIN's duplicate copies are two lists.

Completeness isn't sampled. hidden_bank.py builds the demo twice, the second time with a business bank in it, and hides
that bank: every GET route and every agent read tool has to answer the same for both, whatever routes and tools exist."""

from __future__ import annotations

import json
import re
import shutil
import sqlite3
from datetime import date

import pytest

import test_simplefin_sync as sf
from agent_tools import TODAY, build, mcp_session, plugin_ctx, run_cli
from factory import acct, bank, basic, cap, tx
from hermes_finance import (api, bills, cli, config, db, features, goals, insights, manual, reads, reports_page, rulebook, simplefin_sync,
                            tooldefs, transit, txmeta, valuation, visibility)
from hidden_bank import (BANK, CARD, CHECKING, HIDDEN, ITEM, LOAN, MARK, SHARED, differences, mentions, pair_of_databases)
from test_tools_task17 import READ_CALLS

ROUTES = {**api.GET_ROUTES, **features.GET_ROUTES, **reports_page.GET_ROUTES}
# the ways a page asks, beyond the plain route
ASKED = {
    "/api/overview": [{}, {"month": "2026-07"}],
    "/api/transactions": [{}, {"month": "2026-09"}, {"q": MARK}, {"bank": BANK}, {"bank": "Nova"}, {"kind": "review"},
                          {"kind": "transfers"}, {"category": "Groceries"}, {"tag": "zqxtag"}, {"since": "90d"}],
    "/api/budgets": [{}, {"month": "2026-08"}],
    "/api/manual/match": [{"kind": "loan"}, {"kind": "credit_card"}, {"pattern": MARK, "kind": "loan"}],
    "/api/bills-calendar": [{}, {"month": "2026-10"}],
    "/api/bills/lookup": [{"key": "zqx software"}],
    "/api/bills/preview": [{"merchant": "Zqx Software", "every": "1m"}],
    "/api/reports/spending": [{}, {"since": "2026-01-01", "until": "2026-09-26"}],
    "/api/reports/cashflow": [{}, {"since": "2026-01-01", "until": "2026-09-26"}],
    "/api/reports/forecast": [{}, {"days": "60"}],
    "/api/reports/activity": [{"month": "2026-09"}],
}
# Where the owner's own dashboard still knows about a hidden account, and why. Never a figure.
OWNER_SEES = {
    "/api/overview": (".alerts", ".connections"),            # the bank still syncs: a login it needs is still shown
    "/api/accounts": (".items", ".connected_institution_ids", ".liabilities", ".manual", ".account_policy",   # each row is
                      ".net_worth.policy", ".networth_excluded", ".networth_presets",                         # marked not counted
                      ".slots_used"),                        # its login still takes one of Plaid's
    "/api/manual": (".accounts", ".count", ".excluded_count"),
    "/api/settings": (".excluded_accounts", ".networth_excluded"),
    "/api/accounts/visibility": (".accounts", ".counts"),    # Settings, Accounts in totals
}


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    return pair_of_databases(tmp_path_factory.mktemp("hide"))


@pytest.fixture
def pair(built, tmp_path):
    """Fresh copies: (the plain demo, the demo with a business bank in it, not hidden yet)."""
    out = []
    for p in built:
        conn = sqlite3.connect(p)
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.close()
        to = tmp_path / p.parent.name / "finance.db"
        config.ensure_data_dir(to.parent)
        shutil.copy(p, to)
        out.append(to)
    return out


@pytest.fixture(autouse=True)
def no_logo_fetches(monkeypatch):
    from hermes_finance import logos
    monkeypatch.setattr(logos, "_vendor_worker", lambda *a, **k: None)


def ask(path, params, db_path):
    conn = db.connect(db_path)
    try:
        return ROUTES[path](conn, dict(params), TODAY)
    except api.ApiError as e:
        return {"error": str(e)}
    finally:
        conn.close()


def every_answer(db_path):
    return {(path, json.dumps(p)): ask(path, p, db_path) for path in ROUTES for p in ASKED.get(path, [{}])}


def every_tool(db_path):
    out = {}
    for name, args in READ_CALLS:
        try:
            out[name, json.dumps(args)] = tooldefs.run_read(name, args, db_path, TODAY)
        except tooldefs.ToolError as e:
            out[name, json.dumps(args)] = {"error": str(e)}
    return out


def change(db_path, **kw):
    conn = db.connect(db_path)
    try:
        return visibility.change(conn, **kw)
    finally:
        conn.close()


# --- completeness ------------------------------------------------------------------------------------------------------

def test_every_page_answers_as_if_a_hidden_account_was_never_there(pair):
    plain, business = pair
    before = every_answer(business)
    assert change(business, hide=HIDDEN)
    want, got = every_answer(plain), every_answer(business)
    wrong = []
    for (path, params), answer in got.items():
        allowed = OWNER_SEES.get(path, ())
        found = differences(want[path, params], answer)
        if path == "/api/categories/page":                   # how many rows a delete moves (test_category_counts...)
            found = [d for d in found if ".transactions: " not in d]
        wrong += [f"{path} {params} {d}" for d in found if not d.startswith(allowed)]
        echo = (".pattern", ".merchant", ".error") if MARK in params.lower() else ()   # the request's own words
        wrong += [f"{path} {params} names {m}" for m in mentions(answer) if not m.startswith((*allowed, *echo))]
    assert not wrong, "\n".join(wrong)
    # the scan sees something: the same bank, counted, is in the figures of every one of these
    for path in ("/api/overview", "/api/transactions", "/api/budgets", "/api/recurring", "/api/investments", "/api/debt",
                 "/api/tags", "/api/rules", "/api/bills-calendar", "/api/reports/spending", "/api/reports/cashflow",
                 "/api/reports/forecast"):
        assert differences(want[path, json.dumps(ASKED.get(path, [{}])[0])], before[path, json.dumps(ASKED.get(path, [{}])[0])]), path
    # and counting the accounts again gives back every answer, to the cent
    assert change(business, unhide=HIDDEN)
    after = every_answer(business)
    assert {k: differences(before[k], after[k]) for k in before if differences(before[k], after[k])} == {}


def test_every_agent_read_answers_as_if_a_hidden_account_was_never_there(pair):
    plain, business = pair
    assert set(tooldefs.READS) == {name for name, _ in READ_CALLS}       # a new tool has to be in the scan
    before = every_tool(business)
    change(business, hide=HIDDEN)
    want, got = every_tool(plain), every_tool(business)
    counts = (".policy.excluded_count", ".policy.resolved_count", ".account_policy.configured_count",
              ".account_policy.resolved_count", ".hidden_count")             # how many, never which
    wrong = []
    for (name, args), answer in got.items():
        assert mentions(answer) == [], (name, args)
        for d in differences(want[name, args], answer):
            if d.startswith(counts) or (name == "finance_status" and ("excluded_" in d or d.startswith(".slots_used"))) \
                    or (name == "finance_categories" and ".transactions:" in d):
                continue
            wrong.append(f"{name} {args} {d}")
    assert not wrong, "\n".join(wrong)
    seen = {name for (name, _), a in before.items() if mentions(a)}
    assert {"finance_transactions", "finance_networth", "finance_bills", "finance_loans", "finance_holdings",
            "finance_status", "finance_rules", "finance_account_visibility"} <= seen
    change(business, unhide=HIDDEN)
    assert every_tool(business) == before


def test_the_plugin_and_mcp_never_name_a_hidden_account_even_when_asked(pair, monkeypatch):
    _, business = pair
    change(business, hide=HIDDEN)
    monkeypatch.setenv("FINANCE_DATA_DIR", str(business.parent))
    monkeypatch.setattr(tooldefs, "today", lambda: TODAY)
    calls = [("finance_transactions", {"account": "9901"}), ("finance_transactions", {"account": "9905"}),
             ("finance_transactions", {"search": "company"}), ("finance_spend", {"account": "9902"}),
             ("finance_status", {}), ("finance_networth", {}), ("finance_account_visibility", {})]
    _, over_mcp = mcp_session(business, calls)
    ctx = plugin_ctx()
    for (name, args), (_, text) in zip(calls, over_mcp):
        assert MARK not in text.lower(), (name, args)
        assert MARK not in json.dumps(ctx.call(name, args)).lower(), (name, args)
    assert "no account matches '9901'" in over_mcp[0][1]
    assert json.loads(over_mcp[-1][1])["hidden_count"] == len(HIDDEN)


def test_an_agent_cant_change_a_hidden_accounts_payment(pair):
    _, business = pair
    tid = "zqx_01_08"
    args = {"transaction_id": tid, "category": "Other Shopping"}
    assert "Zqx" in tooldefs.describe("finance_set_category", args, business)[1]
    change(business, hide=HIDDEN)
    with pytest.raises(tooldefs.ToolError, match="unknown transaction"):
        tooldefs.describe("finance_set_category", args, business)
    with pytest.raises(tooldefs.ToolError, match="unknown transaction"):
        tooldefs.apply("finance_set_category", args, business, TODAY)
    with pytest.raises(tooldefs.ToolError, match="matches no transaction"):
        tooldefs.describe("finance_add_rule", {"pattern": "Zqx Supplies", "category": "Other Shopping"}, business)
    with pytest.raises(tooldefs.ToolError):
        tooldefs.describe("finance_track_bill", {"action": "track", "merchant": "Zqx Software", "every": "1m"}, business)


def test_a_sync_answer_for_an_agent_leaves_the_hidden_bank_out(pair):
    _, business = pair
    change(business, hide=HIDDEN)
    conn = db.connect(business)
    answer = {"ok": False, "message": f"2 banks synced, {BANK} needs a login", "added": 3,
              "items": [{"item_id": ITEM, "institution_name": BANK, "error": "ITEM_LOGIN_REQUIRED"},
                        {"item_id": "demo_nova", "institution_name": "Nova", "accounts": [{"account_id": SHARED, "balance": 1}]}]}
    assert visibility.for_agents(conn, answer) == {
        "ok": False, "message": "2 banks synced, a hidden account's bank needs a login", "added": 3,
        "items": [{"item_id": "demo_nova", "institution_name": "Nova", "accounts": []}]}
    visibility.change(conn, unhide=HIDDEN)
    assert visibility.for_agents(conn, answer) is answer
    conn.close()


def test_a_hidden_account_keeps_syncing_and_every_row_is_kept(pair):
    _, business = pair
    conn = db.connect(business)
    tables = ("transactions", "accounts", "balance_snapshots", "holdings", "holding_snapshots", "manual_accounts")
    rows = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in tables}
    visibility.change(conn, hide=HIDDEN)
    net = insights.net_worth(conn, today=TODAY)["net"]
    tx(conn, TODAY.isoformat(), 5000.0, "Zqx Late Charge", account_id=CHECKING, item_id=ITEM)       # what a sync does
    assert insights.net_worth(conn, today=TODAY)["net"] == net
    assert api.transactions(conn, {"q": "Zqx Late Charge"}, TODAY)["total"] == 0
    assert {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in tables} == {**rows, "transactions": rows["transactions"] + 1}
    conn.close()


def test_category_counts_say_how_many_rows_a_delete_moves(pair):
    """catops moves a deleted category's payments, a hidden account's too, so the count shown there includes them."""
    _, business = pair
    conn = db.connect(business)
    count = lambda: {c["name"]: c["transactions"] for c in api.GET_ROUTES["/api/categories/page"](conn, {}, TODAY)["categories"]}  # noqa: E731
    before = count()
    visibility.change(conn, hide=HIDDEN)
    assert count() == before
    conn.close()


# --- single readers ------------------------------------------------------------------------------------------------------

def test_goals_budgets_groups_and_transit_leave_a_hidden_account_out(conn):
    basic(conn)
    acct(conn, "acc_biz", name="Side Business", current=9000.0, mask="7777")
    acct(conn, "acc_biz_cc", name="Side Card", type_="credit", subtype="credit card", current=800.0, mask="7778")
    day = f"{TODAY:%Y-%m}-10"
    tx(conn, day, 40.0, "Market", cat="Groceries")
    tx(conn, day, 60.0, "Wholesale", cat="Groceries", account_id="acc_biz")
    cap(conn, "Groceries", 500)
    tx(conn, TODAY.isoformat(), 300.0, "Side Card Payment", cat="Card payment", account_id="acc_biz")
    goal = goals.create(conn, {"kind": "save", "name": "Cushion", "target": 20000, "track": "account", "account_id": "acc_biz"}, TODAY)
    spent = lambda: next(c for c in reads.budget_status(conn, f"{TODAY:%Y-%m}", TODAY)["caps"]  # noqa: E731
                         if c["category"] == "Groceries")["spent"]
    full = spent()
    visibility.change(conn, hide=["acc_biz", "acc_biz_cc"])
    assert (full, spent()) == (100.0, 40.0)
    row = next(g for g in goals.payload(conn, TODAY)["goals"] if g["id"] == goal["id"])
    assert row["excluded_account"] and row["progress"] is None and "Side Business" not in json.dumps(goals.payload(conn, TODAY))
    assert all("acc_biz" not in json.dumps(e) for e in transit.entries(conn, TODAY, insights.excluded_accounts(conn)))
    visibility.change(conn, unhide=["acc_biz", "acc_biz_cc"])
    assert spent() == 100.0
    assert next(g for g in goals.payload(conn, TODAY)["goals"] if g["id"] == goal["id"])["progress"] == 9000.0


def test_a_hidden_loan_isnt_in_its_cars_equity(conn):
    car = manual.create(conn, {"kind": "vehicle", "vehicle_make": "Zenith", "vehicle_model": "Mesa", "vehicle_year": 2019,
                               "name": "Van", "balance": 20000}, TODAY)
    loan = manual.create(conn, {"kind": "loan", "name": "Van Loan", "institution": "Lender", "subtype": "auto", "balance": 12000,
                                "original_amount": 15000, "monthly_payment": 300}, TODAY)
    with conn:
        conn.execute("UPDATE manual_accounts SET linked_loan_id = ? WHERE id = ?", (loan["id"], car["id"]))
    row = lambda: conn.execute("SELECT * FROM manual_accounts WHERE id = ?", (car["id"],)).fetchone()  # noqa: E731
    assert valuation.linked_loan(conn, row(), TODAY)["balance"] == 12000
    visibility.change(conn, hide=[f"manual:{loan['id']}"])
    assert valuation.linked_loan(conn, row(), TODAY) is None



# --- a car or home linked to a hidden loan (#67): nothing of the loan shows, and the link stays -----------------------------

@pytest.fixture(params=["synced", "manual"])
def financed(request, conn):
    """(conn, the home's id, its loan's id, the link's field, the id as the visibility settings know it)."""
    basic(conn)
    if request.param == "synced":
        acct(conn, "acc_mtg", name="Zqx Mortgage", type_="loan", subtype="mortgage", current=310250.55, mask="5678")
        field, loan, key = "linked_account_id", "acc_mtg", "acc_mtg"
    else:
        loan = manual.create(conn, {"kind": "loan", "name": "Zqx Mortgage", "institution": "Zqx Lender", "subtype": "mortgage",
                                    "balance": 310250.55, "original_amount": 400000, "monthly_payment": 2100}, TODAY)["id"]
        field, key = "linked_loan_id", f"manual:{loan}"
    home = manual.create(conn, {"kind": "property", "name": "Home", "balance": 500000, field: loan}, TODAY)["id"]
    return conn, home, loan, field, key


def test_hiding_a_linked_loan_takes_it_off_the_page_and_counting_it_brings_the_same_equity_back(financed):
    conn, home, loan, field, key = financed
    before = valuation.detail(conn, home, TODAY)
    assert before["loan"]["equity"] == 189749.45 and before["loan_hidden"] is False
    assert [o["id"] for o in api.accounts(conn, {}, TODAY)["loan_options"]] == [loan]
    visibility.change(conn, hide=[key])
    page = valuation.detail(conn, home, TODAY)
    assert (page["loan"], page["loan_hidden"], page[field]) == (None, True, loan)
    assert mentions(page) == [] and "310250" not in json.dumps(page) and "189749" not in json.dumps(page)
    d = api.accounts(conn, {}, TODAY)
    assert d["loan_options"] == []
    for listed in (d["manual"], api.GET_ROUTES["/api/manual"](conn, {}, TODAY)["accounts"]):   # the page, the edit form
        assert [m["loan_hidden"] for m in listed if m["id"] == home] == [True]
    # the form is saved: with the link left alone, as the dashboard sends it, and with every field sent again
    api.manual_edit(conn, home, {"name": "Lake Home"}, TODAY)
    api.manual_edit(conn, home, {"name": "Lake House", field: loan}, TODAY)
    assert manual.get(conn, home)[field] == loan
    visibility.change(conn, unhide=[key])
    after = valuation.detail(conn, home, TODAY)
    assert after["loan"] == before["loan"] and after["loan_hidden"] is False


def test_a_hidden_loan_cant_be_newly_linked(financed):
    conn, home, loan, field, key = financed
    visibility.change(conn, hide=[key])
    cabin = manual.create(conn, {"kind": "property", "name": "Cabin", "balance": 90000}, TODAY)["id"]
    with pytest.raises(api.ApiError, match="hidden from your totals"):
        api.manual_edit(conn, cabin, {field: loan}, TODAY)
    with pytest.raises(api.ApiError, match="hidden from your totals"):
        api.manual_create(conn, {"kind": "property", "name": "Barn", "balance": 1, field: loan}, TODAY)
    assert (manual.get(conn, home)[field], manual.get(conn, cabin)[field]) == (loan, None)   # refused: nothing moved
    api.manual_edit(conn, home, {field: None}, TODAY)      # taking the link off is still the owner's to do
    assert manual.get(conn, home)[field] is None and valuation.detail(conn, home, TODAY)["loan_hidden"] is False


def test_the_command_line_neither_offers_nor_links_a_hidden_loan(financed, capsys):
    conn, home, loan, field, key = financed
    flag = "--synced-loan" if field == "linked_account_id" else "--loan"
    cabin = manual.create(conn, {"kind": "property", "name": "Cabin", "balance": 90000}, TODAY)["id"]
    offered = f"--synced-loan {loan}"
    assert cli.main(["manual", "list"]) == 0
    assert (offered in capsys.readouterr().out) is (field == "linked_account_id")
    visibility.change(conn, hide=[key])
    assert cli.main(["manual", "list"]) == 0
    out = capsys.readouterr().out
    assert "--synced-loan" not in out and "synced loans" not in out
    assert cli.main(["manual", "edit", str(cabin), flag, str(loan)]) == 2
    assert "hidden from your totals" in capsys.readouterr().err
    assert cli.main(["manual", "edit", str(home), "--name", "Lake Home"]) == 0
    assert (manual.get(conn, home)[field], manual.get(conn, cabin)[field]) == (loan, None)
    visibility.change(conn, unhide=[key])
    assert cli.main(["manual", "edit", str(cabin), flag, str(loan)]) == 0 and manual.get(conn, cabin)[field] == loan


def test_a_linked_loan_thats_only_a_duplicate_or_gone_isnt_a_hidden_one(conn):
    basic(conn)
    acct(conn, "acc_mtg", name="Mortgage", type_="loan", subtype="mortgage", current=310250.55, mask="5678")
    acct(conn, "simplefin:C:1", name="Mortgage copy", type_="loan", subtype="mortgage", current=310250.55, mask="5678")
    home = manual.create(conn, {"kind": "property", "name": "Home", "balance": 500000, "linked_account_id": "simplefin:C:1"}, TODAY)["id"]
    pair = {"simplefin": "simplefin:C:1", "plaid": "acc_mtg", "simplefin_name": "Mortgage copy", "plaid_name": "Mortgage",
            "mask": "5678", "picked": "plaid"}
    visibility.save_duplicates(conn, ["simplefin:C:1"], [pair])
    page = valuation.detail(conn, home, TODAY)
    assert (page["loan"]["equity"], page["loan_hidden"]) == (189749.45, False)          # as before #47
    assert [o["id"] for o in manual.loan_options(conn)] == ["acc_mtg", "simplefin:C:1"]
    visibility.change(conn, hide=["acc_mtg"])                                            # the two are one loan
    page = valuation.detail(conn, home, TODAY)
    assert (page["loan"], page["loan_hidden"], manual.loan_options(conn)) == (None, True, [])
    with conn:                                                                           # its bank is disconnected: gone, not hidden
        conn.execute("UPDATE items SET removed_at = ?", (db.now(),))
    page = valuation.detail(conn, home, TODAY)
    assert (page["loan"], page["loan_hidden"], page["linked_account_id"]) == (None, False, "simplefin:C:1")


def test_no_agent_answer_carries_the_link_to_a_hidden_loan(pair):
    _, business = pair
    conn = db.connect(business)
    for name, link in (("Zenith Cabin", {"linked_account_id": LOAN}), ("Zenith Lodge", {"linked_loan_id": 90})):
        manual.create(conn, {"kind": "property", "name": name, "balance": 80000, **link}, TODAY)
    conn.close()
    change(business, hide=HIDDEN)
    for (name, args), answer in every_tool(business).items():
        assert mentions(answer) == [], (name, args)
        assert not re.search(r'"linked_(loan|account)_id": [^n]', json.dumps(answer)), (name, args)
    # the scrubber itself, whatever a later tool passes through it: a manual account's own row, a page's answer
    conn = db.connect(business)
    rows = [m for m in manual.summary(conn, TODAY)["accounts"] if m["name"].startswith("Zenith ")]
    assert [m["linked_account_id"] or m["linked_loan_id"] for m in rows] == [LOAN, 90]
    assert [(m["linked_account_id"], m["linked_loan_id"]) for m in visibility.for_agents(conn, rows)] == [(None, None)] * 2
    assert all(m["loan_hidden"] for m in rows) and "loan_hidden" not in json.dumps(visibility.for_agents(conn, rows))
    conn.close()

def tracked_bill(conn, start="2026-09-05"):
    """A monthly bill tracked from a charge on the business account, and that charge's id."""
    basic(conn)
    acct(conn, "acc_biz", name="Side Business", current=9000.0, mask="7777")
    tid = tx(conn, start, 80.0, "Quiet Hosting", cat="Other", account_id="acc_biz")
    bills.apply(conn, bills.plan(conn, TODAY, "track", transaction_id=tid, every="1m"), TODAY)
    return tid


def bill_names(conn):
    page = [r["merchant"] for r in insights.recurring(conn, TODAY)["items"]]
    assert ("Quiet Hosting" in json.dumps(reads.bills(conn, TODAY), default=str)) == ("Quiet Hosting" in page)
    return page


@pytest.mark.parametrize("posted", ["same id", "new id", "new id, unlinked"])
def test_a_bill_tracked_from_a_hidden_accounts_charge_goes_with_it(conn, posted):
    """tracked_bills keeps a copy of the first charge. A pending charge gets a new id when it posts."""
    tid = tracked_bill(conn)
    if posted != "same id":
        conn.execute("DELETE FROM transactions WHERE transaction_id = ?", (tid,))
        new = tx(conn, "2026-09-06", 80.0, "Quiet Hosting", cat="Other", account_id="acc_biz")
        if posted == "new id":
            conn.execute("UPDATE transactions SET pending_transaction_id = ? WHERE transaction_id = ?", (tid, new))
        conn.commit()
    assert bill_names(conn) == ["Quiet Hosting"]
    visibility.change(conn, hide=["acc_biz"])
    assert bill_names(conn) == []
    with pytest.raises(bills.BillError) as e:                                    # nor does asking for it by name say it's there
        bills.plan(conn, TODAY, "track", merchant="Quiet", every="1m")
    assert "no merchant matches" in str(e.value) and "Hosting" not in str(e.value)
    visibility.change(conn, unhide=["acc_biz"])
    assert bill_names(conn) == ["Quiet Hosting"]


def test_a_bill_also_paid_from_a_counted_account_keeps_only_that_ones_charges(conn):
    tracked_bill(conn)
    tx(conn, "2026-08-20", 30.0, "Quiet Hosting", cat="Other")
    visibility.change(conn, hide=["acc_biz"])
    bill, = insights.recurring(conn, TODAY)["items"]
    assert (bill["merchant"], bill["amount"], bill["last_date"]) == ("Quiet Hosting", 30.0, "2026-08-20")


def test_a_bill_whose_counted_charges_are_all_old_isnt_drawn(conn):
    tracked_bill(conn)
    tx(conn, "2025-06-20", 30.0, "Quiet Hosting", cat="Other")                    # before a monthly bill's window
    visibility.change(conn, hide=["acc_biz"])
    assert bill_names(conn) == []


def test_the_sections_are_one_table_in_sql_and_in_python(conn):
    basic(conn)
    visibility.change(conn, hide=["acc_cc"])
    assert set(db.POLICY_SECTIONS) == {"everywhere", "networth", "spending", "budgets", "bills", "goals", "investments", "transactions"}
    for section in db.POLICY_SECTIONS:
        assert insights.excluded_accounts(conn, section) == ["acc_cc"]
        assert [r[0] for r in conn.execute("SELECT a.account_id FROM accounts a WHERE "
                                           + db.account_policy_sql("a", section=section))] == ["acc_chk"]
    with pytest.raises(KeyError):
        db.account_policy_sql("a", section="typo")
    with pytest.raises(KeyError):
        insights.excluded_accounts(conn, "typo")


def test_hiding_leaves_the_custom_net_worth_selection_alone(conn):
    basic(conn)
    insights.save_networth_excluded(conn, ["acc_chk"])
    visibility.change(conn, hide=["acc_cc"])
    assert insights.networth_excluded(conn) == ["acc_chk"]
    visibility.change(conn, unhide=["acc_cc"])
    assert insights.networth_excluded(conn) == ["acc_chk"]


# --- the account filter -----------------------------------------------------------------------------------------------------

def ids(page):
    return {r["transaction_id"] for r in page["rows"]}


def test_a_hidden_account_shows_only_when_its_picked_by_name(pair):
    _, business = pair
    conn = db.connect(business)
    get = lambda **p: api.transactions(conn, {"limit": "500", **p}, TODAY)  # noqa: E731
    counted = get(account=[CARD])
    visibility.change(conn, hide=HIDDEN)
    assert get(bank=BANK)["total"] == 0 and get(q=MARK)["total"] == 0 and "hidden_accounts" not in get()
    assert not any(i.startswith(MARK) for i in ids(get(bank="Nova")))
    picked = get(account=[CARD])
    assert (picked["total"], picked["sum"], ids(picked)) == (counted["total"], counted["sum"], ids(counted))
    assert [a["id"] for a in picked["hidden_accounts"]] == [CARD]
    assert not ids(picked) & ids(get(account=[CHECKING]))
    # with a counted one: both, and nothing else
    both = get(account=[CARD, "acc_usb_cc"])
    assert both["total"] == picked["total"] + get(account=["acc_usb_cc"])["total"]
    # every other filter still narrows it, and the list is back to normal afterwards
    assert 0 < get(account=[CARD], category=["Groceries"])["total"] < picked["total"]
    assert get(account=[CARD], bank="Nova")["total"] == 0
    assert get(q=MARK)["total"] == 0 and insights.excluded_accounts(conn)
    assert conn.execute("SELECT COUNT(*) FROM temp.sqlite_master").fetchone()[0] == 0
    conn.close()


def test_the_filter_lists_hidden_accounts_last_and_never_a_duplicate(pair):
    _, business = pair
    conn = db.connect(business)
    visibility.change(conn, hide=[CARD, SHARED])
    visibility.save_duplicates(conn, [CHECKING], [{"simplefin": CHECKING, "plaid": "acc_usb_chk", "picked": "plaid"}])
    facet = api.transactions(conn, {"facets": "1", "month": "2026-08"}, TODAY)["facets"]["accounts"]
    assert [a["id"] for a in facet][-2:] == [SHARED, CARD] and {a["id"] for a in facet[:-2]} == \
        {"acc_nova_chk", "acc_nova_sav", "acc_chase_cc", "acc_usb_chk", "acc_usb_cc"}
    assert [a["state"] for a in facet] == ["counted"] * 5 + ["hidden"] * 2
    for a in facet:
        assert a["count"] == api.transactions(conn, {"account": [a["id"]], "month": "2026-08"}, TODAY)["total"], a["name"]
    with pytest.raises(api.ApiError, match="isn't connected any more"):
        api.transactions(conn, {"account": [CHECKING]}, TODAY)
    with pytest.raises(api.ApiError, match="isn't connected any more"):
        api.transactions(conn, {"account": ["nope' OR 1=1 --"]}, TODAY)
    conn.close()


def test_a_hidden_payment_opened_from_the_filter_takes_a_note_and_a_split(pair):
    _, business = pair
    conn = db.connect(business)
    visibility.change(conn, hide=HIDDEN)
    spent = reads.spend(conn, reads.parse_filters(conn, TODAY, default_period="all"), TODAY)["total"]
    tid = "zqx_01_08"
    assert txmeta.set_meta(conn, tid, {"note": "van parts", "tags": ["fleet"]})
    lines = [{"category": "Groceries", "amount": 41.0}, {"category": "Travel", "amount": 200.0}]
    txmeta.split(conn, tid, lines)
    page = api.transactions(conn, {"account": [CARD], "category": ["Travel"]}, TODAY)
    assert (page["total"], page["sum"]) == (1, 200.0)
    assert reads.spend(conn, reads.parse_filters(conn, TODAY, default_period="all"), TODAY)["total"] == spent
    assert "fleet" not in {t["name"] for t in txmeta.all_tags(conn)}
    conn.close()


def test_a_hidden_payment_opened_from_the_filter_takes_a_category_and_says_so(pair):
    _, business = pair
    conn = db.connect(business)
    visibility.change(conn, hide=HIDDEN)
    spent = reads.spend(conn, reads.parse_filters(conn, TODAY, default_period="all"), TODAY)["total"]
    tid = "zqx_01_08"
    for make_rule in (False, True):
        got = api.set_transaction_category(conn, {"transaction_id": tid, "category": "Travel", "make_rule": make_rule})
        assert (got["category"], got["category_source"], bool(got["rule"])) == ("Travel", "user", make_rule)
    assert tid in ids(api.transactions(conn, {"account": [CARD], "category": ["Travel"], "limit": "500"}, TODAY))
    assert reads.spend(conn, reads.parse_filters(conn, TODAY, default_period="all"), TODAY)["total"] == spent
    # the copy that doesn't count is on no page: refused before anything is saved
    visibility.change(conn, unhide=HIDDEN)
    visibility.save_duplicates(conn, [CARD], [{"simplefin": CARD, "plaid": "acc_usb_cc", "picked": "plaid"}])
    with pytest.raises(api.ApiError, match="unknown transaction") as e:
        api.set_transaction_category(conn, {"transaction_id": tid, "category": "Groceries"})
    assert e.value.status == 404
    saved = conn.execute("SELECT c.name FROM classifications z JOIN categories c ON c.id = z.category_id WHERE z.transaction_id = ?", (tid,))
    assert saved.fetchone()[0] == "Travel"
    conn.close()


def test_the_filter_offers_a_hidden_accounts_tags_only_when_its_picked(pair):
    _, business = pair
    conn = db.connect(business)
    tags = lambda **p: {t["name"]: t["count"] for t in api.transactions(conn, {"facets": "1", **p}, TODAY)["facets"]["tags"]}  # noqa: E731
    counted = tags(account=[CARD])
    assert counted["zqxtag"] > 0
    visibility.change(conn, hide=HIDDEN)
    assert tags(account=[CARD])["zqxtag"] == counted["zqxtag"]
    assert "zqxtag" not in tags() and "zqxtag" not in tags(account=["acc_usb_cc"])
    conn.close()


def test_a_saved_filter_keeps_an_account(pair):
    _, business = pair
    conn = db.connect(business)
    visibility.change(conn, hide=[CARD])
    saved = txmeta.save_filter(conn, "Company card", {"account": [CARD]})
    assert saved["filters"] == {"account": CARD} or saved["filters"] == {"account": [CARD]}
    listed = features.saved_filters(conn, {"month": "2026-08"}, TODAY)["filters"]
    assert listed[0]["count"] == api.transactions(conn, {"account": [CARD], "month": "2026-08"}, TODAY)["total"] > 0
    with pytest.raises(txmeta.TxMetaError, match="isn't connected any more"):
        txmeta.save_filter(conn, "Gone", {"account": ["acc_gone"]})
    conn.close()


# --- SimpleFIN duplicates --------------------------------------------------------------------------------------------------

S, P = "simplefin:CON-1:ACT-1", "acc_plaid"


@pytest.fixture
def twin(conn):
    """The same checking account on Plaid ($100) and on SimpleFIN ($200): no question answered yet, Plaid counts."""
    sf.plaid_account(conn, 100.0)
    bridge = sf.duplicate_bridge("200.00")
    sf.claimed(conn, bridge)
    simplefin_sync.confirm(conn, {S: {"type": "checking"}, "CON-1:ACT-1": {"type": "checking"}}, transport=bridge,
                           resolve=sf.PUBLIC, today=sf.TODAY, sleep=lambda s: None, jitter=0)
    assert sf.net(conn) == 100.0
    return bridge


def pick(conn, source):
    simplefin_sync.pick_duplicate_source(conn, S, P, source)
    return sf.net(conn)


@pytest.mark.parametrize("hidden", [S, P])
def test_an_answer_never_counts_a_hidden_account_again(conn, twin, hidden):
    if hidden == S:
        pick(conn, "simplefin")                                    # the copy that counts is the one hidden
    assert visibility.change(conn, hide=[hidden]) and sf.net(conn) == 0.0
    for source in ("simplefin", "plaid", "simplefin", "plaid"):
        assert pick(conn, source) == 0.0, source
        assert visibility.lists(conn)[0] == [hidden]               # an answer changes only the duplicates
    # two accounts after all: the other one was never hidden
    assert pick(conn, "not_duplicate") == (100.0 if hidden == S else 200.0)


@pytest.mark.parametrize("source, counts", [("simplefin", 200.0), ("plaid", 100.0)])
def test_unhiding_never_counts_both_copies(conn, twin, source, counts):
    assert pick(conn, source) == counts
    on, off = (S, P) if source == "simplefin" else (P, S)
    visibility.change(conn, hide=[on])
    assert sf.net(conn) == 0.0
    assert not visibility.change(conn, hide=[off])                 # the copy is already out, and stays SimpleFIN's
    visibility.change(conn, unhide=[on, off])
    assert sf.net(conn) == counts and visibility.lists(conn) == ([], [off])
    insights.save_excluded_accounts(conn, [])                      # `finance account-policy --clear`
    assert sf.net(conn) == counts


def test_hidden_through_an_answer_and_unhidden_by_its_other_copy(conn, twin):
    visibility.change(conn, hide=[P])
    pick(conn, "simplefin")
    assert visibility.state(conn) == {P: "hidden", S: "hidden"}    # an agent is told about neither
    # the owner sees one hidden account and its other copy
    shown = {a["id"]: a["state"] for a in visibility.payload(conn)["accounts"]}
    assert sorted(shown.values()) == ["duplicate", "hidden"]
    assert visibility.resolve(conn, "5108")["state"] == "hidden"
    visibility.change(conn, unhide=[S])                            # the one Settings shows either way
    assert sf.net(conn) == 200.0 and visibility.state(conn) == {P: "duplicate"}


@pytest.mark.parametrize("source", ["simplefin", "plaid", "not_duplicate"])
def test_disconnect_and_reconnect_keep_what_is_hidden(conn, twin, source):
    before = pick(conn, source)
    counts = S if source == "simplefin" else P                     # hide the copy that counts
    visibility.change(conn, hide=[counts])
    hidden = sf.net(conn)
    assert hidden == (200.0 if source == "not_duplicate" else 0.0)
    simplefin_sync.disconnect(conn)
    assert sf.net(conn) == 0.0
    visibility.change(conn, unhide=[counts])
    assert sf.net(conn) == 100.0                                   # Plaid alone: the SimpleFIN rows stay out
    visibility.change(conn, hide=[P])
    sf.reconnect(conn, twin)
    assert sf.net(conn) == hidden
    visibility.change(conn, unhide=[P])
    # disconnecting takes back a 'simplefin' answer (test_simplefin_sync.py), so Plaid counts until it's given again
    assert sf.net(conn) == (100.0 if source == "simplefin" else before)


def test_a_disconnected_simplefin_account_cant_be_counted_from_settings(conn, twin):
    simplefin_sync.disconnect(conn)
    assert not visibility.change(conn, unhide=[S])
    insights.save_excluded_accounts(conn, [])
    assert sf.net(conn) == 100.0


# --- a 0.8.1 database -------------------------------------------------------------------------------------------------------

def as_081(conn):
    """What 0.8.1 stored: excluded_accounts alone."""
    with conn:
        conn.execute("DELETE FROM settings WHERE key IN ('hidden_accounts', 'duplicate_accounts')")
    return json.loads(conn.execute("SELECT value FROM settings WHERE key = 'excluded_accounts'").fetchone()[0])


@pytest.mark.parametrize("source", [None, "simplefin", "plaid"])
def test_a_081_database_sorts_its_list_without_moving_a_total(conn, twin, source):
    acct(conn, "acc_biz", "item_plaid", "Business", current=5000.0, mask="7777")
    if source:
        pick(conn, source)
    with conn:   # `finance account-policy --exclude acc_biz --exclude ghost` on 0.8.1
        old = [*as_081(conn), "acc_biz", "ghost"]
        conn.execute("UPDATE settings SET value = ? WHERE key = 'excluded_accounts'", (json.dumps(old),))
    net, copy = sf.net(conn), P if source == "simplefin" else S
    rows = conn.execute("SELECT COUNT(*) FROM settings").fetchone()[0]
    assert visibility.lists(conn) == (["acc_biz", "ghost"], [copy])
    assert conn.execute("SELECT COUNT(*) FROM settings").fetchone()[0] == rows              # sorted by reading
    other = "plaid" if source == "simplefin" else "simplefin"
    pick(conn, other)
    assert visibility.lists(conn)[0] == ["acc_biz", "ghost"]                               # the first save keeps it
    assert pick(conn, source or "plaid") == net
    assert set(insights.excluded_accounts(conn)) == set(old)
    visibility.change(conn, unhide=["acc_biz"])
    assert sf.net(conn) == net + 5000.0


def test_an_older_versions_later_change_wins(conn, twin):
    """0.9, then 0.8.1 again for a while: it only knows excluded_accounts, so that is what counted."""
    acct(conn, "acc_biz", "item_plaid", "Business", current=5000.0, mask="7777")
    visibility.change(conn, hide=["acc_biz"])
    with conn:
        conn.execute("UPDATE settings SET value = ? WHERE key = 'excluded_accounts'", (json.dumps([S]),))
    assert sf.net(conn) == 5100.0
    assert visibility.lists(conn) == ([], [S]) and not visibility.change(conn, unhide=["acc_biz"])


# --- the commands ------------------------------------------------------------------------------------------------------------

@pytest.fixture
def demo(data_dir, monkeypatch):
    build("demo", config.db_path())
    monkeypatch.setattr(cli, "_today", lambda: TODAY)
    monkeypatch.setattr(tooldefs, "today", lambda: TODAY)
    return config.db_path()


def test_hide_and_unhide_from_the_command_line(demo, capsys):
    code, out, _ = run_cli(["accounts", "hide", "7731", "Smartly Checking", "--json"], capsys)
    got = json.loads(out)
    assert code == 0 and got["changed"] is True and got["counts"] == {"counted": 8, "hidden": 2, "duplicate": 0}
    code, out, _ = run_cli(["accounts", "visibility"], capsys)
    assert code == 0 and out.startswith("8 counted, 2 hidden everywhere, 0 duplicate\n")
    assert "Nova Savings ••7731  Nova  hidden everywhere  acc_nova_sav" in out
    code, out, _ = run_cli(["account-policy", "--json"], capsys)      # the same accounts, the same shape as before
    assert code == 0 and json.loads(out)["excluded_accounts"] == ["acc_nova_sav", "acc_usb_chk"]
    assert {"excluded_accounts", "unresolved", "count", "resolved_count", "coverage"} <= set(json.loads(out))
    code, out, _ = run_cli(["accounts", "--json"], capsys)
    assert code == 0 and json.loads(out)["hidden_count"] == 2 and "Nova Savings" not in out
    code, out, _ = run_cli(["accounts", "unhide", "7731"], capsys)
    assert code == 0 and out.startswith("Saved. 9 counted, 1 hidden everywhere")
    code, out, _ = run_cli(["accounts", "unhide", "7731"], capsys)
    assert code == 0 and out.startswith("Nothing to change.")


@pytest.mark.parametrize("words, reason", [
    (["7731", "nope"], "no account matches 'nope'"), (["Nova"], "'Nova' matches 4 accounts"), ([""], "name an account")])
def test_a_command_that_cant_be_done_changes_nothing(demo, capsys, words, reason):
    code, out, err = run_cli(["accounts", "hide", *words], capsys)
    assert code == 2 and out == "" and reason in err
    conn = db.connect(demo)
    assert insights.excluded_accounts(conn) == []
    conn.close()


def test_the_command_wont_touch_a_duplicate_copy(conn, twin, data_dir, capsys):
    path = conn.execute("PRAGMA database_list").fetchone()[2]
    if path != str(config.db_path()):
        pytest.skip("the conn fixture isn't the configured database")
    code, _, err = run_cli(["accounts", "unhide", S], capsys)
    assert code == 2 and "duplicate copy" in err
    code, out, err = run_cli(["account-policy", "--clear", "--json"], capsys)
    assert code == 0 and json.loads(out)["excluded_accounts"] == [S] and "1 duplicate SimpleFIN account stays left out" in err


# --- the agent tools ----------------------------------------------------------------------------------------------------------

def test_the_agent_tool_hides_after_approval_and_never_confirms_a_hidden_account(demo):
    ctx = plugin_ctx()
    hide = {"action": "hide", "account": "7731"}
    asked = ctx.call("finance_set_account_visibility", hide)["directive"]
    assert asked["action"] == "approve" and "Hide Nova Savings ••7731 (Nova) everywhere" in asked["message"]
    conn = db.connect(demo)
    assert insights.excluded_accounts(conn) == []                                        # asking changes nothing
    done = ctx.approved("finance_set_account_visibility", hide)
    assert done["applied"] and done["hidden_count"] == 1 and "Nova Savings" not in json.dumps(done)
    assert insights.excluded_accounts(conn) == ["acc_nova_sav"]
    # hiding it again, or a name that was never there: the same refusal
    said = [ctx.call("finance_set_account_visibility", {"action": "hide", "account": x})["directive"] for x in ("7731", "0000")]
    assert [s["action"] for s in said] == ["block", "block"]
    assert said[0]["message"].replace("7731", "0000") == said[1]["message"]
    # counting: the approval card says the same for both
    said = [ctx.call("finance_set_account_visibility", {"action": "count", "account": x})["directive"]["message"] for x in ("7731", "0000")]
    assert said[0].replace("7731", "0000") == said[1] and "Savings" not in said[0]
    assert "no hidden account matches" in ctx.approved("finance_set_account_visibility", {"action": "count", "account": "0000"})["error"]
    assert ctx.approved("finance_set_account_visibility", {"action": "count", "account": "7731"})["hidden_count"] == 0
    assert insights.excluded_accounts(conn) == []
    conn.close()


def test_an_approval_never_covers_the_next_visibility_change(demo, monkeypatch):
    """Hermes files a "session" or "always" answer under the directive's rule_key, else under the tool's name: then a yes to
    hiding one account would let an agent count any other again without asking."""
    hook = plugin_ctx().hooks["pre_tool_call"][0]

    def ask(action, account):
        return hook(tool_name="finance_set_account_visibility", args={"action": action, "account": account}, task_id="t")

    def boom(*a, **k):
        raise RuntimeError("disk on fire")

    asked = [ask("hide", "7731"), ask("count", "7731"), ask("count", "7731"), ask("count", "0000")]
    monkeypatch.setattr(tooldefs, "describe", boom)
    asked.append(ask("count", "7731"))                                   # it can't be described: still its own approval
    assert [x["action"] for x in asked] == ["approve"] * 5, asked
    keys = [x.get("rule_key") or "" for x in asked]
    assert len(set(keys)) == 5 and all(k.startswith("finance_set_account_visibility:") for k in keys), keys


# --- the dashboard's endpoint ---------------------------------------------------------------------------------------------------

def test_the_settings_endpoint_changes_one_account(conn, twin):
    acct(conn, "acc_biz", "item_plaid", "Business", current=5000.0, mask="7777")
    post = lambda **d: features.POST_ROUTES["/api/accounts/visibility"](conn, d, TODAY)  # noqa: E731
    got = post(id="acc_biz", state="hidden")
    assert got["changed"] and got["counts"] == {"counted": 1, "hidden": 1, "duplicate": 1}
    copy = next(a for a in got["accounts"] if a["state"] == "duplicate")
    assert copy["id"] == S and copy["duplicate_of"]["id"] == P
    assert post(id="acc_biz", state="counted")["counts"]["hidden"] == 0
    for bad, status in (({"id": "gone", "state": "hidden"}, 404), ({"id": S, "state": "counted"}, 409), ({"id": S, "state": "hidden"}, 409),
                        ({"id": "acc_biz", "state": "off"}, 400), ({"state": "hidden"}, 400), ({"id": ["acc_biz"], "state": "hidden"}, 400)):
        with pytest.raises(api.ApiError) as e:
            post(**bad)
        assert e.value.status == status, bad
    assert visibility.lists(conn) == ([], [S])
