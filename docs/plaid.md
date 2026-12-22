# Plaid setup

hermes-finance talks to Plaid with a small stdlib HTTP client (`src/hermes_finance/plaid.py`). You bring your own
Plaid account. The app needs two keys from it: the **client ID** and a **secret** for one environment.

## Sandbox or Production

| `PLAID_ENV` | What it is | API host |
|---|---|---|
| `sandbox` | Plaid's test environment: fake banks, fake data | `sandbox.plaid.com` |
| `production` (the default) | Your real banks | `production.plaid.com` |

No other environment is accepted. The first-run wizard's *Try demo* step saves `PLAID_ENV=sandbox` and turns on demo
mode. In demo mode, the server refuses to make a link token or exchange one unless the saved keys are Sandbox keys, so
no Production connection can appear while you look around.

To switch later: **Settings → Connections → Plaid environment**, then paste the matching keys (*Replace keys*).
Choosing Production ends demo mode.

## Where the keys go

- **Pasted in the app** (the wizard, or Settings → Connections → Replace keys): written to the secrets file,
  `~/.config/hermes-finance/secrets.env` (`FINANCE_SECRETS_FILE` moves it). The file is 0600 in a 0700 directory and
  written atomically.
- **Or in an env file**: `PLAID_CLIENT_ID`, `PLAID_SECRET` and `PLAID_ENV` in `~/.hermes/.env` (`HERMES_ENV_FILE`
  names another file). Values in the secrets file win.

No key is ever sent to the browser, printed or logged. Output and logs pass through a redactor that removes the
secret, every access token it has loaded, and anything shaped like a Plaid access or public token.

## Connecting a bank

**Add account → Link a bank or card** (or the wizard's step 5) opens Plaid Link in a pop-up:

- Link shows the app as "Hermes Budget". Country: US. Language: English.
- Products: `transactions` (730 days of history requested), plus `liabilities` and `investments` when the bank
  supports them.
- In Sandbox, pick any bank and sign in as `user_good` / `pass_good`.

When Link finishes, the server:

1. compares the accounts Link reports with the accounts already connected at that bank, before anything is exchanged
   (see [duplicates](#duplicates)),
2. exchanges the public token for an access token,
3. writes a pending recovery record to `data/tokens.pending.jsonl` (0600, fsync'd) before the next Plaid request; if
   that write fails, it stores a pending Item in the database instead,
4. checks the institution and accounts Plaid itself reports (`/item/get`, `/accounts/get`) and keeps the Item as
   pending verification when it cannot confirm them, or when the owner has not approved the overlap,
5. only for a verified Item: stores it with the institution id Plaid reports — not the one the browser posted — then
   writes the token to `data/tokens.backup.jsonl` and runs the first sync. A pending Item is never synced and never
   counted until **Check again** resolves it.

Plaid can take a while to pull a long history. While it does, `finance sync` adds `plaid status <STATUS>` to that
bank's line (for example `NOT_READY`). Sync again later.

## The 10-connection limit {#slots}

!!! warning "Read this before connecting real banks"
    The app allows **10 Plaid connections for the life of the database**, the limit of Plaid's Trial plan
    (`config.SLOT_LIMIT = 10`). Every connection ever exchanged counts, and none is ever given back.

- `finance status`, Settings → Connections and the Add account sheet all show *slots used: N / 10*. It is an
  estimate, not Plaid's own meter: Plaid may count an Item that Link completed but the app never exchanged (a
  refused overlap), and a Link session still open is not tracked.
- At 10, the server refuses to make a new link token. **Reconnect** keeps working.
- The count is the number of Items in this database, plus any old duplicate link Plaid counted without keeping an
  Item row (an earlier build's re-link of the same login, or a blocked duplicate the owner confirmed), whatever the
  environment or plan. A Sandbox demo connection counts too. To connect real banks to a clean count, start them in a
  fresh data directory: stop the app, then move `data/` aside, or set `FINANCE_DATA_DIR` to another directory.
- The app never calls Plaid's `/item/remove`: it has no remove for a connection you keep, and it never exchanges a
  link it suspects is a duplicate (below), so no Item is made just to be undone.
- The code refuses to call any `/sandbox/*` endpoint. Only the Link flow can create a connection.

### Several logins at one bank {#duplicates}

Each login is its own connection (Plaid Item): two different logins at the same bank are two Items, and their accounts
all show in Accounts, every sync and net worth. Nothing merges them, and the app never removes or replaces the first
one when you link a second. At some banks, though, Plaid's own duplicate-Item rules can end the first connection when
the *same* credentials are entered again: see the note in step 1 below.

What must not happen is the *same* login twice: it would show every account twice and use a second slot. The app asks
instead of guessing:

1. In the app, before Link opens: a bank that is already connected offers **Reconnect <label>** (update mode, no new
   connection, the way to fix a broken one) or **Add a different login** (a second online banking profile at the same
   bank: its own connection). Closing this sheet changes nothing. Completing OAuth again with the *same* credentials
   is not harmless at every bank, though, and Plaid says so itself: at Chase, PNC, NFCU and Schwab the duplicate
   attempt can invalidate the existing Item before this app even sees the result ([Plaid: duplicate Items at Chase,
   PNC, NFCU and Schwab](https://plaid.com/docs/link/duplicate-items/#duplicate-items-at-chase-pnc-nfcu-and-schwab)).
   The app asks before Link opens because Plaid fires its Link events at the end of the flow, after the login is done —
   too late to protect a connection; it cannot undo what the bank did during the login.
2. On the server, before the exchange: it compares the accounts Link just saw (mask; name and subtype as extra
   detail) with the accounts of every Item at that bank, including an Item whose first sync has not stored its
   accounts yet (the accounts Link reported are kept on that exchange's `link_attempts` row). No overlap → exchange.
   An account the bank reports without last-4 digits (PayPal's balance, for example) can't be compared: if this is the
   only Plaid login at that bank it connects, and if there is another one, connected or still pending, that counts as
   an overlap. Any overlap → `possible_same_login`: nothing is exchanged, and the page says *"These accounts may
   already be connected through <label>. If this is a different login (e.g. a joint account), connect it anyway;
   otherwise use Reconnect. Continuing can count shared accounts twice in your totals."* The 409 also
   carries that question's id and a one-use token; **Connect anyway** answers that exact question (the same public
   token, the same accounts shown) with `confirm_overlap: true`, and only then is it exchanged. An answer from another
   signed-in session, after 30 minutes, after the accounts changed, after another login was added at that bank (when an
   account has no digits), or a second click is refused. An overlap is ambiguous, not proof: Plaid documents that masks
   are not unique, and two logins at one bank can both see the same joint account, so the owner decides.
3. After the exchange, Plaid's own answer decides whether the Item counts: the app reads the Item's institution and
   accounts from Plaid (`/item/get`, `/accounts/get`), never from the page. If they overlap an existing login and are
   not the evidence the owner just approved — another connection with the same mask, another account, an account without
   digits while another login exists at that bank, or nothing was approved — or if either lookup fails or lists no
   accounts, the Item is stored as **pending verification**: its token is kept (in
   `tokens.pending.jsonl`, never in the active journal, until activation), it uses its slot, but it is **not synced
   and not counted** in Accounts, net worth or anything else. Accounts shows *"Waiting for verification · not in
   totals yet"* and a **Check again** button, which repeats the lookup and asks about an overlap then. Such an Item is
   never offered **Reconnect** (update mode would activate it without that check). **Cancel** next to Check again is a
   local decision: it works whether or not a question is open (Plaid's evidence was incomplete, a question lapsed, or
   one is still waiting for an answer), it keeps the row and its slot, deletes the raw token from the database (a marker
   remains) and from both recovery files, and nothing is revoked at Plaid. The database's write-ahead log is then
   checkpointed and truncated on a best-effort basis — a process still reading the file can hold that off — so the
   removed token does not linger in it. On a question asked before the exchange, **Cancel** answers that question
   instead (nothing was stored). The slot counter keeps a possible-slot note for a question that was declined or never
   answered, because Plaid may still have counted the completed Link — the note says *may*, not that it did, and one
   note is counted per completed Link, however often it was submitted or retried.

If you connect the second login anyway, the overlapping accounts appear under **both** logins in Accounts, every sync
and net worth. To count only one copy, leave the other out with the existing net-worth exclusion: **Custom** net
worth on the Accounts page (Edit sheet) or `finance networth-custom --exclude <nw_id>`, or out of every read with the
account policy (`finance account-policy --exclude <id>`). No new mechanism.

The comparison needs the accounts Link reports; a Link completion with none is refused before the exchange
(`rejected` in `link_attempts`), because an existing login cannot be ruled out.

The accounts kept for a comparison are the name, mask and subtype only — no ids, no balances, no tokens — at most 100
of them, cut to 120 / 8 / 40 characters. They read as NULL through `finance query` and every read-only connection, are
cleared out of downloadable backups, and are dropped when the question is answered or expires, or once the Item's
accounts are stored (an unsynced copy after 30 days). The slot history itself is never deleted.

### Reconnect

When a bank needs you to sign in again (for example `ITEM_LOGIN_REQUIRED` after a password change), it gets a red
dot and a **Reconnect** button: in the sidebar, the Overview alerts and the Accounts page. Reconnect opens Link in
*update mode*. It re-authenticates the existing connection, never creates a new one, and re-syncs when it's done.
`finance sync` prints ``ERROR ITEM_LOGIN_REQUIRED (open `finance serve` and click Reconnect)`` for such a bank.

Temporary trouble (no network, Plaid maintenance, a rate limit, the bank down) is logged as a failed sync, but the
bank's saved status stays as it was.

## Syncing

- **`finance sync`** pulls new, changed and removed transactions from each bank's stored cursor, balances, and
  liabilities and holdings where the bank has those products. It then applies your rules and Plaid's categories, and
  fetches missing logos. It exits 1 only if every bank failed.
- **Sync now** (the dashboard header, the `finance_sync` tool) runs the same sync. One runs at a time (a second
  gets 409), at most once a minute per bank (429 with `retry_after`).
- **Ask banks for fresh data** (in the Sync now panel, or `finance_sync` with `refresh=true`) first calls Plaid's
  `/transactions/refresh` and `/investments/refresh`, at most once per 30 minutes per bank. New items usually land a
  few minutes later.

Plaid bills each refresh request on paid plans. Plaid has no API that tells the app which plan you're on, so you pick it
in **Settings → Connections → Plaid plan** (Trial or Paid). *Allow on-demand bank refresh* defaults to on for Trial
and in Sandbox, and off for Paid. On Paid, an agent's `refresh=true` needs your approval.

## Troubleshooting

| You see | What it means |
|---|---|
| `config error: Plaid credentials file not found` or `missing PLAID_CLIENT_ID` | No keys yet: paste them in the wizard or Settings, or add them to the env file. |
| `All 10 Plaid Trial slots are used` | The [limit](#slots). Reconnect still works. |
| `… may already be connected through … If this is a different login (e.g. a joint account), connect it anyway; otherwise use Reconnect.` | The [overlap check](#duplicates) found accounts that match accounts of an existing connection at that bank, or an account without last-4 digits at a bank that already has a connection. Neither is proof: nothing was exchanged. Connect anyway (which answers that exact question) if this really is a different login, or use Reconnect for a broken one. |
| `Link did not report the accounts of this login …` | The duplicate check needs Link's accounts. Nothing was exchanged. |
| A connection reads `Waiting for verification · not in totals yet` | Plaid has not confirmed this login's accounts (or they may overlap an existing login): it is stored but not synced or counted. Use **Check again** on Accounts, or **Cancel** to stop waiting (the slot stays used, nothing is revoked at Plaid). |
| `Demo mode only uses Plaid Sandbox, and the saved keys are for Production` | Demo mode is on with Production keys. Choose *Connect real banks* in Settings → Connections. |
| `Couldn't reach Plaid. Nothing changed; try again in a minute.` | Every bank failed with a network error. |
| `plaid status NOT_READY` on a sync line | Plaid is still pulling the history. Sync again later. |
