"""Which accounts count (#47): the owner's hidden accounts and SimpleFIN's duplicate copies, stored apart.

Three settings, no schema change:

  hidden_accounts      the owner's list: hide / unhide (`finance accounts`, Settings, the agent tool) change only this
  duplicate_accounts   SimpleFIN's list: the copy of a pair that doesn't count, a disconnected account, one left
                       unticked when connecting. Only simplefin_sync changes it, through save_duplicates()
  excluded_accounts    both together (db.ACCOUNT_POLICY_KEY): what v_transactions and every other read leave out. It is
                       always written with the two lists, in one transaction, and never edited on its own

An account counts only when it is in neither list. The two copies of a SimpleFIN pair are one real account, so hiding the
copy that counts leaves the other out too, whichever one a later answer picks ("Not a duplicate" makes them two accounts
again). That second copy is worked out from the pair, not added to the owner's list.

A 0.8.1 database has only excluded_accounts. lists() sorts its ids the first time they are read, without writing, so a
read-only connection agrees with the dashboard and the totals can't move; the next save stores the two lists. The same
rule covers a database an older version wrote to in between: excluded_accounts is what counted, so it wins."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import contextmanager
from typing import Any, Iterable, Iterator

from .db import ACCOUNT_POLICY_KEY, account_policy_sql, account_policy_value, now

HIDDEN_KEY = "hidden_accounts"
DUPLICATE_KEY = "duplicate_accounts"
PAIRS_KEY = "simplefin.duplicate_pairs"
MAX_ACCOUNTS = 1000


class VisibilityError(ValueError):
    """A refused hide / unhide. Nothing was changed."""


def _setting(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def _ids(conn: sqlite3.Connection, key: str) -> list[str]:
    return account_policy_value(_setting(conn, key))[0]


def pairs(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Every SimpleFIN / Plaid duplicate pair, answered or not."""
    try:
        saved = json.loads(_setting(conn, PAIRS_KEY) or "[]")
    except ValueError:
        return []
    return [p for p in saved if isinstance(p, dict) and p.get("simplefin") and p.get("plaid")] \
        if isinstance(saved, list) else []


def _twins(saved: list[dict[str, Any]]) -> list[tuple[str, str]]:
    """(the copy left out, the copy that counts) of each pair that is one real account."""
    return [(p["plaid"], p["simplefin"]) if p.get("picked") == "simplefin" else (p["simplefin"], p["plaid"])
            for p in saved if p.get("picked") != "not_duplicate"]


def _with_twins(ids: Iterable[str], twins: list[tuple[str, str]]) -> list[str]:
    out = list(dict.fromkeys(ids))
    owned = set(out)
    for a, b in twins:
        if a in owned or b in owned:
            out += [x for x in (a, b) if x not in out]
    return out


def _gone(conn: sqlite3.Connection) -> set[str]:
    """SimpleFIN accounts whose connection was removed: their rows stay, and must not count again on their own."""
    return {r[0] for r in conn.execute("SELECT a.account_id FROM accounts a JOIN items i ON i.item_id = a.item_id "
                                       "WHERE i.provider = 'simplefin' AND i.removed_at IS NOT NULL")}


def lists(conn: sqlite3.Connection) -> tuple[list[str], list[str]]:
    """(the owner's hidden accounts, the duplicates). Reads only; an id excluded_accounts has and neither list knows is
    sorted here: the copy of a pair and a disconnected SimpleFIN account are duplicates, everything else is the owner's."""
    counted_out = _ids(conn, ACCOUNT_POLICY_KEY)
    hidden = [x for x in _ids(conn, HIDDEN_KEY) if x in counted_out]
    duplicate = [x for x in _ids(conn, DUPLICATE_KEY) if x in counted_out]
    twins = _twins(pairs(conn))
    known = {*_with_twins(hidden, twins), *duplicate}
    rest = [x for x in counted_out if x not in known]
    if rest:
        gone = _gone(conn)
        copies = {left for left, _ in twins}
        # only the other copy is left out (set by hand on 0.8.1): that one is the duplicate, or hiding it would
        # leave out the copy that counted until now
        copies |= {kept for left, kept in twins if left not in counted_out}
        for x in rest:
            (duplicate if x in copies or x in gone else hidden).append(x)
    return hidden, duplicate


def _write(conn: sqlite3.Connection, hidden: Iterable[str], duplicate: Iterable[str],
           saved_pairs: list[dict[str, Any]] | None = None) -> None:
    """Save the lists (and the pairs, when given) with the excluded_accounts they add up to, all or nothing. A loan's
    derived balance follows an account that starts or stops counting."""
    before = set(_ids(conn, ACCOUNT_POLICY_KEY))
    hidden, duplicate = list(dict.fromkeys(hidden)), list(dict.fromkeys(duplicate))
    twins = _twins(pairs(conn) if saved_pairs is None else saved_pairs)
    out = _with_twins(hidden, twins)
    out += [x for x in duplicate if x not in out]
    values = {HIDDEN_KEY: hidden, DUPLICATE_KEY: duplicate, ACCOUNT_POLICY_KEY: out}
    if saved_pairs:
        values[PAIRS_KEY] = saved_pairs
    with conn:
        for key, value in values.items():
            conn.execute("INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?) ON CONFLICT(key) DO UPDATE "
                         "SET value = excluded.value, updated_at = excluded.updated_at", (key, json.dumps(value), now()))
        if saved_pairs is not None and not saved_pairs:
            conn.execute("DELETE FROM settings WHERE key = ?", (PAIRS_KEY,))
        if set(out) != before:
            from . import manual   # manual imports insights, which imports this module
            for r in conn.execute("SELECT id FROM manual_accounts WHERE kind IN ('loan', 'credit_card') "
                                  "AND archived_at IS NULL").fetchall():
                manual.rebuild_loan(conn, r[0])


def duplicates(conn: sqlite3.Connection) -> set[str]:
    return set(lists(conn)[1])


def save_duplicates(conn: sqlite3.Connection, ids: Iterable[str], saved_pairs: list[dict[str, Any]]) -> None:
    """simplefin_sync's one write: its list and the pairs it follows from. The owner's list is kept as it is."""
    hidden = lists(conn)[0]
    _write(conn, hidden, sorted(ids), saved_pairs)


def _held(conn: sqlite3.Connection) -> set[str]:
    """The duplicates only a SimpleFIN answer (or a reconnect) can count again: counting one here could add the same
    money twice. An account that was only left unticked when connecting isn't one of them."""
    return {x for pair in _twins(pairs(conn)) for x in pair} | _gone(conn)


def set_hidden(conn: sqlite3.Connection, ids: Iterable[str]) -> list[str]:
    """Replace the owner's list (`finance account-policy`, the settings API). An id that isn't a current account is kept:
    a bank can be removed for a while. A duplicate stays a duplicate, listed or not. Returns everything left out."""
    ids = list(dict.fromkeys(x for x in ids if isinstance(x, str) and x))
    hidden, duplicate = lists(conn)
    held = _held(conn)
    _write(conn, [x for x in ids if x in hidden or x not in duplicate],
           [x for x in duplicate if x in held or x in ids])
    return _ids(conn, ACCOUNT_POLICY_KEY)


def change(conn: sqlite3.Connection, hide: Iterable[str] = (), unhide: Iterable[str] = ()) -> bool:
    """Hide and / or count accounts, by id. Returns whether the owner's list changed. A duplicate copy that doesn't count
    is left alone both ways: hiding it would hide the copy that does, and only a SimpleFIN answer can count it."""
    hidden, duplicate = lists(conn)
    twins = _twins(pairs(conn))
    drop = set(_with_twins(unhide, twins))
    new = [x for x in hidden if x not in drop]
    new += [x for x in dict.fromkeys(hide) if x not in new and x not in duplicate]
    held = _held(conn)
    rest = [x for x in duplicate if x in held or x not in drop]
    if len(new) > MAX_ACCOUNTS:
        raise VisibilityError(f"at most {MAX_ACCOUNTS} accounts can be hidden")
    if new == hidden and rest == duplicate:
        return False
    _write(conn, new, rest)
    return True


def state(conn: sqlite3.Connection) -> dict[str, str]:
    """{id: "hidden" | "duplicate"} for every id left out. Hidden wins: the owner's choice holds whatever SimpleFIN
    answers. An account left unticked when connecting has no other copy, so it reads as hidden."""
    hidden, duplicate = lists(conn)
    twins = _twins(pairs(conn))
    owned = set(_with_twins(hidden, twins))
    copies = {x for pair in twins for x in pair} | _gone(conn)
    return {x: "hidden" if x in owned or x not in copies else "duplicate" for x in [*owned, *duplicate]}


def hidden(conn: sqlite3.Connection) -> set[str]:
    """The ids the owner hid. A duplicate copy isn't one, unless the account it copies is hidden."""
    return {x for x, s in state(conn).items() if s == "hidden"}


def stamp(conn: sqlite3.Connection) -> str:
    """Which accounts are hidden right now, as one opaque value ("" when none is). Ask marks each answer with it, so a chat
    from before an account was hidden is recognised (chat._history)."""
    ids = sorted(hidden(conn))
    return hashlib.sha256("\n".join(ids).encode()).hexdigest()[:16] if ids else ""


def payload(conn: sqlite3.Connection) -> dict[str, Any]:
    """`finance accounts visibility --json` and GET /api/accounts/visibility: every current account and whether it counts.
    `duplicate_of`: its other copy, `pair` the question SimpleFIN asked about the two. The second copy of a hidden account
    is a duplicate here: the two are one account, hidden once."""
    from . import insights
    details = insights._policy_account_details(conn)
    more = {r[0]: r for r in conn.execute("SELECT a.account_id, a.subtype, i.institution_id FROM accounts a "
                                          "JOIN items i ON i.item_id = a.item_id")}
    out = state(conn)
    saved = pairs(conn)
    other = {left: (kept, p) for p in saved for left, kept in _twins([p])}
    other |= {kept: (left, p) for p in saved for left, kept in _twins([p]) if out.get(kept) == "duplicate"}
    copies = {left for left, kept in _twins(saved) if kept in details}
    accounts = []
    for x, a in details.items():
        row = {"id": x, "name": a["name"], "mask": a["mask"], "institution": a["institution"], "kind": a["kind"],
               "group": a["group"], "subtype": more[x]["subtype"] if x in more else None,
               "institution_id": more[x]["institution_id"] if x in more else None,
               "state": "duplicate" if x in copies and x in out else out.get(x, "counted")}
        if row["state"] == "duplicate" and x in other and other[x][0] in details:
            kept, pair = other[x]
            row["duplicate_of"] = {"id": kept, "name": details[kept]["name"], "institution": details[kept]["institution"],
                                   "hidden": out.get(kept) == "hidden"}
            row["pair"] = {k: pair.get(k) for k in ("simplefin", "plaid", "simplefin_name", "plaid_name", "mask", "picked")}
        accounts.append(row)
    accounts.sort(key=lambda a: ((a["institution"] or "").casefold(), (a["name"] or "").casefold(), a["id"]))
    counts = {s: sum(a["state"] == s for a in accounts) for s in ("counted", "hidden", "duplicate")}
    return {"accounts": accounts, "counts": counts}


def resolve(conn: sqlite3.Connection, wanted: str, only: str | None = None) -> dict[str, Any]:
    """The one current account an id, last digits or (part of) a name means; VisibilityError otherwise. `only`: look
    among the accounts in that state (an agent's "hide" never learns that a hidden account exists)."""
    text = wanted.strip()
    accounts = [a for a in payload(conn)["accounts"] if only in (None, a["state"])]
    fold = text.casefold()
    if not text:   # an account with no last digits isn't "the one with none"
        raise VisibilityError("name an account: its last digits, name or id")
    for match in (lambda a: a["id"] == text, lambda a: (a["mask"] or "") == text,
                  lambda a: (a["name"] or "").casefold() == fold,
                  lambda a: fold in f"{a['institution'] or ''} {a['name'] or ''}".casefold()):
        found = [a for a in accounts if match(a)]
        found = [a for a in found if a["state"] != "duplicate"] or found   # the two copies share a name and last digits
        if len(found) == 1:
            return found[0]
        if found:
            raise VisibilityError(f"{text[:80]!r} matches {len(found)} accounts; use an id from "
                                  "`finance accounts visibility`" if only is None else
                                  f"{text[:80]!r} matches {len(found)} accounts; use more of the name or its last digits")
    raise VisibilityError(f"no {only + ' ' if only else ''}account matches {text[:80]!r}")


# --- the dashboard's account filter ---------------------------------------------------------------------------------------

@contextmanager
def picked(conn: sqlite3.Connection, ids: Iterable[str]) -> Iterator[None]:
    """Inside it, v_transactions on this connection also has the hidden accounts in `ids`: the one way a hidden account's
    payments are read, for the Transactions page's account filter (picked by name) and its transaction sheet. A TEMP view
    of the same name, the stored one's own text with a wider policy, so every other connection and every total still
    reads the stored view. A duplicate copy stays out: its payments are on the copy that counts."""
    out = state(conn)
    wanted = [x for x in dict.fromkeys(ids) if out.get(x) == "hidden"]
    if not wanted:
        yield
        return
    text = conn.execute("SELECT sql FROM main.sqlite_master WHERE type = 'view' AND name = 'v_transactions'").fetchone()[0]
    policy = account_policy_sql("t")
    if text.count(policy) != 1 or not text.startswith("CREATE VIEW v_transactions AS"):
        raise sqlite3.DatabaseError("v_transactions doesn't have the account policy this version writes")
    also = ", ".join("'" + x.replace("'", "''") + "'" for x in wanted)
    conn.execute("DROP VIEW IF EXISTS temp.v_transactions")
    conn.execute(text.replace("CREATE VIEW", "CREATE TEMP VIEW", 1).replace(policy, f"({policy} OR t.account_id IN ({also}))"))
    try:
        yield
    finally:
        conn.execute("DROP VIEW IF EXISTS temp.v_transactions")


def filter_accounts(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """The accounts the Transactions filter offers: every one with a transaction, by bank then name, the hidden ones last.
    A duplicate copy isn't one of them."""
    used = {r[0] for r in conn.execute("SELECT DISTINCT account_id FROM transactions WHERE removed = 0")}
    rows = [a for a in payload(conn)["accounts"] if a["id"] in used and a["state"] != "duplicate"]
    return [{k: a[k] for k in ("id", "name", "mask", "institution", "kind", "state")}
            for a in sorted(rows, key=lambda a: a["state"] == "hidden")]


# --- agents, MCP and Ask -------------------------------------------------------------------------------------------------

SPOKEN = ("message", "messages", "error", "errors", "error_message", "label", "text", "lines")   # sentences that can name a bank


def _hidden_link(k: str, v: Any, ids: set[str]) -> bool:
    """A car's or home's link to a hidden loan, by hand or synced."""
    return (k == "linked_account_id" and v in ids) or (k == "linked_loan_id" and f"manual:{v}" in ids)


def for_agents(conn: sqlite3.Connection, answer: Any) -> Any:
    """An agent tool's answer without the accounts the owner hid: no row, id, name or balance of one, nor of a bank whose
    every account is hidden. The figures never counted them (the reads leave them out); this takes out what the owner's own
    `finance status` and sync results still list. Unchanged when nothing is hidden."""
    ids = hidden(conn)
    if not ids:
        return answer
    items: dict[str, list[bool]] = {}
    names: dict[str, str] = {}
    for r in conn.execute("SELECT a.account_id, a.item_id, i.institution_name FROM accounts a "
                          "JOIN items i ON i.item_id = a.item_id"):
        items.setdefault(r[1], []).append(r[0] in ids)
        names[r[1]] = r[2] or ""
    gone = {i for i, flags in items.items() if all(flags)}
    shown = {names[i] for i in items if i not in gone}
    words = sorted({names[i] for i in gone if names[i] and names[i] not in shown}, key=len, reverse=True)

    def mine(x: Any) -> bool:
        if isinstance(x, str):
            return x in ids or x in gone
        return isinstance(x, dict) and (any(isinstance(x.get(k), str) and x[k] in ids for k in ("account_id", "id", "nw_id"))
                                        or (isinstance(x.get("item_id"), str) and x["item_id"] in gone))

    def spoken(s: Any) -> Any:
        if isinstance(s, list):
            return [spoken(x) for x in s]
        if isinstance(s, str):
            for w in words:
                s = s.replace(w, "a hidden account's bank")
        return s

    def walk(x: Any) -> Any:
        if isinstance(x, list):
            return [walk(v) for v in x if not mine(v)]
        if not isinstance(x, dict):
            return x
        out = {k: None if _hidden_link(k, v, ids) else walk(v) for k, v in x.items()
               if k not in ("excluded_account_count", "excluded_transaction_count", "loan_hidden") and k not in ids and k not in gone}
        for k in ("policy", "account_policy"):
            if isinstance(out.get(k), dict) and "accounts" in out[k]:
                out[k] = {**out[k], "accounts": []}       # the counts stay; the names don't
        return {k: spoken(v) if k in SPOKEN else v for k, v in out.items()}
    return walk(answer)


def agent_payload(conn: sqlite3.Connection) -> dict[str, Any]:
    """finance_account_visibility: the accounts that count, by name, and how many don't. Never which."""
    p = payload(conn)
    return {"counted": [{k: a[k] for k in ("name", "mask", "institution", "kind")} for a in p["accounts"]
                        if a["state"] == "counted"],
            "hidden_count": p["counts"]["hidden"], "duplicate_count": p["counts"]["duplicate"]}


STATE_WORDS = {"counted": "counted", "hidden": "hidden everywhere", "duplicate": "duplicate, not counted"}


def text(p: dict[str, Any]) -> str:
    c = p["counts"]
    lines = [f"{c['counted']} counted, {c['hidden']} hidden everywhere, {c['duplicate']} duplicate"]
    for a in p["accounts"]:
        other = a.get("duplicate_of")
        extra = "" if not other else " (its other copy is hidden)" if other["hidden"] else \
            f" (the {'SimpleFIN' if a['pair']['plaid'] == a['id'] else 'Plaid'} copy counts)"
        lines.append(f"  {a['name'] or '?'} ••{a['mask'] or '----'}  {a['institution'] or '?'}  "
                     f"{STATE_WORDS[a['state']]}{extra}  {a['id']}")
    return "\n".join(lines)


def summary_text(p: dict[str, Any]) -> str:
    n, hidden, dup = len(p["counted"]), p["hidden_count"], p["duplicate_count"]
    return "\n".join([f"{n} account{'s' if n != 1 else ''} counted, {hidden} hidden everywhere, {dup} duplicate",
                      *(f"  {a['name'] or '?'} ••{a['mask'] or '----'}  {a['institution'] or '?'}" for a in p["counted"])])
