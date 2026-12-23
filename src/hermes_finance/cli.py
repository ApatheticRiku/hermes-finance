"""`finance` command line."""

from __future__ import annotations

import argparse
import csv
import io
import json
import logging
import os
import sqlite3
import sys
from datetime import date
from pathlib import Path

from . import ai, api, classify, config, db, enablebanking, insights, logos, manual, photos, reads, redact, report, reports, simplefin, simplefin_sync, syncnow, usage, valuation, visibility
from .plaid import PlaidClient
from .sync import sync_all

log = logging.getLogger("hermes_finance")

EXPORT_COLUMNS = [
    "date", "name", "merchant_name", "amount", "spend", "iso_currency", "category", "category_source",
    "pending", "account_name", "account_mask", "institution_name", "pfc_primary", "pfc_detailed",
    "transaction_id",
]


def emit(text: str = "", stream=None) -> None:
    print(redact.scrub(text), file=stream or sys.stdout)


def emit_json(payload) -> None:
    emit(json.dumps(payload, indent=2, default=str))


def _client() -> PlaidClient:
    return PlaidClient(config.load_settings())


def _load_known_tokens(conn: sqlite3.Connection) -> None:
    for (tok,) in conn.execute("SELECT access_token FROM items"):
        redact.register(tok)


# --- commands ----------------------------------------------------------------------------------

def serve_access(args) -> tuple[list[str], list[str]]:
    """(public URLs, allowed users): the repeatable flags merged with their comma-separated env vars."""
    def merge(flags, env):
        return list(dict.fromkeys([*(flags or []), *config.env_list(env)]))
    return merge(args.public_url, "FINANCE_PUBLIC_URLS"), merge(args.allow_user, "FINANCE_ALLOWED_USERS")


def _serve_refused(problems: list[str]) -> int:
    for msg in problems:
        emit(f"error: {msg}", sys.stderr)
        log.error("finance serve refused to start: %s", msg)
    return 2


def cmd_serve(args) -> int:
    from . import access, auth
    from .web import App, make_server, parse_public_url

    public_urls, allowed_users = serve_access(args)
    try:
        for url in public_urls:
            parse_public_url(url)
    except ValueError as e:
        emit(f"error: {e}", sys.stderr)
        return 2
    path = config.db_path()
    if not access.is_loopback(args.host) and not path.exists():  # nothing is created for a start that can't happen
        acc = access.Access("local", access.DEFAULT_HEADER, set(), public_urls)
        return _serve_refused(access.startup_problems(acc, args.host, False))
    with db.connect(path) as conn:
        chosen = access.migrate(conn, public_urls, allowed_users)
        acc = access.load(conn, public_urls, allowed_users)
        login_ready = auth.configured(conn)
        problems = access.startup_problems(acc, args.host, login_ready)
        if problems:
            return _serve_refused(problems)
        _load_known_tokens(conn)
    try:
        _client()  # the keys are checked now; without any, the page opens on first-run setup
        keys = True
    except config.ConfigError:
        keys = False
    app = App(path, lambda: _client(), args.host, args.port, public_urls, allowed_users)
    server = make_server(app, args.host, args.port)
    emit(f"hermes-finance serving on http://{args.host}:{app.port}/  (Ctrl-C to stop)")
    if chosen:
        emit(f"access: set to {access.MODE_NAMES[chosen]} (the first start of this version; change it in Settings)")
    if acc.mode == "proxy" and acc.public_origins:
        peers = f"  peers: {', '.join(str(p) for p in acc.peers)}" if acc.peers else ""
        emit(f"behind your proxy login ({acc.header}): {', '.join(sorted(o + '/' for o in acc.public_origins))}  "
             f"allowed: {', '.join(access.mask(u) for u in sorted(acc.identities))}{peers}")
    elif acc.mode == "builtin":
        emit("built-in login: every page needs a sign-in" + ("" if login_ready else
             " (not set up yet: open the page on this computer to set it up)"))
    if not keys and config.hermes_credentials():
        emit("no Plaid keys yet: the keys come from Hermes here (hermes config set PLAID_CLIENT_ID and PLAID_SECRET)")
    elif not keys:
        emit(f"no Plaid keys yet: open http://127.0.0.1:{app.port}/ to set up (they're saved in "
             f"{config.secrets_file_path()})")
    sys.stdout.flush()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


def cmd_sync(args) -> int:
    try:
        client = _client()
    except config.ConfigError:
        client = None                     # SimpleFIN alone needs no Plaid keys
    conn = db.connect()
    _load_known_tokens(conn)
    # The same journal sweep the dashboard's Sync now runs (syncnow.begin -> link.sweep_journals): it repairs a
    # post-commit promotion a failed fsync left undone, including on a scheduled run. A sweep failure never fails
    # the sync (the journals are recovery copies; the database is authoritative).
    try:
        from . import link
        link.sweep_journals(conn)
    except OSError as e:
        log.warning("token journal sweep failed: %s", e)
    provider = None
    if args.item:
        row = conn.execute("SELECT provider FROM items WHERE item_id=?", (args.item,)).fetchone()
        if row is None:
            emit(f"unknown item {args.item}", sys.stderr)
            return 2
        provider = row[0]
    before = syncnow.balances(conn)
    results = sync_all(conn, client, args.item) if client is not None and provider in (None, "plaid") else []
    ais = [enablebanking.sync(conn, item) for item in enablebanking.items(conn, args.item)]
    for result in ais:
        emit(result["message"])
    sf = None
    if provider in (None, "simplefin"):
        if simplefin_sync.connected(conn):
            try:
                sf = simplefin_sync.sync(conn, "daily" if args.scheduled else "manual")
            except Exception as e:      # SimpleFIN never stops a Plaid sync
                log.exception("SimpleFIN sync failed")
                sf = {"ok": False, "connected": True, "state": "error",
                      "message": f"SimpleFIN sync failed ({type(e).__name__}). Nothing changed."}
    if not results and not ais and not (sf and sf.get("connected")):
        emit("No active Items to sync. Connect a bank with `finance serve`.")
        return 0
    if any(r.ok for r in results) and client is not None:
        # TASK-22e: a bank still drawn with initials is looked up again, once a day
        try:
            logos.refresh_institutions(conn, client, missing_only=True)
        except Exception as e:  # never fails the sync
            log.warning("bank logo retry failed: %s", e)
    try:   # the vendor logos the Add account chooser shows; no connection is needed for them
        logos.ensure_vendor_logos(conn, background=False)
    except Exception as e:  # never fails the sync
        log.warning("vendor logo retry failed: %s", e)
    labels = report.connection_labels(conn)
    fail = syncnow.failure(results, labels)
    if fail and fail["unreachable"] and not (sf and sf.get("connected") and sf.get("ok")):
        emit(syncnow.UNREACHABLE)
        return 1
    for r in results:
        emit(r.summary(labels.get(r.item_id)))
    if sf and sf.get("connected"):
        emit(simplefin_sync.summary_text(sf))
    total = len(results) + len(ais) + (1 if sf and sf.get("connected") else 0)
    ok = sum(r.ok for r in results) + sum(r["ok"] for r in ais) + (1 if sf and sf.get("connected") and sf.get("ok") else 0)
    emit(f"synced {ok}/{total} item(s)")
    c = syncnow.changes(before, syncnow.balances(conn), results, insights.excluded_accounts(conn),
                            db.display_currency(conn))
    if c["text"]:   # (none when no bank synced)
        emit(syncnow.summary_line(c))   # TASK-22: as the page's toast
    if fail:
        emit(" ".join(fail["lines"]))
    if sf and sf.get("connected") and not sf.get("ok"):
        if sf.get("message"):
            emit(sf["message"])
        return 1
    return 0 if ok == total else 1     # any failed item fails the run; a good SimpleFIN pass no longer hides it


def cmd_simplefin_status(args) -> int:
    with db.connect() as conn:
        st = simplefin_sync.status(conn)
    if args.json:
        emit_json(st)
        return 0
    state = st["state"]
    line = {"connected": "connected", "needs_confirm": "setup token received; confirm the account types",
            "needs_retry": "the access link is saved; the first fetch failed, try again",
            "needs_login": "needs a new login at Bridge", "subscription": "needs an active subscription",
            "quota": "request budget used up for today", "disconnected": "removed on this computer",
            "not_connected": "not connected"}.get(state, state)
    emit(f"SimpleFIN: {line}")
    if st["connected"]:
        emit(f"{st['banks']} bank(s) · {st['accounts']} account(s)")
    emit(f"requests today: {st['requests_today']}/{st['request_limit']} · manual syncs left: {st['manual_left']}"
         f" of {st['manual_limit']}")
    if st["coverage_start"] or st["as_of"]:
        emit(f"coverage: {st['coverage_start'] or 'unknown'} · balances as of {st['as_of'] or 'never'}")
    if st["duplicate_reviews"]:
        emit(f"{st['duplicate_reviews']} SimpleFIN/Plaid duplicate(s) need a source pick")
    emit(f"daily minute: {st['daily_minute']} (schedule the external daily job at that minute)")
    if st["message"]:
        emit(st["message"])
    for e in st["errors"]:
        if e.get("user"):
            emit(f"  {e.get('message')}")
    return 0


def _pairs(values, what) -> dict[str, str]:
    out = {}
    for value in values or []:
        key, sep, rest = str(value).partition("=")
        if not sep or not key or not rest:
            raise ValueError(f"--{what} expects KEY=VALUE")
        out[key] = rest
    return out


def cmd_simplefin_claim(args) -> int:
    with db.connect() as conn:
        try:
            got = simplefin_sync.claim(conn, args.token)
            types = _pairs(args.type, "type")
            skip = set(args.skip or [])
            if not types and not skip:
                emit("Claimed; the access link is saved. This token is spent, so finish the confirm in the app "
                     "(Settings \u2192 Connections \u2192 SimpleFIN \u2192 Finish setup), or pass the types next time:")
                for a in got["accounts"]:
                    emit(f"  {a['key']}  {a['name']}  looks like {a['guess']['type']}")
                return 2
            choices = {}
            for a in got["accounts"]:
                key = a["key"]
                if key in skip:
                    choices[key] = {"add": False}
                elif key in types:
                    choices[key] = {"type": types[key]}
                elif a.get("plaid"):
                    choices[key] = {"add": False}
                else:
                    emit(f"no type for {key} ({a['name']}): pass --type {key}=checking (or --skip {key})",
                         sys.stderr)
                    return 2
            out = simplefin_sync.confirm(conn, choices)
        except (simplefin_sync.SimpleFinRefused, simplefin.InvalidToken, ValueError) as e:
            emit(f"error: {e}", sys.stderr)
            return 2
        except simplefin.SimpleFinError as e:
            emit(f"error: {e}", sys.stderr)
            return 1
    if args.json:
        emit_json(out)
    else:
        emit(f"SimpleFIN connected: {out['banks']} bank(s) · {out['accounts']} account(s)")
        emit(f"requests today: {out['requests_today']}/{out['request_limit']} · coverage from "
             f"{out['coverage_start'] or 'unknown'}")
        if out["duplicate_reviews"]:
            emit(f"{out['duplicate_reviews']} SimpleFIN/Plaid duplicate(s) need a source pick in the app")
    return 0


def cmd_status(args) -> int:
    with db.connect() as conn:
        _load_known_tokens(conn)
        s = report.status(conn)
    if args.json:
        emit_json(s)
    else:
        emit(report.status_text(s))
    return 0


def cmd_query(args) -> int:
    try:
        conn = db.connect_readonly()
        cur = conn.execute(args.sql)
        rows = cur.fetchall()
    except (sqlite3.Error, FileNotFoundError) as e:
        hint = " (finance query is read-only: SELECT/introspection only)" if "not authorized" in str(e) else ""
        emit(f"error: {e}{hint}", sys.stderr)
        return 1
    columns = [d[0] for d in cur.description] if cur.description else []
    if args.json:
        emit_json([dict(zip(columns, r)) for r in rows])
    elif columns:
        emit(report.table(columns, rows))
    else:
        emit("(no result set)")
    return 0


def cmd_export(args) -> int:
    try:
        date.fromisoformat(args.since)
    except ValueError:
        emit("error: --since must be YYYY-MM-DD", sys.stderr)
        return 2
    with db.connect() as conn:
        rows = [dict(r) for r in conn.execute(
            f"SELECT {', '.join(EXPORT_COLUMNS)} FROM v_transactions WHERE date >= ? "
            "ORDER BY date, transaction_id", (args.since,))]
    if not args.csv:
        emit_json(rows)
        return 0
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=EXPORT_COLUMNS)
    writer.writeheader()
    writer.writerows(rows)
    if args.csv == "-":
        sys.stdout.write(buf.getvalue())
    else:
        with open(args.csv, "w", newline="") as f:
            f.write(buf.getvalue())
        emit(f"wrote {len(rows)} transactions to {args.csv}")
    return 0


def cmd_classify_apply(args) -> int:
    with db.connect() as conn:
        counts = classify.apply(conn)
    emit(f"classify-apply: {counts['rule']} set by rules, {counts['plaid']} set to Plaid defaults, "
         f"{counts['unchanged']} unchanged (ai/user rows are never touched)")
    return 0


def cmd_unclassified(args) -> int:
    with db.connect() as conn:
        rows = classify.unclassified(conn, args.limit, args.since)
        categories = [dict(r) for r in conn.execute(
            "SELECT name, is_income, is_transfer, monthly_cap FROM categories ORDER BY name")]
    if args.json:
        emit_json({"count": len(rows), "categories": categories, "transactions": rows})
    else:
        emit(report.table(["transaction_id", "date", "amount", "name", "merchant_name", "suggested_category",
                           "pfc_confidence"],
                          [[report.money(r[c], currency=r.get("iso_currency")) if c == "amount" else r[c]
                            for c in ("transaction_id", "date", "amount", "name", "merchant_name",
                                      "suggested_category", "pfc_confidence")] for r in rows], 40))
    return 0


def cmd_set_category(args) -> int:
    with db.connect() as conn:
        try:
            outcome = classify.set_category(conn, args.txn_id, args.category, args.source, args.confidence, args.note)
            if outcome == "kept-user":
                emit(f"{args.txn_id}: kept existing user classification (source={args.source} never overrides user)")
                return 1
            if outcome == "kept-user-rule":
                emit(f"{args.txn_id}: kept its user rule's category (source={args.source} never overrides a user rule)")
                return 1
            emit(f"{args.txn_id}: {args.category} (source={args.source})")
            if args.make_rule:
                saved = classify.rule_from_transaction(conn, args.txn_id, args.category, args.source)
                if saved.kept_user_rule:
                    emit(f"rule #{saved.id} is a user rule; kept it unchanged")
                    return 1
                counts = classify.apply(conn)
                emit(f"rule #{saved.id} saved; {_refiled(saved)}classify-apply: {counts['rule']} set by rules")
        except classify.ClassifyError as e:
            emit(f"error: {e}", sys.stderr)
            return 2
    return 0


def _refiled(saved: classify.RuleSaved) -> str:
    return f"{saved.refiled} re-filed to it; " if saved.refiled else ""


def cmd_add_rule(args) -> int:
    with db.connect() as conn:
        try:
            saved = classify.add_rule(conn, args.field, args.pattern, args.category,
                                      "regex" if args.regex else "exact", args.priority, args.created_from)
        except classify.ClassifyError as e:
            emit(f"error: {e}", sys.stderr)
            return 2
        if saved.kept_user_rule:
            emit(f"rule #{saved.id} is a user rule; kept it unchanged (only --created-from user can change it)")
            return 1
        counts = classify.apply(conn)
    emit(f"rule #{saved.id} saved; {_refiled(saved)}classify-apply: {counts['rule']} set by rules")
    return 0


def cmd_ai_queue(args) -> int:
    if args.max_groups < 1:
        emit("error: --max-groups must be at least 1", sys.stderr)
        return 2
    with db.connect() as conn:
        payload = ai.queue(conn, args.max_groups)
    emit(json.dumps(payload, separators=(",", ":")))
    return 0


def cmd_ai_apply(args) -> int:
    try:
        with open(args.file, encoding="utf-8") as f:
            payload = json.load(f)
    except OSError as e:
        emit(f"error: can't read {args.file}: {e.strerror}", sys.stderr)
        return 2
    except ValueError as e:
        emit(f"error: {args.file} is not valid JSON: {e}", sys.stderr)
        return 2
    with db.connect() as conn:
        try:
            summary = ai.apply_decisions(conn, payload, args.dry_run)
        except ai.AiError as e:
            emit(f"error: {e}", sys.stderr)
            return 2
        except Exception as e:
            log.debug("ai-apply failed", exc_info=True)
            emit(f"error: ai-apply failed and was rolled back, nothing changed ({type(e).__name__}: {e})", sys.stderr)
            return 1
    emit_json(summary)
    return 0


# --- manual accounts and loans ------------------------------------------------------------------

MANUAL_FLAGS = (  # (flag, field, type, help)
    ("--name", "name", str, "nickname (vehicles: defaults to 'YEAR MAKE MODEL')"),
    ("--institution", "institution", str, "bank / card company / institution / loan provider"),
    ("--subtype", "subtype", str, "bank: checking|savings|money_market|cd; investment: brokerage|401k|roth_ira|"
                                  "traditional_ira|hsa|crypto|other; loan: auto|student|personal|mortgage|bnpl|other; "
                                  "free text for other_asset / other_liability"),
    ("--balance", "balance", float, "current balance / value / amount remaining (always >= 0)"),
    ("--credit-limit", "credit_limit", float, "credit cards"),
    ("--interest-rate", "interest_rate", float, "APR in percent (loans, credit cards)"),
    ("--original-amount", "original_amount", float, "loans"),
    ("--monthly-payment", "monthly_payment", float, "loans"),
    ("--match-pattern", "match_pattern", str, "loans and credit cards: text in the bank transaction's name, e.g. "
                                              "'ACME AUTO LOAN'"),
    ("--vehicle-make", "vehicle_make", str, "vehicles"),
    ("--vehicle-model", "vehicle_model", str, "vehicles"),
    ("--vehicle-year", "vehicle_year", int, "vehicles"),
    ("--vin", "vin", str, "vehicles: 17-character VIN (check digit verified; decoded by NHTSA to fill year/make/model/"
                          "trim left out; with --mileage and --zip, Carfax values it)"),
    ("--vehicle-trim", "vehicle_trim", str, "vehicles"),
    ("--mileage", "mileage", int, "vehicles: odometer miles (for the estimate)"),
    ("--zip", "zip_code", str, "vehicles: ZIP code where the car is (for the estimate)"),
    ("--condition", "vehicle_condition", str, "vehicles: fair | good | excellent, what Carfax prices it in "
                                              "(carfax.com/value's own list; default good)"),
    ("--address", "address", str, "property: street, city, state and ZIP (Redfin values it)"),
    ("--loan", "linked_loan_id", int, "vehicles / property: the id of the manual loan it's financed by (its equity)"),
    ("--synced-loan", "linked_account_id", str, "vehicles / property: the account_id of the synced loan or mortgage it's "
                                                "financed by (its equity); takes the place of --loan, and the other way "
                                                "round"),
    ("--as-of", "balance_as_of", str, "YYYY-MM-DD the balance was true (default: today)"),
)
CLEARABLE = ("institution", "subtype", "credit_limit", "interest_rate", "original_amount", "monthly_payment",
             "match_pattern", "vehicle_make", "vehicle_model", "vehicle_year", "vin", "vehicle_trim", "mileage",
             "zip_code", "address", "vehicle_condition", "linked_loan_id", "linked_account_id")


def _manual_fields(args) -> dict:
    fields = {field: getattr(args, field) for _, field, _, _ in MANUAL_FLAGS if getattr(args, field) is not None}
    for field in getattr(args, "clear", None) or []:
        if field in fields:
            raise manual.ManualError(f"--clear {field} and a new value for it can't be combined", field)
        fields[field] = None
    return fields


def _manual_line(m: dict) -> str:
    cur = m.get("currency")
    extra = []
    if m["kind"] == "loan":
        extra.append(f"{m['paid_pct']:.0f}% paid off" if m["paid_pct"] is not None else "")
        po = m["payoff"]
        extra.append(f"payoff {po['payoff_month']} ({po['payments_left']} payments, {po['method']})"
                     if po["payoff_month"] else f"payoff: {po['method']}")
        if m["match_pattern"]:
            extra.append(f"matches {m['match_pattern']!r}")
    if m["kind"] == "credit_card" and m.get("approx"):
        extra.append(f"approx: last set {report.money(m['entered_balance'], currency=cur)} on {m['balance_as_of']}, "
                     f"minus {report.money(m['matched_total'], currency=cur)} in {m['matched_count']} matched payment(s)")
        if m["match_pattern"]:
            extra.append(f"matches {m['match_pattern']!r}")
        if m.get("nudge"):
            extra.append("update it from a statement")
    if m.get("valuation"):
        extra.append(_valuation_text(m))
    if m["stale"]:
        extra.append(f"STALE ({m['age_days']} days old)")
    if m["archived_at"]:
        extra.append("archived")
    sub = f" {m['subtype_label']}" if m.get("subtype_label") else ""
    return (f"#{m['id']:<3} {m['kind']:<15} {m['name']}{sub}  {report.money(m['signed'], currency=cur)}  "
            f"as of {m['balance_as_of']}"
            + "".join(f"  · {x}" for x in extra if x))


def _valuation_text(m: dict) -> str:
    """"Trade-in · Carfax · 2026-09-26" / "Your value (Carfax trade-in $X on DATE)" + what's missing, and the quiet
    note (Carfax's higher odometer)."""
    v = m["valuation"]
    est = v["estimate"]
    if v["source"] == "estimate":
        text = (f"{est['basis_label']} · {est['source_label']} · {est['date']}" if est
                else f"no estimate yet ({v['last_error']['message'] if v['last_error'] else v['refresh_note']})")
    else:
        text = "Your value" + (f" ({est['source_label']} {reads.BASIS_WORDS[est['basis']]} "
                               f"{report.money(est['value'], currency=m.get('currency'))} on {est['date']})"
                               if est else "")
    if v["mileage_nudge"]:
        text += "; update mileage for a better estimate"
    if v.get("odometer_hint"):
        text += f"; {v['odometer_hint']['message']} (finance manual edit {m['id']} --mileage N)"
    return text


def cmd_manual_list(args) -> int:
    with db.connect() as conn:
        s = manual.summary(conn, date.today(), include_archived=args.archived)
        cur = db.display_currency(conn)
        synced = manual.synced_loans(conn)
    if args.json:
        emit_json(s)
        return 0
    if not s["accounts"]:
        emit("No manual accounts. Add one with `finance manual add --kind ...` or the dashboard's Add account.")
        return 0
    for m in s["accounts"]:
        emit(_manual_line(m))
    emit(f"manual assets {report.money(s['assets'], currency=cur)}, liabilities {report.money(s['debts'], currency=cur)}, "
         f"net {report.money(s['net'], currency=cur)}")
    if synced and any(m["kind"] in manual.VALUE_KINDS for m in s["accounts"]):
        emit("synced loans a car or home can be linked to:")
        for x in synced:
            owed = "no balance" if x["balance"] is None else report.money(x["balance"], currency=x["currency"])
            emit(f"  {x['name']} ({x['institution']})  {owed}  --synced-loan {x['id']}")
    return 0


def _manual_write(fn, args, *call_args) -> int:
    with db.connect() as conn:
        try:
            m = fn(conn, *call_args, date.today())
        except manual.ManualError as e:
            emit(f"error: {e} (nothing was changed)", sys.stderr)
            return 2
    if getattr(args, "json", False):
        emit_json(m)
    else:
        emit(_manual_line(m))
        if m.get("decode_problem"):
            emit(f"  VIN: {m['decode_problem']}")
        elif m.get("decoded"):
            emit("  VIN decoded by NHTSA: " + " ".join(str(m["decoded"][k]) for k in valuation.DECODED if m["decoded"].get(k)))
        if m.get("estimate_result"):
            r = m["estimate_result"]
            emit(f"  estimate: {r['message']}" + ("" if r["ok"] or r["applied"] else " (the value stays as it was)"))
    return 0


def cmd_manual_add(args) -> int:
    try:
        fields = {"kind": args.kind, **_manual_fields(args)}
    except manual.ManualError as e:
        emit(f"error: {e} (nothing was changed)", sys.stderr)
        return 2
    return _manual_write(valuation.create, args, fields)


def cmd_manual_edit(args) -> int:
    try:
        fields = _manual_fields(args)
    except manual.ManualError as e:
        emit(f"error: {e} (nothing was changed)", sys.stderr)
        return 2
    if args.use_estimate:
        if fields:
            emit("error: --use-estimate takes no other field (a new value would be your value again)", sys.stderr)
            return 2
        return _manual_write(valuation.use_estimate, args, args.id)
    if not fields:
        emit("error: nothing to change (pass at least one field flag, --clear FIELD or --use-estimate)", sys.stderr)
        return 2
    return _manual_write(valuation.edit, args, args.id, fields)


def cmd_manual_archive(args) -> int:
    return _manual_write(manual.archive, args, args.id)


def _payment_line(p: dict, verb: str) -> str:
    cur, txn_cur = p.get("loan_currency"), p.get("txn_currency")
    if p.get("kind") == "credit_card":
        split = f"card payment, {report.money(p['principal'], currency=cur)} off the balance"
    elif p["apr_set"]:
        split = (f"interest {report.money(p['interest'], currency=cur)} + principal "
                 f"{report.money(p['principal'], currency=cur)}")
    else:
        split = (f"principal {report.money(p['principal'], currency=cur)} "
                 "(APR not set, whole payment counted as principal)")
    done = "  · PAID OFF" if p["paid_off"] else ""
    return (f"{verb} {p['transaction_id']}  {p['date']}  {p['name']}  "
            f"{report.money(p['amount'], currency=txn_cur)} -> "
            f"#{p['loan_id']} {p['loan']}: {split}; balance {report.money(p['balance_before'], currency=cur)} -> "
            f"{report.money(p['balance_after'], currency=cur)}{done}")


def cmd_match_payments(args) -> int:
    """match-payments (loan-match is its alias): loans and credit cards with a match pattern."""
    name = args.command
    with db.connect() as conn:
        if getattr(args, "suggest", False):
            out = manual.suggest_patterns(conn, _today())
            if args.json:
                emit_json(out)
                return 0
            for x in out["suggestions"]:
                shared = " (connected cards use this label too; their payments are never applied)" \
                    if x["shared_with_connected_cards"] else ""
                emit(f"#{x['card_id']} {x['card']}: {x['date']} {x['name']} "
                     f"{report.money(x['amount'], currency=x.get('currency'))} from "
                     f"{report.account_name(x['account_name'], x['account_mask']) or 'an account'}"
                     f"{' ••' + x['account_mask'] if x['account_mask'] else ''} pays no "
                     f"connected card{shared}. Suggested pattern: {x['pattern']!r} "
                     f"(finance manual edit {x['card_id']} --match-pattern {x['pattern']!r})")
            emit(f"{name} --suggest: {len(out['suggestions'])} line(s) for manual cards without a pattern "
                 f"(suggestions only, nothing saved)")
            return 0
        out = manual.match_payments(conn, dry_run=args.dry_run, today=_today())
    if args.json:
        emit_json(out)
        return 0
    verb = "would apply" if args.dry_run else "applied"
    for p in out["applied"]:
        emit(_payment_line(p, verb))
    for x in out["unapplied"]:
        emit(f"{'would take back' if args.dry_run else 'took back'} {x['transaction_id']} from #{x['loan_id']} "
             f"{x['loan']}: {x['reason']}")
    # A row the account policy keeps but stops counting is a state, not an event: it is still stored and counts again
    # the moment the source is back, so it never uses removal wording and never claims a take-back happened.
    for x in out.get("not_counted", []):
        emit(f"not counted: {x['transaction_id']} on #{x['loan_id']} {x['loan']}: {x['reason']}")
    for x in out["skipped"]:
        emit(f"skipped {x['transaction_id']} for #{x['loan_id']}: {x['reason']}")
    emit(f"{name}: {len(out['applied'])} payment(s) {verb}" + (" (dry run, nothing written)" if args.dry_run else ""))
    return 0


cmd_loan_match = cmd_match_payments


def cmd_loan_apply(args) -> int:
    with db.connect() as conn:
        try:
            p = manual.apply_payment(conn, args.txn_id, args.loan_id, args.source, dry_run=args.dry_run)
        except manual.ManualError as e:
            emit(f"error: {e} (nothing was changed)", sys.stderr)
            return 2
    emit(_payment_line(p, "would apply" if args.dry_run else "applied"))
    return 0


def cmd_loan_unapply(args) -> int:
    with db.connect() as conn:
        try:
            p = manual.unapply_payment(conn, args.txn_id, dry_run=args.dry_run)
        except manual.ManualError as e:
            emit(f"error: {e} (nothing was changed)", sys.stderr)
            return 2
    verb = "would unapply" if args.dry_run else "unapplied"
    emit(f"{verb} {p['transaction_id']} ({report.money(p['amount'], currency=p.get('txn_currency'))}) from "
         f"#{p['loan_id']} {p['loan']}: balance "
         f"{report.money(p['balance_before'], currency=p.get('loan_currency'))} -> "
         f"{report.money(p['balance_after'], currency=p.get('loan_currency'))}")
    return 0


# --- automatic valuation (TASK-12) -------------------------------------------------------------

def cmd_revalue(args) -> int:
    """Estimates for vehicles / properties: those due (30+ days since their last lookup), or --account N now (at most
    once a day). Every call goes through the call guard. Exit 1 when a lookup failed (non-fatal for the daily run)."""
    with db.connect() as conn:
        try:
            out = valuation.revalue(conn, _today(), args.account, args.dry_run)
        except manual.ManualError as e:
            emit(f"error: {e}", sys.stderr)
            return 2
        usage_now = usage.report(conn, _today())
    if args.json:
        emit_json({**out, "usage": usage_now})
        return 1 if out["failed"] else 0
    for x in out["results"]:
        emit(f"#{x['account_id']} {x['name']} ({x['provider']}): {x['action'].replace('_', ' ')}: {x['message']}"
             + ("" if x["action"] != "valued" or x.get("applied") else "; kept your value"))
    if not out["results"]:
        emit("No vehicles or properties to value.")
    used = ", ".join(f"{p['label']} {p['calls']}/{p['cap']}" for p in usage_now["providers"] if p["provider"] in valuation.SOURCES)
    emit(f"revalue: {out['valued']} valued, {out['failed']} failed" + (" (dry run: nothing called or counted)"
                                                                       if args.dry_run else "") + f"; calls this month: {used}")
    return 1 if out["failed"] else 0


def cmd_photos(args) -> int:
    """The car / property pictures (TASK-13b): fetch the ones due (never fetched; a try that found nothing 30+ days
    ago; one that failed yesterday), or --account N now (--force: again, even if it has one). Every call goes through
    the call guard. Exit 1 when a fetch failed."""
    today = _today()
    with db.connect() as conn:
        if args.account is not None:
            try:
                row = manual.get(conn, args.account)
            except manual.ManualError as e:
                emit(f"error: {e}", sys.stderr)
                return 2
            if row["kind"] not in manual.VALUE_KINDS:
                emit(f"error: #{row['id']} {row['name']} is a {row['kind'].replace('_', ' ')}: only vehicles and properties "
                     "have a picture", sys.stderr)
                return 2
            rows = [row]
        else:
            rows = conn.execute("SELECT * FROM manual_accounts WHERE kind IN ('vehicle', 'property') AND archived_at IS NULL "
                                "ORDER BY id").fetchall()
        out = []
        for row in rows:
            rec = photos.ensure(conn, row["id"], today, photos.images_dir(config.db_path()), force=args.force)
            view = photos.view(conn, manual.get(conn, row["id"], include_archived=True))
            out.append({"account_id": row["id"], "name": row["name"], "fetched": rec is not None,
                        "status": rec["status"] if rec else view["status"], "picture": view})
        usage_now = usage.report(conn, today)
    if args.json:
        emit_json({"today": today.isoformat(), "results": out, "usage": usage_now})
    else:
        for x in out:
            v = x["picture"]
            what = {"cutout": "a photo, cut out", "photo": "a photo", "map": "a map with a pin", "silhouette": "the drawn car",
                    "outline": "the drawn house"}[v["kind"]]
            head = "fetched" if x["fetched"] else "kept"
            emit(f"#{x['account_id']} {x['name']}: {head}: {x['status']}, shows {what}" + (f" ({v['credit']})" if v["credit"] else "")
                 + (f"; {v['note']}" if v["note"] and x["status"] != "ready" else ""))
        if not out:
            emit("No vehicles or properties.")
        used = ", ".join(f"{p['label']} {p['calls']}/{p['cap']}" for p in usage_now["providers"] if p["provider"] in ("commons", "osm", "redfin"))
        emit(f"photos: {sum(x['fetched'] for x in out)} fetched; calls this month: {used}")
    return 1 if any(x["status"] == "error" and x["fetched"] for x in out) else 0


def cmd_api_usage(args) -> int:
    if args.unblock:
        with db.connect() as conn:
            n = usage.unblock(conn, args.unblock)
        emit(f"{usage.LABELS[args.unblock]}: {'block lifted (the monthly cap still applies)' if n else 'was not blocked'}")
        return 0
    return _read(args, usage.report, usage.report_text)


# --- logos (TASK-10) ----------------------------------------------------------------------------

def _institution_line(r: dict) -> str:
    name = f"{r['name'] or r['institution_id']} ({r['institution_id']})"
    if r.get("error"):
        return f"{name}: error, kept what was cached ({r['error']})"
    what = {"plaid": "plaid logo", "site": "icon from the bank's site",
            "none": f"initials{' in ' + r['color'] if r.get('color') else ''}"}[r["source"]]
    return f"{name}: {what}" + (f"  ({r['note']})" if r.get("note") and r["source"] != "plaid" else "")


def _refresh_banks(conn) -> tuple[list[str], bool]:
    results = logos.refresh_institutions(conn, _client())
    if not results:
        return ["No connected banks."], True
    return [_institution_line(r) for r in results], all(not r.get("error") for r in results)


def cmd_refresh_institutions(args) -> int:
    """Look up every connected bank (free /institutions/get_by_id; never creates an Item) and cache its logo."""
    with db.connect() as conn:
        _load_known_tokens(conn)
        lines, ok = _refresh_banks(conn)
    for line in lines:
        emit(line)
    return 0 if ok else 1


def cmd_refresh_logos(args) -> int:
    """Bank logos (as refresh-institutions) plus the logos of held stocks, ETFs and funds not cached yet."""
    with db.connect() as conn:
        _load_known_tokens(conn)
        lines, ok = _refresh_banks(conn)
        sec = logos.refresh_security_logos(conn, force=args.force)
    for line in lines:
        emit(line)
    emit(f"holdings: {len(sec['found'])} logo(s) fetched{' (' + ', '.join(sec['found']) + ')' if sec['found'] else ''}"
         f"; {len(sec['missed'])} without one{' (' + ', '.join(sec['missed']) + ', letters instead)' if sec['missed'] else ''}"
         f"; {len(sec['cached'])} already cached")
    if sec["error"]:
        emit(f"holdings: stopped early, network trouble ({sec['error']}); run it again later")
    return 0 if ok and not sec["error"] else 1

# --- read-only answers for agents (reads.py) ------------------------------------------------------------

def _today() -> date:
    return date.today()  # tests pin this


def _read_conn() -> sqlite3.Connection:
    conn = db.connect_readonly()
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version < db.SCHEMA_VERSION:
        conn.close()
        raise sqlite3.DatabaseError(f"the database is at schema v{version}, these commands need "
                                    f"v{db.SCHEMA_VERSION}; run `finance sync` once to upgrade it")
    return conn


def _read(args, build, text) -> int:
    """Open the DB read-only, build the payload, print it as JSON or text. Bad arguments exit 2."""
    try:
        conn = _read_conn()
    except (FileNotFoundError, sqlite3.Error) as e:
        emit(f"error: {e}", sys.stderr)
        return 1
    try:
        payload = build(conn, _today())
    except reads.ReadError as e:
        emit(f"error: {e}", sys.stderr)
        return 2
    except sqlite3.Error as e:
        emit(f"error: {e}", sys.stderr)
        return 1
    finally:
        conn.close()
    if args.json:
        emit_json(payload)
    else:
        emit(text(payload))
    return 0


def _filters(args, conn, today, **kw) -> reads.Filters:
    return reads.parse_filters(conn, today, month=args.month, since=args.since, until=args.until,
                               category=args.category, merchant=args.merchant, account=args.account,
                               limit=args.limit, **kw)


def cmd_spend(args) -> int:
    return _read(args, lambda conn, today: reads.spend(conn, _filters(args, conn, today, spending=True), today,
                                                       args.by), reads.spend_text)


def cmd_budget_status(args) -> int:
    return _read(args, lambda conn, today: reads.budget_status(conn, reads.parse_month(args.month, today), today),
                 reads.budget_status_text)


def cmd_txns(args) -> int:
    return _read(args, lambda conn, today: reads.txns(conn, _filters(args, conn, today, default_period="all"), today,
                                                      args.search, args.flagged, args.uncategorized, args.tag,
                                                      args.group, args.sort),
                 reads.txns_text)


def cmd_networth(args) -> int:
    return _read(args, lambda conn, today: reads.networth(conn, today, args.history, args.custom, args.cash_only),
                 reads.networth_text)


def cmd_networth_custom(args) -> int:
    """List, or change, the accounts the Custom net worth leaves out (the `networth_excluded` setting the dashboard's
    Edit sheet saves). An id that isn't a current account is an error (exit 2) and nothing is saved."""
    exclude, include = args.exclude or [], args.include or []
    conn = db.connect()
    try:
        before = insights.networth_excluded(conn)
        known = [a["id"] for a in insights.networth_accounts(conn)]
        bad = [x for x in exclude + include if x not in known]
        if bad:
            emit(f"error: not a current account: {', '.join(map(repr, bad))} (use the ids `finance networth-custom --list` "
                 "shows, the nw_id of `finance networth --json`)", sys.stderr)
            return 2
        both = sorted(set(exclude) & set(include))
        if both:
            emit(f"error: both --exclude and --include: {', '.join(map(repr, both))}", sys.stderr)
            return 2
        changed = None
        if args.reset or args.preset or exclude or include:
            new = [] if args.reset else insights.cash_preset(conn) if args.preset else list(before)
            new = [x for x in new + [x for x in exclude if x not in new] if x not in include]
            saved, _ = insights.save_networth_excluded(conn, new)
            changed = set(saved) != {x for x in before if x in known}
        payload = reads.networth_custom(conn, _today(), changed)
    finally:
        conn.close()
    if args.json:
        emit_json(payload)
    else:
        emit(reads.networth_custom_text(payload))
    return 0


def _policy_args(values) -> list[str]:
    """Flatten repeatable --exclude / --include flags (each takes one or more ids)."""
    out: list[str] = []
    for value in values or []:
        for x in value if isinstance(value, list) else [value]:
            if x and x not in out:
                out.append(x)
    return out


def _policy_import(path: str) -> list[str]:
    """Read an import file: a JSON list of ids, or {"excluded_accounts": [...]}. Raises ValueError on anything else."""
    try:
        data = json.loads(Path(path).read_text())
    except OSError as e:
        raise ValueError(f"can't read {path}: {e.strerror or e}") from None
    if isinstance(data, dict):
        if "excluded_accounts" not in data:
            raise ValueError('the object needs an "excluded_accounts" list')
        data = data["excluded_accounts"]
    if not isinstance(data, list) or not all(isinstance(x, str) and x.strip() for x in data):
        raise ValueError("the file must hold a JSON list of non-empty account ids")
    return data


def cmd_account_policy(args) -> int:
    """List, or change, the accounts left out of every read (the `excluded_accounts` setting).
    Malformed input exits 2 and saves nothing; an id that isn't a current account is still saved (reported unresolved)."""
    exclude, include = _policy_args(args.exclude), _policy_args(args.include)
    both = sorted(set(exclude) & set(include))
    if both:
        emit(f"error: both --exclude and --include: {', '.join(map(repr, both))}", sys.stderr)
        return 2
    imported: list[str] | None = None
    if args.import_file:
        try:
            imported = _policy_import(args.import_file)
        except ValueError as e:
            emit(f"error: {e}", sys.stderr)
            return 2
    conn = db.connect()
    try:
        changed = bool(args.clear or args.import_file or exclude or include)
        if changed:
            if args.clear or imported is not None:
                insights.save_excluded_accounts(conn, imported or [])
            visibility.change(conn, hide=exclude, unhide=include)
        saved = insights.excluded_accounts(conn)
        pol = insights.account_policy_status(conn)
        kept = [x for x in saved if visibility.state(conn).get(x) == "duplicate"] if args.clear or include else []
    finally:
        conn.close()
    if kept:   # said on stderr: the output keeps its shape
        emit(f"note: {len(kept)} duplicate SimpleFIN account{'s stay' if len(kept) != 1 else ' stays'} left out; choose which "
             "copy counts on the Accounts page", sys.stderr)
    payload = {"excluded_accounts": saved, "unresolved": pol["unresolved"], "count": len(saved),
               "resolved_count": pol["resolved_count"], "coverage": pol["coverage"]}
    if args.json:
        emit_json(payload)
        return 0
    if not saved:
        if pol["coverage"] == "invalid":
            emit("Account policy: the saved setting is invalid; no account ids apply.")
        else:
            emit("Account policy: nothing excluded; every account counts.")
        return 0
    emit(f"Account policy: {len(saved)} excluded, {len(pol['unresolved'])} unresolved ({pol['coverage']})")
    for a in pol["accounts"]:
        emit(f"  {report.account_name(a['name'], a['mask']) or '?'} ••{a['mask'] or '----'}  "
             f"{a['institution'] or '?'}  ({a['kind']})")
    for x in pol["unresolved"]:
        emit(f"  unresolved: {x}")
    return 0


def cmd_accounts(args) -> int:
    """`finance accounts`: which accounts count, and how many don't (finance_account_visibility's answer)."""
    return _read(args, lambda conn, today: visibility.agent_payload(conn), visibility.summary_text)


def cmd_accounts_visibility(args) -> int:
    return _read(args, lambda conn, today: visibility.payload(conn), visibility.text)


def _accounts_change(args, hide: bool) -> int:
    """finance accounts hide / unhide: all of the accounts named, or none (exit 2)."""
    conn = db.connect()
    try:
        found = [visibility.resolve(conn, x) for x in args.account]
        stuck = [a for a in found if a["state"] == "duplicate"]
        if stuck:
            raise visibility.VisibilityError(f"{stuck[0]['name'] or stuck[0]['id']} is a duplicate copy that already doesn't "
                                             "count; choose which copy counts on the Accounts page")
        ids = [a["id"] for a in found]
        changed = visibility.change(conn, hide=ids if hide else (), unhide=() if hide else ids)
        payload = {"changed": changed, **visibility.payload(conn)}
    except visibility.VisibilityError as e:
        emit(f"error: {e}", sys.stderr)
        return 2
    finally:
        conn.close()
    if args.json:
        emit_json(payload)
    else:
        emit(("Saved. " if changed else "Nothing to change. ") + visibility.text(payload))
    return 0


def cmd_accounts_hide(args) -> int:
    return _accounts_change(args, True)


def cmd_accounts_unhide(args) -> int:
    return _accounts_change(args, False)


def cmd_bills(args) -> int:
    return _read(args, lambda conn, today: reads.bills(
        conn, today, reads.parse_days(args.next, "--next", 0, reads.MAX_NEXT_DAYS, bare=True)), reads.bills_text)


def _bill_write(args, action: str, **kw) -> int:
    """TASK-21: finance bills track / untrack, through the same plan and apply as the dashboard's Track as a bill sheet and
    the finance_track_bill tool. A request that can't be done exits 2 and changes nothing."""
    from . import bills
    conn = db.connect()
    try:
        cur = db.display_currency(conn)
        p = bills.plan(conn, _today(), action, merchant=args.merchant, **kw)
        out = bills.apply(conn, p, _today())
    except bills.BillError as e:
        emit(f"error: {e}", sys.stderr)
        return 2
    finally:
        conn.close()
    if args.json:
        emit_json(out)
        return 0
    emit(("Saved. " if action != "stop" else "Stopped. ") + out["summary"])
    b = out["bill"]
    if b:
        acct = reads.account_label(b["last_account"]["name"], b["last_account"]["mask"]) if b["last_account"] else "-"
        emit(f"{b['merchant']}: {b['cadence_label']}, next expected {b['next_expected']}, "
             f"{reads.bill_amount_text(b, cur)}, "
             f"last paid {b['last_date']} {report.money(b['last_amount'], currency=cur)} from {acct}"
             + (f"; that charge is {b['outlier']} than usual" if b["outlier"] else ""))
    return 0


def cmd_bills_track(args) -> int:
    kw = {"every": args.every, "varies": args.varies}
    if args.usually is not None:
        kw["usually"] = args.usually
    return _bill_write(args, "track", **kw)


def cmd_bills_untrack(args) -> int:
    return _bill_write(args, "stop")


def cmd_loans(args) -> int:
    return _read(args, reads.loans, reads.loans_text)


def cmd_holdings(args) -> int:
    return _read(args, reads.holdings, reads.holdings_text)


def cmd_cashflow(args) -> int:
    return _read(args, lambda conn, today: reads.cashflow(conn, today, args.months), reads.cashflow_text)


def cmd_reports_spending(args) -> int:
    return _read(args, lambda conn, today: reads.spending_report(
        conn, reads.parse_period(today, args.month, args.since, args.until), today), reads.spending_report_text)


def cmd_reports_cashflow(args) -> int:
    return _read(args, lambda conn, today: reads.cashflow_report(
        conn, reads.parse_period(today, args.month, args.since, args.until), today), reads.cashflow_report_text)


def cmd_reports_forecast(args) -> int:
    return _read(args, lambda conn, today: reads.forecast_report(conn, today, args.days),
                 reads.forecast_report_text)


# --- wiring ------------------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="finance", description="Plaid -> local SQLite budgeting pipeline")
    p.add_argument("-v", "--verbose", action="store_true", help="log progress to stderr")
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("serve", help="local budgeting dashboard; connect / reconnect banks")
    s.add_argument("--port", type=int, default=8765)
    s.add_argument("--host", default="127.0.0.1",
                   help="loopback unless the built-in login is set up; use tailscale serve for other devices")
    s.add_argument("--public-url", action="append", metavar="URL",
                   help="URL tailscale serve exposes, e.g. https://host.tailnet.ts.net:8765 (repeatable; "
                        "also FINANCE_PUBLIC_URLS, comma-separated)")
    s.add_argument("--allow-user", action="append", metavar="LOGIN",
                   help="Tailscale login (or your proxy's identity) allowed on public URLs (repeatable; also "
                        "FINANCE_ALLOWED_USERS; the first start saves them: Settings -> Access & security)")
    s.set_defaults(func=cmd_serve)

    s = sub.add_parser("sync", help="pull transactions, balances, liabilities, holdings (Plaid and SimpleFIN)")
    s.add_argument("--item", help="only this item_id")
    s.add_argument("--scheduled", action="store_true",
                   help="the daily job's run: SimpleFIN's daily request, not one of the six manual syncs")
    s.set_defaults(func=cmd_sync)

    s = sub.add_parser("status", help="items, accounts, balances, errors, slots used")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_status)

    eb = sub.add_parser("enablebanking", help="European read-only bank connections")
    ebsub = eb.add_subparsers(dest="enablebanking_command", required=True)
    connect = ebsub.add_parser("connect", help="Authorize or renew personal account access")
    connect.add_argument("--country", required=True, type=str.upper, help="Two-letter country code")
    connect.add_argument("--bank", required=True, help="Exact institution name in the Enable Banking directory")
    intent = connect.add_mutually_exclusive_group()
    intent.add_argument("--renew", metavar="ITEM_ID", help="Require a primary account match with this existing connection")
    intent.add_argument("--new-connection", action="store_true", help="Add an independent bank with no shared accounts")
    connect.set_defaults(func=enablebanking.connect_command)

    s = sub.add_parser("simplefin", help="SimpleFIN Bridge: connection status, or claim a setup token")
    ssub = s.add_subparsers(dest="simplefin_command", required=True)
    st = ssub.add_parser("status", help="connection state, requests today, coverage, duplicates")
    st.add_argument("--json", action="store_true")
    st.set_defaults(func=cmd_simplefin_status)
    cl = ssub.add_parser("claim", help="claim a setup token and confirm account types (writes)")
    cl.add_argument("token", help="the one-time setup token from SimpleFIN Bridge")
    cl.add_argument("--type", action="append", metavar="KEY=TYPE",
                    help="KEY=<checking|savings|credit|loan|investment> for each account to add (repeatable)")
    cl.add_argument("--skip", action="append", metavar="KEY", help="don't add this account (repeatable)")
    cl.add_argument("--json", action="store_true")
    cl.set_defaults(func=cmd_simplefin_claim)

    s = sub.add_parser("query", help="read-only SQL against the database")
    s.add_argument("sql")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_query)

    s = sub.add_parser("export", help="export transactions (JSON to stdout, or CSV)")
    s.add_argument("--since", required=True, help="YYYY-MM-DD")
    s.add_argument("--csv", metavar="PATH", help="write CSV to PATH ('-' for stdout)")
    s.set_defaults(func=cmd_export)

    s = sub.add_parser("classify-apply", help="apply rules, then Plaid-mapped defaults (deterministic)")
    s.set_defaults(func=cmd_classify_apply)

    s = sub.add_parser("unclassified", help="transactions still needing an AI/human decision")
    s.add_argument("--limit", type=int, default=50)
    s.add_argument("--since", help="YYYY-MM-DD")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_unclassified)

    s = sub.add_parser("set-category", help="classify one transaction (ai or user)")
    s.add_argument("txn_id")
    s.add_argument("category", help="category name (case-insensitive) or id")
    s.add_argument("--source", choices=["ai", "user"], default="user")
    s.add_argument("--confidence", type=float)
    s.add_argument("--note")
    s.add_argument("--make-rule", action="store_true",
                   help="also create an exact rule on this merchant_name (or name) and apply it")
    s.set_defaults(func=cmd_set_category)

    s = sub.add_parser("add-rule", help="create/update a merchant/name rule and apply it")
    s.add_argument("--field", choices=["merchant_name", "name"], default="merchant_name")
    s.add_argument("--pattern", required=True)
    s.add_argument("--category", required=True)
    s.add_argument("--regex", action="store_true", help="pattern is a regex (case-insensitive search)")
    s.add_argument("--priority", type=int, help="higher wins (default: 200 for user rules, 100 otherwise)")
    s.add_argument("--created-from", default="user",
                   help="user (default: re-files matching rows, ai guesses included) | ai | <free text>")
    s.set_defaults(func=cmd_add_rule)

    s = sub.add_parser("ai-queue", help="save a run of transactions needing an AI look, by merchant; print its JSON")
    s.add_argument("--max-groups", type=int, default=ai.MAX_GROUPS, metavar="N",
                   help=f"at most N merchant groups, oldest first (default {ai.MAX_GROUPS})")
    s.set_defaults(func=cmd_ai_queue)

    s = sub.add_parser("ai-apply", help="apply the AI's decisions for an ai-queue run (validated, atomic, once)")
    s.add_argument("file", metavar="FILE", help='decisions JSON: {"run_id": ..., "decisions": [...]}')
    s.add_argument("--dry-run", action="store_true", help="compute the full outcome, then roll it all back")
    s.set_defaults(func=cmd_ai_apply)

    m = sub.add_parser("manual", help="accounts Plaid can't see: list / add / edit / archive")
    msub = m.add_subparsers(dest="manual_command", required=True)
    s = msub.add_parser("list", help="active manual accounts (and totals)")
    s.add_argument("--json", action="store_true")
    s.add_argument("--archived", action="store_true", help="include archived ones")
    s.set_defaults(func=cmd_manual_list)
    s = msub.add_parser("add", help="add a manual account")
    s.add_argument("--kind", required=True, choices=manual.KINDS)
    for flag, field, typ, help_ in MANUAL_FLAGS:
        s.add_argument(flag, dest=field, type=typ, help=help_)
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_manual_add)
    s = msub.add_parser("edit", help="change fields of a manual account (a new --balance is true as of --as-of / today)")
    s.add_argument("id", type=int)
    for flag, field, typ, help_ in MANUAL_FLAGS:
        s.add_argument(flag, dest=field, type=typ, help=help_)
    s.add_argument("--clear", action="append", choices=CLEARABLE, metavar="FIELD",
                   help=f"unset an optional field (repeatable): {', '.join(CLEARABLE)}")
    s.add_argument("--use-estimate", action="store_true",
                   help="vehicles / property: follow the estimate again instead of your value")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_manual_edit)
    s = msub.add_parser("archive", help="hide a manual account from every total (kept, never deleted)")
    s.add_argument("id", type=int)
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_manual_archive)

    s = sub.add_parser("networth-custom", help="list or change which accounts the Custom net worth counts",
                       description="List or change which accounts the Custom net worth counts.",
                       epilog=NETWORTH_CUSTOM_EPILOG, formatter_class=argparse.RawDescriptionHelpFormatter)
    s.add_argument("--exclude", nargs="+", metavar="ID", help="leave these accounts out")
    s.add_argument("--include", nargs="+", metavar="ID", help="count these accounts again")
    base = s.add_mutually_exclusive_group()
    base.add_argument("--reset", action="store_true", help="count every account (the sheet's \"Everything\")")
    base.add_argument("--preset", choices=["cash-and-debts"], help="start again from a preset (see below)")
    s.add_argument("--list", action="store_true", help="every account with its id and whether Custom counts it (the default)")
    s.add_argument("--json", action="store_true", help="print the JSON described below")
    s.set_defaults(func=cmd_networth_custom)

    s = sub.add_parser("accounts", help="which accounts count in totals; hide one everywhere, or count it again",
                       description="Which accounts count. A hidden account leaves every total, report and agent answer. It "
                                   "keeps syncing and nothing is deleted. Without a command: the accounts that count, and "
                                   "how many don't.",
                       epilog="ACCOUNT is an account's last digits, its name, part of its name, or its id. Custom net "
                              "worth has its own selection (`finance networth-custom`).")
    s.add_argument("--json", action="store_true", help="print the JSON described below")
    s.set_defaults(func=cmd_accounts)
    acc = s.add_subparsers(dest="accounts_command", metavar="COMMAND")
    v = acc.add_parser("visibility", help="every account: counted, hidden everywhere, or a duplicate copy",
                       description="Every current account with its id and whether it counts (read-only).")
    v.add_argument("--json", action="store_true", help="print JSON")
    v.set_defaults(func=cmd_accounts_visibility)
    for name, func, help_ in (("hide", cmd_accounts_hide, "leave accounts out of every total, report and agent answer"),
                              ("unhide", cmd_accounts_unhide, "count hidden accounts again")):
        v = acc.add_parser(name, help=help_, description=help_[0].upper() + help_[1:] + ".")
        v.add_argument("account", nargs="+", metavar="ACCOUNT", help="last digits, a name, part of one, or an id")
        v.add_argument("--json", action="store_true", help="print the result as JSON")
        v.set_defaults(func=func)

    s = sub.add_parser("account-policy", help="list or change the accounts left out of every read",
                       description="List or change the account policy: the accounts left out of spending, holdings, "
                                   "net worth and every other read. Stored separately from Custom net worth's selection.",
                       epilog="This is the list `finance accounts hide` changes. A SimpleFIN duplicate is listed too, but only "
                              "your answer on the Accounts page can count it again.\n"
                              "An id is a Plaid account_id, or manual:<id>. An id that is not a current account is kept "
                              "(a bank can be temporarily removed) and reported as unresolved.",
                       formatter_class=argparse.RawDescriptionHelpFormatter)
    s.add_argument("--exclude", action="append", nargs="+", metavar="ID", help="leave these accounts out (repeatable)")
    s.add_argument("--include", action="append", nargs="+", metavar="ID", help="count these accounts again (repeatable)")
    s.add_argument("--import", dest="import_file", metavar="FILE",
                   help='load a JSON list of ids, or {"excluded_accounts": [...]} (replaces the saved list)')
    s.add_argument("--clear", action="store_true", help="count every account (empty the policy)")
    s.add_argument("--list", action="store_true", help="show the saved policy and whether each id resolves (the default)")
    s.add_argument("--json", action="store_true", help="print the saved ids, the unresolved ids and the count")
    s.set_defaults(func=cmd_account_policy)

    for name, help_ in (("match-payments", "apply new bank payments to loans and credit cards by their match pattern "
                                           "(source auto; never a connected card's payment)"),
                        ("loan-match", "alias of match-payments")):
        s = sub.add_parser(name, help=help_)
        s.add_argument("--dry-run", action="store_true", help="show what would be applied; write nothing")
        s.add_argument("--suggest", action="store_true",
                       help="list unpaired card-payment lines that mention a manual card without a pattern, with the "
                            "pattern to use (nothing is saved)")
        s.add_argument("--json", action="store_true")
        s.set_defaults(func=cmd_match_payments)

    s = sub.add_parser("loan-apply", help="apply one bank transaction to a loan (e.g. a payment the pattern misses)")
    s.add_argument("txn_id")
    s.add_argument("loan_id", type=int)
    s.add_argument("--source", choices=["ai", "user"], default="user")
    s.add_argument("--dry-run", action="store_true")
    s.set_defaults(func=cmd_loan_apply)

    s = sub.add_parser("loan-unapply", help="take a transaction back off its loan (restores the balance)")
    s.add_argument("txn_id")
    s.add_argument("--dry-run", action="store_true")
    s.set_defaults(func=cmd_loan_unapply)

    s = sub.add_parser("revalue", help="estimate vehicle and property values (Carfax for cars, Redfin for homes, "
                                       "within their caps): the ones due for their monthly lookup, or --account N now")
    s.add_argument("--account", type=int, metavar="N", help="this manual account now (at most once a day)")
    s.add_argument("--dry-run", action="store_true", help="show what would be looked up; call and count nothing")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_revalue)

    s = sub.add_parser("photos", help="fetch the car / property pictures that are due (Wikimedia Commons, Redfin, "
                                      "OpenStreetMap; within their caps), or --account N now")
    s.add_argument("--account", type=int, metavar="N", help="this vehicle / property")
    s.add_argument("--force", action="store_true", help="fetch again even if it has a picture (or was tried lately)")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_photos)

    s = sub.add_parser("api-usage", help="valuation / photo calls this month: used / cap per provider")
    s.add_argument("--json", action="store_true")
    s.add_argument("--unblock", choices=usage.PROVIDERS, metavar="PROVIDER",
                   help="lift a provider's block by hand (the monthly cap still applies)")
    s.set_defaults(func=cmd_api_usage)

    s = sub.add_parser("refresh-institutions",
                       help="cache each connected bank's logo and colour (free Plaid lookup, else the bank's site icon)")
    s.set_defaults(func=cmd_refresh_institutions)

    s = sub.add_parser("refresh-logos", help="refresh-institutions, plus logos for held stocks, ETFs and funds")
    s.add_argument("--force", action="store_true", help="fetch holding logos again, cached ones and misses too")
    s.set_defaults(func=cmd_refresh_logos)

    _add_read_commands(sub)
    _add_mcp_command(sub)
    _add_settings_commands(sub)
    _add_task19_commands(sub)
    _add_categories_commands(sub)   # v23
    _add_rules_commands(sub)   # TASK-24
    return p


READ_NOTE = ("Read-only (the database is opened read-only; never calls Plaid). Same numbers as the dashboard. "
             "Money is signed as in the app: spend and money out positive, refunds and income negative. "
             "Dates are local. Bad arguments exit 2.")
SPEND_EPILOG = """Spending = every category except Income and Transfers (the dashboard's rule); refunds net against their
category. No period: this month. The comparison: a month is compared with the month before up to the same day
while it is the current month (as on the Overview), else with the whole month before; a date range with the
same number of days just before it; an open-ended range (only --until) with nothing.

JSON: {today, period: {kind: month|range, month, start, end, days},
        filters: {category, merchant, account: {query, matched: [{account_id, name, mask, type, institution}]}},
        total, count, pending: {total, count},
        previous: {kind, month, start, end, days, total, count} | null, change: {amount, pct} | null,
        by, groups: [{key, label, total, count, share, previous}], group_count}
  groups are sorted by total (months: oldest first) and cut to --limit; group_count is how many there were.
  key: category name | merchant key (lowercase) | YYYY-MM | account_id. share: % of total. previous: the same
  key's total in the previous period (null for --by month)."""
BUDGET_EPILOG = """Each cap: the Budgets page's cap, spent, its recurring bills still due this month (due), % used (spent /
cap) and status from spent + due (ok, warn = at or above 80%, over = at or above 100%). left = cap - spent - due
(negative when over). projection = the Overview's pace projection for that category alone: spend so far + its
non-fixed spend at its daily pace for the days left + its recurring bills still due this month (Rent & Utilities,
Subscriptions and recurring bills aren't extrapolated).

JSON: {today, month, is_current, days_in_month, days_left,
       caps: [{category, cap, spent, due, bills_due, left, pct, status, count, days_left, projection,
               projection_status, last_month, avg3, counted?, in_group_budget?}],
       groups: [{group, budget, spent, due, bills_due, left, pct, status, count, days_left, projection,
                 projection_status, categories, caps: [{category, cap}], caps_total, over_note}],
       group_rest: [{group, categories, spent, due}],
       totals: {budgeted, spent, due, left, per_day, count, over, warn, under, under_count, over_amount,
                bills_due: [{merchant, amount, next_expected, category}]},
       uncapped: {spent, count, categories: [{category, spent, count}]},
       spending: {total, projection, daily_pace, bills_due_total, prev_month_total}}
  groups are the group budgets (a budget on a whole category group, e.g. Food): spent is every category in the
  group, and the group counts once in the totals. A cap inside a budgeted group is still listed, with
  counted: false and in_group_budget: <group>, and isn't counted again; its category isn't in uncapped either.
  over_note is the caps' sum when they add up to more than the group budget, else null.
  group_rest: a group with caps but no group budget counts all its spending: its uncapped categories' spent and
  due (categories: the ones with any) are in the totals, so they aren't in uncapped. That rest uses up the group's
  free cap room first (under); what's past it is over_amount, and a group it alone pushes over adds 1 to over.
  caps are sorted by % used, highest first. totals.spent is spend in the counted budgets. totals.left is the net,
  budgeted - spent - due: an overspent cap counts against it, so it is negative when the month is over budget
  (the Overview's "Left to spend"). It splits into under (still free in the under_count caps not used up) minus
  over_amount (how far the `over` caps are past theirs). per_day is max(left, 0) over the days left (0 once it's
  used up, null for a past month). due is only this month's (a past month has none). spending.* is all spending
  this month (the Overview's pace card)."""
TXNS_EPILOG = """No period: all history. Newest first; within a day the biggest amount first, then the latest
authorized, then by id (the Transactions page's order).
  --search TEXT     part of the name, merchant, category, account, bank, AI note, your note or a tag, or the
                    amount (e.g. 465.10)
  --tag NAME        only rows with this tag; repeat it for any of several
  --group NAME      only rows in a category of this group (Food, Bills, ...); a split purchase by any of its lines
  --sort ORDER      date_desc (default), date_asc, amount_desc, amount_asc, merchant_asc, merchant_desc,
                    category_asc, category_desc, account_asc, account_desc (amount: Plaid sign, money out first)
  --flagged         flagged by the AI and not decided by you since
  --uncategorized   under Other and nobody decided it (not confirmed or changed by the AI, not filed there
                    by you or your rule), or with no category at all

JSON: {today, period, filters: {category, merchant, account, search, flagged, uncategorized, tag?, group?, sort},
        total, count, limit, counts: {all, review, spend, income, transfers},
        rows: [{transaction_id, date, name, merchant, merchant_name, amount, category, category_source, account,
                account_name, account_mask, institution_name, pending, ai_flagged, review, ai_note, is_income,
                is_transfer, split: [{category, amount}] | null, note, tags}]}
  total = rows matching; counts = those rows by kind. category_source: user | rule | ai | plaid | default. split: the
  lines of a split purchase (spending totals count each line under its own category); --category matches a split
  purchase by any of its lines."""
NETWORTH_EPILOG = """Assets minus debts from current balances of connected Plaid accounts plus your manual accounts, grouped
as on the Accounts page (Cash, Investments, Vehicles, Property, Other assets, then Credit cards, Loans, Other debts;
the two "Other" groups only when used). --custom: the Accounts page's "Custom" net worth, only the accounts you count
(chosen on the page's Edit sheet, or with `finance networth-custom`; every account counts unless you left it out).

JSON: {today, mode: all | custom, assets, debts, net,
       custom: {assets, debts, net, excluded: [{id, source, name, mask, institution, kind, group, balance, signed}]},
       groups: [{key, label, asset, count, total, signed, month_start, month_change: {amount, pct} | null,
                 custom: {count, total, signed} (without --custom),
                 accounts: [{source: plaid|manual, id, nw_id, counted, name, mask, institution, type, subtype, balance,
                             signed, limit, as_of, stale, approx,
                             valuation (vehicles, property): {value, source: estimate|user, label, provider, basis,
                                                              as_of, estimate: {value, source, date, miles, basis}
                                                              | null}}]}],
       in_transit: [{transaction_id, date, amount, from_account: {name, mask}, card_id, card, mask, institution, label,
                     line, counted_custom}],
       manual: {assets, debts, count}, tracking_since,
       history: [{date, assets, debts, net, custom_assets, custom_debts, custom_net}] | null}
  in_transit: card payments that left a bank account in the last 5 days but the card hasn't posted yet; each is counted
  as already paid (debts and net, and today's history point; with --custom only those to a card Custom counts). The
  accounts keep the balances the banks report.
  custom (always there): the Custom net worth, every account except the ones left out (excluded, by id). nw_id is the
  id Custom uses (the Plaid account_id, or manual:<id>; `finance networth-custom --exclude / --include` take it);
  counted: whether Custom counts the account. With --custom, mode is custom, the top assets / debts / net are Custom's,
  and each group's count / total / signed and accounts are only the ones it counts (a group left out entirely isn't
  listed). History points always carry both (custom_*: the same day counting only the accounts Custom counts today).
   month_start (the all-accounts view; null in --custom): the group's total at the start of the current month, or null
   when any of its accounts has no balance that early. month_change (same view): {amount, pct} on the signed basis —
   how much the group's contribution to net worth grew this month, so a debt group's amount is positive when it came
   down (good) and an asset's when it went up; pct = amount / the start's absolute value, null when that is 0.
   balance is positive for debts too; signed is negative for debts. history only with --history. approx: a manual
  credit card whose balance follows matched payments (purchases since its balance date aren't seen). valuation:
  source estimate = the value follows the estimate (label = the provider, as_of = its date); user = the value typed by
  you ("Your value", as_of = when you set it), with the estimate beside it. basis: trade_in = a car's Carfax trade-in;
  estimate = a home's Redfin Estimate. No estimate (a car Carfax can't price, a condo unit Redfin has no record of):
  estimate is null."""
NETWORTH_CUSTOM_EPILOG = """The Custom net worth (the Accounts page's All · Custom switch, and `finance networth --custom`) counts every
account except the ones you leave out. The same saved choice as the page's Edit sheet: the phone, the laptop and the
CLI all agree. An account connected or added later counts until you leave it out. Without an option it lists every
account with its id (--list). Ids are the ones --list and `finance networth --json` (nw_id) show: the Plaid
account_id, or manual:<id>. An unknown id is an error and nothing is saved.

  --exclude ID...   leave these accounts out
  --include ID...   count these accounts again
  --reset           count every account (the sheet's "Everything")
  --preset cash-and-debts
                    start again from the "Cash & debts" choice: cash minus every debt (every investment, vehicle,
                    property and other-asset account left out); --exclude / --include apply after it

JSON: {today, changed: true | false | null, excluded: [id], custom: {assets, debts, net}, all: {assets, debts, net},
       accounts: [{id, source: plaid|manual, name, mask, institution, kind, group, group_label, balance, signed,
                   counted}]}
  changed: null when nothing was asked to change."""
BILLS_EPILOG = """From the Recurring page's detector (weekly, every 2 weeks, monthly, every 2 / 3 / 6 months and yearly charges with
stable amounts; a utility whose amount changes by its schedule alone) and the bills you track by hand (finance bills
track). A bill is the merchant, not the account. Lists the ones expected within --next days, plus any whose expected
date has already passed.

JSON: {today, next_days, until, count,
       items: [{merchant, key, kind: bill|subscription, category, amount, cadence, cadence_label, interval_days, charges,
                last_date, last_amount, next_expected, anchor_day?, days_until, status, paid_this_month, monthly_amount, variable,
                estimate, amount_label, usual: {low, high, source: charges|you} | null, source: detected|tracked,
                last_account: {name, mask, institution} | null, outlier: higher|lower|null}],
       recurring_count, monthly_totals: {bill, subscription}}
  cadence: weekly | biweekly | monthly | bimonthly | quarterly | semiannual | yearly (cadence_label: "every 2 months" ...).
  anchor_day (monthly or longer, only when the charges keep one day of the month): that day, e.g. 31; a short month clamps it.
  variable: the amount changes each time; amount (= estimate) is the median of its last 3 charges, or while there are
  fewer than 3, the middle of the usual amount you gave (amount_label "~$125 est."). usual: the range its charges spanned,
  or the one you gave (source you). outlier: its last charge was over 1.5x the top of the usual you gave (higher) or under
  half its bottom (lower). monthly_amount: amount x how often it comes a month (every 2 months: 0.5).
  status: upcoming | due_soon (expected within 3 days, or already passed) | late (more than the schedule's longest
  interval + 5 days since the last charge: monthly 40, every 2 months 75). paid_this_month: its last charge was this
  calendar month. Sorted by next_expected.

  finance bills track MERCHANT [--every 2m] [--varies | --same] [--usually 100-150]   (writes)
  finance bills untrack MERCHANT                                                      (writes)"""
BILLS_TRACK_EPILOG = """Every charge from the merchant, on any account, confirms the bill; the next one is expected one schedule after
the last. --every: 1w, 2w, 1m, 2m, 3m, 6m or 1y. Not given: the schedule it was detected on, else every month; the
amount "changes each time" for a utility, else the same each time. It starts from the merchant's latest charge. Tracking
a bill again replaces its settings. --usually (a bill that changes): one amount or a range; while there are fewer than 3
charges its middle is the estimate (one big bill doesn't set it), after that the median of the last 3.

The merchant must be in your transactions: its exact name, or a unique case-insensitive match (an ambiguous or unknown
name is refused with the candidates). Exit 2 and nothing saved when it can't be done."""
LOANS_EPILOG = """Loans from the Loans & debt page: your manual loans (their balance comes down with each matched bank
payment), and any loan a bank reports through Plaid (manual: false).

JSON: {today, count, total, monthly,
       loans: [{id, manual, name, institution, type, type_label, remaining, original_amount, paid_pct, paid_off,
                apr, monthly_payment, payoff: {payments_left, payoff_month, method}, next_payment,
                last_payment: {date, amount, name} | null, match_pattern, auto_updates, applied_count,
                balance_as_of, stale}]}
  payoff.method: amortized (with APR) | simple (no APR) | paid | none (no payment set) | never (payment doesn't
  cover the interest). last_payment: the latest matched payment. total: remaining across all loans; monthly:
  payments across the loans not paid off."""
HOLDINGS_EPILOG = """The Investments page: accounts (Plaid + manual) and holdings, each with its % of the portfolio.

JSON: {today, total, holdings_total, prices_as_of,
       accounts: [{id, name, institution, mask, type, group, manual, value, pct, holdings, as_of, stale}],
       holdings: [{account_id, account_name, mask, ticker, name, type, quantity, price, value, cost_basis,
                   is_cash, pct}],
       breakdown: [{label, value, count}], changes: {7d, 1m, ytd, all}, tracking_since}
  a change is {from, to, amount, pct} or null until there are real daily snapshots old enough."""
CASHFLOW_EPILOG = """Income vs spending per month, oldest first, ending with this month (the Overview's cash flow).

JSON: {today, months: [{month, income, spending, net, coverage: full|partial, missing, is_current}], first_dates}
  income is positive here; partial = the month starts before a connected bank's first transaction (missing
  names those banks, first_dates has each bank's first day)."""
REPORTS_SPENDING_EPILOG = """Spending for the period as Gross / Refunds / Net per category (the Reports Spending page's table).
Spending is every category except Income and Transfers, and refunds net against their own category; a category whose
refunds beat its spending has a net below zero and appears in `refunds_over`, the "Refunds over spending" source.
Another currency is reported per currency in `foreign` and is never added to the display currency.

JSON: {today, period: {kind, month, start, end, days}, currency, start, end,
       categories: [{category, category_id, group, group_id, group_rgb, icon, gross, refunds, net, count, share}],
       refunds_over: [{category, category_id, group, label, amount, count}], totals: {gross, refunds, net, count},
       foreign: [{currency, categories: [...], totals: {gross, refunds, net, count}}]}
  refunds is negative; net = gross + refunds; share is % of the period's net spending (null when it is not above 0)."""
REPORTS_CASHFLOW_EPILOG = """The Reports Cash flow page's numbers: money in by source, spending per category group, and what is left after
spending = income - net spending, exact for the period (never an average). A category below zero is a "Refunds over
spending" source in `refunds_over`, and refunds are never income (a tax refund stays income). Money moved between the
user's accounts is listed in `moves` and never drawn as income or spending.

JSON: {today, period: {kind, month, start, end, days}, currency, start, end,
       income: {total, sources: [{source: paychecks|interest_tax_refunds|other, label, amount, count, share}]},
       spending: {gross, refunds, net, count},
       groups: [{group, group_id, rgb, net, count, share, categories}],
       refunds_over: [{category, label, amount, count}],
       money_in, money_out, remaining, remaining_share, short,
       moves: {rows: [{date, label, amount, account_id}], shown, count, total, limit, truncated, note}}
  money_in = income + refunds_over; money_out = the groups' net; remaining = money_in - money_out. remaining_share is
  % of income (null with no income). moves.rows is the newest `limit` moves, oldest first; count and total cover every
  move in the period, shown is how many rows are listed, and when truncated is true, note says so in words."""
REPORTS_FORECAST_EPILOG = """The Reports Forecast page's numbers: the next N days of available balance on the chosen cash accounts (checking
first; savings only when ticked in), using the bank's available balance. Loans, cards and investments are out, and an
account in another currency is its own line, never added. Bills expected in the window are events (a late bill is one
charge today, then the cycles in the window); a detected paycheck (three or more deposits on a steady cadence) is only
listed until the owner adds it or selects the merchant as a paycheck. One-off planned inflows count on their entered
date. Forecast income is bound to its account and currency. Everyday spending is one
daily rate from the last three complete months (fixed bills and recurring charges left out); the two named lines give
its end balances.

JSON: {today, horizon: {days, start, end}, currency, accounts: [...], opening: {balance, as_of, stale_days, stale,
       accounts: [...]}, everyday: {start, end, days, total, rate, lower, higher, coverage, history_from, excluded},
       events: [{date, label, kind: bill|subscription|paycheck|planned_inflow, amount, category, variable, source, confirmed, overdue}],
       paychecks: {detected: [{key, key_label, label, amount, cadence, cadence_label, last_date, next_expected,
                                anchor_day?, days_until, count, account_id, answer}], included: [...],
                   excluded_by_account: [{key, label, amount, cadence, cadence_label, last_date, account_id,
                                          account_name}], answers_dropped},
       expected: {in, out, net}, lines: {lower, expected, higher: {label, daily, points: [{date, balance}], end,
       lowest}}, available, available_date, lowest: {date, balance}, other_currencies: [{currency, available,
       accounts}], unavailable_accounts: [...], warnings: [...]}
  amounts are signed: money out negative, money in positive. The lines are scenario paths, not a confidence range.
  an Add answer on a source whose account is not in the line is listed in excluded_by_account and not drawn; answers past
  the 200-answer cap are counted, not read, in answers_dropped."""


def _add_period(s) -> None:
    g = s.add_argument_group("period")
    g.add_argument("--month", metavar="YYYY-MM", help="one calendar month")
    g.add_argument("--since", metavar="30d|YYYY-MM-DD",
                   help="from that day, through --until or today (Nd = the last N days, today included)")
    g.add_argument("--until", metavar="YYYY-MM-DD", help="through that day (inclusive; not with --month)")


def _add_filters(s) -> None:
    g = s.add_argument_group("filters (each one narrows; all are validated)")
    g.add_argument("--month", metavar="YYYY-MM", help="one calendar month")
    g.add_argument("--since", metavar="30d|YYYY-MM-DD",
                   help="from that day, through --until or today (Nd = the last N days, today included)")
    g.add_argument("--until", metavar="YYYY-MM-DD", help="through that day (inclusive; not with --month)")
    g.add_argument("--category", metavar="NAME", help="case-insensitive; must exist")
    g.add_argument("--merchant", metavar="TEXT", help="part of the merchant name or the transaction name")
    g.add_argument("--account", metavar="MASK|NAME", help="last digits, name, or part of the name (all that match)")
    g.add_argument("--limit", type=int, default=api.DEFAULT_LIMIT, metavar="N",
                   help=f"rows / groups shown, 1-{api.MAX_LIMIT} (default {api.DEFAULT_LIMIT})")


def _add_read_commands(sub) -> None:
    def read(name, help_, epilog, func):
        s = sub.add_parser(name, help=help_, description=f"{help_[0].upper()}{help_[1:]}. {READ_NOTE}".replace("%%", "%"),
                           epilog=epilog, formatter_class=argparse.RawDescriptionHelpFormatter)
        s.add_argument("--json", action="store_true", help="print the JSON described below")
        s.set_defaults(func=func)
        return s

    s = read("spend", "real spending totals, with the previous equal period", SPEND_EPILOG, cmd_spend)
    _add_filters(s)
    s.add_argument("--by", choices=list(reads.SPEND_GROUPS), help="group the total")
    s = read("budget-status", "each budget cap: spent, left, %% used, status, pace projection", BUDGET_EPILOG,
             cmd_budget_status)
    s.add_argument("--month", metavar="YYYY-MM", help="default: this month")
    s = read("txns", "transactions, newest first", TXNS_EPILOG, cmd_txns)
    _add_filters(s)
    s.add_argument("--search", metavar="TEXT", help="free text (see below)")
    s.add_argument("--flagged", action="store_true", help="only rows the AI flagged")
    s.add_argument("--uncategorized", action="store_true", help="only rows without a decided category (undecided Other, or none)")
    s.add_argument("--tag", metavar="NAME", action="append", help="only rows with this tag (case-insensitive; repeat for any)")
    s.add_argument("--group", metavar="NAME", help="only rows in this category group (case-insensitive)")
    s.add_argument("--sort", metavar="ORDER", default=api.DEFAULT_SORT, choices=api.SORTS, help="see below")
    s = read("networth", "assets, debts and net worth, grouped as on the Accounts page", NETWORTH_EPILOG,
             cmd_networth)
    s.add_argument("--history", action="store_true", help="also the daily net worth points")
    mode = s.add_mutually_exclusive_group()
    mode.add_argument("--custom", action="store_true", help="only the accounts you count (the Accounts page's \"Custom\" "
                                                            "net worth; change them with finance networth-custom)")
    # TASK-14's "Cash & debts" mode, now a preset of Custom: kept working for one release, not shown in --help
    mode.add_argument("--cash-only", action="store_true", help=argparse.SUPPRESS)
    s = read("bills", "upcoming recurring bills and subscriptions", BILLS_EPILOG, cmd_bills)
    s.add_argument("--next", default="14d", metavar="Nd", help="how far ahead, 0d-730d (default 14d)")
    # TASK-21: bills tracked by hand (these two write; the list above never does)
    bsub = s.add_subparsers(dest="bills_command", metavar="{track,untrack}")
    t = bsub.add_parser("track", help="track a merchant as a bill by hand (writes)", epilog=BILLS_TRACK_EPILOG,
                        description="Track a merchant as a bill: every charge from it, on any account, confirms it.",
                        formatter_class=argparse.RawDescriptionHelpFormatter)
    t.add_argument("merchant", help="the merchant's name as the transactions show it (exact, or a unique match)")
    t.add_argument("--every", metavar="2w|1m|2m|3m|6m|1y",
                   help="the schedule (default: the one it was detected on, else 1m); 1w also works")
    amount = t.add_mutually_exclusive_group()
    amount.add_argument("--varies", action="store_true", default=None, help="the amount changes each time")
    amount.add_argument("--same", dest="varies", action="store_false", help="the same amount each time")
    t.add_argument("--usually", metavar="100-150", help="what it usually is: an amount or a range (implies --varies)")
    t.add_argument("--json", action="store_true", help="print the result as JSON")
    t.set_defaults(func=cmd_bills_track)
    u = bsub.add_parser("untrack", help="stop tracking a bill (a detected one is hidden from bills; writes)",
                        description="Stop tracking a bill. One tracked by hand stops; a detected one is no longer listed.")
    u.add_argument("merchant", help="the merchant's name as the transactions show it (exact, or a unique match)")
    u.add_argument("--json", action="store_true", help="print the result as JSON")
    u.set_defaults(func=cmd_bills_untrack)
    read("loans", "loans: remaining, APR, payment, payoff, last matched payment", LOANS_EPILOG, cmd_loans)
    read("holdings", "investment accounts and holdings with value and %% of portfolio", HOLDINGS_EPILOG,
         cmd_holdings)
    s = read("cashflow", "income vs spending per month", CASHFLOW_EPILOG, cmd_cashflow)
    s.add_argument("--months", type=int, default=6, metavar="N", help=f"how many months, 1-{reads.MAX_MONTHS} "
                                                                      "(default 6)")
    # 0.5 Reports: the numbers behind the Spending / Cash flow / Forecast pages
    s = read("reports-spending", "Gross / Refunds / Net per category, and refunds over spending",
             REPORTS_SPENDING_EPILOG, cmd_reports_spending)
    _add_period(s)
    s = read("reports-cashflow", "money in by source, spending groups, remaining after spending",
             REPORTS_CASHFLOW_EPILOG, cmd_reports_cashflow)
    _add_period(s)
    s = read("reports-forecast", "the next N days of available balance, bills and the everyday-spending lines",
             REPORTS_FORECAST_EPILOG, cmd_reports_forecast)
    s.add_argument("--days", type=int, default=reports.FORECAST_DAYS, metavar="N",
                   help=f"how many days, 1-{reports.MAX_FORECAST_DAYS} (default {reports.FORECAST_DAYS})")


# --- MCP server (TASK-17) ------------------------------------------------------------------------------------------

MCP_EPILOG = """Serves the finance_* tools over the Model Context Protocol on stdin/stdout, for an MCP client that starts it
(Claude Desktop, Cursor, Codex, ...). The same tools as the Hermes plugin and the same numbers as `finance <command>
--json`: finance_spend, finance_budget_status, finance_transactions, finance_networth, finance_bills, finance_loans,
finance_holdings, finance_cashflow, finance_reports_spending, finance_reports_cashflow, finance_reports_forecast,
finance_status, finance_goals, finance_rules, finance_categories, finance_account_visibility. Read-only (the
database is opened read-only; never calls Plaid).
`finance serve` also serves them over streamable HTTP at /mcp, behind its access gate.

finance_sync syncs the banks now (Plaid, one sync a minute per bank) and says what changed; with refresh=true it
first asks the banks for fresh data, only if Settings allows it, and on a paid Plaid plan as a pending action.

The write tools (finance_set_category, finance_add_rule, finance_set_cap, finance_track_bill,
finance_create_category, finance_update_category, finance_delete_category,
finance_set_account_visibility) are listed only after `finance mcp allow-writes on`, and even then a call changes nothing: it is saved as a pending action for you to
decide (Settings -> Connect other agents -> Approve / Decline). Needs the optional extra: uv sync --extra mcp"""


def _mcp_path():
    return config.db_path()


def cmd_mcp(args) -> int:
    try:
        from .mcp_server import serve_stdio
    except ImportError as e:
        emit(f"error: the MCP server needs the mcp extra (uv sync --extra mcp): {e}", sys.stderr)
        return 2
    if not _mcp_enabled():
        emit("error: the MCP server is switched off (Settings -> Connect other agents -> MCP server)", sys.stderr)
        return 2
    serve_stdio(_mcp_path())  # stdout is the protocol: nothing else is ever printed there
    return 0


def _mcp_enabled() -> bool:
    """Settings -> Connect other agents -> MCP server (read-only; a missing or older database counts as on)."""
    from . import prefs
    try:
        conn = db.connect_readonly(_mcp_path())
    except (FileNotFoundError, sqlite3.Error):
        return True
    try:
        return prefs.get(conn, "mcp.enabled") is not False
    except sqlite3.Error:
        return True
    finally:
        conn.close()


def cmd_mcp_status(args) -> int:
    """Whether MCP clients may ask for changes, who connected last, and the changes waiting (read-only)."""
    from . import mcp_state, tooldefs
    try:
        conn = tooldefs.read_connection(_mcp_path())
    except tooldefs.ToolError as e:
        emit(f"error: {e}", sys.stderr)
        return 1
    try:
        payload = {**mcp_state.summary(conn), "pending_actions": mcp_state.pending(conn)}
    finally:
        conn.close()
    if args.json:
        emit_json(payload)
        return 0
    last = payload["last_used"]
    emit(f"write tools: {'listed (each call is saved as a pending action)' if payload['allow_writes'] else 'off'}")
    emit(f"last used: {last['client']}{' ' + last['version'] if last['version'] else ''} over {last['transport']} at "
         f"{last['at']}" if last else "last used: never")
    for a in payload["pending_actions"]:
        emit(f"pending #{a['id']} {a['created_at']} {a['client'] or '-'}: {a['summary']}")
    emit(f"{payload['pending']} pending action(s)")
    return 0


def cmd_mcp_allow_writes(args) -> int:
    from . import mcp_state, tooldefs
    try:
        conn = tooldefs.write_connection(_mcp_path())
    except tooldefs.ToolError as e:
        emit(f"error: {e}", sys.stderr)
        return 1
    try:
        mcp_state.set_allow_writes(conn, args.state == "on")
    finally:
        conn.close()
    emit("MCP write tools: " + ("listed; each call is saved as a pending action, nothing is applied" if args.state == "on"
                                else "off (read-only)"))
    return 0


def _add_mcp_command(sub) -> None:
    m = sub.add_parser("mcp", help="MCP server on stdio (the finance_* tools; read-only)", epilog=MCP_EPILOG,
                       description="MCP server on stdio: the finance_* tools, read-only.",
                       formatter_class=argparse.RawDescriptionHelpFormatter)
    m.set_defaults(func=cmd_mcp)
    msub = m.add_subparsers(dest="mcp_command")
    s = msub.add_parser("status", help="write tools on/off, the last client, pending actions")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_mcp_status)
    s = msub.add_parser("allow-writes", help="list the write tools to MCP clients (calls only become pending actions)")
    s.add_argument("state", choices=["on", "off"])
    s.set_defaults(func=cmd_mcp_allow_writes)


SETTINGS_EPILOG = """The Settings page's values, read-only (the database is opened read-only). For the crons: sync.daily_time,
sync.weekly_day / weekly_time, which alerts are on and where they go.

JSON: {sync: {daily_time, weekly_day, weekly_time}, alerts: {cap_80, over_cap, broken_connection, destination},
       ai: {mode: hermes|api|off, preset, base_url, model, monthly_cap, min_confidence}, mcp: {enabled, allow_writes},
       valuations: {carfax, redfin, photos}, region: {currency, locale, week_start, budget_month_start},
       appearance: {theme}, access: {mode: local|proxy|builtin, proxy_header, identities (count)}}
  Times are local, 24-hour HH:MM; days sun..sat. valuations is what's in effect (an env-file flag wins).
  No key, password or identity is ever printed."""
ACCESS_EPILOG = """Who can open the app (Settings -> Access & security):
  local    This computer only: localhost, no login (a new install's default)
  proxy    Behind your proxy login: a proxy on this computer (tailscale serve, Cloudflare Access, ...) signs people in;
           requests for its public URL (--public-url) need an allowed identity in its header. A proxy on another
           machine needs its address named as a peer before binding a network --host
  builtin  Built-in login: a password and an authenticator app (set it up on the Settings page)

  finance access                    show the mode (identities masked)
  finance access mode proxy         choose a mode (proxy needs an identity; builtin a finished set-up)
  finance access allow LOGIN        allow an identity (the proxy's signed-in login, e.g. you@example.com)
  finance access disallow LOGIN
  finance access peer ADDRESS       trust a proxy on another machine by IP or CIDR (e.g. 192.168.101.9)
  finance access unpeer ADDRESS     remove a trusted proxy peer
  finance access reset-login        remove the built-in login (password, authenticator, codes, sessions) and go back
                                    to "This computer only": the way back in when you're locked out"""


def _settings_payload(conn) -> dict:
    from . import access, prefs
    out = prefs.public(conn)
    out["mcp"]["allow_writes"] = bool(prefs.get(conn, "mcp.allow_writes"))
    out["valuations"] = config.free_sources(conn=conn)
    acc = access.load(conn)
    out["access"] = {"mode": acc.mode, "proxy_header": acc.header, "identities": len(acc.identities)}
    return out


def cmd_settings(args) -> int:
    try:
        conn = db.connect_readonly()
    except FileNotFoundError as e:
        emit(f"error: {e}", sys.stderr)
        return 1
    try:
        payload = _settings_payload(conn)
    except sqlite3.OperationalError as e:  # a database from before TASK-18 still has every default
        emit(f"error: {e} (run `finance sync` once to upgrade the database)", sys.stderr)
        return 1
    finally:
        conn.close()
    if args.json:
        emit_json(payload)
        return 0
    for group, values in payload.items():
        emit(f"{group}: " + ", ".join(f"{k}={v}" for k, v in values.items()))
    return 0


def cmd_access(args) -> int:
    from . import access, auth
    with db.connect() as conn:
        acc = access.load(conn)
        try:
            if args.access_command == "mode":
                access.set_mode(conn, args.mode, auth.configured(conn), acc)
            elif args.access_command == "allow":
                access.add_identity(conn, args.login)
            elif args.access_command == "disallow":
                access.remove_identity(conn, access.identity_id(args.login.strip().lower()), acc)
            elif args.access_command == "peer":
                access.add_peer(conn, args.address)
            elif args.access_command == "unpeer":
                access.remove_peer(conn, args.address)
            elif args.access_command == "reset-login":
                auth.reset(conn)
                if acc.mode == "builtin":
                    access.set_mode(conn, "local", False, acc)
                emit("built-in login removed (password, authenticator, recovery codes, sessions)"
                     + ("; access is now This computer only" if acc.mode == "builtin" else ""))
        except access.AccessError as e:
            emit(f"error: {e}", sys.stderr)
            return 2
        acc = access.load(conn)
        emit(f"access: {access.MODE_NAMES[acc.mode]}" + ("" if acc.saved_mode else " (not chosen yet: the default)"))
        if acc.mode == "proxy" or acc.identities or acc.peers or args.access_command in ("peer", "unpeer"):
            emit(f"  trusted header: {acc.header}; public URLs: {', '.join(acc.public_urls) or 'none'}")
            emit(f"  allowed identities: {', '.join(access.mask(u) for u in sorted(acc.identities)) or 'none'}")
            emit(f"  proxy peers: {', '.join(str(p) for p in acc.peers) or 'none (this computer only)'}")
        emit(f"  built-in login: {'set up' if auth.configured(conn) else 'not set up'}")
    return 0


def _add_settings_commands(sub) -> None:
    s = sub.add_parser("settings", help="the Settings page's values (read-only; --json for the crons)",
                       epilog=SETTINGS_EPILOG, formatter_class=argparse.RawDescriptionHelpFormatter)
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_settings)
    a = sub.add_parser("access", help="who can open the app: this computer only, a proxy login, or the built-in login",
                       epilog=ACCESS_EPILOG, formatter_class=argparse.RawDescriptionHelpFormatter)
    a.set_defaults(func=cmd_access, access_command=None)
    asub = a.add_subparsers(dest="access_command")
    s = asub.add_parser("mode", help="choose the access mode")
    s.add_argument("mode", choices=["local", "proxy", "builtin"])
    s = asub.add_parser("allow", help="allow a proxy identity")
    s.add_argument("login")
    s = asub.add_parser("disallow", help="remove a proxy identity")
    s.add_argument("login")
    s = asub.add_parser("peer", help="trust a reverse proxy's IP or CIDR network")
    s.add_argument("address")
    s = asub.add_parser("unpeer", help="remove a trusted reverse proxy IP or CIDR network")
    s.add_argument("address")
    asub.add_parser("reset-login", help="remove the built-in login and go back to this computer only")
# --- TASK-19 (Batch C): goals, the Alpaca live account ------------------------------------------------------------------

GOALS_EPILOG = """Save up (a whole account, part of one, or entries you log), Pay off (a loan or card, from its balance when the
goal was made) and Monthly savings (income - spending this month, the Overview's cash flow) goals, as on the Goals page.
Goals never change net worth, budgets or any other total.

JSON: {today, month, goals: [{id, kind: save|payoff|monthly, name, target, target_month, track: account|earmark|manual,
        account: {id, name, mask, institution, kind, group, balance, label} | null, earmark, start_balance, progress, pct,
        left, done, short: {amount, covered} | null, missing_account, excluded_account, pace: {growth_90d, per_month, on_pace_month,
        months_to_go, need_per_month, months_left} | null, payoff: {payoff_month, payments_left, method,
        monthly_payment} | null, entries, (monthly) month, income, spending, months}], monthly, cashflow,
       suggestions: [{id, name, mask, institution, balance, label, subtype, vault}], accounts: [{..., earmarked,
       unassigned, whole_goal}], debts, totals: {count, save_count, saving_target, saved, pct}, archived_count}
  progress: a whole account's balance; part of one: the amount set aside (short: the account now holds less than its
  goals set aside, newest first); entries: what you logged; pay off: paid down since the goal was made; monthly: this
  month's income - spending. on_pace_month: from the last 90 days (about a third of it a month).
  excluded_account: true when the account policy leaves its account out (a reversible read filter, not a missing
  account). Such a goal follows no figures (progress, pct, left, short, pace and payoff are null; done is false) and is
  left out of the saving totals until the policy includes its account again."""


def cmd_goals(args) -> int:
    from . import goals
    return _read(args, lambda conn, today: goals.payload(conn, today), goals.text)


def cmd_alpaca_sync(args) -> int:
    """The Alpaca live account's daily read-only snapshot (the same daily run as revalue). Exit 1 when it failed or the
    account isn't ACTIVE (non-fatal for the daily run); 0 with no key file (nothing to do)."""
    from . import alpaca
    with db.connect() as conn:
        out = alpaca.sync(conn, _today())
    if args.json:
        emit_json(out)
    else:
        emit(f"alpaca-sync: {out['action']}: {out['message']}")
    return 0 if out["ok"] else 1


RULES_EPILOG = """Rules file transactions by merchant name (exact) or name (regex, case-insensitive search). Yours (source user,
priority 200) beat the AI's (100); a transaction you filed yourself is never changed by any rule.

  finance rules [list] [--json]       every rule, newest first: label, category, source, matches now; counts; suggestions
  finance rules suggestions [--json]  merchants you filed by hand 2+ times under one category that no rule covers
  finance rules delete <id>           delete a rule; the transactions it filed stay as they are (human-only: no agent tool)

JSON: {"rules": [{id, field, type, pattern, label, category, source, matches, created_at}], "counts": {total, user, ai},
"suggestions": [{key, merchant, category, times, text}]}. Settings -> Categorization rules edits them."""


def cmd_rules(args) -> int:
    from . import rulebook
    if getattr(args, "rules_action", None) == "delete":
        with db.connect() as conn:
            try:
                out = rulebook.delete(conn, args.id)
            except rulebook.RuleError as e:
                emit(f"error: {e}", sys.stderr)
                return 2
        r, n = out["rule"], len(out["filed"])
        emit(f"rule #{out['deleted']} deleted ({r['label']} -> {r['category']}); the {n} transaction"
             f"{'s' if n != 1 else ''} it filed stay as they are")
        return 0
    if getattr(args, "rules_action", None) == "suggestions":
        return _read(args, lambda conn, today: rulebook.suggestions(conn), rulebook.suggestions_text)
    return _read(args, lambda conn, today: rulebook.payload(conn), rulebook.text)


CATEGORIES_EPILOG = """Categories organise spending: each user-made one is spending-only and sits in one of the eight groups
(Home, Food, Transport, Shopping, Bills, Health, Leisure, Misc). The 36 built-in categories can be given a new icon or
hidden, never renamed, deleted or moved; Income and Transfers stay outside the groups and stay visible.

  finance categories [list] [--json]   every category: group, name, icon, built-in/yours, hidden, spend this month
  finance categories add NAME [--group GROUP] [--icon ICON]   a new spending category (Misc and the group's icon by default)
  finance categories rename OLD NEW    a user category's new name (saved filters and the chart follow it)
  finance categories icon NAME ICON     any category's icon, from the 100 (GET /api/categories/icons)
  finance categories hide NAME          hide it from new pickers and the chart; every past total keeps counting it
  finance categories unhide NAME        show it again
  finance categories move NAME --group GROUP   a user category to another group
  finance categories delete NAME --to DESTINATION   move everything it references to DESTINATION, then delete it

JSON: {"month", "groups": [{name, rgb, categories: [{name, is_income, is_transfer, spending, monthly_cap, group, icon,
rgb, built_in, hidden, spend}]}], "ungrouped", "categories", "hidden", "counts": {total, builtin, user, hidden,
spending}}. Writes print the resulting category (delete: plus "deleted" and "moved": {store: rows})."""


def _moved_phrase(moved: dict[str, int]) -> str:
    from .catops import STORE_WORDS
    parts = [f"{n} {word if n == 1 else word + 's'}" for store, n in moved.items() if n
             for word in [STORE_WORDS[store]]]
    return ", ".join(parts[:-1]) + (" and " if len(parts) > 1 else "") + parts[-1] if parts else "nothing"


def cmd_categories(args) -> int:
    from . import catops
    action = getattr(args, "categories_action", None) or "list"
    if action == "list":
        return _read(args, lambda conn, today: catops.payload(conn, today), catops.text)
    try:
        with db.connect() as conn:
            if action == "add":
                out = catops.create(conn, args.name, args.group, args.icon)
                done = f"Added category {out['name']} ({out['group']}, icon {out['icon']})."
            elif action == "rename":
                out = catops.rename(conn, args.old, args.new)
                done = f"Renamed {args.old} to {out['name']}."
            elif action == "icon":
                out = catops.set_icon(conn, args.name, args.icon)
                done = f"{out['name']} now uses the {out['icon']} icon."
            elif action in ("hide", "unhide"):
                hidden = action == "hide"
                out = catops.set_hidden(conn, args.name, hidden)
                done = (f"{out['name']} is hidden: past totals stay, new pickers and the chart leave it out."
                        if hidden else f"{out['name']} is visible again.")
            elif action == "move":
                out = catops.move(conn, args.name, args.group)
                done = f"{out['name']} moved to {out['group']}."
            elif action == "delete":
                out = catops.delete(conn, args.name, args.move_to)
                done = (f"Moved {_moved_phrase(out['moved'])} from {out['deleted']} to {out['name']}, "
                        f"then deleted {out['deleted']}.")
            else:  # pragma: no cover - argparse only offers these
                emit(f"error: unknown categories action {action!r}", sys.stderr)
                return 2
    except catops.CategoryError as e:
        emit(f"error: {e}", sys.stderr)
        return 2
    except sqlite3.Error as e:
        emit(f"error: {e}", sys.stderr)
        return 1
    if args.json:
        emit_json(out)
    else:
        emit(done)
    return 0


def _add_categories_commands(sub) -> None:
    """v23: finance categories list|add|rename|icon|hide|unhide|move|delete."""
    s = sub.add_parser("categories", help="categories: list, add, rename, icon, hide, unhide, move, delete",
                       description="User-managed categories and the 100-icon set.", epilog=CATEGORIES_EPILOG,
                       formatter_class=argparse.RawDescriptionHelpFormatter)
    s.add_argument("--json", action="store_true", help="print the JSON described below")
    s.set_defaults(func=cmd_categories, categories_action="list")
    cs = s.add_subparsers(dest="categories_action")
    x = cs.add_parser("list", help="every category: group, name, icon, tags, spend this month (read-only)")
    x.add_argument("--json", action="store_true")
    x = cs.add_parser("add", help="a new user spending category")
    x.add_argument("name")
    x.add_argument("--group", metavar="GROUP", help=", ".join(["Home", "Food", "Transport", "Shopping", "Bills",
                                                               "Health", "Leisure", "Misc"]) + " (default Misc)")
    x.add_argument("--icon", metavar="ICON", help="one of the 100 icons (GET /api/categories/icons); default: the group's")
    x.add_argument("--json", action="store_true")
    x = cs.add_parser("rename", help="a user category's new name")
    x.add_argument("old")
    x.add_argument("new")
    x.add_argument("--json", action="store_true")
    x = cs.add_parser("icon", help="any category's icon (Income and Transfers included)")
    x.add_argument("name")
    x.add_argument("icon")
    x.add_argument("--json", action="store_true")
    for command, text in (("hide", "hide it from new pickers and the chart (past totals stay)"),
                          ("unhide", "show a hidden category again")):
        x = cs.add_parser(command, help=text)
        x.add_argument("name")
        x.add_argument("--json", action="store_true")
    x = cs.add_parser("move", help="a user category to another group")
    x.add_argument("name")
    x.add_argument("--group", metavar="GROUP", required=True,
                   help=", ".join(["Home", "Food", "Transport", "Shopping", "Bills", "Health", "Leisure", "Misc"]))
    x.add_argument("--json", action="store_true")
    x = cs.add_parser("delete", help="move everything it references to --to, then delete it")
    x.add_argument("name")
    x.add_argument("--to", dest="move_to", metavar="DESTINATION", required=True,
                   help="the visible spending category its transactions, rules and the rest move to")
    x.add_argument("--json", action="store_true")


def _add_rules_commands(sub) -> None:
    """TASK-24: finance rules list|delete|suggestions."""
    s = sub.add_parser("rules", help="categorization rules: list, suggestions, delete",
                       description="Categorization rules.", epilog=RULES_EPILOG,
                       formatter_class=argparse.RawDescriptionHelpFormatter)
    s.add_argument("--json", action="store_true", help="print the JSON described below")
    s.set_defaults(func=cmd_rules, rules_action="list")
    rs = s.add_subparsers(dest="rules_action")
    x = rs.add_parser("list", help="every rule, newest first (read-only)")
    x.add_argument("--json", action="store_true")
    x = rs.add_parser("suggestions", help="rules you could add (read-only)")
    x.add_argument("--json", action="store_true")
    x = rs.add_parser("delete", help="delete a rule (the transactions it filed stay as they are)")
    x.add_argument("id", type=int)


def _add_task19_commands(sub) -> None:
    s = sub.add_parser("goals", help="goals: progress, what's left, pace (read-only)",
                       description=f"Goals: progress, what's left, pace. {READ_NOTE}", epilog=GOALS_EPILOG,
                       formatter_class=argparse.RawDescriptionHelpFormatter)
    s.add_argument("--json", action="store_true", help="print the JSON described below")
    s.set_defaults(func=cmd_goals)
    s = sub.add_parser("alpaca-sync", help="the Alpaca live account's daily read-only snapshot (needs its key file)")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_alpaca_sync)

    s = sub.add_parser("doctor", help="every integration and what it's missing (offline, read-only; exit 1 if any)",
                       description="One line per integration: `ok NAME`, or `STATUS NAME: what -> README.md#anchor` "
                                   "(STATUS: missing, error, off). Exit 0 when nothing is missing or in error, else 1. "
                                   "Never prints a key's value. See docs/configuration.md.")
    s.add_argument("--json", action="store_true", help="the stable JSON shape (docs/configuration.md)")
    s.set_defaults(func=cmd_doctor)

    s = sub.add_parser("backup", help="write a backup of the database, every credential taken out (as Settings > Backup)",
                       description="A consistent copy of the database (safe while `finance serve` runs) with the bank "
                                   "access tokens, the built-in login and the MCP tokens taken out; 0600. Never the "
                                   "secrets file. See docs/backup-restore.md.")
    s.add_argument("--out", required=True, metavar="PATH",
                   help="the file to write (refused if it exists), or a directory to write "
                        "hermes-finance-backup-YYYY-MM-DD.db into")
    s.set_defaults(func=cmd_backup)
    s = sub.add_parser("restore", help="replace the database with a backup (checked first; the old one is moved aside)",
                       description="Checks the backup (SQLite's integrity check, a hermes-finance schema no newer than "
                                   "this code), then replaces the database with it and runs the migrations. Refuses to "
                                   "replace a database that holds data unless --force; with --force the old one is "
                                   "moved aside (finance.db.<timestamp>.pre-restore), never deleted. Stop `finance "
                                   "serve` first. See docs/backup-restore.md.")
    s.add_argument("path", metavar="PATH", help="the backup file")
    s.add_argument("--force", action="store_true", help="replace a database that holds data (moved aside first)")
    s.set_defaults(func=cmd_restore)


def cmd_doctor(args) -> int:
    from . import doctor
    report = doctor.run()
    if args.json:
        emit_json(report)
    else:
        for line in doctor.lines(report):
            emit(line)
    return 0 if report["ok"] else 1


def cmd_backup(args) -> int:
    from . import backup
    if not config.db_path().exists():
        emit(f"no database at {config.db_path()}: nothing to back up", sys.stderr)
        return 1
    out = Path(args.out).expanduser()
    if out.is_dir():
        out = out / f"hermes-finance-backup-{date.today().isoformat()}.db"
    if out.exists() or out.is_symlink():
        emit(f"{out} already exists: not overwritten (choose another --out)", sys.stderr)
        return 1
    if not out.parent.is_dir():
        emit(f"{out.parent} is not a directory", sys.stderr)
        return 1
    conn = db.connect()
    try:
        backup.make_backup(conn, out)
    finally:
        conn.close()
    emit(f"backup written: {out} ({out.stat().st_size} bytes; bank tokens, the built-in login and MCP tokens taken out)")
    return 0


def cmd_restore(args) -> int:
    from . import backup
    try:
        r = backup.restore(Path(args.path).expanduser(), force=args.force)
    except backup.RestoreError as e:
        emit(f"not restored: {e}", sys.stderr)
        return 1
    emit(f"restored {args.path} into {r.path} (schema v{r.schema_from}"
         + (f", upgraded to v{r.schema_to})" if r.schema_to != r.schema_from else ")"))
    if r.moved_aside:
        emit(f"the database it replaced was moved aside: {r.moved_aside}")
    emit("now:")
    for line in r.redo():
        emit(f"  - {line}")
    return 0


def main(argv: list[str] | None = None) -> int:
    os.umask(0o077)  # everything we create (DB, WAL, backups, exports) is owner-only
    args = build_parser().parse_args(argv)
    redact.install_logging(logging.INFO if args.verbose else logging.WARNING)
    try:
        return args.func(args)
    except config.ConfigError as e:
        emit(f"config error: {e}", sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
