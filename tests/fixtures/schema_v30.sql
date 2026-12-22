-- Synthetic v28 fixture upgraded with the v30 schema, plus a synced mortgage, a home and a linked car.
PRAGMA user_version=30;
BEGIN TRANSACTION;
CREATE TABLE accounts (
    account_id        TEXT PRIMARY KEY,
    item_id           TEXT NOT NULL REFERENCES items(item_id),
    name              TEXT,
    official_name     TEXT,
    mask              TEXT,                   -- last 2-4 digits
    type              TEXT,                   -- depository | credit | loan | investment | other
    subtype           TEXT,                   -- checking | savings | credit card | ...
    current_balance   REAL,
    available_balance REAL,
    credit_limit      REAL,
    iso_currency      TEXT,
    updated_at        TEXT,
    conn_id           TEXT                    -- v21: SimpleFIN's connection id (NULL for Plaid)
);
INSERT INTO "accounts" VALUES('acc_chk','item_a','Everyday Checking',NULL,'1234','depository','checking',1500.0,1400.0,NULL,'USD','2026-11-01T00:00:00Z',NULL);
INSERT INTO "accounts" VALUES('acc_mortgage','item_a','Fictional Mortgage',NULL,'5678','loan','mortgage',310250.55,NULL,NULL,'USD','2026-12-01T00:00:00Z',NULL);
CREATE TABLE ai_reviews (
    transaction_id TEXT PRIMARY KEY REFERENCES transactions(transaction_id),
    run_id         TEXT NOT NULL,
    reviewed_at    TEXT NOT NULL,
    verdict        TEXT NOT NULL CHECK (verdict IN ('changed', 'confirmed', 'flagged')),
    category_id    INTEGER REFERENCES categories(id),  -- the category after the review
    confidence     REAL,
    note           TEXT
);
CREATE TABLE ai_run_groups (
    run_id               TEXT REFERENCES ai_runs(run_id),
    group_id             TEXT,                -- g1, g2, ... within the run
    merchant             TEXT,
    rule_field           TEXT,                -- merchant_name | name (what a `rule` decision matches on)
    rule_pattern         TEXT,
    transaction_ids_json TEXT NOT NULL,
    PRIMARY KEY (run_id, group_id)
);
CREATE TABLE ai_runs (
    run_id        TEXT PRIMARY KEY,           -- ai-YYYYmmdd-HHMMSS (UTC, same instant as created_at)
    created_at    TEXT NOT NULL,
    applied_at    TEXT,                       -- NULL until ai-apply succeeds; a run applies once
    queued_groups INTEGER,
    queued_txns   INTEGER,
    summary_json  TEXT                        -- the ai-apply output
);
CREATE TABLE ais_accounts (
            account_id TEXT PRIMARY KEY REFERENCES accounts(account_id), uid TEXT, valid_until TEXT NOT NULL,
            revision INTEGER NOT NULL DEFAULT 0);
CREATE TABLE ais_balance_state (
        account_id TEXT PRIMARY KEY REFERENCES accounts(account_id),
        booked_as_of TEXT, available_as_of TEXT,
        booked_observed INTEGER NOT NULL DEFAULT 0, available_observed INTEGER NOT NULL DEFAULT 0);
CREATE TABLE alpaca_snapshots (
    date            TEXT PRIMARY KEY,          -- local YYYY-MM-DD
    fetched_at      TEXT NOT NULL,             -- UTC timestamp
    status          TEXT NOT NULL,             -- Alpaca's account status (ACTIVE, ACCOUNT_CLOSED, ...)
    account_mask    TEXT,                      -- last 4 of the account number
    currency        TEXT,
    cash            REAL NOT NULL DEFAULT 0,
    equity          REAL NOT NULL DEFAULT 0,   -- cash + the positions' market value: what net worth counts
    reported_equity REAL,                      -- Alpaca's own equity figure, kept for reference
    positions       INTEGER NOT NULL DEFAULT 0,
    positions_json  TEXT NOT NULL DEFAULT '[]', -- [{symbol, asset_class, qty, price, value, cost_basis}], value = market value
    counted         INTEGER NOT NULL DEFAULT 1  -- 0 once the key is removed
);
CREATE TABLE api_calls (
    id         INTEGER PRIMARY KEY,
    provider   TEXT NOT NULL,
    account_id INTEGER,                       -- manual_accounts.id (NULL: the seed rows)
    trigger    TEXT NOT NULL CHECK (trigger IN ('save', 'refresh', 'daily', 'seed')),
    at         TEXT NOT NULL,                 -- UTC timestamp
    day        TEXT NOT NULL,                 -- local YYYY-MM-DD
    status     INTEGER,                       -- HTTP status (NULL: no response)
    outcome    TEXT NOT NULL DEFAULT 'pending',  -- pending | ok | error | timeout | blocked | seed
    note       TEXT                           -- what went wrong, in words (never a key)
);
CREATE TABLE api_usage (
    provider       TEXT NOT NULL,             -- nhtsa | carfax | redfin | commons | osm
    month          TEXT NOT NULL,             -- local YYYY-MM
    calls          INTEGER NOT NULL DEFAULT 0,
    blocked_until  TEXT,                      -- local YYYY-MM-DD, NULL = not blocked
    blocked_reason TEXT,
    updated_at     TEXT,
    PRIMARY KEY (provider, month)
);
CREATE TABLE asset_images (
    key        TEXT PRIMARY KEY,              -- vehicle:<year>|<make>|<model> (shared by every account with that car),
                                              -- or property:<address> (lowercase, spaces collapsed)
    kind       TEXT NOT NULL CHECK (kind IN ('vehicle', 'property')),
    status     TEXT NOT NULL CHECK (status IN ('ready', 'none', 'error')),
                                              -- none: nothing usable (tried again after 30 days); error: tomorrow
    source     TEXT CHECK (source IN ('commons', 'redfin', 'osm')),
    file       TEXT,                          -- in data/images/; NULL: the page draws the silhouette / outline
    cutout     INTEGER NOT NULL DEFAULT 0,    -- 1: background removed (a transparent PNG)
    width      INTEGER,
    height     INTEGER,
    credit     TEXT,                          -- the line under the picture ("Photo: X, CC BY-SA 4.0 · Wikimedia Commons")
    credit_url TEXT,                          -- where it links (the Commons file page, the OSM copyright page)
    artist     TEXT,
    license    TEXT,
    lat        REAL,                          -- osm: the home; pin_x / pin_y: where it is on the tile (0..1)
    lng        REAL,
    pin_x      REAL,
    pin_y      REAL,
    note       TEXT,                          -- what was tried, why there's nothing
    fetched_at TEXT NOT NULL                  -- UTC timestamp
);
CREATE TABLE asset_valuations (
    id           INTEGER PRIMARY KEY,
    account_id   INTEGER NOT NULL REFERENCES manual_accounts(id),
    value        REAL NOT NULL CHECK (value > 0),   -- Carfax: the trade-in (wholesalePrice)
    low          REAL,                        -- low / high: a range (only the old RentCast rows have one)
    high         REAL,
    source       TEXT NOT NULL CHECK (source IN ('marketcheck', 'rentcast', 'carfax', 'redfin')),
    miles        INTEGER,
    subject      TEXT,                        -- what was valued: the VIN, or the address (lowercase, spaces collapsed);
                                              -- only an estimate for the account's current one is shown or followed
    fetched_at   TEXT NOT NULL,               -- UTC timestamp
    raw_json     TEXT,                        -- the response, trimmed (never a key)
    details_json TEXT,                        -- v8: what the page shows beside the value (Carfax private sale / dealer
                                              -- retail / records / odometer / specs; Redfin beds, baths, sqft, last sold,
                                              -- location, listing photo)
    flag         TEXT CHECK (flag IN ('building_level')),
                                              -- v8, unused since TASK-13b (it flagged RentCast answers)
    confirmed_at TEXT                         -- v8, unused since TASK-13b
);
CREATE TABLE auth_failures (
    key          TEXT PRIMARY KEY,
    failures     INTEGER NOT NULL,
    first_at     TEXT NOT NULL,
    locked_until TEXT
);
CREATE TABLE auth_recovery_codes (
    id         INTEGER PRIMARY KEY,
    user_id    INTEGER NOT NULL REFERENCES auth_users(id),
    code_hash  TEXT NOT NULL,                 -- argon2id
    created_at TEXT NOT NULL,
    used_at    TEXT
);
CREATE TABLE auth_sessions (
    token_hash   TEXT PRIMARY KEY,
    user_id      INTEGER NOT NULL REFERENCES auth_users(id),
    csrf         TEXT NOT NULL,               -- sent back in X-CSRF-Token on every state-changing request
    created_at   TEXT NOT NULL,               -- absolute expiry counts from here
    last_seen_at TEXT NOT NULL,               -- idle expiry counts from here
    ip           TEXT,
    user_agent   TEXT
);
CREATE TABLE auth_users (
    id                  INTEGER PRIMARY KEY,
    username            TEXT NOT NULL UNIQUE COLLATE NOCASE,
    password_hash       TEXT NOT NULL,        -- argon2id (PHC string)
    totp_secret         TEXT NOT NULL,        -- base32 (RFC 6238, SHA-1, 30 s, 6 digits)
    totp_last_step      INTEGER NOT NULL DEFAULT 0,  -- the last 30 s step a code was accepted for: a replay is refused
    created_at          TEXT NOT NULL,
    password_changed_at TEXT NOT NULL
);
CREATE TABLE balance_snapshots (
    account_id   TEXT NOT NULL,
    date         TEXT NOT NULL,               -- local YYYY-MM-DD
    current      REAL,
    available    REAL,
    iso_currency TEXT,
    PRIMARY KEY (account_id, date)
);
INSERT INTO "balance_snapshots" VALUES('acc_mortgage','2026-11-01',311000.1,NULL,'USD');
INSERT INTO "balance_snapshots" VALUES('acc_mortgage','2026-12-01',310250.55,NULL,'USD');
CREATE TABLE categories (
    id          INTEGER PRIMARY KEY,
    name        TEXT NOT NULL UNIQUE,
    parent      INTEGER REFERENCES categories(id),
    monthly_cap REAL,                         -- budget cap in account currency; NULL = no cap
    is_income   INTEGER NOT NULL DEFAULT 0,
    is_transfer INTEGER NOT NULL DEFAULT 0    -- transfers/card payments: exclude from spend totals
, group_id INTEGER REFERENCES category_groups(id), icon TEXT, sort INTEGER, is_builtin INTEGER NOT NULL DEFAULT 0, is_hidden INTEGER NOT NULL DEFAULT 0, colour TEXT);
INSERT INTO "categories" VALUES(1,'Rent & Utilities',NULL,NULL,0,0,1,'house',1,1,0,NULL);
INSERT INTO "categories" VALUES(2,'Groceries',NULL,400.0,0,0,2,'shopping-cart',1,1,0,NULL);
INSERT INTO "categories" VALUES(3,'Eating Out',NULL,NULL,0,0,2,'utensils',2,1,0,NULL);
INSERT INTO "categories" VALUES(4,'Other Transport',NULL,NULL,0,0,3,'route',7,1,0,NULL);
INSERT INTO "categories" VALUES(5,'Other Shopping',NULL,NULL,0,0,4,'shopping-bag',3,1,0,NULL);
INSERT INTO "categories" VALUES(6,'Subscriptions',NULL,NULL,0,0,5,'repeat',1,1,0,NULL);
INSERT INTO "categories" VALUES(7,'Entertainment',NULL,NULL,0,0,7,'clapperboard',1,1,0,NULL);
INSERT INTO "categories" VALUES(8,'Other Health',NULL,NULL,0,0,6,'heart-pulse',5,1,0,NULL);
INSERT INTO "categories" VALUES(9,'Travel',NULL,NULL,0,0,7,'plane',2,1,0,NULL);
INSERT INTO "categories" VALUES(10,'Income',NULL,NULL,1,0,NULL,'arrow-down-left',1010,1,0,NULL);
INSERT INTO "categories" VALUES(11,'Transfers',NULL,NULL,0,1,NULL,'arrow-left-right',1011,1,0,NULL);
INSERT INTO "categories" VALUES(12,'Fees',NULL,NULL,0,0,5,'receipt',3,1,0,NULL);
INSERT INTO "categories" VALUES(13,'Other',NULL,NULL,0,0,8,'ellipsis',4,1,0,NULL);
INSERT INTO "categories" VALUES(14,'Internet & Phone',NULL,NULL,0,0,1,'wifi',2,1,0,NULL);
INSERT INTO "categories" VALUES(15,'Home Goods',NULL,NULL,0,0,1,'armchair',3,1,0,NULL);
INSERT INTO "categories" VALUES(16,'Home Repair',NULL,NULL,0,0,1,'paint-roller',4,1,0,NULL);
INSERT INTO "categories" VALUES(17,'Coffee',NULL,NULL,0,0,2,'coffee',3,1,0,NULL);
INSERT INTO "categories" VALUES(18,'Alcohol & Bars',NULL,NULL,0,0,2,'wine',4,1,0,NULL);
INSERT INTO "categories" VALUES(19,'Gas',NULL,NULL,0,0,3,'fuel',1,1,0,NULL);
INSERT INTO "categories" VALUES(20,'Parking',NULL,NULL,0,0,3,'square-parking',2,1,0,NULL);
INSERT INTO "categories" VALUES(21,'Rideshare',NULL,NULL,0,0,3,'car-taxi-front',3,1,0,NULL);
INSERT INTO "categories" VALUES(22,'Car Payment',NULL,NULL,0,0,3,'hand-coins',4,1,0,NULL);
INSERT INTO "categories" VALUES(23,'Car Maintenance',NULL,NULL,0,0,3,'wrench',5,1,0,NULL);
INSERT INTO "categories" VALUES(24,'Public Transit',NULL,NULL,0,0,3,'train-front',6,1,0,NULL);
INSERT INTO "categories" VALUES(25,'Clothing',NULL,NULL,0,0,4,'shirt',1,1,0,NULL);
INSERT INTO "categories" VALUES(26,'Electronics',NULL,NULL,0,0,4,'laptop',2,1,0,NULL);
INSERT INTO "categories" VALUES(27,'Insurance',NULL,NULL,0,0,5,'shield-check',2,1,0,NULL);
INSERT INTO "categories" VALUES(28,'Personal Care',NULL,NULL,0,0,6,'scissors',1,1,0,NULL);
INSERT INTO "categories" VALUES(29,'Gym',NULL,NULL,0,0,6,'dumbbell',2,1,0,NULL);
INSERT INTO "categories" VALUES(30,'Pharmacy',NULL,NULL,0,0,6,'pill',3,1,0,NULL);
INSERT INTO "categories" VALUES(31,'Doctor & Dentist',NULL,NULL,0,0,6,'stethoscope',4,1,0,NULL);
INSERT INTO "categories" VALUES(32,'Hobbies',NULL,NULL,0,0,7,'palette',3,1,0,NULL);
INSERT INTO "categories" VALUES(33,'Hotels',NULL,NULL,0,0,7,'bed-double',4,1,0,NULL);
INSERT INTO "categories" VALUES(34,'Gifts & Charity',NULL,NULL,0,0,8,'gift',1,1,0,NULL);
INSERT INTO "categories" VALUES(35,'Pets',NULL,NULL,0,0,8,'paw-print',2,1,0,NULL);
INSERT INTO "categories" VALUES(36,'Education',NULL,NULL,0,0,8,'graduation-cap',3,1,0,NULL);
CREATE TABLE category_groups (
    id   INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    sort INTEGER NOT NULL,                     -- display order, 1 = first
    rgb  TEXT NOT NULL                         -- the tile colour every category in it shares: "r,g,b"
);
INSERT INTO "category_groups" VALUES(1,'Home',1,'142,168,255');
INSERT INTO "category_groups" VALUES(2,'Food',2,'245,180,84');
INSERT INTO "category_groups" VALUES(3,'Transport',3,'95,198,232');
INSERT INTO "category_groups" VALUES(4,'Shopping',4,'245,158,139');
INSERT INTO "category_groups" VALUES(5,'Bills',5,'163,168,255');
INSERT INTO "category_groups" VALUES(6,'Health',6,'199,146,234');
INSERT INTO "category_groups" VALUES(7,'Leisure',7,'255,143,177');
INSERT INTO "category_groups" VALUES(8,'Misc',8,'155,162,182');
CREATE TABLE category_rollover (
    category_id INTEGER PRIMARY KEY REFERENCES categories(id),
    enabled_at  TEXT NOT NULL
);
CREATE TABLE classifications (
    transaction_id TEXT PRIMARY KEY REFERENCES transactions(transaction_id),
    category_id    INTEGER NOT NULL REFERENCES categories(id),
    source         TEXT NOT NULL CHECK (source IN ('plaid', 'rule', 'ai', 'user')),
    confidence     REAL,
    note           TEXT,
    rule_id        INTEGER REFERENCES rules(id),
    updated_at     TEXT NOT NULL,
    detached_by    INTEGER REFERENCES rule_deletions(id)  -- v15: filed by a rule since deleted (TASK24_SCHEMA)
);
INSERT INTO "classifications" VALUES('t1',2,'user',NULL,NULL,NULL,'2026-11-01T00:00:00Z',NULL);
CREATE TABLE goal_entries (
    id         INTEGER PRIMARY KEY,
    goal_id    INTEGER NOT NULL REFERENCES goals(id),
    date       TEXT NOT NULL,                  -- local YYYY-MM-DD
    amount     REAL NOT NULL,
    note       TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE goals (
    id            INTEGER PRIMARY KEY,
    kind          TEXT NOT NULL CHECK (kind IN ('save', 'payoff', 'monthly')),
    name          TEXT NOT NULL,
    target        REAL CHECK (target IS NULL OR target > 0),
    target_month  TEXT,                        -- save: YYYY-MM to hit it by (optional)
    track         TEXT CHECK (track IN ('account', 'earmark', 'manual')),
    account_id    TEXT,                        -- a Plaid account_id or manual:<id> (save: account / earmark; payoff)
    earmark       REAL CHECK (earmark IS NULL OR earmark >= 0),
    start_balance REAL,                        -- payoff: the balance owed when the goal was made
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    archived_at   TEXT
, icon TEXT, colour TEXT);
CREATE TABLE group_budget_kept (
    group_id INTEGER PRIMARY KEY REFERENCES category_groups(id),
    kept_at  TEXT NOT NULL                     -- UTC timestamp
);
CREATE TABLE group_budgets (
    group_id   INTEGER PRIMARY KEY REFERENCES category_groups(id),
    amount     REAL NOT NULL CHECK (amount >= 0),
    created_at TEXT NOT NULL,                  -- UTC timestamp
    updated_at TEXT NOT NULL
);
CREATE TABLE holding_snapshots (
    date        TEXT NOT NULL,
    account_id  TEXT NOT NULL,
    security_id TEXT NOT NULL,
    ticker      TEXT,
    quantity    REAL,
    price       REAL,
    value       REAL,
    PRIMARY KEY (account_id, security_id, date)
);
CREATE TABLE holdings (
    account_id        TEXT NOT NULL,
    security_id       TEXT NOT NULL,
    item_id           TEXT NOT NULL,
    ticker_symbol     TEXT,
    security_name     TEXT,
    security_type     TEXT,
    quantity          REAL,
    institution_price REAL,
    institution_value REAL,
    cost_basis        REAL,
    iso_currency      TEXT,
    raw_json          TEXT,                   -- {"holding": ..., "security": ...}
    updated_at        TEXT NOT NULL,
    PRIMARY KEY (account_id, security_id)
);
CREATE TABLE imports (
    id                INTEGER PRIMARY KEY,
    created_at        TEXT NOT NULL,
    filename          TEXT,
    kind              TEXT NOT NULL CHECK (kind IN ('csv', 'ofx', 'pdf')),
    manual_account_id INTEGER NOT NULL REFERENCES manual_accounts(id),
    rows_new          INTEGER NOT NULL,
    rows_skipped      INTEGER NOT NULL
);
CREATE TABLE institutions (
    institution_id TEXT PRIMARY KEY,
    name           TEXT,
    logo_png       BLOB,
    logo_source    TEXT CHECK (logo_source IN ('plaid', 'site', 'none')),
    primary_color  TEXT,                      -- '#rrggbb' from Plaid
    url            TEXT,
    fetched_at     TEXT
);
CREATE TABLE items (
    item_id           TEXT PRIMARY KEY,
    institution_id    TEXT,
    institution_name  TEXT,
    access_token      TEXT NOT NULL,          -- secret; reads as NULL through `finance query`
    cursor            TEXT,                   -- /transactions/sync cursor (NULL = never synced)
    status            TEXT NOT NULL DEFAULT 'active',  -- active | login_required | error
    error_code        TEXT,                   -- last Plaid error_code, NULL when healthy
    error_message     TEXT,
    products          TEXT,                   -- JSON array of products enabled on the Item
    txn_update_status TEXT,                   -- Plaid transactions_update_status
    created_at        TEXT NOT NULL,          -- when we exchanged it (= a Trial slot was used)
    last_sync_at      TEXT,
    removed_at        TEXT,                   -- rows are NEVER deleted; removed Items keep their slot
    provider          TEXT NOT NULL DEFAULT 'plaid' CHECK (provider IN ('plaid', 'simplefin', 'enablebanking'))  -- v21
);
INSERT INTO "items" VALUES('item_a','ins_1','Fictional Bank','access-synthetic',NULL,'active',NULL,NULL,'["transactions"]',NULL,'2026-11-01T00:00:00Z','2026-11-01T00:00:00Z',NULL,'plaid');
CREATE TABLE liabilities (
    account_id             TEXT NOT NULL,
    kind                   TEXT NOT NULL,     -- credit | mortgage | student
    item_id                TEXT NOT NULL,
    last_statement_balance REAL,
    minimum_payment_amount REAL,
    next_payment_due_date  TEXT,
    last_payment_amount    REAL,
    last_payment_date      TEXT,
    is_overdue             INTEGER,
    interest_rate          REAL,              -- percent (purchase APR for credit cards)
    raw_json               TEXT,
    updated_at             TEXT NOT NULL,
    PRIMARY KEY (account_id, kind)
);
INSERT INTO "liabilities" VALUES('acc_mortgage','mortgage','item_a',NULL,2100.25,'2026-12-15',2100.25,'2026-11-15',NULL,5.125,'{}','2026-12-01T00:00:00Z');
CREATE TABLE link_attempts (
    id               INTEGER PRIMARY KEY,
    created_at       TEXT NOT NULL,
    institution_id   TEXT,
    institution_name TEXT,
    outcome          TEXT NOT NULL,           -- exchanged | duplicate_blocked | duplicate_counted | rejected | error
    item_id          TEXT,
    error            TEXT
, accounts TEXT, owner TEXT, challenge_hash TEXT, challenge_expires_at TEXT, public_token_hash TEXT, evidence_hash TEXT, settled_at TEXT, settled_how TEXT, completion TEXT);
INSERT INTO "link_attempts" VALUES(1,'2026-11-01T00:00:00Z','ins_1','Fictional Bank','exchanged','item_a',NULL,'[{"name": "Everyday Checking", "mask": "1234", "subtype": "checking"}]',NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL);
INSERT INTO "link_attempts" VALUES(2,'2026-11-01T00:00:00Z','ins_9','Old Bank','duplicate_counted',NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL);
CREATE TABLE loan_payments (
    transaction_id TEXT PRIMARY KEY REFERENCES transactions(transaction_id),
    loan_id        INTEGER NOT NULL REFERENCES manual_accounts(id),
    amount         REAL NOT NULL,
    interest       REAL NOT NULL,
    principal      REAL NOT NULL,
    applied_at     TEXT NOT NULL,
    source         TEXT NOT NULL CHECK (source IN ('auto', 'ai', 'user'))
);
INSERT INTO "loan_payments" VALUES('t1',1,42.5,0.0,42.5,'2026-12-01T00:00:00Z','user');
CREATE TABLE manual_accounts (
    id              INTEGER PRIMARY KEY,
    kind            TEXT NOT NULL CHECK (kind IN ('bank', 'credit_card', 'investment', 'loan', 'vehicle',
                                                  'property', 'other_asset', 'other_liability')),
    name            TEXT NOT NULL,
    institution     TEXT,
    subtype         TEXT,                     -- bank: checking|savings|money_market|cd; investment: brokerage|401k|
                                              -- roth_ira|traditional_ira|hsa|crypto|other; loan: auto|student|
                                              -- personal|mortgage|bnpl|other; free text for other_*
    balance         REAL NOT NULL CHECK (balance >= 0),
    credit_limit    REAL,
    interest_rate   REAL,                     -- APR in percent; NULL = not set
    original_amount REAL,
    monthly_payment REAL,
    match_pattern   TEXT,                     -- loans: case-insensitive substring of transactions name/merchant_name
    vehicle_make    TEXT,
    vehicle_model   TEXT,
    vehicle_year    INTEGER,
    balance_as_of   TEXT NOT NULL,            -- YYYY-MM-DD the entered balance was true
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    archived_at     TEXT,
    -- v7 (TASK-12, automatic valuation). Added at the end so an upgraded table matches a new one.
    vin             TEXT,                     -- vehicles: 17 characters, check digit verified
    vehicle_trim    TEXT,
    mileage         INTEGER,
    mileage_as_of   TEXT,                     -- YYYY-MM-DD the mileage was entered (the 90-day nudge)
    zip_code        TEXT,                     -- vehicles: where the car is (Carfax prices by location)
    address         TEXT,                     -- property: what Redfin looks up
    vin_decoded     TEXT,                     -- the VIN last decoded by NHTSA (decoded once per VIN)
    value_source    TEXT CHECK (value_source IN ('user', 'estimate')),
                                              -- vehicle/property: 'user' = the typed value wins ("Your value"),
                                              -- 'estimate' = balance follows the estimate (valuation.effective())
    -- v8 (TASK-13)
    vehicle_condition TEXT CHECK (vehicle_condition IN ('fair', 'good', 'excellent')),
                                              -- vehicles: what Carfax prices (carfax.com/value's own list); 'good'
    -- v9 (TASK-13b)
    linked_loan_id  INTEGER REFERENCES manual_accounts(id),
                                              -- vehicle / property: the manual loan it's financed by (its equity)
    -- v22 (multi-currency)
    currency        TEXT                      -- ISO 4217 code, or a provider's custom id; NULL reads as the display currency
);
INSERT INTO "manual_accounts" VALUES(1,'loan','Fictional Car Loan',NULL,'auto',7000.0,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,'2026-11-01','2026-11-01T00:00:00Z','2026-11-01T00:00:00Z',NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,'USD');
INSERT INTO "manual_accounts" VALUES(2,'vehicle','Fictional Car',NULL,NULL,18000.0,NULL,NULL,NULL,NULL,NULL,'Fiction','Car',2020,'2026-12-01','2026-12-01T00:00:00Z','2026-12-01T00:00:00Z',NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,'user','good',1,'USD');
INSERT INTO "manual_accounts" VALUES(3,'property','Fictional Home',NULL,NULL,500000.0,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,'2026-12-01','2026-12-01T00:00:00Z','2026-12-01T00:00:00Z',NULL,NULL,NULL,NULL,NULL,NULL,'1 Fictional Way',NULL,'user',NULL,NULL,'USD');
CREATE TABLE manual_balance_history (
    manual_account_id INTEGER NOT NULL REFERENCES manual_accounts(id),
    date              TEXT NOT NULL,
    balance           REAL NOT NULL,
    PRIMARY KEY (manual_account_id, date)
);
INSERT INTO "manual_balance_history" VALUES(1,'2026-12-01',7000.0);
INSERT INTO "manual_balance_history" VALUES(2,'2026-12-01',18000.0);
INSERT INTO "manual_balance_history" VALUES(3,'2026-12-01',500000.0);
CREATE TABLE mcp_tokens (
    id           INTEGER PRIMARY KEY,
    name         TEXT NOT NULL,
    token_hash   TEXT NOT NULL UNIQUE,        -- SHA-256 of the token
    last4        TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    last_used_at TEXT,
    revoked_at   TEXT
);
CREATE TABLE pdf_templates (
    id          TEXT PRIMARY KEY,          -- template_id = sha1 of layout_id and the canonical config
    layout_id   TEXT NOT NULL UNIQUE,      -- sha1 of the layout fingerprint
    fingerprint TEXT NOT NULL,             -- JSON, masked/generic only, no statement text or numbers
    config      TEXT NOT NULL,             -- JSON, validated shape, no numbers
    source      TEXT NOT NULL CHECK (source IN ('user', 'ai')),
    created_at  TEXT NOT NULL
);
CREATE TABLE pending_actions (
    id         INTEGER PRIMARY KEY,
    tool       TEXT NOT NULL,                 -- finance_set_category | finance_add_rule | finance_set_cap
    arguments  TEXT NOT NULL,                 -- JSON, as validated
    summary    TEXT NOT NULL,                 -- the change in plain words (what the owner approves or rejects)
    client     TEXT,                          -- the MCP client's name (its clientInfo) when the call carries it: over
                                              -- stdio, or the 2026 protocol over HTTP (a stateless 2025 POST doesn't).
                                              -- A display name only, whatever the client says: never who recorded it
    status     TEXT NOT NULL DEFAULT 'pending'
                   CHECK (status IN ('pending', 'approved', 'rejected', 'applied', 'failed')),
    created_at TEXT NOT NULL,                 -- UTC timestamp
    decided_at TEXT,
    result     TEXT,                          -- JSON: what applying it did (or why it failed)
    origin     TEXT NOT NULL DEFAULT 'mcp',   -- v14: who recorded it, set by the code path that did (mcp_state.ORIGINS:
                                              -- mcp the MCP server, ask the Ask panel's turn); rows from before are mcp
    held_by    TEXT                           -- v14: the Ask turn that recorded it, while that turn runs: not listed, not
                                              -- decidable (mcp_state.decide claims only rows with none) until released
);
CREATE TABLE plaid_category_map (
    pfc_code    TEXT PRIMARY KEY,
    category_id INTEGER NOT NULL REFERENCES categories(id)
);
INSERT INTO "plaid_category_map" VALUES('INCOME',10);
INSERT INTO "plaid_category_map" VALUES('TRANSFER_IN',11);
INSERT INTO "plaid_category_map" VALUES('TRANSFER_OUT',11);
INSERT INTO "plaid_category_map" VALUES('LOAN_PAYMENTS',11);
INSERT INTO "plaid_category_map" VALUES('LOAN_PAYMENTS_MORTGAGE_PAYMENT',1);
INSERT INTO "plaid_category_map" VALUES('LOAN_PAYMENTS_CAR_PAYMENT',22);
INSERT INTO "plaid_category_map" VALUES('LOAN_DISBURSEMENTS',11);
INSERT INTO "plaid_category_map" VALUES('BANK_FEES',12);
INSERT INTO "plaid_category_map" VALUES('ENTERTAINMENT',7);
INSERT INTO "plaid_category_map" VALUES('FOOD_AND_DRINK',3);
INSERT INTO "plaid_category_map" VALUES('FOOD_AND_DRINK_GROCERIES',2);
INSERT INTO "plaid_category_map" VALUES('GENERAL_MERCHANDISE',5);
INSERT INTO "plaid_category_map" VALUES('HOME_IMPROVEMENT',5);
INSERT INTO "plaid_category_map" VALUES('MEDICAL',8);
INSERT INTO "plaid_category_map" VALUES('PERSONAL_CARE',8);
INSERT INTO "plaid_category_map" VALUES('GENERAL_SERVICES',13);
INSERT INTO "plaid_category_map" VALUES('GOVERNMENT_AND_NON_PROFIT',13);
INSERT INTO "plaid_category_map" VALUES('TRANSPORTATION',4);
INSERT INTO "plaid_category_map" VALUES('TRAVEL',9);
INSERT INTO "plaid_category_map" VALUES('RENT_AND_UTILITIES',1);
INSERT INTO "plaid_category_map" VALUES('FOOD_AND_DRINK_COFFEE',17);
INSERT INTO "plaid_category_map" VALUES('FOOD_AND_DRINK_BEER_WINE_AND_LIQUOR',18);
INSERT INTO "plaid_category_map" VALUES('TRANSPORTATION_GAS',19);
INSERT INTO "plaid_category_map" VALUES('TRANSPORTATION_PARKING',20);
INSERT INTO "plaid_category_map" VALUES('TRANSPORTATION_TAXIS_AND_RIDE_SHARES',21);
INSERT INTO "plaid_category_map" VALUES('TRANSPORTATION_PUBLIC_TRANSIT',24);
INSERT INTO "plaid_category_map" VALUES('GENERAL_SERVICES_AUTOMOTIVE',23);
INSERT INTO "plaid_category_map" VALUES('GENERAL_SERVICES_INSURANCE',27);
INSERT INTO "plaid_category_map" VALUES('GENERAL_SERVICES_EDUCATION',36);
INSERT INTO "plaid_category_map" VALUES('GENERAL_MERCHANDISE_CLOTHING_AND_ACCESSORIES',25);
INSERT INTO "plaid_category_map" VALUES('GENERAL_MERCHANDISE_ELECTRONICS',26);
INSERT INTO "plaid_category_map" VALUES('GENERAL_MERCHANDISE_PET_SUPPLIES',35);
INSERT INTO "plaid_category_map" VALUES('GENERAL_MERCHANDISE_GIFTS_AND_NOVELTIES',34);
INSERT INTO "plaid_category_map" VALUES('GENERAL_MERCHANDISE_PHARMACIES_AND_SUPPLEMENTS',30);
INSERT INTO "plaid_category_map" VALUES('MEDICAL_PHARMACIES_AND_SUPPLEMENTS',30);
INSERT INTO "plaid_category_map" VALUES('MEDICAL_DENTAL_CARE',31);
INSERT INTO "plaid_category_map" VALUES('MEDICAL_PRIMARY_CARE',31);
INSERT INTO "plaid_category_map" VALUES('MEDICAL_VETERINARY_SERVICES',35);
INSERT INTO "plaid_category_map" VALUES('PERSONAL_CARE_GYMS_AND_FITNESS_CENTERS',29);
INSERT INTO "plaid_category_map" VALUES('PERSONAL_CARE_HAIR_AND_BEAUTY',28);
INSERT INTO "plaid_category_map" VALUES('PERSONAL_CARE_LAUNDRY_AND_DRY_CLEANING',28);
INSERT INTO "plaid_category_map" VALUES('PERSONAL_CARE_OTHER_PERSONAL_CARE',28);
INSERT INTO "plaid_category_map" VALUES('HOME_IMPROVEMENT_FURNITURE',15);
INSERT INTO "plaid_category_map" VALUES('HOME_IMPROVEMENT_REPAIR_AND_MAINTENANCE',16);
INSERT INTO "plaid_category_map" VALUES('RENT_AND_UTILITIES_INTERNET_AND_CABLE',14);
INSERT INTO "plaid_category_map" VALUES('RENT_AND_UTILITIES_TELEPHONE',14);
INSERT INTO "plaid_category_map" VALUES('TRAVEL_LODGING',33);
INSERT INTO "plaid_category_map" VALUES('GOVERNMENT_AND_NON_PROFIT_DONATIONS',34);
CREATE TABLE rule_deletions (
    id               INTEGER PRIMARY KEY,
    receipt_hash     TEXT NOT NULL UNIQUE,   -- sha256 hex of the receipt handed to the caller
    rule_id          INTEGER NOT NULL,       -- the rule as it was (rules.*)
    match_field      TEXT NOT NULL,
    match_type       TEXT NOT NULL,
    pattern          TEXT NOT NULL,
    category_id      INTEGER NOT NULL REFERENCES categories(id),
    priority         INTEGER NOT NULL,
    created_from     TEXT,
    created_at       TEXT NOT NULL,
    filed            INTEGER NOT NULL,       -- rows it had filed: the ones this delete detached
    deleted_at       TEXT NOT NULL,          -- UTC timestamps
    restored_at      TEXT,
    restored_rule_id INTEGER
);
CREATE TABLE rules (
    id           INTEGER PRIMARY KEY,
    match_field  TEXT NOT NULL CHECK (match_field IN ('merchant_name', 'name')),
    match_type   TEXT NOT NULL DEFAULT 'exact' CHECK (match_type IN ('exact', 'regex')),
    pattern      TEXT NOT NULL,               -- exact: case-insensitive equality; regex: Python re.search, case-insensitive
    category_id  INTEGER NOT NULL REFERENCES categories(id),
    priority     INTEGER NOT NULL DEFAULT 100, -- higher wins; ties -> lower id
    created_from TEXT,                        -- user | ai | <free text>
    created_at   TEXT NOT NULL,
    UNIQUE (match_field, match_type, pattern)
);
CREATE TABLE saved_filters (
    id         INTEGER PRIMARY KEY,
    name       TEXT NOT NULL UNIQUE COLLATE NOCASE,
    filters    TEXT NOT NULL,                  -- JSON {q, category, bank, kind, tag} (empty ones left out)
    created_at TEXT NOT NULL
);
CREATE TABLE security_logos (
    ticker     TEXT PRIMARY KEY,
    png        BLOB,
    source     TEXT NOT NULL CHECK (source IN ('fmp', 'none')),
    fetched_at TEXT NOT NULL
);
CREATE TABLE settings (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,                 -- JSON
    updated_at TEXT NOT NULL
);
INSERT INTO "settings" VALUES('networth.mode','"custom"','2026-11-01T00:00:00Z');
CREATE TABLE simplefin_requests (
    id         INTEGER PRIMARY KEY,
    at         TEXT NOT NULL,                 -- UTC timestamp
    day        TEXT NOT NULL,                 -- local YYYY-MM-DD
    trigger    TEXT NOT NULL CHECK (trigger IN ('daily', 'manual', 'confirm', 'backfill')),
    start_date TEXT,                          -- the window asked for: YYYY-MM-DD
    end_date   TEXT,
    outcome    TEXT NOT NULL DEFAULT 'pending',  -- pending | ok | error | disconnected | limited | blocked
    note       TEXT                           -- what happened, in words (never a URL or a token)
);
CREATE TABLE sync_log (
    id          INTEGER PRIMARY KEY,
    item_id     TEXT NOT NULL,
    started_at  TEXT NOT NULL,
    finished_at TEXT,
    added       INTEGER NOT NULL DEFAULT 0,
    modified    INTEGER NOT NULL DEFAULT 0,
    removed     INTEGER NOT NULL DEFAULT 0,
    error       TEXT,                         -- NULL = transactions sync succeeded
    details     TEXT                          -- JSON: balances / liabilities / investments outcome
);
CREATE TABLE tags (
    id         INTEGER PRIMARY KEY,
    name       TEXT NOT NULL UNIQUE COLLATE NOCASE,
    created_at TEXT NOT NULL
);
CREATE TABLE tracked_bills (
    id                    INTEGER PRIMARY KEY,
    merchant_key          TEXT NOT NULL UNIQUE,   -- insights.merchant_key(merchant_name, name): the bill
    merchant              TEXT NOT NULL,          -- its name as shown when it was tracked
    cadence               TEXT NOT NULL CHECK (cadence IN ('weekly', 'biweekly', 'monthly', 'bimonthly', 'quarterly',
                                                           'semiannual', 'yearly')),
    variable              INTEGER NOT NULL CHECK (variable IN (0, 1)),   -- 1: the amount changes each time
    usual_low             REAL CHECK (usual_low IS NULL OR usual_low > 0),  -- "Usually about": one amount (low = high)
    usual_high            REAL CHECK (usual_high IS NULL OR (usual_low IS NOT NULL AND usual_high >= usual_low)),
    anchor_date           TEXT NOT NULL,          -- the charge it starts from: local YYYY-MM-DD
    anchor_amount         REAL NOT NULL,
    anchor_transaction_id TEXT,
    created_at            TEXT NOT NULL,          -- UTC timestamps
    updated_at            TEXT NOT NULL,
    stopped_at            TEXT
);
CREATE TABLE transaction_notes (
    transaction_id TEXT PRIMARY KEY REFERENCES transactions(transaction_id),
    note           TEXT NOT NULL,
    updated_at     TEXT NOT NULL
);
CREATE TABLE transaction_splits (
    id             INTEGER PRIMARY KEY,
    transaction_id TEXT NOT NULL REFERENCES transactions(transaction_id),
    line           INTEGER NOT NULL,           -- 1, 2, ... in the order shown
    category_id    INTEGER NOT NULL REFERENCES categories(id),
    amount         REAL NOT NULL,              -- whole cents
    created_at     TEXT NOT NULL,
    UNIQUE (transaction_id, line)
);
CREATE TABLE transaction_tags (
    transaction_id TEXT NOT NULL REFERENCES transactions(transaction_id),
    tag_id         INTEGER NOT NULL REFERENCES tags(id),
    PRIMARY KEY (transaction_id, tag_id)
);
CREATE TABLE "transactions" (
    transaction_id         TEXT PRIMARY KEY,
    account_id             TEXT NOT NULL REFERENCES accounts(account_id),
    item_id                TEXT NOT NULL REFERENCES items(item_id),
    date                   TEXT NOT NULL,     -- YYYY-MM-DD (posted date, or pending date)
    authorized_date        TEXT,
    name                   TEXT,
    merchant_name          TEXT,
    amount                 REAL NOT NULL,     -- Plaid sign: POSITIVE = money OUT, NEGATIVE = money IN
    iso_currency           TEXT,
    pending                INTEGER NOT NULL DEFAULT 0,
    pending_transaction_id TEXT,
    payment_channel        TEXT,              -- online | in store | other
    pfc_primary            TEXT,              -- Plaid personal_finance_category.primary
    pfc_detailed           TEXT,
    pfc_confidence         TEXT,              -- VERY_HIGH | HIGH | MEDIUM | LOW | UNKNOWN
    logo_url               TEXT,
    website                TEXT,
    location_json          TEXT,
    counterparties_json    TEXT,
    raw_json               TEXT,              -- full Plaid transaction object
    removed                INTEGER NOT NULL DEFAULT 0,  -- 1 = Plaid / SimpleFIN removed it; row kept
    first_seen_at          TEXT NOT NULL,
    updated_at             TEXT NOT NULL,
    source                 TEXT NOT NULL DEFAULT 'plaid' CHECK (source IN ('plaid', 'import', 'simplefin', 'enablebanking')),
    import_id              INTEGER REFERENCES imports(id),
    fitid                  TEXT
);
INSERT INTO "transactions" VALUES('t1','acc_chk','item_a','2026-11-02',NULL,'Fictional Store',NULL,42.5,'USD',0,NULL,NULL,'FOOD_AND_DRINK','FOOD_AND_DRINK_GROCERIES',NULL,NULL,NULL,NULL,NULL,'{}',0,'2026-11-01T00:00:00Z','2026-11-01T00:00:00Z','plaid',NULL,NULL);
INSERT INTO "transactions" VALUES('t2','acc_chk','item_a','2026-11-02',NULL,'Fictional Store',NULL,-3000.0,'USD',0,NULL,NULL,'INCOME','INCOME',NULL,NULL,NULL,NULL,NULL,'{}',0,'2026-11-01T00:00:00Z','2026-11-01T00:00:00Z','plaid',NULL,NULL);
CREATE TABLE vin_decodes (
    vin           TEXT PRIMARY KEY,
    vehicle_year  INTEGER,
    vehicle_make  TEXT,
    vehicle_model TEXT,
    vehicle_trim  TEXT,
    fetched_at    TEXT NOT NULL,
    specs_json    TEXT                        -- v8: the extended decode's specs and safety equipment ({} = none)
);
CREATE TRIGGER trg_classifications_protect_user
BEFORE UPDATE ON classifications
WHEN OLD.source = 'user' AND NEW.source <> 'user'
BEGIN
    SELECT RAISE(ABORT, 'user classifications are never overwritten');
END;
CREATE TRIGGER trg_classifications_detached_changed
AFTER UPDATE OF category_id, source, rule_id ON classifications
WHEN NEW.detached_by IS NOT NULL AND NEW.detached_by IS OLD.detached_by
BEGIN
    UPDATE classifications SET detached_by = NULL WHERE transaction_id = NEW.transaction_id;
END;
CREATE TRIGGER trg_simplefin_requests_day_cap
BEFORE INSERT ON simplefin_requests
WHEN (SELECT COUNT(*) FROM simplefin_requests WHERE day = NEW.day) >= 24
BEGIN
    SELECT RAISE(ABORT, 'SimpleFIN request budget used up for today');
END;
CREATE TRIGGER trg_simplefin_requests_manual_cap
BEFORE INSERT ON simplefin_requests
WHEN NEW.trigger = 'manual'
 AND (SELECT COUNT(*) FROM simplefin_requests WHERE day = NEW.day AND trigger = 'manual') >= 6
BEGIN
    SELECT RAISE(ABORT, 'SimpleFIN allows 6 manual syncs a day');
END;
CREATE INDEX idx_loan_payments_loan ON loan_payments(loan_id);
CREATE INDEX idx_asset_valuations_account ON asset_valuations(account_id, fetched_at);
CREATE INDEX idx_api_calls_provider ON api_calls(provider, day);
CREATE INDEX idx_api_calls_account ON api_calls(account_id, provider, day);
CREATE INDEX idx_simplefin_requests_day ON simplefin_requests(day, trigger);
CREATE INDEX idx_transaction_splits_txn ON transaction_splits(transaction_id);
CREATE INDEX idx_transaction_tags_tag ON transaction_tags(tag_id);
CREATE INDEX idx_goal_entries_goal ON goal_entries(goal_id, date);
CREATE VIEW v_items AS
SELECT item_id, institution_id, institution_name, status, error_code, error_message, products,
       txn_update_status, created_at, last_sync_at, removed_at, provider
FROM items;
CREATE VIEW v_transactions AS
SELECT
    t.transaction_id,
    t.date,
    substr(t.date, 1, 7)                                    AS month,
    t.authorized_date,
    t.name,
    t.merchant_name,
    t.amount,
    t.amount                                                AS spend,
    t.iso_currency,
    t.pending,
    t.payment_channel,
    t.pfc_primary,
    t.pfc_detailed,
    t.pfc_confidence,
    cat.id                                                  AS category_id,
    cat.name                                                AS category,
    CASE
        WHEN c.category_id IS NOT NULL THEN c.source
        WHEN COALESCE(dm.category_id, pm.category_id) IS NOT NULL THEN 'plaid'
        ELSE 'default'
    END                                                     AS category_source,
    c.confidence                                            AS category_confidence,
    c.note                                                  AS category_note,
    cat.is_income,
    cat.is_transfer,
    t.account_id,
    COALESCE(a.name, ma.name)                               AS account_name,  -- ma: an imported row's manual account
    a.mask                                                  AS account_mask,
    a.type                                                  AS account_type,
    a.subtype                                               AS account_subtype,
    t.item_id,
    COALESCE(i.institution_name, ma.institution)            AS institution_name,
    t.website,
    t.logo_url,
    r.verdict                                               AS ai_verdict,
    r.note                                                  AS ai_note,
    -- flagged by the AI and not decided by the user since (a user classification, or a user rule)
    CASE WHEN r.verdict = 'flagged'
          AND NOT (COALESCE(c.source = 'user' OR (c.source = 'rule' AND COALESCE(ru.created_from, dl.created_from) = 'user'), 0)
                   AND c.updated_at >= r.reviewed_at)
         THEN 1 ELSE 0 END                                  AS ai_flagged,
    t.source                                                AS source   -- plaid | import (TASK-18)
FROM transactions t
LEFT JOIN accounts a            ON a.account_id = t.account_id
LEFT JOIN items i               ON i.item_id = t.item_id
LEFT JOIN manual_accounts ma    ON t.source = 'import' AND ma.id = CAST(substr(t.account_id, 8) AS INTEGER)
LEFT JOIN classifications c     ON c.transaction_id = t.transaction_id
LEFT JOIN rules ru              ON ru.id = c.rule_id
LEFT JOIN rule_deletions dl     ON dl.id = c.detached_by AND c.rule_id IS NULL   -- v15: filed by a rule since deleted
LEFT JOIN ai_reviews r          ON r.transaction_id = t.transaction_id
LEFT JOIN plaid_category_map dm ON dm.pfc_code = t.pfc_detailed
LEFT JOIN plaid_category_map pm ON pm.pfc_code = t.pfc_primary
LEFT JOIN categories cat        ON cat.id = COALESCE(
    c.category_id, dm.category_id, pm.category_id,
    (SELECT id FROM categories WHERE name = 'Other'))
WHERE t.removed = 0 AND (t.account_id IS NULL OR t.account_id = '' OR NOT EXISTS (SELECT 1 FROM settings s, json_each(CASE WHEN json_valid(s.value) THEN CASE WHEN json_type(s.value) = 'array' THEN s.value ELSE '[]' END ELSE '[]' END) j WHERE s.key = 'excluded_accounts' AND typeof(j.value) = 'text' AND j.value <> '' AND j.value = t.account_id));
CREATE VIEW v_monthly_category_spend AS
SELECT
    v.month,
    v.category,
    ROUND(SUM(v.spend), 2)                                          AS spend,
    c.monthly_cap                                                   AS cap,
    CASE WHEN c.monthly_cap IS NOT NULL AND SUM(v.spend) > c.monthly_cap THEN 1 ELSE 0 END
                                                                    AS over_cap,
    COUNT(*)                                                        AS txn_count,
    c.is_income,
    c.is_transfer
FROM v_transactions v
JOIN categories c ON c.id = v.category_id
GROUP BY v.month, v.category_id;
CREATE VIEW v_spend_lines AS
SELECT v.transaction_id, NULL AS split_line, v.date, v.month, v.name, v.merchant_name, v.amount, v.spend, v.pending,
       v.iso_currency, v.category_id, v.category, v.category_source, v.is_income, v.is_transfer, v.account_id,
       v.account_name, v.account_mask, v.account_type, v.item_id, v.institution_name, v.pfc_primary, v.pfc_detailed
FROM v_transactions v
WHERE NOT EXISTS (SELECT 1 FROM transaction_splits s WHERE s.transaction_id = v.transaction_id)
UNION ALL
SELECT v.transaction_id, s.line, v.date, v.month, v.name, v.merchant_name, s.amount, s.amount, v.pending,
       v.iso_currency, cat.id, cat.name, 'split', cat.is_income, cat.is_transfer, v.account_id, v.account_name,
       v.account_mask, v.account_type, v.item_id, v.institution_name, v.pfc_primary, v.pfc_detailed
FROM transaction_splits s
JOIN v_transactions v ON v.transaction_id = s.transaction_id
JOIN categories cat   ON cat.id = s.category_id;
CREATE INDEX idx_transactions_date ON transactions(date);
CREATE INDEX idx_transactions_item ON transactions(item_id);
CREATE INDEX idx_transactions_account ON transactions(account_id);
CREATE INDEX idx_transactions_merchant ON transactions(merchant_name);
CREATE UNIQUE INDEX idx_transactions_fitid ON transactions(account_id, fitid)
            WHERE fitid IS NOT NULL;
COMMIT;
