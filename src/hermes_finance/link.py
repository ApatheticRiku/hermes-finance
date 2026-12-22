"""Plaid Link flows: new-Item link token, exchange (one login per Item), update-mode reconnect.

Slot safety (Plaid Trial = 10 Items for the life of the account):
  * new link tokens are refused once 10 Items have been exchanged (removed ones still count);
  * each *login* is its own Item: a second, different login at a bank that is already connected is stored normally;
  * a suspected duplicate is never exchanged: Link's accounts (mask, name, subtype) are compared with the accounts of
    every live Item at that bank (and with the accounts Link reported for Items that have not synced yet), and an
    overlap asks the owner first — 409 possible_same_login, nothing sent to Plaid's token exchange;
  * an account without last-4 digits (mask null) cannot be compared, so a login that includes one asks the same
    question whenever another Plaid login exists at that bank, and connects when it is the only one (issue #66);
  * the question is bound to that one attempt: a one-use token issued with the 409, the public token it was asked
    about and the accounts shown. "Connect anyway" must present all three; a different or stale answer is refused;
  * one Link completion is one `link_attempts` row (`completion` = SHA-256 of its public token): a repeated
    submission, a decline, a lapse or a retry never adds a second possible-slot count;
  * only the owner decides an overlap (two logins can share a joint account). After the exchange, the Item is
    activated on the evidence Plaid itself reports (/item/get and /accounts/get), never on browser-posted metadata:
    a failed lookup, or a provider overlap whose evidence differs from what the owner approved, leaves the Item
    stored as 'pending_verification' — with its credential saved — and it does not sync into totals until resolved;
  * Reconnect uses update mode (link token with access_token) and never calls exchange. A pending Item cannot be
    update-mode reconnected or activated through /api/reconnected: only Check again (/api/exchange/verify) resolves it;
  * a pending Item's token never enters the active journal (data/tokens.backup.jsonl). It stays in
    data/tokens.pending.jsonl until the Item is activated: Check again keeps a durable pending copy, commits the
    verification, and only then writes the active record and clears the pending line, so an interrupted or rejected
    activation is never published as active. Cancel deletes the raw token from the database (a marker takes its place)
    and from both recovery journals, keeping the row and its slot: nothing is revoked at Plaid, and nothing can
    restore it as active;
  * demo mode (first-run "Try demo", TASK-18) only ever talks to Plaid Sandbox: with a client for any other
    environment, no link token is made, nothing is exchanged and no pending Item is verified, so no Production Item
    can appear.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import hmac
import json
import logging
import os
import secrets
import sqlite3
import tempfile
import threading
from datetime import datetime, timedelta, timezone

from . import classify, config, filelock, logos, prefs
from .db import now, slots_used
from .plaid import PlaidClient, PlaidError
from .sync import PENDING_VERIFICATION, sync_item

log = logging.getLogger(__name__)

_exchange_lock = threading.Lock()  # serialize exchanges: a double-click must not race the comparison

# Cross-process guard for the two token journals. The Hermes plugin's `finance_sync` sweeps the same data/ from the
# gateway process, so a per-process threading.Lock is not enough: a sweep and an append from two processes could
# otherwise lose a recovery record (a rewrite built from a list read before the other side's append). Lock order is
# always `_exchange_lock` first, then this file lock, and nothing takes `_exchange_lock` while holding the file lock.
_journal_lock_state = threading.local()


@contextlib.contextmanager
def _journal_file_lock():
    """Exclusive cross-process lock on data/.tokens.lock around a journal read-modify-write (re-entrant per thread, so
    a sweep can call the same append/rewrite helpers it holds the lock for). The OS backend is chosen in
    `filelock`: `fcntl.flock` on POSIX, `msvcrt.locking` on Windows, so importing this module never needs a Unix-only
    module (round-8 Major 1)."""
    depth = getattr(_journal_lock_state, "depth", 0)
    if depth:
        _journal_lock_state.depth = depth + 1
        try:
            yield
        finally:
            _journal_lock_state.depth = depth
        return
    path = config.data_dir() / ".tokens.lock"
    config.ensure_data_dir(path.parent)
    # O_NOFOLLOW where the OS has it: a symlink planted at the lock path must not redirect the lock to another file.
    fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        filelock.acquire(fd)
        _journal_lock_state.depth = 1
        try:
            yield
        finally:
            _journal_lock_state.depth = 0
            filelock.release(fd)
    finally:
        os.close(fd)


MAX_REPORTED_ACCOUNTS = 100        # browser-posted metadata is untrusted: keep the stored copy small
MAX_TEXT = 120
MAX_MASK = 8                       # a Plaid mask is a short display suffix ("1234"), never free text
MAX_SUBTYPE = 40
MAX_OWNER = 200
CHALLENGE_TTL_MINUTES = 30         # how long a possible_same_login question can be answered
SNAPSHOT_TTL_DAYS = 30             # unsynced comparison data is dropped after this long (the Item keeps its slot)
DECLINED_TOKEN = "declined-no-token"   # what items.access_token holds after Cancel: the row and its slot stay, the
                                       # credential does not (and no recovery record may keep it either)


class LinkRefused(Exception):
    def __init__(self, message: str, status: int = 409, code: str | None = None,
                 extra: dict | None = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.extra = dict(extra or {})


def _hash(value: str) -> str:
    return hashlib.sha256(str(value).encode()).hexdigest()


def _expires_at(minutes: int = CHALLENGE_TTL_MINUTES) -> str:
    return (datetime.now(timezone.utc) + timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _days_ago(days: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _text(value, limit: int = MAX_TEXT) -> str:
    """A metadata string as stored: trimmed, bounded, and only ever a string (browser-posted metadata is untrusted)."""
    return value.strip()[:limit] if isinstance(value, str) else ""


def _mask(value) -> str:
    """A Plaid account mask as compared and stored: letters/digits only, at most MAX_MASK of them. Anything longer or
    stranger is not a display suffix and is not kept (an empty mask is never matched)."""
    if not isinstance(value, str):
        return ""
    return "".join(c for c in value if c.isascii() and c.isalnum())[:MAX_MASK]


def _append_jsonl(path, record: dict) -> None:
    """Append one fsync'd, 0600 JSON line, under the cross-process journal lock."""
    with _journal_file_lock():
        config.ensure_data_dir(path.parent)
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, (json.dumps(record, sort_keys=True) + "\n").encode())
            os.fsync(fd)
        finally:
            os.close(fd)
        os.chmod(path, 0o600)


def _fsync_path(path) -> None:
    """fsync an existing journal file. Its bytes may be visible while an earlier fsync reported failure, so presence
    alone is not durability.

    Opened for writing, and never created or truncated. On Windows `os.fsync` is `_commit`/`FlushFileBuffers`, which
    needs a handle with GENERIC_WRITE, so a read-only descriptor made every Check again and Connect anyway answer 500
    `token_journal_failed` (round-8b, security Low F1)."""
    fd = os.open(path, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _fsync_dir(path) -> None:
    """Make a journal's directory entry durable, where the OS allows fsyncing a directory.

    Windows cannot open a directory. A filesystem that refuses the call (EINVAL / ENOTSUP) cannot do better, and the
    file's own fsync stands. Any other error propagates: a durability claim must not be silently dropped (round-9
    Major). That includes the directory open: swallowing EIO there made a failed fsync look successful, so the sweep
    counted the active journal's rename as durable and trimmed the pending recovery copy. EACCES / EPERM propagate
    too: this process created the data directory and writes both journals in it, so a refusal to open it read-only is
    a real error, not a host limitation."""
    if os.name == "nt":
        return
    unsupported = (errno.EINVAL, getattr(errno, "ENOTSUP", None), getattr(errno, "EOPNOTSUPP", None))
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError as e:
        if e.errno not in unsupported:
            raise
        return          # a host that cannot open a directory for fsync: the file's own fsync stands
    try:
        os.fsync(fd)
    except OSError as e:
        if e.errno not in (errno.EINVAL, getattr(errno, "ENOTSUP", None), getattr(errno, "EOPNOTSUPP", None)):
            raise
    finally:
        os.close(fd)


def _ensure_journal_line(path, record: dict) -> None:
    """Make this Item's record durable in one journal, whether this call appends it or an earlier failed write left
    the line readable.

    A readable line is not necessarily a durable one: `_append_jsonl` writes before it fsyncs, so an fsync error
    leaves the bytes visible while the caller was told the write failed. A retry must fsync the existing line (and
    the directory entry, where that applies) before the record may stand as a recovery copy (round-8 Major 2)."""
    with _journal_file_lock():
        if not _has_line(path, record.get("item_id")):
            _append_jsonl(path, record)
        else:
            _fsync_path(path)
        _fsync_dir(path.parent)


def _has_line(path, item_id: str) -> bool:
    """Whether this journal already holds a record for that Item (a line this code can't read never matches)."""
    for line in _journal_lines(path):
        try:
            if json.loads(line).get("item_id") == item_id:
                return True
        except ValueError:
            continue
    return False


def backup_token(record: dict) -> None:
    """The active journal (data/tokens.backup.jsonl): written once the Item is active in the database. Idempotent per
    Item: the sweep may have promoted this very record from the pending journal just before the caller got here. A
    repeat call re-fsyncs the existing line, because a readable line may be the leftover of a write that reported
    failure (round-8 Major 2)."""
    _ensure_journal_line(config.token_backup_path(), record)


def backup_pending_token(record: dict) -> None:
    """The pending-recovery journal (data/tokens.pending.jsonl): the token an exchange just returned, written before
    any further provider call and kept separate from the active journal until the Item is stored. Idempotent per Item
    (and the repeat re-fsyncs, as `backup_token` does)."""
    _ensure_journal_line(config.pending_token_path(), {**record, "state": "pending"})


def _ensure_pending_token(record: dict) -> None:
    """Make sure the pending journal holds a durable copy of this Item's token before an activation commits (round-7
    Major): the active journal is only written after the commit, so until then this line is what journal-only recovery
    restores — and it restores as `pending_verification`, never as active. A repeat also fsyncs an existing line: only
    a confirmed durable copy may let the activation proceed (round-8 Major 2)."""
    _ensure_journal_line(config.pending_token_path(), {**record, "state": "pending"})


def clear_pending_token(item_id: str) -> None:
    """Drop that Item's record from the pending journal (its row is in the database now). Rewritten atomically."""
    _drop_journal_lines(config.pending_token_path(), item_id)


def clear_backup_token(item_id: str) -> None:
    """Drop that Item's record from the active journal (a declined pending Item's row and slot stay; its credential
    does not, and no recovery record may bring it back). Rewritten atomically."""
    _drop_journal_lines(config.token_backup_path(), item_id)


def _journal_lines(path) -> list[str]:
    try:
        return path.read_text().splitlines()
    except FileNotFoundError:
        return []


def _rewrite_journal(path, lines: list[str]) -> None:
    """Write these lines to `path` atomically (0600), the way clear_pending_token always has. Under the cross-process
    journal lock: the caller decided what to keep from a read that must not be interleaved with another process."""
    with _journal_file_lock():
        fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
        try:
            with os.fdopen(fd, "w") as f:
                f.write("".join(line + "\n" for line in lines))
                f.flush()
                os.fsync(f.fileno())
            os.chmod(tmp_name, 0o600)
            os.replace(tmp_name, path)
            _fsync_dir(path.parent)   # the rename must be durable before the caller drops the record's other copy
        finally:
            for leftover in (tmp_name,):
                try:
                    os.unlink(leftover)
                except FileNotFoundError:
                    pass


def _unlink_stale_journal_temps(path) -> None:
    """Remove a journal rewrite's temporary file that a crash left behind (the process was killed between the temp
    file's fsync and `os.replace`). Such a file is never a source of truth, and it holds a full copy of the journal:
    left alone it would outlive a Cancel that cleared the real files (security L2). Under the file lock, so a live
    process cannot be in the middle of the rewrite whose temp file this removes."""
    with _journal_file_lock():
        for leftover in path.parent.glob(f".{path.name}.*.tmp"):
            try:
                leftover.unlink()
            except FileNotFoundError:
                pass
            except OSError as e:   # still unreadable/undeletable: the next sweep retries
                log.warning("stale journal temp file %s could not be removed: %s", leftover.name, e)


def _drop_journal_lines(path, item_id: str) -> None:
    """Remove that Item's lines from one journal, keeping every line this code can't read (it may be someone's
    recovery record). Nothing to do, and no write, when the Item has no line. The read and the rewrite share one
    cross-process lock, so an append from another process can't slip between them."""
    with _journal_file_lock():
        lines = _journal_lines(path)
        keep = []
        for line in lines:
            try:
                if json.loads(line).get("item_id") != item_id:
                    keep.append(line)
            except ValueError:
                keep.append(line)   # never silently drop a line this code can't read: it may be someone's recovery record
        if len(keep) != len(lines):
            _rewrite_journal(path, keep)


def sweep_pending_journal(conn: sqlite3.Connection) -> None:
    """Reconcile both token journals with the database.  (L5: a crash between the DB commit and the journal swap leaves
    a line nothing used to remove.)  An Item that is stored *active* gets its active-journal record first (unless it is
    already there) and then loses its pending line; a removed (declined) Item's line is dropped; an Item still
    pending_verification keeps its line — that line is its only recovery copy until activation. Call under
    `_exchange_lock`; the file operations themselves also hold the cross-process `data/.tokens.lock`, because the
    Hermes plugin's `finance_sync` sweeps the same directory from another process (security N1).

    Two leftovers a crash (or an older build) can leave in the active journal are repaired too: a stale rewrite temp
    file is removed (it is never a source of truth), and a line whose Item is still pending_verification moves to the
    pending journal — or is dropped when that already has a line for the Item — so a pre-round-4 build cannot leave a
    pending Item's raw token in the active journal (security L2 and L6).

    One sweep can do both at once (promote an Item out of the pending journal *and* migrate another Item's line out of
    the active one), and the two directions want opposite orders: a migrated line must be in the pending journal before
    it leaves the active one, a promoted record must be in the active journal before its pending line goes. So both
    destinations are written before either source is trimmed, and the final active journal is one list that still
    contains every promotion (round-6 Major 1a). Until that write succeeds its pending lines are kept, so a token is
    never without a recovery copy."""
    with _journal_file_lock():   # one read-modify-write across both files: another process must not interleave (N1)
        _sweep_pending_journal(conn)


def _sweep_pending_journal(conn: sqlite3.Connection) -> None:
    path = config.pending_token_path()
    active_path = config.token_backup_path()
    _unlink_stale_journal_temps(path)
    _unlink_stale_journal_temps(active_path)
    pending_lines = _journal_lines(path)
    active_lines = _journal_lines(active_path)

    def row_for(item_id, columns="status, removed_at"):
        return (conn.execute(f"SELECT {columns} FROM items WHERE item_id=?", (item_id,)).fetchone()
                if item_id else None)

    # 0. A removed Item still pending_verification (a round-3 build's decline only set removed_at) must not keep a
    #    raw credential (security R2). Scrub the row first; its lines are dropped below whether or not that write
    #    worked: an "active" recovery record must never outlive a decline, even when the database write fails.
    removed_pending = {r["item_id"] for r in conn.execute(
        "SELECT item_id FROM items WHERE status=? AND removed_at IS NOT NULL", (PENDING_VERIFICATION,))}
    scrub = {r["item_id"] for r in conn.execute(
        "SELECT item_id FROM items WHERE status=? AND removed_at IS NOT NULL "
        "AND COALESCE(access_token, '') NOT IN ('', ?)", (PENDING_VERIFICATION, DECLINED_TOKEN))}
    if scrub:
        try:
            with conn:
                conn.execute("PRAGMA secure_delete = ON")
                conn.executemany(
                    "UPDATE items SET access_token=? WHERE item_id=? AND status=? AND removed_at IS NOT NULL",
                    [(DECLINED_TOKEN, item_id, PENDING_VERIFICATION) for item_id in sorted(scrub)])
        except sqlite3.Error as e:
            log.error("could not scrub a removed pending item's token while sweeping: %s", e)

    # 1. A pending Item's line belongs in the pending journal (a round-3 build wrote every stored Item to the active
    #    one). The pending journal gains those lines before the active journal loses them.
    pending_ids = set()
    for line in pending_lines:
        try:
            pending_ids.add(json.loads(line).get("item_id"))
        except ValueError:
            pass
    keep_active, moved = [], []
    for line in active_lines:
        try:
            record = json.loads(line)
        except ValueError:
            keep_active.append(line)   # never silently drop a line this code can't read
            continue
        item_id = record.get("item_id")
        if item_id in removed_pending:
            continue                   # declined: no recovery record may keep its credential
        row = row_for(item_id)
        if row is None or row["removed_at"] is not None or row["status"] != PENDING_VERIFICATION:
            keep_active.append(line)
            continue
        # the Item never became active: the active journal is the wrong home for its token
        if item_id not in pending_ids:
            kept = {k: record.get(k) for k in ("item_id", "access_token", "institution_id", "institution_name",
                                               "created_at")}
            kept["state"] = "pending"
            moved.append(json.dumps({k: v for k, v in kept.items() if v is not None}, sort_keys=True))
            pending_ids.add(item_id)
    if moved:
        try:
            _rewrite_journal(path, pending_lines + moved)
        except OSError as e:
            # nothing lost and nothing trimmed: the active journal still holds those moves, the next sweep retries
            log.error("pending token journal write failed while sweeping: %s", e)
            return
        pending_lines = pending_lines + moved

    # 2. What the pending journal keeps, and which of its records the active journal gains.
    active_ids = set()
    for line in keep_active:
        try:
            active_ids.add(json.loads(line).get("item_id"))
        except ValueError:
            pass
    keep, promoted = [], []
    active_recheck = False   # a pending copy would be dropped on an existing active line that may not be durable
    for line in pending_lines:
        try:
            record = json.loads(line)
        except ValueError:
            keep.append(line)
            continue
        item_id = record.get("item_id")
        row = row_for(item_id, "access_token, status, removed_at")
        if row is None:
            keep.append(line)                                  # not stored yet: still the token's recovery copy
        elif row["removed_at"] is not None:
            pass                                               # declined or removed: no recovery record may keep it
        elif row["status"] == PENDING_VERIFICATION:
            keep.append(line)                                  # its only recovery copy until activation
        elif not row["access_token"] or row["access_token"] == DECLINED_TOKEN:
            pass
        elif item_id in active_ids:
            active_recheck = True   # its active line is readable; the fsync that would make it durable is checked below
        else:
            record = {k: record.get(k) for k in ("item_id", "access_token", "institution_id", "institution_name",
                                                 "created_at")}
            record["access_token"] = row["access_token"]
            promoted.append(json.dumps({k: v for k, v in record.items() if v is not None}, sort_keys=True))
            active_ids.add(item_id)

    # 3. One final active journal, every promotion included. Written before any pending line is dropped: if it fails,
    #    each promoted Item still has its pending line as its recovery copy.
    final_active = keep_active + promoted
    rewrote_active = False
    if moved or promoted or len(final_active) != len(active_lines):
        try:
            _rewrite_journal(active_path, final_active)
        except OSError as e:
            log.error("active token journal rewrite failed while sweeping: %s", e)
            return
        rewrote_active = True
    # 3b. A pending copy dropped because the active journal already holds that Item (a post-commit promotion warning:
    #     the bytes landed but the fsync that would have confirmed them failed) is dropped only after the active
    #     destination is durable in THIS sweep. If that fsync fails, the pending copy stays (round-8 Major 2).
    if active_recheck and not rewrote_active:
        try:
            _fsync_path(active_path)
            _fsync_dir(active_path.parent)
        except OSError as e:
            log.error("active token journal fsync failed while sweeping: %s", e)
            return
    # 4. Only now trim what the active journal (or a decline) took over.
    if len(keep) != len(pending_lines):
        try:
            _rewrite_journal(path, keep)
        except OSError as e:   # the next sweep retries: every line that stayed is already where it belongs
            log.error("pending token journal rewrite failed while sweeping: %s", e)


def sweep_journals(conn: sqlite3.Connection) -> None:
    """Reconcile the token journals with the database, taking the exchange lock for the caller (a sync tick can call
    this without knowing about Link): see `sweep_pending_journal`."""
    with _exchange_lock:
        sweep_pending_journal(conn)


def _insert_attempt(conn, outcome, inst_id, inst_name, item_id=None, error=None, accounts=None,
                    completion=None) -> int:
    """One link_attempts row on the caller's transaction (the exchange path writes it with the Item, atomically).
    `completion` is the one-way id of the Link result this row belongs to (one row per completion, for slot counting)."""
    cur = conn.execute(
        """INSERT INTO link_attempts (created_at, institution_id, institution_name, outcome, item_id, error, accounts,
               completion) VALUES (?,?,?,?,?,?,?,?)""",
        (now(), inst_id, inst_name, outcome, item_id, error,
         json.dumps(accounts) if accounts is not None else None, completion))
    return cur.lastrowid


def _record_attempt(conn, outcome, inst_id, inst_name, item_id=None, error=None, accounts=None,
                    completion=None) -> int:
    with conn:
        return _insert_attempt(conn, outcome, inst_id, inst_name, item_id, error, accounts, completion)


def _evidence_digest(connections: list[str], keys: list[dict], undigited: list[dict], logins: list[str]) -> str:
    """What the owner was shown with the 409: the existing connection(s) the overlapping accounts were found on
    (stable identity: each account's mask bound to that connection's item_id) and those connections' labels. Account
    display names are left out on purpose: Plaid may word the same account differently in Link's metadata and in
    /accounts/get, while the connection it belongs to does not change.

    Accounts without digits have only their names to go by, so those are bound (a differently worded one asks again,
    which is the safe side), together with every login they could belong to: a login added since is a new question."""
    evidence = {"connections": sorted(connections), "accounts": sorted([k["mask"], k["item_id"]] for k in keys)}
    if undigited and logins:
        evidence["no_digits"] = sorted(" ".join(a["name"].split()).casefold() for a in undigited)
        evidence["logins"] = sorted(logins)
    return _hash(json.dumps(evidence, sort_keys=True, separators=(",", ":")))


def _issue_challenge(conn, attempt_id: int, public_token: str | None, digest: str, owner: str | None) -> str:
    """A one-use, short-lived token bound to that attempt, its public token and the evidence shown. Only its hash is
    stored; it is returned to the page once, with the 409. Transaction-neutral: the caller commits."""
    token = secrets.token_urlsafe(32)
    conn.execute(
        """UPDATE link_attempts SET challenge_hash=?, challenge_expires_at=?, public_token_hash=?, evidence_hash=?,
               owner=? WHERE id=?""",
        (_hash(token), _expires_at(), _hash(public_token) if public_token is not None else None,
         digest, _text(owner, MAX_OWNER) or None, attempt_id))
    return token


def _require_match(conn, row: sqlite3.Row, attempt_token, public_token, digest, owner, code: str) -> sqlite3.Row:
    """That confirmation is for this attempt, this public token and the evidence shown, from the same session, in time
    and not answered before. Anything else is refused before the public token is used."""
    # a stored Item is asked about again from its own row: connecting the bank again would add a second Item
    step = "Use Check again on Accounts" if row["outcome"] == "exchanged_pending" else "Connect the bank again"
    # expiry first: a question that lapsed says so even though settling it also closed it ("already answered")
    if row["challenge_expires_at"] and row["challenge_expires_at"] < now():
        raise LinkRefused(f"The question expired before it was answered. {step}.", 409,
                          code="overlap_confirmation_expired")
    if row["settled_how"] is not None:
        raise LinkRefused(f"That question was already answered. {step} to be asked once more.",
                          409, code=code)
    if (not attempt_token or not row["challenge_hash"]
            or not hmac.compare_digest(str(row["challenge_hash"]), _hash(attempt_token))):
        raise LinkRefused(f"This confirmation does not belong to the question that was asked. {step}.",
                          409, code=code)
    if (public_token is not None and row["public_token_hash"]
            and not hmac.compare_digest(str(row["public_token_hash"]), _hash(public_token))):
        raise LinkRefused("This confirmation was for a different Link result. Connect the bank again.", 409, code=code)
    if row["evidence_hash"] and not hmac.compare_digest(str(row["evidence_hash"]), digest):
        raise LinkRefused(f"The accounts shown changed since the question was asked. {step}.",
                          409, code=code)
    if row["owner"] and row["owner"] != (owner or ""):
        raise LinkRefused(f"This question was asked in another signed-in session. {step}.",
                          409, code=code)
    return row


def _settle(conn, attempt_id: int, how: str, completion: str | None = None) -> None:
    """Settle on the caller's transaction (the exchange path settles with the Item insert, atomically). The binding
    material goes with it: the one-use token's hash, the owner fingerprint and the evidence digest are only needed
    while the question is open. `completion` also settles every earlier question row for the same Link result, so a
    repeat or a retry cannot leave one open (and counted) behind a confirmation."""
    ts = now()
    ids = [attempt_id]
    if completion:
        ids += [r[0] for r in conn.execute(
            "SELECT id FROM link_attempts WHERE completion=? AND outcome='possible_same_login' AND id<>?",
            (completion, attempt_id))]
    for row_id in ids:
        conn.execute("UPDATE link_attempts SET settled_at=?, settled_how=?, accounts=NULL, owner=NULL, "
                     "challenge_hash=NULL, public_token_hash=NULL, evidence_hash=NULL WHERE id=?", (ts, how, row_id))


def _settle_completion(conn, completion: str, how: str = "superseded") -> None:
    """Settle every earlier question for one Link completion, on the caller's transaction. Called when the Item for that
    completion is inserted: the Item counts the slot, so an earlier question must neither keep counting a possible one
    nor stay answerable. That includes a question the owner had already declined or that had lapsed: before, only an
    open one was settled and the possible-slot warning went away by joining on the completion key — which a backup
    strips — so a restored database counted it again (round-6 Major 2). The settled state is what carries the fact, so
    it has to be written for every one of them."""
    conn.execute(
        "UPDATE link_attempts SET settled_at=?, settled_how=?, accounts=NULL, owner=NULL, challenge_hash=NULL, "
        "public_token_hash=NULL, evidence_hash=NULL "
        "WHERE outcome='possible_same_login' AND completion=? "
        "AND COALESCE(settled_how, '') NOT IN ('confirmed', 'superseded')", (now(), how, completion))


def _challenge_live(row: sqlite3.Row | None) -> bool:
    """That row still holds an open, unexpired question (the only case that needs its one-use token to answer)."""
    return bool(row is not None and row["challenge_hash"] and row["settled_how"] is None
                and not (row["challenge_expires_at"] and row["challenge_expires_at"] < now()))


def _question_row(conn: sqlite3.Connection, public_token: str, completion: str) -> sqlite3.Row | None:
    """The row of this Link completion's pre-exchange question, if one was asked (settled or not: a repeat of the same
    completion reuses it instead of adding a second possible-slot count). A row from before v28 has no completion key;
    its stored public-token hash still answers for it while the question is open."""
    return conn.execute(
        "SELECT * FROM link_attempts WHERE outcome='possible_same_login' AND item_id IS NULL "
        "AND (completion=? OR (completion IS NULL AND public_token_hash=?)) ORDER BY id DESC LIMIT 1",
        (completion, _hash(public_token))).fetchone()


def _expire_comparison(conn: sqlite3.Connection) -> None:
    """Drop what a comparison no longer needs, keeping every slot-accounting row: an unanswered question past its
    lifetime becomes 'expired' (and keeps the slot warning), an Item's stored snapshot goes once its accounts are
    synced, and an unsynced snapshot older than SNAPSHOT_TTL_DAYS goes too. Expiring also drops the question's binding
    material (its token hash, the owner fingerprint and the evidence digest); the row and its completion key stay."""
    ts = now()
    with conn:
        conn.execute(
            "UPDATE link_attempts SET settled_at=?, settled_how='expired', accounts=NULL, owner=NULL, challenge_hash=NULL, "
            "public_token_hash=NULL, evidence_hash=NULL "
            "WHERE outcome='possible_same_login' AND settled_how IS NULL "
            "AND challenge_expires_at IS NOT NULL AND challenge_expires_at < ?", (ts, ts))
        conn.execute(
            "UPDATE link_attempts SET accounts=NULL WHERE accounts IS NOT NULL AND item_id IS NOT NULL "
            "AND EXISTS (SELECT 1 FROM accounts a WHERE a.item_id = link_attempts.item_id)")
        conn.execute("UPDATE link_attempts SET accounts=NULL WHERE accounts IS NOT NULL AND created_at < ?",
                     (_days_ago(SNAPSHOT_TTL_DAYS),))


def _clear_snapshot_if_verified(conn: sqlite3.Connection, item_id: str) -> None:
    with conn:
        conn.execute(
            "UPDATE link_attempts SET accounts=NULL WHERE item_id=? AND accounts IS NOT NULL "
            "AND EXISTS (SELECT 1 FROM accounts WHERE item_id=?)", (item_id, item_id))


def live_accounts(conn: sqlite3.Connection, institution_id: str,
                  exclude_item_id: str | None = None) -> list[sqlite3.Row]:
    """The accounts of every connected (non-removed) Item at one institution: what a new link is compared with."""
    q = ("""SELECT a.item_id, a.mask, a.name, a.subtype FROM accounts a JOIN items i ON i.item_id = a.item_id
            WHERE i.institution_id=? AND i.removed_at IS NULL""")
    args: list = [institution_id]
    if exclude_item_id:
        q, args = q + " AND a.item_id <> ?", args + [exclude_item_id]
    return conn.execute(q, args).fetchall()


def link_accounts(metadata_accounts: list[dict]) -> list[dict]:
    """The accounts Link reported, reduced to what tells one login from another: name, mask and subtype. No ids;
    an account without a mask is dropped (there is nothing to compare it with; see accounts_without_digits)."""
    out: list[dict] = []
    for meta in metadata_accounts or []:
        if not isinstance(meta, dict):
            continue
        mask = _mask(meta.get("mask"))
        if not mask:
            continue
        out.append({"name": _text(meta.get("name"), MAX_TEXT), "mask": mask,
                    "subtype": _text(meta.get("subtype"), MAX_SUBTYPE)})
        if len(out) >= MAX_REPORTED_ACCOUNTS:
            break
    return out


def accounts_without_digits(accounts: list[dict]) -> list[dict]:
    """The accounts of a login (as Link or Plaid reports them) that carry no usable mask, so no comparison can say
    whether an existing login already has them. Never cut short: missing one would connect the login unasked."""
    return [{"name": _text(a.get("name"), MAX_TEXT), "mask": "", "subtype": _text(a.get("subtype"), MAX_SUBTYPE)}
            for a in accounts if isinstance(a, dict) and not _mask(a.get("mask"))]


def other_logins(conn: sqlite3.Connection, institution_id: str, institution_name: str | None,
                 exclude_item_id: str | None = None) -> list[str]:
    """The item_ids of every other Plaid login at this bank, pending ones included, oldest first. Read from `items`,
    not from the known accounts: a login whose accounts have no digits, or were never stored, still exists.

    An Item whose bank Plaid never confirmed (/item/get failed) has no institution id. It counts when its name is this
    bank's, or when either name is missing: asking once too often is safe, connecting a second copy is not."""
    def key(name) -> str:
        return _text(name).casefold()

    name = key(institution_name)
    return [r["item_id"] for r in conn.execute(
                "SELECT item_id, institution_id, institution_name FROM items WHERE provider='plaid' "
                "AND removed_at IS NULL AND item_id IS NOT ? ORDER BY created_at", (exclude_item_id,))
            if r["institution_id"] == institution_id
            or (not r["institution_id"] and (not name or key(r["institution_name"]) in ("", name)))]


def reported_accounts(conn: sqlite3.Connection, institution_id: str,
                      exclude_item_id: str | None = None) -> list[dict]:
    """What Link reported for Items at this bank: stored on the exchanged attempt inside the exchange lock, so a
    second completion in another tab (or a re-link after a failed first sync) is compared with it too. Cleared once
    the Item's accounts are synced (the accounts table then holds them)."""
    q = ("""SELECT la.item_id, la.accounts FROM link_attempts la JOIN items i ON i.item_id = la.item_id
            WHERE la.outcome IN ('exchanged', 'exchanged_pending') AND la.accounts IS NOT NULL
              AND i.institution_id = ? AND i.removed_at IS NULL""")
    args: list = [institution_id]
    if exclude_item_id:
        q, args = q + " AND la.item_id <> ?", args + [exclude_item_id]
    out: list[dict] = []
    for r in conn.execute(q, args):
        try:
            reported = json.loads(r["accounts"])
        except (TypeError, ValueError):
            continue
        if not isinstance(reported, list):
            continue
        for a in reported:
            if isinstance(a, dict):
                out.append({"item_id": r["item_id"], "name": _text(a.get("name")),
                            "mask": _mask(a.get("mask")), "subtype": _text(a.get("subtype"), MAX_SUBTYPE)})
    return out


def known_accounts(conn: sqlite3.Connection, institution_id: str,
                   exclude_item_id: str | None = None) -> list[dict]:
    """Every account a new link at this bank can be compared with: the synced ones and the reported-but-unsynced."""
    out = [{"item_id": a["item_id"], "name": a["name"], "mask": a["mask"], "subtype": a["subtype"]}
           for a in live_accounts(conn, institution_id, exclude_item_id)]
    out.extend(reported_accounts(conn, institution_id, exclude_item_id))
    return out


def find_overlap(conn: sqlite3.Connection, reported: list[dict], institution_id: str, institution_name: str | None,
                 exclude_item_id: str | None = None) -> tuple[list[dict], list[str], str]:
    """-> (the accounts to ask about as display labels, the labels of the connections they may already belong to, the
    evidence digest the question is bound to). Nothing to ask about = the login may be connected.

    An equal mask is an overlap, not proof of the same login: Plaid documents that masks are not unique, and two
    logins at one bank can both see the same joint account. So this only ever asks the owner (nothing is exchanged,
    removed or revoked on the strength of browser-posted metadata). The digest binds the answer to the account *and*
    the existing connection it was found on, so Plaid reporting the same mask on another connection is a new question.

    An account without a mask may be on any other login at the bank, so while there is one it is asked about too.
    """
    from .report import connection_labels   # one source for a connection's display label (report.py)
    labels = connection_labels(conn)
    known = known_accounts(conn, institution_id, exclude_item_id)
    accounts_out: list[dict] = []
    connections_out: list[str] = []
    keys: list[dict] = []
    for meta in reported:
        mask = _mask(meta.get("mask"))
        if not mask:
            continue
        for a in known:
            if mask != _mask(a.get("mask")):
                continue
            entry = {"name": _text(meta.get("name")) or _text(a.get("name")) or "Account", "mask": mask}
            if entry not in accounts_out:
                accounts_out.append(entry)
            label = labels.get(a.get("item_id"))
            if label and label not in connections_out:
                connections_out.append(label)
            keys.append({"mask": mask, "item_id": a.get("item_id")})
            break
    undigited = accounts_without_digits(reported)
    logins = other_logins(conn, institution_id, institution_name, exclude_item_id) if undigited else []
    if logins:
        for a in undigited:
            entry = {"name": a["name"] or "Account", "mask": ""}
            if entry not in accounts_out:
                accounts_out.append(entry)
        connections_out.extend(label for label in dict.fromkeys(labels[i] for i in logins)
                               if label not in connections_out)
    return accounts_out, connections_out, _evidence_digest(connections_out, keys, undigited, logins)


def _provider_evidence(client: PlaidClient, access_token: str) -> tuple[str | None, list[dict] | None]:
    """What Plaid itself says about the Item just exchanged: its institution id and its accounts (mask, name and
    subtype only). Either half may be None: a lookup that fails is never filled in from browser-posted metadata.
    Every account is returned: the check must see them all, and only the stored copy is cut (MAX_REPORTED_ACCOUNTS)."""
    inst_id = None
    try:
        candidate = (client.item_get(access_token).get("item") or {}).get("institution_id")
        if isinstance(candidate, str) and candidate:
            inst_id = candidate
    except Exception as e:   # a failed lookup leaves the identity unresolved; it must not cost the token
        log.warning("item/get after exchange failed: %s", e)
    try:
        data = client.accounts_get(access_token)
    except Exception as e:
        log.warning("accounts/get after exchange failed: %s", e)
        return inst_id, None
    raw = data.get("accounts")
    if not isinstance(raw, list):
        return inst_id, None
    return inst_id, [{"name": _text(a.get("name"), MAX_TEXT), "mask": _mask(a.get("mask")),
                      "subtype": _text(a.get("subtype"), MAX_SUBTYPE)}
                     for a in raw if isinstance(a, dict)]


def _connections_label(connections: list[str]) -> str:
    """Every connection the accounts may already be on, in one phrase: the owner decides by these names."""
    return " or ".join(connections) or "an existing connection"


def _overlap_message(label: str) -> str:
    return (f"These accounts may already be connected through {label}. If this is a different login (e.g. a joint "
            f"account), connect it anyway; otherwise use Reconnect. Continuing can count shared accounts twice in "
            f"your totals.")


def demo_guard(conn: sqlite3.Connection, client: PlaidClient) -> None:
    """Demo mode is Sandbox only: refuse before any Plaid call when the client would reach another environment."""
    if prefs.get(conn, "plaid.demo") and (client.settings.env != "sandbox"
                                          or not client.base_url.startswith("https://sandbox.plaid.com")):
        raise LinkRefused("Demo mode only uses Plaid Sandbox, and the saved keys are for Production. To connect real "
                          "banks, choose \u201cConnect real banks\u201d in Settings \u2192 Connections.", 409)


def new_link_token(conn: sqlite3.Connection, client: PlaidClient) -> dict:
    demo_guard(conn, client)
    _expire_comparison(conn)   # opening the connect sheet is the natural moment to drop lapsed comparison data
    used = slots_used(conn)
    if used >= config.SLOT_LIMIT:
        raise LinkRefused(f"All {config.SLOT_LIMIT} Plaid Trial slots are used ({used}/{config.SLOT_LIMIT}, "
                          "estimated); a new bank cannot be connected. Use Reconnect for existing banks.")
    resp = client.link_token_create()
    return {"link_token": resp["link_token"], "expiration": resp.get("expiration")}


def update_link_token(conn: sqlite3.Connection, client: PlaidClient, item_id: str) -> dict:
    item = conn.execute("SELECT access_token, status FROM items WHERE item_id=? AND provider='plaid' AND removed_at IS NULL",
                        (item_id,)).fetchone()
    if not item:
        raise LinkRefused(f"unknown item {item_id!r}", 404)
    if item["status"] == PENDING_VERIFICATION:
        # update mode would prove nothing about the accounts, and /api/reconnected would activate it: Check again does
        raise LinkRefused("This connection is waiting for Plaid to confirm its accounts. Use Check again on Accounts; "
                          "Reconnect would skip that check.", 409, code="verification_pending")
    demo_guard(conn, client)
    resp = client.link_token_create_update(item["access_token"])
    return {"link_token": resp["link_token"], "expiration": resp.get("expiration")}


def _activate_and_sync(conn: sqlite3.Connection, client: PlaidClient, item_id: str, inst_id: str | None,
                       inst_name: str | None, backup_error: Exception | None = None) -> dict:
    """Sync an already-stored Item, then what follows a connect. The snapshot it was compared with is dropped once
    the accounts are in the accounts table."""
    item = conn.execute("SELECT * FROM items WHERE item_id=?", (item_id,)).fetchone()
    result = sync_item(conn, client, item)
    classify.apply(conn)
    _clear_snapshot_if_verified(conn, item_id)
    try:  # the bank's logo (free lookup, then its own site icon once): never fails the connection
        logos.refresh_institution(conn, client, inst_id)
    except Exception as e:
        log.warning("logo lookup failed for %s: %s", inst_id, e)
    out = {"item_id": item_id, "institution_name": inst_name, "sync": result.summary(), "sync_ok": result.ok}
    if backup_error:
        out["warning"] = "token backup file could not be written; token is stored in the DB only"
    return out


def _pending_out(item_id: str, inst_name: str | None) -> dict:
    return {"pending": True, "item_id": item_id, "institution_name": inst_name, "code": "verification_pending",
            "message": "Connected, but Plaid has not confirmed this login's accounts yet. It is not counted in your "
                       "totals until it is checked: use Check again on Accounts."}


def exchange(conn: sqlite3.Connection, client: PlaidClient, public_token: str, metadata: dict | None,
             confirm_overlap: bool = False, attempt_id: int | None = None, attempt_token: str | None = None,
             owner: str | None = None) -> dict:
    """Compare Link's accounts -> exchange -> save the token -> prove what Plaid reports -> store the Item -> sync.

    A bank may hold several logins, so the institution alone cannot say "already connected": Link's accounts decide.
    The comparison runs before the token exchange, as Plaid asks: a suspected duplicate is never exchanged (the
    public token stays unused), and an overlap is a question for the owner, not a decision. A confirmation is bound
    to that question (attempt id, one-use token, the public token and the accounts shown). After the exchange the
    Item is activated only on Plaid's own evidence (/item/get and /accounts/get); until then it is stored as
    'pending_verification' and does not sync.
    """
    inst = (metadata or {}).get("institution") or {}
    inst_id, inst_name = inst.get("institution_id"), inst.get("name")
    accounts = (metadata or {}).get("accounts")
    demo_guard(conn, client)
    with _exchange_lock:
        _expire_comparison(conn)
        sweep_pending_journal(conn)
        if not public_token:
            raise LinkRefused("missing public_token", 400)
        completion = _hash(public_token)   # one Link result = one link_attempts row (one possible-slot count)
        if not inst_id:
            _record_attempt(conn, "rejected", None, inst_name, error="no institution_id in Link metadata",
                            completion=completion)
            raise LinkRefused("Link did not report which institution this is, so the duplicate check "
                              "cannot run; refusing to exchange.", 400)
        if not isinstance(accounts, list) or not accounts:
            _record_attempt(conn, "rejected", inst_id, inst_name, error="no accounts in Link metadata",
                            completion=completion)
            raise LinkRefused("Link did not report the accounts of this login, so an existing connection cannot "
                              "be told apart; refusing to exchange.", 400)
        reported = link_accounts(accounts)
        seen = reported + accounts_without_digits(accounts)
        if not seen:
            _record_attempt(conn, "rejected", inst_id, inst_name, error="no usable accounts in Link metadata",
                            completion=completion)
            raise LinkRefused("Link did not report the accounts of this login, so an existing connection cannot "
                              "be told apart; refusing to exchange.", 400)
        overlaps, connections, digest = find_overlap(conn, seen, inst_id, inst_name)
        if confirm_overlap is not True:
            used = conn.execute("SELECT 1 FROM link_attempts WHERE completion=? AND item_id IS NOT NULL LIMIT 1",
                                (completion,)).fetchone()
            if used:   # that Link result was already exchanged: its one Item exists, submitting it again adds nothing
                raise LinkRefused("That Link result was already exchanged. Open the connect sheet again.",
                                  409, code="link_completion_used")
        confirmed = None
        if confirm_overlap is True:
            row = conn.execute("SELECT * FROM link_attempts WHERE id=?", (attempt_id,)).fetchone() if attempt_id else None
            if row is None or row["outcome"] != "possible_same_login":
                raise LinkRefused("That question is not open any more. Connect the bank again to be asked once more.",
                                  409, code="overlap_confirmation_invalid")
            confirmed = _require_match(conn, row, attempt_token, public_token, digest, owner,
                                       code="overlap_confirmation_invalid")
        elif overlaps:
            label = _connections_label(connections)
            row = _question_row(conn, public_token, completion)
            with conn:
                if row is None:
                    row_id = _insert_attempt(conn, "possible_same_login", inst_id, inst_name, completion=completion)
                else:   # a repeat of the same completion: reopen that row, never add a second possible-slot count
                    row_id = row["id"]
                    conn.execute("UPDATE link_attempts SET settled_at=NULL, settled_how=NULL, accounts=NULL WHERE id=?",
                                 (row_id,))
                token = _issue_challenge(conn, row_id, public_token, digest, owner)
            raise LinkRefused(_overlap_message(label), 409, code="possible_same_login",
                              extra={"overlapping": overlaps, "connection_label": label,
                                     "attempt_id": row_id, "attempt_token": token})

        try:
            resp = client.item_public_token_exchange(public_token)
        except PlaidError as e:
            _record_attempt(conn, "error", inst_id, inst_name, error=e.error_code, completion=completion)
            raise
        access_token, item_id = resp["access_token"], resp["item_id"]
        created = now()
        try:  # before any further provider call: an interruption from here on leaves a recoverable token
            backup_pending_token({"item_id": item_id, "access_token": access_token,
                                  "institution_name": inst_name, "created_at": created})
        except OSError as e:
            # No journal, but SQLite may still be usable: store a non-syncable recovery row holding the token (a
            # pending_verification Item, out of sync and out of totals) plus its slot row, so Plaid's new Item is not
            # lost and its slot is not uncounted. No further provider I/O happens (Major 3 / security L3).
            log.error("pending token journal write failed; storing a recovery row instead: %s", e)
            try:
                with conn:
                    conn.execute(
                        """INSERT INTO items (item_id, institution_id, institution_name, access_token, status, created_at)
                           VALUES (?,?,?,?,?,?)""",
                        (item_id, inst_id, inst_name, access_token, PENDING_VERIFICATION, created))
                    _settle_completion(conn, completion)   # this completion now has an Item: no open question too
                    _insert_attempt(conn, "exchanged_pending", inst_id, inst_name, item_id,
                                    error="token_journal_failed", accounts=reported, completion=completion)
            except sqlite3.Error as db_error:
                log.error("the recovery row could not be stored either: %s", db_error)
                raise LinkRefused(
                    "The bank completed the link, but this app could not save the connection or its recovery "
                    "record. Plaid may have used one connection slot for it. Check Accounts, and add this bank "
                    "again only if the account is still missing: a new Link may use a second slot.",
                    500, code="token_journal_failed") from db_error
            out = _pending_out(item_id, inst_name)
            out["message"] = ("Connected, but the recovery file could not be written, so the app kept the connection "
                              "in its database instead. It is waiting for verification and is not in your totals: "
                              "use Check again or Cancel on Accounts.")
            return out
        # Provider identity and accounts win: browser-posted metadata only asked the question above.
        provider_inst_id, provider_accounts = _provider_evidence(client, access_token)
        stored_inst_id = provider_inst_id   # None stays None: a failed lookup never promotes the posted id
        if provider_inst_id is None or not provider_accounts:
            # incomplete evidence (no identity, or no accounts): stored, but never counted until resolved
            state, question = PENDING_VERIFICATION, None
        else:
            provider_overlaps, provider_connections, provider_digest = find_overlap(
                conn, provider_accounts, stored_inst_id, inst_name)
            if provider_overlaps and (confirmed is None or not confirmed["evidence_hash"]
                                      or not hmac.compare_digest(str(confirmed["evidence_hash"]), provider_digest)):
                # Plaid's evidence is not the evidence the owner approved (another connection, another account, or
                # nothing was approved at all): ask again, and stay out of totals until it is answered
                state, question = PENDING_VERIFICATION, (provider_overlaps, provider_connections, provider_digest)
            else:
                state, question = "active", None
        snapshot = (provider_accounts if provider_accounts is not None else reported)[:MAX_REPORTED_ACCOUNTS]
        pending_question = None
        with conn:   # the Item and the accounts behind it land together (the next link compares with them)
            if confirmed is not None:
                _settle(conn, confirmed["id"], "confirmed", completion=completion)
            else:
                # this completion now has an Item: an earlier question about it (the overlap went away before the
                # retry) is settled by that Item, which counts the slot — never a second possible-slot count
                _settle_completion(conn, completion)
            conn.execute(
                """INSERT INTO items (item_id, institution_id, institution_name, access_token, status, created_at)
                   VALUES (?,?,?,?,?,?)""", (item_id, stored_inst_id, inst_name, access_token, state, created))
            row_id = _insert_attempt(conn, "exchanged" if state == "active" else "exchanged_pending",
                                     stored_inst_id, inst_name, item_id, accounts=snapshot, completion=completion)
            if state != "active" and question is not None:
                token = _issue_challenge(conn, row_id, public_token, question[2], owner)
                pending_question = (row_id, token, question)
        # An active Item's token moves into the active journal only now: the active record is written first, and the
        # pending line goes after it (a crash in between leaves the line the sweep can reconcile). A pending Item's
        # token stays in the pending journal, its only recovery copy, until Check again activates it.
        backup_error = None
        if state == "active":
            try:
                backup_token({"item_id": item_id, "access_token": access_token, "institution_id": stored_inst_id,
                              "institution_name": inst_name, "created_at": created})
            except OSError as e:  # still stored in the DB above; losing the journal copy must not waste the slot
                backup_error = e
                log.error("token backup write failed: %s", e)
            else:
                try:
                    clear_pending_token(item_id)
                except OSError as e:   # the sweep picks it up next time: the active record is already there
                    log.error("pending token journal cleanup failed for %s: %s", item_id, e)
        log.info("exchanged new item %s (%s, %s)", item_id, inst_name, state)
        if state == "active":
            return _activate_and_sync(conn, client, item_id, stored_inst_id, inst_name, backup_error)
        if pending_question is not None:
            row_id, token, (provider_overlaps, provider_connections, _digest) = pending_question
            label = _connections_label(provider_connections)
            raise LinkRefused(_overlap_message(label), 409, code="possible_same_login",
                              extra={"overlapping": provider_overlaps, "connection_label": label,
                                     "attempt_id": row_id, "attempt_token": token, "pending_item_id": item_id})
        return _pending_out(item_id, inst_name)


def verify(conn: sqlite3.Connection, client: PlaidClient, item_id: str, confirm_overlap: bool = False,
           attempt_id: int | None = None, attempt_token: str | None = None, owner: str | None = None) -> dict:
    """Resolve a stored 'pending_verification' Item: ask Plaid for its institution and accounts again, then either
    activate and sync it (no overlap, or an overlap the owner confirms with the bound challenge) or ask about an
    overlap before it is counted. Incomplete evidence leaves it pending. Demo mode refuses a non-Sandbox client before
    any provider I/O, exactly as exchange and a new link token do."""
    with _exchange_lock:
        demo_guard(conn, client)
        _expire_comparison(conn)
        sweep_pending_journal(conn)
        item = conn.execute("SELECT * FROM items WHERE item_id=? AND removed_at IS NULL", (item_id,)).fetchone()
        if item is None:
            raise LinkRefused(f"unknown item {item_id!r}", 404)
        if item["status"] != PENDING_VERIFICATION:
            raise LinkRefused("This connection is already verified.", 409, code="not_pending")
        row = conn.execute("SELECT * FROM link_attempts WHERE item_id=? AND outcome='exchanged_pending' "
                           "ORDER BY id DESC LIMIT 1", (item_id,)).fetchone()
        provider_inst_id, provider_accounts = _provider_evidence(client, item["access_token"])
        if provider_inst_id is None or not provider_accounts:
            raise LinkRefused("Plaid has not confirmed this login's accounts yet, so it stays out of your totals. "
                              "Try Check again in a moment.", 409, code="verification_pending")
        overlaps, connections, digest = find_overlap(
            conn, provider_accounts, provider_inst_id, item["institution_name"], exclude_item_id=item_id)
        if overlaps:
            if row is not None and confirm_overlap is True:
                _require_match(conn, row, attempt_token, None, digest, owner,
                               code="overlap_confirmation_invalid")
            else:
                label = _connections_label(connections)
                if row is None:
                    row_id = _record_attempt(conn, "exchanged_pending", provider_inst_id,
                                             item["institution_name"], item_id)
                    row = conn.execute("SELECT * FROM link_attempts WHERE id=?", (row_id,)).fetchone()
                with conn:
                    token = _issue_challenge(conn, row["id"], None, digest, owner)
                raise LinkRefused(_overlap_message(label), 409, code="possible_same_login",
                                  extra={"overlapping": overlaps, "connection_label": label,
                                         "attempt_id": row["id"], "attempt_token": token,
                                         "pending_item_id": item_id})
        # Keep a durable PENDING recovery copy before the activation commits (round-7 Major): an active-journal record
        # written before the commit would tell journal-only recovery to restore an Item whose verification never
        # committed. The active journal is written only after the commit. A DB-only Item (both journal writes failed at
        # exchange) has no copy at all: this write is its first, so if it fails the activation is refused instead of
        # stranding its token (500 token_journal_failed) — the Item stays pending, out of sync and out of totals, and
        # nothing at Plaid changed. A later Check again heals it once storage works again.
        pending_record = {"item_id": item_id, "access_token": item["access_token"],
                          "institution_id": provider_inst_id, "institution_name": item["institution_name"],
                          "created_at": item["created_at"]}
        try:
            _ensure_pending_token(pending_record)
        except OSError as e:
            log.error("pending token journal write failed for %s: %s", item_id, e)
            raise LinkRefused(
                "This connection was not activated: the app could not write its recovery file, and a connection is "
                "never made active without one. Nothing was changed, and it is still waiting for verification. Try "
                "Check again once this machine's disk is writable.", 500, code="token_journal_failed") from e
        with conn:
            conn.execute("UPDATE items SET status='active', institution_id=? WHERE item_id=?",
                         (provider_inst_id, item_id))
            if row is not None:
                # resolved (the Item counts its slot); its bounded snapshot still answers future comparisons until
                # the first sync stores the accounts (then _activate_and_sync drops it)
                conn.execute("UPDATE link_attempts SET settled_at=?, settled_how='confirmed', accounts=?, "
                             "owner=NULL, challenge_hash=NULL, public_token_hash=NULL, evidence_hash=NULL WHERE id=?",
                             (now(), json.dumps(provider_accounts[:MAX_REPORTED_ACCOUNTS]), row["id"]))
        # The verification is committed: only now may the record be published to the active journal. If that write
        # fails the pending copy stays, the Item is active, and the next sweep promotes it from the DB.
        promoted = True
        try:
            backup_token({"item_id": item_id, "access_token": item["access_token"],
                          "institution_id": provider_inst_id, "institution_name": item["institution_name"],
                          "created_at": item["created_at"]})
        except OSError as e:
            promoted = False
            log.error("active token journal write failed for %s (activation committed; the sweep retries): %s",
                      item_id, e)
        if promoted:
            try:   # its recovery copy now lives in the active journal
                clear_pending_token(item_id)
            except OSError as e:
                log.error("pending token journal cleanup failed for %s: %s", item_id, e)
        log.info("verified pending item %s (%s)", item_id, item["institution_name"])
        out = _activate_and_sync(conn, client, item_id, provider_inst_id, item["institution_name"])
        if not promoted:
            out["warning"] = ("The connection is active. Its pending recovery copy was kept. "
                              "Once storage is writable, use Sync now in the dashboard to retry the recovery write.")
        return out


def _truncate_wal(conn: sqlite3.Connection) -> None:
    """One best-effort `wal_checkpoint(TRUNCATE)` that never waits: `busy_timeout` is 0 for the attempt and restored
    afterwards. Cancel must not hold `_exchange_lock` or SQLite's writer slot while a reader holds a snapshot
    (round-7 N2); a busy result is fine because a later checkpoint truncates."""
    try:
        timeout = conn.execute("PRAGMA busy_timeout").fetchone()[0]
    except sqlite3.Error:
        timeout = 30000
    try:
        conn.execute("PRAGMA busy_timeout = 0")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    except sqlite3.Error as e:
        log.warning("wal checkpoint after a cancelled token failed: %s", e)
    finally:
        try:
            conn.execute(f"PRAGMA busy_timeout = {int(timeout)}")
        except sqlite3.Error:
            pass


def _scrub_removed_pending(conn: sqlite3.Connection, item_id: str) -> bool:
    """Delete a raw credential an older build left on an already-removed pending Item (security R2). Returns whether
    the row was rewritten (and a checkpoint is therefore worth trying)."""
    item = conn.execute("SELECT status, removed_at, access_token FROM items WHERE item_id=?", (item_id,)).fetchone()
    if (item is None or item["removed_at"] is None or item["status"] != PENDING_VERIFICATION
            or not item["access_token"] or item["access_token"] == DECLINED_TOKEN):
        return False
    clear_pending_token(item_id)
    clear_backup_token(item_id)
    with conn:
        # the replaced value is zeroed, not just unlinked, so it cannot be read out of a free page afterwards
        conn.execute("PRAGMA secure_delete = ON")
        conn.execute("UPDATE items SET access_token=? WHERE item_id=? AND status=? AND removed_at IS NOT NULL",
                     (DECLINED_TOKEN, item_id, PENDING_VERIFICATION))
    return True


def decline(conn: sqlite3.Connection, attempt_id: int | None = None, attempt_token: str | None = None,
            item_id: str | None = None, owner: str | None = None) -> dict:
    """The owner said no to a possible same-login question, or to a stored pending Item.

    An answer that names the question (Connect anyway, or a decline keyed to that attempt) carries its one-use token.
    A pending Item is cancelled by `item_id` alone, whether or not a question is open: that is the owner's own local
    decision behind the owner-session gate, and it settles a live question with the Item. Either way the Item keeps its
    row and its slot, its raw token is deleted from the database (a marker takes its place) and from both recovery
    journals, and Plaid is never called: nothing is revoked, and nothing can restore the token as active.

    Cancel is not a way to undo a confirmed connection: an Item that a Check again (or another Cancel's race) already
    settled as confirmed, or that is active, answers 409 `already_connected` and changes nothing.

    The WAL truncation runs after `_exchange_lock` is released, with no busy timeout, so a reader holding a snapshot
    can neither stall Cancel nor block other writers (round-7 N2). Crash-left rewrite temp files are removed at the
    start, under the lock (security R1)."""
    with _exchange_lock:
        _unlink_stale_journal_temps(config.pending_token_path())
        _unlink_stale_journal_temps(config.token_backup_path())
        result, checkpoint = _decline_locked(conn, attempt_id, attempt_token, item_id, owner)
    if checkpoint:
        _truncate_wal(conn)
    return result


def _decline_locked(conn: sqlite3.Connection, attempt_id: int | None, attempt_token: str | None,
                    item_id: str | None, owner: str | None) -> tuple[dict, bool]:
    """`decline`'s body under `_exchange_lock`: (response, whether the database was rewritten)."""
    _expire_comparison(conn)
    row = conn.execute("SELECT * FROM link_attempts WHERE id=?", (attempt_id,)).fetchone() if attempt_id else None
    if item_id and row is not None and row["item_id"] != item_id:
        raise LinkRefused("That question belongs to a different connection.", 409, code="decline_target_mismatch")
    if row is None and item_id:
        row = conn.execute("SELECT * FROM link_attempts WHERE item_id=? AND outcome='exchanged_pending' "
                           "ORDER BY id DESC LIMIT 1", (item_id,)).fetchone()
    target = item_id or (row["item_id"] if row is not None else None)
    if row is None and not target:
        raise LinkRefused("unknown Link attempt", 404)
    if row is not None and row["outcome"] not in ("possible_same_login", "exchanged_pending"):
        raise LinkRefused("That Link attempt is not a question that can be declined.", 409)
    if row is not None and row["settled_how"] == "confirmed":
        # Connect anyway (or a Check again) already won: the Item is active and counted, so Cancel must say so
        raise LinkRefused("That connection was already checked and is active, so it cannot be cancelled.",
                          409, code="already_connected")
    if row is not None and row["settled_how"] not in (None, "expired"):
        return {"ok": True, "already_settled": row["settled_how"]}, False
    if target:
        item = conn.execute("SELECT status, removed_at FROM items WHERE item_id=?", (target,)).fetchone()
        if item is None:
            raise LinkRefused(f"unknown item {target!r}", 404)
        if item["removed_at"] is not None:
            # Round-3 builds only set removed_at: scrub the raw token that left behind in the row and the journals
            # (security R2), and checkpoint afterwards so it also leaves the -wal.
            scrubbed = _scrub_removed_pending(conn, target)
            return {"ok": True, "already_removed": True}, scrubbed or item["status"] == PENDING_VERIFICATION
        if item["status"] != PENDING_VERIFICATION:
            raise LinkRefused("That connection is active, so it cannot be cancelled.", 409,
                              code="already_connected")
    # An answer keyed to the attempt must carry that question's one-use token (Connect anyway above all). A Cancel
    # addressed to the pending Item is the same signed-in owner deciding about their own row, so it settles a still
    # live question with it: the owner who dismissed the overlap prompt and came back to Accounts must not meet a
    # 409 on a button the page offers (round-6 Major 3). It cannot activate anything, and a confirmed or active
    # connection is refused above.
    if attempt_id is not None and row is not None and _challenge_live(row):
        _require_match(conn, row, attempt_token, None, row["evidence_hash"] or "", owner,
                       code="overlap_confirmation_invalid")
    if target:   # no recovery record may keep a declined Item's credential: clear both before the DB is changed
        clear_pending_token(target)
        clear_backup_token(target)
    with conn:
        # the replaced value is zeroed, not just unlinked, so it cannot be read out of a free page afterwards
        conn.execute("PRAGMA secure_delete = ON")
        if row is not None:
            _settle(conn, row["id"], "declined")
        if target:
            conn.execute("UPDATE items SET removed_at=?, access_token=? WHERE item_id=? AND status=? "
                         "AND removed_at IS NULL", (now(), DECLINED_TOKEN, target, PENDING_VERIFICATION))
    return {"ok": True}, bool(target)


def reconnected(conn: sqlite3.Connection, client: PlaidClient, item_id: str) -> dict:
    """After update-mode Link succeeds: the access_token is unchanged, so just clear + re-sync. A pending Item is
    refused: it has not been proved against Plaid's accounts, and update mode would activate it without that proof."""
    item = conn.execute("SELECT * FROM items WHERE item_id=? AND provider='plaid' AND removed_at IS NULL", (item_id,)).fetchone()
    if not item:
        raise LinkRefused(f"unknown item {item_id!r}", 404)
    if item["status"] == PENDING_VERIFICATION:
        raise LinkRefused("This connection is waiting for Plaid to confirm its accounts. Use Check again on Accounts.",
                          409, code="verification_pending")
    with conn:
        conn.execute("UPDATE items SET status='active', error_code=NULL, error_message=NULL WHERE item_id=?",
                     (item_id,))
    result = sync_item(conn, client, item)
    classify.apply(conn)
    return {"item_id": item_id, "sync": result.summary(), "sync_ok": result.ok}
