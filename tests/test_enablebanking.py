import sqlite3
from pathlib import Path

import pytest

from hermes_finance import db
from hermes_finance import enablebanking as eb


def test_callback():
    assert eb.callback(eb.REDIRECT + '?state=xyz&code=abc', 'xyz') == 'abc'
    for suffix in ('?state=no&code=c', '?state=xyz&code=a&code=b', '?state=xyz'):
        with pytest.raises(eb.Error):
            eb.callback(eb.REDIRECT + suffix, 'xyz')
    with pytest.raises(eb.Error):
        eb.callback('https://example.org/?state=xyz&code=c', 'xyz')


def test_upgrade(tmp_path):
    path = tmp_path / 'old.db'
    old = sqlite3.connect(path)
    old.executescript(Path('tests/fixtures/schema_v28.sql').read_text())
    original = {name: old.execute(f'SELECT * FROM "{name}"').fetchall()
                for name, in old.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    old.close()
    conn = db.connect(path)
    for name, rows in original.items():
        if name == 'manual_accounts':   # v31 (synced loan) adds one column, NULL on every row
            rows = [(*r, None) for r in rows]
        assert rows == [tuple(r) for r in conn.execute(f'SELECT * FROM "{name}"')]
    assert not conn.execute('PRAGMA foreign_key_check').fetchall()


def session(uid, primary="fixture-account", aliases=None):
    return {"psu_type": "personal", "aspsp": {"country": "ES", "name": "Example Bank"},
            "access": {"valid_until": "2099-01-01T00:00:00Z"},
            "accounts": [{"identification_hash": primary, "identification_hashes": aliases or [],
                          "uid": uid, "name": "Current", "currency": "EUR"}]}


def test_sync_renew_and_expire(tmp_path, monkeypatch):
    from uuid import uuid4
    from hermes_finance import syncnow
    conn = db.connect(tmp_path / "bank.db")
    initial, renewed = str(uuid4()), str(uuid4())
    eb.attach(conn, "Example Bank", "ES", session(initial))
    item, = eb.items(conn)
    calls = []
    entry = {"status": "BOOK", "entry_reference": "booked-a", "booking_date": "2026-01-02",
             "transaction_id": "unstable", "transaction_amount": {"amount": "8.40", "currency": "EUR"},
             "credit_debit_indicator": "CRDT"}

    def mock(path, *, query=None):
        calls.append(path)
        if path.endswith("/balances"):
            return {"balances": [{"balance_type": "CLBD", "balance_amount": {"amount": "42", "currency": "EUR"}}]}
        if query.get("continuation_key"):
            return {"transactions": [dict(entry, entry_reference=None)]}
        assert query["transaction_status"] == "BOOK"
        return {"transactions": [entry], "continuation_key": "page-two"}

    monkeypatch.setattr(eb, "request", mock)
    from hermes_finance import classify
    classify.add_rule(conn, "name", "Bank transaction", "Groceries")
    first = syncnow.run(conn, lambda: pytest.fail("Unexpected Plaid request"), item)
    assert first["ok"] and first["synced"] == 1
    filing = conn.execute("SELECT c.source,k.name FROM classifications c JOIN categories k ON k.id=c.category_id").fetchone()
    assert tuple(filing) == ("rule", "Groceries")
    conn.execute("UPDATE classifications SET source='user'")
    assert first["changes"]["new"] == 1
    assert "reference or date: 1" in first["message"]
    consent = session(renewed, "fixture-account", ["alternate"])
    consent["aspsp"]["name"] = "Renamed Bank"
    eb.attach(conn, "Renamed Bank", "ES", consent)
    assert eb.items(conn) == [item]
    assert conn.execute("SELECT institution_name FROM items").fetchone()[0] == "Renamed Bank"
    calls.clear()
    entry["transaction_id"] = "changed"
    again = eb.sync(conn, item)
    assert again["ok"] and again["added"] == again["modified"] == 0
    assert conn.execute("SELECT source FROM classifications").fetchone()[0] == "user"
    assert all(renewed in path for path in calls)
    assert [tuple(r) for r in conn.execute("SELECT amount,iso_currency FROM transactions")] == [(-8.4, "EUR")]
    assert [tuple(r) for r in conn.execute("SELECT current_balance FROM accounts")] == [(42,)]
    with pytest.raises(eb.Error, match="unidentified"):
        eb.attach(conn, "Example Bank", "ES", session(str(uuid4()), "unrelated", ["fixture-account"]))
    assert conn.execute("SELECT uid FROM ais_accounts").fetchone()[0] == renewed
    conn.execute("UPDATE ais_accounts SET valid_until='2000-01-01T00:00:00Z'")
    calls.clear()
    assert "expired" in eb.sync(conn, item)["message"]
    assert not calls


def test_repeated_page_rolls_back(tmp_path, monkeypatch):
    from uuid import uuid4
    conn = db.connect(tmp_path / "bank.db")
    eb.attach(conn, "Example Bank", "ES", session(str(uuid4())))
    monkeypatch.setattr(eb, "request", lambda path, **kw: {"balances": [], "transactions": [], "continuation_key": "same"})
    assert "pagination" in eb.sync(conn, eb.items(conn)[0])["message"]
    assert conn.execute("SELECT last_sync_at FROM items").fetchone()[0] is None


def test_start_personal_ais(monkeypatch):
    calls = []
    def mock(path, **kwargs):
        calls.append((path, kwargs))
        if path == "/aspsps":
            return {"aspsps": [{"name": "Example Bank", "country": "ES", "maximum_consent_validity": 600}]}
        return {"url": "https://auth.enablebanking.com/ais/start"}
    monkeypatch.setattr(eb, "request", mock)
    assert eb.start("ES", "Example Bank", "state").startswith("https://")
    assert calls[0][1]["query"]["service"] == "AIS"
    body = calls[1][1]["body"]
    assert body["psu_type"] == "personal" and body["redirect_url"] == eb.REDIRECT and body["state"] == "state"
    assert set(body["access"]) == {"valid_until"}


def test_signed_transport_and_hermes_credential_source(tmp_path, monkeypatch):
    import io
    import json
    import jwt
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from hermes_finance import config

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption())
    observed = []

    class Opener:
        def open(self, req, timeout):
            observed.append((req.full_url, req.get_method(), json.loads(req.data), timeout))
            token = req.get_header("Authorization").split()[1]
            claims = jwt.decode(token, key.public_key(), algorithms=["RS256"], issuer="enablebanking.com",
                                audience="api.enablebanking.com")
            assert claims["exp"] - claims["iat"] == 300
            assert jwt.get_unverified_header(token)["kid"] == "example-app"
            return io.BytesIO(b'{"session_id":"synthetic"}')

    monkeypatch.setattr(eb, "build_opener", lambda handler: Opener())
    monkeypatch.setenv("HERMES_ENABLEBANKING", "on")
    monkeypatch.setenv("ENABLE_BANKING_KEY_FILE", str(tmp_path / "nonexistent"))
    monkeypatch.setattr(config, "_provider", {"ENABLE_BANKING_PRIVATE_KEY": pem.decode(),
                                              "ENABLE_BANKING_APP_ID": "example-app"}.get)
    assert eb.request("/sessions", body={"code": "example"}) == {"session_id": "synthetic"}
    assert observed == [("https://api.enablebanking.com/sessions", "POST", {"code": "example"}, 30)]
    monkeypatch.setenv("HERMES_ENABLEBANKING", "off")
    with pytest.raises(eb.Error, match="disabled"):
        eb.request("/aspsps")
    assert len(observed) == 1


def test_backup_omits_session_uid_but_preserves_history(tmp_path):
    from uuid import uuid4
    from hermes_finance import backup
    conn = db.connect(tmp_path / "source.db")
    uid = str(uuid4())
    eb.attach(conn, "Example Bank", "ES", session(uid))
    saved = backup.make_backup(conn, tmp_path / "backup.db")
    assert uid.encode() not in saved.read_bytes()
    with sqlite3.connect(saved) as copy:
        assert copy.execute("SELECT uid FROM ais_accounts").fetchone() == (None,)
        assert copy.execute("SELECT status FROM items").fetchone() == ("login_required",)


def test_manual_and_scheduled_cli(tmp_path, monkeypatch, capsys):
    from types import SimpleNamespace
    from uuid import uuid4
    from hermes_finance import cli, config
    path = tmp_path / "cli.db"
    monkeypatch.setattr(config, "db_path", lambda: path)
    with db.connect() as conn:
        eb.attach(conn, "Example Bank", "ES", session(str(uuid4())))
    monkeypatch.setattr(eb, "request", lambda path, **kw: {"balances": [], "transactions": []})
    for scheduled in (False, True):
        assert cli.cmd_sync(SimpleNamespace(item=None, scheduled=scheduled)) == 0
        assert "synced 1/1" in capsys.readouterr().out


def test_consent_round_trip_over_loopback(tmp_path, monkeypatch, capsys):
    import http.client
    import threading
    from types import SimpleNamespace
    from uuid import uuid4
    from hermes_finance import config
    from urllib.parse import urlencode

    target = session(str(uuid4()))
    path = tmp_path / "callback.db"
    monkeypatch.setattr(config, "db_path", lambda: path)
    listener = eb.HTTPServer
    response = []
    threads = []

    def bind(addr, handler):
        server = listener(("127.0.0.1", 0), handler)
        monkeypatch.setattr(eb, "REDIRECT", f"http://127.0.0.1:{server.server_port}/enablebanking/callback")
        return server

    def fake_start(country, bank, state):
        def complete():
            for sent_state in ("different", state):
                peer = http.client.HTTPConnection(eb.urlsplit(eb.REDIRECT).netloc, timeout=3)
                peer.request("GET", "/enablebanking/callback?" + urlencode({"state": sent_state, "code": "fake-code"}))
                response.append(peer.getresponse().status)
                peer.close()
        t = threading.Thread(target=complete)
        threads.append(t)
        t.start()
        return "https://auth.enablebanking.com/ais/start"

    def exchange(path, *, body):
        assert path == "/sessions" and body == {"code": "fake-code"}
        return target

    monkeypatch.setattr(eb, "HTTPServer", bind)
    monkeypatch.setattr(eb, "start", fake_start)
    monkeypatch.setattr(eb, "request", exchange)
    assert eb.connect_command(SimpleNamespace(country="ES", bank="Example Bank", renew=None, new_connection=False)) == 0
    threads[0].join(timeout=3)
    assert response == [400, 200]
    assert "fake-code" not in "".join(capsys.readouterr())
    with db.connect() as conn:
        assert len(eb.items(conn)) == 1


def test_dashboard_and_tool_contract(conn, monkeypatch):
    import json
    from datetime import date
    from uuid import uuid4
    from hermes_finance import config, tooldefs
    from hermes_finance.web import App

    uid = str(uuid4())
    eb.attach(conn, "Example Bank", "ES", session(uid))
    path = config.db_path()
    monkeypatch.setattr(eb, "request", lambda path, **kw: {"transactions": [], "balances": [
        {"balance_type": "ITBD", "balance_amount": {"amount": "12.25", "currency": "EUR"}}]})
    checked, approval = tooldefs.approval_needed("finance_sync", {}, path)
    assert approval is None
    assert tooldefs.run_action("finance_sync", checked, path, date.today())["ok"]
    app = App(path, lambda: pytest.fail("Unexpected Plaid call"), "127.0.0.1", 8765)
    headers = {"Host": "127.0.0.1:8765", "Content-Type": "application/json"}
    status, _, raw = app.handle("GET", "/api/accounts", headers, b"")
    assert status == 200 and uid.encode() not in raw
    item, = json.loads(raw)["items"]
    assert item["provider"] == "enablebanking" and item["accounts"][0]["current_balance"] == 12.25
    status, _, raw = app.handle("POST", "/api/sync", headers, json.dumps({"item_id": item["item_id"]}).encode())
    assert status == 200 and json.loads(raw)["synced"] == 1
    from hermes_finance import link
    for operation in (link.update_link_token, link.reconnected):
        with pytest.raises(link.LinkRefused):
            operation(conn, None, item["item_id"])
    with db.connect_readonly(path) as reader:
        assert reader.execute("SELECT uid FROM ais_accounts").fetchone()[0] is None


def test_empty_page_and_reference_scope_after_renewal(conn, monkeypatch):
    from uuid import uuid4

    def two_accounts():
        result = session(str(uuid4()), "primary-one")
        result["accounts"].extend(session(str(uuid4()), "primary-two")["accounts"])
        return result

    initial = two_accounts()
    eb.attach(conn, "Example Bank", "ES", initial)
    item, = eb.items(conn)
    filters = {}
    entry = {"status": "BOOK", "booking_date": "2026-02-03", "credit_debit_indicator": "DBIT",
             "transaction_amount": {"currency": "EUR", "amount": "6.00"}, "remittance_information": ["Lunch"]}
    repeat = False

    def pages(path, *, query=None):
        if path.endswith("/balances"):
            return {"balances": []}
        if "continuation_key" not in query:
            filters[path] = dict(query)
            return {"transactions": [], "continuation_key": "second"}
        assert query == {**filters[path], "continuation_key": "second"}
        # Both accounts use the same two references. The charges otherwise look identical.
        return {"transactions": [dict(entry, entry_reference="r1"), dict(entry, entry_reference="r1" if repeat else "r2")]}

    monkeypatch.setattr(eb, "request", pages)
    assert eb.sync(conn, item)["added"] == 4
    before = [tuple(r) for r in conn.execute("SELECT transaction_id,account_id,amount FROM transactions ORDER BY rowid")]
    renewed = two_accounts()
    eb.attach(conn, "Example Bank", "ES", renewed)
    assert eb.sync(conn, item)["added"] == 0
    assert conn.execute("SELECT count(*) FROM accounts").fetchone()[0] == 2
    uids = sorted(a["uid"] for a in renewed["accounts"])
    empty = dict(renewed, accounts=[])
    with pytest.raises(eb.Error, match="link each account"):
        eb.attach(conn, "Example Bank", "ES", empty)
    assert [r[0] for r in conn.execute("SELECT uid FROM ais_accounts ORDER BY uid")] == uids
    partial = dict(renewed, accounts=renewed["accounts"][:1])
    eb.attach(conn, "Example Bank", "ES", partial)
    assert [r[0] for r in conn.execute("SELECT uid FROM ais_accounts WHERE uid IS NOT NULL")] == [partial["accounts"][0]["uid"]]
    assert eb.sync(conn, item)["added"] == 0
    repeat = True
    assert not eb.sync(conn, item)["ok"]
    assert [tuple(r) for r in conn.execute("SELECT transaction_id,account_id,amount FROM transactions ORDER BY rowid")] == before


def test_independent_connections_and_ambiguous_consent(tmp_path):
    from uuid import uuid4
    conn = db.connect(tmp_path / "banks.db")

    def authorize(name, *hashes, **options):
        consent = session(str(uuid4()))
        consent["aspsp"]["name"] = name
        consent["accounts"] = [session(str(uuid4()), h)["accounts"][0] for h in hashes]
        eb.attach(conn, name, "ES", consent, **options)

    authorize("First Bank", "one")
    first, = eb.items(conn)
    with pytest.raises(eb.Error, match="previously linked"):
        authorize("Renamed Bank", "changed-primary")
    with pytest.raises(eb.Error, match="previously linked"):
        authorize("Renamed Bank", "changed-primary", renew=first)
    authorize("Second Bank", "two", new_connection=True)
    assert len(eb.items(conn)) == 2
    before = list(conn.execute("SELECT * FROM ais_accounts ORDER BY account_id"))
    with pytest.raises(eb.Error, match="one connection"):
        authorize("Renamed Bank", "one", "two", renew=first)
    with pytest.raises(eb.Error, match="selected connection"):
        authorize("Second Bank", "two", renew=first)
    assert list(conn.execute("SELECT * FROM ais_accounts ORDER BY account_id")) == before


@pytest.mark.parametrize("error,expected_calls", [("WRONG_TRANSACTIONS_PERIOD", 3), ("WRONG_REQUEST_PARAMETERS", 1)])
def test_history_window_transport(conn, monkeypatch, error, expected_calls):
    import io
    import json
    from urllib.error import HTTPError
    from urllib.parse import parse_qs, urlsplit
    from uuid import uuid4
    import jwt
    from hermes_finance import config
    uid = str(uuid4())
    consent = session(uid)
    consent["accounts"][0]["cash_account_type"] = "CACC"
    eb.attach(conn, "Example Bank", "ES", consent)
    monkeypatch.setattr(config, "hermes_credentials", lambda: True)
    monkeypatch.setattr(config, "hermes_value", lambda _: "synthetic")
    monkeypatch.setattr(jwt, "encode", lambda *a, **kw: "mock-signature")
    monkeypatch.setenv("HERMES_ENABLEBANKING", "on")
    queries = []

    class Opener:
        def open(self, req, timeout):
            if req.full_url.endswith("/balances"):
                return io.BytesIO(b'{"balances":[]}')
            queries.append(parse_qs(urlsplit(req.full_url).query))
            if len(queries) == 1:
                body = json.dumps({"error": error, "message": "private diagnostic"}).encode()
                raise HTTPError(req.full_url, 422, "", {}, io.BytesIO(body))
            if len(queries) == 2:
                return io.BytesIO(b'{"transactions":[],"continuation_key":"next"}')
            entry = {"entry_reference": "fixture-entry", "booking_date": "2026-03-05", "status": "BOOK",
                     "credit_debit_indicator": "CRDT", "transaction_amount": {"currency": "EUR", "amount": "12"}}
            return io.BytesIO(json.dumps({"transactions": [entry]}).encode())

    monkeypatch.setattr(eb, "build_opener", lambda _: Opener())
    result = eb.sync(conn, eb.items(conn)[0])
    assert len(queries) == expected_calls
    assert "private diagnostic" not in result["message"]
    if expected_calls == 3:
        assert result["ok"]
        assert result["added"] == 1
        assert conn.execute("SELECT pfc_primary FROM transactions").fetchone()[0] == "INCOME"
        assert queries[1] == {**queries[0], "strategy": ["longest"]}
        assert queries[2] == {**queries[1], "continuation_key": ["next"]}
    else:
        assert not result["ok"]


@pytest.mark.parametrize("currency", ["EUR", "XXX"])
def test_missing_and_multicurrency_balances(conn, monkeypatch, currency):
    from uuid import uuid4
    consent = session(str(uuid4()))
    consent["accounts"][0]["currency"] = currency
    eb.attach(conn, "Example Bank", "ES", consent)
    item, = eb.items(conn)
    def balance(kind, code, amount):
        return {"balance_type": kind, "balance_amount": {"currency": code, "amount": amount}}
    rows = [balance("CLBD", "EUR", "20"), balance("ITAV", "EUR", "17"), balance("CLBD", "GBP", "30")]
    monkeypatch.setattr(eb, "request", lambda *a, **kw: {"balances": rows, "transactions": []})
    result = eb.sync(conn, item)
    if currency == "XXX":
        assert result["partial"] and "Partial" in result["message"]
        assert not conn.execute("SELECT * FROM balance_snapshots").fetchall()
        assert conn.execute("SELECT current_balance FROM accounts").fetchone()[0] is None
        return
    assert not result["partial"]
    rows[:] = [balance("ITAV", "EUR", "0")]
    assert eb.sync(conn, item)["partial"]
    rows.clear()
    assert eb.sync(conn, item)["partial"]
    assert tuple(conn.execute("SELECT current_balance,available_balance FROM accounts").fetchone()) == (20, 0)
    assert tuple(conn.execute("SELECT current,available FROM balance_snapshots").fetchone()) == (20, 0)


def test_available_only_keeps_booked_date_and_history(conn, monkeypatch):
    from datetime import date
    from uuid import uuid4
    from hermes_finance import insights, portfolio

    consent = session(str(uuid4()))
    consent["accounts"][0].update(cash_account_type="LOAN", currency="USD")
    eb.attach(conn, "Example Bank", "ES", consent)
    item, = eb.items(conn)
    class Day(date):
        day_number = 1
        @classmethod
        def today(cls):
            return cls(2026, 1, cls.day_number)
    monkeypatch.setattr(eb, "date", Day)
    monkeypatch.setattr(db, "now", lambda: Day.today().isoformat() + "T12:00:00Z")
    rows = [{"balance_type": "CLBD", "balance_amount": {"currency": "USD", "amount": "-25"}}]
    monkeypatch.setattr(eb, "request", lambda *a, **kw: {"balances": rows, "transactions": []})
    assert not eb.sync(conn, item)["partial"]
    booked = db.now()
    Day.day_number = 2
    rows[:] = [{"balance_type": "ITAV", "balance_amount": {"currency": "USD", "amount": "9"}}]
    assert eb.sync(conn, item)["partial"]
    assert tuple(conn.execute("SELECT current_balance,available_balance,updated_at FROM accounts").fetchone()) == (25, 9, booked)
    worth = insights.net_worth(conn)
    assert worth["institutions"][0]["accounts"][0]["booked_as_of"] == booked
    assert worth["institutions"][0]["accounts"][0]["retained_booked"]
    assert worth["debts"] == 25
    assert [p["date"] for p in worth["history"]] == ["2026-01-01"]
    assert portfolio.debt(conn, Day.today())["loans"][0]["updated_at"] == booked
    rows.append({"balance_type": "CLBD", "balance_amount": {"currency": "USD", "amount": "-20"}})
    assert not eb.sync(conn, item)["partial"]
    assert insights.net_worth(conn)["institutions"][0]["accounts"][0]["booked_as_of"] == db.now()


@pytest.mark.parametrize("kind", ["CARD", "unrecognized"])
def test_ambiguous_credit_has_no_default_income(conn, monkeypatch, kind):
    from uuid import uuid4
    consent = session(str(uuid4()))
    consent["accounts"][0]["cash_account_type"] = kind
    eb.attach(conn, "Example Bank", "ES", consent)
    txn = {"entry_reference": "credit", "booking_date": "2026-03-05", "status": "BOOK",
           "credit_debit_indicator": "CRDT", "transaction_amount": {"currency": "EUR", "amount": "12"}}
    txn["remittance_information"] = ["Tax refund"]
    monkeypatch.setattr(eb, "request", lambda *a, **kw: {"balances": [], "transactions": [txn]})
    assert eb.sync(conn, eb.items(conn)[0])["added"] == 1
    assert conn.execute("SELECT pfc_primary FROM transactions").fetchone()[0] is None
    assert not conn.execute("SELECT * FROM classifications").fetchall()
    from hermes_finance import classify
    conn.execute("UPDATE transactions SET pfc_primary=?,pfc_detailed=?", classify.INCOME_HINT)
    classify.apply(conn)
    assert conn.execute("SELECT source FROM classifications").fetchone()[0] == "plaid"
    assert eb.sync(conn, eb.items(conn)[0])["added"] == 0
    assert not conn.execute("SELECT * FROM classifications").fetchall()
    classify.add_rule(conn, "name", "Tax refund", "Groceries")
    eb.sync(conn, eb.items(conn)[0])
    assert conn.execute("SELECT source FROM classifications").fetchone()[0] == "rule"
    conn.execute("UPDATE classifications SET source='user'")
    eb.sync(conn, eb.items(conn)[0])
    assert conn.execute("SELECT source FROM classifications").fetchone()[0] == "user"


@pytest.mark.parametrize("http_error", [False, True])
def test_decoder_failure_is_redacted(conn, monkeypatch, http_error):
    import io
    import jwt
    from unittest.mock import Mock
    from urllib.error import HTTPError
    from uuid import uuid4
    from hermes_finance import config

    from types import SimpleNamespace
    from hermes_finance import syncnow
    good_uid = str(uuid4())
    eb.attach(conn, "Example Bank", "ES", session(str(uuid4())))
    good = session(good_uid, "independent")
    good["aspsp"]["name"] = "Another Bank"
    eb.attach(conn, "Another Bank", "ES", good, new_connection=True)
    monkeypatch.setenv("HERMES_ENABLEBANKING", "on")
    monkeypatch.setattr(config, "hermes_credentials", lambda: True)
    monkeypatch.setattr(config, "hermes_value", lambda _: "fixture")
    monkeypatch.setattr(jwt, "encode", lambda *a, **kw: "fixture")
    class Opener:
        def open(self, req, timeout):
            if req.full_url.endswith("/balances"):
                return io.BytesIO(b'{"balances":[]}')
            if good_uid in req.full_url:
                return io.BytesIO(b'{"transactions":[]}')
            if http_error:
                raise HTTPError(req.full_url, 422, "", {}, io.BytesIO(b"fixture"))
            return io.BytesIO(b"fixture")
    monkeypatch.setattr(eb, "build_opener", lambda _: Opener())
    parse = eb.json.loads
    failure = Mock(side_effect=RecursionError("internal fixture detail"))
    def decode(raw):
        return failure() if raw == b"fixture" else parse(raw)
    monkeypatch.setattr(eb, "json", SimpleNamespace(loads=decode, dumps=eb.json.dumps))
    result = syncnow.run(conn, lambda: pytest.fail("Unexpected Plaid request"))
    assert not result["ok"] and result["synced"] == 1 and result["banks"] == 2
    assert "fixture" not in result["message"]
    failure.assert_called_once()


def test_balance_observations_across_consent(conn, monkeypatch):
    from datetime import date
    from uuid import uuid4
    from hermes_finance import reads, report, reports
    accounts = []
    for key, currency in (("local", "USD"), ("foreign", "EUR")):
        acct = session(str(uuid4()), key)["accounts"][0]
        acct.update(cash_account_type="CACC", product=key, currency=currency)
        accounts.append(acct)
    consent = dict(session(str(uuid4())), accounts=accounts)
    eb.attach(conn, "Example Bank", "ES", consent)
    item, = eb.items(conn)
    instant = "2026-01-01T12:00:00Z"
    monkeypatch.setattr(db, "now", lambda: instant)
    values = {"CLBD": "30", "ITAV": "20"}
    def fetch(path, **kwargs):
        acct = next(a for a in accounts if a["uid"] in path)
        return {"transactions": [], "balances": [
            {"balance_type": k, "balance_amount": {"currency": acct["currency"], "amount": v}}
            for k, v in values.items()]}
    monkeypatch.setattr(eb, "request", fetch)
    assert eb.sync(conn, item)["ok"]
    first = instant
    instant = "2026-01-02T12:00:00Z"
    values.clear()
    values["CLBD"] = "40"
    assert eb.sync(conn, item)["partial"]
    table = reports.forecast_accounts(conn)
    assert table["opening"] == 20 and table["other_currencies"][0]["available"] == 20
    assert reports._as_of(conn, table["accounts"][0]) == first[:10]
    assert table["accounts"][0]["retained_available"]
    opening = reports.forecast(conn, date(2026, 1, 2))["opening"]
    assert (opening["balance"], opening["as_of"], opening["stale"]) == (20, first[:10], True)
    eb.attach(conn, "Example Bank", "ES", dict(consent, accounts=accounts[1:]))
    instant = "2026-01-03T12:00:00Z"
    values.update(ITAV="50")
    assert eb.sync(conn, item)["partial"]
    worth = reads.networth(conn, date(2026, 1, 3))
    local = next(a for g in worth["groups"] for a in g["accounts"] if a["name"] == "local")
    assert local["stale"] and local["as_of"].startswith("2026-01-02") and worth["assets"] == 40
    assert not worth["other_currencies"][0]["stale"] and worth["other_currencies"][0]["balance"] == 40
    by_name = {a["name"]: a for a in report.status(conn)["items"][0]["accounts"]}
    assert by_name["local"]["retained_booked"] and by_name["local"]["retained_available"]
    assert by_name["foreign"]["available_as_of"] == instant and not by_name["foreign"]["retained_booked"]
    eb.attach(conn, "Example Bank", "ES", consent)
    instant = "2026-01-04T12:00:00Z"
    del values["CLBD"]
    assert eb.sync(conn, item)["partial"]
    local = reports.forecast_accounts(conn)["accounts"][0]
    assert reports._as_of(conn, local) == instant[:10] and not local["retained_available"]
    assert local["retained_booked"] and local["current"] == 40
    values["CLBD"] = "0"
    assert not eb.sync(conn, item)["partial"]
    assert not reports.forecast_accounts(conn)["accounts"][0]["retained_booked"]
    assert reads.networth(conn, date(2026, 1, 4))["assets"] == 0

    # New account has never supplied a balance in either currency.
    third = session(str(uuid4()), "never-observed")["accounts"][0]
    third.update(currency="GBP", product="missing", cash_account_type="CACC")
    eb.attach(conn, "Example Bank", "ES", dict(consent, accounts=accounts + [third]))
    missing = next(r for r in reads.networth(conn, date(2026, 1, 4))["other_currencies"] if r["currency"] == "GBP")
    assert missing["balance"] is None and missing["as_of"] is None
    assert next(r for r in reports.forecast_accounts(conn)["other_currencies"] if r["currency"] == "GBP")["available"] is None
    path = conn.execute("PRAGMA database_list").fetchone()[2]
    with db.connect_readonly(Path(path)) as reader:
        foreign = next(r for r in reads.networth(reader, date(2026, 1, 4))["other_currencies"] if r["currency"] == "EUR")
        assert foreign["stale"] and foreign["as_of"] == instant


def test_v29_balance_dates_upgrade_from_independent_snapshots(tmp_path):
    from uuid import uuid4
    path = tmp_path / "upgrade.db"
    conn = db.connect(path)
    eb.attach(conn, "Example Bank", "ES", session(str(uuid4())))
    aid = conn.execute("SELECT account_id FROM accounts").fetchone()[0]
    with conn:
        conn.execute("UPDATE accounts SET current_balance=0, available_balance=9")
        conn.executemany("INSERT INTO balance_snapshots(account_id,date,current,available,iso_currency) "
                         "VALUES(?,?,?,?,'EUR')", [(aid, "2025-06-01", 0, None), (aid, "2025-06-03", None, 9)])
        conn.execute("DROP TABLE ais_balance_state")
        conn.execute("PRAGMA user_version=29")
    conn.close()
    with db.connect(path) as migrated:
        assert db.ais_balance_state(migrated)[aid] == {
            "booked_as_of": "2025-06-01", "available_as_of": "2025-06-03",
            "retained_booked": True, "retained_available": True}
