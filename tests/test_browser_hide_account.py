"""#47's "hide everywhere" on screen, in headless Chrome over the real app and SQLite: Settings' "Accounts in totals" card
and its sheet, the "accounts left out" line and its sheet, and the Transactions filter's Account list, the only place a
hidden account's payments show. The demo database plus the synthetic business bank of hidden_bank.py."""

from __future__ import annotations

import json
import shutil
import sqlite3
import time
from datetime import date

import pytest

import hidden_bank as hb
from cdp import Chrome, Server, find_chrome
from factory import acct
from hermes_finance import db, goals, visibility

pytestmark = pytest.mark.skipif(find_chrome() is None, reason="Chrome is not installed")
COPY = "simplefin:CON-1:ACT-1"
T = "const T = (el) => (el ? el.textContent.replace(/\\s+/g, ' ').trim() : null);"
CARD = f"""(() => {{ {T} return Object.fromEntries([...document.querySelectorAll('.actgroup')].map((g) =>
  [T(g.querySelector('.gh')), [...g.querySelectorAll('.actrow')].map((r) => r.dataset.account)])); }})()"""


@pytest.fixture(scope="module")
def browser():
    with Chrome() as b:
        yield b


@pytest.fixture(scope="module")
def base(tmp_path_factory):
    """The business bank, and a SimpleFIN copy of one of its accounts that is already left out as a duplicate."""
    folder = tmp_path_factory.mktemp("hide")
    path = hb.pair_of_databases(folder, date.today())[1]
    conn = db.connect(path)
    acct(conn, COPY, hb.ITEM, "Zqx Operating copy", current=48111.11, mask="9901")
    visibility.save_duplicates(conn, [COPY], [{"simplefin": COPY, "plaid": hb.CHECKING, "simplefin_name": "Zqx Operating copy",
                                               "plaid_name": "Zqx Operating", "mask": "9901", "picked": "plaid"}])
    goals.create(conn, {"kind": "save", "name": "Trip", "target": 900, "track": "manual"}, date.today())   # Goals has a figure
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()
    return path


@pytest.fixture
def site(base, tmp_path):
    path = tmp_path / "finance.db"
    shutil.copy(base, path)
    srv = Server(path)
    srv.db = path
    yield srv
    srv.close()


def hide(srv, *ids):
    conn = db.connect(srv.db)
    visibility.change(conn, hide=ids)
    conn.close()


def saved(srv, key="hidden_accounts"):
    conn = sqlite3.connect(srv.db)
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    conn.close()
    return json.loads(row[0]) if row else []


def go(b, srv, page, width=1440, theme="dark"):
    b.size(width, 900 if width > 760 else 844)
    b.goto(f"{srv.url}/?t={time.time():.6f}#/{page}")
    b.js(f"document.documentElement.dataset.theme = '{theme}'")
    assert not b.settled()


def click(b, sel):
    assert b.until(f"Boolean(document.querySelector({json.dumps(sel)}))"), sel
    b.js(f"document.querySelector({json.dumps(sel)}).click()")
    assert not b.settled()


def text(b, sel):
    return b.js(f"(() => {{ {T} return T(document.querySelector({json.dumps(sel)})); }})()")


def sheet_open(b):
    return b.js("document.getElementById('modal').classList.contains('on')")


def test_an_account_is_hidden_and_counted_again_from_settings(browser, site):
    b = browser
    go(b, site, "settings")
    groups = b.js(CARD)
    counted = [k for k in groups if k.startswith("Counted")][0]
    assert list(groups) == ["Duplicate · 1", counted]   # nothing hidden: no empty heading
    assert groups["Duplicate · 1"] == [COPY] and hb.CARD in groups[counted]
    assert counted == f"Counted · {len(groups[counted])}"
    before = b.js("fetch('/api/accounts').then((r) => r.json()).then((d) => d.net_worth.net)")

    click(b, f"[data-account={hb.CARD}]")
    assert text(b, "#sheet h2") == "Zqx Company Card"
    assert text(b, "#sheet > p") == "Credit card · Zqx Business Bank ••9902"
    assert b.js("document.activeElement.dataset.want") == "counted"
    b.js("document.activeElement.dispatchEvent(new KeyboardEvent('keydown', {key: 'ArrowDown', bubbles: true}))")
    assert b.js("[document.activeElement.dataset.want, document.activeElement.getAttribute('aria-checked')]") == ["hidden", "true"]
    assert saved(site) == []   # nothing is saved until Save
    click(b, "#sheet .btn.w")
    assert b.until("document.getElementById('toast').textContent.includes('Zqx Company Card is hidden from every total')")
    groups = b.js(CARD)
    assert list(groups)[0] == "Hidden everywhere · 1" and groups["Hidden everywhere · 1"] == [hb.CARD]
    assert not sheet_open(b)
    assert b.js("(() => { const e = document.activeElement, r = e.getBoundingClientRect(); "
                "return [e.dataset.account, r.top >= 0 && r.bottom <= innerHeight]; })()") == [hb.CARD, True]   # followed to its new group
    assert saved(site) == [hb.CARD] and saved(site, "duplicate_accounts") == [COPY]
    after = b.js("fetch('/api/accounts').then((r) => r.json()).then((d) => d.net_worth.net)")
    assert round(after - before, 2) == 3222.22   # what the card owed is no longer taken off

    click(b, f"[data-account={hb.CARD}]")
    click(b, "#sheet [data-want=counted]")
    click(b, "#sheet .btn.w")
    assert b.until("document.getElementById('toast').textContent.includes('counts in your totals again')")
    assert saved(site) == [] and "Hidden everywhere · 1" not in b.js(CARD)
    assert b.problems() == []


def test_cancel_and_a_refused_save_change_nothing(browser, site):
    b = browser
    go(b, site, "settings")
    click(b, f"[data-account={hb.CARD}]")
    click(b, "#sheet [data-want=hidden]")
    click(b, "#sheet .btn.ghost")
    assert not sheet_open(b) and saved(site) == []
    click(b, f"[data-account={hb.CARD}]")
    click(b, "#sheet [data-want=hidden]")
    b.js("""window.__f = window.fetch; window.fetch = (u, o) => (o && o.method === 'POST'
      ? Promise.resolve(new Response(JSON.stringify({error: 'the database is busy'}), {status: 503})) : window.__f(u, o)); 0""")
    click(b, "#sheet .btn.w")
    assert text(b, "#sheet .ferr") == "Not saved: the database is busy" and sheet_open(b)
    assert not b.js("document.querySelector('#sheet .btn.w').disabled")   # it can be tried again
    b.js("window.fetch = window.__f; 0")
    assert saved(site) == []
    assert not any(k.startswith("Hidden") for k in b.js(CARD))


def test_a_duplicate_is_reviewed_not_switched_and_can_be_reopened(browser, site):
    b = browser
    go(b, site, "settings")
    row = f'[data-account="{COPY}"]'
    assert b.js(f"document.querySelector('{row}').tagName") == "DIV"   # no sheet with a switch that could count it twice
    assert "SimpleFIN copy. The Plaid one already counts." in text(b, row)
    click(b, row + " .btn")
    assert text(b, "#sheet h2") == "Accounts on both"
    assert "Pick again to change your answer." in text(b, "#sheet > p")
    b.js("[...document.querySelectorAll('#sheet .sf-dup button')].find((x) => x.textContent === 'Use SimpleFIN').click()")
    assert b.until(f"Boolean(document.querySelector('.actgroup[data-state=duplicate] [data-account={hb.CHECKING}]'))")
    assert not b.settled()
    assert "Plaid copy. The SimpleFIN one already counts." in text(b, f"[data-account={hb.CHECKING}]")
    assert b.js(f"Boolean(document.querySelector('[data-account={hb.CHECKING}] .btn'))")   # the answer can be changed again
    # the counted copy hidden: the other one says so, and neither counts
    click(b, f'button[data-account="{COPY}"]')
    click(b, "#sheet [data-want=hidden]")
    click(b, "#sheet .btn.w")
    assert b.until(f"document.querySelector('[data-account={hb.CHECKING}]').textContent.includes('is hidden, so neither counts')")
    assert b.problems() == []


PAGES = [("budgets", "Budgets"), ("reports?view=spending", "Spending"), ("recurring", "Bills"), ("goals", "Goals"),
         ("investments", "Investments & debt"), ("debt", "Investments & debt"), ("accounts", "Net worth"), ("transactions", "Transactions")]


@pytest.mark.parametrize("page,name", PAGES)
def test_each_page_says_what_is_left_out(browser, site, page, name):
    b = browser
    go(b, site, page)
    assert b.js("[...document.querySelectorAll('.actout')].map((e) => [e.hidden, e.textContent])") == [[True, ""]]   # none: no line
    hide(site, hb.CARD)
    go(b, site, page)
    assert text(b, ".actout") == "1 account left out"
    look = b.js("""(() => { const l = document.querySelector('.actout .lnk'), i = l.firstElementChild, s = getComputedStyle(l),
      a = i.getBoundingClientRect(), r = document.createRange(); r.selectNodeContents(l.lastChild);
      const t = r.getBoundingClientRect(); return {svg: i.tagName.toLowerCase(), size: parseFloat(s.fontSize), bold: +s.fontWeight,
        gap: t.left - a.right, off: Math.abs((a.top + a.bottom) / 2 - (t.top + t.bottom) / 2)}; })()""")
    assert look["svg"] == "svg" and look["size"] == 15 and look["bold"] == 550, look   # as in the approved design
    assert 3 <= look["gap"] <= 8 and look["off"] <= 2, look
    hide(site, hb.CHECKING)   # its SimpleFIN copy isn't a third one
    go(b, site, page)
    assert b.js("document.querySelectorAll('.actout').length") == 1 and text(b, ".actout") == "2 accounts left out"
    click(b, ".actout button")
    assert text(b, "#sheet h2") == f"Left out of {name}"
    rows = b.js(f"(() => {{ {T} return [...document.querySelectorAll('#sheet .actrow')].map((r) => [T(r.querySelector('.nm')), T(r.querySelector('.actsub'))]); }})()")
    assert sorted(rows) == [["Zqx Company Card", "Hidden everywhere"], ["Zqx Operating", "Hidden everywhere"]]
    click(b, "#sheet .btn.w")
    assert b.until("location.hash === '#/settings' && Boolean(document.querySelector('.actcard'))")
    assert not b.settled()
    top = b.js("document.querySelector('.actcard').getBoundingClientRect().top")
    assert 0 <= top < 200, top   # Settings opens on the card
    assert b.problems() == []


def open_accounts(b):
    click(b, ".tfbtn")
    assert b.until("Boolean(document.querySelector('.tfd [aria-label=\"Any account\"]'))")
    click(b, '.tfd [aria-label="Any account"]')
    assert b.until("document.querySelectorAll('.tfaccts .tfr').length > 0")


LIST = f"""(() => {{ {T} const out = {{shown: [], hidden: []}}; let k = 'shown';
  for (const el of document.querySelector('.tfaccts').children) {{ if (el.className === 'tfh2') k = 'hidden'; else out[k].push(el.dataset.account); }}
  return out; }})()"""


def test_a_hidden_accounts_payments_show_only_when_it_is_picked(browser, site):
    b = browser
    hide(site, hb.CARD, hb.SHARED)
    go(b, site, "transactions?window=all")
    assert b.js("document.querySelector('#page table').textContent.includes('Zqx Client')")
    assert not b.js("/Zqx (Supplies|Lunch|Wages)/.test(document.querySelector('#page table').textContent)")
    open_accounts(b)
    got = b.js(LIST)
    assert sorted(got["hidden"]) == sorted([hb.CARD, hb.SHARED]) and hb.CHECKING in got["shown"]
    assert COPY not in got["shown"] + got["hidden"]
    assert text(b, ".tfaccts .tfh2") == "Hidden from your totals"
    assert text(b, ".tfd .tfddp .tfnote") == "Hidden accounts show only when you pick them."
    # a bank narrows the list, and its own payments still leave the hidden one out
    b.js("[...document.querySelectorAll('.tfpill')].find((x) => x.textContent === 'Zqx Business Bank').click()")
    assert not b.settled()
    assert b.js(LIST) == {"shown": [hb.CHECKING], "hidden": [hb.CARD]}
    of_bank = text(b, ".tfft .btn.w")
    n = b.js(f"Number(document.querySelector('.tfaccts [data-account={hb.CHECKING}] .tfcnt').textContent)")
    assert of_bank == f"Show {n} payments"
    b.js("[...document.querySelectorAll('.tfpill')].find((x) => x.textContent === 'All banks').click()")
    assert not b.settled()
    click(b, f".tfaccts [data-account={hb.CARD}] input")
    n = b.js(f"Number(document.querySelector('.tfaccts [data-account={hb.CARD}] .tfcnt').textContent)")
    assert n > 20 and text(b, ".tfft .btn.w") == f"Show {n} payments"
    click(b, ".tfft .btn.w")
    assert b.until("Boolean(document.querySelector('.acthid'))")
    assert text(b, ".acthid") == "This account is hidden, so these payments aren’t in any total. Change"
    assert text(b, ".txchips .tfchip") == "AccountZqx Company Card"
    assert b.js("[...document.querySelectorAll('#page tr[data-tid]')].every((r) => r.textContent.includes('Zqx'))")
    assert b.js("document.querySelector('.actout').offsetParent === null")   # "left out" isn't so for the account on screen
    # it's in the address, so Back and a reload keep it; its chip takes it away again
    assert f"account={hb.CARD}" in b.js("location.hash")
    click(b, ".txchips .tfchip")
    assert b.until("!document.querySelector('.acthid')")
    assert not b.js("/Zqx (Supplies|Lunch)/.test(document.querySelector('#page table').textContent)")
    assert b.problems() == []


def test_another_banks_pick_goes_with_the_bank_and_reset_clears_it(browser, site):
    b = browser
    go(b, site, "transactions?window=all")
    open_accounts(b)
    click(b, f".tfaccts [data-account={hb.CARD}] input")
    assert "Zqx Company Card" in text(b, ".tfsub")
    b.js("[...document.querySelectorAll('.tfpill')].find((x) => !['All banks', 'Zqx Business Bank'].includes(x.textContent)).click()")
    assert not b.settled()
    assert "Zqx Company Card" not in text(b, ".tfsub")
    b.js("[...document.querySelectorAll('.tfpill')].find((x) => x.textContent === 'Zqx Business Bank').click()")
    assert not b.settled()
    click(b, f".tfaccts [data-account={hb.CARD}] input")
    click(b, ".tfft .btn.ghost")
    assert text(b, ".tfsub") == "Nothing picked: every payment shows"


@pytest.mark.parametrize("theme", ["dark", "light"])
@pytest.mark.parametrize("width", [1440, 390, 360])
def test_the_rows_fit(browser, site, width, theme):
    b = browser
    hide(site, hb.CARD)
    go(b, site, "settings", width, theme)
    got = b.js("""(() => { const c = document.querySelector('.actcard'), box = c.getBoundingClientRect();
      const rows = [...c.querySelectorAll('button.actrow')].map((r) => r.getBoundingClientRect());
      const btn = c.querySelector('div.actrow .btn').getBoundingClientRect();
      const lefts = new Set([...c.querySelectorAll('.actrow .nmrow')].map((n) => Math.round(n.getBoundingClientRect().left)));
      return {lefts: lefts.size, wide: document.documentElement.scrollWidth - innerWidth, heights: [...new Set(rows.map((r) => Math.round(r.height)))],
        out: rows.filter((r) => r.right > box.right || r.left < box.left).length, review: box.right - btn.right,
        cut: [...c.querySelectorAll('button.actrow .nm')].filter((n) => n.scrollWidth > n.clientWidth + 1).map((n) => n.textContent)}; })()""")
    assert got["wide"] <= 0 and got["out"] == 0 and got["review"] > 0 and got["cut"] == [], got
    assert got["lefts"] == 1, got   # every name starts at one edge, an icon or a bank's tile before it
    assert min(got["heights"]) >= 44 and max(got["heights"]) - min(got["heights"]) <= 1, got   # one row shape
    assert b.problems() == []
