# Security model

hermes-finance keeps your money data on your computer, and refuses to start where it would be exposed without
protection.

## What stays on your computer

- **The database is a local file**: `data/finance.db`, SQLite in WAL mode. The directory is 0700 and the database
  files are 0600. Every file the CLI creates is owner-only (`umask 077`).
- **Bank access tokens** are stored in the database and, once a connection is active, in `data/tokens.backup.jsonl`
  (0600, fsync'd; the app can rewrite that file when it cleans up). No
  page or API response includes one. Through `finance query` and every other read-only connection they read as
  `NULL`, as do the login's hashes, the 2FA key, session and CSRF tokens, and MCP token hashes.
- **A token whose bank connection isn't verified yet** goes to `data/tokens.pending.jsonl` (0600, fsync'd) before the
  next Plaid request. If that write fails, the app tries to keep a pending row in the database instead, and reports
  a failure if neither can be saved. The token moves to `tokens.backup.jsonl` only after the connection is
  verified. Both files use one cross-process lock (`data/.tokens.lock`). See
  [Connecting a bank](#connecting-a-bank).
- **Keys you paste** (Plaid, the AI key) go to the secrets file, `~/.config/hermes-finance/secrets.env`, 0600 in a
  0700 directory. They are never sent back to the browser. Alpaca's read-only key has its own 0600 file. When
  Hermes keeps your keys, the app uses only the SimpleFIN access link from this file, which has no Hermes credential
  name. Every other key comes from Hermes. See [Configuration](configuration.md).
- **Enable Banking's application ID and private RSA key** are never stored in the database or sent to the browser. Outside
  Hermes they come from the process environment (the ID and the path to an owner-only PEM; a key file readable by
  anyone else is refused). Under the plugin they come from Hermes. The app only reads accounts and transactions:
  it has no permission to move money. See [European bank setup](enablebanking.md).
- **Nothing secret is printed or logged.** Output and logs pass through a redactor that removes the Plaid secret,
  every loaded access token, and anything shaped like a Plaid access or public token. Plaid request and response
  bodies are never logged.
- **Download backup** (Settings → Data) is a consistent copy of the database with every credential taken out: bank
  tokens, the login, sessions, lockouts and MCP tokens. Enable Banking's session-scoped account IDs are cleared too,
  and its connections come back as needing consent renewed, so a restore never reuses a consent. It also clears what a pending duplicate-login check keeps: the
  account labels Link reported, the question's binding hashes and its completion key. The rows stay, so the slot count
  survives. The file is vacuumed so nothing is left in its free pages. It never includes the secrets file or either
  token file. A restored database holds no bank tokens, so it can't sync until each bank is connected again; set the
  login up again too. See [Backup and restore](backup-restore.md).

## Access modes {#access-modes}

Who may open the dashboard is one setting with three modes: **Settings → Access & security**, or `finance access`.

| Mode | `finance access mode` | Who gets in |
|---|---|---|
| **This computer only** (a new install's default) | `local` | Requests to a localhost address that didn't come through a proxy. No login. |
| **Behind your proxy login** | `proxy` | A proxy on this computer — or on another machine named as a trusted peer (such as Traefik + Authelia on another host) — signs you in (Tailscale Serve, Cloudflare Access, Authelia, oauth2-proxy) and forwards the request with your identity in a trusted header (`Tailscale-User-Login` by default; the header name is a setting). The identity must be on your allowed list. |
| **Built-in login** | `builtin` | Every request needs a session from the app's own login. `/mcp` needs a bearer token. |

### This computer only

The server binds `127.0.0.1` and answers only a localhost `Host` (`127.0.0.1`, `localhost` or `[::1]` with the port).
A request carrying any proxy header (`X-Forwarded-*`, `Forwarded`, `Tailscale-User-*`) gets 403, and the log says why.

### Behind your proxy login

For example, with Tailscale Serve on the same machine:

```sh
tailscale serve --bg --https=8765 http://127.0.0.1:8765
uv run finance serve --public-url https://<machine>.<tailnet>.ts.net:8765 --allow-user you@example.com
```

- By default the app binds loopback only. It refuses a non-loopback `--host` in this mode unless you name the proxy as
  a trusted peer (below), because otherwise anyone reaching the port directly could send the identity header.
- A request for a public URL must carry an allowed identity. A localhost request works as in *This computer only*.
  Proxy headers never grant access on their own.
- The first start with `--public-url` saves the URL and the `--allow-user` logins (or `FINANCE_PUBLIC_URLS` /
  `FINANCE_ALLOWED_USERS`, comma-separated). Manage them later in Settings, or with `finance access allow LOGIN` /
  `finance access disallow LOGIN`. The page and the CLI show identities masked.

#### A proxy on another machine

When your proxy runs on another host (for example Traefik + Authelia on a separate machine), name its IP address or
CIDR network as a trusted peer before binding a network address:

```sh
uv run finance access peer 192.168.101.9
uv run finance access allow you@example.com
uv run finance access mode proxy
uv run finance serve --host 0.0.0.0 --public-url https://finance.example.com
```

- Any caller that does not arrive from loopback or a named peer is refused (`403`), whatever identity or forwarding
  headers it sends.
- On a network bind, the peer check uses the real TCP client address, so a direct caller cannot spoof the proxy with
  `X-Forwarded-For`.
- Firewall the app's port on this host so only the proxy machine can reach it.
- The proxy must set the trusted header itself on every request it forwards, overwriting or removing any copy the
  browser sent. A route that skips the login (for example a Traefik router without the `forwardAuth` middleware) lets
  anyone send their own identity through the peer.
- Name the proxy's own address. A NAT, Docker bridge, or load-balancer address as a peer admits everyone behind it.
- Make sure the trusted header name matches your proxy (in **Settings → Access & security**): Authelia sends
  `Remote-User`, Cloudflare Access sends `Cf-Access-Authenticated-User-Email`, and oauth2-proxy sends
  `X-Forwarded-User`. Remove a peer later with `finance access unpeer <address>`.

### Built-in login

For hosting where a proxy doesn't sign people in. You set it up on the Settings page from this computer.

- One account: a username and a password (12 to 256 characters, hashed with argon2id), plus a required authenticator
  app (TOTP, RFC 6238: 6 digits, 30-second steps, a code accepted once), and 8 one-time recovery codes.
- The session is a random 256-bit token in an `HttpOnly; SameSite=Strict` cookie, `Secure` unless it's plain HTTP on
  localhost. Only its SHA-256 is stored. It expires after 8 hours idle and 7 days at most.
- Every state-changing request (POST, DELETE) must send the session's CSRF token.
- 5 wrong tries in a row lock that username, and that address, for 15 minutes.
- Locked out? `finance access reset-login` on the machine removes the login (password, authenticator, recovery codes,
  sessions) and goes back to *This computer only*.

## Fail-closed start

`finance serve` refuses to start (exit 2, with the reason and what to do) when the app would be reachable from other
devices and nothing protects it:

- a non-loopback `--host` in *This computer only*, or in *Behind your proxy login* with no trusted proxy peer;
- public URLs (`--public-url` / `FINANCE_PUBLIC_URLS`) in *This computer only*;
- *Behind your proxy login* with no allowed identity;
- *Built-in login* chosen but not set up, with a non-loopback `--host` or public URLs.

For example, on a fresh install:

```text
$ finance serve --host 0.0.0.0
error: refusing to listen on 0.0.0.0: Access is “This computer only”, so the app only binds a loopback address (127.0.0.1). To open it from other devices, choose “Behind your proxy login” (e.g. tailscale serve) or “Built-in login” in Settings → Access & security first:
  tailscale serve --bg --https=8765 http://127.0.0.1:8765
  finance serve --public-url https://<machine>.<tailnet>.ts.net:8765 --allow-user <your login>
```

On a fresh install, a start refused on a non-loopback `--host` creates nothing, not even the database.

## Every request

- **Host and Origin checks** block DNS rebinding and cross-site requests. The `Host` must be localhost or one of your
  public URLs. Any `Origin` must be one of the app's own. Writes must be `application/json`.
- **Headers:** every response has a Content-Security-Policy (scripts only from the app itself and `cdn.plaid.com`, for
  Link), `Referrer-Policy: no-referrer`, `X-Content-Type-Options: nosniff` and `frame-ancestors 'none'`. The page has
  no inline scripts.
- **Errors** never carry a traceback to the browser.

## Connecting a bank {#connecting-a-bank}

Plaid Link finishes in your browser, so the server treats what the page posts as a claim and checks it with Plaid.
The full steps are in [Plaid setup](plaid.md#connecting-a-bank).

- **Plaid's answer decides, not the page.** After the exchange the app reads the Item's institution and accounts from
  Plaid (`/item/get`, `/accounts/get`). It stores the institution id Plaid reports, not the one the browser posted.
- **A connection it can't verify stays pending.** It keeps its token and its slot, is never synced, and is not counted
  in your totals until **Check again** resolves it. Reconnect is not offered for a pending connection, because update
  mode would activate it without the check.
- **An overlap can ask for your confirmation at two points.** If the accounts Link reports overlap an existing login,
  the app asks before it exchanges the token. If Plaid's own accounts, read after the exchange, show an overlap you
  haven't approved, the app holds the connection pending and asks before activating it. An answer is bound to the
  question, the matching accounts and the signed-in session (when there is one). It works once and expires after 30
  minutes. See [several logins at one bank](plaid.md#duplicates).
- **Cancel is local.** Before the exchange it closes the question: there is no token to delete. For a pending
  connection it removes the raw token from the database row and from both token files, and keeps the row and its
  slot. Nothing is revoked at Plaid. The database log is then checkpointed and truncated on a best-effort basis, so
  old log entries can linger if that can't finish.

## Reading a statement PDF {#pdf-guard}

A PDF is untrusted input. The importer reads it in a separate, bounded process. On macOS and Linux the parent stops
the child's whole process group. On Windows it stops only the child. See [PDF statements](pdf-import.md).

- **Caps on every platform:** 50 pages and 40,000 words per file, and at most 2 reads at once.
- **Memory on macOS and Linux:** the parent samples the child's memory every 50 ms and stops it when a sample is over
  256 MB. It acts only on a sample, so a fast file can overshoot the figure between two samples: it is a threshold,
  not a hard peak.
- **Time on macOS and Linux:** the child sets a 10-second CPU budget (`RLIMIT_CPU`), so ordinary machine load doesn't
  count against a read. A separate 30-second wall-clock limit also applies, and it is elapsed time, so a heavily
  loaded machine can still hit it.
- **Core dumps on macOS and Linux:** the child sets `RLIMIT_CORE` to 0 before it parses, because a core file would hold
  the statement. A child that can't set this limit or the CPU budget refuses the read instead of running without it.
  A Linux host that pipes core dumps to a crash collector can still store one, and that is a host setting this limit
  doesn't cover.
- **Windows** has no CPU limit, no core-dump limit and no memory ceiling. The page and word caps and a 10-second
  wall-clock limit still apply.
- **A limit hit is a refusal**, shown as "too complex" or "unreadable". Nothing is imported.

## Agents and writes

- **MCP is read-only by default.** Write tools are listed only after `finance mcp allow-writes on`. Even then, a call
  is only saved as a pending action. Nothing changes until you approve it in Settings → Connect other agents. See
  [AI modes](ai-modes.md#mcp-server).
- **The Hermes plugin** asks for your approval before each write, and blocks writes in scheduled jobs and on
  unattended platforms. Answer "session" or "always" and Hermes stops asking for that tool, except for hiding an
  account or counting it again: it asks every time, unless you turned Hermes's approvals off.
- **The Ask panel** shows a write as an approval card. Nothing is applied until you tap Approve.
- **Deleting a categorization rule** has no agent tool: only you can do it, in Settings or with `finance rules delete`.

## What leaves your computer

| Destination | When | Notes |
|---|---|---|
| Plaid (`production.plaid.com` or `sandbox.plaid.com`) | Link, sync, reconnect, refresh, bank logos | Your keys and the access tokens, as Plaid's API needs |
| `cdn.plaid.com` (from your browser) | Opening Plaid Link | The only third-party script the page loads |
| A bank's own website | A bank with no logo at Plaid | Its icon, fetched once over HTTPS by the server |
| `financialmodelingprep.com` | Holdings logos (stocks, ETFs, funds) | The ticker only |
| NHTSA (`vpic.nhtsa.dot.gov`) | You enter a vehicle's VIN | The VIN, decoded once |
| Carfax (through your local Chrome), Redfin | A vehicle's or home's estimate; both off on a new install | VIN, mileage, ZIP code and condition; the home's address |
| Wikimedia Commons, OpenStreetMap | Pictures for a vehicle or home (on by default) | Year, make and model; the home's map location |
| Alpaca (`api.alpaca.markets`) | Only with an Alpaca key | Read-only GETs; a paper-trading key is refused |
| Your AI provider | API-key mode | Your question and the read results ([details](ai-modes.md#api-key-the-app-runs-the-loop)) |
| Hermes's model provider | Hermes mode | The same, through Hermes ([details](ask-hermes-bridge.md#privacy)) |

Every valuation and picture call is counted against a monthly cap before it is sent. See
[Settings keys](reference/settings-keys.md#valuation-sources).

## Reporting a problem

This is a personal project with best-effort support. If you find a security issue, report it privately to the
maintainer instead of opening a public issue.
