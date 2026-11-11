# CLAUDE.md

Guidance for working in this repo. Personal-use project (may be published to GitHub).

## What this is

**FinanceTracker** — a personal finance app (accounts, transactions, budgets, reports,
multi-currency, investments, bank-statement importers). It exists in two largely independent
codebases:

1. **Flask web app** (the primary one) — a single big `app.py` + Jinja `templates/`, backed
   by SQLite. This is what you're almost always working on.
2. **Desktop/mobile app** (`desktop/`) — a *separate* Tauri (Rust) + React/Vite rewrite that
   talks to SQLite directly via Tauri commands. It does **not** import or call the Flask app.
   Changing one does not change the other; they only share the data model conceptually.

The former SaaS mode (Stripe, multi-tenant) and email-receipt ingestion were removed; old
databases may still contain unused `email_inboxes` / `email_transactions` tables.

## Running the web app

```bash
uv sync               # .venv from uv.lock, dev group included; Python pinned in .python-version
uv run python app.py   # http://localhost:8000 (FLASK_DEBUG=1 for the debugger)
uv run pytest          # test suite
```

Use `uv` for all Python work here: it's a uv project (`pyproject.toml` + `uv.lock`, `package = false`).
Add dependencies with `uv add <pkg>` (`uv add --dev` for tools) and commit the updated `uv.lock`; no
`requirements*.txt`, bare `pip` or `python -m venv`. Docker (`uv sync --locked --no-default-groups`) and CI
(`uv sync --locked`) install from the lock, so a stale lock fails the build.

The SQLite DB is auto-created on first request via `init_db()`, which then runs the schema
migrations. Default path is `finance.db` in the repo root (override with `DATABASE`). Register
a user in the UI to get started; registration closes once a user exists
(`REGISTRATION_ENABLED=true` keeps it open). `.env` is loaded via python-dotenv.

Docker: `docker compose up -d` → `http://localhost:8000`; data (DB, secret key, statement
folders) on the `/data` volume.

## Architecture & conventions (Flask app)

- **Everything lives in `app.py`** (~7600 lines): config, the SQL schema in `init_db()`,
  migrations, all helpers, the bank parsers and all `@app.route` handlers. There is no
  blueprint/package split — when adding a feature, follow the existing flat style (route +
  helper functions in the same file).
- **DB access:** raw `sqlite3` via `get_db()` (per-request connection on Flask `g`,
  `row_factory = sqlite3.Row`). No ORM. Write SQL directly; always scope queries by
  `user_id = current_user.id` for user data.
- **Auth:** `flask-login`; routes are gated with `@login_required`. Passwords hashed with
  `pbkdf2:sha256` (`hash_password`). CSRF protection is the `reject_cross_site_writes`
  Origin/Referer check plus `SameSite=Lax` cookies — no tokens needed in forms.
- **Templates:** Jinja in `templates/`, Bootstrap-based, charts via Chart.js. Bootstrap, Bootstrap
  Icons and Chart.js are vendored, byte-identical to their npm releases, in `static/vendor/`
  (no CDN; the CSP allows only `'self'`). Values
  placed inside `<script>` must go through `|tojson`. Shared fragments live in
  `templates/_macros.html`. Jinja globals: `format_currency`, `user_base_currency()`,
  `supported_currencies`, `registration_open()`.
- **Schema changes:** append a function to `MIGRATIONS` in `app.py` (run once each, tracked
  by `PRAGMA user_version`); never edit or reorder existing ones. New tables can also go in
  the `CREATE TABLE IF NOT EXISTS` script in `init_db()`. Never delete `finance.db` to
  "rebuild" — it is real data.
- **Balances:** `accounts.opening_balance` + income - expense + transfers. Income/expense
  amounts are positive magnitudes; a `transfer` row's amount is **signed** (+ in, - out), and
  the two legs of a transfer between own accounts point at each other (`transfer_peer_id`).
  Use `signed_transaction_amount` / the `transaction_amount` macro to show amounts.
  `upsert_transaction_by_external_id` takes the signed bank amount.
- **Form numbers:** use `form_amount()` (raises `FormInputError`, shown as a flash message)
  rather than bare `float(request.form[...])`.

### Currency / FX
- Per-account native currency; aggregates convert to a user **base currency** (default `EUR`).
- Rates synced from the **ECB** daily XML (`ECB_RATES_URL`) once a day by
  `ensure_daily_rates` (committed; retried at most hourly when offline), stored in
  `exchange_rates`, and loaded once per request into `g.fx_rates`.
- `get_conversion_rate` uses direct, inverse, then cross rates through the base currency. A
  still-missing rate converts 1:1 *and* is recorded in `g.missing_rates`, which `base.html`
  shows as a warning.
- Use `Decimal` for money/quantity math (see the `DECIMAL_*` constants), not float.

### Spending groups, savings, liquidity
- Expense categories carry `expense_group` (`EXPENSE_GROUPS`: fixed, optimizable, discretionary,
  extraordinary; NULL = none, set on the Categories page). `income_split` splits a period's income
  into the groups (its `category_totals`, so net of refunds), "Not classified" and what was saved.
- `savings_destinations`: the period's savings per asset class (buys + deposits - sales - withdrawals
  of the Investments page's holdings); the rest is "Kept as cash", negative when more was invested.
- `liquidity_in_months`: the Overview's liquidity over the last 12 months' monthly spending without
  the extraordinary, over fixed + optimizable alone ("essentials"), and over their monthly income.

### Imports
- The Import page (`/import`, `render_import_page`) holds every manual importer, a tab each:
  Statements (a card per `BANK_IMPORT_SOURCES` source, then Mintos; their previews post to
  `/import/bank/*` and `/import/mintos/*`), CSV file (`import_csv`) and Backup (exports, restore,
  categories/rules CSV). Send users back with `url_for('import_page', tab=...)`.
- Bank parsers (`parse_revolut_csv`, `parse_trade_republic_csv`, `parse_b100_csv`,
  `parse_edenred_xlsx`, `parse_iberia_cards_xlsx`, `parse_mintos_xlsx`) read files from
  `DATA_DIR/raw/<bank>/`.
- Every importer writes through `upsert_transaction_by_external_id`: re-imports refresh bank
  data but keep the row's existing category and transaction type. Every transaction has an
  `id_transaction` (manual rows get `manual_<random>` from a trigger).
- Category matching for imports: `match_import_category` (rules via `load_category_rules` +
  `auto_categorize_transaction`, then a loose name match).
- Revolut merges every pocket of a currency into one account. Its credit card's purchases
  aren't in the wallet feed, only the repayment pair into the `CREDIT` pocket; the Sync page
  fetches the card pocket on its own. Without a card account the repayment's current-account
  leg is booked as an expense (`REVOLUT_CREDIT_REPAYMENT_TEXT`) and the card rows are skipped.
  With `credit_account_id` set on the Import page (optionally from `credit_from_date`), the
  card pocket's rows (`parse_revolut_csv`'s `card_rows`: purchases and withdrawals as expenses,
  refunds as income) are booked in that account, and each repayment is a transfer:
  `link_revolut_card_repayments` links the card leg to the row that paid it (the wallet's
  `rev_` leg or the bank feed's `rvb_` row of that amount within 3 days) and retypes it, also
  for repayments booked as spending before. The account's balance is checked against the
  pocket's running balance on every import.
  A Revolut refund (`REVOLUT_REFUND_TYPES`, `refund_of`) is income carrying the category of the
  purchase it reverses, so both cancel in that category's spending: `refunded_purchase_category`
  (the expense its description names after "Refund from ", else one of the same payee, up to
  `REFUND_PURCHASE_WINDOW_DAYS` before, exact amount first, only when one category results) sets
  it on a newly imported refund, and `categorize_bank_feed_from_wallet` does the same for the
  bank feed's row. A re-import never changes a refund's category.
  With "create investments" on, the money-market fund pocket (`SAVINGS_EXTERNAL`) goes to a
  Money Market Fund holding instead (see Investments). The USD/GBP funds aren't in the wallet
  feed: each sync fetches them on their own (`internalPocketId`, see Bank import & Sync). The USD
  fund is an older pocket typed `SAVINGS`, recognised by the fund's name on its transfers
  (`REVOLUT_FUND_POCKET_NAMES`, only where the currency has no `SAVINGS_EXTERNAL` pocket); its
  balance column is no running balance, so it gets no valuations (value it by hand).

### Investments
- Tables: `investment_holdings`, `investment_operations`, `investment_snapshots`,
  `investment_valuations`, `market_symbol_cache`. Routes under `/investments/...`.
- Asset classes in `INVESTMENT_ASSET_CLASSES`; live prices pulled from **Stooq** and
  **Yahoo Finance** chart/search endpoints (cached in-memory + DB).
- `VALUATION_TRACKED_CLASSES` (Mintos, Fixed Income Fund) move through evolution valuations:
  the return lives in the value itself â€” never also write a 'dividend' operation for it.
  Evolution baselines come from `get_holding_base_value` (last valuation + contributions
  since). Trades only overwrite `current_price` via `trade_price_or_current`.
- `TOTAL_VALUE_CLASSES` (Mintos Lending, Money Market Fund) hold one total value: quantity 1,
  `avg_cost` = money put in, `current_price` = value. `deposit`/`withdrawal` operations go
  through `apply_total_value_flow`; evolutions set the value. Revolut's money-market fund
  pockets import this way (`import_revolut_fund_ops`, valued at the pocket's running balance;
  a holding valued by hand until then has its typed-in amounts replaced). Their return % is
  on the average money invested (`get_average_invested_capital`, Modified Dietz), not today's balance.
- Mintos statements (`parse_mintos_xlsx`, every file in `data/raw/mintos/`, the newest sets the
  value): Deposits/Withdrawal rows become deposit/withdrawal operations; the value is deposits -
  withdrawals + earnings (interest and bonuses, less tax and fees), summed unrounded since
  interest comes in fractions of a cent.
- A holding with `linked_account_id` mirrors a cash account (e.g. a 3% current account): its
  value is that account's balance and its return the income in `linked_category_id`
  (`get_linked_cash_components`), plus its own dividend operations. Its % is on the account's
  average balance since its first transaction (`get_average_account_balance`).
- `LIQUID_ASSET_CLASSES` (Money Market Fund) are liquidity too: the overview's Liquidity and
  Cash accounts include them, they stay investments everywhere else, and net worth counts
  them once (like a linked cash account).
- See `ROADMAP.md` for known gaps (transfers, refunds).

### Bank import & Sync page
- File importers: `BANK_IMPORT_SOURCES` + `BANK_IMPORT_PARSERS` in `app.py`; files live in
  `DATA_DIR/raw/<source>/` (gitignored), dedup by `id_transaction`. Sources marked `archived`
  (B100, Iberia Cards, MyInvestor) are no longer used but kept to re-import historic exports.
- `/sync` (`sync_connectors.py`, the only module besides `app.py`): Revolut (the web app's API,
  with the session of a login window or a pasted cURL), Trade Republic (`pytr`),
  Bankinter/ING/Revolut (Enable Banking PSD2).
  Revolut's session comes from `capture_revolut_session` ("Log in and sync": Playwright opens an
  installed Chromium browser on the profile `instance/revolut_browser`, reads the headers of the
  page's first logged-in request and clears every cookie before closing but Revolut's two device
  cookies, `REVOLUT_DEVICE_COOKIES`, so a login isn't a new device each time; the `browser`
  dependency group, left out of Docker) or `parse_revolut_curl`. Either way
  `sync_revolut_session` fetches the wallet plus every pocket fetched on its own, into one file:
  only the fund pockets and the credit card (`REVOLUT_POCKET_KINDS`), named by `revolut.scopes`
  (earlier syncs), the files (`parse_revolut_csv`'s `pockets`), the wallet endpoint
  (`fetch_revolut_wallet`) or a pasted pocket cURL. Never a vault or the current account: their
  own feeds reach back to moves the app holds in another form (it broke the EUR balance once).
  `revolut.scopes` (ids and dates only) also holds when each was last fetched: a sync asks each
  for the month before that, a new pocket for two years, and `fetch_revolut_transactions` drops
  rows from before the date asked (Revolut answers with a quiet pocket's rows however old).
  A fund pocket's own feed lists each day's return ("Interest earned", `REVOLUT_FUND_RETURN_PREFIXES`):
  a `RETURN` row that only sets that day's valuation, never a deposit. Rows to and from Revolut's
  "prefunding wallet" (`REVOLUT_FUND_INTERNAL_TEXT`) are the fund's own side of a move and are
  skipped. The wallet and custom-category endpoints both answered on the first live run;
  `sync.revolut` records what each sync fetched and every pocket's balance, and
  `sync.revolut_outcome` its messages (shown on the card: the login window keeps the request open,
  and a page left meanwhile loses its flashes).
  Revolut has two feeds: `revolut_bank` (Enable Banking, current accounts, ids `rvb_`; its currency
  accounts share one IBAN, so they map by "IBAN CUR", `key_by_currency`) books the
  cash from its from-date, which its first import sets to the wallet sync's newest day
  (`revolut_wallet_last_date`; that day's rows already booked are dropped one for one); from then
  the wallet cURL (`revolut`, ids `rev_`) skips cash rows and only adds the fund pockets. The bank
  feed brings no category: each wallet import gives uncategorized `rvb_` income/expenses the
  category of the same move in the wallet files (any day or currency, same signed amount, ±3 days;
  `categorize_bank_feed_from_wallet`), if it is of the row's type. Fund
  transfers in the bank feed become fund ops too (`parse_revolut_bank_csv`); a move booked by
  both feeds (same holding, type, amount, ±3 days) is booked once (`import_revolut_fund_ops`). Connectors
  write a CSV in the parser's format into the source folder, then `run_bank_import` runs
  with the settings saved by the last manual import. A TR fund switch
  (`INTERNAL_MUTUAL_FUND_SWITCH`, no cash, no ISIN) becomes `SWITCH_OUT`/`SWITCH_IN` rows
  (`<id>_from`/`<id>_to`) that move units and cost basis between holdings matched by name;
  legs already booked by hand (same holding, type, quantity, ±3 days) are skipped.
  `apply_trade_republic_portfolio` sets prices from TR's portfolio and warns on quantity
  differences, except Private Equity Fund holdings, which take TR's quantity (it includes
  paid, unsettled savings-plan units).
  State lives in user settings: `sync.<source>`, `enable_banking.<source>`,
  `revolut.custom_categories`, `revolut.scopes`, `sync.auto`. See `INSTALL.md`.
- Automatic sync: when `auto_sync_due` (on by default, never in debug mode, at most every
  `AUTO_SYNC_INTERVAL`), `base.html` shows a banner whose script POSTs `/sync/auto`, which runs
  `unattended_sync_steps` (Trade Republic + Enable Banking banks; Revolut's wallet needs a login),
  skipping a source synced in that interval, and answers the messages as JSON. File importers
  imported once (Edenred, Mintos: `folder_import_sources`) are imported again whenever their folder
  has a file changed since `files_imported_at.<source>` (`folder_imports_pending`), without waiting
  for the interval and without bringing the bank syncs forward.

## Data & secrets

- **`finance.db` is real personal financial data**, and so are `data/raw/*`, `data.zip` and any
  `*.db` backup. Do not commit, delete, or paste their contents into anything external. All
  are gitignored; tests use synthetic fixtures only.
- The session key is generated into `instance/secret_key` (gitignored) unless `SECRET_KEY` is set.
- Backups: `/export/database` (complete SQLite snapshot, single-user only) or the
  spreadsheet export `/export/full.zip` / `.xlsx` (accounts, categories, rules,
  transactions), restored via `/import/full`. Only the spreadsheet export is safe to share:
  the database also holds the password hash, `session_token` and `user_settings` (IBANs,
  Enable Banking consent, sync status).
- Credentials that open the bank accounts never belong in the repo or in a chat: the Revolut
  session (a login window's or a pasted cURL's: used once, never stored; the window's profile
  `instance/revolut_browser` keeps only Revolut's device cookies, no session), `~/.pytr/` (pytr's phone, PIN and cookies), the
  Enable Banking `.pem`, `instance/secret_key`. The local `.claude/settings.json` denies Claude
  Read access to them; `.git/hooks/pre-commit` refuses data and key files.
- `.git/hooks/pre-push` (local, not versioned) runs `.git/hooks/scan_push.py` on the commits
  being pushed: values from `finance.db`/`data/raw` and personal-data patterns not listed in
  `scan_push.reviewed.json` refuse the push (it caught real names copied into test fixtures).
  Show the user the NEW hits; record them (`--save-reviewed`) or push with `--no-verify` only on
  their say-so.

## Security model

Single user on localhost, holding real financial data; the GitHub fork is **public**.
In place (keep it that way; `tests/test_security.py` covers it):
- `TRUSTED_HOSTS` (`localhost`, `127.0.0.1` plus the `TRUSTED_HOSTS` env names) answers any
  other `Host` with 400, so a DNS-rebinding website can't reach the app.
- `reject_cross_site_writes`: Origin/Referer must match when present (a request with neither,
  like curl or the tests, is allowed), and `Sec-Fetch-Site: cross-site|same-site` is refused for
  writes and for every `/export/*` download.
- `add_security_headers`: CSP (`connect-src 'self'`, `form-action 'self'`, `frame-ancestors 'none'`),
  `X-Frame-Options`, `nosniff`, `Referrer-Policy: same-origin`, `Cache-Control: no-store`. A form
  POST must not 302 to another site (form-action blocks it): render a forwarding page instead
  (`sync_redirect.html`).
- Sessions carry `users.session_token` (`User.get_id` = `id:token`); logout and password change
  rotate it, which kills every copied cookie. Logins are throttled per (address, username) and
  password changes per user, in each process's memory (`reserve_login_attempt`,
  `LOGIN_MAX_FAILURES`; with gunicorn's 2 workers the effective limit doubles).
- `load_secret_key` refuses the placeholder keys published in old history, from `SECRET_KEY`
  and from the key file alike.
- CSV/XLSX exports neutralise formula-like text (`spreadsheet_safe`); `/import` and backup
  restores undo it exactly (`spreadsheet_unescape`).
- Price and ECB rate fetches go through `fetch_url_bytes` (HTTPS only, size-capped). The Sync
  connectors call Revolut and Enable Banking with `requests`, `allow_redirects=False` and a size
  cap (`read_response_body`); pytr does its own networking. Price lookups still tell Yahoo/Stooq
  which tickers you hold.
- A failing Sync step (`run_sync_step` / `sync_error_message`) is rolled back and flashes only
  the exception type for anything but `SyncError`: exception text and debugger frames can hold
  the Revolut session or the Enable Banking key. Don't sync with `FLASK_DEBUG=1`.

Deliberately **not** implemented (revisit before exposing the app): per-user import folders
(`data/raw` is shared), ownership checks on every form ID, per-user exchange rates, and regex-rule
ReDoS limits.

## Notes

- Tests: `pytest` (`tests/`); `tests/conftest.py` gives each test a fresh DB, stubs the ECB
  fetch, and points the bank folders at a temp dir.
- This is a single-user-focused project; favor simple, direct solutions over abstraction.
