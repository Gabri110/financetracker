# FinanceTracker Installation Guide

FinanceTracker is built for one person on their own machine. The defaults (localhost binding, registration closing after the first user) assume that; read **Exposing it to a network** before doing anything else.

## Local

**Requirements:** [uv](https://docs.astral.sh/uv/) (it installs the Python pinned in `.python-version`; any Python 3.11+ works)

```bash
git clone https://github.com/Gabri110/financetracker.git
cd financetracker
uv sync --no-dev
uv run python app.py
```

The app runs at `http://localhost:8000`. Register your account to get started; registration then closes. The SQLite database is created at `finance.db`, and a random session key at `instance/secret_key`.

## Docker

```bash
docker compose up -d
```

The app listens on `http://localhost:8000` (bound to `127.0.0.1` only). Everything it stores lives on the `finance_data` volume mounted at `/data`:

- `/data/finance.db`: the database
- `/data/secret_key`: the generated session key
- `/data/raw/<bank>/`: bank-statement drop folders

To use a host folder instead of a named volume, map it to `/data` in `docker-compose.yml`.

## Environment Variables

All optional; a `.env` file in the project root is loaded automatically.

| Variable | Default | Description |
|---|---|---|
| `SECRET_KEY` | generated | Session signing key. When unset, a random key is created once and stored in `SECRET_KEY_FILE`. |
| `SECRET_KEY_FILE` | `instance/secret_key` | Where the generated key is kept (`/data/secret_key` in Docker). |
| `TRUSTED_HOSTS` | (none) | Extra host names the app answers to, comma-separated. `localhost` and `127.0.0.1` are always allowed; any other `Host` gets 400 (blocks DNS rebinding). Add a reverse-proxy name here. |
| `DATABASE` | `finance.db` | Path to the SQLite database file. |
| `DATA_DIR` | `data` | Folder holding the `raw/<bank>/` statement drop folders. |
| `REGISTRATION_ENABLED` | `false` | `true` keeps registration open after the first user exists. |
| `FLASK_DEBUG` | off | `1` enables the Flask debugger when running `python app.py`. Never on a reachable host. |
| `ENABLE_BANKING_APP_ID` | — | Enable Banking application id (Sync page, Bankinter/ING/Revolut). |
| `ENABLE_BANKING_KEY_PATH` | — | Path to that application's private key `.pem` (keep it outside the repository). |
| `ENABLE_BANKING_REDIRECT_URL` | `http://localhost:8000/sync/callback` | Redirect URL registered in Enable Banking. |

## Sync connectors (`/sync`)

The Sync page fetches data per source, writes it to `DATA_DIR/raw/<source>/` and imports it with
the settings saved by your last manual import on **Import** (do one manual import per
source first, to map its accounts). Back up `finance.db` before the first sync.

- **Revolut** — no setup. Click **Log in and sync**: a browser window opens at app.revolut.com
  (the first installed of Chrome, Brave, Edge or Chromium; `REVOLUT_BROWSER_PATH` picks another,
  and without any `uv run playwright install chromium` downloads one). Log in there and approve
  it on your phone; the app reads the session from the page's own requests, fetches the wallet,
  every Flexible Cash Funds pocket (EUR, USD, GBP) and the credit card pocket into one file, and
  closes the window. If nothing happens a few seconds after logging in, click "See all" under the
  transactions. The page keeps loading meanwhile, for up to 4 minutes, so run the app with
  `uv run python app.py` (gunicorn's 30 s worker timeout would cut it short). Custom categories
  are named from Revolut's own list; names typed on the Sync page win.
  Without Playwright (the Docker image), or if Revolut refuses the window: log in at
  app.revolut.com, DevTools → Network, "See all" transactions, copy the `transactions/last`
  request as cURL and paste it under "Paste a cURL instead". One cURL fetches the same pockets.
  The credit card's purchases are fetched on every sync. To book them, create an account for the
  card (type Credit Card) and pick it as "Credit card account" for Revolut on the Import page:
  its purchases and withdrawals are then booked there as spending, each refund against the
  purchase it reverses (as income in that purchase's category), and its repayments become
  transfers from the current account, including the ones booked as spending until then. Without
  a card account, each repayment stays the card's spending.
- **Trade Republic** — uses the unofficial [pytr](https://github.com/pytr-org/pytr). Once, in a
  terminal in the checkout: `uv run pytr login --v2 --store_credentials` (phone + PIN are stored by
  pytr in `~/.pytr`, not by this app). When the session expires, click "Log in" on the Sync page
  and approve the push in the Trade Republic app. With "create investments" ticked on Bank
  Import, buys, sells, dividends and fund switches (units and cost basis move to the new fund)
  become investment operations; interest and Saveback rewards
  stay income and are also booked as dividends of a "Trade Republic interest & Saveback" holding
  (so they count in the portfolio return); the tax TR withholds on them is a separate expense
  row ("Withholding tax", category text "Taxes") on the cash account. Each sync also sets holding prices from your TR
  portfolio and warns when an imported quantity differs from TR's; private-equity funds take
  TR's quantity instead, since TR counts savings-plan units that are paid but not yet settled.
- **Bankinter / ING** — open banking via [Enable Banking](https://enablebanking.com) (free
  "restricted" mode, only your own accounts):
  1. Sign up in the Enable Banking Control Panel and create a **production** application.
     Download its private key (`.pem`) and keep it **outside** the repository.
  2. Add the redirect URL `http://localhost:8000/sync/callback` (if only `https` URLs are
     accepted, register any URL you own and use "Bank redirect didn't come back?" on the Sync
     page to paste the address you land on).
  3. Activate the app by linking your Bankinter/ING accounts in the Control Panel.
  4. Set `ENABLE_BANKING_APP_ID` and `ENABLE_BANKING_KEY_PATH` in `.env` (loaded at start-up),
     e.g. `ENABLE_BANKING_KEY_PATH=C:\keys\eb.pem`, then restart the app.
  5. On the Sync page click **Connect**, log in at the bank, then **Fetch**. Consent lasts up to
     180 days; the page warns two weeks before it expires.
- **Revolut (bank feed)** — Revolut's current accounts through Enable Banking, set up like
  Bankinter/ING (link your Revolut accounts in the Control Panel too), so they sync unattended.
  Its first import starts on the wallet sync's newest day (its "from date"); from then on the
  wallet sync only adds the money-market fund pockets (their movements and values). Transfers to
  and from the fund in the bank feed become fund deposits/withdrawals at once; when the wallet
  sync later brings the same move from the pocket, it isn't booked twice.
- **Edenred, Mintos** — no API: upload the export on the Sync page.

## Keeping your bank access safe

Your transactions and balances are private, but they don't let anyone into your accounts. These
do, so treat them like passwords:

- **The Revolut session** (from the login window, or a pasted cURL) is used for one sync and
  never stored. The login window has its own browser profile in `instance/revolut_browser/`
  (owner-only, gitignored); its cookies are cleared before it closes, so no session stays on
  disk. Only the two cookies by which Revolut recognises the browser (`revo_device_id`,
  `revo_hardware_id`) are kept, so each login isn't treated as a new device. Delete the folder
  to remove the profile. A cURL carries your web session cookie: log out
  at app.revolut.com after syncing so that session ends, and never paste the cURL anywhere else
  (a chat, an issue, a note).
- **`~/.pytr/`** is where pytr keeps your Trade Republic phone number, PIN and session cookies
  (owner-only files). A new web login still needs the push you approve in the app. Delete the
  folder to remove them.
- **The Enable Banking `.pem`** signs every request for your bank data. Keep it outside the
  repository and readable only by you (`chmod 600 eb.pem`).
- **Don't sync with `FLASK_DEBUG=1`**: the debugger shows a failing request's variables.

To share your data (with an advisor, another app, or an AI assistant), use the sidebar **Export**
link, or on the **Import** page **Export Accounts & Transactions (ZIP + CSV)** or **(Excel)**:
accounts, categories, rules and transactions, no credentials. Not **Complete Backup (database
file)** or Options → **Download database backup**: that file (like `finance.db` itself) holds
everything, including your password hash, session token and settings (IBANs, the Enable Banking
consent), so don't hand it out. Copies of this folder
travel too: iCloud Drive ("Desktop & Documents") and Time Machine back up `finance.db`, the
statements in `data/raw/` and any key you keep here, so use an encrypted backup disk.

## Exposing it to a network

The app protects a single local user, not several users from each other: bank-statement folders and exchange rates are shared, and form IDs are not ownership-checked. If you still want to reach it from other devices:

1. Keep registration closed (`REGISTRATION_ENABLED` unset).
2. Run it with gunicorn behind a TLS reverse proxy and keep the app port bound to `127.0.0.1`.
3. Add the proxy's host name to `TRUSTED_HOSTS` (e.g. `TRUSTED_HOSTS=finance.example.com`); any other
   `Host` is answered with 400.

```bash
gunicorn -w 2 -b 127.0.0.1:8000 app:app
```

```nginx
server {
    listen 443 ssl;
    server_name finance.example.com;
    # ssl_certificate ... (e.g. via certbot --nginx)

    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
```

The proxy must pass the original `Host` header: the CSRF check compares it with the browser's `Origin`.

## Backup

The whole application state lives in the SQLite database. Either:

- download it from **Options → Download database backup**, or
- copy it safely while the app runs: `sqlite3 finance.db ".backup finance-backup.db"`

To restore, stop the app and replace `finance.db` with the backup. Schema migrations run automatically on the next start.

## Updating

```bash
git pull
uv sync --no-dev
uv run python app.py   # or restart your service / `docker compose up -d --build`
```

Database migrations (tracked with `PRAGMA user_version`) run on first request after an update; back up `finance.db` first.
