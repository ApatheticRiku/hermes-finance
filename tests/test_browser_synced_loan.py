"""Issue #67 in headless Chrome: the loan picker (synced loans beside manual ones) and the loan & equity card of a car or
home linked to a synced loan. A throwaway loopback server on synthetic DBs (tests/gate_dbs.py), nothing real."""

from __future__ import annotations

import json
import sys
import time
from datetime import date
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import audit_numbers  # noqa: E402
import gate_dbs
from cdp import Chrome, Server, find_chrome
from hermes_finance import db, manual, visibility

pytestmark = pytest.mark.skipif(find_chrome() is None, reason="Chrome is not installed")

CARD = """(() => { const c = [...document.querySelectorAll('#page .card')].find((x) => /& equity/.test(x.querySelector('h3')?.textContent || ''));
  const t = (s) => c.querySelector(s)?.textContent ?? null;
  return {title: [...c.querySelectorAll('h3 > .ttl, h3 > .tag')].map((x) => x.textContent), sub: t('.sub'), big: t('.big'),
    why: t('.vd-why'), carried: t('.vd-carried'), unsaid: t('.vd-unsaid'), legend: [...c.querySelectorAll('.vd-legend b')].map((x) => x.textContent),
    rows: [...c.querySelectorAll('.vd-kv > div')].map((x) => [x.querySelector('dt').textContent, x.querySelector('dd').textContent]),
    foot: t('.vd-foot'), bar: Boolean(c.querySelector('.vd-bar')),
    wide: document.documentElement.scrollWidth > document.documentElement.clientWidth + 1}; })()"""
PICKER = """(() => { const s = document.getElementById('f-linked_loan_id');
  return {top: [...s.children].filter((x) => x.tagName === 'OPTION').map((x) => x.textContent),
    groups: [...s.querySelectorAll('optgroup')].map((g) => [g.label, [...g.children].map((o) => o.textContent)]),
    picked: s.selectedOptions[0].textContent, hint: document.getElementById('h-linked_loan_id').textContent}; })()"""


@pytest.fixture
def site(tmp_path):
    path = tmp_path / "finance.db"
    gate_dbs.build("features", path)
    srv = Server(path)
    srv.db_path = path
    yield srv
    srv.close()


@pytest.fixture(scope="module")
def browser():
    with Chrome() as b:
        yield b


def sql(site, *statements):
    conn = db.connect(site.db_path)
    with conn:
        for s in statements:
            conn.execute(*s) if isinstance(s, tuple) else conn.execute(s)
    conn.close()


def asset(site, name):
    conn = db.connect(site.db_path)
    row = dict(conn.execute("SELECT * FROM manual_accounts WHERE name = ?", (name,)).fetchone())
    conn.close()
    return row


def open_asset(browser, site, name, width=1440):
    browser.size(width, 900)
    browser.goto(f"{site.url}/?t={time.time():.3f}#/asset/{asset(site, name)['id']}")
    browser.until("Boolean(document.querySelector('#page .vd-hero'))")
    browser.settled()


def click(browser, sel, text=None):
    browser.js(f"(() => {{ const el = [...document.querySelectorAll({json.dumps(sel)})].find((e) => e.getClientRects().length && "
               f"({json.dumps(text)} === null || e.textContent.trim() === {json.dumps(text)})); el.click(); return 1; }})()")


def open_picker(browser, site, name, width=1440):
    open_asset(browser, site, name, width)
    click(browser, "#page .vd-actions .btn", "Edit")
    browser.until("Boolean(document.getElementById('f-linked_loan_id'))")
    browser.settled()   # the closed field is fitted on the next frame
    return browser.js(PICKER)


def pick(browser, text):
    browser.js(f"(() => {{ const s = document.getElementById('f-linked_loan_id'); s.value = [...s.options].find((o) => "
               f"o.textContent.startsWith({json.dumps(text)})).value; s.dispatchEvent(new Event('change', {{bubbles: true}})); return 1; }})()")
    return browser.js(PICKER)["hint"]


def save(browser):
    browser.js("(document.querySelector('#sheet form').requestSubmit(), 1)")
    browser.until("!document.getElementById('modal').classList.contains('on')")
    browser.settled()


# --- the card -----------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("width", [1440, 1024, 390])
def test_the_card_of_a_synced_mortgage(site, browser, width):
    open_asset(browser, site, "Condo", width)
    c = browser.js(CARD)
    assert c["title"] == ["Mortgage & equity", "Synced"]            # the tag is in the title row, right after the title
    assert c["sub"] == "Nova Home Mortgage · Nova" and c["big"] == "$163,589.45"
    assert c["legend"] == ["$268,410.55", "$163,589.45"] and c["bar"]
    assert [r[0] for r in c["rows"]] == ["Payment", "Interest rate", "Paid off"]
    assert [r[1] for r in c["rows"][:2]] == ["$1,742.18/mo", "4.125%"]      # the rate the bank reports, never called APR
    assert c["rows"][2][1].endswith("Estimate from the full payment")
    assert browser.js("""(() => { const s = document.querySelector('.vd-eq .vd-kv dd small'), r = document.createRange(); r.selectNodeContents(s); return r.getClientRects().length; })()""") == 1
    assert c["carried"] is None and "APR" not in json.dumps(c)
    assert (c["why"], c["unsaid"], c["foot"], c["wide"]) == (None, None, "See it on Accounts", False)
    assert browser.problems() == []


@pytest.mark.parametrize("payment, rate, rows, says", [
    (None, None, [], "Nova doesn't share the payment or payoff date for this loan."),
    (1500.0, None, ["Payment"], "Nova doesn't share the payoff date for this loan."),
    (None, 5.0, ["Interest rate"], "Nova doesn't share the payment or payoff date for this loan."),
])
def test_a_row_the_bank_does_not_report_is_left_out_and_one_line_says_so(site, browser, payment, rate, rows, says):
    sql(site, ("UPDATE liabilities SET minimum_payment_amount = ?, interest_rate = ? WHERE account_id = 'acc_nova_mtg'", (payment, rate)))
    open_asset(browser, site, "Condo")
    c = browser.js(CARD)
    assert ([r[0] for r in c["rows"]], c["unsaid"], c["big"]) == (rows, says, "$163,589.45")


def test_a_loan_without_a_balance_shows_no_equity_and_says_why(site, browser):
    sql(site, "UPDATE accounts SET current_balance = NULL WHERE account_id = 'acc_nova_mtg'")
    open_asset(browser, site, "Condo")
    c = browser.js(CARD)
    assert (c["big"], c["bar"], c["legend"], c["why"]) == (None, False, [], "Equity shows once the balance syncs.")
    assert ([r[0] for r in c["rows"]], c["unsaid"]) == (["Payment", "Interest rate"], None)   # the payoff comes back with the balance
    assert browser.problems() == []


def ais(site, uid, as_of="2026-08-05T10:00:00Z"):
    """The Condo's loan is at an Enable Banking bank, its balance carried forward. uid None: not shared any more."""
    sql(site, "UPDATE items SET provider = 'enablebanking' WHERE item_id = 'demo_nova'",
        ("INSERT INTO ais_accounts (account_id, uid, valid_until) VALUES ('acc_nova_mtg', ?, '2099-01-01T00:00:00Z')", (uid,)),
        "INSERT OR IGNORE INTO ais_balance_state (account_id) VALUES ('acc_nova_mtg')",
        ("UPDATE ais_balance_state SET booked_observed = 0, booked_as_of = ? WHERE account_id = 'acc_nova_mtg'", (as_of,)))


@pytest.mark.parametrize("width", [1440, 390])
@pytest.mark.parametrize("as_of, says", [("2026-08-05T10:00:00Z", "Carried forward · observed Aug 5, 2026"),
                                         (None, "Carried forward · date unknown")])
def test_a_carried_forward_balance_shows_no_equity_and_its_date(site, browser, width, as_of, says):
    ais(site, "shared-again", as_of)
    open_asset(browser, site, "Condo", width)
    c = browser.js(CARD)
    assert (c["big"], c["bar"], c["legend"], c["carried"]) == (None, False, ["$268,410.55"], says)
    assert browser.js(audit_numbers.DOM_COMMON + "\n" + audit_numbers.ASSET_DOM)["carried"] == says      # what the numbers audit reads off the page
    assert (c["why"], c["unsaid"], c["wide"]) == ("Equity shows once the balance syncs.", None, False)
    assert [r[0] for r in c["rows"]] == ["Payment", "Interest rate"]
    p, day = open_picker(browser, site, "Condo", width), c["carried"].partition("observed ")[2]
    assert p["picked"].endswith(" ••2093 · $268,410.55")               # still linked and offered, and it promises no equity
    assert p["hint"] == f"Its balance is carried forward{day and ' from ' + day}. Equity shows once the balance syncs."
    browser.goto(f"{site.url}/?t={time.time():.3f}#/accounts")
    browser.until("Boolean(document.querySelector('[data-account=\"acc_nova_mtg\"]'))")
    assert says in browser.js("document.querySelector('[data-account=\"acc_nova_mtg\"]').textContent")   # the same words
    assert browser.problems() == []


@pytest.mark.parametrize("width", [1440, 390])
def test_an_expired_consent_shows_the_balance_and_its_date_and_no_equity(site, browser, width):
    ais(site, "shared")
    sql(site, "UPDATE ais_balance_state SET booked_observed = 1 WHERE account_id = 'acc_nova_mtg'")
    open_asset(browser, site, "Condo", width)
    assert browser.js(CARD)["big"] == "$163,589.45"                 # the consent is valid and the balance is synced
    sql(site, "UPDATE ais_accounts SET valid_until = '2026-01-01T00:00:00Z'")
    open_asset(browser, site, "Condo", width)
    c = browser.js(CARD)
    assert (c["sub"], c["big"], c["bar"], c["legend"], c["carried"]) == \
        ("Nova Home Mortgage · Nova", None, False, ["$268,410.55"], "Carried forward · observed Aug 5, 2026")
    assert (c["why"], c["unsaid"], c["wide"]) == ("Equity shows once the balance syncs.", None, False)
    assert [r[0] for r in c["rows"]] == ["Payment", "Interest rate"]                                  # no payoff date
    p, day = open_picker(browser, site, "Condo", width), c["carried"].partition("observed ")[2]
    assert p["picked"].endswith(" ••2093 · $268,410.55")               # still linked and offered, and it promises no equity
    assert p["hint"] == f"Its balance is carried forward{day and ' from ' + day}. Equity shows once the balance syncs."
    assert browser.problems() == []


def test_a_loan_its_bank_stopped_sharing_keeps_its_link_and_gives_no_equity(site, browser):
    ais(site, None)
    p = open_picker(browser, site, "Condo")
    assert p["picked"] == "A synced loan that isn't available now"      # the bank itself is connected
    assert p["hint"].startswith("The app can't get this loan from its bank now") and "isn't connected" not in p["hint"]
    assert not any("••2093" in o for g in p["groups"] for o in g[1])
    save(browser)
    assert asset(site, "Condo")["linked_account_id"] == "acc_nova_mtg"
    c = browser.js(CARD)
    assert (c["big"], c["bar"], c["legend"]) == (None, False, [])
    assert browser.problems() == []


def test_no_jump_to_accounts_for_a_loan_left_out_as_a_duplicate(site, browser):
    conn = db.connect(site.db_path)
    visibility.save_duplicates(conn, ["acc_nova_mtg"], [{"simplefin": "acc_nova_mtg", "plaid": "acc_nova_mtg2", "picked": "plaid"}])
    conn.close()
    open_asset(browser, site, "Condo")
    c = browser.js(CARD)
    assert (c["foot"], c["sub"], c["big"]) == (None, "Nova Home Mortgage · Nova", "$163,589.45")   # the link and equity stay
    browser.goto(f"{site.url}/?t={time.time():.3f}#/accounts")
    browser.until("Boolean(document.querySelector('[data-account=\"acc_nova_mtg2\"]'))")
    assert browser.js("document.querySelector('[data-account=\"acc_nova_mtg\"]') === null")        # why: there is no row
    open_asset(browser, site, "Cabin")
    assert browser.js(CARD)["foot"] == "See it on Accounts"
    assert browser.problems() == []


def test_a_paid_off_synced_loan_is_all_equity(site, browser):
    sql(site, "UPDATE accounts SET current_balance = 0 WHERE account_id = 'acc_nova_mtg'")
    open_asset(browser, site, "Condo")
    c = browser.js(CARD)
    assert (c["big"], c["legend"], c["unsaid"]) == ("$432,000", ["$0", "$432,000"], None)
    assert c["title"] == ["Mortgage & equity", "Synced"]


def test_a_loan_in_another_currency_shows_no_equity_and_says_why(site, browser):
    sql(site, "UPDATE accounts SET iso_currency = 'EUR' WHERE account_id = 'acc_nova_mtg'",
        "UPDATE manual_accounts SET currency = 'EUR' WHERE kind = 'loan' AND name = 'Car Loan'")
    open_asset(browser, site, "Condo")
    c = browser.js(CARD)
    assert (c["big"], c["bar"], c["legend"]) == (None, False, ["€268,410.55"])
    assert c["why"] == "The loan is in EUR and the home is in USD, so equity can't be worked out."
    assert c["rows"][0][1] == "€1,742.18/mo"
    open_asset(browser, site, "2019 Zenith Mesa")                               # a manual loan: the same rule
    c = browser.js(CARD)
    assert (c["title"], c["big"], c["legend"], c["foot"]) == (["Loan & equity"], None, ["€5,907.88"], "Loan details")
    assert c["why"] == "The loan is in EUR and the car is in USD, so equity can't be worked out."


@pytest.mark.parametrize("currency", ["USD", "EUR"])     # EUR: its row is in the "Other currencies" card
def test_see_it_on_accounts_brings_the_loans_row_into_view(site, browser, currency):
    sql(site, ("UPDATE accounts SET iso_currency = ? WHERE account_id = 'acc_nova_mtg'", (currency,)))
    open_asset(browser, site, "Condo", 390)
    browser.js("(localStorage.setItem('hf.accounts.shut', JSON.stringify(['loans'])), 1)")
    open_asset(browser, site, "Condo", 390)
    click(browser, "#page .vd-foot .lnk")
    try:
        browser.until("location.hash === '#/accounts' && Boolean(document.activeElement.dataset.account)")
        browser.settled()
        got = browser.js("(() => { const e = document.activeElement, r = e.getBoundingClientRect(); "
                         "return [e.dataset.account, r.height > 0 && r.top >= 0 && r.bottom <= innerHeight]; })()")
        assert got == ["acc_nova_mtg", True]
    finally:
        browser.js("(localStorage.removeItem('hf.accounts.shut'), 1)")
    assert browser.problems() == []


# --- the picker ---------------------------------------------------------------------------------------------------------

def test_the_picker_lists_synced_loans_then_manual_ones(site, browser):
    p = open_picker(browser, site, "Condo")
    assert p["top"] == ["None"] and [g[0] for g in p["groups"]] == ["Synced from your banks", "Added by you"]
    synced, mine = (g[1] for g in p["groups"])
    assert sorted(synced) == ["Nova Home Mortgage · Nova ••2093 · $268,410.55",
                              "Nova Second Home Loan · Nova ••4417 · $402,115.20 · linked to Cabin"]
    assert "Car Loan · Zenith Financial Services · $5,907.88 · linked to 2019 Zenith Mesa" in mine
    assert p["picked"] == "Nova Home Mortgage · Nova ••2093 · $268,410.55"
    assert p["hint"] == ("Its balance comes off the value as your equity. It updates each time Nova syncs, so there is "
                         "nothing to edit here.")
    assert pick(browser, "Other loan") == "Its balance comes off the value as your equity."
    assert pick(browser, "None") == "Its balance comes off the value as your equity."


def test_two_loans_with_the_same_name_are_told_apart_by_their_bank(site, browser):
    sql(site, "UPDATE accounts SET name = 'Home Mortgage', mask = NULL, current_balance = 250000 WHERE account_id LIKE 'acc_nova_mtg%'",
        "INSERT INTO items (item_id, institution_name, access_token, status, products, created_at) "
        "VALUES ('demo_orbit', 'Orbit', 'fake-orbit-token', 'active', '[]', '2026-01-01T00:00:00Z')",
        "UPDATE accounts SET item_id = 'demo_orbit' WHERE account_id = 'acc_nova_mtg2'")
    p = open_picker(browser, site, "Condo")
    assert sorted(p["groups"][0][1]) == ["Home Mortgage · Nova · $250,000", "Home Mortgage · Orbit · $250,000 · linked to Cabin"]


@pytest.mark.parametrize("bank", ["Nova", "Nova Federal Savings and Loan Association of the West"])
@pytest.mark.parametrize("width", [1440, 390, 360])
def test_the_closed_picker_shortens_a_long_name_never_the_balance(site, browser, width, bank):
    sql(site, "UPDATE accounts SET name = 'Nova Thirty Year Fixed Rate Home Mortgage' WHERE account_id = 'acc_nova_mtg'",
        ("UPDATE items SET institution_name = ? WHERE item_id = 'demo_nova'", (bank,)))
    p = open_picker(browser, site, "Condo", width)
    if width == 1440 and bank == "Nova":
        assert p["picked"].startswith("Nova Thirty Year Fixed Rate")
    else:
        assert p["picked"].startswith("Nova") and "…" in p["picked"]
    assert " · Nova" in p["picked"]                                 # the bank is still named
    assert p["picked"].endswith(" ••2093 · $268,410.55")
    room, text = browser.js("""(() => { const s = document.getElementById('f-linked_loan_id'), c = getComputedStyle(s), e = document.createElement('span');
      e.style.cssText = 'position:absolute;white-space:pre'; e.style.font = c.font; e.style.letterSpacing = c.letterSpacing;
      e.textContent = s.selectedOptions[0].textContent; document.body.append(e); const w = e.getBoundingClientRect().width; e.remove();
      return [s.clientWidth - parseFloat(c.paddingLeft) - parseFloat(c.paddingRight), w]; })()""")
    assert text <= room, (text, room)
    browser.size(1440 if width < 1440 else 360, 900)                # the window changes: fitted again
    browser.until("document.getElementById('f-linked_loan_id').selectedOptions[0].textContent !== %s" % json.dumps(p["picked"]))
    refit = browser.js(PICKER)["picked"]
    assert (len(refit) > len(p["picked"])) == (width < 1440) and refit.endswith(" ••2093 · $268,410.55")
    pick(browser, "Nova Second")                                    # not picked any more: both whole names are back in the list
    assert any(o.startswith(f"Nova Thirty Year Fixed Rate Home Mortgage · {bank} ••2093")
               for g in browser.js(PICKER)["groups"] for o in g[1])


def test_the_picker_swaps_moves_and_clears_the_loan(site, browser):
    open_picker(browser, site, "Condo")
    assert pick(browser, "Nova Second").endswith("Saving moves it here from Cabin.")
    save(browser)
    assert asset(site, "Condo")["linked_account_id"] == "acc_nova_mtg2" and asset(site, "Cabin")["linked_account_id"] is None
    assert browser.js(CARD)["sub"] == "Nova Second Home Loan · Nova"
    loan = asset(site, "Car Loan")["id"]
    open_picker(browser, site, "Condo")
    pick(browser, "Car Loan")
    save(browser)
    row = asset(site, "Condo")
    assert (row["linked_loan_id"], row["linked_account_id"]) == (loan, None)
    assert asset(site, "2019 Zenith Mesa")["linked_loan_id"] is None
    open_picker(browser, site, "Condo")
    pick(browser, "None")
    save(browser)
    row = asset(site, "Condo")
    assert (row["linked_loan_id"], row["linked_account_id"]) == (None, None)
    assert browser.problems() == []


def test_saving_the_form_keeps_a_link_whose_bank_is_disconnected(site, browser):
    sql(site, "UPDATE items SET removed_at = '2026-01-01T00:00:00Z' WHERE item_id = 'demo_nova'")
    p = open_picker(browser, site, "Condo")
    assert p["picked"] == "A synced loan that isn't available now"
    assert p["hint"].startswith("The app can't get this loan from its bank now")
    browser.js("(() => { const i = document.getElementById('f-name'); i.value = 'Condo two'; "
               "i.dispatchEvent(new Event('input', {bubbles: true})); return 1; })()")
    save(browser)
    assert asset(site, "Condo two")["linked_account_id"] == "acc_nova_mtg"


# --- a hidden loan (#47): a synced one and one added by hand ------------------------------------------------------------

@pytest.mark.parametrize("width", [1440, 390])
@pytest.mark.parametrize("name, title, field, edited, secrets", [
    ("Condo", "Mortgage & equity", "linked_account_id", "f-name", ["Nova Home Mortgage", "268,410", "163,589", "1,742"]),
    ("2019 Zenith Mesa", "Loan & equity", "linked_loan_id", "f-vehicle_model", ["Car Loan", "5,907", "465.10"])])
def test_a_hidden_loan_keeps_its_link_and_shows_nothing_else(site, browser, width, name, title, field, edited, secrets):
    open_asset(browser, site, name, width)
    before, link = browser.js(CARD), asset(site, name)[field]
    page = "document.getElementById('page').textContent"
    assert before["big"] and all(x in browser.js(page) for x in secrets)          # what must go
    key = link if field == "linked_account_id" else f"manual:{link}"

    def change(**kw):
        conn = db.connect(site.db_path)
        visibility.change(conn, **kw)
        conn.close()
    change(hide=[key])
    open_asset(browser, site, name, width)
    c = browser.js(CARD)
    assert (c["title"], c["why"], c["foot"]) == ([title], "Its loan is hidden from totals, so there is no equity to show.", "Accounts in totals")
    assert (c["sub"], c["big"], c["bar"], c["legend"], c["rows"], c["wide"]) == (None, None, False, [], [], False)
    assert [x for x in secrets if x in browser.js(page)] == [] and "No loan linked" not in browser.js(page)
    p = open_picker(browser, site, name, width)
    assert p["picked"] == "A hidden account" and p["top"] == ["None", "A hidden account"]
    assert p["hint"].startswith("It is hidden from totals, so there is no equity to show. The link stays")
    assert not any(x in browser.js("document.getElementById('sheet').textContent") for x in (*secrets, "2093" if field == "linked_account_id" else secrets[0]))
    # another field is changed and the form saved: the link is still there
    browser.js(f"(() => {{ const i = document.getElementById('{edited}'); i.value = i.value + ' 2'; "
               "i.dispatchEvent(new Event('input', {bubbles: true})); return 1; })()")
    save(browser)
    name += " 2"                                                                  # the car's name follows its model
    assert asset(site, name)[field] == link
    click(browser, "#page .vd-foot .lnk", "Accounts in totals")
    browser.until("location.hash === '#/settings' && Boolean(document.querySelector('.actgroup[data-state=hidden]'))")
    browser.settled()
    change(unhide=[key])
    open_asset(browser, site, name, width)
    assert browser.js(CARD) == before                                             # the same equity, to the cent
    assert browser.problems() == []


def test_with_no_loans_the_hint_leads_to_the_loan_form_and_asks_before_losing_edits(tmp_path, browser):
    path = tmp_path / "finance.db"
    gate_dbs.build("empty", path)
    conn = db.connect(path)
    manual.create(conn, {"kind": "property", "name": "Maple Street house", "balance": 412000}, date.today())
    conn.close()
    srv = Server(path)
    srv.db_path = path
    link = "#h-linked_loan_id .lnk"
    title = "document.getElementById('sheet-title').textContent"
    try:
        p = open_picker(browser, srv, "Maple Street house", 390)
        assert p["hint"] == "No loans yet. Link the bank that holds it, or add the loan by hand." and p["groups"] == []
        browser.js("(() => { const i = document.getElementById('f-name'); i.value = 'Maple'; "
                   "i.dispatchEvent(new Event('input', {bubbles: true})); return 1; })()")
        click(browser, link)
        assert browser.js("document.querySelector('#sheet .confirm').textContent").startswith("Leave this form?")
        click(browser, "#sheet .confirm .btn", "Keep editing")
        assert browser.js("document.getElementById('f-name').value") == "Maple"
        click(browser, link)
        click(browser, "#sheet .confirm .btn", "Leave and add the loan")
        assert browser.js(title) == "Add a loan"
        open_picker(browser, srv, "Maple Street house", 390)     # nothing typed: straight there
        click(browser, link)
        assert browser.js(title) == "Add a loan"
        assert browser.problems() == []
    finally:
        srv.close()
