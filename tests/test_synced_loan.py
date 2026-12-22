"""Issue #67: a car or home can be linked to a synced loan or mortgage (manual_accounts.linked_account_id). Equity is the
value minus the bank's balance, and the link never changes a total: the debt counts once, as the synced account."""

from __future__ import annotations

import json
import sqlite3
import sys
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import audit_numbers  # noqa: E402
from conftest import account, add_item
from hermes_finance import api, cli, db, enablebanking, insights, manual, portfolio, sync, tooldefs, valuation, visibility
from test_tools_task17 import READ_CALLS

TODAY = date(2026, 11, 2)
T = "2026-11-01T00:00:00Z"


def add_loan(conn, account_id="acc_mtg", item_id="item_a", name="Home Mortgage", balance=310250.55, currency="USD",
             type_="loan", subtype="mortgage", mask="5678"):
    with conn:
        conn.execute("INSERT INTO accounts (account_id, item_id, name, mask, type, subtype, current_balance, iso_currency, "
                     "updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                     (account_id, item_id, name, mask, type_, subtype, balance, currency, T))
    return account_id


def add_terms(conn, account_id="acc_mtg", item_id="item_a", kind="mortgage", payment=2100.25, rate=5.125,
              due="2026-12-01"):
    with conn:
        conn.execute("INSERT INTO liabilities (account_id, kind, item_id, minimum_payment_amount, next_payment_due_date, "
                     "interest_rate, updated_at) VALUES (?,?,?,?,?,?,?)", (account_id, kind, item_id, payment, due, rate, T))


def home(conn, balance=500000, **kw):
    return manual.create(conn, {"kind": "property", "name": "Home", "balance": balance, **kw}, TODAY)


def car(conn, **kw):
    return manual.create(conn, {"kind": "vehicle", "name": "Car", "balance": 20000, "vehicle_year": 2020,
                                "vehicle_make": "Zenith", "vehicle_model": "Comet", **kw}, TODAY)


def typed_loan(conn, balance=5907.88, **kw):
    return manual.create(conn, {"kind": "loan", "name": "Car Loan", "institution": "TFS", "subtype": "auto",
                                "original_amount": 30000, "balance": balance, "monthly_payment": 465.1, **kw}, TODAY)


def loan_of(conn, asset):
    return valuation.detail(conn, asset["id"], TODAY)["loan"]


@pytest.fixture
def bank(conn):
    add_item(conn, name="Fictional Bank")
    return conn


# --- equity -------------------------------------------------------------------------------------------------------------

def test_equity_is_the_value_minus_the_synced_balance_to_the_cent(bank):
    add_loan(bank)
    add_terms(bank)
    h = home(bank, 500000.10, linked_account_id="acc_mtg")
    assert (h["linked_account_id"], h["linked_loan_id"]) == ("acc_mtg", None)
    loan = loan_of(bank, h)
    assert (loan["id"], loan["synced"], loan["name"], loan["institution"], loan["currency"]) == \
        ("acc_mtg", True, "Home Mortgage", "Fictional Bank", "USD")
    assert (loan["balance"], loan["equity"], loan["loan_share"]) == (310250.55, 189749.55, 0.6205)
    assert (loan["monthly_payment"], loan["interest_rate"], loan["next_payment"]) == (2100.25, 5.125, "2026-12-01")
    # the payoff is the Loans & debt page's own, from the same bank figures
    row = next(x for x in portfolio.debt(bank, TODAY)["loans"] if x["id"] == "acc_mtg")
    assert (loan["payoff_month"], loan["payments_left"]) == (row["payoff"]["payoff_month"], row["payoff"]["payments_left"])
    assert loan["payments_left"] > 0


def test_equity_follows_the_next_sync(conn, client, fake):
    add_item(conn, products=("transactions",))
    mortgage = lambda current: account("acc_mtg", "Home Mortgage", "5678", "loan", "mortgage", current, None)  # noqa: E731
    for current, equity in ((310250.55, 189749.45), (309400.20, 190599.80)):
        fake.on("/accounts/get", {"accounts": [mortgage(current)]})
        fake.on("/transactions/sync", {"added": [], "modified": [], "removed": [], "next_cursor": "c1", "has_more": False,
                                       "accounts": [mortgage(current)]})
        sync.sync_all(conn, client)
        if not manual.rows(conn):
            h = home(conn, linked_account_id="acc_mtg")
        assert loan_of(conn, h)["equity"] == equity


@pytest.mark.parametrize("terms, shown", [
    (None, (None, None, None)),
    ({"payment": None, "rate": 5.125, "due": None}, (None, 5.125, None)),
    ({"payment": 2100.25, "rate": None, "due": "2026-12-01"}, (2100.25, None, "2026-12-01")),
])
def test_what_the_bank_does_not_report_is_left_empty(bank, terms, shown):
    add_loan(bank)
    if terms:
        add_terms(bank, **terms)
    loan = loan_of(bank, home(bank, linked_account_id="acc_mtg"))
    assert (loan["monthly_payment"], loan["interest_rate"], loan["next_payment"]) == shown
    assert loan["payoff_month"] is None and loan["payments_left"] is None      # never worked out from half the terms
    assert loan["equity"] == 189749.45


@pytest.mark.parametrize("balance, equity, share", [(0, 500000.0, 0.0), (None, None, None)])
def test_a_zero_balance_is_all_equity_and_a_missing_one_is_no_equity(bank, balance, equity, share):
    add_loan(bank, balance=balance)
    add_terms(bank)
    loan = loan_of(bank, home(bank, linked_account_id="acc_mtg"))
    assert (loan["balance"], loan["equity"], loan["loan_share"]) == (balance, equity, share)
    assert loan["payoff_month"] is None


# --- totals -------------------------------------------------------------------------------------------------------------

def totals(conn):
    """Every total a link could touch: net worth with its groups and history, and the Loans & debt page."""
    return json.loads(json.dumps({"networth": insights.net_worth(conn, today=TODAY), "debt": portfolio.debt(conn, TODAY)}))


def test_a_link_changes_no_total_and_no_history(bank):
    add_loan(bank)
    add_terms(bank)
    with bank:
        for day, balance in (("2026-10-01", 311000.10), ("2026-11-01", 310250.55)):
            bank.execute("INSERT INTO balance_snapshots (account_id, date, current, iso_currency) VALUES ('acc_mtg',?,?,'USD')",
                         (day, balance))
    h = home(bank)
    before = totals(bank)
    assert before["networth"]["history"] and before["networth"]["debts"] == 310250.55
    manual.edit(bank, h["id"], {"linked_account_id": "acc_mtg"}, TODAY)
    assert loan_of(bank, h)["equity"] == 189749.45
    assert totals(bank) == before
    manual.edit(bank, h["id"], {"linked_account_id": None}, TODAY)
    assert totals(bank) == before and loan_of(bank, h) is None


# --- one loan at most ---------------------------------------------------------------------------------------------------

def test_setting_one_kind_of_loan_clears_the_other(bank):
    add_loan(bank)
    typed = typed_loan(bank)
    c = car(bank, linked_loan_id=typed["id"])
    links = lambda m: (m["linked_loan_id"], m["linked_account_id"])  # noqa: E731
    assert links(c) == (typed["id"], None)
    assert links(manual.edit(bank, c["id"], {"linked_account_id": "acc_mtg"}, TODAY)) == (None, "acc_mtg")
    assert links(manual.edit(bank, c["id"], {"name": "Renamed"}, TODAY)) == (None, "acc_mtg")
    assert links(manual.edit(bank, c["id"], {"linked_loan_id": typed["id"]}, TODAY)) == (typed["id"], None)
    # a form that sends both fields, one of them empty, sets the one it names
    assert links(manual.edit(bank, c["id"], {"linked_loan_id": None, "linked_account_id": "acc_mtg"}, TODAY)) == (None, "acc_mtg")
    assert links(manual.edit(bank, c["id"], {"linked_loan_id": typed["id"], "linked_account_id": None}, TODAY)) == (typed["id"], None)
    for write in (lambda d: manual.edit(bank, c["id"], d, TODAY), lambda d: car(bank, **d)):
        with pytest.raises(manual.ManualError, match="not both") as e:
            write({"linked_loan_id": typed["id"], "linked_account_id": "acc_mtg"})
        assert e.value.field == "linked_account_id"
    assert links(manual.get(bank, c["id"])) == (typed["id"], None) and len(manual.rows(bank)) == 2


def test_a_manual_link_works_as_before(bank):
    typed = typed_loan(bank)
    loan = loan_of(bank, car(bank, linked_loan_id=typed["id"]))
    assert (loan["id"], loan["synced"], loan["equity"], loan["monthly_payment"]) == (typed["id"], False, 14092.12, 465.1)
    manual.archive(bank, typed["id"], TODAY)
    assert loan_of(bank, manual.rows(bank)[0]) is None


def test_only_a_loan_on_a_connected_login_is_accepted(bank):
    add_loan(bank, "acc_card", type_="credit", subtype="credit card")
    add_loan(bank, "acc_chk", type_="depository", subtype="checking")
    add_item(bank, "item_gone", "ins_2", "Old Bank", removed=True)
    add_loan(bank, "acc_gone", "item_gone")
    h = home(bank)
    for bad in ("acc_card", "acc_chk", "acc_gone", "nope", "", "  ", 1, True):
        with pytest.raises(manual.ManualError, match="Synced loan must be a loan from a connected bank") as e:
            manual.edit(bank, h["id"], {"linked_account_id": bad}, TODAY)
        assert e.value.field == "linked_account_id"
    assert manual.get(bank, h["id"])["linked_account_id"] is None
    with pytest.raises(manual.ManualError, match="doesn't apply to loan"):
        manual.validate("loan", {"linked_account_id": "acc_mtg"}, TODAY, partial=True)


# --- the account goes away, and comes back ------------------------------------------------------------------------------

@pytest.mark.parametrize("gone, back", [
    ("UPDATE items SET removed_at = '2026-11-02T00:00:00Z'", "UPDATE items SET removed_at = NULL"),
    ("DELETE FROM accounts WHERE account_id = 'acc_mtg'", None),
])
def test_a_loan_that_goes_away_shows_no_equity_and_comes_back(bank, gone, back):
    add_loan(bank)
    h = home(bank, linked_account_id="acc_mtg")
    with bank:
        bank.execute(gone)
    assert loan_of(bank, h) is None and manual.loan_options(bank) == []
    # the form still saves while it's gone, with every field it holds, and keeps the link
    kept = manual.edit(bank, h["id"], {"name": "Our home", "linked_loan_id": None, "linked_account_id": "acc_mtg"}, TODAY)
    assert (kept["name"], kept["linked_account_id"]) == ("Our home", "acc_mtg")
    if back:
        with bank:
            bank.execute(back)
    else:
        add_loan(bank)
    assert loan_of(bank, h)["equity"] == 189749.45


# --- a balance that isn't current gives no equity (Enable Banking) ----------------------------------------------------------

LOAN, CURRENT = "fixture-loan", "fixture-current"
EXPIRED = "2026-01-01T00:00:00Z"


def consent(*shared):
    kinds = {LOAN: ("LOAN", "Home loan"), CURRENT: ("CACC", "Current")}
    return {"psu_type": "personal", "aspsp": {"country": "ES", "name": "Example Bank"},
            "access": {"valid_until": "2099-01-01T00:00:00Z"},
            "accounts": [{"identification_hash": x, "identification_hashes": [], "uid": str(uuid4()), "currency": "USD",
                          "cash_account_type": kinds[x][0], "product": kinds[x][1]} for x in shared]}


class Aisp:
    """A connected bank with a current account and a 300,000 loan, both synced once, and a 500,000 home on the loan."""

    def __init__(self, conn):
        self.conn, self.today = conn, date.today()
        self.renew(CURRENT, LOAN)
        self.item, = enablebanking.items(conn)
        self.sync()
        self.loan = conn.execute("SELECT account_id FROM accounts WHERE type = 'loan'").fetchone()[0]
        self.home = manual.create(conn, {"kind": "property", "name": "Home", "balance": 500000,
                                         "linked_account_id": self.loan}, self.today)["id"]

    def renew(self, *shared):
        enablebanking.attach(self.conn, "Example Bank", "ES", consent(*shared))

    def sync(self):
        return enablebanking.sync(self.conn, self.item)

    def deadline(self, until, account="%"):
        with self.conn:
            self.conn.execute("UPDATE ais_accounts SET valid_until = ? WHERE account_id LIKE ?", (until, account))

    def path(self):
        return Path(self.conn.execute("PRAGMA database_list").fetchone()["file"])

    def shown(self):
        return valuation.detail(self.conn, self.home, self.today)["loan"]

    def offered(self):
        return [x["id"] for x in api.accounts(self.conn, self.today)["loan_options"]]

    def totals(self):
        nw = insights.net_worth(self.conn, today=self.today)
        debt = portfolio.debt(self.conn, self.today)
        return json.dumps([nw["net"], nw["assets"], nw["debts"], nw["history"], [(x["id"], x["balance"]) for x in debt["loans"]]])


@pytest.fixture
def aisp(conn, monkeypatch):
    def request(path, *, query=None, **kw):
        if path.endswith("/balances"):   # a bank reports what is owed as a negative balance
            return {"balances": [{"balance_type": "CLBD", "balance_amount": {"amount": "-300000", "currency": "USD"}}]}
        return {"transactions": []}
    monkeypatch.setattr(enablebanking, "request", request)
    return Aisp(conn)


def test_a_loan_left_out_of_a_renewed_consent_then_shared_again_then_synced(aisp):
    conn = aisp.conn
    other = manual.create(conn, {"kind": "property", "name": "Cabin", "balance": 90000}, aisp.today)["id"]
    before = aisp.totals()
    assert "300000" in before and aisp.shown()["equity"] == 200000 and aisp.offered() == [aisp.loan]
    # 1. renewed without the loan: no sync can refresh it, so it's treated like one whose bank is disconnected
    aisp.renew(CURRENT)
    aisp.sync()
    assert aisp.shown() is None and aisp.offered() == [] and aisp.totals() == before
    with pytest.raises(manual.ManualError) as e:
        manual.edit(conn, other, {"linked_account_id": aisp.loan}, aisp.today)
    assert e.value.field == "linked_account_id"
    # 2. shared again: linked and offered, but the balance is the one from before until a sync brings a new one
    aisp.renew(CURRENT, LOAN)
    loan = aisp.shown()
    assert (loan["id"], loan["balance"], loan["equity"], loan["loan_share"], loan["retained_booked"]) == \
        (aisp.loan, 300000, None, None, True)
    assert loan["booked_as_of"] == db.ais_balance_state(conn)[aisp.loan]["booked_as_of"] is not None
    assert aisp.offered() == [aisp.loan] and aisp.totals() == before
    # 3. synced
    aisp.sync()
    assert (aisp.shown()["equity"], aisp.shown()["retained_booked"], aisp.offered()) == (200000, False, [aisp.loan])
    assert aisp.totals() == before


def test_the_totals_stay_the_same_while_a_loan_is_not_shared(aisp):
    before = aisp.totals()
    for shared in ((CURRENT,), (CURRENT, LOAN)):
        aisp.renew(*shared)
        assert aisp.totals() == before
        aisp.sync()
        assert aisp.totals() == before


def test_saving_the_form_while_the_loan_is_not_shared_keeps_the_link(aisp):
    aisp.renew(CURRENT)
    kept = api.manual_edit(aisp.conn, aisp.home, {"name": "Our home", "linked_account_id": aisp.loan}, aisp.today)
    assert (kept["name"], kept["linked_account_id"]) == ("Our home", aisp.loan)
    aisp.renew(CURRENT, LOAN)
    aisp.sync()
    assert aisp.shown()["equity"] == 200000


def test_no_payoff_from_a_carried_forward_balance(aisp):
    add_terms(aisp.conn, aisp.loan, aisp.item)
    assert aisp.shown()["payoff_month"]
    aisp.renew(CURRENT, LOAN)
    loan = aisp.shown()
    assert (loan["payoff_month"], loan["payments_left"], loan["monthly_payment"], loan["interest_rate"]) == (None, None, 2100.25, 5.125)


@pytest.mark.parametrize("provider", ["plaid", "simplefin"])
def test_the_consent_rule_never_touches_a_loan_of_another_provider(aisp, provider):
    conn = aisp.conn
    add_item(conn, name="Fictional Bank")
    with conn:
        conn.execute("UPDATE items SET provider = ? WHERE item_id = 'item_a'", (provider,))
    add_loan(conn)
    h = home(conn, linked_account_id="acc_mtg")
    aisp.renew(CURRENT)
    for until in ("2099-01-01T00:00:00Z", EXPIRED):
        aisp.deadline(until)
        loan = loan_of(conn, h)
        assert (loan["equity"], loan["retained_booked"], loan["booked_as_of"]) == (189749.45, False, None)
        assert aisp.offered() == ["acc_mtg"]


def test_a_read_only_connection_gives_no_equity_from_an_old_balance_either(aisp):
    """It can't read who is still shared (uid is hidden), but it does know which balances are carried forward."""
    path = aisp.conn.execute("PRAGMA database_list").fetchone()["file"]
    row = manual.get(aisp.conn, aisp.home)
    with closing(db.connect_readonly(path)) as reader:
        assert db.ais_unshared(reader) == set()                          # not "every one of them"
        assert valuation.linked_loan(reader, row, aisp.today)["retained_booked"] is False
        aisp.renew(CURRENT)
        assert valuation.linked_loan(reader, row, aisp.today)["retained_booked"] is True


@pytest.mark.parametrize("version", [28, 30])
def test_a_database_that_is_not_upgraded_yet_can_be_read(tmp_path, version):
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.executescript((Path(__file__).parent / "fixtures" / f"schema_v{version}.sql").read_text())
    old.close()
    with closing(db.connect_readonly(path)) as reader:
        assert reader.execute("PRAGMA user_version").fetchone()[0] == version
        assert db.ais_unshared(reader) == set()
        assert all(x["retained_booked"] is False for x in manual.synced_loans(reader))


# --- the bank consent expires (Enable Banking) ------------------------------------------------------------------------------

@pytest.mark.parametrize("read_only", [False, True])
def test_an_expired_consent_gives_no_equity_until_a_sync_after_the_renewal(aisp, read_only):
    before, seen = aisp.totals(), aisp.shown()["booked_as_of"]
    with closing((db.connect_readonly if read_only else db.connect)(aisp.path())) as reader:
        def shown():
            """The equity, its share, and whether the balance is carried forward. The rest is the same at every step."""
            loan = valuation.detail(reader, aisp.home, aisp.today)["loan"]
            assert (loan["id"], loan["balance"]) == (aisp.loan, 300000)
            assert [x["id"] for x in manual.loan_options(reader)] == [aisp.loan]
            assert manual.get(reader, aisp.home)["linked_account_id"] == aisp.loan and aisp.totals() == before
            return loan["equity"], loan["loan_share"], loan["retained_booked"], loan["booked_as_of"]
        assert shown() == (200000, 0.6, False, seen)
        aisp.deadline(EXPIRED)                                      # no sync has run since
        assert shown() == (None, None, True, seen)
        assert not aisp.sync()["ok"]
        assert shown() == (None, None, True, seen)
        aisp.renew(CURRENT, LOAN)
        assert shown() == (None, None, True, seen)
        assert aisp.sync()["ok"]
        assert shown()[:3] == (200000, 0.6, False)


def test_no_payoff_while_the_consent_is_expired(aisp):
    add_terms(aisp.conn, aisp.loan, aisp.item)
    payoff = aisp.shown()["payoff_month"]
    aisp.deadline(EXPIRED)
    loan = aisp.shown()
    assert (loan["payoff_month"], loan["payments_left"], loan["monthly_payment"], loan["interest_rate"]) == (None, None, 2100.25, 5.125)
    aisp.renew(CURRENT, LOAN)
    aisp.sync()
    assert aisp.shown()["payoff_month"] == payoff is not None


def consent_state(aisp):
    """Whether the loan has equity on a normal connection, on a read-only one, and by the numbers audit's own SQL."""
    row = manual.get(aisp.conn, aisp.home)
    with closing(db.connect_readonly(aisp.path())) as reader:
        return [aisp.shown()["equity"] == 200000, not valuation.linked_loan(reader, row, aisp.today)["retained_booked"],
                aisp.loan not in audit_numbers.bank_consents(aisp.path())[1]]


@pytest.mark.parametrize("until", ["", "soon", "2099-13-45T00:00:00Z", "2099-01-01", "2099-01-01T00:00:00"])
def test_a_deadline_that_cannot_be_read_counts_as_expired(aisp, until):
    """The last two have no time zone. sync() refuses them all."""
    aisp.deadline(until)
    assert consent_state(aisp) == [False] * 3 and not aisp.sync()["ok"]


@pytest.mark.parametrize("hours", [-12, 0, 5.5, 14])            # the bank's own clock: its date can be a day off from UTC's
@pytest.mark.parametrize("minutes, valid", [(5, True), (-5, False)])
def test_the_deadline_counts_to_the_minute_in_its_own_time_zone(aisp, hours, minutes, valid):
    until = datetime.now(timezone.utc) + timedelta(minutes=minutes)
    aisp.deadline(until.astimezone(timezone(timedelta(hours=hours))).isoformat())
    assert consent_state(aisp) == [valid] * 3 and aisp.sync()["ok"] is valid


@pytest.mark.parametrize("left, valid", [(timedelta(microseconds=1), True), (timedelta(0), False)])
def test_a_consent_ends_at_its_deadline_as_it_does_for_a_sync(aisp, monkeypatch, left, valid):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 11, 2, 23, 30, tzinfo=timezone.utc).astimezone(tz)
    aisp.deadline((Clock.now(timezone(timedelta(hours=2))) + left).isoformat())
    monkeypatch.setattr(enablebanking, "datetime", Clock)
    assert (aisp.shown()["equity"] == 200000) is valid and aisp.sync()["ok"] is valid


def test_the_old_deadline_of_an_account_left_out_does_not_touch_the_loan(aisp):
    aisp.renew(LOAN)
    aisp.sync()
    left_out, = db.ais_unshared(aisp.conn)
    aisp.deadline(EXPIRED, left_out)
    assert consent_state(aisp) == [True] * 3 and aisp.sync()["ok"]


# --- a hidden loan whose balance isn't current (#47): hidden wins, and nothing else is said about it --------------------------

STATES = {"expired": lambda a: a.deadline(EXPIRED), "not shared": lambda a: a.renew(CURRENT),
          "carried forward": lambda a: a.renew(CURRENT, LOAN)}
SECRETS = ("Home loan", "Example Bank", "300000", "300,000", "200000", "200,000", "2026-08-05", "Aug 5", "retained_booked",
           "booked_as_of")


def hide_the_bank(aisp, state):
    """Both accounts hidden, so an agent may not name the bank either, and the loan's last balance on a day of its own."""
    visibility.change(aisp.conn, hide=[r[0] for r in aisp.conn.execute("SELECT account_id FROM accounts")])
    STATES[state](aisp)
    with aisp.conn:
        aisp.conn.execute("UPDATE ais_balance_state SET booked_as_of = '2026-08-05T10:00:00Z'")


def told(answer):
    return [x for x in SECRETS if x in json.dumps(answer, ensure_ascii=False)]


@pytest.mark.parametrize("read_only", [False, True])
@pytest.mark.parametrize("state", STATES)
def test_a_hidden_loan_is_hidden_whatever_its_consent_says(aisp, state, read_only):
    with closing((db.connect_readonly if read_only else db.connect)(aisp.path())) as reader:
        def answers():
            return [valuation.detail(reader, aisp.home, aisp.today), api.accounts(reader, {}, aisp.today)["loan_options"],
                    api.GET_ROUTES["/api/manual"](reader, {}, aisp.today)["accounts"]]
        assert {"Home loan", "Example Bank", "300000", "200000", "booked_as_of"} <= set(told(answers()))    # what must go
        hide_the_bank(aisp, state)
        page, offered, rows = answers()
        assert (page["loan"], page["loan_hidden"], page["linked_account_id"]) == (None, True, aisp.loan)
        assert offered == [] and [m["loan_hidden"] for m in rows] == [True]
        assert told([page, offered, rows]) == []


@pytest.mark.parametrize("state", STATES)
def test_the_command_line_and_agents_say_nothing_about_that_loan(aisp, state, capsys):
    def said():
        out = {}
        for args in (["manual", "list"], ["manual", "list", "--json"]):
            assert cli.main(args) == 0
            out[" ".join(args)] = told(capsys.readouterr().out)
        for name, args in READ_CALLS:
            try:
                answer = tooldefs.run_read(name, args, aisp.path(), aisp.today)
            except tooldefs.ToolError as e:
                answer = str(e)
            out[name, json.dumps(args)] = told(answer)
        return {k: v for k, v in out.items() if v}
    assert {"manual list", "finance_loans", "finance_status"} <= {k if isinstance(k, str) else k[0] for k in said()}
    hide_the_bank(aisp, state)
    assert said() == {}


@pytest.mark.parametrize("state", STATES)
def test_saving_the_form_keeps_that_hidden_link_and_no_other_asset_can_take_it(aisp, state):
    cabin = manual.create(aisp.conn, {"kind": "property", "name": "Cabin", "balance": 90000}, aisp.today)["id"]
    hide_the_bank(aisp, state)
    for data in ({"name": "Lake home"}, {"name": "Our home", "linked_account_id": aisp.loan}):   # the dashboard's, and every field
        kept = api.manual_edit(aisp.conn, aisp.home, data, aisp.today)
        assert (kept["name"], kept["linked_account_id"]) == (data["name"], aisp.loan)
    with pytest.raises(api.ApiError, match="hidden from your totals"):
        api.manual_edit(aisp.conn, cabin, {"linked_account_id": aisp.loan}, aisp.today)
    assert [manual.get(aisp.conn, x)["linked_account_id"] for x in (aisp.home, cabin)] == [aisp.loan, None]


@pytest.mark.parametrize("read_only", [False, True])
def test_a_hidden_loan_of_a_disconnected_bank_is_gone_not_hidden(aisp, read_only):
    hide_the_bank(aisp, "not shared")
    with aisp.conn:
        aisp.conn.execute("UPDATE items SET removed_at = ?", (T,))
    with closing((db.connect_readonly if read_only else db.connect)(aisp.path())) as reader:
        page = valuation.detail(reader, aisp.home, aisp.today)
    assert (page["loan"], page["loan_hidden"], page["linked_account_id"]) == (None, False, aisp.loan)


@pytest.mark.parametrize("read_only", [False, True])
def test_counting_an_expired_loan_again_shows_its_old_balance_and_a_renewal_brings_the_equity_back(aisp, read_only):
    manual.edit(aisp.conn, aisp.home, {"balance": 500000.37}, aisp.today)
    before = aisp.shown()
    assert before["equity"] == 200000.37
    visibility.change(aisp.conn, hide=[aisp.loan])
    aisp.deadline(EXPIRED)
    visibility.change(aisp.conn, unhide=[aisp.loan])
    with closing((db.connect_readonly if read_only else db.connect)(aisp.path())) as reader:
        def page():
            return valuation.detail(reader, aisp.home, aisp.today)
        loan = page()["loan"]
        assert (loan["balance"], loan["retained_booked"], loan["equity"], loan["loan_share"]) == (300000, True, None, None)
        assert loan["booked_as_of"] == before["booked_as_of"] and page()["loan_hidden"] is False
        aisp.renew(CURRENT, LOAN)
        assert page()["loan"]["equity"] is None
        assert aisp.sync()["ok"]
        assert {**page()["loan"], "booked_as_of": None} == {**before, "booked_as_of": None}


# --- a payment date that can't be read ----------------------------------------------------------------------------------

@pytest.mark.parametrize("due", ["2026-13-45", "soon", ""])
def test_an_invalid_payment_date_counts_as_no_date(bank, due):
    add_loan(bank)
    add_terms(bank, due=None)
    h = home(bank, linked_account_id="acc_mtg")
    without, page = loan_of(bank, h), portfolio.debt(bank, TODAY)
    with bank:
        bank.execute("UPDATE liabilities SET next_payment_due_date = ?", (due,))
    assert loan_of(bank, h) == without and without["equity"] == 189749.45 and without["payoff_month"]
    assert portfolio.debt(bank, TODAY) == page                          # Loans & debt works it out the same way


# --- another currency, and the account policy: a synced and a manual loan do the same ---------------------------------------

def car_with_loan(conn, kind, loan_currency, car_currency):
    """The page of a 20,000 car with a 5,907.88 loan, a synced or a manual one. None: no currency stored."""
    if kind == "synced":
        link = {"linked_account_id": add_loan(conn, balance=5907.88, currency=loan_currency, subtype="auto")}
    else:
        link = {"linked_loan_id": typed_loan(conn)["id"]}
        with conn:
            conn.execute("UPDATE manual_accounts SET currency = ? WHERE kind = 'loan'", (loan_currency,))
    c = car(conn, **link)
    with conn:
        conn.execute("UPDATE manual_accounts SET currency = ? WHERE kind = 'vehicle'", (car_currency,))
    return valuation.detail(conn, c["id"], TODAY)


@pytest.mark.parametrize("kind", ["synced", "manual"])
def test_a_loan_in_another_currency_gives_no_equity(bank, kind):
    """Nothing is converted, so nothing is subtracted across currencies. The loan still shows, in its own currency."""
    d = car_with_loan(bank, kind, "EUR", "USD")
    loan = d["loan"]
    assert (loan["equity"], loan["loan_share"]) == (None, None)
    assert (loan["balance"], loan["currency"], d["currency"]) == (5907.88, "EUR", "USD")


@pytest.mark.parametrize("kind", ["synced", "manual"])
@pytest.mark.parametrize("loan_currency, car_currency, equity", [
    ("EUR", "EUR", 14092.12), (None, "EUR", 14092.12), ("EUR", None, 14092.12), (None, None, 14092.12),
    (None, "USD", None), ("USD", None, None)])
def test_a_missing_currency_reads_as_the_display_one_before_the_two_are_compared(bank, kind, loan_currency, car_currency, equity):
    with bank:
        bank.execute("INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES ('region.currency', '\"EUR\"', ?)", (T,))
    assert car_with_loan(bank, kind, loan_currency, car_currency)["loan"]["equity"] == equity


def test_a_loan_left_out_as_a_duplicate_keeps_its_link_and_equity(bank):
    """Its other copy counts, so it leaves the totals. The link changes no total, so it and the equity stay."""
    add_loan(bank)
    add_loan(bank, "acc_copy", name="Home Mortgage copy")
    h = home(bank, linked_account_id="acc_copy")
    assert loan_of(bank, h)["excluded"] is False
    visibility.save_duplicates(bank, ["acc_copy"], [{"simplefin": "acc_copy", "plaid": "acc_mtg", "picked": "plaid"}])
    page = valuation.detail(bank, h["id"], TODAY)
    assert (page["loan"]["equity"], page["loan"]["excluded"], page["loan_hidden"]) == (189749.45, True, False)
    assert [x["id"] for x in portfolio.debt(bank, TODAY)["loans"]] == ["acc_mtg"]
    assert [o["id"] for o in manual.loan_options(bank)] == ["acc_mtg", "acc_copy"]


def test_a_hidden_synced_loan_does_what_a_hidden_manual_loan_does(bank):
    """Hidden everywhere (#47): no equity and not offered. The link stays, so counting them again brings both back."""
    add_loan(bank, balance=5907.88, subtype="auto")
    typed = typed_loan(bank)
    cars = [car(bank, linked_loan_id=typed["id"]), car(bank, linked_account_id="acc_mtg")]
    insights.save_excluded_accounts(bank, ["acc_mtg", f"manual:{typed['id']}"])
    assert [loan_of(bank, c) for c in cars] == [None, None]
    assert portfolio.debt(bank, TODAY)["loans"] == [] == manual.loan_options(bank)
    insights.save_excluded_accounts(bank, [])
    assert [loan_of(bank, c)["equity"] for c in cars] == [14092.12, 14092.12]
    assert [o["id"] for o in manual.loan_options(bank)] == [typed["id"], "acc_mtg"]


# --- the picker's list, and the CLI -----------------------------------------------------------------------------------------

def test_the_api_lists_the_loans_the_picker_offers(bank):
    add_loan(bank)
    add_loan(bank, "acc_nobal", name="New Loan", balance=None, currency=None, mask=None, subtype="auto")
    add_loan(bank, "acc_card", type_="credit", subtype="credit card")
    typed = typed_loan(bank)
    manual.archive(bank, typed_loan(bank, name="Paid", balance=0)["id"], TODAY)
    assert api.accounts(bank, {}, TODAY)["loan_options"] == [
        {"id": typed["id"], "name": "Car Loan", "institution": "TFS", "mask": None, "balance": 5907.88, "currency": "USD",
         "synced": False},
        {"id": "acc_mtg", "name": "Home Mortgage", "institution": "Fictional Bank", "mask": "5678", "balance": 310250.55,
         "currency": "USD", "retained_booked": False, "booked_as_of": None, "synced": True},
        {"id": "acc_nobal", "name": "New Loan", "institution": "Fictional Bank", "mask": None, "balance": None,
         "currency": "USD", "retained_booked": False, "booked_as_of": None, "synced": True}]


@pytest.mark.parametrize("change, old", [(lambda a: None, False), (lambda a: a.deadline(EXPIRED), True), (lambda a: a.renew(CURRENT, LOAN), True)],
                         ids=["current", "expired", "carried-forward"])
def test_the_picker_says_when_a_balance_is_carried_forward(aisp, change, old):
    change(aisp)
    [option] = api.accounts(aisp.conn, {}, aisp.today)["loan_options"]
    assert (option["id"], option["balance"], option["retained_booked"]) == (aisp.loan, 300000, old)
    assert option["booked_as_of"] == aisp.shown()["booked_as_of"]      # the day the equity card names


def test_the_cli_sets_swaps_and_clears_a_synced_loan(bank, monkeypatch, capsys):
    monkeypatch.setattr(cli, "_today", lambda: TODAY)
    add_loan(bank)
    typed, h = typed_loan(bank), home(bank)
    links = lambda: tuple(manual.get(bank, h["id"])[k] for k in ("linked_loan_id", "linked_account_id"))  # noqa: E731
    edit = ["manual", "edit", str(h["id"])]
    assert cli.main([*edit, "--synced-loan", "acc_mtg"]) == 0 and links() == (None, "acc_mtg")
    assert cli.main([*edit, "--loan", str(typed["id"])]) == 0 and links() == (typed["id"], None)
    assert cli.main([*edit, "--synced-loan", "acc_mtg"]) == 0 and links() == (None, "acc_mtg")
    assert cli.main([*edit, "--clear", "linked_account_id"]) == 0 and links() == (None, None)
    capsys.readouterr()
    assert cli.main([*edit, "--synced-loan", "nope"]) == 2
    assert "Synced loan must be a loan from a connected bank" in capsys.readouterr().err
    # where to find the id: `manual list` names the synced loans under the accounts
    assert cli.main(["manual", "list"]) == 0
    assert "--synced-loan acc_mtg" in capsys.readouterr().out


# --- the dashboard moves a loan; the CLI's flags don't ---------------------------------------------------------------------

@pytest.mark.parametrize("kind", ["synced", "manual"])
def test_a_loan_picked_in_the_dashboard_moves_from_the_asset_that_had_it(bank, kind):
    field, loan = ("linked_account_id", add_loan(bank)) if kind == "synced" else ("linked_loan_id", typed_loan(bank)["id"])
    first, second = home(bank, **{field: loan}), car(bank)
    api.manual_edit(bank, second["id"], {"balance": 21000}, TODAY)          # not about the loan: nothing moves
    assert manual.get(bank, first["id"])[field] == loan
    assert api.manual_edit(bank, second["id"], {field: loan}, TODAY)[field] == loan
    assert manual.get(bank, first["id"])[field] is None
    third = api.manual_create(bank, {"kind": "property", "name": "Cabin", "balance": 1, field: loan}, TODAY)
    assert (third[field], manual.get(bank, second["id"])[field]) == (loan, None)
    valuation.edit(bank, first["id"], {field: loan}, TODAY)                  # `finance manual edit --loan`: as before
    assert (manual.get(bank, first["id"])[field], manual.get(bank, third["id"])[field]) == (loan, loan)


# --- a move is one write -------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("kind", ["synced", "manual"])
@pytest.mark.parametrize("new", [False, True])
def test_a_move_is_never_seen_half_saved(bank, kind, new):
    """Another connection looks before every statement of the save: one asset holds the loan each time, never two or none."""
    field, loan = ("linked_account_id", add_loan(bank)) if kind == "synced" else ("linked_loan_id", typed_loan(bank)["id"])
    first, second = home(bank, **{field: loan}), car(bank)
    seen = set()
    with closing(db.connect(bank.execute("PRAGMA database_list").fetchone()["file"])) as reader:
        def look(_sql=""):
            seen.add(tuple(r[0] for r in reader.execute(f"SELECT name FROM manual_accounts WHERE {field} = ?", (loan,))))
        bank.set_trace_callback(look)
        try:
            if new:
                api.manual_create(bank, {"kind": "property", "name": "Cabin", "balance": 1, field: loan}, TODAY)
            else:
                api.manual_edit(bank, second["id"], {field: loan}, TODAY)
        finally:
            bank.set_trace_callback(None)
        look()
    assert seen == {("Home",), ("Cabin" if new else "Car",)}
    assert manual.get(bank, first["id"])[field] is None


@pytest.mark.parametrize("new", [False, True])
def test_a_move_that_fails_half_way_changes_nothing(bank, monkeypatch, new):
    add_loan(bank)
    first, second = home(bank, linked_account_id="acc_mtg"), car(bank)
    before = [tuple(r) for r in manual.rows(bank)]

    def broken(*_):
        raise RuntimeError("disk full")
    monkeypatch.setattr(manual, "move_loan", broken)
    with pytest.raises(RuntimeError):
        if new:
            api.manual_create(bank, {"kind": "property", "name": "Cabin", "balance": 1, "linked_account_id": "acc_mtg"}, TODAY)
        else:
            api.manual_edit(bank, second["id"], {"linked_account_id": "acc_mtg"}, TODAY)
    assert [tuple(r) for r in manual.rows(bank)] == before and not bank.in_transaction
    assert manual.get(bank, first["id"])["linked_account_id"] == "acc_mtg"


@pytest.mark.parametrize("new", [False, True])
def test_no_write_transaction_is_held_during_a_lookup(bank, monkeypatch, new):
    add_loan(bank)
    first = home(bank, linked_account_id="acc_mtg")
    held = []

    def decode(conn, *_):
        held.append(("vin", conn.in_transaction))
        return None, None

    def estimate(conn, *_):
        held.append(("estimate", conn.in_transaction, manual.get(conn, first["id"])["linked_account_id"]))
    monkeypatch.setattr(valuation, "_decode", decode)
    monkeypatch.setattr(valuation, "estimate", estimate)
    monkeypatch.setattr(valuation, "source_on", lambda *_, **__: True)
    looked_up = {"vin": "1HGCM82633A004352", "mileage": 30000, "zip_code": "90001", "linked_account_id": "acc_mtg"}
    if new:
        api.manual_create(bank, {"kind": "vehicle", "name": "Van", "balance": 9000, "vehicle_year": 2003,
                                 "vehicle_make": "Zenith", "vehicle_model": "Comet", **looked_up}, TODAY)
    else:
        api.manual_edit(bank, car(bank)["id"], looked_up, TODAY)
    assert held == [("vin", False), ("estimate", False, None)]           # by the estimate, the move is saved


# --- the numbers audit (scripts/audit_numbers.py) knows when there is no equity --------------------------------------------

OLD_DAY = "Carried forward · observed Aug 5, 2026"


@pytest.mark.parametrize("state, right, wrong", [
    ("carried", {"equity": None, "legend": ["$300,000"], "why": "Equity shows once the balance syncs.", "carried": OLD_DAY},
     {"equity": "$200,000", "legend": ["$300,000", "$200,000"], "why": None, "carried": None}),
    ("expired", {"equity": None, "legend": ["$300,000"], "why": "Equity shows once the balance syncs.", "carried": OLD_DAY},
     {"equity": "$200,000", "legend": ["$300,000", "$200,000"], "why": None, "carried": None}),
    ("undated", {"equity": None, "legend": ["$300,000"], "why": "Equity shows once the balance syncs.",
                 "carried": "Carried forward · date unknown"},
     {"equity": None, "legend": ["$300,000"], "why": "Equity shows once the balance syncs.", "carried": OLD_DAY}),
    ("gone", {"equity": None, "legend": [], "no_loan": True}, {"equity": "$200,000", "legend": ["$300,000", "$200,000"]}),
    ("current", {"equity": "$200,000", "legend": ["$300,000", "$200,000"]},
     {"equity": None, "legend": ["$300,000"], "why": "Equity shows once the balance syncs.", "carried": OLD_DAY}),
    ("hidden", {"equity": None, "legend": [], "why": "Its loan is hidden from totals, so there is no equity to show."},
     {"equity": None, "legend": ["$300,000"], "why": "Equity shows once the balance syncs.", "carried": OLD_DAY}),
])
def test_the_numbers_audit_works_out_from_the_database_when_a_balance_is_not_current(aisp, monkeypatch, state, right, wrong):
    conn = aisp.conn
    if state == "hidden":
        visibility.change(conn, hide=[aisp.loan])
    if state in ("expired", "hidden"):
        aisp.deadline(EXPIRED)
    elif state != "current":
        aisp.renew(*((CURRENT,) if state == "gone" else (CURRENT, LOAN)))
    with conn:
        conn.execute("UPDATE ais_balance_state SET booked_as_of = ?", (None if state == "undated" else "2026-08-05T10:00:00Z",))
    path = Path(conn.execute("PRAGMA database_list").fetchone()["file"])

    def fails(page):
        a = audit_numbers.Audit(log=lambda *_: None)
        details = {aisp.home: valuation.detail(conn, aisp.home, aisp.today)}
        audit_numbers.check_details(a, api.accounts(conn, aisp.today), details, {f"asset-{aisp.home}": page}, path)
        return [r["check"] for r in a.fails() if any(w in r["check"] for w in ("equity", "legend", "loan"))]
    assert fails(right) == []
    assert fails(wrong)
    if state in ("carried", "expired", "gone"):     # an app that takes the old balance for a current one is caught, whatever it says
        monkeypatch.setattr(manual, "ais_unshared", lambda conn: set())
        monkeypatch.setattr(enablebanking, "expired", lambda conn: set(), raising=False)
        monkeypatch.setattr(manual, "ais_balance_state", lambda conn: {})
        assert len(fails(wrong)) >= 3


NO_BALANCE = "Equity shows once the balance syncs."
CURRENCIES = "The loan is in EUR and the car is in USD, so equity can't be worked out."


@pytest.mark.parametrize("balance, currency, right, wrong", [
    (5907.88, "USD", {"equity": "$14,092.12", "legend": ["$5,907.88", "$14,092.12"]}, {"equity": "$14,095", "legend": []}),
    (None, "USD", {"equity": None, "legend": [], "why": NO_BALANCE}, {"equity": "$20,000", "legend": [], "why": None}),
    (5907.88, "EUR", {"equity": None, "legend": ["€5,907.88"], "why": CURRENCIES},
     {"equity": "$14,092.12", "legend": ["$5,907.88", "$14,092.12"], "why": None}),
])
def test_the_numbers_audit_checks_equity_or_the_reason_there_is_none(bank, balance, currency, right, wrong):
    add_loan(bank, balance=balance, currency=currency, subtype="auto")
    asset = car(bank, linked_account_id="acc_mtg")
    acc = api.accounts(bank, TODAY)
    details = {asset["id"]: valuation.detail(bank, asset["id"], TODAY)}

    def fails(page):
        a = audit_numbers.Audit(log=lambda *_: None)
        audit_numbers.check_details(a, acc, details, {f"asset-{asset['id']}": page}, None)
        return [r["check"] for r in a.fails() if "equity" in r["check"] or "legend" in r["check"]]
    assert fails(right) == []
    assert len(fails(wrong)) >= 2
