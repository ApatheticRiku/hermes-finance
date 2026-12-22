"""Issue #66: a login that includes an account without last-4 digits (Plaid's `mask: null`, as PayPal's balance reports).

Such an account cannot be compared by its digits, so the rule asks about the *login* instead: it becomes active only
when no other connected or pending Plaid login exists at that bank, or when the owner answered the possible-same-login
question for exactly that evidence. Every test goes through the HTTP routes, with synthetic data only.
"""

from __future__ import annotations

import pytest

from conftest import TOKEN_NEW, account, add_item, err, item_row, page
from hermes_finance import db, insights
from test_link_pending_slots import EXCHANGE, answer, make_app, payload, post, seed_login

CHECKING = ("4321", "Fictional Checking", "checking")
BALANCE = (None, "Fictional Balance", "paypal")          # no digits
WALLET = (None, "Fictional Wallet", "paypal")            # no digits either


def provider(*accounts):
    """The same accounts as Plaid's own /accounts/get reports them, 100.00 in each."""
    return [account(account_id=f"acc_new_{i}", name=name, mask=mask, subtype=subtype, current=100.0)
            for i, (mask, name, subtype) in enumerate(accounts)]


def plaid_reports(fake, *accounts, item_id="item_new"):
    fake.on(EXCHANGE, {"access_token": TOKEN_NEW, "item_id": item_id})
    fake.on("/accounts/get", {"accounts": provider(*accounts)})
    fake.on("/transactions/sync", page(accounts=provider(*accounts)))


def stuck(conn, item_id="item_new", institution_id="ins_1"):
    """A connection 0.8.1 left on "waiting for verification": stored with its slot row, and no question open."""
    add_item(conn, item_id, institution_id, name="Nova", token=TOKEN_NEW, status="pending_verification")
    with conn:
        conn.execute("""INSERT INTO link_attempts (created_at, institution_id, institution_name, outcome, item_id, accounts)
                        VALUES (?,?,'Nova','exchanged_pending',?,?)""",
                     (db.now(), institution_id, item_id,
                      '[{"name": "Fictional Balance", "mask": "", "subtype": "paypal"}]'))


def assets(conn):
    return insights.net_worth(conn, history=False)["assets"]


def assert_not_counted(conn, fake, item_id="item_new"):
    assert item_row(conn, item_id)["status"] == "pending_verification"
    assert "/transactions/sync" not in fake.paths()
    assert conn.execute("SELECT COUNT(*) FROM accounts WHERE item_id=?", (item_id,)).fetchone()[0] == 0


# --- the only login at the bank: it connects ---------------------------------------------------------------------

@pytest.mark.parametrize("accounts", [(CHECKING, BALANCE), (BALANCE,), (BALANCE, WALLET)],
                         ids=["one-without-digits", "none-has-digits", "two-without-digits"])
def test_the_only_login_at_a_bank_connects(conn, client, fake, accounts):
    plaid_reports(fake, *accounts)
    status, out = post(make_app(client), "/api/exchange", payload(accounts=accounts))
    assert status == 200 and out["sync_ok"], out
    assert item_row(conn, "item_new")["status"] == "active"
    assert assets(conn) == pytest.approx(100.0 * len(accounts))
    assert db.slots_used(conn) == 1 and db.blocked_duplicates(conn) == 0


@pytest.mark.parametrize("other", ["removed", "another bank", "simplefin"])
def test_a_connection_that_is_not_a_plaid_login_there_does_not_ask(conn, client, fake, other):
    add_item(conn, "item_a", "ins_2" if other == "another bank" else "ins_1", name="Harbor", removed=other == "removed")
    if other == "simplefin":
        with conn:
            conn.execute("UPDATE items SET provider='simplefin', access_token='' WHERE item_id='item_a'")
    plaid_reports(fake, BALANCE)
    status, out = post(make_app(client), "/api/exchange", payload(accounts=(BALANCE,)))
    assert status == 200, out
    assert item_row(conn, "item_new")["status"] == "active"


# --- another login at the bank: the owner is asked, before the exchange when Link already shows the case ----------

@pytest.mark.parametrize("accounts", [(CHECKING, BALANCE), (BALANCE,)], ids=["one-without-digits", "none-has-digits"])
def test_another_login_at_the_bank_asks_before_the_exchange(conn, client, fake, accounts):
    seed_login(conn)                                         # Nova, one account with other digits, 1000.00
    app = make_app(client)
    plaid_reports(fake, *accounts)
    status, asked = post(app, "/api/exchange", payload(accounts=accounts))
    assert status == 409 and asked["code"] == "possible_same_login", asked
    assert asked["overlapping"] == [{"name": "Fictional Balance", "mask": ""}]    # only what could not be compared
    assert asked["connection_label"] == "Nova" and "pending_item_id" not in asked
    assert fake.calls == [] and db.slots_used(conn) == 1     # nothing exchanged: a "no" costs no slot

    status, out = post(app, "/api/exchange", dict(payload(accounts=accounts), **answer(asked)))
    assert status == 200 and out["sync_ok"], out             # Connect anyway: not asked a second time
    assert item_row(conn, "item_new")["status"] == "active"
    assert db.slots_used(conn) == 2 and db.blocked_duplicates(conn) == 0
    assert assets(conn) == pytest.approx(1000.0 + 100.0 * len(accounts))


def test_the_question_names_every_login_it_could_be(conn, client, fake):
    """No digits point at one of them, so naming only the first would hide the login it may really repeat."""
    add_item(conn, "item_a", "ins_1", name="Nova")
    add_item(conn, "item_b", "ins_1", name="Nova", token="access-production-second")
    with conn:
        conn.execute("UPDATE items SET created_at='2026-01-01T00:00:00Z' WHERE item_id='item_a'")
    status, asked = post(make_app(client), "/api/exchange", payload(accounts=(BALANCE,)))
    assert status == 409 and asked["connection_label"] == "Nova or Nova · login 2", asked
    assert "through Nova or Nova · login 2." in asked["error"]


@pytest.mark.parametrize("institution_id", ["ins_1", None], ids=["bank-known", "bank-not-confirmed"])
def test_another_login_that_is_itself_pending_without_digits_still_asks(conn, client, fake, institution_id):
    """Its stored accounts have nothing to compare, so only its row says it exists. When Plaid never confirmed its bank
    (item/get failed) the row has no institution id, and the bank's name is what is left to go by."""
    stuck(conn, "item_a", institution_id)
    plaid_reports(fake, BALANCE)
    status, asked = post(make_app(client), "/api/exchange", payload(accounts=(BALANCE,)))
    assert status == 409 and asked["code"] == "possible_same_login", asked
    assert fake.calls == [] and item_row(conn, "item_new") is None


def test_plaid_reporting_an_account_without_digits_that_link_did_not_asks_after_the_exchange(conn, client, fake):
    seed_login(conn)
    app = make_app(client)
    plaid_reports(fake, CHECKING, BALANCE)
    status, asked = post(app, "/api/exchange", payload(accounts=(CHECKING,)))    # Link's own list: digits only
    assert status == 409 and asked["code"] == "possible_same_login", asked
    assert asked["pending_item_id"] == "item_new"
    assert asked["overlapping"] == [{"name": "Fictional Balance", "mask": ""}]
    assert_not_counted(conn, fake)
    assert assets(conn) == pytest.approx(1000.0)

    status, out = post(app, "/api/exchange/verify", dict(answer(asked), item_id="item_new"))
    assert status == 200, out
    assert item_row(conn, "item_new")["status"] == "active" and assets(conn) == pytest.approx(1200.0)


@pytest.mark.parametrize("reported", [(BALANCE, WALLET), (WALLET,)], ids=["one-more", "a-different-one"])
def test_an_answer_does_not_cover_an_account_the_owner_was_not_shown(conn, client, fake, reported):
    seed_login(conn)
    app = make_app(client)
    plaid_reports(fake, *reported)
    status, asked = post(app, "/api/exchange", payload(accounts=(BALANCE,)))
    assert status == 409 and asked["code"] == "possible_same_login", asked
    status, again = post(app, "/api/exchange", dict(payload(accounts=(BALANCE,)), **answer(asked)))
    assert status == 409 and again["code"] == "possible_same_login", again
    assert [a["name"] for a in again["overlapping"]] == [name for _, name, _ in reported]
    assert_not_counted(conn, fake)


def test_an_account_without_digits_far_down_plaids_list_still_asks(conn, client, fake):
    """The stored copy of the accounts is capped at 100. The check itself must read all of them."""
    seed_login(conn)
    many = tuple((f"{5000 + i}", f"Fictional {i}", "checking") for i in range(100))
    plaid_reports(fake, *many, BALANCE)
    status, asked = post(make_app(client), "/api/exchange", payload(accounts=(CHECKING,)))
    assert status == 409 and asked["overlapping"] == [{"name": "Fictional Balance", "mask": ""}], asked
    assert_not_counted(conn, fake)
    assert conn.execute("SELECT json_array_length(accounts) FROM link_attempts WHERE item_id='item_new'"
                        ).fetchone()[0] == 100


# --- a connection already stuck on pending from 0.8.1 -------------------------------------------------------------

def test_check_again_activates_a_stuck_connection_that_is_the_only_login(conn, client, fake):
    stuck(conn)
    plaid_reports(fake, CHECKING, BALANCE)
    status, out = post(make_app(client), "/api/exchange/verify", {"item_id": "item_new"})
    assert status == 200 and out["sync_ok"], out
    assert item_row(conn, "item_new")["status"] == "active" and assets(conn) == pytest.approx(200.0)
    assert db.slots_used(conn) == 1


def test_check_again_asks_about_a_stuck_connection_when_another_login_exists(conn, client, fake):
    seed_login(conn)
    stuck(conn)
    app = make_app(client)
    plaid_reports(fake, CHECKING, BALANCE)
    status, asked = post(app, "/api/exchange/verify", {"item_id": "item_new"})
    assert status == 409 and asked["code"] == "possible_same_login", asked
    assert asked["pending_item_id"] == "item_new" and asked["connection_label"] == "Nova"
    assert_not_counted(conn, fake)
    status, out = post(app, "/api/exchange/verify", dict(answer(asked), item_id="item_new"))
    assert status == 200, out
    assert item_row(conn, "item_new")["status"] == "active"


# --- the answer is bound to the logins it was asked about ---------------------------------------------------------

@pytest.mark.parametrize("replaced", [False, True], ids=["added", "in-place-of-the-first"])
def test_a_login_added_after_the_question_makes_the_old_answer_invalid(conn, client, fake, replaced):
    seed_login(conn)
    app = make_app(client)
    plaid_reports(fake, BALANCE)
    status, asked = post(app, "/api/exchange", payload(accounts=(BALANCE,)))
    assert status == 409 and asked["code"] == "possible_same_login", asked
    add_item(conn, "item_b", "ins_1", name="Nova", token="access-production-second")
    if replaced:                                             # the bank reads "Nova" again, but it is another login
        with conn:
            conn.execute("UPDATE items SET removed_at=? WHERE item_id='item_a'", (db.now(),))
    status, out = post(app, "/api/exchange", dict(payload(accounts=(BALANCE,)), **answer(asked)))
    assert status == 409 and out["code"] == "overlap_confirmation_invalid", out
    assert out["error"].endswith("Connect the bank again."), out         # nothing is stored: Link is the way back
    assert fake.calls == [] and item_row(conn, "item_new") is None


def test_a_login_added_after_check_again_asked_makes_the_old_answer_invalid(conn, client, fake):
    seed_login(conn)
    stuck(conn)
    app = make_app(client)
    plaid_reports(fake, BALANCE)
    status, asked = post(app, "/api/exchange/verify", {"item_id": "item_new"})
    assert status == 409 and asked["code"] == "possible_same_login", asked
    add_item(conn, "item_b", "ins_1", name="Nova", token="access-production-second")
    status, out = post(app, "/api/exchange/verify", dict(answer(asked), item_id="item_new"))
    assert status == 409 and out["code"] == "overlap_confirmation_invalid", out
    assert out["error"].endswith("Use Check again on Accounts."), out    # it is stored: Link would add a second Item
    assert_not_counted(conn, fake)
    status, asked = post(app, "/api/exchange/verify", {"item_id": "item_new"})
    assert status == 409 and asked["code"] == "possible_same_login", asked          # and Check again does ask again
    status, out = post(app, "/api/exchange/verify", dict(answer(asked), item_id="item_new"))
    assert status == 200 and item_row(conn, "item_new")["status"] == "active", out


# --- no evidence is still no evidence -----------------------------------------------------------------------------

@pytest.mark.parametrize("path, reply", [
    ("/accounts/get", {"accounts": []}),
    ("/accounts/get", err("INTERNAL_SERVER_ERROR", "API_ERROR", 500)),
    ("/item/get", err("INTERNAL_SERVER_ERROR", "API_ERROR", 500)),
], ids=["no-accounts", "accounts-failed", "bank-failed"])
def test_empty_or_failed_plaid_evidence_stays_pending(conn, client, fake, path, reply):
    app = make_app(client)
    plaid_reports(fake, BALANCE)
    fake.on(path, reply)
    status, out = post(app, "/api/exchange", payload(accounts=(BALANCE,)))     # the only login, no digits anywhere
    assert status == 202 and out["pending"] is True, out
    assert_not_counted(conn, fake)
    status, out = post(app, "/api/exchange/verify", {"item_id": "item_new"})
    assert status == 409 and out["code"] == "verification_pending", out
    assert_not_counted(conn, fake)
