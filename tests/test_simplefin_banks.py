"""Issue #73: a SimpleFIN provider that sends no `connections` (SimpleFIN 1, e.g. Endute) names the bank on each account
(`org`). Its accounts are listed bank by bank, an install that has them all under one "SimpleFIN" is regrouped at the next
sync, and no account or transaction id changes. Synthetic banks only; the shape is the one Endute documents.
"""

from __future__ import annotations

from datetime import date

import pytest

from hermes_finance import simplefin, simplefin_sync
from test_simplefin_sync import PUBLIC, TODAY, Bridge, account_set, card, claimed, confirmed, epoch, tx

NOVA = {"name": "Nova Bank", "id": "NOVA_GB", "sfin-url": "https://api.provider.example/simplefin"}
HARBOUR = {"name": "Harbour Building Society", "id": "HARBOUR_GB", "sfin-url": "https://api.provider.example/simplefin"}


def account(aid, name, org, txs=(), balance="100.00"):
    out = {"id": aid, "name": name, "currency": "GBP", "balance": balance, "balance-date": epoch(TODAY),
           "extra": {"account-type": "current", "masked-identifier": "8819"}, "transactions": list(txs)}
    return out if org is None else {**out, "org": org}


def feed(nova=NOVA, harbour=HARBOUR):
    return {"errors": [], "accounts": [
        account("A-1", "Everyday", nova, [tx("T-1", date(2026, 11, 12), "-12.40", "Cafe")]),
        account("A-2", "Bills", nova, [tx("T-2", date(2026, 11, 12), "-30.00", "Water")]),
        account("A-3", "Saver", harbour, [tx("T-3", date(2026, 11, 13), "-5.00", "Fee")])]}


def banks(conn):
    """bank -> its accounts, as the pages group them."""
    out = {}
    for r in conn.execute("SELECT i.institution_name AS bank, a.account_id FROM items i LEFT JOIN accounts a USING (item_id) "
                          "WHERE i.removed_at IS NULL ORDER BY a.account_id"):
        out.setdefault(r["bank"], []).append(r["account_id"])
    return out


def spent(conn):
    return {r[0]: r[1] for r in conn.execute("SELECT institution_name, COUNT(*) FROM v_transactions GROUP BY 1")}


def sync(conn, payload):
    return simplefin_sync.sync(conn, trigger="manual", transport=Bridge(payload), resolve=PUBLIC, today=TODAY)


GROUPED = {"Nova Bank": ["simplefin::A-1", "simplefin::A-2"], "Harbour Building Society": ["simplefin::A-3"]}


def as_before(conn, item="simplefin:", name="SimpleFIN"):
    """Put every account under one item, as 0.8.1 stored them."""
    with conn:
        conn.execute("INSERT INTO items (item_id, institution_name, access_token, status, products, created_at, provider) "
                     "VALUES (?, ?, '', 'active', '[]', '2026-11-01T00:00:00', 'simplefin')", (item, name))
        conn.execute("UPDATE accounts SET item_id = ?", (item,))
        conn.execute("UPDATE transactions SET item_id = ?", (item,))
        conn.execute("DELETE FROM items WHERE item_id <> ?", (item,))


def test_the_confirm_sheet_lists_each_bank(conn):
    got = claimed(conn, Bridge(feed()))
    assert got["counts"] == {"banks": 2, "accounts": 3}
    assert [(b["name"], len(b["accounts"])) for b in got["banks"]] == [("Nova Bank", 2), ("Harbour Building Society", 1)]
    assert [a["connection"] for a in got["accounts"]] == ["Nova Bank", "Nova Bank", "Harbour Building Society"]


def test_a_new_connection_is_grouped_by_bank_and_keeps_the_same_ids(conn):
    out = confirmed(conn, Bridge(feed()))
    assert out["banks"] == 2 and banks(conn) == GROUPED
    assert spent(conn) == {"Nova Bank": 2, "Harbour Building Society": 1}
    assert {r[0] for r in conn.execute("SELECT transaction_id FROM transactions")} == {
        "simplefin::T-1", "simplefin::T-2", "simplefin::T-3"}


def test_an_existing_install_is_regrouped_at_the_next_sync_and_loses_nothing(conn):
    confirmed(conn, Bridge(feed()))
    as_before(conn)
    with conn:   # one old row no sync window returns, and one the owner filed
        conn.execute("UPDATE transactions SET date = '2026-01-05' WHERE transaction_id = 'simplefin::T-3'")
        food = conn.execute("SELECT id FROM categories ORDER BY id LIMIT 1").fetchone()[0]
        conn.execute("INSERT OR REPLACE INTO classifications (transaction_id, category_id, source, updated_at) "
                     "VALUES ('simplefin::T-1', ?, 'user', '2026-11-14T00:00:00')", (food,))
    kept = "SELECT account_id, name, type, subtype, current_balance FROM accounts ORDER BY 1"
    before = [tuple(r) for r in conn.execute(kept)]
    payload = feed()
    payload["accounts"][2]["transactions"] = []
    assert banks(conn) == {"SimpleFIN": ["simplefin::A-1", "simplefin::A-2", "simplefin::A-3"]}
    assert sync(conn, payload)["added"] == 0
    assert banks(conn) == GROUPED                                    # and no empty "SimpleFIN" bank is left behind
    assert spent(conn) == {"Nova Bank": 2, "Harbour Building Society": 1}   # the January row moved too
    assert [tuple(r) for r in conn.execute(kept)] == before
    assert conn.execute("SELECT category_id FROM classifications WHERE transaction_id = 'simplefin::T-1' "
                        "AND source = 'user'").fetchone()[0] == food
    assert all(it["last_sync_at"] and it["status"] == "active" for it in simplefin_sync.status(conn, today=TODAY)["items"])
    sync(conn, payload)
    assert banks(conn) == GROUPED


def test_rows_grouped_by_hand_become_the_real_banks(conn):
    """The workaround in the issue: the owner's own item rows, with the first "SimpleFIN" one left empty."""
    confirmed(conn, Bridge(feed()))
    as_before(conn, "my-nova", "My Nova")
    with conn:
        conn.execute("INSERT INTO items (item_id, institution_name, access_token, status, products, created_at, provider) "
                     "VALUES ('simplefin:', 'SimpleFIN', '', 'active', '[]', '2026-11-01T00:00:00', 'simplefin')")
    sync(conn, feed())
    assert banks(conn) == GROUPED


def test_an_answer_that_names_no_bank_moves_nothing(conn):
    confirmed(conn, Bridge(feed()))
    sync(conn, feed(nova=None, harbour=None))
    assert banks(conn) == GROUPED


def test_a_feed_that_never_names_a_bank_stays_one_simplefin_bank(conn):
    confirmed(conn, Bridge(feed(nova=None, harbour=None)))
    sync(conn, feed(nova=None, harbour=None))
    assert banks(conn) == {"SimpleFIN": ["simplefin::A-1", "simplefin::A-2", "simplefin::A-3"]}


def test_the_id_tells_banks_apart_and_a_new_name_is_shown(conn):
    confirmed(conn, Bridge(feed(harbour={**HARBOUR, "name": "Nova Bank"})))   # two banks, one name
    assert len(simplefin_sync.status(conn, today=TODAY)["items"]) == 2
    sync(conn, feed(nova={**NOVA, "name": "Nova"}))
    assert banks(conn) == {"Nova": GROUPED["Nova Bank"], "Harbour Building Society": ["simplefin::A-3"]}


def test_a_reconnect_keeps_the_banks_and_every_row(conn, data_dir):
    confirmed(conn, Bridge(feed()))
    as_before(conn)
    simplefin_sync.disconnect(conn)
    confirmed(conn, Bridge(feed()))
    assert banks(conn) == GROUPED and spent(conn) == {"Nova Bank": 2, "Harbour Building Society": 1}
    assert conn.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 2


def test_a_reconnect_that_names_no_bank_keeps_the_banks(conn, data_dir):
    confirmed(conn, Bridge(feed()))
    simplefin_sync.disconnect(conn)
    nameless = Bridge(feed(nova=None, harbour=None))
    got = claimed(conn, nameless)
    assert [(b["name"], len(b["accounts"])) for b in got["banks"]] == [("Nova Bank", 2), ("Harbour Building Society", 1)]
    confirmed(conn, nameless)
    assert banks(conn) == GROUPED and spent(conn) == {"Nova Bank": 2, "Harbour Building Society": 1}


def on_plaid(conn, name="Current Account", mask="1111", balance=250.0):
    with conn:
        conn.execute("INSERT INTO items (item_id, institution_id, institution_name, access_token, status, created_at) "
                     "VALUES ('item_plaid', 'ins_nova', 'Nova Bank', 'access-production-x', 'active', '2026-01-01')")
        conn.execute("INSERT INTO accounts (account_id, item_id, name, mask, type, subtype, current_balance, iso_currency) "
                     "VALUES ('acc_plaid', 'item_plaid', ?, ?, 'depository', 'checking', ?, 'GBP')", (name, mask, balance))


def test_another_account_at_a_bank_on_plaid_is_no_duplicate(conn):
    """Same bank, same balance, another account: the bank's name alone must not make it start as Skip, or count for
    nothing once it's added."""
    on_plaid(conn)
    other = {"errors": [], "accounts": [account("A-1", "Holiday 2222", NOVA,
                                                [tx("T-1", date(2026, 11, 12), "-8.00", "Cafe")], balance="250.00")]}
    assert claimed(conn, Bridge(other))["accounts"][0]["plaid"] is None
    confirmed(conn, Bridge(other))
    assert not simplefin_sync._duplicate_pairs(conn) and "simplefin::A-1" not in simplefin_sync._allocated(conn)
    assert conn.execute("SELECT COUNT(*) FROM transactions WHERE account_id = 'simplefin::A-1'").fetchone()[0] == 1


def test_the_same_account_on_plaid_is_still_a_duplicate(conn):
    on_plaid(conn, name="Holiday", mask="2222")
    same = {"errors": [], "accounts": [account("A-1", "Holiday 2222", NOVA, balance="251.00")]}
    assert claimed(conn, Bridge(same))["accounts"][0]["plaid"]["account_id"] == "acc_plaid"


def test_a_malformed_bank_does_not_stop_the_import(conn):
    bad = {"id": "NOVA\ud800", "name": "Nova\udfff Bank"}      # what json.loads makes of half a surrogate pair
    confirmed(conn, Bridge(feed(nova=bad)))
    assert banks(conn) == GROUPED
    assert sync(conn, feed(nova=bad))["ok"]


def test_a_connection_still_decides_when_there_is_one(conn):
    """SimpleFIN Bridge: two logins at one bank stay two rows, whatever an `org` says."""
    confirmed(conn, Bridge(account_set(
        [{**card(), "org": NOVA}, {**card(conn="CON-2", name="Joint"), "org": NOVA}],
        connections=[{"conn_id": "CON-1", "name": "Nova - Ann"}, {"conn_id": "CON-2", "name": "Nova - Bo"}])))
    assert banks(conn) == {"Nova - Ann": ["simplefin:CON-1:ACT-1"], "Nova - Bo": ["simplefin:CON-2:ACT-1"]}


@pytest.mark.parametrize("org, name", [
    ({"domain": "nova.example"}, "nova.example"), ({"id": "NOVA_GB"}, "NOVA_GB"),
    ({"name": "Nova\x00\n Bank"}, "Nova Bank"), ({"name": "N" * 300}, "N" * 80),
    ({"id": 7}, "7"), ({"id": "\ud800", "name": "Nova"}, "Nova"), ({"id": {"a": 1}, "name": ["Nova"]}, ""),
    ("Nova", ""), ([], ""), ({}, ""), ({"sfin-url": "https://api.provider.example/simplefin"}, "")])
def test_what_an_org_may_look_like(org, name):
    got = simplefin.normalize({"accounts": [account("A-1", "Everyday", org)]}).accounts[0]
    assert got.connection_name == name and bool(got.org_key) == bool(name)
