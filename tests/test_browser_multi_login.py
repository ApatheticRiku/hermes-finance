"""Issue #41 in headless Chrome: a second login at an already-connected bank, and two logins read as two connections.

Plaid's script never loads here: the stub stands in for it and drives events the way Plaid does — the post-OPEN
events (SELECT_INSTITUTION and the rest) arrive together with onSuccess, in no guaranteed order — so a page that acts
on an event to protect a connection is caught. The link-token routes are stubbed in the page too (they save a slot in
the real app), and /api/exchange answers a fixed possible_same_login then a success, so no server Plaid client is
needed. Synthetic data only.
"""

from __future__ import annotations

from datetime import date

import pytest

import demo_data
from cdp import Chrome, Server, find_chrome
from hermes_finance import db
from test_budget_editor_sheet import contrast          # the gates' existing WCAG contrast helper (round-9 Major 2)

pytestmark = pytest.mark.skipif(find_chrome() is None, reason="Chrome is not installed")

STUB = r"""
window.__calls = [];
window.__link = {opens: 0, exits: 0, handlers: []};
window.Plaid = {create: (o) => {
  const h = {
    open: () => { window.__link.opens++; window.__calls.push(['open', o.token]); },
    exit: () => { window.__link.exits++; if (o.onExit) o.onExit(null, {}); },
    destroy: () => {},
    // Plaid fires every post-OPEN event with onSuccess/onExit, in no guaranteed order: 'late' swaps them.
    finish: (publicToken, meta, late) => {
      if (late) o.onSuccess && o.onSuccess(publicToken, meta);
      if (o.onEvent) o.onEvent('SELECT_INSTITUTION', {institution_id: meta.institution.institution_id,
                                                      institution_name: meta.institution.name});
      if (!late) o.onSuccess && o.onSuccess(publicToken, meta);
    },
  };
  window.__link.handlers.push(h);
  return h;
}};
window.__finish = (publicToken, meta, late) => window.__link.handlers[window.__link.handlers.length - 1]
  .finish(publicToken, meta, late);
const _fetch = window.fetch;
// The page reloads itself 1.5 s after a successful connect (so the new bank shows). In a test that would navigate
// away mid-assertion, so a long timer is counted and dropped instead.
const _setTimeout = window.setTimeout;
window.__reloads = 0;
window.setTimeout = (fn, ms, ...rest) => {
  if (ms >= 1500) { if (/reload/.test(String(fn))) window.__reloads++; return 0; }
  return _setTimeout(fn, ms, ...rest);
};
window.fetch = (url, opts) => {
  const u = String(url);
  const json = (status, body) => Promise.resolve(new Response(JSON.stringify(body), {status,
    headers: {'Content-Type': 'application/json'}}));
  if (u.startsWith('/api/link_token/update')) {
    window.__calls.push([u, opts && opts.body ? JSON.parse(opts.body) : null]);
    return json(200, {link_token: 'link-update'});
  }
  if (u.startsWith('/api/accounts')) {
    window.__calls.push(['/api/accounts', null]);   // recorded, then the real server answers
    return _fetch(url, opts);
  }
  if (u.startsWith('/api/link_token')) {
    window.__calls.push([u, opts && opts.body ? JSON.parse(opts.body) : null]);
    return json(200, {link_token: 'link-test'});
  }
  if (u.startsWith('/api/exchange/verify') || u.startsWith('/api/exchange/decline')) {
    const body = JSON.parse(opts.body);
    window.__calls.push([u.split('?')[0], body]);
    if (u.startsWith('/api/exchange/verify')) {
      return json(200, {item_id: body.item_id, institution_name: 'Chase', sync: 'Chase: +0 ~0 -0',
                        sync_ok: true, warning: window.__verifyWarning || null});
    }
    if (window.__declineReal) return _fetch(url, opts);   // the real server: a decline never calls Plaid
    if (window.__declineFails) {
      return json(409, {error: 'nope: that question belongs to a different connection.',
                        code: 'decline_target_mismatch'});
    }
    if (window.__declineAlready) {
      return json(409, {error: 'That connection was already checked and is active, so it cannot be cancelled.',
                        code: 'already_connected'});
    }
    return json(200, {ok: true});
  }
  if (u.startsWith('/api/exchange')) {
    const body = JSON.parse(opts.body);
    window.__calls.push(['/api/exchange', body]);
    if (body.confirm_overlap === true) {
      return json(200, {item_id: 'item_stub', institution_name: 'Chase',
                        sync: 'Chase: +0 ~0 -0', sync_ok: true});
    }
    // an Item that Plaid has not confirmed yet is stored first, and its question names that Item
    const pending = !!(body.metadata && body.metadata.institution.institution_id === 'ins_pending');
    return json(409, {
      error: 'These accounts may already be connected through Chase. If this is a different login (e.g. a joint ' +
             'account), connect it anyway; otherwise use Reconnect. Continuing can count shared accounts twice ' +
             'in your totals.',
      code: 'possible_same_login', connection_label: 'Chase',
      overlapping: body.metadata && body.metadata.institution.institution_id === 'ins_nodigits'
        ? [{name: 'Everyday Checking', mask: '1234'}, {name: 'Fictional Balance', mask: ''}]
        : [{name: 'Everyday Checking', mask: '1234'}],
      attempt_id: 7, attempt_token: 'tok-one-use', pending_item_id: pending ? 'item_stub' : null});
  }
  return _fetch(url, opts);
};
"""
SETTLE = "new Promise((r) => setTimeout(r, 400))"


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    path = tmp_path_factory.mktemp("multi") / "finance.db"
    conn = db.connect(path)
    today = date(2026, 9, 26)
    demo_data.build(conn, today=today)
    # A second login at Nova: its own Item and account, as a real second link would store them.
    with conn:
        conn.execute(
            """INSERT INTO items (item_id, institution_id, institution_name, access_token, status, products,
                   created_at, last_sync_at) VALUES ('demo_nova_2', 'ins_demo_nova', 'Nova',
                   'access-production-demo-nova-2', 'active', '["transactions"]', ?, ?)""",
            (db.now(), db.now()))
        conn.execute(
            """INSERT INTO accounts (account_id, item_id, name, mask, type, subtype, current_balance, iso_currency,
                   updated_at) VALUES ('acc_nova_chk2', 'demo_nova_2', 'Second Login Checking', '5150',
                   'depository', 'checking', 750.0, 'USD', ?)""", (db.now(),))
        # A connection whose evidence is not resolved yet (issue #41): stored, out of totals, with Check again.
        conn.execute(
            """INSERT INTO items (item_id, institution_id, institution_name, access_token, status, products,
                   created_at) VALUES ('demo_harbor_pending', 'ins_demo_harbor', 'Harbor',
                   'access-production-demo-harbor', 'pending_verification', '["transactions"]', ?)""", (db.now(),))
        # Round 6: a pending second login at U.S. Bank whose overlap question is still LIVE (the owner dismissed the
        # prompt). The row's Cancel names only the Item, so it has to settle that question by itself.
        conn.execute(
            """INSERT INTO items (item_id, institution_id, institution_name, access_token, status, products,
                   created_at) VALUES ('demo_usb_pending', 'ins_demo_usb', 'U.S. Bank',
                   'access-production-demo-usb-2', 'pending_verification', '["transactions"]', ?)""", (db.now(),))
        conn.execute(
            """INSERT INTO link_attempts (created_at, institution_id, institution_name, outcome, item_id,
                   challenge_hash, challenge_expires_at, public_token_hash, evidence_hash)
               VALUES (?, 'ins_demo_usb', 'U.S. Bank', 'exchanged_pending', 'demo_usb_pending', 'hash',
                       '2999-01-01T00:00:00Z', 'public-hash', 'evidence-hash')""", (db.now(),))
    conn.close()
    srv = Server(path, today=today)
    yield srv
    srv.close()


@pytest.fixture(scope="module")
def browser():
    with Chrome() as b:
        b.call("Page.addScriptToEvaluateOnNewDocument", source=STUB)
        yield b


def accounts(browser, site, width=1440, height=900):
    browser.size(width, height)
    browser.goto(f"{site.url}/#/accounts")
    browser.settle()
    browser.js(f"(async () => {{ await {SETTLE}; }})()")


OPEN_LINK_SHEET = """(async () => {
  document.querySelector('[data-add=home]').click();
  await new Promise((r) => setTimeout(r, 150));
  [...document.querySelectorAll('#sheet button')].find((b) => /Link a bank or card/.test(b.textContent)).click();
  await new Promise((r) => setTimeout(r, 150));
  [...document.querySelectorAll('#sheet button')].find((b) => b.textContent === 'Continue with Plaid').click();
  await new Promise((r) => setTimeout(r, 150));
})()"""


def click(browser, text):
    browser.js(f"[...document.querySelectorAll('#sheet button')].find((b) => b.textContent === {text!r}).click()")


def settle(browser, n=1):
    for _ in range(n):
        browser.js(f"(async () => {{ await {SETTLE}; }})()")


def open_connected_bank(browser, name):
    browser.js(f"""[...document.querySelectorAll('#sheet .duplist .conn')]
      .find((r) => r.querySelector('b').textContent === {name!r}).querySelector('button').click()""")


def test_the_connection_sheet_offers_add_another_account(browser, site):
    accounts(browser, site)
    browser.js(OPEN_LINK_SHEET)
    buttons = browser.js("[...document.querySelectorAll('#sheet button')].map((b) => b.textContent)")
    assert "Add another account" in buttons
    assert "Connect a different bank" not in buttons
    assert browser.js("[...document.querySelectorAll('#sheet .duplist button')].every((b) => b.textContent === 'Update')")
    assert browser.problems() == []


def test_a_connected_bank_asks_before_link_opens(browser, site):
    accounts(browser, site)
    browser.js(OPEN_LINK_SHEET)
    browser.js("window.__calls = []; window.__link.opens = 0; window.__link.exits = 0")

    open_connected_bank(browser, "Chase")
    settle(browser)

    text = browser.js("document.querySelector('#sheet').innerText")
    assert "Chase is already connected" in text, text
    assert "Reconnect Chase" in text and "Add a different login" in text and "Cancel" in text, text
    assert "an estimate" in text, text
    # the question comes first: Link was never opened, and no link token was requested
    assert browser.js("window.__link.opens") == 0
    assert [c for c in browser.js("window.__calls") if c[0] == "/api/link_token"] == []

    click(browser, "Cancel")
    settle(browser)
    assert browser.js("document.querySelector('#modal').classList.contains('on')") is False
    assert browser.js("window.__link.opens") == 0
    assert browser.problems() == []


def test_add_a_different_login_opens_link_from_the_question(browser, site):
    accounts(browser, site)
    browser.js(OPEN_LINK_SHEET)
    browser.js("window.__calls = []; window.__link.opens = 0; window.__link.exits = 0")

    open_connected_bank(browser, "Chase")
    settle(browser)
    click(browser, "Add a different login")
    settle(browser, 2)

    assert browser.js("window.__link.opens") == 1
    assert browser.js("document.querySelector('#modal').classList.contains('on')") is False
    assert len([c for c in browser.js("window.__calls") if c[0] == "/api/link_token"]) == 1
    assert browser.problems() == []


def test_reconnect_still_uses_update_mode_from_the_question(browser, site):
    accounts(browser, site)
    browser.js(OPEN_LINK_SHEET)
    browser.js("window.__calls = []; window.__link.opens = 0; window.__link.exits = 0")

    open_connected_bank(browser, "Chase")
    settle(browser)
    click(browser, "Reconnect Chase")
    settle(browser, 2)

    updates = [c for c in browser.js("window.__calls") if c[0] == "/api/link_token/update"]
    assert len(updates) == 1 and updates[0][1].get("item_id")
    assert [c for c in browser.js("window.__calls") if c[0] == "/api/link_token"] == []
    assert browser.js("window.__link.opens") == 1
    assert browser.problems() == []


OVERLAP_META = """({institution: {institution_id: 'ins_demo_chase', name: 'Chase'},
  accounts: [{id: 'link_acc', mask: '1234', name: 'Everyday Checking', subtype: 'checking'}]})"""


def test_an_overlap_asks_connect_anyway_and_reposts_the_same_token(browser, site):
    accounts(browser, site)
    browser.js(OPEN_LINK_SHEET)
    browser.js("window.__calls = []; window.__link.opens = 0; window.__link.exits = 0")
    click(browser, "Add another account")
    settle(browser)
    assert browser.js("window.__link.opens") == 1

    # Plaid's real order: the events fire together with onSuccess (the stub's late=False)
    browser.js(f"window.__finish('public-test', {OVERLAP_META}, false)")
    settle(browser, 2)

    text = browser.js("document.querySelector('#sheet').innerText")
    assert "These accounts may already be connected" in text, text
    assert "through Chase" in text and "Connect anyway" in text and "Cancel" in text, text
    assert "Everyday Checking" in text and "1234" in text, text
    assert "twice" in text, text                 # says plainly that continuing can double-count shared accounts
    exchanges = [c for c in browser.js("window.__calls") if c[0] == "/api/exchange"]
    assert len(exchanges) == 1 and exchanges[0][1]["confirm_overlap"] is False
    assert exchanges[0][1]["public_token"] == "public-test"

    click(browser, "Connect anyway")
    settle(browser, 2)

    exchanges = [c for c in browser.js("window.__calls") if c[0] == "/api/exchange"]
    assert len(exchanges) == 2, exchanges
    assert exchanges[1][1]["confirm_overlap"] is True and exchanges[1][1]["public_token"] == "public-test"
    # the answer presents that exact question: its id and its one-use token (the server refuses anything else)
    assert exchanges[1][1]["attempt_id"] == 7 and exchanges[1][1]["attempt_token"] == "tok-one-use"
    assert browser.js("window.__reloads") == 1        # the page would refresh to show the new connection
    assert browser.problems() == []


def test_an_account_without_digits_is_listed_by_its_name_alone(browser, site):
    """Issue #66: no last-4 digits means just the name, never an empty "••" after it."""
    accounts(browser, site)
    browser.js(OPEN_LINK_SHEET)
    click(browser, "Add another account")
    settle(browser)
    browser.js("window.__finish('public-test', {institution: {institution_id: 'ins_nodigits', name: 'Chase'}, "
               "accounts: [{id: 'link_acc', mask: null, name: 'Fictional Balance', subtype: 'paypal'}]}, false)")
    settle(browser, 2)
    listed = browser.js("[...document.querySelectorAll('#sheet ul.mut li')].map((li) => li.textContent)")
    assert listed == ["Everyday Checking ••1234", "Fictional Balance"], listed
    click(browser, "Cancel")
    settle(browser)
    assert browser.problems() == []


def test_cancel_answers_the_question_with_a_decline(browser, site):
    accounts(browser, site)
    browser.js(OPEN_LINK_SHEET)
    browser.js("window.__calls = []; window.__link.opens = 0; window.__link.exits = 0")
    click(browser, "Add another account")
    settle(browser)
    browser.js(f"window.__finish('public-test', {OVERLAP_META}, false)")
    settle(browser, 2)

    click(browser, "Cancel")
    settle(browser, 2)

    declines = [c for c in browser.js("window.__calls") if c[0] == "/api/exchange/decline"]
    assert len(declines) == 1, declines
    assert declines[0][1]["attempt_id"] == 7 and declines[0][1]["attempt_token"] == "tok-one-use"
    assert declines[0][1]["item_id"] is None          # no Item was stored: the question came before the exchange
    assert browser.problems() == []


PENDING_META = """({institution: {institution_id: 'ins_pending', name: 'Harbor'},
  accounts: [{id: 'link_acc', mask: '2222', name: 'Harbor Checking', subtype: 'checking'}]})"""


def test_a_stored_pending_item_is_confirmed_through_verify(browser, site):
    """The 409 can name an Item the server already stored but did not activate; Connect anyway must then answer that
    Item through verify, never re-post the public token it already used."""
    accounts(browser, site)
    browser.js(OPEN_LINK_SHEET)
    browser.js("window.__calls = []; window.__link.opens = 0; window.__link.exits = 0; window.__reloads = 0")
    click(browser, "Add another account")
    settle(browser)
    browser.js(f"window.__finish('public-test', {PENDING_META}, false)")
    settle(browser, 2)

    assert "These accounts may already be connected" in browser.js("document.querySelector('#sheet').innerText")
    click(browser, "Connect anyway")
    settle(browser, 2)

    verifies = [c for c in browser.js("window.__calls") if c[0] == "/api/exchange/verify"]
    assert len(verifies) == 1, verifies
    assert verifies[0][1] == {"item_id": "item_stub", "confirm_overlap": True,
                              "attempt_id": 7, "attempt_token": "tok-one-use"}
    assert len([c for c in browser.js("window.__calls") if c[0] == "/api/exchange"]) == 1   # token not re-posted
    calls = browser.js("window.__calls")
    at = next(i for i, c in enumerate(calls) if c[0] == "/api/exchange/verify")
    assert any(c[0] == "/api/accounts" for c in calls[at + 1:]), calls   # re-rendered in place
    assert browser.js("window.__reloads") == 0                    # …not with a page reload
    assert browser.problems() == []


def test_a_pending_connection_says_so_and_offers_check_again(browser, site):
    accounts(browser, site)
    browser.js("window.__calls = []")
    row = browser.js("[...document.querySelectorAll('#page .conn')].find((r) => r.querySelector('b')"
                     ".textContent === 'Harbor').innerText")
    assert "Waiting for verification" in row and "not in totals" in row, row
    browser.js("document.querySelector('#page .conn button[data-verifyitem]').click()")
    settle(browser, 2)
    verifies = [c for c in browser.js("window.__calls") if c[0] == "/api/exchange/verify"]
    assert len(verifies) == 1 and verifies[0][1]["item_id"] == "demo_harbor_pending"
    assert browser.problems() == []


def test_a_pending_connection_is_not_offered_as_a_reconnect_target(browser, site):
    """A pending Item has no update path (Reconnect would activate it without the check): the sheet leaves it out."""
    accounts(browser, site)
    browser.js(OPEN_LINK_SHEET)
    names = browser.js("[...document.querySelectorAll('#sheet .duplist .conn .grow b')].map((b) => b.textContent)")
    assert "Harbor" not in names, names                # the pending Harbor connection
    assert "Nova · login 2" in names and "Chase" in names
    assert browser.problems() == []


def test_the_sidebar_shows_check_again_and_cancel_for_a_pending_connection(browser, site):
    accounts(browser, site)
    text = browser.js("[...document.querySelectorAll('#banks .bank')].find((r) => /Harbor/.test(r.innerText))"
                      ".querySelector('.relogin').innerText")
    assert "Waiting for verification" in text, text
    labels = browser.js("[...[...document.querySelectorAll('#banks .bank')].find((r) => /Harbor/.test(r.innerText))"
                        ".querySelectorAll('.relogin button')].map((b) => b.textContent)")
    assert labels == ["Check again", "Cancel"], labels
    assert browser.problems() == []


def test_cancel_that_fails_says_so(browser, site):
    """L1: a failed decline is shown, not swallowed (it used to be a bare .catch(() => {}))."""
    accounts(browser, site)
    browser.js(OPEN_LINK_SHEET)
    browser.js("window.__calls = []; window.__link.opens = 0; window.__declineFails = true; window.__reloads = 0")
    click(browser, "Add another account")
    settle(browser)
    browser.js(f"window.__finish('public-test', {OVERLAP_META}, false)")
    settle(browser, 2)

    click(browser, "Cancel")
    settle(browser, 2)

    assert len([c for c in browser.js("window.__calls") if c[0] == "/api/exchange/decline"]) == 1
    msg = browser.js("document.querySelector('#msg').innerText")
    assert "Cancel did not go through" in msg and "different connection" in msg, msg
    assert browser.js("window.__reloads") == 0          # nothing changed: no reload
    browser.js("window.__declineFails = false")         # a module-wide browser keeps window state between tests
    assert browser.problems() == []


def test_a_late_select_institution_after_success_is_harmless(browser, site):
    accounts(browser, site)
    browser.js(OPEN_LINK_SHEET)
    browser.js("window.__calls = []; window.__link.opens = 0; window.__link.exits = 0")
    click(browser, "Add another account")
    settle(browser)

    # onSuccess first, then the event: the round-1 page would exit Link and show its own ask instead
    browser.js(f"window.__finish('public-test', {OVERLAP_META}, true)")
    settle(browser, 2)

    assert browser.js("window.__link.exits") == 0
    text = browser.js("document.querySelector('#sheet').innerText")
    assert "These accounts may already be connected" in text, text
    assert len([c for c in browser.js("window.__calls") if c[0] == "/api/exchange"]) == 1
    assert browser.problems() == []


def test_two_logins_at_one_bank_read_as_two_connections(browser, site):
    accounts(browser, site)
    rows = browser.js("[...document.querySelectorAll('#page .conn .grow > b')].map((b) => b.textContent)")
    assert "Nova" in rows and "Nova · login 2" in rows, rows
    side = browser.js("[...document.querySelectorAll('#banks .bank > .row .link .nm')].map((n) => n.textContent)")
    assert "Nova" in side and "Nova · login 2" in side, side
    browser.js(OPEN_LINK_SHEET)
    names = browser.js("[...document.querySelectorAll('#sheet .duplist .conn .grow b')].map((b) => b.textContent)")
    # the pending Harbor connection is left out: it has no Reconnect/update path until Plaid confirms its accounts
    assert sorted(names) == ["Chase", "Nova", "Nova · login 2", "U.S. Bank"], names
    assert browser.problems() == []


PENDING_ROW = ("[...document.querySelectorAll('#page .conn')].find((r) => "
               "r.querySelector('b').textContent === 'Harbor')")


def test_check_again_shows_the_recovery_warning(browser, site):
    """Round-8 Minor: a failed recovery-file write after the commit comes back as `warning`. Check again must show it
    to the owner as text (no HTML sink) and name the action that retries the sweep."""
    accounts(browser, site)
    warning = ("The connection is active. Its pending recovery copy was kept. "
               "Once storage is writable, use Sync now in the dashboard to retry the recovery write.")
    browser.js(f"window.__verifyWarning = {warning!r}; window.__calls = []")
    browser.js(f"{PENDING_ROW}.querySelector('button[data-verifyitem]').click()")
    settle(browser, 2)

    msg = browser.js("document.querySelector('#msg').innerText")
    assert "Sync now in the dashboard" in msg and warning in msg, msg
    assert browser.js("document.querySelector('#msg').className") == "warn"
    browser.js("window.__verifyWarning = null")   # the module-wide browser keeps window state between tests
    assert browser.problems() == []


# The warning's computed ink and the colour actually behind it: every ancestor background composited, so a translucent
# tint (#msg.warn's .08 amber) is read against what the eye sees, not against nothing.
EFFECTIVE_COLOURS = """(() => {
  const parse = (s) => { const m = (s.match(/[\\d.]+/g) || []).map(Number);
    return m.length >= 3 ? [m[0], m[1], m[2], m.length > 3 ? m[3] : 1] : null; };
  const over = (top, bottom) => { const a = top[3];
    return [top[0] * a + bottom[0] * (1 - a), top[1] * a + bottom[1] * (1 - a), top[2] * a + bottom[2] * (1 - a), 1]; };
  const el = document.querySelector('#msg'), layers = [];
  for (let e = el; e; e = e.parentElement) { const bg = parse(getComputedStyle(e).backgroundColor); if (bg) layers.push(bg); }
  let bg = [255, 255, 255, 1];                       // a page with no background at all: white
  for (const layer of layers.reverse()) bg = over(layer, bg);
  const fg = parse(getComputedStyle(el).color);
  return {fg: fg.slice(0, 3), bg: bg.slice(0, 3), shown: getComputedStyle(el).display !== 'none' && !!el.innerText};
})()"""


def test_the_check_again_warning_is_readable_in_both_themes(browser, site):
    """Round 9 Major 2: `#msg.warn` hardcoded #ffc977, which is 1.32:1 on the light theme's page. Round 8's warning is
    the first text this banner shows, so it must clear 4.5:1 in both themes: `var(--warn)` is 5.06:1 light, 9.47:1
    dark. The contrast helper is the one tests/test_budget_editor_sheet.py already uses."""
    accounts(browser, site)
    browser.js("window.__verifyWarning = 'The connection is active. Its pending recovery copy was kept.'")
    browser.js(f"{PENDING_ROW}.querySelector('button[data-verifyitem]').click()")
    settle(browser, 2)

    for theme in ("dark", "light"):
        browser.js(f"document.documentElement.dataset.theme = {theme!r}")
        c = browser.js(EFFECTIVE_COLOURS)
        assert c["shown"], theme
        ratio = contrast(c["fg"], c["bg"])
        assert ratio >= 4.5, (theme, c, round(ratio, 2))

    browser.js("document.documentElement.dataset.theme = 'dark'")
    browser.js("window.__verifyWarning = null")   # the module-wide browser keeps window state between tests
    assert browser.problems() == []


def test_a_pending_connection_can_be_cancelled_without_a_question(browser, site):
    """Major 2: a pending row with no overlap question has its own local Cancel. It calls the item-only decline, and
    the confirm step says the slot stays used and nothing is revoked at Plaid."""
    accounts(browser, site)
    browser.js("window.__calls = []; window.__declineFails = false; window.__declineAlready = false")
    browser.js(f"{PENDING_ROW}.querySelector('button[data-cancelitem]').click()")
    settle(browser)
    text = browser.js("document.querySelector('#sheet').innerText")
    assert "Cancel this connection?" in text, text
    assert "keeps the Plaid connection slot it used" in text, text
    assert "nothing is revoked or changed at Plaid" in text, text
    assert "deleted from this app" in text, text
    click(browser, "Cancel connection")
    settle(browser, 2)
    declines = [c for c in browser.js("window.__calls") if c[0] == "/api/exchange/decline"]
    assert len(declines) == 1, declines
    assert declines[0][1] == {"item_id": "demo_harbor_pending"}   # no question: nothing to answer with
    assert browser.js("document.querySelector('#modal').classList.contains('on')") is False
    msg = browser.js("document.querySelector('#msg').innerText")
    assert "Cancelled Harbor" in msg and "nothing was revoked at Plaid" in msg, msg
    assert browser.problems() == []


def test_the_overview_alert_offers_check_again_and_cancel_for_a_pending_connection(browser, site):
    browser.size(1440, 900)
    browser.goto(f"{site.url}/#/overview")
    browser.settle()
    browser.js(f"(async () => {{ await {SETTLE}; }})()")
    alert = "[...document.querySelectorAll('.alerts .al')].find((a) => /Harbor/.test(a.innerText))"
    labels = browser.js(f"[...{alert}.querySelectorAll('button')].map((b) => b.textContent)")
    assert labels == ["Check again", "Cancel"], labels
    browser.js(f"{alert}.querySelector('button[data-cancelitem]').click()")
    settle(browser)
    assert "Cancel this connection?" in browser.js("document.querySelector('#sheet').innerText")
    assert browser.problems() == []


def test_a_cancel_that_loses_the_race_says_the_connection_is_active(browser, site):
    """L4 in the page: a 409 already_connected is shown, never treated as a success."""
    accounts(browser, site)
    browser.js("window.__calls = []; window.__declineFails = false; window.__declineAlready = true")
    browser.js(f"{PENDING_ROW}.querySelector('button[data-cancelitem]').click()")
    settle(browser)
    click(browser, "Cancel connection")
    settle(browser, 2)
    msg = browser.js("document.querySelector('#msg').innerText")
    assert "Cancel did not go through" in msg and "already checked and is active" in msg, msg
    assert browser.problems() == []


def test_a_row_cancel_works_after_the_overlap_prompt_was_dismissed(browser, site, data_dir):
    """Round 6 Major 3: the owner dismisses the overlap prompt and presses Cancel on the pending row. This goes to the
    real server, because that is where the item-only Cancel used to answer 409 while the question was still live: it
    must settle that question with the Item, never activate it, and never call Plaid."""
    accounts(browser, site)
    browser.js("window.__calls = []; window.__declineFails = false; window.__declineAlready = false; "
               "window.__declineReal = true")
    row = ("[...document.querySelectorAll('#page .conn')].find((r) => "
           "r.querySelector('b').textContent === 'U.S. Bank · login 2')")
    browser.js(f"{row}.querySelector('button[data-cancelitem]').click()")
    settle(browser)
    assert "Cancel this connection?" in browser.js("document.querySelector('#sheet').innerText")
    click(browser, "Cancel connection")
    settle(browser, 4)
    declines = [c for c in browser.js("window.__calls") if c[0] == "/api/exchange/decline"]
    assert declines and declines[-1][1] == {"item_id": "demo_usb_pending"}, declines   # no token to answer with
    msg = browser.js("document.querySelector('#msg').innerText")
    assert "Cancelled U.S. Bank · login 2" in msg and "nothing was revoked at Plaid" in msg, msg
    conn = db.connect(site.app.db_path)
    try:
        item = conn.execute("SELECT status, access_token, removed_at FROM items "
                            "WHERE item_id='demo_usb_pending'").fetchone()
        assert item["removed_at"] is not None and item["access_token"] == "declined-no-token"
        assert item["status"] == "pending_verification"           # never activated
        assert conn.execute("SELECT settled_how FROM link_attempts WHERE item_id='demo_usb_pending'"
                            ).fetchone()["settled_how"] == "declined"   # the live question went with it
    finally:
        conn.close()
    browser.js("window.__declineReal = false")   # the module-wide page keeps window state between tests
    assert browser.problems() == []
